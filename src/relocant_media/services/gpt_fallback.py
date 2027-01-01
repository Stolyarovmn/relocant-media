"""Ограниченный публичный запрос для подписочного GPT; без AI, сети и записи.

Внешний воркер проверяет хеш конверта, заново читает живые источники и только
после повторной валидации вызывает штатный import_package. Этот модуль не даёт
разрешение на публикацию и не ослабляет ограничения источников/категорий.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import AwareDatetime, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from relocant_media.ai.channel_style import writing_brief
from relocant_media.ai.linked_update import PublishedPostReference
from relocant_media.ai.models import EvidenceDocument, PublicationStatus
from relocant_media.ai.package import (
    EditorialPackage,
    PackageEventDocument,
    StrictModel,
    canonical_json,
    evaluate_package,
    package_coverage_reason,
)
from relocant_media.domain.audience import local_utility_notice
from relocant_media.domain.city_profile import CityEditorialProfile, load_city_profile
from relocant_media.domain.dedup import event_key, find_repeated_publication
from relocant_media.domain.editorial_products import EditorialPresentation
from relocant_media.domain.freshness import RESERVE_MIN_REMAINING, evidence_freshness
from relocant_media.domain.policy import SOURCE_REPLACED_REASON
from relocant_media.domain.source_locations import is_public_https_url
from relocant_media.queue_limits import MAX_PRIMARY_ITEMS
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services.editorial import (
    MAX_CANDIDATE_TEXT,
    MAX_DOCUMENT_BODY,
    MAX_DOCUMENT_TITLE,
    MAX_DOCUMENTS,
    _candidate,
    _event_items,
    _reviewed_event_item,
    _snapshot_member,
)
from relocant_media.services.editorial_products import (
    build_presentation,
    recent_publications,
    verify_stored_presentation,
)
from relocant_media.services.event_eligibility import event_content_reason
from relocant_media.services.flight_review import flight_review_marker, flight_review_reference
from relocant_media.services.material_lifecycle import (
    FALLBACK_WAIT,
    MATERIAL_TTL,
    LifecycleBlockedError,
    _read_record,
    _stamp,
    _validate,
    can_offer_fallback,
    can_retry_snapshot,
    ensure_not_terminal,
    fallback_reissued_at,
    response_deadline,
    unstarted_quota_media,
)
from relocant_media.services.native_map import bind_native_map_draft
from relocant_media.services.policy_reassessment import eligible_policy_reassessment
from relocant_media.services.venue_event_evidence import is_undated_venue_source
from relocant_media.sources.registry import SourceConfig, load_source_registry
from relocant_media.storage.models import EditorialRun, Post, RawItem, Source

REQUEST_TTL = timedelta(hours=4)
MAX_REQUEST_BYTES = 512 * 1024
MAX_CANDIDATES = 5
GEMINI_FAILURES = frozenset({
    "GeminiWorkerError", "GeminiCallTimeout", "GeminiQuotaCooldown", "StructuredOutputError",
})
_RECOVERABLE_FAILURES = GEMINI_FAILURES | {"SourceUnavailableError"}
_TASK = "editorial-primary:belgrade"


class FallbackDeferredReason(StrEnum):
    SENSITIVE_REVIEW = "sensitive_review_required"
    SOURCE_CONFIRMATION = "source_confirmation_missing"
    INDEPENDENT_REVIEW = "independent_review_incomplete"


class FallbackValidationError(ValueError):
    """Запрос или результат перестал соответствовать разрешённому резерву."""

    def __init__(self, message: str, *, code: str = "validation") -> None:
        super().__init__(message)
        # Фиксированный безопасный код причины для логов Actions.
        self.code = code


class _CandidateRequest(StrictModel):
    raw_item_id: int = Field(gt=0)
    source_id: str = Field(min_length=1, max_length=200)
    article_id: str = Field(min_length=1, max_length=1000)
    event_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    documents: list[PackageEventDocument] = Field(min_length=1, max_length=MAX_DOCUMENTS)
    presentation_by_rubric: dict[str, EditorialPresentation]
    flight_review_parent: PublishedPostReference | None = None
    respond_by: AwareDatetime | None = None
    fallback_reissued_at: AwareDatetime | None = None


class _FallbackRequest(StrictModel):
    version: Literal[1]
    scheduler_run_id: int = Field(gt=0)
    created_at: AwareDatetime
    profile_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    city_profile: CityEditorialProfile
    writing_brief: dict[str, Any] | None = None
    batch_request_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    batch_result_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    candidates: list[_CandidateRequest] = Field(min_length=1, max_length=MAX_CANDIDATES)
    published_post_refs: list[PublishedPostReference] = Field(default_factory=list, max_length=8)


def _utc(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise FallbackValidationError("Нужно время с часовым поясом")
    return now.astimezone(UTC)


def _bounded_json(value: Any) -> str:
    text = canonical_json(value)
    if len(text.encode("utf-8")) > MAX_REQUEST_BYTES:
        raise FallbackValidationError("Превышен размер резервного запроса")
    return text


def _failed_ids(run: SchedulerRun, now: datetime) -> list[int]:
    if (
        run.task_key != _TASK
        or run.task_type != "editorial_primary"
        or run.city != "belgrade"
        or run.status not in {"partial", "failed"}
        or run.finished_at is None
        or not timedelta(0) <= now - run.finished_at <= REQUEST_TTL
        or run.started_at > run.finished_at
    ):
        return []
    errors = run.details.get("processing_errors")
    result: list[int] = []
    for key in ("flight_review_ids", "lifecycle_fallback_ids"):
        fallback_ids = run.details.get(key)
        cap = MAX_PRIMARY_ITEMS if key == "lifecycle_fallback_ids" else MAX_CANDIDATES
        if (isinstance(fallback_ids, list) and len(fallback_ids) <= cap
                and all(type(raw_id) is int and raw_id > 0 for raw_id in fallback_ids)
                and len(set(fallback_ids)) == len(fallback_ids)):
            result.extend(raw_id for raw_id in fallback_ids if raw_id not in result)
    for error in errors if isinstance(errors, list) else []:
        if not isinstance(error, dict):
            continue
        raw_id = error.get("raw_item_id")
        if (
            isinstance(error.get("error_type"), str)
            and error["error_type"] in _RECOVERABLE_FAILURES
            and type(raw_id) is int
            and raw_id > 0
            and raw_id not in result
        ):
            result.append(raw_id)
    # Сначала сохраняем порядок уже открытого резерва и ошибок реальных попыток.
    deferred = run.details.get("quota_fallback_ids")
    if (isinstance(deferred, list) and len(deferred) <= MAX_PRIMARY_ITEMS
            and all(type(i) is int and i > 0 for i in deferred)
            and len(set(deferred)) == len(deferred)):
        result.extend(i for i in deferred if i not in result)
    # Новое предложение не вытесняет уже назначенные ошибки и текущую очередь.
    renewed = run.details.get("renewed_quota_media_count")
    ids = run.details.get("lifecycle_fallback_ids")
    if (type(renewed) is int and isinstance(ids, list)
            and 0 < renewed <= len(ids) <= MAX_PRIMARY_ITEMS):
        result.sort(key=lambda i: i in ids[-renewed:])
    return result


def _public_host(url: str) -> str | None:
    # Проверяем HTTP по тем же правилам, что HTTPS; только стандартные порты.
    if any(character.isspace() or ord(character) < 32 or character == "\\" for character in url):
        return None
    try:
        parts = urlsplit(url)
        check = url
        if parts.scheme == "http":
            if (
                parts.port not in {None, 80}
                or parts.username is not None
                or parts.password is not None
            ):
                return None
            check = urlunsplit(
                ("https", parts.hostname or "", parts.path, parts.query, parts.fragment)
            )
        if not is_public_https_url(check):
            return None
        return (parts.hostname or "").removeprefix("www.")
    except ValueError:
        return None


def _registered_public(item: RawItem, source: Source, config: SourceConfig | None) -> bool:
    if config is None or not source.enabled or source.city != "belgrade":
        return False
    registry_host = _public_host(str(config.url))
    allowed = {
        registry_host,
        *(host.removeprefix("www.") for host in config.extraction.approved_hosts),
    }
    return bool(
        registry_host
        and _public_host(item.url) in allowed
        and _public_host(item.url) is not None
        and _public_host(source.url) == registry_host
        and source.source_type == config.source_type
        and source.ownership == config.ownership
        and source.high_risk == config.policy.high_risk
        and source.auto_publish == config.policy.auto_publish
    )


def _recent_runs(session: Session, now: datetime) -> list[SchedulerRun]:
    return list(session.scalars(
        select(SchedulerRun).where(
            SchedulerRun.task_key == _TASK,
            SchedulerRun.city == "belgrade",
            SchedulerRun.status.in_(("partial", "failed")),
            SchedulerRun.finished_at >= now - REQUEST_TTL,
            SchedulerRun.finished_at <= now,
        ).order_by(SchedulerRun.id.desc()).execution_options(populate_existing=True)
    ))


def _registry() -> dict[str, SourceConfig]:
    return {source.id: source for source in load_source_registry(Path("cities/belgrade/sources"))}


def refresh_target(session: Session, run: SchedulerRun, original_id: int) -> int:
    """Серверная квитанция разрешает другой ID только в исходном задании."""
    receipts = run.details.get("gpt_evidence_refresh", {})
    if not isinstance(receipts, dict):
        raise FallbackValidationError("Некорректная квитанция пересъёма")
    receipt = receipts.get(str(original_id))
    if receipt is None:
        return original_id
    if not isinstance(receipt, dict):
        raise FallbackValidationError("Некорректная квитанция пересъёма")
    raw_id = receipt.get("replacement_raw_item_id")
    if raw_id is None:
        return original_id
    marker = session.get(EditorialRun, original_id, populate_existing=True)
    if (type(raw_id) is not int or not 0 < raw_id < 2**63 or raw_id == original_id
            or marker is None or marker.post_id is not None
            or marker.outcome.get("reason") != SOURCE_REPLACED_REASON
            or marker.outcome.get("replacement_raw_item_id") != raw_id):
        raise FallbackValidationError("Нет связанной серверной записи о замене источника")
    return raw_id


def pending_gpt_ids(session: Session, *, now: datetime,
                    resumed_media_ids: frozenset[int] = frozenset()) -> set[int]:
    """Give the subscription monitor a bounded first chance after a Gemini failure."""
    now = _utc(now)
    from relocant_media.services.gpt_batch_fallback import pending_batch_ids

    batch_ids = pending_batch_ids(session, now=now)
    with session.no_autoflush:
        failed_ids = {
            refresh_target(session, run, raw_id)
            for run in _recent_runs(session, now) for raw_id in _failed_ids(run, now)
        }
        if not failed_ids:
            return batch_ids
        registry = _registry()
        unresolved = session.execute(select(RawItem, Source).join(Source).where(
            RawItem.id.in_(failed_ids),
        ))
        # Только первичный отбор передаёт номера после окончания паузы.
        # Отдельные задания сравнения и проверки резерва сохраняют свои ограничения.
        return batch_ids | {item.id for item, source in unresolved
                if item.id not in resumed_media_ids
                and _registered_public(item, source, registry.get(source.id))
                and can_offer_fallback(session, item.id, now=now)
                and (session.get(EditorialRun, item.id, populate_existing=True) is None
                     or flight_review_marker(session.get(EditorialRun, item.id)) is not None
                     or eligible_policy_reassessment(session, item.id, now=now)
                     or can_retry_snapshot(session, item.id, now=now))}


def _ensure_fallback_open(session: Session, raw_id: int, *, now: datetime) -> None:
    # Старую отправку можно только сверить; import_package отдельно требует точный хеш.
    existing = session.get(EditorialRun, raw_id, populate_existing=True)
    if existing is not None and existing.delivery_status == "sent":
        return
    try:
        ensure_not_terminal(session, raw_id, now=now)
    except LifecycleBlockedError as error:
        raise FallbackValidationError(str(error), code="material_closed") from error


def _candidate_respond_by(session: Session, raw_id: int, *, request_end: datetime) -> str:
    """Подсказать обработчику срок на момент экспорта. При импорте используется БД."""
    deadline = response_deadline(session, raw_id)
    return min(request_end, deadline or request_end).isoformat()


def _candidate_request(
    session: Session,
    raw_id: int,
    *,
    profile: CityEditorialProfile,
    registry: dict[str, SourceConfig],
    now: datetime,
) -> dict[str, Any]:
    _ensure_fallback_open(session, raw_id, now=now)
    item = session.get(RawItem, raw_id, populate_existing=True)
    source = session.get(Source, item.source_id, populate_existing=True) if item else None
    if (
        item is None
        or source is None
        or not _registered_public(item, source, registry.get(source.id))
    ):
        raise FallbackValidationError("Материал не относится к публичному реестру")
    members = _event_items(session, anchor=item, anchor_source=source)
    if not 1 <= len(members) <= MAX_DOCUMENTS:
        raise FallbackValidationError("Недопустимое число источников события")
    total = 0
    for member, policy in members:
        total += len(member.title) + len(member.body)
        config = registry.get(policy.id)
        fresh = evidence_freshness(
            member.title, member.body, member.published_at, now,
            precision=member.published_at_precision, source_type=policy.source_type,
            verified_at=member.ingested_at, timezone_name=profile.timezone,
        )
        undated_supplement = (
            member.id != item.id
            and member.published_at is None
            and fresh.reason == "publication_date_unknown"
            and config is not None
            and is_undated_venue_source(config)
            and event_content_reason(
                member.title, member.body, now=now, timezone_name=profile.timezone,
            ) is None
        )
        if (
            not _registered_public(member, policy, config)
            or not 1 <= len(member.title) <= MAX_DOCUMENT_TITLE
            or not 1 <= len(member.body) <= MAX_DOCUMENT_BODY
            or total > MAX_CANDIDATE_TEXT
            or (fresh.action != "keep" and not undated_supplement)
        ):
            raise FallbackValidationError("Источник закрыт, устарел или превышает лимит")
    snapshots = [_snapshot_member(member, policy) for member, policy in members]
    documents = tuple(
        PackageEventDocument.model_validate_json(canonical_json(snapshot)) for snapshot in snapshots
    )
    request = {
        "raw_item_id": item.id,
        "source_id": source.id,
        "article_id": item.external_id,
        "event_key": event_key(_candidate(item)),
        "documents": snapshots,
        "presentation_by_rubric": {
            rubric.id: build_presentation(
                session, item.id, documents,
                document_ids=[member.id for member, _ in members],
                profile=profile, rubric_id=rubric.id,
            ).model_dump(mode="json")
            for rubric in profile.rubrics
        },
    }
    if (reissued := fallback_reissued_at(session, raw_id)) is not None:
        request["fallback_reissued_at"] = reissued.isoformat().replace("+00:00", "Z")
    parent = flight_review_reference(
        session, session.get(EditorialRun, raw_id), city=profile.city_id, now=now,
    )
    if parent is not None:
        if any(doc.ownership not in {"official", "media"} or doc.high_risk for doc in documents):
            raise FallbackValidationError("Связанная проверка допускает публичные документы")
        request["flight_review_parent"] = parent.model_dump(mode="json")
    return request


def _apply_request_references(request: dict[str, Any], references: list[dict[str, Any]]) -> None:
    parents = [candidate["flight_review_parent"] for candidate in request["candidates"]
               if "flight_review_parent" in candidate]
    unique: dict[int, dict[str, Any]] = {}
    for reference in parents + references:
        unique.setdefault(reference["message_id"], reference)
    if unique:
        request["published_post_refs"] = list(unique.values())[:8]
    else:
        request.pop("published_post_refs", None)


def build_request(
    session: Session, *, now: datetime, scheduler_run_id: int | None = None,
    minimum_response_time: timedelta | None = None,
    include_linked_flights: bool = True,
) -> dict[str, Any] | None:
    """Внешний обмен по-прежнему получает один конверт из пяти тем."""
    requests = _build_requests(session, now=now, scheduler_run_id=scheduler_run_id,
                               minimum_response_time=minimum_response_time,
                               include_linked_flights=include_linked_flights, hosted=None)
    return requests[0] if requests else None


@dataclass
class HostedSelection:
    """Причины остаются внутри редакции до фильтрации по ошибкам текущего прохода."""

    skip_raw_id: int | None = None
    decisions: dict[int, str] = field(default_factory=dict)
    sizes: list[int] = field(default_factory=list)
    resume_ids: frozenset[int] | None = None
    prior_quota_count: int = 0


def _unstarted_media(session: Session, run: SchedulerRun, raw_id: int) -> bool:
    """Повторно проверить первичный журнал, даже если номер есть в расписании."""
    offered = run.details.get("quota_fallback_ids")
    if (run.status != "partial" or not isinstance(offered, list) or raw_id not in offered
            or session.get(EditorialRun, raw_id) is not None):
        return False
    record = _read_record(session, raw_id)
    data = record.details if record else {}
    raw = session.get(RawItem, raw_id)
    source = session.get(Source, raw.source_id) if raw else None
    return source is not None and unstarted_quota_media(data, raw_id, source)


def renew_quota_media(session: Session, *, now: datetime, slots: int) -> list[int]:
    """Новая передача открытых СМИ, если задание GPT истекло раньше паузы Gemini."""
    if not 0 < slots <= MAX_PRIMARY_ITEMS:
        return []
    now = _utc(now)
    # Ищем именно первичное предложение, а не устаревший запрос или ответ GPT.
    runs = session.scalars(select(SchedulerRun).where(
        SchedulerRun.task_key == _TASK, SchedulerRun.task_type == "editorial_primary",
        SchedulerRun.city == "belgrade", SchedulerRun.status == "partial",
        SchedulerRun.finished_at > now - MATERIAL_TTL,
        SchedulerRun.finished_at < now - REQUEST_TTL,
    ).order_by(SchedulerRun.id.desc()))
    offers: dict[int, SchedulerRun] = {}
    for run in runs:
        ids = run.details.get("quota_fallback_ids")
        if (run.finished_at is None or run.started_at > run.finished_at
                or run.details.get("submissions_only") or not isinstance(ids, list)
                or not 1 <= len(ids) <= MAX_PRIMARY_ITEMS
                or any(type(i) is not int or not 0 < i < 2**63 for i in ids)
                or len(set(ids)) != len(ids)
                or type(run.details.get("quota_fallback_count")) is not int
                or run.details["quota_fallback_count"] != len(ids)):
            continue
        for raw_id in ids:
            offers.setdefault(raw_id, run)
    if not offers:
        return []
    active = {i for run in _recent_runs(session, now) for i in _failed_ids(run, now)}
    registry = _registry()
    candidates = []
    for raw_id, origin in offers.items():
        if raw_id in active or not _unstarted_media(session, origin, raw_id):
            continue
        record = _read_record(session, raw_id)
        if record is None or record.status != "waiting" or not _validate(record.details):
            continue
        data = record.details
        if (data["reason"] != "primary_quota_cooldown" or data.get("delivery_attempts")
                or data.get("lifecycle_root_raw_id") or data.get("fallback_reply_lease")
                or data.get("fallback_deadline_at") or data.get("attempt_kind")):
            continue
        try:
            deferred = _stamp(data.get("updated_at"))
            retry = _stamp(data["next_attempt_at"])
            deadline = _stamp(data["deadline_at"])
        except (ValueError, TypeError):
            continue
        if (origin.finished_at is None or not origin.started_at <= deferred <= origin.finished_at
                or retry <= now or deadline < now + RESERVE_MIN_REMAINING):
            continue
        item = session.get(RawItem, raw_id)
        source = session.get(Source, item.source_id) if item else None
        if (item and source and source.auto_publish and not source.high_risk
                and _registered_public(item, source, registry.get(source.id))
                and can_offer_fallback(session, raw_id, now=now)):
            candidates.append((deadline, raw_id))
    return [i for _, i in sorted(candidates)[:slots]]


def prior_quota_media(session: Session, *, now: datetime, before: int,
                      ) -> tuple[int, list[int]] | None:
    """Самая ранняя ещё открытая группа. Отобрать без захвата и смены сроков."""
    runs = _recent_runs(session, now)
    current = next((run for run in runs if run.id == before), None)
    if current is None or current.status != "partial" or current.details.get("queue_only"):
        return None
    pending = pending_gpt_ids(session, now=now) - set(_failed_ids(current, now))
    if not pending:
        return None
    for run in reversed(runs):
        if run.id >= before:
            continue
        offers = run.details.get("quota_fallback_ids")
        if (not isinstance(offers, list) or not 1 <= len(offers) <= MAX_PRIMARY_ITEMS
                or any(type(i) is not int or i <= 0 for i in offers)
                or len(set(offers)) != len(offers)):
            continue
        valid = pending.intersection(_failed_ids(run, now), offers)
        deadlines = []
        for raw_id in valid:
            if not _unstarted_media(session, run, raw_id):
                continue
            end = response_deadline(session, raw_id)
            if end is not None and end >= now + RESERVE_MIN_REMAINING:
                deadlines.append((end, raw_id))
        if deadlines:
            return run.id, [key for _, key in sorted(deadlines)]
    return None


def build_hosted_requests(
    session: Session, *, now: datetime, cycle_id: int, selection: HostedSelection,
    minimum_response_time: timedelta, current_only: bool,
) -> list[dict[str, Any]]:
    """Два независимо проверяемых пакета одного цикла с общим бюджетом провайдера."""
    if selection.resume_ids:
        current = session.get(SchedulerRun, cycle_id)
        if current is None:
            return []
        offered = current.details.get("quota_fallback_ids")
        if not isinstance(offered, list):
            return []
        if not selection.resume_ids.issubset(offered):
            # Идентификатор в расписании привязан к последнему полному проходу.
            # Для старых тем восстанавливаем строго их исходный пакет.
            prior = prior_quota_media(session, now=now, before=cycle_id)
            if prior is None or not selection.resume_ids.issuperset(prior[1]):
                return []
            cycle_id = prior[0]
            selection.resume_ids = frozenset(prior[1])
    requests = _build_requests(session, now=now, scheduler_run_id=cycle_id,
                               minimum_response_time=minimum_response_time,
                               include_linked_flights=False, hosted=selection)
    if (len(requests) == 1 and not current_only and selection.resume_ids is None
            and selection.skip_raw_id is None and requests[0]["scheduler_run_id"] == cycle_id):
        # №29989 и №29990. Один пакет занят новыми темами, второй свободен.
        # Старое задание проверяем по его собственному журналу и срокам.
        extra = _spare_quota_packet(session, cycle_id, now, minimum_response_time, selection)
        if extra:
            requests.append(extra)
            selection.prior_quota_count = len(extra["candidates"])
    if (not requests and not current_only and selection.resume_ids is None
            and selection.skip_raw_id not in selection.decisions):
        requests = _build_requests(session, now=now, scheduler_run_id=None,
                                   minimum_response_time=minimum_response_time,
                                   include_linked_flights=False, hosted=selection)
    selection.sizes = [len(request["candidates"]) for request in requests]
    return requests


def _spare_quota_packet(
    session: Session, cycle_id: int, now: datetime, minimum_response_time: timedelta,
    selection: HostedSelection,
) -> dict[str, Any] | None:
    current = session.get(SchedulerRun, cycle_id)
    if current is None or current.status != "partial":
        return None
    details = current.details
    if (type(details.get("remaining_eligible_count")) is not int
            or details["remaining_eligible_count"] != 0 or details.get("queue_only")
            or details.get("scope_limited") or details.get("submissions_only")
            or details.get("flight_review_ids")):
        return None
    prior = prior_quota_media(session, now=now, before=cycle_id)
    if not prior:
        return None
    origin, ids = prior
    previous = session.get(SchedulerRun, origin)
    if (previous is None or previous.details.get("submissions_only")
            or type(previous.details.get("quota_fallback_count")) is not int
            or previous.details["quota_fallback_count"]
            != len(previous.details["quota_fallback_ids"])):
        return None
    # Только открытые СМИ без решения и без попытки. Повторно проверяем
    # принадлежность источника и запрос при сборке, затем при захвате.
    keys = []
    for raw_id in ids:
        if raw_id in selection.decisions:
            continue
        record = _read_record(session, raw_id)
        item = session.get(RawItem, raw_id)
        source = session.get(Source, item.source_id) if item else None
        if (record and record.status == "waiting" and source and source.auto_publish
                and not source.high_risk
                and record.details.get("reason") == "primary_quota_cooldown"
                and not any(record.details.get(k) for k in (
                    "delivery_attempts", "fallback_reply_lease", "lifecycle_root_raw_id",
                    "attempt_kind", "media_resumed_at"))):
            keys.append(raw_id)
            if len(keys) == MAX_CANDIDATES:
                break
    if not keys:
        return None
    extra = HostedSelection(resume_ids=frozenset(keys))
    packets = _build_requests(session, now=now, scheduler_run_id=origin,
                              minimum_response_time=minimum_response_time,
                              include_linked_flights=False, hosted=extra)
    if len(packets) != 1:
        return None
    selection.decisions.update(extra.decisions)
    return packets[0]


def _build_requests(
    session: Session, *, now: datetime, scheduler_run_id: int | None,
    minimum_response_time: timedelta | None, include_linked_flights: bool,
    hosted: HostedSelection | None,
) -> list[dict[str, Any]]:
    """Действующие коммунальные предупреждения идут перед обычной очередью резерва."""
    now = _utc(now)
    request_end = now + REQUEST_TTL
    cutoff = now + minimum_response_time if minimum_response_time is not None else None
    with session.no_autoflush:
        profile = load_city_profile("belgrade")
        registry = _registry()
        windows: list[tuple[SchedulerRun, list[int]]] = []
        assigned: set[int] = set()
        # _recent_runs идёт от новых к старым. Повторный сбой оставляем рядом
        # с другими ошибками своего последнего цикла, пока старые отдельные задачи ждут.
        for run in _recent_runs(session, now):
            if scheduler_run_id is not None and run.id != scheduler_run_id:
                continue
            failed = []
            for raw_id in _failed_ids(run, now):
                target = refresh_target(session, run, raw_id)
                if target not in assigned:
                    assigned.add(target)
                    failed.append(target)
            if failed:
                windows.append((run, failed))
        pending = pending_gpt_ids(session, now=now)
        pending_items = session.execute(
            select(RawItem, Source).join(Source).where(RawItem.id.in_(pending)),
        ).all()
        official = {item.id for item, source in pending_items if source.ownership == "official"}
        flights = {item.id for item, _ in pending_items
                   if flight_review_marker(session.get(EditorialRun, item.id)) is not None}
        urgent = {
            item.id for item, source in pending_items
            if local_utility_notice(item.source_id, item.url, item.title, item.body)
            and evidence_freshness(
                item.title, item.body, item.published_at, now,
                precision=item.published_at_precision, source_type=source.source_type,
                verified_at=item.ingested_at, timezone_name=profile.timezone,
            ).action == "keep"
        }
        # В пределах одного приоритета сначала разбираем более ранний сбой:
        # иначе каждый новый цикл может вытеснять открытые задания до истечения срока.
        windows.sort(key=lambda window: (
            urgent.isdisjoint(window[1]), flights.isdisjoint(window[1]),
            official.isdisjoint(window[1]), window[0].id,
        ))
        from relocant_media.services.linked_updates import published_post_references

        references = published_post_references(session, city=profile.city_id, now=now)
        for run, failed in windows:
            requests: list[dict[str, Any]] = []
            decisions = hosted.decisions if hosted else {}
            # Срок открытого резерва может закончиться до следующего сбора.
            # Внутри одного приоритета сначала защищаем близкие сроки, затем
            # при равенстве оставляем прежний порядок первичных ошибок.
            deadlines = {}
            if hosted is not None and hosted.resume_ids is None:
                deadlines = {key: end for key in failed if key in pending
                             and (end := response_deadline(session, key)) is not None
                             and end <= now + FALLBACK_WAIT}
            errors = run.details.get("processing_errors")
            primary = {row["raw_item_id"] for row in errors if isinstance(row, dict)
                       and type(row.get("raw_item_id")) is int} if (
                           hosted and isinstance(errors, list)) else set()
            candidates: list[dict[str, Any]] = []
            request = {
                "version": 1,
                "scheduler_run_id": run.id,
                "created_at": now.isoformat(),
                "city_profile": profile.model_dump(mode="json"),
                "profile_sha256": profile.sha256,
                "writing_brief": writing_brief(profile, now),
                "candidates": candidates,
            }
            for raw_id in sorted(failed, key=lambda raw_id: (
                raw_id not in urgent, raw_id not in flights, raw_id not in official,
                deadlines.get(raw_id, request_end),
                raw_id not in primary,
            )):
                if hosted and hosted.resume_ids is not None:
                    if (raw_id not in hosted.resume_ids or raw_id not in pending
                            or not _unstarted_media(session, run, raw_id)):
                        continue
                if hosted and raw_id == hosted.skip_raw_id:
                    decisions[raw_id] = "isolated"
                    continue
                if raw_id not in pending or (not include_linked_flights and raw_id in flights):
                    decisions[raw_id] = "not_pending" if raw_id not in pending else "linked_flight"
                    continue
                existing = session.get(EditorialRun, raw_id, populate_existing=True)
                if (existing is not None and flight_review_marker(existing) is None
                        and not eligible_policy_reassessment(session, raw_id, now=now)
                        and not can_retry_snapshot(session, raw_id, now=now)):
                    decisions[raw_id] = "snapshot_ineligible"
                    continue
                respond_by = (deadlines[raw_id].isoformat() if raw_id in deadlines else
                              _candidate_respond_by(session, raw_id, request_end=request_end))
                if cutoff is not None and datetime.fromisoformat(respond_by) < cutoff:
                    decisions[raw_id] = "deadline"
                    continue
                if len(requests) == 2:
                    decisions[raw_id] = "capacity"
                    continue
                try:
                    candidate = _candidate_request(
                        session, raw_id, profile=profile, registry=registry, now=now
                    )
                    raw = session.get(RawItem, raw_id)
                    source = session.get(Source, candidate["source_id"])
                    assert raw is not None and source is not None
                    if _reviewed_event_item(session, anchor=raw, anchor_source=source) is not None:
                        decisions[raw_id] = "already_reviewed"
                        continue
                except ValueError:
                    decisions[raw_id] = "candidate_invalid"
                    continue
                candidate["respond_by"] = respond_by
                candidates.append(candidate)
                _apply_request_references(request, references)
                try:
                    _FallbackRequest.model_validate_json(_bounded_json(request))
                except ValueError:
                    candidates.pop()
                    _apply_request_references(request, references)
                    decisions[raw_id] = "packet_invalid"
                    continue
                decisions[raw_id] = "selected"
                if len(candidates) == MAX_CANDIDATES:
                    if hosted is None:
                        break
                    requests.append(request)
                    candidates = []
                    request = {**request, "candidates": candidates}
            if candidates:
                requests.append(request)
            if requests:
                return requests
    return []


def _fallback_origin(
    session: Session, parsed: _FallbackRequest, raw_id: int, *, as_of: datetime,
) -> tuple[SchedulerRun, int, bool]:
    ids = [candidate.raw_item_id for candidate in parsed.candidates]
    if len(ids) != len(set(ids)) or raw_id not in ids:
        raise FallbackValidationError("Чужой или повторяющийся кандидат")
    run = session.get(SchedulerRun, parsed.scheduler_run_id, populate_existing=True)
    batch = run.details.get("batch_preselection") if run is not None else None
    failed_ids = set(_failed_ids(run, parsed.created_at)) if run is not None else set()
    selected_ids = set(batch.get("gpt_selected_ids", ())) if isinstance(batch, dict) else set()
    from_batch = (
        parsed.batch_request_sha256 is not None or parsed.batch_result_sha256 is not None
    )
    if from_batch:
        from relocant_media.services.gpt_batch_fallback import validate_batch_handoff

        validate_batch_handoff(run, now=as_of)
    origins = failed_ids | selected_ids if from_batch else failed_ids
    pairs = ([(origin, refresh_target(session, run, origin))
              for origin in origins] if run is not None else [])
    targets = {target: origin for origin, target in pairs if target == origin}
    # Уже выбранный официальный документ может оказаться целью замены.
    # В этом случае приоритет у привязки и хеша пересъёма.
    targets.update((target, origin) for origin, target in pairs if target != origin)
    ranked_scope = (
        isinstance(batch, dict) and batch.get("status") == "gpt_ranked"
        and parsed.batch_request_sha256 is not None and parsed.batch_result_sha256 is not None
        and parsed.batch_request_sha256 == batch.get("gpt_request_sha256")
        and parsed.batch_result_sha256 == batch.get("gpt_rank_sha256")
        and set(ids) <= targets.keys()
    )
    if (
        run is None
        or (from_batch and not ranked_scope)
        or raw_id not in targets
        or run.finished_at is None
        or parsed.created_at < run.finished_at
        or (from_batch and not timedelta(0) <= as_of - run.finished_at <= REQUEST_TTL)
    ):
        raise FallbackValidationError(
            "Исходный сбой Gemini больше не подтверждён", code="primary_failure_unconfirmed",
        )
    origin = targets[raw_id]
    return run, origin, from_batch and origin in selected_ids


_SETTLED_REASONS = frozenset({
    "event_duplicate_confirmed", "fallback_editorial_rejection", "flight_duplicate_confirmed",
    "owner_closed_backlog", "published_transport_duplicate", "repeated_editorial_rejection",
})
_EXPIRY_REASONS = frozenset({
    "event_expired", "fallback_deadline_exceeded", "material_deadline_exceeded",
    "publication_older_than_seven_days", "publication_outside_news_window",
})


def _saved_fallback_decision(
    session: Session, item: RawItem, source: Source, *, now: datetime,
) -> bool:
    run = session.get(EditorialRun, item.id, populate_existing=True)
    if (run is None or run.evidence.get("city") != source.city
            or run.staging_message_id is not None
            or any(run.evidence.get(key) != value for key, value in
                   _snapshot_member(item, source).items() if key in EvidenceDocument.model_fields)):
        return False
    post = session.get(Post, run.post_id, populate_existing=True) if run.post_id else None
    if post is None or post.city != source.city:
        return False
    if run.delivery_status == "sent":
        return bool(post.published_at is not None and (post.telegram_message_id or 0) > 0)
    draft = run.outcome.get("draft")
    status = run.outcome.get("status")
    return bool(
        run.delivery_status == "pending" and post.telegram_message_id is None
        and post.published_at is None and status in {"ready", "human_review"}
        and status == post.status and isinstance(draft, dict)
        and (draft.get("title"), draft.get("body")) == (post.title, post.body)
        and flight_review_marker(run) is None
        and not eligible_policy_reassessment(session, item.id, now=now)
        and not can_retry_snapshot(session, item.id, now=now)
    )


def obsolete_fallback_response(
    session: Session, request: dict[str, Any], raw_id: int, *, now: datetime,
    package: EditorialPackage | None = None, claim_denied: bool = False,
) -> str | None:
    """Проверить область устаревшего ответа без новой попытки и внешних вызовов."""
    try:
        if type(request.get("version")) is not int:
            return None
        parsed = _FallbackRequest.model_validate_json(_bounded_json(request))
        origin, _, _ = _fallback_origin(session, parsed, raw_id, as_of=parsed.created_at)
        requested = next(
            candidate for candidate in parsed.candidates if candidate.raw_item_id == raw_id
        )
    except (ValueError, TypeError):
        return None
    profile = load_city_profile("belgrade")
    if (now < parsed.created_at or parsed.profile_sha256 != profile.sha256
            or parsed.city_profile != profile):
        return None
    item = session.get(RawItem, raw_id, populate_existing=True)
    source = session.get(Source, item.source_id, populate_existing=True) if item else None
    if (item is None or source is None
            or not _registered_public(item, source, _registry().get(source.id))
            or (requested.source_id, requested.article_id) != (source.id, item.external_id)
            or requested.event_key != event_key(_candidate(item))
            or not any(doc.model_dump(mode="json") == _snapshot_member(item, source)
                       for doc in requested.documents if doc.raw_item_id == raw_id)):
        return None
    if package is not None and (
        package.version != 2 or package.city != source.city or package.event is None
        or (package.source_id, package.article_id, package.event.event_key)
        != (requested.source_id, requested.article_id, requested.event_key)
        or list(package.event.documents) != requested.documents
    ):
        return None
    saved = session.get(EditorialRun, raw_id, populate_existing=True)
    if (saved is not None and saved.delivery_status == "sent"
            and _saved_fallback_decision(session, item, source, now=now)):
        return "already_resolved"
    if saved is not None and (saved.delivery_status in {"sending", "uncertain", "sent"}
                              or saved.staging_message_id is not None):
        return None
    record = _read_record(session, raw_id)
    data = record.details if record is not None else {}
    # Валидатор открытых состояний не принимает закрытые строки журнала.
    if record is not None and data.get("state") == "blocked":
        if record.status != "blocked" or record.finished_at is None:
            return None
        if data.get("reason") in _SETTLED_REASONS:
            return "already_resolved"
        if data.get("reason") == "separate_publication_approval_required":
            return "publication_approval_required"
        return "material_expired" if data.get("reason") in _EXPIRY_REASONS else None
    if data and not _validate(data):
        return None
    if _saved_fallback_decision(session, item, source, now=now):
        return "already_resolved"
    deadline = response_deadline(session, raw_id)
    if deadline is not None and now >= deadline:
        return "material_expired"
    reissued = fallback_reissued_at(session, raw_id)
    batch_expired = (parsed.batch_result_sha256 is not None and origin.finished_at is not None
                     and now - origin.finished_at >= FALLBACK_WAIT)
    if now - parsed.created_at > REQUEST_TTL or batch_expired:
        return "request_expired"
    if reissued is not None and parsed.created_at < reissued:
        return "request_superseded"
    if claim_denied and data.get("state") == "processing":
        return "attempt_in_progress"
    return None


def validate_fallback_candidate(
    session: Session,
    request: dict[str, Any],
    raw_id: int,
    *,
    now: datetime,
) -> tuple[_FallbackRequest, CityEditorialProfile, _CandidateRequest, dict[str, Any]]:
    """Границы сбоя и доказательства одинаковы для готового пакета и отказа."""
    now = _utc(now)
    if type(request.get("version")) is not int:
        raise FallbackValidationError("Некорректная версия запроса")
    _ensure_fallback_open(session, raw_id, now=now)
    parsed = _FallbackRequest.model_validate_json(_bounded_json(request))
    ids = [candidate.raw_item_id for candidate in parsed.candidates]
    if len(ids) != len(set(ids)) or raw_id not in ids:
        raise FallbackValidationError("Чужой или повторяющийся кандидат")
    if not timedelta(0) <= now - parsed.created_at <= REQUEST_TTL:
        raise FallbackValidationError(
            "Резервный запрос просрочен или датирован будущим", code="request_expired",
        )
    reissued = fallback_reissued_at(session, raw_id)
    if reissued is not None and parsed.created_at < reissued:
        raise FallbackValidationError(
            "Резервный запрос выпущен раньше нового окна", code="request_expired",
        )
    with session.no_autoflush:
        run, origin, batch_candidate = _fallback_origin(session, parsed, raw_id, as_of=now)
        profile = load_city_profile("belgrade")
        if parsed.profile_sha256 != profile.sha256 or request["city_profile"] != profile.model_dump(
            mode="json"
        ):
            raise FallbackValidationError("Профиль города изменился после запроса")
        if parsed.writing_brief is not None and parsed.writing_brief != writing_brief(
            profile, parsed.created_at,
        ):
            raise FallbackValidationError("Правила подачи не совпадают с резервным запросом")
        registry = _registry()
        expected = _candidate_request(
            session, raw_id, profile=profile, registry=registry, now=now
        )
        if batch_candidate:
            from relocant_media.services.gpt_refresh import refreshed_anchor_sha256

            batch = run.details["batch_preselection"]
            anchor = next(doc for doc in expected["documents"]
                          if doc["raw_item_id"] == raw_id)
            hashes = batch.get("gpt_evidence_sha256")
            if not isinstance(hashes, dict) or (
                refreshed_anchor_sha256(run, origin) or hashes.get(str(origin))
            ) != hashlib.sha256(canonical_json(anchor).encode()).hexdigest():
                raise FallbackValidationError("Исходник изменился после пакетного отбора GPT")
        requested = next(
            candidate
            for candidate in parsed.candidates
            if candidate.raw_item_id == raw_id
        )
        if requested.flight_review_parent is not None and "flight_review_parent" not in expected:
            existing = session.get(EditorialRun, raw_id, populate_existing=True)
            if existing is not None:
                archived = existing.outcome.get("_previous_policy_hold", {}).get("outcome", {})
                link = existing.outcome.get("_package", {}).get("linked_update", {})
                marker = archived.get("_flight_review")
                if marker == {"raw_item_id": requested.flight_review_parent.raw_item_id,
                              "message_id": requested.flight_review_parent.message_id}:
                    expected["flight_review_parent"] = link.get("parent")
        excluded = {"respond_by"}
        if requested.flight_review_parent is None:
            excluded.add("flight_review_parent")
        if requested.fallback_reissued_at is None:
            excluded.add("fallback_reissued_at")
            expected.pop("fallback_reissued_at", None)
        if requested.model_dump(mode="json", exclude=excluded) != expected:
            raise FallbackValidationError(
                "Снимок события или оформления изменился после запроса", code="snapshot_changed",
            )
        if (requested.flight_review_parent is not None
                and requested.flight_review_parent not in parsed.published_post_refs):
            raise FallbackValidationError("Исходная авиановость отсутствует в запросе")
        return parsed, profile, requested, expected


def validate_fallback_package(
    session: Session,
    request: dict[str, Any],
    package: EditorialPackage,
    *,
    now: datetime,
) -> EditorialPackage:
    """Только проверка; живой fetch и штатный импорт выполняет вызывающий воркер."""
    package = EditorialPackage.model_validate_json(_bounded_json(package.model_dump(mode="json")))
    parsed, profile, requested, expected = validate_fallback_candidate(
        session, request, package.raw_item_id, now=now,
    )
    with session.no_autoflush:
        if (
            package.version != 2
            or package.city != profile.city_id
            or package.event is None
            or package.source_id != expected["source_id"]
            or package.article_id != expected["article_id"]
            or package.event.event_key != expected["event_key"]
            or [doc.model_dump(mode="json") for doc in package.event.documents]
            != expected["documents"]
            or package.outcome.ranking.selection is None
            or package.presentation is None
        ):
            raise FallbackValidationError("Пакет не совпадает с точным событием запроса")
        declared_matrix = package.outcome.writing_matrix_version
        if (declared_matrix is not None
                and declared_matrix != (parsed.writing_brief or {}).get("version")):
            raise FallbackValidationError("Версия матрицы пакета не совпадает с запросом")
        if requested.flight_review_parent is not None and (
            package.linked_update is None
            or package.linked_update.parent != requested.flight_review_parent
        ):
            raise FallbackValidationError(
                "Нужна проверенная связь с исходной авиановостью", code="flight_parent_mismatch",
            )
        if package.linked_update is not None:
            from relocant_media.services.linked_updates import validate_linked_update

            if package.linked_update.parent not in parsed.published_post_refs:
                raise FallbackValidationError("Связь отсутствует в каноническом запросе")
            try:
                validate_linked_update(session, package, now=now)
            except ValueError as error:
                raise FallbackValidationError(
                    "Изменился контекст связанной публикации", code="linked_context_changed",
                ) from error
        rubric = package.outcome.ranking.selection.rubric_id
        if rubric not in requested.presentation_by_rubric:
            raise FallbackValidationError("Неизвестная рубрика резервного пакета")
        expected_presentation = bind_native_map_draft(
            requested.presentation_by_rubric[rubric],
            package.outcome.draft,
        )
        if package.presentation != expected_presentation:
            raise FallbackValidationError("Оформление пакета не соответствует запросу")
        verify_stored_presentation(
            session,
            package.raw_item_id,
            tuple(package.event.documents),
            document_ids=[doc.raw_item_id for doc in package.event.documents],
            presentation=package.presentation,
        )
        if any(
            review.verdict != "approve"
            or review.score < 75
            or review.flags
            or not review.live_source_checked
            or not parsed.created_at <= review.reviewed_at <= now
            or now - review.reviewed_at > timedelta(hours=2 if package.urgent else 24)
            for review in package.reviews
        ):
            raise FallbackValidationError(
                "Нужны два новых независимых живых одобрения", code="reviews_not_fresh",
            )
        outcome = evaluate_package(package, now=now)
        explicit_utility_review = (
            package.outcome.status == outcome.status == PublicationStatus.HUMAN_REVIEW
            and outcome.reason == "package_requires_review"
            and outcome.ranking.category == "utilities"
            and outcome.ranking.should_process
            and package_coverage_reason(package) is None
            and any(
                document.raw_item_id == package.raw_item_id
                and document.ownership == "official"
                and document.auto_publish
                and not document.high_risk
                for document in requested.documents
            )
        )
        ready_package = outcome.status == PublicationStatus.READY or (
            package.outcome.status == PublicationStatus.READY and outcome.reason in {
                "package_requires_review",
                "event_place_requires_verification",
            }
        )
        if not (ready_package or explicit_utility_review):
            raise FallbackValidationError("Пакет не прошёл действующие редакционные проверки")
        existing = session.get(EditorialRun, package.raw_item_id, populate_existing=True)
        if (existing is not None and flight_review_marker(existing) is None
                and not eligible_policy_reassessment(session, package.raw_item_id, now=now)
                and not can_retry_snapshot(session, package.raw_item_id, now=now)):
            fingerprint = hashlib.sha256(
                canonical_json(package.model_dump(mode="json")).encode()
            ).hexdigest()
            if existing.outcome.get("_package_sha256") != fingerprint:
                raise FallbackValidationError(
                    "Материал уже обработан другим результатом", code="already_processed",
                )
            post = (
                session.get(Post, existing.post_id, populate_existing=True)
                if existing.post_id
                else None
            )
            if post is None or (post.title, post.body) != (
                package.outcome.draft.title,
                package.outcome.draft.body,
            ):
                raise FallbackValidationError("Сохранённый результат изменился")
        else:
            raw = session.get(RawItem, package.raw_item_id)
            source = session.get(Source, package.source_id)
            assert raw is not None and source is not None
            if _reviewed_event_item(session, anchor=raw, anchor_source=source) is not None:
                raise FallbackValidationError("Это событие уже обработано по другому материалу")
            history = recent_publications(session, package.city, now=now)
            if (
                find_repeated_publication(
                    package.outcome.draft.title,
                    package.outcome.draft.body,
                    [(row["id"], row["title"], row["body"]) for row in history],
                )
                is not None
            ):
                raise FallbackValidationError("Черновик повторяет уже подготовленную публикацию")
    return package
