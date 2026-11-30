"""Одно сообщение для нескольких проверенных несрочных новостей города."""

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from relocant_media.ai.package import EditorialPackage, package_facts_scope
from relocant_media.bot.formatting import TELEGRAM_TEXT_LIMIT, formatted_text_units
from relocant_media.domain.dedup import find_repeated_publication
from relocant_media.domain.flight_notices import flight_cancellation_key
from relocant_media.domain.pacing import MIN_GAP, pacing_hold
from relocant_media.domain.presentation import presentation_title
from relocant_media.domain.quiet_hours import QUIET_ZONE, is_quiet_time
from relocant_media.domain.roundup_receipt import MAX_MEMBERS, ROUNDUP_RECEIPT, roundup_body
from relocant_media.domain.source_locations import is_public_https_url
from relocant_media.services.channel_delivery import preview_reviewed_package
from relocant_media.services.editorial import DeliveryBlockedError
from relocant_media.services.flight_review import guard_flight_delivery
from relocant_media.services.material_lifecycle import (
    after_result,
    before_delivery_attempt,
    delivery_deadline,
)
from relocant_media.services.production_media import production_media_root
from relocant_media.storage.locks import lock_editorial_city
from relocant_media.storage.models import EditorialRun, Post, RawItem, Source
from relocant_media.storage.revision_control import SourceRevisionMaterialization

ROUNDUP_CATEGORIES = frozenset({"city", "culture", "sport"})
SCAN_LIMIT = 8
WAIT_TIME = timedelta(minutes=90)
DEADLINE_MARGIN = timedelta(minutes=30)
_CITY = "belgrade"
_MONTHS = (
    "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
)


@dataclass(frozen=True)
class RoundupCandidate:
    raw_id: int
    package: EditorialPackage
    package_sha256: str

    def may_wait_for_roundup(self, *, now: datetime, deadline: datetime | None) -> bool:
        latest_review = max(review.reviewed_at for review in self.package.reviews)
        return now < latest_review + WAIT_TIME and (
            deadline is None or now + DEADLINE_MARGIN < deadline
        )


def roundup_candidate(session: Session, raw_id: int) -> RoundupCandidate | None:
    run = session.get(EditorialRun, raw_id, populate_existing=True)
    if (run is None or run.delivery_status != "pending" or run.staging_message_id is not None
            or run.outcome.get("status") != "ready"
            or any(key in run.outcome for key in (ROUNDUP_RECEIPT, "_reader_submission_id"))):
        return None
    post = session.get(Post, run.post_id, populate_existing=True) if run.post_id else None
    raw = session.get(RawItem, raw_id, populate_existing=True)
    source = session.get(Source, raw.source_id, populate_existing=True) if raw else None
    if (post is None or post.telegram_message_id is not None or post.published_at is not None
            or post.city != _CITY
            or post.category not in ROUNDUP_CATEGORIES or raw is None
            or source is None or source.city != _CITY
            or source.source_type != "news_media" or source.ownership != "media"
            or not source.enabled or not source.auto_publish or source.high_risk):
        return None
    package_sha256 = run.outcome.get("_package_sha256")
    if not isinstance(package_sha256, str) or not isinstance(run.outcome.get("_package"), dict):
        return None
    if flight_cancellation_key(post.title, post.body, published_at=raw.published_at, city=_CITY):
        return None
    try:
        package = EditorialPackage.model_validate_json(json.dumps(run.outcome["_package"]))
        if (package.version != 2 or package.urgent or package.linked_update is not None
                or package_facts_scope(package) != "ordinary_local"
                or package.outcome.ranking.category != post.category
                or package.presentation and (package.presentation.event_place
                    or package.presentation.source_map or package.presentation.native_map)):
            return None
    except ValueError:
        return None
    if session.scalar(select(SourceRevisionMaterialization.raw_item_id).where(
        SourceRevisionMaterialization.raw_item_id == raw_id,
    )) is not None:
        return None
    media = production_media_root() / str(raw_id)
    if media.exists() or media.is_symlink():
        return None
    return RoundupCandidate(raw_id, package, package_sha256)


def _entry(title: str, body: str, source_url: str) -> str:
    # Keep the entire reviewed story. A later paragraph can contain a condition.
    link = f'<a href="{escape(source_url)}">Источник</a>'
    return f"<b>{escape(title)}</b>\n{escape(roundup_body(body))}\n{link}"


def _html(now: datetime, entries: Iterable[str]) -> str:
    date = now.astimezone(QUIET_ZONE).date()
    title = presentation_title(f"Новости Белграда · {date.day} {_MONTHS[date.month - 1]}")
    return "\n\n".join((f"<b>{escape(title)}</b>", *entries, "#Сводка"))


