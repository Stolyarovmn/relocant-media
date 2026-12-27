"""Guarded reassessment of unresolved editorial decisions without a draft."""
import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from relocant_media.ai.citation_guidance import public_article
from relocant_media.ai.models import (
    EditorialOutcome,
    EvidenceDocument,
    PublicationStatus,
    RankingResult,
)
from relocant_media.ai.package import EditorialPackage, canonical_json
from relocant_media.domain.audience import (
    READER_VALUE_POLICY_VERSION,
    local_flight_change,
    local_reader_interest,
    local_utility_notice,
)
from relocant_media.domain.city_profile import load_city_profile
from relocant_media.domain.dedup import event_key
from relocant_media.domain.freshness import evidence_freshness
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services.editorial import _candidate, _document, _event_items, _snapshot_member
from relocant_media.storage.locks import lock_editorial_city
from relocant_media.storage.models import (
    EditorialRun,
    Post,
    RawItem,
    Source,
    Submission,
)


def due_media_draft(session: Session, *, now: datetime) -> int | None:
    """Один наступивший повтор между сборами. Саму попытку открывает обычный обработчик."""
    from relocant_media.services.material_lifecycle import PRIMARY_ATTEMPTS, _read_record, _stamp

    details = SchedulerRun.details
    rows = session.scalars(select(SchedulerRun).where(
        SchedulerRun.city == "belgrade", SchedulerRun.task_type == "material_lifecycle",
        details["state"].as_string() == "waiting",
        details["next_action"].as_string() == "repair",
        details["reason"].as_string() == "package_requires_review",
    ).order_by(details["deadline_at"].as_string(), SchedulerRun.id))
    for row in rows:
        data = row.details
        key = data.get("raw_item_id")
        if (type(key) is not int or key <= 0 or _read_record(session, key) is not row
                or data.get("delivery_attempts") != 0 or data.get("owner_prepare_attempts", 0)
                or type(data.get("attempts")) is not int
                or not 0 <= data["attempts"] < PRIMARY_ATTEMPTS
                or "lifecycle_root_raw_id" in data or "replacement_raw_item_id" in data):
            continue
        try:
            if (_stamp(data["next_attempt_at"]) > now
                    or _stamp(data["deadline_at"]) < now + timedelta(minutes=5)):
                continue
        except (KeyError, ValueError, TypeError):
            continue
        item = session.get(RawItem, key)
        source = session.get(Source, item.source_id) if item else None
        run = session.get(EditorialRun, key)
        if (not source or source.city != "belgrade" or source.ownership != "media"
                or not source.auto_publish or source.high_risk
                or source.source_type != "news_media" or not run
                or "_reader_submission_id" in run.outcome
                or len(run.evidence.get("documents") or []) != 1
                or session.scalar(select(Submission.id).where(
                    Submission.kind == "owner_editorial_review",
                    Submission.payload["raw_item_id"].as_integer() == key).limit(1)) is not None):
            continue
        if eligible_reader_category_hold(session, key, now=now):
            return key
    return None


def reassessment_route(run: EditorialRun) -> Literal["empty", "map", "reader"] | None:
    """Necessary conditions from the stored run only. Never permission to retry."""
    if run.delivery_status != "pending" or run.staging_message_id is not None:
        return None
    outcome = run.outcome
    status, reason = outcome.get("status"), outcome.get("reason")
    if run.post_id is None:
        if ("_package" in outcome or any(outcome.get(key) is not None
                                         for key in ("claims", "verification", "draft"))):
            return None
        if (status, reason) == ("human_review", "selection_brief_missing"):
            if "_autonomous_assessment" in outcome or "_previous_policy_hold" in outcome:
                return None
            try:
                ranking = RankingResult.model_validate(outcome.get("ranking"))
            except ValueError:
                return None
            if (ranking.should_process and ranking.selection is None
                    and ranking.category in {"city", "sport", "culture", "events"}):
                return "empty"
            return None
        if ((status, reason) == ("skipped", "ranking_rejected")
                or status == "human_review" and reason in (
                    "source_auto_publish_disabled", "selection_ungrounded_evidence")):
            return "empty"
    elif (status == "human_review" and "_package" in outcome
          and "_rich_delivery" not in outcome and "_media_delivery" not in outcome):
        if reason == "event_place_requires_verification":
            return "map"
        if (reason == "package_requires_review" and "_owner_reason" not in outcome
                and "_autonomous_assessment" not in outcome):
            return "reader"
    return None


