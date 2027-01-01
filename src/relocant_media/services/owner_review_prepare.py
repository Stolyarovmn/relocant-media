"""Upgrade verified owner-decidable policy holds into independently reviewed owner packages."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from relocant_media.ai.diagnostics import REVIEW_FORMAT_CODES
from relocant_media.ai.gemini_process import GeminiWorkerError
from relocant_media.ai.models import EditorialOutcome, EvidenceDocument, PublicationStatus
from relocant_media.ai.package import (
    EditorialPackage,
    canonical_json,
    evaluate_package,
    package_facts_scope,
)
from relocant_media.ai.provider import StructuredAIProvider, StructuredOutputError
from relocant_media.ai.quota_diagnostics import safe_quota
from relocant_media.ai.review_repair import review_with_repairs
from relocant_media.domain.city_profile import load_city_profile
from relocant_media.domain.dedup import event_key
from relocant_media.domain.freshness import RESERVE_MIN_REMAINING, evidence_freshness
from relocant_media.domain.originality import copies_source_text
from relocant_media.domain.policy import (
    HIGH_RISK_CATEGORIES,
    OWNER_DECISION_REASONS,
    primary_evidence_kind,
)
from relocant_media.domain.presentation import presentation_title
from relocant_media.domain.sensitivity import SENSITIVE_TOPIC_REASON
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services.editorial import (
    DeliveryBlockedError,
    _candidate,
    _document,
    _event_items,
    _snapshot_member,
)
from relocant_media.services.editorial_products import (
    build_presentation,
    present_draft,
    verify_stored_presentation,
)
from relocant_media.services.material_lifecycle import (
    _OWNER_PREPARE_DELAY,
    TASK_TYPE,
    _read_record,
    _stamp,
    defer_interrupted_owner_review,
    delivery_deadline,
    owner_preparation_due,
)
from relocant_media.services.native_map import bind_native_map_draft
from relocant_media.services.owner_evidence import cultural_reference, late_official_evidence
from relocant_media.storage.locks import lock_editorial_city
from relocant_media.storage.models import EditorialRun, Post, RawItem, Source

# Two fresh approvals leave a low-risk package READY by content; the source/category hold
# keeps it HUMAN_REVIEW, so it is stored as HUMAN_REVIEW and only the owner can release it.
REVIEWED_STATES = frozenset({
    (PublicationStatus.HUMAN_REVIEW, "package_requires_review"),
    (PublicationStatus.READY, "package_independently_reviewed"),
})


def owner_reviewable(package: EditorialPackage, outcome: EditorialOutcome) -> bool:
    """При ложном сигнале в культуре дополнительно требуем независимую оценку темы."""
    if (package.event and package.outcome.reason == "owner_review_candidate"
            and package.outcome.ranking.category == "culture"
            and all(d.ownership == "media" and not d.high_risk for d in package.event.documents)
            and cultural_reference("culture", [f"{d.title}\n{d.body}"
                                               for d in package.event.documents],
                                   f"{package.outcome.draft.title}\n{package.outcome.draft.body}")):
        return (package_facts_scope(package) == "ordinary_local"
                and (outcome.status, outcome.reason) in REVIEWED_STATES | {
                    (PublicationStatus.HUMAN_REVIEW, SENSITIVE_TOPIC_REASON)})
    if (outcome.status, outcome.reason) in REVIEWED_STATES:
        return True
    return (outcome.status == PublicationStatus.HUMAN_REVIEW
            and outcome.reason == SENSITIVE_TOPIC_REASON and package.event is not None
            and any(doc.ownership == "official" for doc in package.event.documents))


def assert_primary_evidence(
    ownerships: list[str], category: str, draft: Any, source_texts: list[str],
    *, independent_sensitive: bool = False,
) -> str:
    """Official evidence, or verified media outside high-risk topics with our own retelling."""
    kind = primary_evidence_kind(ownerships, category)
    if (kind is None and "reader" in {value.strip().casefold() for value in ownerships}
            and category.strip().lower() not in HIGH_RISK_CATEGORIES):
        # The owner's own approval releases an attributed reader report (23.11.2026).
        kind = "reader"
    if kind is None or independent_sensitive and kind != "official":
        raise DeliveryBlockedError("official primary evidence is required")
    if kind == "media" and copies_source_text(f"{draft.title}\n{draft.body}", source_texts):
        raise DeliveryBlockedError("draft copies the media source text")
    return kind


def _package_sha256(package: EditorialPackage) -> str:
    payload = canonical_json(package.model_dump(mode="json")).encode()
    return hashlib.sha256(payload).hexdigest()


def _missing_official_source(run: EditorialRun) -> bool:
    """Для чувствительной темы проверяем состав сохранённых источников до лимита."""
    if run.outcome.get("reason") != SENSITIVE_TOPIC_REASON:
        return False
    documents = run.evidence.get("documents") if isinstance(run.evidence, dict) else None
    return isinstance(documents, list) and not any(
        isinstance(d, dict) and d.get("ownership") == "official" for d in documents)


def _cultural_hold(run: EditorialRun) -> bool:
    if not _missing_official_source(run):
        return False
    docs = run.evidence["documents"]
    draft = run.outcome.get("draft") or {}
    rank = run.outcome.get("ranking") or {}
    return bool(isinstance(draft, dict) and isinstance(rank, dict) and docs
                and all(isinstance(d, dict) and d.get("ownership") == "media"
                        and d.get("high_risk") is False for d in docs)
                and cultural_reference(rank.get("category", ""),
                    [f"{d.get('title', '')}\n{d.get('body', '')}" for d in docs],
                    f"{draft.get('title', '')}\n{draft.get('body', '')}"))


def _still_missing_official(session: Session, run: EditorialRun, now: datetime) -> bool:
    """Не повторяем ту же проверку до появления обязательного подтверждения."""
    if not _missing_official_source(run):
        return False
    record = _read_record(session, run.raw_item_id)
    if not record or record.details.get("raw_item_id") != run.raw_item_id:
        return False
    failures = record.details.get("owner_prepare_failures")
    waiting = isinstance(failures, dict) and any(
        isinstance(f, dict) and f.get("reason") == "official_evidence_required"
        for f in failures.values()
    )
    if not waiting or _cultural_hold(run):
        return False
    try:
        _, _, item, source = _candidate_rows(session, run.raw_item_id)
        members = _event_items(session, anchor=item, anchor_source=source)
        return not late_official_evidence(run, members, now)
    except (DeliveryBlockedError, ValueError, OSError):
        return True


def pending_owner_decision_holds(
    engine: Engine, *, now: datetime | None = None, quota_reserve: bool = False,
    primary_paused: bool = False,
) -> list[int]:
    """Return fresh drafted outcomes the editorial could not decide, still unreviewed."""
    checked_at = now if now is not None else datetime.now(UTC)
    with Session(engine) as session:
        query = (
            select(EditorialRun, Post, RawItem, Source.source_type)
            .join(Post, EditorialRun.post_id == Post.id)
            .join(RawItem, EditorialRun.raw_item_id == RawItem.id)
            .join(Source, RawItem.source_id == Source.id)
            .where(
                EditorialRun.delivery_status == "pending",
                Post.status == PublicationStatus.HUMAN_REVIEW.value,
            )
            .order_by(EditorialRun.raw_item_id)
        )
        if quota_reserve:
            waiting = session.scalars(select(SchedulerRun).where(
                SchedulerRun.task_type == TASK_TYPE, SchedulerRun.city == "belgrade",
                SchedulerRun.status == "waiting",
                SchedulerRun.details["owner_gemini_until"].as_string().is_not(None),
            ))
            ids = [r.details["raw_item_id"] for r in waiting
                   if type(r.details.get("raw_item_id")) is int]
            if not ids:
                return []
            query = query.where(EditorialRun.raw_item_id.in_(ids))
        rows = session.execute(query).all()
        eligible = [
            run for run, post, item, source_type in rows
            if "_package" not in run.outcome
            and run.outcome.get("reason") in OWNER_DECISION_REASONS
            and isinstance(run.outcome.get("draft"), dict)
            and post.telegram_message_id is None
            and post.published_at is None
            and run.staging_message_id is None
            and evidence_freshness(
                item.title, item.body, item.published_at, checked_at,
                precision=item.published_at_precision, source_type=source_type,
                verified_at=item.ingested_at,
            ).action == "keep"
            and owner_preparation_due(session, run.raw_item_id, now=checked_at,
                                      quota_reserve=quota_reserve, primary_paused=primary_paused)
            and not _still_missing_official(session, run, checked_at)
        ]
        # При равных сроках остаётся исходный порядок. Ожидание официального
        # подтверждения не должно вытеснять готовые к проверке черновики.
        def priority(run: EditorialRun) -> tuple[bool, datetime]:
            deadline = delivery_deadline(session, run.raw_item_id)
            return (_missing_official_source(run) and not _cultural_hold(run),
                    deadline or datetime.max.replace(tzinfo=UTC))

        return [run.raw_item_id for run in sorted(eligible, key=priority)]


def _candidate_rows(
    session: Session,
    raw_item_id: int,
) -> tuple[EditorialRun, Post, RawItem, Source]:
    run = session.get(EditorialRun, raw_item_id, populate_existing=True)
    item = session.get(RawItem, raw_item_id, populate_existing=True)
    source = session.get(Source, item.source_id, populate_existing=True) if item else None
    post = session.get(Post, run.post_id, populate_existing=True) if run and run.post_id else None
    if run is None or item is None or source is None or post is None or not source.enabled:
        raise DeliveryBlockedError("high-risk owner-review candidate is incomplete")
    return run, post, item, source


def _build_package(session: Session, raw_item_id: int, *, now: datetime) -> EditorialPackage:
    run, post, item, source = _candidate_rows(session, raw_item_id)
    if (
        run.delivery_status != "pending"
        or run.staging_message_id is not None
        or post.telegram_message_id is not None
        or post.published_at is not None
        or post.status != PublicationStatus.HUMAN_REVIEW.value
    ):
        raise DeliveryBlockedError("high-risk owner-review candidate has a delivery receipt")
    outcome = EditorialOutcome.model_validate(run.outcome)
    if (
        outcome.status != PublicationStatus.HUMAN_REVIEW
        or outcome.reason not in OWNER_DECISION_REASONS
        or outcome.draft is None
    ):
        raise DeliveryBlockedError("candidate is not an owner-decidable hold")
    if (post.title, post.body) != (outcome.draft.title, outcome.draft.body):
        raise DeliveryBlockedError("stored high-risk draft changed before owner review")
    lock_editorial_city(session, source.city)
    members = _event_items(session, anchor=item, anchor_source=source)
    snapshots = [_snapshot_member(member, policy) for member, policy in members]
    frozen = run.evidence.get("documents")
    if frozen != snapshots and not (
        _missing_official_source(run) and late_official_evidence(run, members, now)
    ):
        raise DeliveryBlockedError("high-risk evidence bundle changed before owner review")
    assert_primary_evidence(
        [policy.ownership for _, policy in members], outcome.ranking.category, outcome.draft,
        [f"{member.title}\n{member.body}" for member, _ in members],
        independent_sensitive=outcome.reason == SENSITIVE_TOPIC_REASON and not _cultural_hold(run),
    )
    primary = EvidenceDocument.model_validate(run.evidence)
    normalized = outcome.model_copy(
        update={
            # Package evaluation immediately converts this asserted READY state back to
            # HUMAN_REVIEW because the category remains high-risk. The normalization is
            # only an input to the same two-review package contract used by safe news.
            "status": PublicationStatus.READY,
            "reason": "owner_review_candidate",
        }
    )
    presentation = None
    selection = outcome.ranking.selection
    if selection is not None:
        profile = load_city_profile(source.city)
        presentation = build_presentation(
            session, item.id, tuple(_document(member) for member, _ in members),
            document_ids=[member.id for member, _ in members], profile=profile,
            rubric_id=selection.rubric_id, source_url=next(
                (member.url for member, policy in members
                 if policy.ownership.strip().casefold() == "official"), item.url,
            ),
        )
        draft = outcome.draft.model_copy(update={"title": presentation_title(outcome.draft.title)})
        draft = present_draft(draft, presentation, category=outcome.ranking.category)
        presentation = bind_native_map_draft(presentation, draft)
        normalized = normalized.model_copy(update={"draft": draft})
    placeholders = [
        {
            "reviewer_id": f"pending-{role}",
            "role": role,
            "source_id": item.source_id,
            "article_id": item.external_id,
            "context_sha256": "0" * 64,
            "draft_sha256": "0" * 64,
            "reviewed_at": datetime.now(UTC).isoformat(),
            "verdict": "hold",
            "score": 0,
            "flags": ["pending_review"],
            "live_source_checked": False,
        }
        for role in ("facts", "utility")
    ]
    payload = {
        "version": 2,
        "policy_version": "subscription-editorial-v2",
        "city": source.city,
        "raw_item_id": item.id,
        "source_id": item.source_id,
        "article_id": item.external_id,
        "urgent": False,
        "evidence": primary.model_dump(mode="json"),
        "event": {
            "event_key": event_key(_candidate(item)),
            "editorial_rule_version": "belgrade-editorial-v2",
            "documents": snapshots,
        },
        "outcome": normalized.model_dump(mode="json"),
        "reviews": placeholders,
    }
    if presentation is not None:
        payload["presentation"] = presentation.model_dump(mode="json")
    return EditorialPackage.model_validate_json(json.dumps(payload))


def _persist_reviewed_package(
    session: Session,
    raw_item_id: int,
    package: EditorialPackage,
    outcome: EditorialOutcome,
    *, version: str | None = None,
) -> None:
    run, post, item, source = _candidate_rows(session, raw_item_id)
    if ("_package" in run.outcome or run.delivery_status != "pending"
            or version is not None and _owner_version(run) != version):
        raise DeliveryBlockedError("high-risk candidate changed during review")
    lock_editorial_city(session, source.city)
    members = _event_items(session, anchor=item, anchor_source=source)
    current_snapshots = [_snapshot_member(member, policy) for member, policy in members]
    assert package.event is not None
    package_snapshots = [
        document.model_dump(mode="json") for document in package.event.documents
    ]
    if (
        package.event.event_key != event_key(_candidate(item))
        or package_snapshots != current_snapshots
    ):
        raise DeliveryBlockedError("evidence changed during independent review")
    if package.presentation is not None:
        verify_stored_presentation(
            session, item.id, tuple(package.event.documents),
            document_ids=[member.id for member, _ in members], presentation=package.presentation,
        )
    if run.evidence.get("documents") != current_snapshots:
        if version is None or not _missing_official_source(run):
            raise DeliveryBlockedError("evidence changed before review")
        run.evidence = {**run.evidence, "documents": current_snapshots}
    metadata = {
        key: value for key, value in run.outcome.items() if key.startswith("_")
    }
    original = run.outcome.get("reason")
    if "_owner_reason" not in metadata and original in OWNER_DECISION_REASONS:
        metadata["_owner_reason"] = original
    run.outcome = {
        **outcome.model_dump(mode="json"),
        **metadata,
        "_package": package.model_dump(mode="json"),
        "_package_sha256": _package_sha256(package),
    }
    post.category = package.outcome.ranking.category
    post.status = PublicationStatus.HUMAN_REVIEW.value
    post.title = package.outcome.draft.title
    post.body = package.outcome.draft.body
    post.confidence = Decimal(str(outcome.confidence))
    session.commit()


_REASON_TEXT = {
    "source_auto_publish_disabled": "этот источник включён только через ваше решение",
    "category_not_auto_publishable": "эта категория не публикуется автоматически",
    "package_requires_review": (
        "проверки пройдены, но автоматически выходят только транспорт и события"),
    "policy_requires_human_review": "по правилам канала эта тема решается человеком",
    "sensitive_topic_requires_human_review": (
        "в тексте есть несовершеннолетний, пропажа, смерть, насилие или здоровье человека"),
    "borderline_relevance": (
        "ранжирование сомневалось, нужна ли такая новость (релевантность высокая); "
        "факты проверены"),
}
_HIGH_RISK_TEXT = {"politics": "политика", "law": "право", "tax": "налоги",
                   "medicine": "медицина", "banking": "банки", "immigration": "иммиграция"}
_CODE = re.compile(r"[^A-Za-z0-9_]")


def owner_reason_text(reason: str, category: str) -> str:
    """One plain sentence: why this story reached the owner instead of being published."""
    text = _REASON_TEXT.get(reason)
    if text is None:
        return f"причина: {_CODE.sub('', reason)[:60]}"
    if reason == "policy_requires_human_review":
        topic = _HIGH_RISK_TEXT.get(category.strip().lower())
        if topic:
            return f"тема «{topic}» по правилам канала решается человеком"
    return text


_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,40}")
_DETAIL = re.compile(r"[A-Za-z0-9_.:() -]{1,100}")


def summarize_preparation_audit(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per blocked candidate: error type and each review's verdict, score, flags and rubric.

    Review text, reasons and hashes are never copied; at most five candidates are kept.
    """
    details: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    for entry in entries:
        role = entry.get("role")
        if role == "owner_review_prepare" and entry.get("status") == "started":
            pending = []
        elif role in ("facts", "utility"):
            review: dict[str, Any] = {"role": role}
            if isinstance(entry.get("verdict"), str) and _TOKEN.fullmatch(entry["verdict"]):
                review["verdict"] = entry["verdict"]
            score = entry.get("computed_score", entry.get("score"))
            if type(score) is int:
                review["score"] = score
            flags = entry.get("flags")
            review["flags"] = [flag for flag in (flags if isinstance(flags, list) else [])[:5]
                               if isinstance(flag, str) and _TOKEN.fullmatch(flag)]
            rubric = entry.get("rubric")
            if isinstance(rubric, dict):
                review["rubric"] = {key: value for key, value in rubric.items()
                                    if isinstance(key, str) and _TOKEN.fullmatch(key)
                                    and type(value) is int}
            pending.append(review)
        elif role == "owner_review_prepare" and entry.get("status") == "blocked":
            raw_item_id = entry.get("raw_item_id")
            error_type = entry.get("error_type")
            if type(raw_item_id) is int and isinstance(error_type, str):
                detail = entry.get("error_detail")
                item: dict[str, Any] = {"raw_item_id": raw_item_id,
                                        "error_type": error_type[:40], "reviews": pending[-3:]}
                if isinstance(detail, str) and _DETAIL.fullmatch(detail):
                    item["error_detail"] = detail
                details.append(item)
            pending = []
    return details[:5]


