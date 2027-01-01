"""Конечные маршруты материалов внутри существующего канонического писателя.

Ledger использует уже имеющийся SchedulerRun. Функции не делают commit: вызывающий
канонический процесс сохраняет изменения до внешнего действия и после его результата.
Ни одна функция не одобряет публикацию и не повторяет неопределённую доставку.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from relocant_media.ai.citation_guidance import public_article
from relocant_media.ai.models import EvidenceDocument, RankingResult
from relocant_media.ai.road_work_context import road_work_context
from relocant_media.collectors.beograd_article import BELGRADE_TZ, parse_beograd_article
from relocant_media.collectors.bgsaobracaj_notices import SOURCE_ID as SECRETARIAT_SOURCE_ID
from relocant_media.collectors.bgsaobracaj_notices import match_bgsaobracaj_notice
from relocant_media.domain.audience import local_utility_notice
from relocant_media.domain.city_profile import DEFAULT_CITIES_ROOT, load_city_profile
from relocant_media.domain.flight_notices import FLIGHT_REVIEW_REASON
from relocant_media.domain.freshness import (
    RESERVE_MIN_REMAINING,
    FreshnessDecision,
    draft_date_reason,
    evidence_freshness,
)
from relocant_media.domain.policy import (
    AUTO_PUBLISH_CATEGORIES,
    HIGH_RISK_CATEGORIES,
    OWNER_DECISION_REASONS,
    SOURCE_REPLACED_REASON,
)
from relocant_media.domain.sensitivity import SENSITIVE_TOPIC_REASON, sensitive_topic_reason
from relocant_media.domain.water_bulletin import is_city_water_bulletin
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.sources.registry import load_source_file
from relocant_media.storage.locks import lock_editorial_city
from relocant_media.storage.media_models import RawItemMediaSnapshot
from relocant_media.storage.models import (
    EditorialRun,
    Post,
    RawItem,
    Source,
    SourceRevision,
    Submission,
)

if TYPE_CHECKING:
    from relocant_media.ai.package import EditorialPackage
    from relocant_media.services.editorial import ReviewedEventInputs

POLICY_VERSION = "material-lifecycle-v1"
TASK_TYPE = "material_lifecycle"
MATERIAL_TTL = timedelta(hours=6)
ATTEMPT_LEASE = timedelta(minutes=15)
RETRY_DELAY = timedelta(minutes=5)
FALLBACK_WAIT = timedelta(minutes=30)
PRIMARY_ATTEMPTS = 2
FALLBACK_ATTEMPTS = 1
AUDIT_ATTEMPTS = 2
DELIVERY_ATTEMPTS = 2
MAX_HISTORY = 20
TERMINAL_STATES = frozenset({"published", "blocked"})
PUBLISHED_TRANSPORT_DUPLICATE = "lifecycle_published_transport_duplicate"
_QUEUED_FALLBACK_SCOPE = "queued_fallback_reply_raw_id"
_REVIEW_FORMAT_RECOVERY = "official_review_format_recovery"
_UNSTARTED_MEDIA_REASONS = ("primary_quota_cooldown", "comparison_unavailable", "primary_5xx_pause")
_MANUAL_DRAFT_REASONS = frozenset({
    "policy_requires_human_review", SENSITIVE_TOPIC_REASON, "borderline_relevance",
})
_MODEL_ERRORS = frozenset({
    "StructuredOutputError", "GeminiWorkerError", "GeminiCallTimeout", "GeminiQuotaCooldown",
    "AttemptInterrupted",
})


class LifecycleBlockedError(ValueError):
    pass


@dataclass(frozen=True)
class LifecycleSweep:
    due_ids: tuple[int, ...]
    rejection_audit_ids: tuple[int, ...]
    fallback_ids: tuple[int, ...]
    excluded_ids: frozenset[int]
    blocked_ids: tuple[int, ...]
    first_attempt_deadlines: dict[int, datetime] = field(default_factory=dict)
    resumed_media_ids: frozenset[int] = frozenset()


@dataclass
class _SweepCache:
    objects: dict[int, tuple[RawItem, Source, EditorialRun | None, Post | None]]
    records: dict[str, SchedulerRun]
    owner_reviews: list[Submission]
    reviewed_targets: list[tuple[RawItem, Source, EditorialRun, Post | None]]
    reviewed_inputs: ReviewedEventInputs
    media_event_ends: dict[int, datetime] = field(default_factory=dict)


def _now(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Нужно время с часовым поясом")
    return now.astimezone(UTC)


def _stamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Повреждён срок жизненного цикла")
    return _now(datetime.fromisoformat(value))


def _key(city: str, raw_id: int) -> str:
    return f"material-lifecycle:{city}:{raw_id}"


def _objects(
    session: Session, raw_id: int,
) -> tuple[RawItem, Source, EditorialRun | None, Post | None]:
    cache = cast(_SweepCache | None, session.info.get("material_lifecycle_cache"))
    if cache is not None and raw_id in cache.objects:
        return cache.objects[raw_id]
    raw = session.get(RawItem, raw_id)
    source = session.get(Source, raw.source_id) if raw else None
    if raw is None or source is None:
        raise ValueError("Материал или источник отсутствует")
    run = session.get(EditorialRun, raw_id)
    post = session.get(Post, run.post_id) if run and run.post_id else None
    return raw, source, run, post


def _fingerprint(raw: RawItem, *, body: str | None = None) -> str:
    payload = [raw.source_id, raw.url, raw.title, raw.body if body is None else body,
               raw.published_at.isoformat() if raw.published_at else None,
               raw.published_at_precision]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def _fresh(raw: RawItem, source: Source, now: datetime) -> FreshnessDecision:
    return evidence_freshness(
        raw.title, raw.body, raw.published_at, now, precision=raw.published_at_precision,
        source_type=source.source_type, verified_at=raw.ingested_at,
    )


def _has_receipt(run: EditorialRun | None, post: Post | None) -> bool:
    return bool(run and run.staging_message_id is not None or post and (
        post.telegram_message_id is not None or post.published_at is not None))


def _published(run: EditorialRun | None, post: Post | None) -> bool:
    return bool(run and run.delivery_status == "sent" and post
                and type(post.telegram_message_id) is int and post.telegram_message_id > 0)


def _unsafe_delivery(run: EditorialRun | None, post: Post | None) -> bool:
    return bool(run and (run.delivery_status in {"sending", "uncertain", "sent"}
                        or _has_receipt(run, post)))


def _owner_approved(session: Session, raw_id: int, run: EditorialRun | None) -> bool:
    if run is None:
        return False
    package_sha = run.outcome.get("_package_sha256")
    if not isinstance(package_sha, str) or len(package_sha) != 64:
        return False
    for row in _owner_reviews(session):
        approved = row.status == "approved"
        if (row.status == "publish_blocked" and row.payload.get("owner_decision") == "publish"
                and not any(key in row.payload for key in ("publish_block_reason",
                    "publish_claimed_at", "publish_recovered_at", "telegram_channel_message_id"))):
            record = _read_record(session, raw_id)
            approved = bool(record and record.details.get("validated_legacy_review_id") == row.id)
        if (approved and row.payload.get("raw_item_id") == raw_id
                and row.payload.get("package_sha256") == package_sha):
            return True
    return False


def _owner_reviews(session: Session) -> list[Submission]:
    cache = cast(_SweepCache | None, session.info.get("material_lifecycle_cache"))
    if cache is not None:
        return cache.owner_reviews
    return list(session.scalars(select(Submission).where(
        Submission.kind == "owner_editorial_review",
        Submission.status.in_({"approved", "pending", "revision_requested", "postponed",
                               "publish_blocked"}),
    )))


def _find_record(session: Session, city: str, raw_id: int) -> SchedulerRun | None:
    cache = cast(_SweepCache | None, session.info.get("material_lifecycle_cache"))
    if cache is not None:
        return cache.records.get(_key(city, raw_id))
    return session.scalar(select(SchedulerRun).where(
        SchedulerRun.task_key == _key(city, raw_id),
        SchedulerRun.task_type == TASK_TYPE,
    ).order_by(SchedulerRun.id.desc()).limit(1))


def _processing_window(raw: RawItem, source: Source, now: datetime) -> timedelta:
    """Запас для первого разбора. Отдельная проверка свежести остаётся обязательной."""
    if (source.city != "belgrade" or source.source_type != "news_media"
            or source.ownership != "media" or source.high_risk or not source.auto_publish):
        return MATERIAL_TTL
    title = raw.title.casefold()
    if re.search(r"\b(?:udar|sudar|udes\b|nesreć|nesrec|požar|pozar|eksploz|upozoren|"
                 r"страдал|судар|удес\b|несрећ|пожар|експлоз|упозорен|хитн|hitn|"
                 r"ponovo|поново|evaku|еваку|otkaz|отказ|odlož|одлож|obustav|обустав)", title):
        return MATERIAL_TTL
    if re.search(r"\b(?:prevoz|превоз|autobus|аутобус|tramvaj|трамвај|bg voz|бг воз|"
                 r"železnic|железниц|pruzi|прузи|linij[aeu]\s+\d|линиј[аеу]\s+\d)", title):
        return timedelta(hours=8)
    if re.search(r"\b(?:dom zdravlja|дом здравља|pacijent|пацијент|rfzo|рфзо|"
                 r"ambulant|амбулант|terapij|терапиј|zdravstven|здравствен)", title):
        return timedelta(hours=10)
    if re.search(r"\b(?:penzij|пензиј|porez|порез|subvencij|субвенциј|minimalac|минималац|"
                 r"cenovnik|ценовник|tarif|тариф|naknad[aeu]\b|накнад[аеу]\b)", title):
        return timedelta(hours=12)
    if re.search(r"\b(?:koncert|концерт|izložb|изложб|festival|фестивал|predstava\b|представа\b)",
                 title):
        end = _fresh(raw, source, now).event_expires_at
        if end and end > now + MATERIAL_TTL:
            return min(timedelta(hours=18), end - now)
    return MATERIAL_TTL


def _record(session: Session, raw: RawItem, source: Source, now: datetime) -> SchedulerRun:
    record = _find_record(session, source.city, raw.id)
    if record is not None:
        root_id = record.details.get("lifecycle_root_raw_id")
        if type(root_id) is int and root_id != raw.id:
            root = _find_record(session, source.city, root_id)
            if root is not None and not root.details.get("lifecycle_root_raw_id"):
                return root
        return record
    deadline = now + _processing_window(raw, source, now)
    record = SchedulerRun(
        task_key=_key(source.city, raw.id), task_type=TASK_TYPE, city=source.city,
        scheduled_for=now, started_at=now, status="waiting", attempt=1,
        details={"schema_version": 1, "policy_version": POLICY_VERSION,
                 "raw_item_id": raw.id, "state": "waiting", "next_action": "prepare",
                 "next_attempt_at": now.isoformat(), "deadline_at": deadline.isoformat(),
                 "first_seen_at": now.isoformat(), "attempts": 0, "fallback_attempts": 0,
                 "rejection_audits": 0, "audit_attempts": 0, "delivery_attempts": 0,
                 "reason": "awaiting_first_attempt", "fingerprint": _fingerprint(raw),
                 "fingerprints": {str(raw.id): _fingerprint(raw)}, "history": []},
    )
    session.add(record)
    cache = cast(_SweepCache | None, session.info.get("material_lifecycle_cache"))
    if cache is not None:
        cache.records[record.task_key] = record
    return record


def _set(record: SchedulerRun, *, now: datetime, state: str, action: str | None,
         reason: str, next_at: datetime | None = None, **fields: Any) -> None:
    data = dict(record.details)
    changed = any(data.get(key) != value for key, value in (
        ("state", state), ("next_action", action), ("reason", reason)))
    history = data.get("history", [])
    history = list(history) if isinstance(history, list) else []
    if changed:
        history.append({"at": now.isoformat(), "state": state,
                        "next_action": action, "reason": reason})
    data.update(state=state, next_action=action, reason=reason,
                next_attempt_at=next_at.isoformat() if next_at else None,
                updated_at=now.isoformat(), history=history[-MAX_HISTORY:], **fields)
    record.details = data
    record.status = state
    if state in TERMINAL_STATES:
        record.finished_at = now


def _block(session: Session, record: SchedulerRun, run: EditorialRun | None,
           post: Post | None, *, now: datetime, reason: str) -> None:
    _set(record, now=now, state="blocked", action=None, reason=reason)
    raw_ids = {value for value in (record.details.get("raw_item_id"),
               record.details.get("replacement_raw_item_id")) if type(value) is int}
    for review in _owner_reviews(session):
        if (review.status in {"pending", "revision_requested", "postponed"}
                and review.payload.get("raw_item_id") in raw_ids):
            review.payload = {**review.payload, "_lifecycle_closure": {
                "previous_status": review.status, "reason": reason, "at": now.isoformat(),
            }}
            review.status = "cancelled"
    # Транспортную квитанцию, sending/uncertain и согласование владельца не переписываем.
    if (run is not None and run.outcome.get("reason") != SOURCE_REPLACED_REASON
            and not _owner_approved(session, run.raw_item_id, run)
            and run.delivery_status in {"pending", "cancelled"} and not _has_receipt(
        run, post,
    )):
        old = run.outcome
        run.outcome = {**old, "status": "blocked", "reason": "lifecycle_"+reason,
                       "_lifecycle_block": {"policy_version": POLICY_VERSION,
                           "at": now.isoformat(), "previous_status": old.get("status"),
                           "previous_reason": old.get("reason")}}
        if post is not None:
            post.status = "blocked"


def _primary_attempt_limit(data: dict[str, Any]) -> int:
    repeated = (isinstance(data.get("repeated_review_retry_at"), str)
                and data.get("repeated_review_extra") is True)
    resumed = (isinstance(data.get("media_resumed_at"), str)
               and data.get("media_resume_extra") is True)
    return PRIMARY_ATTEMPTS + int(repeated or resumed or any(isinstance(data.get(k), str) for k in (
        "review_format_recovered_at", "selection_retry_after_5xx_at",
        "reviewed_citation_retry_at", "reviewed_retry_at")))


def _validate(data: dict[str, Any]) -> bool:
    try:
        if data.get("state") == "processing":
            _stamp(data["attempt_deadline_at"])
        if data.get("state") == "waiting_fallback":
            _stamp(data["fallback_deadline_at"])
        return (data.get("schema_version") == 1 and data.get("policy_version") == POLICY_VERSION
                and type(data.get("attempts")) is int
                and 0 <= data["attempts"] <= _primary_attempt_limit(data)
                and type(data.get("fallback_attempts")) is int
                and 0 <= data["fallback_attempts"] <= FALLBACK_ATTEMPTS
                and type(data.get("flight_review_attempts", 0)) is int
                and 0 <= data.get("flight_review_attempts", 0) <= 1
                and type(data.get("rejection_audits")) is int
                and 0 <= data["rejection_audits"] <= AUDIT_ATTEMPTS
                and type(data.get("audit_attempts")) is int
                and 0 <= data["audit_attempts"] <= AUDIT_ATTEMPTS
                and type(data.get("delivery_attempts")) is int
                and 0 <= data["delivery_attempts"] <= DELIVERY_ATTEMPTS
                and data.get("state") in {"waiting", "processing", "ready", "waiting_fallback"}
                and data.get("next_action") in {"prepare", "retry_prepare", "repair",
                    "fallback", "process", "audit_rejection", "deliver", "owner_delivery",
                    "owner_prepare", "owner_approval"}
                and _stamp(data["next_attempt_at"]) <= _stamp(data["deadline_at"])
                and _stamp(data["deadline_at"]) >= _stamp(data["first_seen_at"]))
    except (ValueError, KeyError, TypeError):
        return False


def _stored_package(run: EditorialRun) -> EditorialPackage:
    from relocant_media.ai.package import EditorialPackage, canonical_json

    payload = run.outcome["_package"]
    if hashlib.sha256(canonical_json(payload).encode()).hexdigest() != (
            run.outcome.get("_package_sha256")):
        raise ValueError("invalid reviewed package hash")
    return EditorialPackage.model_validate_json(json.dumps(payload))


def _stored_coverage_reason(run: EditorialRun | None) -> str | None:
    if run is None or "_package" not in run.outcome:
        return None
    from relocant_media.ai.package import package_coverage_reason

    try:
        package = _stored_package(run)
    except ValueError:
        return "invalid_reviewed_package"
    return package_coverage_reason(package)


def _ready_official_water(raw: RawItem, source: Source, run: EditorialRun,
                          post: Post, reason: Any, *, now: datetime) -> bool:
    from relocant_media.ai.models import PublicationStatus
    from relocant_media.ai.package import evaluate_package, has_official_water_notice
    from relocant_media.services.editorial import _snapshot_member

    if (reason != "package_independently_reviewed" or post.category != "utilities"
            or not source.enabled or not source.auto_publish or source.high_risk
            or run.delivery_status != "pending" or _unsafe_delivery(run, post)
            or "_package" not in run.outcome):
        return False
    try:
        package = _stored_package(run)
        if (not has_official_water_notice(package) or package.event is None
                or (package.raw_item_id, package.source_id, package.article_id, package.city)
                != (raw.id, source.id, raw.external_id, source.city)
                or (package.outcome.draft.title, package.outcome.draft.body)
                != (post.title, post.body)
                or _snapshot_member(raw, source)
                not in [document.model_dump(mode="json") for document in package.event.documents]):
            return False
        evaluated = evaluate_package(package, now=now)
    except ValueError:
        return False
    return evaluated.status == PublicationStatus.READY


def _reviewable_utility(
    source: Source, run: EditorialRun, post: Post | None, reason: Any,
) -> bool:
    ranking = run.outcome.get("ranking")
    draft = run.outcome.get("draft")
    return (isinstance(ranking, dict) and ranking.get("category") == "utilities"
            and source.enabled and source.ownership == "official" and source.auto_publish
            and not source.high_risk and post is not None and post.category == "utilities"
            and isinstance(draft, dict) and (draft.get("title"), draft.get("body"))
            == (post.title, post.body)
            and run.delivery_status == "pending" and not _unsafe_delivery(run, post)
            and isinstance(reason, str) and reason in OWNER_DECISION_REASONS
            and "_package" in run.outcome and _stored_coverage_reason(run) is None)


def _wait_for_owner(record: SchedulerRun, *, now: datetime) -> None:
    if record.details.get("next_action") != "owner_approval":
        _set(record, now=now, state="waiting", action="owner_approval",
             reason="waiting_for_owner_approval", next_at=_stamp(record.details["deadline_at"]))


def _owner_response_end(
    category: str, title: str, *, sent: datetime, first: datetime,
    published: datetime, event_end: datetime | None,
) -> datetime | None:
    """Запас для решения по длительным темам. Срочные предупреждения не переносим."""
    if re.search(r"\b(?:hitn|upozor|obustav|prekid|nestan|kvar|otkaz|odlož|evaku|"
                 r"хитн|упозор|обустав|прекид|нестан|квар|отказ|одлож|еваку)", title, re.I):
        return None
    if category == "economy":
        if not re.search(r"\b(?:minimalac|minimaln\w* (?:cen|zarad|plat)|"
                         r"минималац|минималн\w* (?:цен|зарад|плат))", title, re.I):
            return None
    elif category == "utilities":
        if not event_end or not re.search(
                r"\b(?:stanj[ae] brojila|стањ[ае] бројила)", title, re.I):
            return None
    elif not (category in {"culture", "events"} and event_end):
        return None
    end = min(sent + timedelta(hours=16), first + timedelta(hours=20),
              published + timedelta(hours=24))
    return min(end, event_end) if event_end else end


def _allow_owner_response(
    session: Session, record: SchedulerRun, raw: RawItem, source: Source, run: EditorialRun,
    *, category: str, now: datetime, fresh: FreshnessDecision,
) -> None:
    """Однократно после квитанции Telegram на ту же проверенную версию."""
    data = record.details
    if (data.get("next_action") != "owner_approval" or record.status != "waiting"
            or data.get("state") != "waiting" or data.get("delivery_attempts") != 0
            or any(k in data for k in ("owner_original_deadline_at", "replacement_raw_item_id",
                                       "lifecycle_root_raw_id"))
            or source.city != "belgrade" or source.source_type != "news_media"
            or source.ownership != "media" or source.high_risk or not source.auto_publish
            or fresh.action != "keep" or raw.published_at is None
            or run.outcome.get("reason") != "package_requires_review"
            or "_reader_submission_id" in run.outcome):
        return
    cards = [r for r in _owner_reviews(session) if r.payload.get("raw_item_id") == raw.id]
    if len(cards) != 1:
        return
    card = cards[0]
    if (card.status != "pending" or type(card.telegram_message_id) is not int
            or card.telegram_message_id <= 0 or card.payload.get("version") != 1
            or card.payload.get("post_id") != run.post_id or "owner_decision" in card.payload
            or card.payload.get("package_sha256") != run.outcome.get("_package_sha256")):
        return
    from relocant_media.ai.package import draft_sha256, package_facts_scope
    from relocant_media.services.owner_review import _validated_pending_package

    try:
        first, sent = _stamp(data["first_seen_at"]), _now(card.created_at)
        old = _stamp(data["deadline_at"])
        if not first <= sent <= now < old:
            return
        end = _owner_response_end(
            category, raw.title, sent=sent, first=first, published=_now(raw.published_at),
            event_end=fresh.event_expires_at)
        if end is None or end <= old:
            return
        *_, package = _validated_pending_package(session, raw.id, now=now)
        if (package.urgent or package.linked_update or package.event is None
                or len(package.event.documents) != 1
                or package_facts_scope(package) != "ordinary_local"
                or package.outcome.ranking.category != category
                or draft_sha256(package.outcome.draft) != card.payload.get("draft_sha256")
                or sensitive_topic_reason([raw.title, raw.body, package.outcome.draft.title,
                                           package.outcome.draft.body])):
            return
        end = min(end, *(r.reviewed_at + timedelta(hours=24) for r in package.reviews))
        if end <= old or _fresh(raw, source, end - timedelta(seconds=1)).action != "keep":
            return
    except (ValueError, TypeError, KeyError):
        return
    record.details = {**data, "owner_original_deadline_at": old.isoformat(),
                      "deadline_at": end.isoformat(), "next_attempt_at": end.isoformat()}


def _media_owner_route(
    session: Session, record: SchedulerRun, raw: RawItem, source: Source,
    run: EditorialRun, post: Post, *, category: str, now: datetime, fresh: FreshnessDecision,
) -> bool:
    """Отдельное решение владельца для городских услуг, школ и экономики из СМИ."""
    if (category not in {"utilities", "schools", "economy"} or category in HIGH_RISK_CATEGORIES
            or source.ownership != "media" or source.source_type != "news_media"
            or not source.auto_publish or source.high_risk or fresh.action != "keep"
            or run.delivery_status != "pending" or post.category != category
            or run.outcome.get("status") != "human_review" or post.status != "human_review"
            or "_rich_delivery" in run.outcome or "_media_delivery" in run.outcome):
        return False
    from relocant_media.services.editorial import _snapshot_member

    draft = run.outcome.get("draft")
    documents = run.evidence.get("documents")
    if (not isinstance(draft, dict) or (draft.get("title"), draft.get("body"))
            != (post.title, post.body) or not isinstance(documents, list)
            or _snapshot_member(raw, source) not in documents
            or not all(isinstance(doc, dict) and isinstance(doc.get("title"), str)
                       and isinstance(doc.get("body"), str) for doc in documents)):
        return False
    texts = [doc[key] for doc in documents for key in ("title", "body")]
    if sensitive_topic_reason([*texts, post.title, post.body]):
        return False
    if "_package" not in run.outcome:
        return (run.outcome.get("reason") == "policy_requires_human_review"
                and _manual_draft_route(session, record, run, post, now=now, fresh=fresh))
    if run.outcome.get("reason") != "package_requires_review":
        return False
    # Используем ту же проверку точной версии, что и перед отправкой владельцу.
    # Она не отправляет карточку и не создаёт решение.
    from relocant_media.ai.package import package_facts_scope
    from relocant_media.services.owner_review import _validated_pending_package

    try:
        *_, package = _validated_pending_package(session, raw.id, now=now)
    except ValueError:
        return False
    if (package_facts_scope(package) != "ordinary_local"
            or package.outcome.ranking.category != category or package.event is None
            or [doc.model_dump(mode="json") for doc in package.event.documents] != documents):
        return False
    _wait_for_owner(record, now=now)
    return True


def _manual_draft_route(
    session: Session, record: SchedulerRun, run: EditorialRun, post: Post | None,
    *, now: datetime, fresh: FreshnessDecision,
) -> bool:
    """Keep owner decisions out of automatic retries, including legacy repair tickets."""
    outcome = run.outcome
    reason = outcome.get("reason")
    if reason == "package_requires_review":
        reason = outcome.get("_owner_reason")
    if (outcome.get("status") != "human_review" or not isinstance(reason, str)
            or reason not in _MANUAL_DRAFT_REASONS):
        return False
    draft = outcome.get("draft")
    if (run.delivery_status == "cancelled" and post is not None and post.status == "rejected"):
        _set(record, now=now, state="blocked", action=None, reason="owner_rejected")
    elif fresh.action != "keep":
        _block(session, record, run, post, now=now, reason="source_freshness_not_confirmed")
    elif (run.delivery_status != "pending" or post is None or post.status != "human_review"
          or not isinstance(draft, dict) or (draft.get("title"), draft.get("body"))
          != (post.title, post.body)
          or "_rich_delivery" in outcome or "_media_delivery" in outcome):
        _block(session, record, run, post, now=now, reason="owner_review_draft_unavailable")
    elif "_package" in outcome:
        # Package integrity and coverage were checked by _refresh. Only the owner worker
        # can validate the two reviews, send this version and bind an actual decision.
        _wait_for_owner(record, now=now)
    elif record.details["next_action"] != "owner_prepare":
        _set(record, now=now, state="waiting", action="owner_prepare",
             reason="waiting_for_owner_review_preparation",
             next_at=_stamp(record.details["deadline_at"]))
    return True


_OWNER_RETRY_PHASES = ("http_error_429", "http_error_5xx", "review_format_interrupted")
_OWNER_PREPARE_DELAY = timedelta(minutes=30)


def defer_interrupted_owner_review(
    session: Session, raw_id: int, *, claimed_at: datetime, failed_at: datetime, phase: str,
    server_delay: bool = False,
) -> None:
    """Сохраняем паузу от ответа сервера. Новая пара проверок только после второй попытки."""
    record = _read_record(session, raw_id)
    if record is None or phase not in _OWNER_RETRY_PHASES or failed_at < claimed_at:
        return
    data = record.details
    after = failed_at + _OWNER_PREPARE_DELAY
    if (not _validate(data) or record.status != "waiting" or data.get("state") != "waiting"
            or data.get("next_action") != "owner_prepare" or data.get("raw_item_id") != raw_id
            or "owner_prepare_interrupted" in data
            or data.get("owner_prepare_after") != (claimed_at + _OWNER_PREPARE_DELAY).isoformat()):
        return
    if server_delay:
        if phase != "http_error_5xx":
            return
        after = max(after, failed_at + timedelta(minutes=30))
    if server_delay and data.get("owner_prepare_attempts") == 1:
        # Переносим только уже разрешённую вторую попытку. За сроком
        # материала она не состоится, даже если сам запрос был долгим.
        record.details = {**data, "owner_prepare_after": after.isoformat()}
    elif data.get("owner_prepare_attempts") == 2 and after < _stamp(data["deadline_at"]):
        record.details = {**data, "owner_prepare_interrupted": phase,
                          "owner_prepare_after": after.isoformat()}


def owner_preparation_due(
    session: Session, raw_id: int, *, now: datetime, claim: bool = False,
    quota_reserve: bool = False, primary_paused: bool = False,
) -> bool:
    """Limit independent review attempts without consuming primary or fallback slots."""
    if is_terminal_blocked(session, raw_id, now=now):
        return False
    record = _read_record(session, raw_id)
    if record is None or record.details.get("next_action") != "owner_prepare":
        return not quota_reserve  # Вне маршрута черновиков резерва нет.
    data = record.details
    attempts = data.get("owner_prepare_attempts", 0)
    retry = (data.get("owner_prepare_interrupted") in _OWNER_RETRY_PHASES
             and data.get("raw_item_id") == raw_id and data.get("state") == "waiting")
    # Длинная квота во второй попытке не выдаёт третью попытку Gemini.
    # Для GPT ниже обязательны активная пауза и совпадение обеих версий.
    if type(attempts) is not int or not 0 <= attempts < (3 if retry or quota_reserve else 2):
        return False
    if quota_reserve or "owner_gemini_until" in data:
        # В паузу Gemini резерву доступна вторая проверка после долгой
        # квоты или третья после двух подтверждённых технических сбоев.
        try:
            until = _stamp(data.get("owner_gemini_until"))
            after = _stamp(data.get("owner_prepare_after"))
        except (TypeError, ValueError):
            return False
        quota = attempts == 1 and "owner_prepare_interrupted" not in data and until > after
        urgent = (attempts == 1 and until == after
                  and "owner_prepare_interrupted" not in data
                  and isinstance(data.get("owner_quota_version"), str)
                  and data.get("owner_first_5xx_version") == data["owner_quota_version"]
                  and after + RESERVE_MIN_REMAINING > _stamp(data["deadline_at"]))
        delayed = (attempts == 2 and until == after
                   and data.get("owner_prepare_interrupted") == "http_error_5xx"
                   and isinstance(data.get("owner_quota_version"), str)
                   and data.get("owner_first_5xx_version") == data["owner_quota_version"])
        repeated_quota = (
            attempts == 2 and quota_reserve and until > after
            and "owner_prepare_interrupted" not in data
            and isinstance(data.get("owner_quota_version"), str)
            and data["owner_quota_version"] in (
                data.get("owner_first_quota_version"), data.get("owner_first_5xx_version"))
        )
        # Новый сбор после двух задержек может начаться позже получаса.
        # Только при новой паузе Gemini делим оставшуюся третью попытку с GPT.
        interrupted_again = (delayed and quota_reserve and primary_paused
                             and until <= now < until + _OWNER_PREPARE_DELAY)
        if (not (quota or delayed or repeated_quota or urgent)
                or data.get("state") != "waiting" or data.get("raw_item_id") != raw_id
                or not _validate(data) or (delayed and after >= _stamp(data["deadline_at"]))
                or now < after - _OWNER_PREPARE_DELAY
                or ((now < until) != quota_reserve and not interrupted_again)):
            return False
    if attempts and not quota_reserve:
        try:
            if now < _stamp(data.get("owner_prepare_after")):
                return False
        except (TypeError, ValueError):
            return False
    if claim:
        claimed = dict(data)
        claimed.pop("owner_gemini_until", None)
        claimed.pop("owner_quota_version", None)
        if attempts != 1:
            claimed.pop("owner_first_5xx_version", None)
            claimed.pop("owner_first_quota_version", None)
        record.details = {**claimed, "owner_prepare_attempts": attempts+1,
                          "owner_prepare_after": (now + _OWNER_PREPARE_DELAY).isoformat()}
    return True


def _restore_unqueued_utility(
    session: Session, record: SchedulerRun, *, now: datetime,
) -> None:
    """Repair a false utility hold while the original package remains safe to use."""
    data = record.details
    raw_id = data.get("raw_item_id")
    if (type(raw_id) is not int or data.get("lifecycle_root_raw_id")
            or data.get("replacement_raw_item_id")
            or not isinstance(data.get("deadline_at"), str)
            or not _validate({**data, "state": "waiting", "next_action": "owner_approval",
                             "next_attempt_at": data["deadline_at"]})
            or now >= _stamp(data["deadline_at"])):
        return
    try:
        raw, source, run, post = _objects(session, raw_id)
        fresh = _fresh(raw, source, now)
    except ValueError:
        return
    old = run.outcome.get("_lifecycle_block") if run is not None else None
    if (run is None or post is None or post.status != "blocked"
            or run.outcome.get("status") != "blocked"
            or run.outcome.get("reason") != "lifecycle_separate_publication_approval_required"
            or not isinstance(old, dict)
            or old.get("policy_version") != POLICY_VERSION
            or data.get("fingerprints", {}).get(str(raw_id)) != _fingerprint(raw)
            or fresh.action != "keep"):
        return
    previous_status, reason = old.get("previous_status"), old.get("previous_reason")
    ready = (
        previous_status == "ready" and data.get("delivery_attempts") == 0
        and _ready_official_water(raw, source, run, post, reason, now=now)
    )
    if not ready and (
        previous_status != "human_review" or not _reviewable_utility(source, run, post, reason)
    ):
        return
    if session.scalar(select(Submission.id).where(
        Submission.kind == "owner_editorial_review",
        Submission.payload["raw_item_id"].as_integer() == raw_id,
    ).limit(1)) is not None:
        return
    outcome = {key: value for key, value in run.outcome.items() if key != "_lifecycle_block"}
    post.status = "ready" if ready else "human_review"
    archive_key = "_recovered_ready_hold" if ready else "_recovered_owner_hold"
    run.outcome = {**outcome, "status": post.status, "reason": reason, archive_key: old}
    if ready:
        _set(record, now=now, state="ready", action="deliver",
             reason="reviewed_ready", next_at=now)
    else:
        _wait_for_owner(record, now=now)
    record.finished_at = None


def _reopen_unexpired_road_work(
    session: Session, record: SchedulerRun, *, now: datetime,
) -> None:
    """Archive one provably premature rejection before any delivery or owner action."""
    from relocant_media.ai.package import (
        EditorialPackage,
        canonical_json,
        context_sha256,
        draft_sha256,
        package_coverage_reason,
    )
    from relocant_media.domain.dedup import event_key
    from relocant_media.services.editorial import (
        _candidate,
        _document,
        _event_items,
        _snapshot_member,
    )

    lock_editorial_city(session, record.city)
    session.refresh(record)
    data = record.details
    raw_id = data.get("raw_item_id")
    if (record.status != "blocked" or data.get("state") != "blocked"
            or data.get("reason") != "draft_coverage_ungrounded" or record.city != "belgrade"
            or type(raw_id) is not int or data.get("replacement_raw_item_id") is not None
            or data.get("lifecycle_root_raw_id") is not None or "road_work_reopened_at" in data
            or data.get("attempts") != 1 or data.get("fallback_attempts") != 0
            or data.get("delivery_attempts") != 0 or data.get("attempt_records")
            or not _validate({**data, "state": "waiting", "next_action": "prepare",
                              "next_attempt_at": now.isoformat()})
            or now >= _stamp(data["deadline_at"])):
        return
    try:
        raw, source, run, post = _objects(session, raw_id)
        if (source.id != SECRETARIAT_SOURCE_ID or source.ownership != "official"
                or not source.enabled or not source.auto_publish or source.high_risk
                or not match_bgsaobracaj_notice(raw.url)
                or data.get("fingerprints", {}).get(str(raw_id)) != _fingerprint(raw)
                or _fresh(raw, source, now).action != "keep"
                or run is None or run.delivery_status != "pending" or _has_receipt(run, post)
                or post is None or post.status != "blocked" or post.category != "transport"
                or run.outcome.get("status") != "blocked"
                or run.outcome.get("reason") != "lifecycle_draft_coverage_ungrounded"
                or {key for key in run.outcome if key.startswith("_")} != {
                    "_package", "_package_sha256", "_lifecycle_block",
                }):
            return
        block = run.outcome["_lifecycle_block"]
        if (not isinstance(block, dict) or block.get("policy_version") != POLICY_VERSION
                or block.get("previous_status") != "human_review"
                or block.get("previous_reason") != "draft_coverage_ungrounded"):
            return
        payload = canonical_json(run.outcome["_package"])
        if hashlib.sha256(payload.encode()).hexdigest() != run.outcome["_package_sha256"]:
            return
        package = EditorialPackage.model_validate_json(payload)
        current_evidence = _document(raw).model_dump(mode="json")
        if (package.version != 2 or package.event is None or package.city != source.city
                or package.event.event_key != event_key(_candidate(raw))
                or (package.raw_item_id, package.source_id, package.article_id)
                    != (raw_id, raw.source_id, raw.external_id)
                or package.evidence.model_dump(mode="json") != current_evidence
                or package.outcome.ranking.category != "transport"
                or (post.title, post.body) != (
                    package.outcome.draft.title, package.outcome.draft.body)
                or package_coverage_reason(package) != "draft_coverage_ungrounded"):
            return
        blocked_at = _stamp(block["at"])
        facts = next(review for review in package.reviews if review.role == "facts")
        utility = next(review for review in package.reviews if review.role == "utility")
        expired_flags = {"expired_event", "истёкший срок события", "истекший срок события"}
        if (facts.verdict != "hold" or set(facts.flags) != {
                "expired_event", "draft_coverage_ungrounded",
        } or utility.verdict not in {"hold", "reject"} or not utility.flags
                or not {flag.casefold() for flag in utility.flags} <= expired_flags
                or any(not review.live_source_checked
                 or review.reviewed_at > blocked_at
                 or review.context_sha256 != context_sha256(package)
                 or review.draft_sha256 != draft_sha256(package.outcome.draft)
                 for review in package.reviews)
                or blocked_at > now):
            return
        members = _event_items(session, anchor=raw, anchor_source=source)
        exact = [_snapshot_member(member, policy) for member, policy in members]
        if (len(exact) != 1 or run.evidence.get("documents") != exact
                or [doc.model_dump(mode="json") for doc in package.event.documents] != exact):
            return
        if not any(window["status"] in {"active", "upcoming"}
                   for clause in road_work_context((package.evidence,), now, None)
                   for window in cast(list[dict[str, str]], clause["windows"])):
            return
    except (KeyError, StopIteration, TypeError, ValueError):
        return
    if (session.scalar(select(Submission.id).where(
            Submission.kind == "owner_editorial_review",
            Submission.payload["raw_item_id"].as_integer() == raw_id,
        ).limit(1)) is not None or session.scalar(select(SourceRevision.id).where(
            SourceRevision.raw_item_id == raw_id,
        ).limit(1)) is not None):
        return
    _set(record, now=now, state="waiting", action="prepare", next_at=now,
         reason="unexpired_road_work_review_reopened", road_work_reopened_at=now.isoformat(),
         attempt_records=[{**_attempt_archive(run, now), "post_id": post.id}])
    record.finished_at = None
    session.delete(run)


def _new_place_for_date_hold(
    session: Session, raw: RawItem, source: Source, run: EditorialRun, post: Post,
) -> dict[str, Any] | None:
    from relocant_media.ai.package import EditorialPackage, canonical_json
    from relocant_media.domain.dedup import event_key
    from relocant_media.services.editorial import (
        _candidate,
        _document,
        _event_items,
        _snapshot_member,
    )
    from relocant_media.services.event_place import resolve_saved_event_place

    block = run.outcome.get("_lifecycle_block")
    if (source.source_type != "news_media" or post.status != "blocked"
            or post.category not in {"events", "culture", "sport"}
            or run.delivery_status != "pending" or _has_receipt(run, post)
            or run.outcome.get("status") != "blocked"
            or run.outcome.get("reason") != "lifecycle_fallback_deadline_exceeded"
            or {key for key in run.outcome if key.startswith("_")} != {
                "_lifecycle_block", "_package", "_package_sha256",
            } or not isinstance(block, dict) or block.get("policy_version") != POLICY_VERSION
            or block.get("previous_status") != "human_review"
            or block.get("previous_reason") != draft_date_reason(post.title, post.body)
            or block.get("previous_reason") != "draft_requires_absolute_event_date"):
        return None
    payload = canonical_json(run.outcome["_package"])
    if hashlib.sha256(payload.encode()).hexdigest() != run.outcome["_package_sha256"]:
        return None
    package = EditorialPackage.model_validate_json(payload)
    if (package.version != 2 or package.event is None or package.city != source.city
            or (package.raw_item_id, package.source_id, package.article_id)
            != (raw.id, raw.source_id, raw.external_id)
            or package.event.event_key != event_key(_candidate(raw))
            or package.evidence.model_dump(mode="json") != _document(raw).model_dump(mode="json")
            or package.outcome.ranking.category != post.category
            or (package.outcome.draft.title, package.outcome.draft.body) != (post.title, post.body)
            or package.presentation is not None and package.presentation.event_place is not None):
        return None
    members = _event_items(session, anchor=raw, anchor_source=source)
    previously_reviewed = {
        doc.raw_item_id: doc.model_dump(mode="json") for doc in package.event.documents
    }
    current = {item.id: _snapshot_member(item, policy) for item, policy in members}
    if (run.evidence.get("documents") != list(previously_reviewed.values())
            or any(current.get(key) != value for key, value in previously_reviewed.items())):
        return None
    official = next(((item, policy) for item, policy in members if policy.ownership == "official"),
                    None)
    if official is None or official[0].id in previously_reviewed:
        return None
    place, _ = official
    return resolve_saved_event_place(
        session, _document(place), [item.id for item, _ in members],
        profile=load_city_profile(source.city),
    )


def _reissue_unattempted_event_fallback(
    session: Session, record: SchedulerRun, *, now: datetime,
) -> None:
    """Одна выдача оставшейся попытки GPT для будущего события с проверенной картой."""
    from relocant_media.services.event_place import event_occurrences, resolve_saved_event_place

    data = record.details
    raw_id = data.get("raw_item_id")
    if (type(raw_id) is not int or data.get("lifecycle_root_raw_id")
            or data.get("replacement_raw_item_id") or "fallback_reissued_at" in data
            or data.get("fallback_attempts") != 0 or data.get("attempts") != PRIMARY_ATTEMPTS
            or not _validate({**data, "state": "waiting_fallback", "next_action": "fallback",
                              "next_attempt_at": now.isoformat()})):
        return
    previous_deadline = _stamp(data["fallback_deadline_at"])
    material_deadline = _stamp(data["deadline_at"])
    if not previous_deadline <= now < material_deadline:
        return
    try:
        raw, source, run, post = _objects(session, raw_id)
        if (not source.enabled or not source.auto_publish or source.high_risk
                or data.get("fingerprints", {}).get(str(raw_id)) != _fingerprint(raw)
                or _fresh(raw, source, now).action != "keep"):
            return
        archive = list(data.get("attempt_records", []))
        if source.ownership == "official" and run is None and post is None:
            place = resolve_saved_event_place(
                session, EvidenceDocument.model_validate(raw, from_attributes=True), [raw_id],
                profile=load_city_profile(source.city),
            )
        elif (source.ownership == "media" and source.city == record.city and run is not None
                and post is not None and len(archive) < PRIMARY_ATTEMPTS
                and data.get("delivery_attempts") == 0):
            place = _new_place_for_date_hold(session, raw, source, run, post)
        else:
            return
        if place is None:
            return
        start = min(_stamp(slot["starts_at"]) for slot in event_occurrences(place))
    except (OSError, ValueError, KeyError, TypeError):
        return
    deadline = min(material_deadline, start, now + FALLBACK_WAIT)
    if deadline <= now or session.scalar(select(Submission.id).where(
        Submission.kind == "owner_editorial_review",
        Submission.payload["raw_item_id"].as_integer() == raw_id,
    ).limit(1)) is not None:
        return
    if run is not None and post is not None:
        archive.append({**_attempt_archive(run, now), "post_id": post.id})
        session.delete(run)
    _set(record, now=now, state="waiting_fallback", action="fallback", next_at=now,
         reason="verified_event_fallback_reissued", fallback_deadline_at=deadline.isoformat(),
         fallback_reissued_at=now.isoformat(),
         fallback_event_starts_at=start.isoformat(),
         attempt_records=archive,
         previous_fallback_deadline_at=previous_deadline.isoformat())
    record.finished_at = None


def _recover_official_review_after_format_error(
    session: Session, record: SchedulerRun, *, now: datetime,
) -> bool:
    """Один повтор и одно действующее окно для оставшейся попытки GPT."""
    data = record.details
    raw_id = data.get("raw_item_id")
    recovered_at = data.get("review_format_recovered_at")
    last_error = data.get("last_error_type")
    first_recovery = recovered_at is None
    error_types = {"StructuredOutputError"} if first_recovery else _MODEL_ERRORS
    if (type(raw_id) is not int or data.get("lifecycle_root_raw_id")
            or data.get("replacement_raw_item_id") or "fallback_reissued_at" in data
            or not isinstance(last_error, str) or last_error not in error_types
            or data.get("attempts") != _primary_attempt_limit(data)
            or data.get("fallback_attempts") != 0
            or data.get("delivery_attempts") != 0 or data.get("audit_attempts") != 0
            or data.get("attempt_records")
            or not _validate({**data, "state": "waiting_fallback", "next_action": "fallback",
                              "next_attempt_at": now.isoformat()})):
        return False
    try:
        previous_deadline = _stamp(data["fallback_deadline_at"])
        hard_deadline = _stamp(data["deadline_at"])
        if not previous_deadline <= now < hard_deadline:
            return False
        if not first_recovery and not previous_deadline <= _stamp(recovered_at) <= now:
            return False
        raw, source, run, post = _objects(session, raw_id)
        if (run is not None or post is not None or source.city != "belgrade"
                or not source.enabled or not source.auto_publish or source.high_risk
                or source.ownership != "official"
                or data.get("fingerprints", {}).get(str(raw_id)) != _fingerprint(raw)
                or _fresh(raw, source, now).action != "keep"):
            return False
        service_notice = (
            source.id == "city_beograd_news"
            and local_utility_notice(source.id, raw.url, raw.title, raw.body)
            or source.id == SECRETARIAT_SOURCE_ID and match_bgsaobracaj_notice(raw.url)
        )
    except (ValueError, KeyError, TypeError):
        return False
    if not service_notice or session.scalar(select(Submission.id).where(
        Submission.kind == "owner_editorial_review",
        Submission.payload["raw_item_id"].as_integer() == raw_id,
    ).limit(1)) is not None:
        return False
    if first_recovery:
        _set(record, now=now, state="waiting", action="retry_prepare", next_at=now,
             reason=_REVIEW_FORMAT_RECOVERY, review_format_recovered_at=now.isoformat())
    else:
        deadline = min(hard_deadline, now + FALLBACK_WAIT)
        _set(record, now=now, state="waiting_fallback", action="fallback", next_at=now,
             reason="official_review_fallback_reissued", fallback_reissued_at=now.isoformat(),
             previous_fallback_deadline_at=previous_deadline.isoformat(),
             fallback_deadline_at=deadline.isoformat())
    record.finished_at = None
    return True


def _adopt_visible_water_date(session: Session, record: SchedulerRun, *, now: datetime) -> bool:
    """Сохранить прежний бюджет, если в непроверенном источнике появилась только его дата."""
    data = record.details
    raw_id = data.get("raw_item_id")
    if (type(raw_id) is not int or data.get("lifecycle_root_raw_id")
            or data.get("replacement_raw_item_id")):
        return False
    action = data.get("next_action")
    if data.get("state") == "blocked" and data.get("reason") == "source_or_evidence_changed":
        history = data.get("history")
        previous = history[-2] if isinstance(history, list) and len(history) >= 2 else None
        if not isinstance(previous, dict) or previous.get("state") != "waiting":
            return False
        action = previous.get("next_action")
    elif data.get("state") != "waiting":
        return False
    if (action not in {"prepare", "retry_prepare"}
            or not _validate({**data, "state": "waiting", "next_action": action,
                              "next_attempt_at": now.isoformat()})
            or data["attempts"] >= PRIMARY_ATTEMPTS or data["fallback_attempts"]
            or data["delivery_attempts"] or now >= _stamp(data["deadline_at"])):
        return False
    try:
        raw, source, run, post = _objects(session, raw_id)
        if (run is not None or post is not None or source.city != "belgrade"
                or source.id != "city_beograd_news" or source.ownership != "official"
                or not source.enabled or not source.auto_publish or source.high_risk
                or not is_city_water_bulletin(raw.url, raw.title)
                or raw.published_at is None or raw.published_at_precision != "day"):
            return False
        date_text, separator, previous_body = raw.body.partition("\n\n")
        old = data.get("fingerprints", {}).get(str(raw_id))
        if (not separator or not previous_body or old != _fingerprint(raw, body=previous_body)
                or date_text != _now(raw.published_at).astimezone(BELGRADE_TZ).strftime("%d.%m.%Y.")
                or _fresh(raw, source, now).action != "keep"):
            return False
        snapshot = session.get(RawItemMediaSnapshot, raw_id)
        if snapshot is None or snapshot.source_page != raw.url or not snapshot.source_html:
            return False
        encoded = snapshot.source_html.encode()
        if (len(encoded) != snapshot.source_html_bytes
                or hashlib.sha256(encoded).hexdigest() != snapshot.source_html_sha256):
            return False
        config = load_source_file(DEFAULT_CITIES_ROOT / "belgrade/sources/city_beograd_news.yaml")
        live = parse_beograd_article(snapshot.source_html, config, raw.url)
        if (live.external_id, live.title, live.body, live.published_at) != (
            raw.external_id, raw.title, raw.body, raw.published_at,
        ):
            return False
    except (OSError, KeyError, TypeError, ValueError):
        return False
    if session.scalar(select(Submission.id).where(
        Submission.kind == "owner_editorial_review",
        Submission.payload["raw_item_id"].as_integer() == raw_id,
    ).limit(1)) is not None or session.scalar(select(SourceRevision.id).where(
        SourceRevision.raw_item_id == raw_id,
    ).limit(1)) is not None:
        return False
    next_at = _stamp(data["next_attempt_at"]) if data.get("state") == "waiting" else now
    history = list(data.get("evidence_refreshes", []))
    history.append({"at": now.isoformat(), "raw_item_id": raw_id, "previous_sha256": old})
    _set(record, now=now, state="waiting", action=action, next_at=next_at,
         reason="visible_publication_date_verified",
         fingerprints={**data["fingerprints"], str(raw_id): _fingerprint(raw)},
         evidence_refreshes=history[-MAX_HISTORY:])
    record.finished_at = None
    return True


def _same_public_media(session: Session, raw: RawItem, source: Source, run: EditorialRun) -> bool:
    """Для объединённого сюжета сверяем весь состав и тексты, включая связанные СМИ."""
    from relocant_media.services.editorial import _document, _event_items, _snapshot_member

    snapshots = run.evidence.get("documents")
    if not isinstance(snapshots, list) or not snapshots:
        return False
    members = ([(raw, source)] if len(snapshots) == 1 else
               _event_items(session, anchor=raw, anchor_source=source))
    return (len(snapshots) == len(members) and all(
        policy.city == "belgrade" and policy.enabled and policy.ownership == "media"
        and policy.source_type == "news_media" and policy.auto_publish and not policy.high_risk
        and public_article((_document(item),)) is not None
        and snapshot == _snapshot_member(item, policy)
        for snapshot, (item, policy) in zip(snapshots, members, strict=True)
    ))


def _first_reserve_rejection(
    session: Session, record: SchedulerRun, raw: RawItem, source: Source,
    run: EditorialRun, post: Post | None, now: datetime,
) -> bool:
    """Первое решение отбора открытой статьи, когда основной разбор не дал решения."""
    data = record.details
    outcome = run.outcome
    if (source.city != "belgrade" or source.ownership != "media"
            or source.source_type != "news_media" or data["raw_item_id"] != raw.id
            or data["reason"] != "attempt_completed" or data["attempts"] >= PRIMARY_ATTEMPTS
            or data["delivery_attempts"] or data["audit_attempts"] or data["rejection_audits"]
            or any(data.get(key) for key in (
                "attempt_records", "rejection_review", "rejection_review_history",
                "unconfirmed_rejection_fallback", "replacement_raw_item_id",
                "lifecycle_root_raw_id", "flight_review_attempts", "first_reserve_rejection_at"))
            or outcome.get("status") != "skipped" or outcome.get("reason") != "ranking_rejected"
            or any(outcome.get(k) is not None for k in ("draft", "claims", "verification"))
            or run.staging_message_id is not None
            or not _retry_snapshot_allowed(session, raw, source, run, post, data, now=now)
            or not _same_public_media(session, raw, source, run)
            or any(r.payload.get("raw_item_id") == raw.id for r in _owner_reviews(session))):
        return False
    try:
        ranking = RankingResult.model_validate(outcome.get("ranking"))
    except ValueError:
        return False
    return (not ranking.should_process and ranking.selection is None
            and ranking.category in AUTO_PUBLISH_CATEGORIES)


def _refresh(session: Session, raw_id: int, now: datetime) -> SchedulerRun:
    raw, source, run, post = _objects(session, raw_id)
    record = _record(session, raw, source, now)
    if _published(run, post):
        _set(record, now=now, state="published", action=None, reason="telegram_receipt_confirmed")
        return record
    if record.details.get("state") in TERMINAL_STATES:
        return record
    if not _validate(record.details):
        _block(session, record, run, post, now=now, reason="invalid_lifecycle_state")
        return record
    if _unsafe_delivery(run, post):
        _block(session, record, run, post, now=now, reason="delivery_reconciliation_required")
        return record
    if run and run.outcome.get("reason") == SOURCE_REPLACED_REASON:
        target_id = run.outcome.get("replacement_raw_item_id")
        if type(target_id) is int and target_id != raw_id:
            inherit_lifecycle(session, raw_id, target_id, now=now)
            return _refresh(session, target_id, now)
        _block(session, record, run, post, now=now, reason="invalid_source_replacement")
        return record
    changed = record.details.get("fingerprints", {}).get(str(raw_id)) != _fingerprint(raw)
    if not source.enabled or (changed and not _adopt_visible_water_date(session, record, now=now)):
        _block(session, record, run, post, now=now, reason="source_or_evidence_changed")
        return record
    try:
        fresh = _fresh(raw, source, now)
    except ValueError:
        _block(session, record, run, post, now=now, reason="invalid_publication_time")
        return record
    if fresh.action == "discard":
        _block(session, record, run, post, now=now, reason=fresh.reason)
        return record
    if now >= _stamp(record.details["deadline_at"]):
        _block(session, record, run, post, now=now, reason="material_deadline_exceeded")
        return record
    if record.details["state"] == "processing":
        if now >= _stamp(record.details["attempt_deadline_at"]):
            if record.details.get("attempt_kind") in {"delivery", "owner_delivery"}:
                delivery_failure(session, raw_id, "AttemptInterrupted", now=now)
                return record
            return after_error(session, raw_id, "AttemptInterrupted", now=now)
        return record
    if (record.details["state"] == "waiting_fallback"
            and session.info.get(_QUEUED_FALLBACK_SCOPE) != raw_id
            and now >= _stamp(record.details["fallback_deadline_at"])):
        if not _resume_expired_reserve(session, record, raw, source, run, post, now):
            _block(session, record, run, post, now=now, reason="fallback_deadline_exceeded")
            return record
    if (fresh.action == "keep" and fresh.event_expires_at is not None
            and source.ownership == "media" and source.source_type == "news_media"):
        sweep_cache = cast(_SweepCache | None, session.info.get("material_lifecycle_cache"))
        if sweep_cache is not None:
            sweep_cache.media_event_ends[raw_id] = fresh.event_expires_at
    owner_approved = _owner_approved(session, raw_id, run)
    ranking = (run.outcome if run else {}).get("ranking")
    category = str(ranking.get("category", "")).strip().lower() if isinstance(ranking, dict) else ""
    if not owner_approved and run is not None and post is not None:
        _allow_owner_response(session, record, raw, source, run, category=category,
                              now=now, fresh=fresh)
    if (not owner_approved and run is not None and post is not None
            and _media_owner_route(session, record, raw, source, run, post,
                                   category=category, now=now, fresh=fresh)):
        return record
    if (not owner_approved and run is not None and post is not None
            and run.outcome.get("status") == post.status == "human_review"
            and _reviewable_utility(source, run, post, run.outcome.get("reason"))):
        _wait_for_owner(record, now=now)
        return record
    ready_water = (
        category == "utilities" and run is not None and post is not None
        and run.outcome.get("status") == post.status == "ready"
        and _ready_official_water(raw, source, run, post, run.outcome.get("reason"), now=now)
    )
    if not owner_approved and (source.high_risk or not source.auto_publish
            or category in HIGH_RISK_CATEGORIES
            or category and category not in AUTO_PUBLISH_CATEGORIES and not ready_water):
        _block(session, record, run, post, now=now, reason="separate_publication_approval_required")
        return record
    coverage_reason = None if ready_water else _stored_coverage_reason(run)
    if coverage_reason == "independent_sensitivity_review_required":
        # Only an already prepared official owner draft may wait for an exact decision.
        # A new independent risk finding alone never authorizes this route or delivery.
        if (not owner_approved and run is not None and source.ownership == "official"
                and run.outcome.get("reason") == "package_requires_review"
                and _manual_draft_route(session, record, run, post, now=now, fresh=fresh)):
            return record
        if not owner_approved:
            _block(session, record, run, post, now=now,
                   reason="separate_publication_approval_required")
            return record
    elif coverage_reason is not None:
        _block(session, record, run, post, now=now, reason=coverage_reason)
        return record
    if run is None:
        from relocant_media.services.editorial import _reviewed_event_match

        cache = cast(_SweepCache | None, session.info.get("material_lifecycle_cache"))
        match = _reviewed_event_match(session, anchor=raw, anchor_source=source, now=now,
                                     candidates=cache.reviewed_targets if cache else None,
                                     inputs=cache.reviewed_inputs if cache else None)
        if match is not None:
            target, proof = match
            reason = ("related_delivery_reconciliation_required"
                      if proof.kind == "delivery_reconciliation" else "event_duplicate_confirmed")
            record.details = {**record.details, "rejection_review": {
                "policy_version": "event-duplicate-review-v1", "kind": "deterministic_event",
                "raw_item_id": raw_id, "duplicate_of_raw_item": target.id,
                "decision": ("delivery_reconciliation" if proof.kind == "delivery_reconciliation"
                             else "confirm_rejection"),
                "basis": proof.kind, "context_sha256": proof.context_sha256,
                "reviewed_at": now.isoformat()}}
            _block(session, record, run, post, now=now, reason=reason)
            return record
        if fresh.action == "hold" and record.details["next_action"] == "prepare":
            _set(record, now=now, state="waiting", action="retry_prepare",
                 reason=fresh.reason, next_at=now+RETRY_DELAY)
        return record
    outcome = run.outcome
    if owner_approved:
        if record.details["next_action"] != "owner_delivery":
            _set(record, now=now, state="waiting", action="owner_delivery",
                 reason="explicit_owner_approval", next_at=now)
    elif outcome.get("status") == "ready":
        if record.details["next_action"] != "deliver":
            _set(record, now=now, state="ready", action="deliver",
                 reason="reviewed_ready", next_at=now)
    elif _manual_draft_route(session, record, run, post, now=now, fresh=fresh):
        return record
    elif record.details["next_action"] in {"retry_prepare", "repair", "fallback"}:
        return record
    elif outcome.get("status") in {"skipped", "blocked"}:
        if post is None and record.details["next_action"] == "audit_rejection":
            return record
        if (record.details.get("attempt_kind") == "fallback"
                and record.details["fallback_attempts"] == FALLBACK_ATTEMPTS):
            if _first_reserve_rejection(session, record, raw, source, run, post, now):
                _set(record, now=now, state="waiting", action="audit_rejection",
                     reason="rejection_requires_audit", next_at=now,
                     first_reserve_rejection_at=now.isoformat())
                return record
            _block(session, record, run, post, now=now, reason="fallback_editorial_rejection")
        elif post is None and record.details["audit_attempts"] < AUDIT_ATTEMPTS:
            _set(record, now=now, state="waiting", action="audit_rejection",
                 reason="rejection_requires_audit", next_at=now)
        elif post is None:
            _unconfirmed_rejection_fallback(session, record, run, post, now)
        else:
            _block(session, record, run, post, now=now, reason="repeated_editorial_rejection")
    elif outcome.get("status") == "human_review":
        if record.details["next_action"] not in {"repair", "fallback"}:
            if record.details["attempts"] < PRIMARY_ATTEMPTS:
                _set(record, now=now, state="waiting", action="repair",
                     reason=str(outcome.get("reason", "technical_review_hold")),
                     next_at=now+RETRY_DELAY)
            else:
                _fallback_or_block(session, record, run, post, now)
    else:
        _block(session, record, run, post, now=now, reason="unknown_editorial_state")
    return record


def lifecycle_state(session: Session, raw_id: int, *, now: datetime) -> dict[str, Any]:
    return dict(_refresh(session, raw_id, _now(now)).details)


def _reviewed_refusal_matches(
    session: Session, raw: RawItem, source: Source, data: dict[str, Any], now: datetime,
    *, repeated: bool = False,
) -> bool:
    """Сверяем архив GPT и, при повторном отказе, оба решения по одной статье."""
    from relocant_media.ai.rejection_review import RejectionReview
    from relocant_media.services.editorial import _document
    from relocant_media.services.gpt_fallback import _registered_public, _registry
    from relocant_media.services.material_lifecycle_runtime import retry_review

    archive = data.get("attempt_records")
    if (data.get("raw_item_id") != raw.id or data.get("rejection_justified") is not False
            or data.get("rejection_audits") != (2 if repeated else 1)
            or not data.get("first_reserve_rejection_at")
            or data.get("fallback_attempts") != 1 or data.get("delivery_attempts") != 0
            or data.get("attempt_kind") != ("rejection_audit" if repeated else "primary")
            or (not repeated and data.get("attempts") != PRIMARY_ATTEMPTS)
            or any(k in data for k in ("selection_retry_after_5xx_at", "review_format_recovered_at",
                                       "reviewed_citation_retry_at", "replacement_raw_item_id",
                                       "lifecycle_root_raw_id"))
            or not isinstance(archive, list) or len(archive) != 1
            or not isinstance(archive[0], dict)
            or not isinstance(archive[0].get("outcome"), dict)
            or not isinstance(archive[0].get("evidence"), dict) or archive[0].get("post_id")
            or not _registered_public(raw, source, _registry().get(source.id))):
        return False
    previous = EditorialRun(raw_item_id=raw.id, delivery_status="pending",
                            outcome=archive[0]["outcome"], evidence=archive[0]["evidence"])
    outcome = previous.outcome
    if (outcome.get("status") != "skipped" or outcome.get("reason") != "ranking_rejected"
            or any(outcome.get(k) is not None for k in ("draft", "claims", "verification"))
            or not _retry_snapshot_allowed(session, raw, source, previous, None, data, now=now)
            or not _same_public_media(session, raw, source, previous)
            or any(r.payload.get("raw_item_id") == raw.id for r in _owner_reviews(session))):
        return False
    review = retry_review(session, source.city, raw.id)
    if not review or review.profile_sha256 != load_city_profile(source.city).sha256:
        return False
    try:
        rank = RankingResult.model_validate(outcome.get("ranking"))
    except ValueError:
        return False
    if (rank.should_process or rank.selection is not None
            or review.reviewed_category != rank.category
            or review.article_sha256 != hashlib.sha256(
                _document(raw).model_dump_json().encode()).hexdigest()):
        return False
    if not repeated:
        return True
    history = data.get("rejection_review_history", [])
    _, _, run, post = _objects(session, raw.id)
    if (data.get("audit_attempts") != AUDIT_ATTEMPTS or "reviewed_retry_at" in data
            or data.get("attempts") not in (1, PRIMARY_ATTEMPTS)
            or not isinstance(history, list) or len(history) != 2
            or run is None or run.staging_message_id is not None
            or run.outcome.get("status") != "skipped"
            or run.outcome.get("reason") != "ranking_rejected"
            or any(run.outcome.get(k) is not None for k in ("draft", "claims", "verification"))
            or not _retry_snapshot_allowed(session, raw, source, run, post, data, now=now)
            or not _same_public_media(session, raw, source, run)):
        return False
    try:
        first = RejectionReview.model_validate_json(json.dumps(history[0]))
        second_rank = RankingResult.model_validate(run.outcome.get("ranking"))
    except ValueError:
        return False
    return (not second_rank.should_process and second_rank.selection is None
            and second_rank.category == rank.category == first.reviewed_category
            and first.raw_item_id == raw.id and first.article_sha256 == review.article_sha256
            and first.profile_sha256 == review.profile_sha256
            and first.context_sha256 != review.context_sha256
            and first.decision == "retry_processing"
            and first.criterion == review.criterion == "unsupported_rejection"
            and bool(first.reader_case and review.reader_case))


def _retry_interrupted_selection(
    session: Session, record: SchedulerRun, run: EditorialRun | None, post: Post | None,
    now: datetime,
) -> bool:
    """Исправить привязку цитаты после сбоя или опровержения отказа, без второго GPT."""
    from relocant_media.ai.selection import selection_reason
    from relocant_media.services.editorial import _document
    from relocant_media.services.gpt_fallback import _registered_public, _registry
    from relocant_media.services.material_lifecycle_runtime import retry_review
    from relocant_media.services.policy_reassessment import eligible_policy_reassessment

    data = record.details
    if (run is None or record.city != "belgrade"
            or data.get("primary_5xx") is not True and data.get("rejection_justified") is not False
            or data["attempts"] != PRIMARY_ATTEMPTS or data["fallback_attempts"] != 1
            or data["delivery_attempts"] or data.get("raw_item_id") != run.raw_item_id
            or data.get("attempt_kind") not in {"primary", "fallback"}
            or data.get("state") not in {"processing", "waiting"}
            or any(k in data for k in ("selection_retry_after_5xx_at", "review_format_recovered_at",
                                       "reviewed_citation_retry_at", "reviewed_retry_at",
                                       "repeated_review_retry_at",
                                       "replacement_raw_item_id", "lifecycle_root_raw_id"))
            or run.outcome.get("reason") != "selection_ungrounded_evidence"
            or not isinstance(run.evidence.get("documents"), list)
            or len(run.evidence["documents"]) != 1
            or now + RETRY_DELAY + RESERVE_MIN_REMAINING > _stamp(data["deadline_at"])):
        return False
    raw, source, _, _ = _objects(session, run.raw_item_id)
    try:
        rank = RankingResult.model_validate(run.outcome.get("ranking"))
        document = _document(raw)
    except ValueError:
        return False
    if (source.ownership != "media" or source.source_type != "news_media"
            or public_article((document,)) is None
            or not _registered_public(raw, source, _registry().get(source.id))
            or not rank.should_process or not rank.selection
            or any((ref.source_id, ref.url) != (raw.source_id, raw.url)
                   for ref in rank.selection.evidence_refs)
            or selection_reason(rank, load_city_profile(source.city), (document,))
            != "selection_ungrounded_evidence"
            or not _retry_snapshot_allowed(session, raw, source, run, post, data, now=now)
            or any(r.payload.get("raw_item_id") == raw.id for r in _owner_reviews(session))
            or not eligible_policy_reassessment(session, raw.id, now=now)):
        return False
    if data.get("primary_5xx") is True:
        reason, stamp = "selection_retry_after_5xx", "selection_retry_after_5xx_at"
    else:
        review = retry_review(session, source.city, raw.id)
        if (not review or not data.get("attempt_records")
                or review.reviewed_category != rank.category
                or review.profile_sha256 != load_city_profile(source.city).sha256
                or review.article_sha256 != hashlib.sha256(
                    document.model_dump_json().encode()).hexdigest()):
            return False
        reason, stamp = "reviewed_citation_retry", "reviewed_citation_retry_at"
    _set(record, now=now, state="waiting", action="repair", next_at=now+RETRY_DELAY,
         reason=reason, retry_authorized=False, **{stamp: now.isoformat()})
    return True


def _media_resume_action(
    session: Session, raw: RawItem, source: Source, run: EditorialRun | None, post: Post | None,
    data: dict[str, Any], now: datetime,
) -> str | None:
    """Только техническая пауза или проверяемый отказ без черновика и доставки."""
    from relocant_media.services.editorial import _document
    from relocant_media.services.gpt_fallback import _registered_public, _registry
    from relocant_media.services.material_lifecycle_runtime import retry_review

    if (source.city != "belgrade" or source.ownership != "media"
            or source.source_type != "news_media" or not source.enabled or source.high_risk
            or not source.auto_publish or data.get("raw_item_id") != raw.id
            or data["attempts"] not in (1, PRIMARY_ATTEMPTS) or data["fallback_attempts"]
            or data["delivery_attempts"] or post is not None
            or data.get("rejection_justified") is True
            or any(data.get(k) for k in (
                "replacement_raw_item_id", "lifecycle_root_raw_id", "fallback_reply_lease",
                "flight_review", "flight_review_attempts", "fallback_reissued_at",
                "selection_retry_after_5xx_at", "review_format_recovered_at",
                "reviewed_retry_at", "reviewed_citation_retry_at", "repeated_review_retry_at"))
            or data.get("fingerprints", {}).get(str(raw.id)) != _fingerprint(raw)
            or not _registered_public(raw, source, _registry().get(source.id))
            or public_article((_document(raw),)) is None
            or any(r.payload.get("raw_item_id") == raw.id for r in _owner_reviews(session))):
        return None
    fresh = _fresh(raw, source, now)
    if (fresh.action != "keep" or now + RESERVE_MIN_REMAINING > _stamp(data["deadline_at"])
            or fresh.event_expires_at and now + RESERVE_MIN_REMAINING > fresh.event_expires_at):
        return None
    archive = data.get("attempt_records", [])
    if not isinstance(archive, list) or len(archive) + int(run is not None) > PRIMARY_ATTEMPTS:
        return None
    if not archive and run is None:
        return "retry_prepare" if not data["audit_attempts"] else None
    snapshots = []
    for item in archive:
        if (not isinstance(item, dict) or item.get("post_id")
                or not isinstance(item.get("outcome"), dict)
                or not isinstance(item.get("evidence"), dict)):
            return None
        snapshots.append(EditorialRun(raw_item_id=raw.id, delivery_status="pending",
                                      outcome=item["outcome"], evidence=item["evidence"]))
    if run is not None:
        snapshots.append(run)
    for snapshot in snapshots:
        result = snapshot.outcome
        if (result.get("status") != "skipped" or result.get("reason") != "ranking_rejected"
                or any(result.get(k) is not None for k in ("draft", "verification", "claims"))
                or snapshot.staging_message_id is not None
                or not _retry_snapshot_allowed(session, raw, source, snapshot, None, data, now=now)
                or not _same_public_media(session, raw, source, snapshot)):
            return None
        try:
            rank = RankingResult.model_validate(result.get("ranking"))
        except ValueError:
            return None
        if rank.should_process or rank.selection is not None:
            return None
    if (data.get("unconfirmed_rejection_fallback") is True
            and data.get("rejection_justified") is not False):
        if run is not None and data["audit_attempts"] < AUDIT_ATTEMPTS:
            return "audit_rejection"
        return None
    review = retry_review(session, source.city, raw.id)
    if (data.get("rejection_justified") is False and review is not None
            and review.profile_sha256 == load_city_profile(source.city).sha256
            and review.reviewed_category == rank.category
            and review.article_sha256 == hashlib.sha256(
                _document(raw).model_dump_json().encode()).hexdigest()):
        return "retry_prepare"
    return None


def _resume_expired_reserve(
    session: Session, record: SchedulerRun, raw: RawItem, source: Source,
    run: EditorialRun | None, post: Post | None, now: datetime,
) -> bool:
    data = record.details
    if ("media_resumed_at" in data or data.get("next_action") != "fallback"
            or data.get("reason") not in {
                "fallback_provider_quota_exceeded", "fallback_cycle_budget_exhausted",
                "primary_attempt_budget_exhausted", "rejection_not_justified",
                "rejection_audit_model_unavailable"}):
        return False
    if (data["reason"] == "primary_attempt_budget_exhausted"
            and not data.get("primary_resume_after") and data.get("primary_5xx") is not True):
        return False
    after = now
    for key in ("primary_resume_after", "interrupted_retry_at"):
        if data.get(key):
            after = max(after, _stamp(data[key]))
    action = _media_resume_action(session, raw, source, run, post, data, after)
    if not action:
        return False
    _set(record, now=now, state="waiting", action=action, reason="media_resumed_after_reserve",
         next_at=after, media_resumed_at=now.isoformat(), retry_authorized=False,
         media_resume_extra=action == "retry_prepare" and data["attempts"] == PRIMARY_ATTEMPTS)
    return True


def _fallback_or_block(session: Session, record: SchedulerRun, run: EditorialRun | None,
                       post: Post | None, now: datetime, *,
                       reason: str = "primary_attempt_budget_exhausted") -> None:
    if record.details.get("media_resumed_at"):
        _block(session, record, run, post, now=now, reason="media_reserve_retry_exhausted")
    elif record.details["fallback_attempts"] >= FALLBACK_ATTEMPTS:
        if _retry_interrupted_selection(session, record, run, post, now):
            return
        _block(session, record, run, post, now=now, reason="attempt_budget_exhausted")
    elif (record.details.get("review_format_recovered_at") is not None
          and _recover_official_review_after_format_error(session, record, now=now)):
        return
    else:
        deadline = min(_stamp(record.details["deadline_at"]), now+FALLBACK_WAIT)
        if record.details.get("fallback_deadline_at"):
            deadline = min(deadline, _stamp(record.details["fallback_deadline_at"]))
        _set(record, now=now, state="waiting_fallback", action="fallback",
             reason=reason, next_at=now,
             fallback_deadline_at=deadline.isoformat())


def _unconfirmed_rejection_fallback(session: Session, record: SchedulerRun,
                                   run: EditorialRun | None, post: Post | None,
                                   now: datetime, *,
                                   reason: str = "rejection_audit_budget_exhausted") -> None:
    # Допуск только к резерву: источник, риск, Post и квитанции проверяются отдельно.
    record.details = {**record.details, "rejection_justified": None,
                      "unconfirmed_rejection_fallback": True}
    _fallback_or_block(session, record, run, post, now, reason=reason)


def unstarted_quota_media(data: dict[str, Any], raw_id: int, source: Source) -> bool:
    """Предложение резерву без захвата не превращает первую попытку в повтор."""
    return (source.enabled and source.source_type == "news_media" and source.ownership == "media"
            and data.get("raw_item_id") == raw_id and data.get("state") == "waiting"
            and data.get("reason") in _UNSTARTED_MEDIA_REASONS
            and data.get("next_action") == "retry_prepare"
            and data.get("replacement_raw_item_id") is None
            and all(data.get(k) == 0 for k in ("attempts", "fallback_attempts", "audit_attempts")))


def defer_for_quota(session: Session, raw_id: int, *, now: datetime,
                    seconds: float, offer_fallback: bool) -> bool:
    """Перенести ещё не начатую работу, сохранив лимиты и исходный срок."""
    now = _now(now)
    record = _read_record(session, raw_id)
    if record is None or seconds <= 0:
        return False
    data = record.details
    action = data.get("next_action")
    if (data.get("state") != "waiting" or not _validate(data)
            or action not in {"prepare", "retry_prepare", "repair", "audit_rejection"}
            or not _stamp(data["next_attempt_at"]) <= now < _stamp(data["deadline_at"])):
        return False
    # После паузы повтор может вернуться к основной модели, даже если GPT не ответил.
    if offer_fallback and action == "prepare":
        action = "retry_prepare"
    _set(record, now=now, state="waiting", action=action, reason="primary_quota_cooldown",
         next_at=min(_stamp(data["deadline_at"]), now + timedelta(seconds=seconds)))
    return True


def reserve_quota_audits(
    session: Session, *, now: datetime, slots: int, eligible: set[int],
) -> list[int]:
    """№25106. Только когда Gemini вернётся уже после закрытия отказа."""
    from relocant_media.services.gpt_fallback import _registered_public, _registry

    if slots <= 0 or not eligible:
        return []
    now = _now(now)
    waiting = session.scalars(select(SchedulerRun).where(
        SchedulerRun.task_type == TASK_TYPE, SchedulerRun.city == "belgrade",
        SchedulerRun.status == "waiting",
        SchedulerRun.details["reason"].as_string() == "primary_quota_cooldown",
        SchedulerRun.details["next_action"].as_string() == "audit_rejection",
    ))
    candidates: list[tuple[datetime, int, int]] = []
    for row in waiting:
        data = row.details
        key = data.get("raw_item_id")
        if (type(key) is not int or key not in eligible or not _validate(data)
                or row.task_key != _key("belgrade", key) or data["state"] != "waiting"
                or data["next_attempt_at"] != data["deadline_at"]
                or data["delivery_attempts"] or data["fallback_attempts"]
                or data.get("flight_review_attempts") or data.get("fallback_deadline_at")
                or data.get("fallback_reply_lease") or data.get("lifecycle_root_raw_id")
                or data.get("replacement_raw_item_id") or data.get("rejection_justified") is True):
            continue
        deadline = _stamp(data["deadline_at"])
        if deadline >= now + RESERVE_MIN_REMAINING:
            candidates.append((deadline, key, row.id))
    if not candidates:
        return []
    registry = _registry()
    reserved: list[int] = []
    for deadline, key, record_id in sorted(candidates):
        # При задержке Actions за два обычных интервала может состояться
        # только один полный сбор. Третье место даём только срочным отказам.
        if len(reserved) == 2 and deadline > now + timedelta(hours=1):
            break
        record = _read_record(session, key)
        if (record is None or record.id != record_id
                or record.details.get("next_action") != "audit_rejection"):
            continue
        raw, source, run, post = _objects(session, key)
        ranking = run.outcome.get("ranking") if run else None
        if (source.ownership != "media" or source.source_type != "news_media"
                or not _registered_public(raw, source, registry.get(source.id))
                or run is None or run.outcome.get("status") != "skipped"
                or run.outcome.get("reason") != "ranking_rejected"
                or not isinstance(ranking, dict) or ranking.get("should_process") is not False
                or not isinstance(ranking.get("category"), str)
                or ranking["category"] not in AUTO_PUBLISH_CATEGORIES
                or not _retry_snapshot_allowed(session, raw, source, run, post,
                                               record.details, now=now)):
            continue
        # Сохраняем исходный отказ до фактической попытки GPT. Решения
        # аудита не было, поэтому его историю и счётчик не заполняем.
        _unconfirmed_rejection_fallback(
            session, record, run, post, now, reason="rejection_audit_model_unavailable",
        )
        reserved.append(key)
        if len(reserved) >= min(slots, 3):
            break
    return reserved


def _fallback_counter(data: dict[str, Any]) -> tuple[str, int]:
    if data.get("reason") == FLIGHT_REVIEW_REASON:
        return "flight_review_attempts", 1
    return "fallback_attempts", FALLBACK_ATTEMPTS


def fallback_attempt_spent(record: SchedulerRun | None) -> bool:
    """A saved GPT decision may still be waiting for a primary repair."""
    if record is None:
        return False
    counter, limit = _fallback_counter(record.details)
    used = record.details.get(counter, 0)
    return type(used) is int and used >= limit


def before_attempt(session: Session, raw_id: int, *, now: datetime,
                   channel: Literal["primary", "fallback", "rejection_audit"] = "primary") -> bool:
    now = _now(now)
    record = _refresh(session, raw_id, now)
    data = record.details
    if data["state"] in TERMINAL_STATES or data["state"] == "processing":
        return False
    early_fallback = (channel == "fallback" and data["attempts"] >= 1
                      and bool(data.get("last_error_type"))
                      and data["next_action"] in {"retry_prepare", "repair", "fallback"})
    if (not data.get("next_attempt_at")
            or now < _stamp(data["next_attempt_at"]) and not early_fallback):
        return False
    allowed = {"primary": {"prepare", "retry_prepare", "repair"}, "fallback": {"fallback"},
               "rejection_audit": {"audit_rejection"}}[channel]
    if data["next_action"] not in allowed and not early_fallback:
        return False
    raw, source, run, post = _objects(session, raw_id)
    if "media_resumed_at" in data:
        if channel == "fallback" and session.info.get(_QUEUED_FALLBACK_SCOPE) != raw_id:
            return False
        if (data["reason"] in {"media_resumed_after_reserve", "primary_quota_cooldown"}
                and _media_resume_action(session, raw, source, run, post, data, now)
                != data["next_action"]):
            _block(session, record, run, post, now=now, reason="source_or_evidence_changed")
            return False
    if (channel == "primary" and "reviewed_retry_at" in data
            and (run is not None or post is not None
                 or not _reviewed_refusal_matches(session, raw, source, data, now))):
        _block(session, record, run, post, now=now, reason="source_or_evidence_changed")
        return False
    if channel == "primary" and "repeated_review_retry_at" in data:
        if now + RESERVE_MIN_REMAINING > _stamp(data["deadline_at"]):
            _block(session, record, run, post, now=now, reason="review_retry_insufficient_time")
            return False
        if not _reviewed_refusal_matches(session, raw, source, data, now, repeated=True):
            _block(session, record, run, post, now=now, reason="source_or_evidence_changed")
            return False
    if _fresh(raw, source, now).action != "keep":
        _block(session, record, run, post, now=now, reason="source_freshness_not_confirmed")
        return False
    # A stale reserve request cannot use up the primary worker's remaining retry.
    if early_fallback and fallback_attempt_spent(record):
        return False
    counter, maximum = {"primary": ("attempts", _primary_attempt_limit(data)),
                        "fallback": _fallback_counter(data),
                        "rejection_audit": ("audit_attempts", AUDIT_ATTEMPTS)}[channel]
    if data[counter] >= maximum:
        if channel == "rejection_audit":
            _unconfirmed_rejection_fallback(session, record, run, post, now)
        else:
            _fallback_or_block(session, record, run, post, now)
        return False
    _set(record, now=now, state="processing", action="process", reason="attempt_started",
         next_at=min(_stamp(data["deadline_at"]), now+ATTEMPT_LEASE),
         attempt_deadline_at=min(_stamp(data["deadline_at"]), now+ATTEMPT_LEASE).isoformat(),
         attempt_kind=channel, retry_authorized=(data["next_action"] == "retry_prepare"
             or channel == "fallback" and (data.get("rejection_justified") is False
                 or data.get("unconfirmed_rejection_fallback") is True)),
         **{counter: data[counter]+1})
    return True


def after_result(session: Session, raw_id: int, *, now: datetime) -> dict[str, Any]:
    now = _now(now)
    raw, source, _, _ = _objects(session, raw_id)
    record = _record(session, raw, source, now)
    if record.details.get("state") == "processing":
        _set(record, now=now, state="waiting", action="prepare",
             reason="attempt_completed", next_at=now, retry_authorized=False)
    return dict(_refresh(session, raw_id, now).details)


def before_delivery_attempt(session: Session, raw_id: int, *, now: datetime,
                            channel: Literal["primary", "owner"] = "primary") -> bool:
    """Зафиксировать отдельную попытку доставки до live fetch и внешнего вызова."""
    now = _now(now)
    record = _refresh(session, raw_id, now)
    data = record.details
    expected_state, expected_action = (("waiting", "owner_delivery") if channel == "owner"
                                       else ("ready", "deliver"))
    if (data.get("state") != expected_state or data.get("next_action") != expected_action
            or now < _stamp(data["next_attempt_at"])):
        return False
    _, _, run, post = _objects(session, raw_id)
    if data["delivery_attempts"] >= DELIVERY_ATTEMPTS:
        _block(session, record, run, post, now=now, reason="delivery_attempt_budget_exhausted")
        return False
    deadline = min(_stamp(data["deadline_at"]), now+ATTEMPT_LEASE)
    _set(record, now=now, state="processing", action="process", reason="delivery_attempt_started",
         next_at=deadline, attempt_deadline_at=deadline.isoformat(),
         attempt_kind="owner_delivery" if channel == "owner" else "delivery",
         delivery_attempts=data["delivery_attempts"]+1, retry_authorized=False)
    return True


def before_owner_delivery_attempt(session: Session, raw_id: int, *, now: datetime,
                                   validated_legacy_review_id: int | None = None) -> bool:
    if validated_legacy_review_id is not None:
        # Caller уже проверил _legacy_precision_block и exact package/draft.
        raw, source, run, _ = _objects(session, raw_id)
        review = session.get(Submission, validated_legacy_review_id)
        if (run is None or review is None or review.kind != "owner_editorial_review"
                or review.status != "publish_blocked"
                or review.payload.get("owner_decision") != "publish"
                or review.payload.get("raw_item_id") != raw_id
                or review.payload.get("package_sha256") != run.outcome.get("_package_sha256")
                or not isinstance(review.payload.get("draft_sha256"), str)
                or len(review.payload["draft_sha256"]) != 64
                or any(key in review.payload for key in ("publish_block_reason",
                    "publish_claimed_at", "publish_recovered_at", "telegram_channel_message_id"))):
            return False
        record = _record(session, raw, source, _now(now))
        if record.details.get("state") in TERMINAL_STATES:
            return False
        record.details = {**record.details, "validated_legacy_review_id": review.id}
    return before_delivery_attempt(session, raw_id, now=now, channel="owner")


def delivery_failure(session: Session, raw_id: int, error_type: str, *,
                     now: datetime) -> dict[str, Any]:
    now = _now(now)
    raw, source, run, post = _objects(session, raw_id)
    record = _record(session, raw, source, now)
    data = record.details
    owner_approved = _owner_approved(session, raw_id, run)
    if data.get("state") in TERMINAL_STATES:
        return dict(data)
    if _published(run, post):
        _set(record, now=now, state="published", action=None, reason="telegram_receipt_confirmed")
    elif _unsafe_delivery(run, post):
        _block(session, record, run, post, now=now, reason="delivery_reconciliation_required")
    elif now >= _stamp(data["deadline_at"]):
        _block(session, record, run, post, now=now, reason="material_deadline_exceeded")
    elif data["delivery_attempts"] >= DELIVERY_ATTEMPTS:
        _block(session, record, run, post, now=now, reason="delivery_attempt_budget_exhausted")
    elif run is None or run.outcome.get("status") != "ready" and not owner_approved:
        _block(session, record, run, post, now=now, reason="delivery_result_not_ready")
    else:
        kind = (error_type if error_type.isidentifier() and len(error_type) <= 80
                else "DeliveryError")
        _set(record, now=now, state="waiting" if owner_approved else "ready",
             action="owner_delivery" if owner_approved else "deliver", reason="delivery_error",
             next_at=min(_stamp(data["deadline_at"]), now+RETRY_DELAY), last_error_type=kind,
             retry_authorized=False)
    return dict(record.details)


def request_flight_review(
    session: Session, raw_id: int, *, parent_raw_id: int, parent_message_id: int, now: datetime,
) -> str:
    """Записать решение до отправки и передать его существующей резервной очереди."""
    from relocant_media.services.flight_review import flight_review_reference

    now = _now(now)
    raw, source, run, post = _objects(session, raw_id)
    record = _record(session, raw, source, now)
    data = record.details
    if (run is None or post is None or run.delivery_status != "pending"
            or run.outcome.get("status") != "ready" or _has_receipt(run, post)
            or data.get("state") != "processing" or data.get("attempt_kind") != "delivery"):
        raise LifecycleBlockedError("Нет безопасно удержанной попытки доставки")
    parent = {"raw_item_id": parent_raw_id, "message_id": parent_message_id}
    run.outcome = {**run.outcome, "status": "human_review", "reason": FLIGHT_REVIEW_REASON,
                   "_flight_review": parent}
    post.status = "human_review"
    record.details = {**data, "delivery_attempts": data["delivery_attempts"] - 1,
                      "flight_review": parent}
    try:
        reference = flight_review_reference(session, run, city=source.city, now=now)
    except ValueError:
        reference = None
    deadline = _stamp(data["deadline_at"])
    if reference is None or now >= deadline or data.get("flight_review_attempts", 0):
        _block(session, record, run, post, now=now, reason="flight_linked_review_unavailable")
    else:
        _set(record, now=now, state="waiting_fallback", action="fallback",
             reason=FLIGHT_REVIEW_REASON, next_at=now, flight_review_attempts=0,
             fallback_deadline_at=min(deadline, now + FALLBACK_WAIT).isoformat())
    return str(record.details["reason"])


def confirm_flight_duplicate(session: Session, raw_id: int, *, now: datetime) -> None:
    from relocant_media.services.flight_review import flight_review_reference

    now = _now(now)
    raw, source, run, post = _objects(session, raw_id)
    record = _record(session, raw, source, now)
    if (record.details.get("state") != "processing"
            or record.details.get("attempt_kind") != "fallback"
            or record.details.get("flight_review_attempts") != 1
            or flight_review_reference(session, run, city=source.city, now=now) is None):
        raise LifecycleBlockedError("Материал не ожидает решения о повторе авиановости")
    _block(session, record, run, post, now=now, reason="flight_duplicate_confirmed")


delivery_failed = delivery_failure


def adopt_fallback_request(session: Session, raw_id: int, *, now: datetime) -> bool:
    """Вызывается только после штатного validate_fallback_candidate, без доверия к payload."""
    now = _now(now)
    record = _refresh(session, raw_id, now)
    data = record.details
    if (data.get("state") in TERMINAL_STATES or data.get("state") == "processing"
            or data.get("media_resumed_at")
            or data.get("reason") == FLIGHT_REVIEW_REASON
            or data.get("next_action") not in {"prepare", "retry_prepare", "repair", "fallback"}
            or data["fallback_attempts"] >= FALLBACK_ATTEMPTS):
        return False
    deadline = min(_stamp(data["deadline_at"]), now+FALLBACK_WAIT)
    if data.get("fallback_deadline_at"):
        deadline = min(deadline, _stamp(data["fallback_deadline_at"]))
    deferred = data.get("reason") in _UNSTARTED_MEDIA_REASONS
    primary_retry = (data.get("next_action") == "retry_prepare"
                     and data.get("reason") == "processing_error"
                     and 0 < data["attempts"] < _primary_attempt_limit(data))
    _set(record, now=now, state="waiting_fallback", action="fallback",
         reason="validated_existing_fallback_request", next_at=now,
         deferred_primary_at=data["next_attempt_at"] if deferred else None,
         comparison_deferred=data.get("reason") == "comparison_unavailable",
         error_tail_deferred=data.get("reason") == "primary_5xx_pause",
         interrupted_retry_at=data["next_attempt_at"] if primary_retry else None,
         attempts=data["attempts"] if deferred else max(1, data["attempts"]),
         last_error_type="ValidatedFallbackRequest",
         fallback_deadline_at=deadline.isoformat())
    return True


def record_rejection_review(session: Session, raw_id: int, review: dict[str, Any], *,
                            now: datetime) -> None:
    raw, source, _, _ = _objects(session, raw_id)
    record = _record(session, raw, source, _now(now))
    if record.details.get("state") in TERMINAL_STATES:
        return
    history = list(record.details.get("rejection_review_history", []))
    previous = record.details.get("rejection_review")
    if not history and isinstance(previous, dict):
        history.append(copy.deepcopy(previous))
    history.append(copy.deepcopy(review))
    record.details = {**record.details, "rejection_review": copy.deepcopy(review),
                      "rejection_review_history": history[-AUDIT_ATTEMPTS:]}


def block_unsupported_repair(session: Session, raw_id: int, *, now: datetime) -> dict[str, Any]:
    now = _now(now)
    raw, source, run, post = _objects(session, raw_id)
    record = _record(session, raw, source, now)
    if record.details.get("state") not in TERMINAL_STATES:
        _block(session, record, run, post, now=now, reason="unsupported_repair")
    return dict(record.details)


def confirm_transport_duplicate(
    session: Session, raw_id: int, previous_post_id: int, *, now: datetime,
) -> bool:
    """Зафиксировать повтор под уже удерживаемой блокировкой города."""
    now = _now(now)
    raw, source, run, post = _objects(session, raw_id)
    previous = session.get(Post, previous_post_id)
    if (run is None or run.delivery_status != "pending" or _unsafe_delivery(run, post)
            or _owner_approved(session, raw_id, run)
            or previous is None or previous.city != source.city
            or not previous.telegram_message_id):
        return False
    record = _record(session, raw, source, now)
    _block(session, record, run, post, now=now, reason="published_transport_duplicate")
    record.details = {**record.details, "duplicate_of_post_id": previous_post_id}
    return True


def close_by_owner(session: Session, raw_id: int, *, now: datetime) -> dict[str, Any]:
    """Закрыть материал по явному решению владельца; commit делает канонический caller.

    Квитанции, транспорт и подтверждённое согласование не переписываются. Сверка
    неизвестной доставки остаётся отдельной причиной окончательной блокировки.
    """
    now = _now(now)
    raw, source, run, post = _objects(session, raw_id)
    record = _record(session, raw, source, now)
    if record.details.get("state") == "blocked":
        return dict(record.details)
    if _published(run, post):
        if record.details.get("state") != "published":
            _set(record, now=now, state="published", action=None,
                 reason="telegram_receipt_confirmed")
        return dict(record.details)
    reason = ("delivery_reconciliation_required" if _unsafe_delivery(run, post)
              or record.details.get("state") == "published" else "owner_closed_backlog")
    history = list(record.details.get("history", []))
    previous = {"previous_state": record.details.get("state"),
                "previous_reason": record.details.get("reason")}
    _block(session, record, run, post, now=now, reason=reason)
    # Разовая ручная отмена сохраняет всю прежнюю историю, включая старейшую запись.
    record.details = {**record.details, "history": [*history, {
        "at": now.isoformat(), "state": "blocked", "next_action": None, "reason": reason,
    }], "owner_closure": {"at": now.isoformat(), "reason": "owner_closed_backlog", **previous}}
    return dict(record.details)


def valid_owner_close_state(data: dict[str, Any]) -> bool:
    """Без записи проверить нетерминальный журнал перед атомарной ручной отменой."""
    return _validate(data)


def refresh_unstarted_media(
    session: Session, raw: RawItem, *, previous: str, now: datetime,
) -> bool:
    """Принять правку текста в транзакции сбора до первой редакционной попытки."""
    from relocant_media.services.gpt_fallback import _registered_public, _registry

    source = session.get(Source, raw.source_id)
    if (source is None or source.source_type != "news_media" or source.ownership != "media"
            or not source.enabled or not source.auto_publish or source.high_risk):
        return False
    record = _read_record(session, raw.id)
    if record is None:
        return False
    data = record.details
    now = _now(now)
    # Предложение без захвата оставляет первую попытку нетронутой. Начатый
    # резерв связан с предыдущим текстом даже при возврате счётчика попыток.
    initial = (data.get("next_action") == "prepare"
               and data.get("reason") == "awaiting_first_attempt")
    if (not _validate(data) or data.get("raw_item_id") != raw.id
            or data.get("state") != "waiting"
            or not (initial or unstarted_quota_media(data, raw.id, source))
            or any(data.get(k) is not None for k in (
                "attempt_kind", "fallback_reply_lease", "fallback_deadline_at"))
            or data.get("replacement_raw_item_id") is not None or data.get("lifecycle_root_raw_id")
            or any(data.get(k) != 0 for k in ("attempts", "fallback_attempts", "audit_attempts",
                                             "delivery_attempts", "rejection_audits"))
            or data.get("fingerprints") != {str(raw.id): previous}
            or not _stamp(data["first_seen_at"]) <= now < _stamp(data["deadline_at"])
            or session.get(EditorialRun, raw.id) is not None
            or not _registered_public(raw, source, _registry().get(raw.source_id))):
        return False
    try:
        if _fresh(raw, source, now).action != "keep":
            return False
    except ValueError:
        return False
    return authorize_refreshed_evidence(session, raw.id, now=now)


def authorize_refreshed_evidence(session: Session, raw_id: int, *, now: datetime) -> bool:
    """Принять уже валидированный capture без нового бюджета, пакета и разрешения доставки."""
    now = _now(now)
    raw, source, run, post = _objects(session, raw_id)
    record = _record(session, raw, source, now)
    data = record.details
    if (data.get("state") in TERMINAL_STATES or not _validate(data)
            or now >= _stamp(data["deadline_at"]) or not source.enabled
            or post is not None or run and (run.post_id is not None
                or run.delivery_status != "pending" or _has_receipt(run, post)
                or any(key in run.outcome for key in (
                    "_package", "_owner_review", "_reader_submission_id", "_rich_delivery",
                    "_media_delivery",
                )))):
        return False
    old = data.get("fingerprints", {}).get(str(raw_id))
    history = list(data.get("evidence_refreshes", []))
    history.append({"at": now.isoformat(), "raw_item_id": raw_id, "previous_sha256": old})
    record.details = {**data, "fingerprints": {**data.get("fingerprints", {}),
                      str(raw_id): _fingerprint(raw)}, "evidence_refreshes": history[-MAX_HISTORY:]}
    return True


def release_fallback_attempt(session: Session, raw_id: int, *, now: datetime,
                             cycle_budget: bool = False) -> None:
    """Вернуть попытку при исчерпании квоты или лимита цикла, сохранив исходные сроки."""
    now = _now(now)
    record = _refresh(session, raw_id, now)
    data = record.details
    if (data["state"] != "processing" or data.get("attempt_kind") != "fallback"
            or not data["fallback_attempts"]):
        return
    if data.get("deferred_primary_at"):
        # Если оба провайдера на паузе, не оставляем новую тему только в резерве.
        _set(record, now=now, state="waiting", action="retry_prepare",
             reason=("primary_5xx_pause" if data.get("error_tail_deferred")
                     else "comparison_unavailable" if data.get("comparison_deferred")
                     else "primary_quota_cooldown"),
             next_at=max(now, _stamp(data["deferred_primary_at"])),
             attempt_kind=None, attempt_deadline_at=None, fallback_reply_lease=None,
             fallback_attempts=data["fallback_attempts"] - 1, retry_authorized=False)
        return
    # An early GPT claim must not strand an outstanding primary retry in a
    # shorter reserve window. Only restore the retry that existed at claim time.
    if (cycle_budget and data.get("interrupted_retry_at")
            and 0 < data["attempts"] < _primary_attempt_limit(data)
            and session.get(EditorialRun, raw_id) is None):
        _set(record, now=now, state="waiting", action="retry_prepare", reason="processing_error",
             next_at=max(now, _stamp(data["interrupted_retry_at"])), interrupted_retry_at=None,
             attempt_kind=None, attempt_deadline_at=None, fallback_reply_lease=None,
             fallback_attempts=data["fallback_attempts"] - 1, retry_authorized=False)
        return
    _set(record, now=now, state="waiting_fallback", action="fallback",
         reason=("fallback_cycle_budget_exhausted" if cycle_budget else
                 "fallback_provider_quota_exceeded"), next_at=now,
         attempt_kind=None, attempt_deadline_at=None, fallback_reply_lease=None,
         fallback_attempts=data["fallback_attempts"] - 1, retry_authorized=False)
    if now >= _stamp(data["fallback_deadline_at"]):
        _refresh(session, raw_id, now)


def after_error(session: Session, raw_id: int, error_type: str, *, now: datetime,
                channel: Literal["primary", "fallback", "rejection_audit"] | None = None,
                fallback_on_audit_error: bool = False,
                primary_5xx: bool = False,
                reviewed_delay: timedelta | None = None,
                ) -> SchedulerRun:
    now = _now(now)
    raw, source, run, post = _objects(session, raw_id)
    record = _record(session, raw, source, now)
    if record.details.get("state") in TERMINAL_STATES:
        return record
    data = record.details
    kind = error_type if error_type.isidentifier() and len(error_type) <= 80 else "ProcessingError"
    attempt_kind = channel or data.get("attempt_kind", "primary")
    record.details = {**data, "last_error_type": kind}
    if attempt_kind == "primary":
        record.details = {**record.details, "primary_resume_after": (
            (now + reviewed_delay).isoformat() if reviewed_delay is not None else None)}
    if (primary_5xx and kind == "GeminiWorkerError" and attempt_kind == "primary"
            and data.get("attempt_kind") == "primary" and data.get("state") == "processing"):
        record.details = {**record.details, "primary_5xx": True}
    if _unsafe_delivery(run, post):
        _block(session, record, run, post, now=now, reason="delivery_reconciliation_required")
    elif now >= _stamp(data["deadline_at"]):
        _block(session, record, run, post, now=now, reason="material_deadline_exceeded")
    elif attempt_kind == "rejection_audit":
        history = list(record.details.get("rejection_review_history", []))
        previous = record.details.get("rejection_review")
        if not history and isinstance(previous, dict):
            history.append(copy.deepcopy(previous))
        history.append({"decision": "audit_error", "error_type": kind,
                        "reviewed_at": now.isoformat(), "audit_attempt": data["audit_attempts"]})
        record.details = {**record.details, "rejection_review_history": history[-AUDIT_ATTEMPTS:]}
        if data["audit_attempts"] >= AUDIT_ATTEMPTS:
            _unconfirmed_rejection_fallback(session, record, run, post, now)
        elif (
            fallback_on_audit_error and data["state"] == "processing"
            and data.get("attempt_kind") == "rejection_audit"
            and data["fallback_attempts"] < FALLBACK_ATTEMPTS
            and source.ownership in {"official", "media"}
            and _retry_snapshot_allowed(session, raw, source, run, post, data, now=now)
        ):
            _unconfirmed_rejection_fallback(
                session, record, run, post, now, reason="rejection_audit_model_unavailable",
            )
        else:
            _set(record, now=now, state="waiting", action="audit_rejection",
                 reason="rejection_audit_error",
                 next_at=min(_stamp(data["deadline_at"]), now+RETRY_DELAY),
                 retry_authorized=False)
    elif attempt_kind == "fallback":
        _block(session, record, run, post, now=now, reason="fallback_attempt_failed")
    elif (reviewed_delay is not None and reviewed_delay >= RETRY_DELAY
          and kind in {"GeminiWorkerError", "GeminiCallTimeout"}
          and data.get("state") == "processing" and "reviewed_retry_at" not in data
          and run is None and post is None
          and now + reviewed_delay + RESERVE_MIN_REMAINING <= _stamp(data["deadline_at"])
          and _reviewed_refusal_matches(session, raw, source, data, now)):
        _set(record, now=now, state="waiting", action="retry_prepare",
             reason="interrupted_reviewed_retry", next_at=now+reviewed_delay,
             reviewed_retry_at=now.isoformat(), retry_authorized=False)
    elif data["attempts"] >= _primary_attempt_limit(data):
        _fallback_or_block(session, record, run, post, now)
    else:
        _set(record, now=now, state="waiting", action="repair" if post else "retry_prepare",
             reason="processing_error", next_at=min(_stamp(data["deadline_at"]), now+RETRY_DELAY),
             last_error_type=kind, retry_authorized=False)
    return record


def rejection_reviewed(session: Session, raw_id: int, *, justified: bool,
                       now: datetime,
                       confirmed_reason: Literal["rejection_confirmed", "event_duplicate_confirmed"]
                       = "rejection_confirmed") -> dict[str, Any]:
    now = _now(now)
    raw, source, run, post = _objects(session, raw_id)
    record = _record(session, raw, source, now)
    if (record.details.get("state") == "processing"
            and record.details.get("attempt_kind") == "rejection_audit"):
        _set(record, now=now, state="waiting", action="audit_rejection",
             reason="rejection_audit_completed", next_at=now)
    record = _refresh(session, raw_id, now)
    if record.details.get("state") in TERMINAL_STATES:
        return dict(record.details)
    if (record.details.get("next_action") != "audit_rejection"
            or record.details["rejection_audits"] >= AUDIT_ATTEMPTS or run is None
            or run.outcome.get("status") not in {"skipped", "blocked"}):
        raise LifecycleBlockedError("Отказ не ожидает проверки")
    record.details = {**record.details,
                      "rejection_audits": record.details["rejection_audits"]+1,
                      "rejection_justified": justified}
    if justified:
        _block(session, record, run, post, now=now, reason=confirmed_reason)
    elif (record.details.get("media_resumed_at")
          and record.details["attempts"] < PRIMARY_ATTEMPTS
          and _media_resume_action(session, raw, source, run, post,
                                   record.details, now) == "retry_prepare"):
        _set(record, now=now, state="waiting", action="retry_prepare",
             reason="media_resumed_after_reserve", next_at=now,
             unconfirmed_rejection_fallback=False)
    elif (record.details["rejection_audits"] == AUDIT_ATTEMPTS
          and "repeated_review_retry_at" not in record.details
          and now + RESERVE_MIN_REMAINING <= _stamp(record.details["deadline_at"])
          and _reviewed_refusal_matches(session, raw, source, record.details, now, repeated=True)):
        _set(record, now=now, state="waiting", action="retry_prepare",
             reason="repeated_review_retry", next_at=now, repeated_review_retry_at=now.isoformat(),
             repeated_review_extra=record.details["attempts"] == PRIMARY_ATTEMPTS)
    elif (record.details["attempts"] < PRIMARY_ATTEMPTS
            and (record.details["audit_attempts"] < AUDIT_ATTEMPTS
                 # При сбое первого аудита у GPT уже нет резерва. Содержательное
                 # опровержение всё ещё может использовать оставшийся основной слот.
                 or (record.details.get("first_reserve_rejection_at")
                     and record.details["fallback_attempts"] == FALLBACK_ATTEMPTS
                     and record.details["rejection_audits"] == 1
                     and not record.details.get("attempt_records")))):
        _set(record, now=now, state="waiting", action="retry_prepare",
             reason="rejection_not_justified", next_at=now)
    else:
        _fallback_or_block(session, record, run, post, now, reason="rejection_not_justified")
    return dict(record.details)


def block_related_delivery(session: Session, raw_id: int, *, now: datetime) -> dict[str, Any]:
    """Неопределённая отправка того же события не разрешает новую отправку другой raw."""
    now = _now(now)
    raw, source, run, post = _objects(session, raw_id)
    record = _record(session, raw, source, now)
    if record.details.get("state") in TERMINAL_STATES:
        return dict(record.details)
    if (record.details.get("state") != "processing"
            or record.details.get("attempt_kind") != "rejection_audit"):
        raise LifecycleBlockedError("Сверка дубля не владеет попыткой проверки")
    record.details = {**record.details,
                      "rejection_audits": record.details["rejection_audits"]+1}
    _block(session, record, run, post, now=now, reason="related_delivery_reconciliation_required")
    return dict(record.details)


def authorize_retry(session: Session, raw_id: int, *, now: datetime) -> bool:
    now = _now(now)
    record = _refresh(session, raw_id, now)
    return (record.details.get("state") not in TERMINAL_STATES
            and can_retry_snapshot(session, raw_id, now=now))


def can_retry_snapshot(session: Session, raw_id: int, *, now: datetime) -> bool:
    """Read-only допуск повторной подготовки; новый отказ или ручной пакет не обходит."""
    now = _now(now)
    if is_terminal_blocked(session, raw_id, now=now):
        return False
    record = _read_record(session, raw_id)
    if record is None:
        return False
    data = record.details
    allowed = (data.get("next_action") == "retry_prepare"
               and now >= _stamp(data["next_attempt_at"])
               or data.get("state") == "processing" and data.get("retry_authorized") is True
               or data.get("next_action") == "fallback"
               and (data.get("rejection_justified") is False
                    or data.get("unconfirmed_rejection_fallback") is True))
    if not allowed:
        return False
    raw, source, run, post = _objects(session, raw_id)
    return _retry_snapshot_allowed(session, raw, source, run, post, data, now=now)


def _retry_snapshot_allowed(
    session: Session, raw: RawItem, source: Source, run: EditorialRun | None,
    post: Post | None, data: dict[str, Any], *, now: datetime,
) -> bool:
    ranking = run.outcome.get("ranking") if run else None
    category = str(ranking.get("category", "")).strip().lower() if isinstance(ranking, dict) else ""
    try:
        return bool(source.enabled and source.auto_publish and not source.high_risk
                    and (not category or category in AUTO_PUBLISH_CATEGORIES)
                    and not _owner_approved(session, raw.id, run)
                    and run is not None and post is None and run.post_id is None
                    and run.delivery_status == "pending" and not _has_receipt(run, post)
                    and not any(key in run.outcome for key in (
                        "_package", "_owner_review", "_reader_submission_id", "_rich_delivery",
                        "_media_delivery",
                    )) and data.get("fingerprints", {}).get(str(raw.id)) == _fingerprint(raw)
                    and _fresh(raw, source, now).action == "keep")
    except ValueError:
        return False


def _attempt_archive(run: EditorialRun, now: datetime) -> dict[str, Any]:
    return {"outcome": copy.deepcopy(run.outcome), "evidence": copy.deepcopy(run.evidence),
            "created_at": run.created_at.isoformat(),
            "editorial_rule_version": run.editorial_rule_version, "archived_at": now.isoformat()}


def archive_for_retry(session: Session, raw_id: int, *, now: datetime) -> bool:
    """Одноразово убрать безопасный run из обычного отбора, сохранив точную старую запись."""
    now = _now(now)
    if not authorize_retry(session, raw_id, now=now):
        return False
    raw, source, run, _ = _objects(session, raw_id)
    assert run is not None
    record = _record(session, raw, source, now)
    archive = list(record.details.get("attempt_records", []))
    if len(archive) >= PRIMARY_ATTEMPTS:
        return False
    archive.append(_attempt_archive(run, now))
    record.details = {**record.details, "attempt_records": archive, "retry_authorized": False}
    session.delete(run)
    session.flush()
    return True


def delivery_deadline(session: Session, raw_id: int) -> datetime | None:
    """Read-only срок жизни материала; None, если записи нет или срок не читается."""
    record = _read_record(session, raw_id)
    try:
        return _stamp(record.details["deadline_at"]) if record is not None else None
    except (KeyError, TypeError, ValueError):
        return None


def hold_until_morning(session: Session, raw_id: int, *, now: datetime,
                       release_at: datetime, deadline: datetime) -> bool:
    """Записать перенос готового несрочного материала и при необходимости продлить его срок.

    Только для проверенного материала в состоянии ready/deliver и только вперёд.
    Свежесть, источник и ревью перепроверяются в обычной доставке утром.
    """
    now = _now(now)
    record = _refresh(session, raw_id, now)
    data = record.details
    if data.get("state") != "ready" or data.get("next_action") != "deliver":
        return False
    previous_hold = data.get("morning_hold")
    release_stamp = _now(release_at).isoformat()
    changes: dict[str, Any] = {}
    if not isinstance(previous_hold, dict) or previous_hold.get("release_at") != release_stamp:
        changes["morning_hold"] = {
            "at": now.isoformat(), "release_at": release_stamp,
            "previous_deadline_at": data["deadline_at"],
        }
    if _stamp(data["deadline_at"]) < deadline:
        changes["deadline_at"] = deadline.isoformat()
    if changes:
        record.details = {**data, **changes}
    return True


def _read_record(session: Session, raw_id: int) -> SchedulerRun | None:
    raw = session.get(RawItem, raw_id)
    source = session.get(Source, raw.source_id) if raw else None
    if raw is None or source is None:
        return None
    record = _find_record(session, source.city, raw_id)
    if record is not None and type(record.details.get("lifecycle_root_raw_id")) is int:
        return _find_record(session, source.city, record.details["lifecycle_root_raw_id"]) or record
    return record


def can_admit_queued_fallback(
    session: Session, raw_id: int, *, issued: object, received: datetime, now: datetime,
) -> bool:
    """Только ответ, принятый до короткого срока, отложенный общей очередью."""
    record = _read_record(session, raw_id)
    if record is None:
        return False
    data = record.details
    closed_by_timer = record.status == data.get("state") == "blocked" and (
        data.get("reason") == "fallback_deadline_exceeded"
    )
    recovery_waiting = (
        record.status == data.get("state") == "waiting"
        and ((data.get("reason") == _REVIEW_FORMAT_RECOVERY
              and data.get("attempts") == PRIMARY_ATTEMPTS)
             or (data.get("reason") == "media_resumed_after_reserve"
                 and data.get("next_action") == "retry_prepare"
                 and not data.get("attempt_records")))
    )
    if not (closed_by_timer or recovery_waiting) and (
        record.status != "waiting_fallback" or data.get("state") != "waiting_fallback"
    ):
        return False
    if (data.get("fallback_attempts") != 0 or data.get("delivery_attempts") != 0
            or data.get("flight_review_attempts", 0) != 0
            or data.get("reason") == FLIGHT_REVIEW_REASON):
        return False
    try:
        short_deadline = _stamp(data["fallback_deadline_at"])
        hard_deadline = _stamp(data["deadline_at"])
        if not _stamp(issued) <= _now(received) < short_deadline <= now < hard_deadline:
            return False
        if (event_start := data.get("fallback_event_starts_at")) is not None:
            if now >= _stamp(event_start):
                return False
        elif (reissued_at := data.get("fallback_reissued_at")) is not None:
            # В старых записях время начала было сохранено лишь как более ранний дедлайн.
            if short_deadline < _stamp(reissued_at) + FALLBACK_WAIT:
                return False
        if not _validate({**data, "state": "waiting_fallback", "next_action": "fallback",
                          "next_attempt_at": now.isoformat()}):
            return False
        raw, source, run, post = _objects(session, raw_id)
        if (not source.enabled or not source.auto_publish or source.high_risk
                or source.ownership not in {"official", "media"} or _unsafe_delivery(run, post)
                or data.get("fingerprints", {}).get(str(raw_id)) != _fingerprint(raw)
                or _fresh(raw, source, now).action != "keep"):
            return False
        if recovery_waiting and (run is not None or post is not None):
            return False
        if closed_by_timer and run is not None:
            block = run.outcome.get("_lifecycle_block")
            if (post is not None or not isinstance(block, dict)
                    or run.delivery_status != "pending"
                    or run.outcome.get("reason") != "lifecycle_fallback_deadline_exceeded"
                    or block.get("policy_version") != POLICY_VERSION
                    or block.get("previous_status") not in {"skipped", "blocked"}
                    or not isinstance(block.get("previous_reason"), str)
                    or not (data.get("unconfirmed_rejection_fallback") is True
                            or data.get("rejection_justified") is False)):
                return False
    except (ValueError, KeyError, TypeError):
        return False
    return session.scalar(select(Submission.id).where(
        Submission.kind == "owner_editorial_review",
        Submission.payload["raw_item_id"].as_integer().in_(
            {raw_id, data.get("raw_item_id", raw_id)},
        ),
    ).limit(1)) is None


@contextmanager
def admit_queued_fallback(
    session: Session, raw_id: int, *, issued: object, received: datetime, now: datetime,
) -> Iterator[bool]:
    """Временный допуск внутри той же транзакции, которая проверяет и заявляет попытку."""
    if not can_admit_queued_fallback(session, raw_id, issued=issued, received=received, now=now):
        yield False
        return
    record = _read_record(session, raw_id)
    assert record is not None
    if record.status in {"blocked", "waiting"}:
        _, _, run, _ = _objects(session, raw_id)
        if run is not None:
            outcome = dict(run.outcome)
            closure = outcome.pop("_lifecycle_block")
            run.outcome = {**outcome, "status": closure["previous_status"],
                           "reason": closure["previous_reason"]}
        _set(record, now=now, state="waiting_fallback", action="fallback", next_at=now,
             reason="queued_fallback_reply")
        record.finished_at = None
    session.info[_QUEUED_FALLBACK_SCOPE] = raw_id
    try:
        yield True
    finally:
        session.info.pop(_QUEUED_FALLBACK_SCOPE, None)


def is_terminal_blocked(session: Session, raw_id: int, *, now: datetime | None = None) -> bool:
    """Проверить закрытие без записи, в том числе в read-only preview."""
    if session.get(RawItem, raw_id) is None:
        return True
    return _closed_record(session, raw_id, _read_record(session, raw_id), now)


def can_offer_fallback(session: Session, raw_id: int, *, now: datetime) -> bool:
    """Check the root ledger before offering a public candidate, without a claim."""
    if session.get(RawItem, raw_id) is None:
        return False
    record = _read_record(session, raw_id)
    return not (record is not None and record.details.get("media_resumed_at")
                or fallback_attempt_spent(record) or _closed_record(session, raw_id, record, now))


def _closed_record(
    session: Session, raw_id: int, record: SchedulerRun | None, now: datetime | None,
) -> bool:
    if record is None:
        return False
    data = record.details
    if data.get("state") in TERMINAL_STATES:
        return True
    if not _validate(data):
        return True
    if now is not None:
        current = _now(now)
        if current >= _stamp(data["deadline_at"]):
            return True
        if (data.get("state") == "waiting_fallback"
                and session.info.get(_QUEUED_FALLBACK_SCOPE) != raw_id
                and current >= _stamp(data["fallback_deadline_at"])):
            return True
    return False


def response_deadline(session: Session, raw_id: int) -> datetime | None:
    """Крайний срок резервного ответа без записи; None, если цикл ещё не открыт."""
    record = _read_record(session, raw_id)
    if record is None or not _validate(record.details):
        return None
    data = record.details
    deadline = _stamp(data["deadline_at"])
    if data.get("fallback_deadline_at"):
        deadline = min(deadline, _stamp(data["fallback_deadline_at"]))
    return deadline


def fallback_reissued_at(session: Session, raw_id: int) -> datetime | None:
    record = _read_record(session, raw_id)
    marker = record.details.get("fallback_reissued_at") if record is not None else None
    return _stamp(marker) if marker is not None else None


def ensure_not_terminal(session: Session, raw_id: int, *, now: datetime | None = None) -> None:
    if is_terminal_blocked(session, raw_id, now=now):
        raise LifecycleBlockedError("Материал окончательно заблокирован жизненным циклом")


def inherit_lifecycle(session: Session, original_id: int, replacement_id: int, *,
                      now: datetime) -> None:
    """Связать официальный первоисточник с исходным общим бюджетом, без нового окна."""
    now = _now(now)
    original, source, _, _ = _objects(session, original_id)
    replacement, target_source, _, _ = _objects(session, replacement_id)
    root = _record(session, original, source, now)
    if (original_id == replacement_id or source.city != target_source.city
            or root.details.get("replacement_raw_item_id") not in {None, replacement_id}
            or replacement_id == root.details.get("raw_item_id")):
        raise LifecycleBlockedError("Недопустимая цепочка замены первоисточника")
    alias = _find_record(session, target_source.city, replacement_id)
    if alias is not None:
        if alias.details.get("lifecycle_root_raw_id") == root.details["raw_item_id"]:
            return
        raise LifecycleBlockedError("Первоисточник уже имеет независимый жизненный цикл")
    fingerprints = {**root.details.get("fingerprints", {}),
                    str(replacement_id): _fingerprint(replacement)}
    root.details = {**root.details, "fingerprints": fingerprints,
                    "replacement_raw_item_id": replacement_id}
    session.add(SchedulerRun(
        task_key=_key(target_source.city, replacement_id), task_type=TASK_TYPE,
        city=target_source.city, scheduled_for=now, started_at=now, attempt=1, status="linked",
        details={"lifecycle_root_raw_id": root.details["raw_item_id"],
                 "raw_item_id": replacement_id, "policy_version": POLICY_VERSION},
    ))
    session.flush()


def sweep_materials(session: Session, *, city: str, now: datetime,
                    raw_ids: set[int] | None = None,
                    reissue_event_fallback: bool = False) -> LifecycleSweep:
    now = _now(now)
    query = (select(RawItem, Source, EditorialRun, Post).join(Source)
             .outerjoin(EditorialRun, EditorialRun.raw_item_id == RawItem.id)
             .outerjoin(Post, Post.id == EditorialRun.post_id).where(Source.city == city))
    if raw_ids is not None:
        query = query.where(RawItem.id.in_(raw_ids))
    records = {row.task_key: row for row in session.scalars(select(SchedulerRun).where(
        SchedulerRun.city == city, SchedulerRun.task_type == TASK_TYPE,
    ).order_by(SchedulerRun.id))}
    if city == "belgrade" and raw_ids is None:
        from relocant_media.services.media_queue import release_orphans

        release_orphans(records, now=now)
    for record in records.values():
        if (record.status != "blocked"
                or raw_ids is not None and record.details.get("raw_item_id") not in raw_ids):
            continue
        if record.details.get("reason") == "separate_publication_approval_required":
            _restore_unqueued_utility(session, record, now=now)
        elif record.details.get("reason") == "draft_coverage_ungrounded":
            _reopen_unexpired_road_work(session, record, now=now)
        elif record.details.get("reason") == "source_or_evidence_changed":
            _adopt_visible_water_date(session, record, now=now)
        elif (reissue_event_fallback
                and record.details.get("reason") == "fallback_deadline_exceeded"):
            if not _recover_official_review_after_format_error(session, record, now=now):
                _reissue_unattempted_event_fallback(session, record, now=now)
    session.flush()
    closed_ids = {row.details["raw_item_id"] for row in records.values()
                  if row.details.get("state") in TERMINAL_STATES
                  and type(row.details.get("raw_item_id")) is int}
    closed_ids.update(row.details["raw_item_id"] for row in records.values()
                      if row.details.get("lifecycle_root_raw_id") in closed_ids
                      and type(row.details.get("raw_item_id")) is int)
    terminal_raw_ids = select(SchedulerRun.details["raw_item_id"].as_integer()).where(
        SchedulerRun.city == city, SchedulerRun.task_type == TASK_TYPE,
        SchedulerRun.status.in_(TERMINAL_STATES),
    )
    query = query.where(RawItem.id.not_in(terminal_raw_ids))
    # Один bulk read вместо отдельных ORM/ledger-запросов на каждый материал.
    objects: dict[int, tuple[RawItem, Source, EditorialRun | None, Post | None]] = {
        row[0].id: (row[0], row[1], row[2], row[3])
        for row in session.execute(query.order_by(RawItem.id))}
    reviews = _owner_reviews(session)
    review_ids = {key for row in reviews if type(key := row.payload.get("raw_item_id")) is int}
    from relocant_media.services.editorial import ReviewedEventInputs, _reviewed_event_candidates
    from relocant_media.services.policy_reassessment import reassessment_route

    cache = _SweepCache(objects, records, reviews, _reviewed_event_candidates(session, city),
                        ReviewedEventInputs())
    selected_closed = closed_ids if raw_ids is None else closed_ids & raw_ids
    due: list[int] = []
    recovery_due: list[int] = []
    first_deadlines: dict[int, datetime] = {}
    resumed_media: set[int] = set()
    audits, fallback, excluded = [], [], set(selected_closed)
    blocked = [raw_id for raw_id in selected_closed
               if _read_record_from_cache(cache, city, raw_id).details.get("state") == "blocked"]
    session.info["material_lifecycle_cache"] = cache
    try:
        for raw_id, (_, source, run, post) in objects.items():
            if raw_id in closed_ids:
                continue
            if _published(run, post):
                excluded.add(raw_id)
                continue
            record = _refresh(session, raw_id, now)
            data = record.details
            if data["state"] in TERMINAL_STATES:
                excluded.add(raw_id)
                if data["state"] == "blocked":
                    blocked.append(raw_id)
                continue
            if (run and run.outcome.get("reason") == SOURCE_REPLACED_REASON
                    or not data.get("next_attempt_at")
                    or now < _stamp(data["next_attempt_at"])):
                excluded.add(raw_id)
                continue
            # Do not spend a retry slot on a run with no possible repair route.
            # The worker still checks current evidence and eligibility before claiming.
            if (data["state"] == "waiting" and data["next_action"] == "repair"
                    and run is not None and reassessment_route(run) is None):
                excluded.add(raw_id)
                # Never cancel a live owner decision on either end of a replacement.
                if not review_ids.intersection((
                    data["raw_item_id"], data.get("replacement_raw_item_id"), raw_id,
                )):
                    _block(session, record, run, post, now=now, reason="unsupported_repair")
                    record.details = {**record.details, "closed_before_selection": True}
                    blocked.append(raw_id)
                continue
            if data["next_action"] == "audit_rejection":
                audits.append(raw_id)
                excluded.add(raw_id)
            elif data["next_action"] == "fallback":
                fallback.append(raw_id)
                excluded.add(raw_id)
            elif data["next_action"] in {"prepare", "retry_prepare", "repair"}:
                (recovery_due if data["reason"] == _REVIEW_FORMAT_RECOVERY else due).append(raw_id)
                # _refresh уже вернул состояние корневой записи, включая замены.
                first = (data["next_action"] == "prepare" and data["attempts"] == 0
                         and data["fallback_attempts"] == data["audit_attempts"] == 0)
                if not first and run is None and unstarted_quota_media(data, raw_id, source):
                    resumed_media.add(raw_id)
                if first or raw_id in resumed_media:
                    # Меняется только очерёдность, включая возврат после исчерпания квоты.
                    deadline = _stamp(data["deadline_at"])
                    event_end = cache.media_event_ends.get(raw_id, deadline)
                    first_deadlines[raw_id] = min(deadline, event_end)
            else:
                excluded.add(raw_id)
        if city == "belgrade" and raw_ids is None and first_deadlines:
            from relocant_media.services.media_queue import group_waiting

            grouped = group_waiting(session, cache, first_deadlines, now=now, protected=review_ids)
            if grouped:
                excluded.update(grouped)
                blocked.extend(sorted(grouped))
                due = [key for key in due if key not in grouped]
                for key in grouped:
                    first_deadlines.pop(key)
    finally:
        session.info.pop("material_lifecycle_cache", None)
    session.flush()
    return LifecycleSweep(tuple(recovery_due + due), tuple(audits), tuple(fallback),
                          frozenset(excluded), tuple(blocked), first_deadlines,
                          frozenset(resumed_media))


def _read_record_from_cache(cache: _SweepCache, city: str, raw_id: int) -> SchedulerRun:
    record = cache.records[_key(city, raw_id)]
    root_id = record.details.get("lifecycle_root_raw_id")
    if type(root_id) is int:
        return cache.records[_key(city, root_id)]
    return record