def eligible_map_hold(
    session: Session, raw_item_id: int, *, now: datetime | None = None,
) -> bool:
    """Только неизданный точный пакет, для которого теперь появилась проверенная карта."""
    from relocant_media.services.editorial_products import build_presentation

    run = session.get(EditorialRun, raw_item_id, populate_existing=True)
    item = session.get(RawItem, raw_item_id, populate_existing=True)
    source = session.get(Source, item.source_id, populate_existing=True) if item else None
    if (run is None or item is None or source is None or not source.enabled
            or reassessment_route(run) != "map"):
        return False
    try:
        payload = run.outcome["_package"]
        package = EditorialPackage.model_validate_json(canonical_json(payload))
        post = session.get(Post, run.post_id, populate_existing=True) if run.post_id else None
        members = _event_items(session, anchor=item, anchor_source=source)
        snapshots = [_snapshot_member(member, policy) for member, policy in members]
        if (package.version != 2 or package.event is None or package.presentation is None
                or package.presentation.event_place is not None
                or package.presentation.native_map is not None
                or package.raw_item_id != item.id or package.source_id != item.source_id
                or package.city != source.city
                or run.outcome.get("_package_sha256") != hashlib.sha256(
                    canonical_json(payload).encode()).hexdigest()
                or post is None or post.published_at is not None
                or post.telegram_message_id is not None
                or (post.title, post.body) != (
                    package.outcome.draft.title, package.outcome.draft.body)
                or package.event.event_key != event_key(_candidate(item))
                or [d.model_dump(mode="json") for d in package.event.documents] != snapshots
                or run.evidence.get("documents") != snapshots):
            return False
        if evidence_freshness(
            item.title, item.body, item.published_at, now or datetime.now(UTC),
            precision=item.published_at_precision, source_type=source.source_type,
            verified_at=item.ingested_at,
        ).action != "keep":
            return False
        presentation = build_presentation(
            session, item.id, tuple(package.event.documents),
            document_ids=[member.id for member, _ in members],
            profile=load_city_profile(source.city),
            rubric_id=package.presentation.rubric_id,
        )
        return presentation.event_place is not None
    except (ValueError, TypeError, KeyError):
        return False


def eligible_policy_reassessment(
    session: Session, raw_item_id: int, *, now: datetime | None = None,
) -> bool:
    return (eligible_empty_policy_hold(session, raw_item_id, now=now)
            or eligible_map_hold(session, raw_item_id, now=now)
            or eligible_reader_category_hold(session, raw_item_id, now=now))


def eligible_reader_category_hold(
    session: Session, raw_id: int, *, now: datetime | None = None,
) -> bool:
    """Однократная новая проверка прежних низкорисковых категорий, без sent/owner receipts."""
    run = session.get(EditorialRun, raw_id, populate_existing=True)
    item = session.get(RawItem, raw_id, populate_existing=True)
    source = session.get(Source, item.source_id, populate_existing=True) if item else None
    if (run is None or item is None or source is None or not source.enabled
            or reassessment_route(run) != "reader"):
        return False
    try:
        payload = run.outcome["_package"]
        package = EditorialPackage.model_validate_json(canonical_json(payload))
        post = session.get(Post, run.post_id) if run.post_id else None
        if (package.version != 2 or package.event is None
                or package.outcome.ranking.category not in {"culture", "sport", "city"}
                or package.outcome.status != "ready"
                or package.raw_item_id != raw_id or package.source_id != item.source_id
                or package.city != source.city
                or run.outcome.get("_package_sha256") != hashlib.sha256(
                    canonical_json(payload).encode()).hexdigest()
                or post is None or post.telegram_message_id is not None
                or post.published_at is not None
                or (post.title, post.body) != (
                    package.outcome.draft.title, package.outcome.draft.body)):
            return False
        members = _event_items(session, anchor=item, anchor_source=source)
        snapshots = [_snapshot_member(member, policy) for member, policy in members]
        return (run.evidence.get("documents") == snapshots
                and [doc.model_dump(mode="json") for doc in package.event.documents] == snapshots
                and package.event.event_key == event_key(_candidate(item))
                and evidence_freshness(item.title, item.body, item.published_at,
                    now or datetime.now(UTC), precision=item.published_at_precision,
                    source_type=source.source_type, verified_at=item.ingested_at).action == "keep")
    except (ValueError, KeyError, TypeError):
        return False