def _live_fetcher(
    package: EditorialPackage,
    fetcher: Callable[[EditorialPackage], tuple[EvidenceDocument, ...]],
) -> Callable[[], tuple[EvidenceDocument, ...]]:
    def live() -> tuple[EvidenceDocument, ...]:
        return fetcher(package)

    return live


class _OwnerReviewAttempt:
    """Отличаем разрыв до первого решения от повтора после замечаний проверяющих."""

    def __init__(self, provider: StructuredAIProvider,
                 audit: Callable[[dict[str, Any]], None] | None) -> None:
        self.provider = provider
        self.audit = audit
        self.stages: list[str] = []
        self.facts_approved = False
        self.interruption: GeminiWorkerError | None = None
        self.format_stage: str | None = None
        self.server_delay = False
        self.early_repair = False
        self.initial_round = 0

    def record(self, entry: dict[str, Any]) -> None:
        self.format_stage = None
        if (not self.stages and entry.get("repair_attempt") == 0
                and entry.get("role") in ("date_guard", "language_guard")):
            self.early_repair = True
        if entry.get("repair_attempt") == self.initial_round:
            if (entry.get("role") == "facts_format_retry"
                    and self.stages == ["independent_facts"]):
                self.format_stage = "independent_facts"
            elif (entry.get("role") == "utility_format_retry" and self.facts_approved
                  and self.stages == ["independent_facts", "independent_utility"]):
                self.format_stage = "independent_utility"
            elif (entry.get("role") == "facts_answer_retry"
                  and self.stages == ["independent_facts"]):
                # Повтор сверки покрытия запрошен до окончательного вердикта
                # по фактам. Отрицательное решение по пользе сюда не попадает.
                self.stages.pop()
        if self.format_stage:
            # Повтор заменяет ответ без вердикта только при распознавании этапа.
            # Оба вызова остаются в бюджете и журнале, одобрение фактов сохраняется.
            self.stages.pop()
        else:
            self.facts_approved = (
                entry.get("role") == "facts" and entry.get("verdict") == "approve"
                and entry.get("flags") == [] and entry.get("computed_score", 0) >= 75
            )
        if self.audit is not None:
            self.audit(entry)

    def generate_json(self, *, task: str, **kwargs: Any) -> str:
        if (self.early_repair and self.stages in (["repair_draft"], ["repair_draft"] * 2)
                and task == "independent_facts"):
            self.initial_round = len(self.stages)
            self.early_repair = False
            self.stages.clear()
        self.stages.append(task)
        try:
            return self.provider.generate_json(task=task, **kwargs)
        except GeminiWorkerError as error:
            self.server_delay = error.phase == "http_error_5xx" and error.server_delay is True
            if (self.stages == ["independent_facts"]
                    or self.early_repair and self.stages in (["repair_draft"], ["repair_draft"] * 2)
                    or self.facts_approved
                    and self.stages == ["independent_facts", "independent_utility"]):
                self.interruption = error
            raise

    def format_interrupted(self, error: Exception) -> bool:
        """Оба ответа нарушили схему. Ошибка проверки источника сюда не попадает."""
        if not isinstance(error, StructuredOutputError) or not self.format_stage:
            return False
        expected = [self.format_stage]
        if self.format_stage == "independent_utility":
            expected.insert(0, "independent_facts")
        return (error.stage == self.format_stage and isinstance(error.__cause__, ValidationError)
                and self.stages == expected)

    def can_retry(self, error: Exception) -> bool:
        if not isinstance(error, GeminiWorkerError) or self.interruption is not error:
            return False
        if error.phase == "http_error_5xx":
            if error.quota:
                return False
            if error.server_delay:
                return (error.server_delay is True and error.delay_within_30m is True
                        and error.transient_http is False)
            return error.transient_http is True
        quota = safe_quota(error.quota)
        return (error.phase == "http_error_429" and 0 < quota.get("retry_seconds", 0) <= 600
                and all(limit["period"] == "minute" and limit.get("limit") != 0
                        for limit in quota.get("limits", [])))