async def deliver_roundup(
    session: Session,
    candidates: list[RoundupCandidate],
    *,
    now: Callable[[], datetime],
    check_live: Callable[[RoundupCandidate], None],
    send: Callable[[str], Awaitable[int]],
) -> int | None:
    """Verify live sources, claim all members together, and persist one shared receipt."""
    if len(candidates) < 2 or is_quiet_time(now()):
        return None

    async def current(candidate: RoundupCandidate) -> bool:
        try:
            await asyncio.to_thread(check_live, candidate)
        except (ValueError, httpx.HTTPError):
            return False
        return True

    selected = candidates[:SCAN_LIMIT]
    live = await asyncio.gather(*(current(candidate) for candidate in selected))
    # Avoid a read snapshot acquired before network I/O. All members are read again under lock.
    session.rollback()
    lock_editorial_city(session, _CITY)
    claimed: list[tuple[EditorialRun, Post]] = []
    entries: list[str] = []
    seen_events: set[str] = set()
    sources: set[str] = set()
    observed = now()
    if is_quiet_time(observed):
        session.rollback()
        return None
    recent_reservation = session.scalar(select(EditorialRun.raw_item_id).where(
        EditorialRun.delivery_status.in_(("sending", "uncertain")),
        EditorialRun.outcome[ROUNDUP_RECEIPT]["reserved_at"].as_string()
        > (observed - MIN_GAP).astimezone(UTC).isoformat(),
    ).limit(1))
    if recent_reservation is not None:
        session.rollback()
        return None
    last_sent_at = session.scalar(select(func.max(Post.published_at)).join(
        EditorialRun, EditorialRun.post_id == Post.id,
    ).where(Post.city == _CITY, Post.telegram_message_id > 0,
            EditorialRun.delivery_status == "sent"))
    if last_sent_at is not None and last_sent_at.tzinfo is None:
        last_sent_at = last_sent_at.replace(tzinfo=UTC)
    for candidate, valid_live in zip(selected, live, strict=True):
        if not valid_live or roundup_candidate(session, candidate.raw_id) != candidate:
            continue
        run = session.get(EditorialRun, candidate.raw_id)
        assert run is not None and run.post_id is not None
        post = session.get(Post, run.post_id)
        assert post is not None and candidate.package.event is not None
        if pacing_hold(category=post.category, urgent=False, now=observed,
                       last_sent_at=last_sent_at, deadline_at=delivery_deadline(
                           session, candidate.raw_id,
                       )):
            continue
        event_key = candidate.package.event.event_key
        if event_key in seen_events or find_repeated_publication(
            post.title, post.body, [(p.id, p.title, p.body) for _, p in claimed],
        ) is not None:
            continue
        try:
            _, package_sha, preview = await preview_reviewed_package(session, run, post, _CITY)
            guard_flight_delivery(session, post, reply_to=None, now=observed)
        except (ValueError, DeliveryBlockedError):
            continue
        source_url = preview.text.rpartition("\n\nИсточник: ")[2]
        if (not is_public_https_url(source_url) or source_url in sources
                or package_sha != candidate.package_sha256):
            continue
        entry = _entry(post.title, post.body, source_url)
        if formatted_text_units(_html(observed, [*entries, entry])) > TELEGRAM_TEXT_LIMIT:
            continue
        if not before_delivery_attempt(session, candidate.raw_id, now=observed):
            continue
        entries.append(entry)
        sources.add(source_url)
        seen_events.add(event_key)
        claimed.append((run, post))
        if len(claimed) == MAX_MEMBERS:
            break
    if len(claimed) < 2:
        session.rollback()
        return None
    html = _html(observed, entries)
    receipt = {
        "member_ids": [run.raw_item_id for run, _ in claimed],
        "reserved_at": observed.astimezone(UTC).isoformat(),
        "html": html,
        "html_sha256": hashlib.sha256(html.encode("utf-8")).hexdigest(),
    }
    for run, _ in claimed:
        run.outcome = {**run.outcome, ROUNDUP_RECEIPT: {**receipt, "state": "sending"}}
        run.delivery_status = "sending"
    session.commit()
    try:
        message_id = await send(html)
        if type(message_id) is not int or message_id <= 0:
            raise DeliveryBlockedError("roundup publisher returned an invalid receipt")
    except BaseException:
        for run, _ in claimed:
            run.outcome = {**run.outcome, ROUNDUP_RECEIPT: {**receipt, "state": "uncertain"}}
            run.delivery_status = "uncertain"
        session.commit()
        raise
    published_at = now()
    for run, post in claimed:
        run.outcome = {**run.outcome, ROUNDUP_RECEIPT: {
            **receipt, "state": "sent", "message_id": message_id,
        }}
        run.delivery_status = "sent"
        post.telegram_message_id = message_id
        post.published_at = published_at
    session.flush()
    for run, _ in claimed:
        after_result(session, run.raw_item_id, now=published_at)
    session.commit()
    return message_id