def eligible_empty_policy_hold(
    session: Session, raw_item_id: int, *, now: datetime | None = None,
) -> bool:
    run = session.get(EditorialRun, raw_item_id, populate_existing=True)
    item = session.get(RawItem, raw_item_id, populate_existing=True)
    source = session.get(Source, item.source_id, populate_existing=True) if item else None
    if run is None or item is None or source is None or not source.enabled:
        return False
    outcome = run.outcome
    if reassessment_route(run) != "empty":
        return False
    rejected = outcome.get("status") == "skipped"
    utility = rejected and local_utility_notice(item.source_id, item.url, item.title, item.body)
    if "_autonomous_assessment" in outcome:
        previous = outcome.get("_previous_policy_hold", {}).get("outcome", {})
        if not utility or previous.get("reason") != "selection_ungrounded_evidence":
            return False
    if evidence_freshness(item.title, item.body, item.published_at, now or datetime.now(UTC),
                          precision=item.published_at_precision, source_type=source.source_type,
                          verified_at=item.ingested_at).action != "keep":
        return False
    if rejected and not utility:
        profile = load_city_profile(source.city)
        interest = (outcome.get("ranking", {}).get("category") in {
            "city", "events", "culture", "sport",
        } and local_reader_interest(
            item.title, item.body, profile.geography.city_aliases,
            local_sports_club_aliases=profile.geography.local_sports_club_aliases,
        ))
        if not interest and not local_flight_change(
            item.title, item.body, profile.geography.city_aliases,
        ):
            return False
    members = _event_items(session, anchor=item, anchor_source=source)
    if outcome.get("reason") == "selection_brief_missing" and (
        source.city != "belgrade" or source.ownership != "media" or source.high_risk
        or source.source_type != "news_media" or len(members) != 1
        or public_article((_document(item),)) is None
    ):
        return False
    expected = [_snapshot_member(member, policy) for member, policy in members]
    return (run.evidence.get("city") == source.city
            and run.evidence.get("event_key") == event_key(_candidate(item))
            and run.evidence.get("documents") == expected
            and all(run.evidence.get(key) == value for key, value in
                    _document(item).model_dump(mode="json").items()))


def policy_hold_audit(run: EditorialRun) -> dict[str, Any]:
    return {"outcome": run.outcome, "evidence": run.evidence,
            "created_at": run.created_at.isoformat()}


def persist_policy_reassessment(
    session: Session, raw_id: int, outcome: EditorialOutcome,
    documents: tuple[EvidenceDocument, ...], *, now: datetime | None = None,
) -> EditorialRun:
    """Resolve a hold without changing evidence, receipts or granting publication."""
    now = now or datetime.now(UTC)
    try:
        item = session.get(RawItem, raw_id)
        source = session.get(Source, item.source_id) if item else None
        if source is None:
            raise ValueError("policy hold source missing")
        lock_editorial_city(session, source.city)
        if not eligible_policy_reassessment(session, raw_id, now=now):
            raise ValueError("policy hold is not eligible for reassessment")
        assert item is not None
        members = _event_items(session, anchor=item, anchor_source=source)
        if documents != tuple(_document(member) for member, _ in members):
            raise ValueError("policy hold evidence changed")
        if outcome.status == PublicationStatus.READY:
            raise ValueError("ready reassessment requires independently reviewed package")
        run = session.get(EditorialRun, raw_id)
        assert run is not None
        previous = policy_hold_audit(run)
        run.outcome = {**outcome.model_dump(mode="json"),
                       "_previous_policy_hold": previous,
                       "_autonomous_assessment": {"checked_at": now.isoformat(),
                           "reader_value_policy": READER_VALUE_POLICY_VERSION}}
        session.commit()
        return run
    except BaseException:
        session.rollback()
        raise