def _worker_detail(error: GeminiWorkerError) -> str:
    """В сводке оставляем только известные коды, без ответа провайдера."""
    if error.phase == "http_error_5xx":
        if error.server_delay is True:
            if error.delay_within_30m is True:
                return "http_error_5xx.delay_within_30m"
            return "http_error_5xx.server_delay"
        if error.transient_http is True:
            return "http_error_5xx.transient"
        return "http_error_5xx"
    if error.phase in ("http_error_429", "http_error_4xx", "quota_cooldown"):
        return error.phase
    return "gemini_worker_error"


_REVIEW_FIELDS = {
    "verdict", "score", "flags", "reason", "rubric", "local_relevance", "practical_value",
    "timeliness", "clarity", "facts_check", "policy_version", "publication_scope",
    "scope_claim_ids", "linked_update_check", "segments", "field", "text", "assessment",
    "claim_ids", "quote_ids", "citations", "source_id", "url", "quote",
}


def _block_detail(error: Exception, phase: str | None) -> str | None:
    """Фиксированные коды без текста источника, черновика и ответов моделей."""
    if isinstance(error, GeminiWorkerError):
        return _worker_detail(error)
    if isinstance(error, DeliveryBlockedError):
        if error.args == ("official primary evidence is required",):
            return "official_evidence_required"
        if error.args == ("high-risk package failed independent review",):
            return "independent_review_blocked"
    if (isinstance(error, StructuredOutputError)
            and error.stage in ("independent_facts", "independent_utility", "repair_draft")
            and isinstance(error.__cause__, ValidationError)):
        issues = error.__cause__.errors(
            include_url=False, include_context=False, include_input=False)
        code = issues[0]["type"] if issues else "other"
        path = issues[0]["loc"] if issues and code != "extra_forbidden" else ()
        field = next((part for part in reversed(path) if part in _REVIEW_FIELDS), None)
        prefix = "review_format_interrupted." if phase == "review_format_interrupted" else ""
        detail = f"{error.stage}.{code if code in REVIEW_FORMAT_CODES else 'other'}"
        return prefix + detail + (f".{field}" if field else "")
    return None


def _record_owner_failure(
    session: Session, raw_id: int, claimed_at: datetime, error: Exception, *,
    phase: str | None, reserve: bool,
) -> None:
    """Причина каждой истраченной проверки, включая GPT вне журнала приёма."""
    from relocant_media.ai.diagnostics import ReviewEvidenceChanged
    from relocant_media.ai.openai_responses import (
        OpenAICycleBudgetExceeded,
        OpenAIQuotaUnavailable,
        OpenAIReserveError,
    )
    from relocant_media.services.source_replacement import SourceUnavailableError

    record = _read_record(session, raw_id)
    if not record or record.status != "waiting":
        return
    data = record.details
    attempt = data.get("owner_prepare_attempts")
    if (data.get("next_action") != "owner_prepare" or data.get("raw_item_id") != raw_id
            or type(attempt) is not int or not 1 <= attempt <= 3
            or data.get("owner_prepare_after") != (claimed_at + _OWNER_PREPARE_DELAY).isoformat()):
        return
    detail = _block_detail(error, phase)
    if not detail:
        detail = next((code for exc, code in (
            (OpenAICycleBudgetExceeded, "reserve_budget"),
            (OpenAIQuotaUnavailable, "reserve_quota"),
            (OpenAIReserveError, "reserve_error"),
            (ReviewEvidenceChanged, "evidence_changed"),
            (SourceUnavailableError, "source_unavailable"),
            (StructuredOutputError, "review_format"),
            (DeliveryBlockedError, "delivery_guard"),
        ) if isinstance(error, exc)), "other")
    failures = dict(data.get("owner_prepare_failures", {}))
    failures[str(attempt)] = {"at": claimed_at.isoformat(), "reason": detail,
                              "provider": "reserve" if reserve else "primary"}
    record.details = {**data, "owner_prepare_failures": failures}
    if detail == "official_evidence_required" and attempt == 1:
        # Модель не вызывалась. Следующий проход проверит пополнение набора
        # источников без запроса к модели и без списания второй попытки.
        record.details = {**record.details, "reason": "waiting_for_official_evidence",
                          "owner_prepare_after": claimed_at.isoformat()}


def _owner_version(run: EditorialRun) -> str:
    return hashlib.sha256(canonical_json([run.evidence, run.outcome]).encode()).hexdigest()


def _public_reserve_draft(
    session: Session, raw_id: int, now: datetime, *, after_attempts: int = 0,
) -> bool:
    """Одна неизменная открытая статья, без доставки и ранее принятых решений."""
    from relocant_media.services.gpt_fallback import _registered_public, _registry
    from relocant_media.services.material_lifecycle import (
        _fingerprint,
        _owner_reviews,
        _validate,
    )

    record = _read_record(session, raw_id)
    if record is None:
        return False
    data = record.details
    if (not _validate(data) or data.get("raw_item_id") != raw_id
            or data.get("state") != "waiting" or data.get("next_action") != "owner_prepare"
            or data.get("reason") != "waiting_for_owner_review_preparation"
            or data.get("delivery_attempts") != 0
            or any(key in data for key in ("lifecycle_root_raw_id", "replacement_raw_item_id"))
            or (after_attempts != 2 and "owner_prepare_interrupted" in data)
            or _stamp(data["deadline_at"]) < now + RESERVE_MIN_REMAINING):
        return False
    fallback = data.get("attempt_kind") == "fallback" and data.get("fallback_attempts") == 1
    if after_attempts:
        primary = (data.get("attempt_kind") == "primary" and data.get("attempts") == 1
                   and data.get("fallback_attempts") == 0)
        if (after_attempts not in (1, 2) or data.get("owner_prepare_attempts") != after_attempts
                or not (fallback or primary)
                or (after_attempts == 2 and data.get("owner_prepare_interrupted")
                    not in ("http_error_5xx", None))):
            return False
    elif not fallback or any(k in data for k in (
        "owner_prepare_attempts", "owner_prepare_after",
        "owner_gemini_until", "owner_quota_version", "owner_first_5xx_version",
        "owner_first_quota_version",
    )):
        return False
    run, post, item, source = _candidate_rows(session, raw_id)
    draft = run.outcome.get("draft")
    return (source.source_type == "news_media" and source.ownership == "media"
            and source.auto_publish and not source.high_risk
            and run.delivery_status == "pending" and run.staging_message_id is None
            and post.telegram_message_id is None and post.published_at is None
            and run.outcome.get("status") == post.status == "human_review"
            and isinstance(draft, dict)
            and (post.title, post.body) == (draft.get("title"), draft.get("body"))
            and run.outcome.get("reason") == "policy_requires_human_review"
            and not any(key in run.outcome for key in (
                "_reader_submission_id", "_package", "_owner_review", "_owner_reason",
                "_rich_delivery", "_media_delivery"))
            and data.get("fingerprints") == {str(raw_id): _fingerprint(item)}
            and run.evidence.get("documents") == [_snapshot_member(item, source)]
            and EvidenceDocument.model_validate(run.evidence) == _document(item)
            and not any(r.payload.get("raw_item_id") == raw_id for r in _owner_reviews(session))
            and _registered_public(item, source, _registry().get(source.id)))


def _remember_owner_pause(
    session: Session, raw_id: int, claimed_at: datetime, failed_at: datetime,
    error: GeminiWorkerError, version: str, *, delayed: bool, short_quota: bool,
) -> None:
    seconds = safe_quota(error.quota).get("retry_seconds", 0)
    quota = error.phase == "http_error_429" and seconds > _OWNER_PREPARE_DELAY.total_seconds()
    if not (quota or delayed or short_quota) or failed_at < claimed_at:
        return
    record = _read_record(session, raw_id)
    after = (failed_at if delayed else claimed_at) + _OWNER_PREPARE_DELAY
    if (record is None or record.status != "waiting"
            or record.details.get("owner_prepare_after") != after.isoformat()):
        return
    data = record.details
    attempts = data.get("owner_prepare_attempts")
    if type(attempts) is not int or attempts not in (1, 2):
        return
    if attempts == 2 and not (
        delayed and data.get("owner_prepare_interrupted") == "http_error_5xx"
        and data.get("owner_first_5xx_version") == version
        or quota and "owner_prepare_interrupted" not in data
        and version in (data.get("owner_first_quota_version"), data.get("owner_first_5xx_version"))
    ):
        return
    try:
        if not _public_reserve_draft(session, raw_id, failed_at, after_attempts=attempts):
            return
    except (DeliveryBlockedError, ValueError):
        return
    run = session.get(EditorialRun, raw_id)
    if not run or _owner_version(run) != version:
        return
    if delayed and attempts == 1:
        # Если после паузы уже не хватит времени, вторая штатная попытка
        # доступна резерву только во время паузы и для этой же версии.
        data = {**data, "owner_first_5xx_version": version}
        if _stamp(data["deadline_at"]) >= after + RESERVE_MIN_REMAINING:
            record.details = data
            return
    elif attempts == 1:
        data = {**data, "owner_first_quota_version": version}
        if short_quota:
            record.details = data
            return
    until = after if delayed else failed_at + timedelta(seconds=seconds)
    record.details = {**data, "owner_quota_version": version,
                      "owner_gemini_until": until.isoformat()}


def _paused_version_matches(session: Session, raw_id: int, now: datetime) -> bool:
    record = _read_record(session, raw_id)
    run = session.get(EditorialRun, raw_id)
    return (record is not None and record.status == "waiting" and run is not None
            and record.details.get("owner_quota_version") == _owner_version(run)
            and _public_reserve_draft(session, raw_id, now,
                                      after_attempts=record.details["owner_prepare_attempts"]))


def paused_owner_draft(
    engine: Engine, now: datetime, *, primary_paused: bool = False,
) -> int | None:
    """Ближайший срок среди открытых черновиков, прерванных паузой Gemini."""
    pending = pending_owner_decision_holds(engine, now=now, quota_reserve=True,
                                          primary_paused=primary_paused)
    choices = []
    with Session(engine) as session:
        for raw_id in pending:
            record = _read_record(session, raw_id)
            try:
                if record is not None and _paused_version_matches(session, raw_id, now):
                    choices.append((_stamp(record.details["deadline_at"]), raw_id))
            except (DeliveryBlockedError, ValueError):
                continue
    return min(choices)[1] if choices else None


def prepare_owner_decision_holds(
    engine: Engine,
    provider: StructuredAIProvider,
    live_documents: Callable[[EditorialPackage], tuple[EvidenceDocument, ...]],
    *,
    limit: int = 5,
    now: datetime | None = None,
    audit: Callable[[dict[str, Any]], None] | None = None,
    cooldown_remaining: Callable[[], float] | None = None,
    reserve_raw_id: int | None = None,
    quota_reserve: bool = False,
    primary_paused: bool = False,
) -> dict[str, int]:
    """Attach two fresh independent reviews while preserving final HUMAN_REVIEW status."""
    prepared = 0
    blocked = 0
    if quota_reserve and (type(reserve_raw_id) is not int or reserve_raw_id <= 0):
        raise ValueError("Нужен номер открытой статьи для повторной проверки")
    pending = pending_owner_decision_holds(engine, now=now, quota_reserve=quota_reserve,
                                          primary_paused=primary_paused)
    if reserve_raw_id is not None:
        pending = [i for i in pending if type(reserve_raw_id) is int and i == reserve_raw_id]
    for raw_item_id in pending[:limit]:
        # Один клиент обслуживает весь проход. Пока сервер требует паузу,
        # следующий черновик нельзя проверять или списывать его попытку.
        if cooldown_remaining is not None and cooldown_remaining() > 0:
            break
        claimed_at = now or datetime.now(UTC)
        version = None
        claimed = False
        attempt = _OwnerReviewAttempt(provider, audit)
        if audit is not None:
            audit({"role": "owner_review_prepare", "raw_item_id": raw_item_id, "status": "started"})
        try:
            with Session(engine) as session:
                if quota_reserve:
                    if not _paused_version_matches(session, raw_item_id, claimed_at):
                        continue
                elif (reserve_raw_id is not None
                        and not _public_reserve_draft(session, raw_item_id, claimed_at)):
                    continue
                if not owner_preparation_due(
                    session, raw_item_id, now=claimed_at, claim=True, quota_reserve=quota_reserve,
                    primary_paused=primary_paused,
                ):
                    continue
                session.commit()
                claimed = True
                package = _build_package(session, raw_item_id, now=claimed_at)
                if reserve_raw_id is None:
                    run = session.get(EditorialRun, raw_item_id)
                    if run:
                        version = _owner_version(run)
            package = review_with_repairs(
                package,
                attempt,
                _live_fetcher(package, live_documents),
                audit=attempt.record,
            )
            evaluated = evaluate_package(package)
            if (
                not owner_reviewable(package, evaluated)
                or evaluated.draft is None
                or any(
                    review.verdict != "approve"
                    or review.score < 75
                    or review.flags
                    or not review.live_source_checked
                    for review in package.reviews
                )
            ):
                raise DeliveryBlockedError("high-risk package failed independent review")
            with Session(engine) as session:
                _persist_reviewed_package(session, raw_item_id, package, evaluated.model_copy(
                    update={"status": PublicationStatus.HUMAN_REVIEW,
                            "reason": "package_requires_review"}), version=version)
            prepared += 1
        except Exception as error:
            blocked += 1
            phase = None
            if isinstance(error, GeminiWorkerError) and attempt.can_retry(error):
                phase = error.phase
            elif attempt.format_interrupted(error):
                phase = "review_format_interrupted"
            delayed = phase == "http_error_5xx" and attempt.server_delay
            interruption = attempt.interruption if attempt.interruption is error else None
            if claimed:
                failed_at = now or datetime.now(UTC)
                with Session(engine) as session, session.begin():
                    _record_owner_failure(session, raw_item_id, claimed_at, error,
                                          phase=phase, reserve=reserve_raw_id is not None)
                    if phase and not quota_reserve:
                        defer_interrupted_owner_review(
                            session, raw_item_id, claimed_at=claimed_at, failed_at=failed_at,
                            phase=phase, server_delay=attempt.server_delay,
                        )
                    if (not quota_reserve and version and interruption
                            and (interruption.phase == "http_error_429" or delayed)):
                        _remember_owner_pause(session, raw_item_id, claimed_at, failed_at,
                                              interruption, version, delayed=delayed,
                                              short_quota=phase == "http_error_429")
            if audit is not None:
                detail = _block_detail(error, phase)
                audit(
                    {
                        "role": "owner_review_prepare",
                        "raw_item_id": raw_item_id,
                        "status": "blocked",
                        "error_type": type(error).__name__,
                        **({"error_detail": detail} if detail else {}),
                    }
                )
            # Для 5xx с Retry-After клиент передаёт только признак, без
            # обратного отсчёта. Не занимаем попытку следующего черновика.
            if attempt.server_delay:
                break
    return {"prepared": prepared, "blocked": blocked}
