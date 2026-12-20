"""Bounded primary preparation with durable PostgreSQL windows; no real publisher."""
import argparse
import asyncio
import hashlib
import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any

from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from relocant_media.ai.batch_preselection import provider_handoff
from relocant_media.ai.diagnostics import gemini_preselection_phase
from relocant_media.ai.jev import jev_enabled, rank_shadow
from relocant_media.domain.freshness import RESERVE_MIN_REMAINING
from relocant_media.ops.candidates_cli import (
    MEDIA_LOOKAHEAD,
    NEXT_COLLECTION_WINDOW,
    aware_datetime,
    protected_source,
    select_candidates,
)
from relocant_media.ops.jev_queue import MediaPanel
from relocant_media.ops.material_errors import (
    isolated_material_error,
    lifecycle_at_error,
    material_failure,
)
from relocant_media.ops.queue_cadence import (
    quota_spare_target,
    verified_deferred_media,
    verified_unselected,
)
from relocant_media.queue_limits import MAX_PRIMARY_ITEMS, MIXED_PASS, SMALL_PASS
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services.editorial import source_replacement_target
from relocant_media.services.gpt_fallback import renew_quota_media
from relocant_media.services.material_lifecycle import (
    AUDIT_ATTEMPTS,
    _read_record,
    reserve_quota_audits,
)
from relocant_media.storage.models import EditorialRun, RawItem, Source, SourceRevision
from relocant_media.storage.primary_lock import primary_lock
from relocant_media.storage.sqlite_schema import verify_sqlite_schema


def _can_defer_rejection_audit(session: Session, raw_id: int, now: datetime) -> bool:
    """В очереди можно оставить только несрочную проверку отказа."""
    record = _read_record(session, raw_id)
    run = session.get(EditorialRun, raw_id)
    if (record is None or run is None or run.post_id is not None
            or run.staging_message_id is not None or run.delivery_status != "pending"
            or run.outcome.get("status") != "skipped"
            or run.outcome.get("reason") != "ranking_rejected"):
        return False
    data = record.details
    if (data.get("raw_item_id") != raw_id or data.get("state") != "waiting"
            or data.get("next_action") != "audit_rejection"
            or data.get("reason") != "rejection_requires_audit"
            or data.get("audit_attempts") != 0 or data.get("delivery_attempts") != 0):
        return False
    try:
        return aware_datetime(data.get("deadline_at", "")) > now + timedelta(hours=2)
    except (TypeError, ValueError, OverflowError):
        return False


def _exhausted_audit_fallback(raw_id: int, result: dict[str, Any]) -> bool:
    """Сбой последней перепроверки передан резерву в этом же переходе."""
    data = result.get("lifecycle")
    if (result.get("status") != "waiting_fallback"
            or result.get("reason") != "rejection_audit_budget_exhausted"
            or not isinstance(data, dict) or type(data.get("raw_item_id")) is not int
            or data["raw_item_id"] != raw_id or data.get("state") != result["status"]
            or data.get("reason") != result["reason"] or data.get("next_action") != "fallback"
            or data.get("last_error_type") != "GeminiWorkerError"
            or data.get("unconfirmed_rejection_fallback") is not True
            or data.get("rejection_justified") is not None
            or type(data.get("audit_attempts")) is not int
            or data["audit_attempts"] != AUDIT_ATTEMPTS
            or type(data.get("fallback_attempts")) is not int or data["fallback_attempts"] != 0):
        return False
    history = data.get("rejection_review_history")
    return bool(isinstance(history, list) and history and isinstance(data.get("updated_at"), str)
                and history[-1] == {
                    "decision": "audit_error", "error_type": "GeminiWorkerError",
                    "reviewed_at": data["updated_at"], "audit_attempt": AUDIT_ATTEMPTS,
                })


def _scheduled_audit_retry(raw_id: int, result: dict[str, Any]) -> bool:
    """Первый сбой перепроверки сохранён, повтор назначен до истечения материала."""
    data = result.get("lifecycle")
    if (result.get("status") != "waiting" or result.get("reason") != "rejection_audit_error"
            or not isinstance(data, dict) or type(data.get("raw_item_id")) is not int
            or data["raw_item_id"] != raw_id or data.get("state") != "waiting"
            or data.get("reason") != "rejection_audit_error"
            or data.get("next_action") != "audit_rejection"
            or data.get("last_error_type") != "GeminiWorkerError"
            or type(data.get("audit_attempts")) is not int or data["audit_attempts"] != 1
            or data.get("retry_authorized") is not False):
        return False
    try:
        return (aware_datetime(data.get("updated_at", ""))
                < aware_datetime(data.get("next_attempt_at", ""))
                < aware_datetime(data.get("deadline_at", "")))
    except (TypeError, ValueError, OverflowError):
        return False


def _reserve_early_media(
    protected: list[dict[str, Any]], pool: list[dict[str, Any]], *,
    queue_only: bool, deadlines: dict[int, datetime], until: datetime,
) -> dict[str, Any] | None:
    covered = [row for row in protected if "early_media_order" in row]
    options = sorted((row for row in pool if "early_media_order" in row),
                     key=lambda row: row["early_media_order"])
    if not covered:
        return options[0] if options else None
    # Ночью между полными проходами прошло 34–38 минут. Если ближайшую
    # тему уже защитили, ещё четыре могут истечь до следующего сбора.
    if (queue_only or len(covered) != 1 or covered[0].get("first_attempt_rescue") != "media"
            or len(options) < 4):
        return None
    cutoff = until + NEXT_COLLECTION_WINDOW + timedelta(minutes=10)
    if all(deadlines[row["raw_item_id"]] <= cutoff for row in [*covered, *options[:4]]):
        return options[0]
    return None


def _media_extension(
    pool: list[dict[str, Any]], audit: dict[str, Any], deadlines: dict[int, datetime],
    *, occupied: set[int], review_at: datetime, review_budget: timedelta, early_count: int,
    older_media: list[int] | None = None, fill_ranked: bool = False,
) -> list[dict[str, Any]]:
    """Только дополнительные места после штатного отбора и проверки свежести."""
    if audit.get("status") != "ranked" and not (
            audit.get("status") == "fallback" and provider_handoff(audit)):
        return []
    deferred = audit.get("deferred_ids")
    if not isinstance(deferred, list) or not all(type(i) is int for i in deferred):
        return []
    available = set(deferred) - occupied
    # При 5xx сравнения остаётся проверенный исходный список. До двух мест
    # заполняем по сроку только после сверки всего состава и занятой восьмёрки.
    fill_older = bool(older_media) and (
        audit.get("status") == "ranked" or (
            _error_tail_order(audit, pool) and len(occupied) == MIXED_PASS
            and bool(audit["selected_ids"]) and set(audit["selected_ids"]) <= occupied
            and not audit.get("media_extension_ids")))
    # Сбор и сравнение уже закончились. Закладываем длительность разбора
    # до отсечки и полный запас на старт GPT к концу прохода.
    review_end = review_at + review_budget
    earliest = review_end + RESERVE_MIN_REMAINING
    # Следующий полный сбор может начаться через 30–40 минут. При плотной
    # очереди можно опередить и более далёкие сроки из окна 30–90 минут.
    next_reserve = earliest + NEXT_COLLECTION_WINDOW + timedelta(minutes=10)
    viable = sorted(
        (row for row in pool if row["raw_item_id"] in available
         and (row.get("urgent_media") or "early_media_order" in row)
         and (deadline := deadlines.get(row["raw_item_id"])) is not None
         and deadline >= earliest and (
             deadline <= next_reserve or early_count >= SMALL_PASS
             or fill_older)),
        key=lambda row: (deadlines[row["raw_item_id"]], row["raw_item_id"]),
    )
    # Хотя бы одну тему начинаем до последних 30 минут, даже когда текущая
    # срочная группа целиком заняла все места основного отбора.
    early = next((row for row in viable
                  if deadlines[row["raw_item_id"]] > review_end + NEXT_COLLECTION_WINDOW), None)
    if early is not None:
        viable.remove(early)
        viable.insert(0, early)
    slots = MAX_PRIMARY_ITEMS - MIXED_PASS
    if older_media and fill_older and len(viable) < slots:
        # Только темы из исходной группы сравнения. Приоритеты первых восьми
        # и обеих групп со сроком до 90 минут остаются без изменений.
        spare = {row["raw_item_id"]: row for row in pool if row["raw_item_id"] in available
                 and _public_media(row)
                 and deadlines.get(row["raw_item_id"], review_at) >= earliest}
        for key in older_media:
            if key in spare and spare[key] not in viable:
                viable.append(spare[key])
                if len(viable) == slots:
                    break
    # №24842. Две перепроверки и шесть свежих тем заняли базовую восьмёрку.
    # Если остались места, можно продолжить уже выполненное сравнение до десяти.
    # Приоритеты срочных тем и больших очередей выше остаются без изменений.
    selected = audit.get("selected_ids")
    if (fill_ranked and audit["status"] == "ranked" and len(viable) < slots
            and len(occupied) == MIXED_PASS and isinstance(selected, list) and selected
            and all(type(i) is int and i > 0 for i in selected + deferred)
            and type(audit.get("submitted_count")) is int
            and 0 < len(selected + deferred) == len(set(selected + deferred))
            == audit["submitted_count"] <= 30
            and set(selected) <= occupied and not occupied.intersection(deferred)
            and set(selected + deferred) <= {row["raw_item_id"] for row in pool}):
        # При равных сроках сохраняем порядок сравнения. Берём только первые
        # попытки открытых СМИ, которым до срока ещё больше 90 минут.
        spare = {row["raw_item_id"]: row for row in pool if row["raw_item_id"] in available
                 and _public_media(row) and row["source"].get("auto_publish") is True
                 and row["source"].get("high_risk") is False
                 and not row.get("local_road_closure") and row not in viable
                 and deadlines.get(row["raw_item_id"], review_at)
                 > max(earliest, review_at + MEDIA_LOOKAHEAD)}
        order = sorted((i for i in deferred if i in spare), key=deadlines.__getitem__)
        viable.extend(spare[i] for i in order[:slots - len(viable)])
    return viable[:slots]


def _public_media(row: dict[str, Any]) -> bool:
    source = row.get("source")
    return (isinstance(source, dict) and source.get("ownership") == "media"
            and source.get("type") == "news_media")


def _reserve_candidates(
    pool: list[dict[str, Any]], batch: dict[str, Any], selected: list[dict[str, Any]],
    deadlines: dict[int, datetime],
) -> list[dict[str, Any]]:
    """Только свободные места до десяти. Действуют лишь при паузе основной модели."""
    slots = MAX_PRIMARY_ITEMS - len(selected)
    if not 0 < slots <= MAX_PRIMARY_ITEMS - MIXED_PASS:
        return []
    if batch.get("status") != "ranked" and not (
            batch.get("status") == "fallback" and provider_handoff(batch)
            and batch.get("error_phase") in ("http_error_429", "quota_cooldown")):
        return []
    deferred = batch.get("deferred_ids")
    if not isinstance(deferred, list) or not all(type(i) is int for i in deferred):
        return []
    available = {row["raw_item_id"]: row for row in pool
                 if _public_media(row) and row["raw_item_id"] in deadlines}
    occupied = {row["raw_item_id"] for row in selected}
    remaining = [key for key in dict.fromkeys(deferred)
                 if key in available and key not in occupied]
    if batch.get("quota_screened") and _error_tail_order(batch, pool, quota=True):
        # Свободные места заполняет _offer_quota_tail после проверки срока и
        # допуска. Одна неподходящая тема не должна занимать место в десятке.
        return [available[key] for key in remaining
                if available[key]["source"].get("auto_publish") is True
                and available[key]["source"].get("high_risk") is False
                and not available[key].get("local_road_closure")]
    return [available[key] for key in sorted(remaining, key=deadlines.__getitem__)[:slots]]


def _error_tail_order(batch: dict[str, Any], pool: list[dict[str, Any]], *,
                      quota: bool = False) -> bool:
    """При сбое сравнения доступен только исходный проверенный список."""
    if not quota and batch.get("status") == "ranked":
        return True
    if (batch.get("status") != "fallback" or batch.get("error_stage") != "provider"
            or batch.get("error_type") != "GeminiWorkerError" or "retry_reason" in batch
            or batch.get("error_phase") != ("http_error_429" if quota else "http_error_5xx")
            or type(batch.get("submitted_count")) is not int):
        return False
    groups = (batch.get("selected_ids"), batch.get("deferred_ids"),
              batch.get("media_extension_ids", []))
    if not all(isinstance(ids, list) for ids in groups):
        return False
    keys = [i for group in groups if isinstance(group, list) for i in group]
    return (all(type(i) is int and i > 0 for i in keys)
            and 1 <= len(keys) == len(set(keys)) == batch["submitted_count"] <= 30
            and set(keys) <= {row["raw_item_id"] for row in pool})


def _quota_order(pool: list[dict[str, Any]], selected: list[dict[str, Any]],
                 audit: dict[str, Any], deadlines: dict[int, datetime],
                 now: datetime, preferred: set[int]) -> list[dict[str, Any]]:
    """После 429 сравнить все доступные СМИ на раннере, сохранив остальные места."""
    if (not selected or not _error_tail_order(audit, pool, quota=True)
            or [r["raw_item_id"] for r in selected] != audit["selected_ids"]):
        return selected
    by_id = {r["raw_item_id"]: r for r in pool}
    order = audit["selected_ids"] + audit["deferred_ids"]
    positions = [i for i, key in enumerate(order)
                 if key in deadlines and _public_media(by_id[key])
                 and by_id[key]["source"].get("auto_publish") is True
                 and by_id[key]["source"].get("high_risk") is False
                 and not by_id[key].get("local_road_closure")]
    # Решение о сроке ещё раз проверит резерв при захвате. При равном
    # сроке учитываем только оценки, прошедшие контроль качества.
    minimum = now + RESERVE_MIN_REMAINING
    ranked = sorted((order[i] for i in positions),
                    key=lambda k: (deadlines[k] < minimum, deadlines[k], k not in preferred))
    for pos, key in zip(positions, ranked, strict=True):
        order[pos] = key
    audit.update(selected_ids=order[:len(selected)], deferred_ids=order[len(selected):],
                 quota_screened=len(positions))
    return [by_id[key] for key in audit["selected_ids"]]


def _outage_media(
    pool: list[dict[str, Any]], batch: dict[str, Any], deadlines: dict[int, datetime],
    excluded: set[int], now: datetime,
) -> list[int]:
    """Сохранить порядок первых попыток без захвата и изменения срока."""
    deferred = batch.get("deferred_ids")
    if not isinstance(deferred, list) or not all(type(key) is int for key in deferred):
        return []
    eligible = set(deferred).difference(excluded, batch["full_review_ids"])
    # До следующего запуска пройдёт как минимум четыре минуты после резерва.
    cutoff = now + RESERVE_MIN_REMAINING + timedelta(minutes=4)
    waiting = {key for row in pool if (key := row["raw_item_id"]) in eligible
               and key in deadlines and deadlines[key] >= cutoff and _public_media(row)
               and row["source"].get("auto_publish") is True
               and row["source"].get("high_risk") is False}
    return sorted(waiting, key=lambda key: (deadlines[key], key))[:MAX_PRIMARY_ITEMS]


def _offer_quota_tail(
    remaining: list[dict[str, Any]], deadlines: dict[int, datetime], *,
    slots: int, review_end: datetime, clock: Callable[[], datetime],
    offer: Callable[[int], bool],
) -> list[int]:
    """Сначала ближайшие сроки в уже отобранной группе. Без вызовов Gemini."""
    waiting = {row["raw_item_id"] for row in remaining
               if row["raw_item_id"] in deadlines and _public_media(row)}
    offered: list[int] = []
    for key in sorted(waiting, key=lambda i: (deadlines[i], i)):
        at = clock()
        if len(offered) >= slots or at >= review_end:
            break
        if deadlines[key] >= at + RESERVE_MIN_REMAINING and offer(key):
            offered.append(key)
    return offered


def _older_media(pool: list[dict[str, Any]], deadlines: dict[int, datetime],
                 until: datetime) -> list[int]:
    """При двух полных восьмёрках заранее открыть места с ближайшими сроками."""
    fresh = [row for row in pool if row["raw_item_id"] in deadlines and _public_media(row)
             and row["source"].get("auto_publish") is True
             and row["source"].get("high_risk") is False]
    if len(fresh) < 2 * MIXED_PASS:
        return []
    ordered = sorted((row["raw_item_id"] for row in fresh
                      if deadlines[row["raw_item_id"]] > until + MEDIA_LOOKAHEAD),
                     key=lambda key: (deadlines[key], key))
    # Первое место остаётся за самой старой темой. Второе при равном сроке
    # может достаться впервые показанной, даже если модель отложила обе.
    unseen = {row["raw_item_id"] for row in fresh if row.get("deadline_new") is True}
    if ordered and unseen and ordered[0] not in unseen:
        for i, key in enumerate(ordered[1:], 1):
            if deadlines[key] != deadlines[ordered[0]]:
                break
            if key in unseen:
                ordered.insert(1, ordered.pop(i))
                break
    return ordered


def _comparison_media(
    pool: list[dict[str, Any]], protected: list[dict[str, Any]],
    batch: dict[str, Any], deadlines: dict[int, datetime],
    offer: Callable[[int], bool], now: datetime,
) -> list[int]:
    """При одном 5xx или 429 сохранить проверенный состав сравнения."""
    quota = batch.get("error_phase") == "http_error_429"
    if (batch.get("status") != "fallback" or batch.get("media_extension_ids")
            or (not quota and batch.get("retry_block") not in (
                "server_delay", "unconfirmed_5xx", "slow_response"))
            or not _error_tail_order(batch, pool, quota=quota)):
        return []
    ids = batch["selected_ids"] + batch["deferred_ids"]
    # Срочные позиции уже отобраны до сравнения и в его запрос не входили.
    waiting = protected + [row for row in pool if row["raw_item_id"] in ids]
    return _offer_quota_tail(waiting, deadlines, slots=MAX_PRIMARY_ITEMS,
                             review_end=now + timedelta(seconds=30),
                             clock=lambda: datetime.now(UTC), offer=offer)


def _recovery_pool(pool: list[dict[str, Any]], older: list[int] | None = None,
                   ) -> list[dict[str, Any]]:
    """Сокращаем только обычную часть сравнения, сохраняя исходный порядок."""
    required = {row["raw_item_id"] for row in pool
                if row["source"]["ownership"] != "media" or row.get("local_road_closure")
                or row.get("local_first_attempt") or row.get("first_attempt_rescue")
                or row.get("urgent_media") or "early_media_order" in row
                or "first_attempt_priority" in row or "media_pressure_order" in row}
    for key in (older or [])[:MAX_PRIMARY_ITEMS - MIXED_PASS]:
        if len(required) < MAX_PRIMARY_ITEMS:
            required.add(key)
    for row in pool:
        if len(required) >= MAX_PRIMARY_ITEMS:
            break
        required.add(row["raw_item_id"])
    return [row for row in pool if row["raw_item_id"] in required]


def _exclude_previous_batch(previous: dict[str, Any], *, probe: bool) -> bool:
    batch = previous.get("batch_preselection")
    if probe and (gemini_preselection_phase(previous) == "http_error_5xx"
                  or isinstance(batch, dict) and batch.get("status") == "ranked"
                  and not previous.get("queue_only") and previous.get("processing_errors")):
        return True
    if not previous.get("quota_fallback_ids"):
        return False
    return probe or any(isinstance(e, dict) and e.get("scope") == "material_format"
                        for e in previous.get("processing_errors") or [])


def _missed_early_media(previous: dict[str, Any] | None) -> bool:
    attempts = previous.get("first_attempts") if previous else None
    if not isinstance(attempts, dict):
        return False
    size = attempts.get("media_early")
    started = attempts.get("media_early_started")
    return (type(size) is int and size >= 5 and type(started) is int and started == 0
            and attempts.get("media_early_route") not in ("after_miss", "fallback_after_miss"))


def _recent_gemini_failure(previous: dict[str, Any] | None, now: datetime) -> bool:
    if not previous or not isinstance(window := previous.get("window"), dict):
        return False
    try:
        elapsed = now - aware_datetime(window.get("until", ""))
    except (TypeError, ValueError, OverflowError):
        return False
    if not timedelta(0) < elapsed <= timedelta(hours=1):
        return False
    if gemini_preselection_phase(previous) is not None:
        return True
    errors = previous.get("processing_errors")
    return isinstance(errors, list) and any(
        isinstance(row, dict) and row.get("error_type") == "GeminiWorkerError"
        and row.get("error_phase") in ("http_error_429", "http_error_5xx")
        for row in errors
    )


def begin_window(
    session: Session, *, city: str, now: datetime, refresh_until: bool = False,
    submissions_only: bool = False,
) -> SchedulerRun:
    """Caller must hold the primary session advisory lock across commits."""
    now = aware_datetime(now.isoformat())
    key = f"editorial-primary:{city}"
    if submissions_only:
        key += ":submissions"
    previous = session.scalar(select(SchedulerRun).where(
        SchedulerRun.task_key == key,
    ).order_by(SchedulerRun.id.desc()).limit(1))
    since, until = now - timedelta(hours=24), now
    if previous is not None:
        window = previous.details["window"]  # damaged checkpoints fail closed
        old_since = aware_datetime(window["since"])
        old_until = aware_datetime(window["until"])
        if previous.status == "success":
            since = old_until - timedelta(minutes=10)
        else:
            since, until = old_since, now if refresh_until else old_until
    if previous is None or previous.status == "success":
        # Late discoveries must not disappear behind a successful watermark.
        oldest = session.scalar(select(func.min(RawItem.published_at)).join(Source).where(
            Source.city == city, Source.enabled.is_(True),
            ~select(EditorialRun.raw_item_id).where(
                EditorialRun.raw_item_id == RawItem.id,
            ).exists(),
        ))
        if oldest is not None:
            since = min(since, oldest)
    if since >= until:
        raise ValueError("invalid primary window")
    attempt = session.scalar(select(func.max(SchedulerRun.attempt)).where(
        SchedulerRun.task_key == key, SchedulerRun.scheduled_for == until,
    )) or 0
    run = SchedulerRun(task_key=key, task_type="editorial_primary", city=city,
                       scheduled_for=until, attempt=attempt + 1, status="running",
                       started_at=now, details={"window": {
                           "since": since.isoformat(), "until": until.isoformat(),
                       }})
    session.add(run)
    session.commit()
    return run


def run_cycle(
    engine: Engine, *, city: str, output: Path, now: datetime,
    ingest: Callable[[], dict[str, Any]],
    process: Callable[[int], dict[str, Any]], limit: int = 5,
    refresh_until: bool = False, newest_first: bool = False,
    allow_partial_ingest: bool = False,
    reassessment_ids: Callable[[], tuple[list[int], list[int]]] | None = None,
    continue_on_error: bool = False,
    candidate_priorities: Callable[[], dict[str, int]] | None = None,
    priority_items: Callable[[], set[int]] | None = None,
    recent_source_counts: Callable[[], dict[str, int]] | None = None,
    allowed_items: Callable[[], set[int]] | None = None,
    deferred_items: Callable[[Session], set[int]] | None = None,
    submissions_only: bool = False,
    locality_aliases: tuple[str, ...] = (),
    local_place_aliases: tuple[str, ...] = (),
    local_sports_club_aliases: tuple[str, ...] = (),
    freshness_timezone: str | None = None,
    preselect: Callable[[list[dict[str, Any]], int],
                        tuple[list[dict[str, Any]], dict[str, Any]]] | None = None,
    defer_failed_batch: bool = False,
    lifecycle_due: Callable[[], tuple[list[int], set[int]]] | None = None,
    rejection_audits: Callable[[], set[int]] | None = None,
    lifecycle_fallback_items: Callable[[], set[int] | list[int]] | None = None,
    first_attempt_deadlines: Callable[[], dict[int, datetime]] | None = None,
    offer_waiting_media: Callable[[int], bool] | None = None,
    offer_comparison_media: Callable[[int], bool] | None = None,
    offer_error_media: Callable[[int], bool] | None = None,
    outside_headline_phrases: tuple[str, ...] = (),
    lifecycle_retry_slots: int = 2,
    extend_media: bool = False,
    renew_unstarted: bool = False,
    close_window: bool = True,
) -> dict[str, Any]:
    if (engine.dialect.name not in {"postgresql", "sqlite"}
            or type(extend_media) is not bool
            or not city.strip() or type(limit) is not int or not 1 <= limit <= MAX_PRIMARY_ITEMS
            or (limit > SMALL_PASS and (submissions_only or defer_failed_batch))
            or type(lifecycle_retry_slots) is not int or not 0 <= lifecycle_retry_slots <= 5
            or type(close_window) is not bool):
        raise ValueError("unsupported database, city or cycle limits")
    if output.exists():
        raise ValueError("new output directory required")
    verify_sqlite_schema(engine)
    output.mkdir(parents=True, exist_ok=False)
    # A session-level lock survives commits performed by EditorialService. The
    # connection remains checked out until release; a crashed worker releases it.
    lock_key = int.from_bytes(hashlib.sha256(f"primary-cycle:{city}".encode()).digest()[:8],
                              "big", signed=True)
    with primary_lock(engine, lock_key) as acquired:
        if not acquired:
            return {"status": "PRIMARY_BUSY", "city": city, "window_complete": False}
        with Session(engine) as session:
            run = begin_window(session, city=city, now=now, refresh_until=refresh_until,
                               submissions_only=submissions_only)
            run_id, window = run.id, run.details["window"]
        heartbeat: dict[str, Any] = {
            "status": "PRIMARY_FAILED", "city": city, "run_id": run_id,
            "window": window, "window_complete": False, "telegram_transport": "fake",
        }
        stage_seconds: dict[str, float] = {}
        active_stage = "collection"
        stage_started = monotonic()
        cycle_started = stage_started

        def next_stage(name: str) -> None:
            nonlocal active_stage, stage_started
            transition = monotonic()
            stage_seconds[active_stage] = round(transition - stage_started, 3)
            active_stage, stage_started = name, transition

        if not close_window:
            heartbeat["scope_limited"] = True
        try:
            collection = dict(ingest())
            telegram_ids = set(collection.pop("telegram_new_ids", []))
            (output / "ingest.json").write_text(json.dumps(collection), encoding="utf-8")
            isolated: set[int] = set()
            queue_only = collection.get("queue_only") is True
            queue_first = queue_only and collection.get("queue_first") is True
            queue_check = queue_first and collection.get("queue_check") is True
            review_budget = timedelta(minutes=4 if queue_only else 5)
            if queue_first:
                if (not lifecycle_due or not preselect or not first_attempt_deadlines
                        or close_window or submissions_only or allowed_items or defer_failed_batch):
                    raise ValueError("Для первых попыток требуется отдельный разбор очереди")
                heartbeat["queue_first"] = True
                # Весь список повторов по-прежнему исключается из обычного отбора.
                # Его обрабатывают полные и смешанные проходы.
                lifecycle_retry_slots = 0
                reassessment_ids = None
                lifecycle_fallback_items = None
            previous = None
            if queue_only or (preselect and not submissions_only and first_attempt_deadlines):
                # У приёма обращений другой ключ. Он не отменяет обязательный возврат проверки.
                with Session(engine) as session:
                    previous = session.scalar(select(SchedulerRun.details).where(
                        SchedulerRun.task_key == f"editorial-primary:{city}",
                        SchedulerRun.id < run_id,
                    ).order_by(SchedulerRun.id.desc()).limit(1))
            if queue_only:
                heartbeat["queue_only"] = True
                probe = collection.get("primary_probe") is True
                if queue_check and previous and _exclude_previous_batch(previous, probe=probe):
                    # Пропущенные при сборке резерва темы могут снова стать доступны.
                    # В пробу не включаем ни один материал из прежнего полного разбора.
                    prior = previous.get("batch_preselection")
                    full = prior.get("full_review_ids") if isinstance(prior, dict) else None
                    if isinstance(full, list):
                        isolated.update(i for i in full if type(i) is int and i > 0)
                if queue_check and previous and previous.get("queue_first"):
                    # В пробе нет повторов. Не возвращаем туда ошибки прошлой
                    # десятки даже при изменении допуска к моменту старта.
                    errors = previous.get("processing_errors")
                    if isinstance(errors, list):
                        isolated.update(row["raw_item_id"] for row in errors
                                        if isinstance(row, dict)
                                        and type(row.get("raw_item_id")) is int)
                if previous and (failed := isolated_material_error(previous)) is not None:
                    isolated.add(failed)
                    heartbeat["queue_isolated_raw_item_id"] = failed
            else:
                heartbeat["collection_failures"] = collection["failures"]
                if collection.get("source_counts"):
                    heartbeat["source_counts"] = collection["source_counts"]
            if collection_seconds := collection.get("collection_seconds"):
                heartbeat["collection_seconds"] = collection_seconds
            if collection["failures"] and not allow_partial_ingest:
                raise ValueError("source collection incomplete")
            next_stage("candidate_selection")
            corrections, policy_holds = reassessment_ids() if reassessment_ids else ([], [])
            priority_ids = priority_items() if priority_items else set()
            due_ids, lifecycle_excluded = lifecycle_due() if lifecycle_due else ([], set())
            allowed = allowed_items() if allowed_items else None
            # Reserve the entire due set for its own route, including the tail.
            # A second selection as a correction would evict a fresh item before deduplication.
            # An audit is due on its own route even when excluded from ordinary selection.
            due = [i for i in dict.fromkeys(due_ids) if i not in isolated
                   and (allowed is None or i in allowed)]
            retry_ids = due[:min(lifecycle_retry_slots, limit)]
            two_retries_reserved = len(retry_ids) >= 2
            normal_limit = limit - len(retry_ids)
            with Session(engine) as session:
                gpt_pending = deferred_items(session) if deferred_items else set()
                gpt_deferred = gpt_pending - set(due_ids)
                # Просроченные/закрытые материалы и ещё не наступившие повторы
                # исключаются независимо от наличия резервного обработчика.
                deferred = gpt_deferred | lifecycle_excluded | isolated | set(due_ids)
                deadlines = (dict(first_attempt_deadlines())
                             if first_attempt_deadlines and preselect else None)
                prioritize_expiring = bool(
                    limit >= SMALL_PASS and deadlines and allowed is None and not submissions_only
                    and not defer_failed_batch and (queue_only or close_window))
                can_defer_audit = (
                    prioritize_expiring and len(retry_ids) == 2
                    and not (previous and previous.get("rejection_audit_deferred"))
                    and _can_defer_rejection_audit(session, retry_ids[1], now))
                media_triage: dict[str, int] = {}
                panel = (MediaPanel.for_actions(queue_only=queue_only)
                         if city == "belgrade" and prioritize_expiring and limit > SMALL_PASS
                         and (queue_only or close_window) else None)
                manifest = select_candidates(session, city=city,
                    media_triage=media_triage,
                    media_panel=panel,
                    since=aware_datetime(window["since"]),
                    until=aware_datetime(window["until"]),
                    limit=30 if preselect else max(1, normal_limit), newest_first=newest_first,
                    priority_raw_ids=priority_ids,
                    allowed_raw_ids=set(deadlines or {}) if queue_first else allowed,
                    excluded_raw_ids=deferred,
                    recent_source_counts=recent_source_counts() if recent_source_counts else None,
                    locality_aliases=locality_aliases,
                    local_place_aliases=local_place_aliases,
                    local_sports_club_aliases=local_sports_club_aliases,
                    first_attempt_deadlines=deadlines,
                    prioritize_expiring=prioritize_expiring,
                    expanded_pass=limit > SMALL_PASS,
                    allow_extra_audit_slot=queue_only and can_defer_audit,
                    queue_only=queue_only,
                    outside_headline_phrases=outside_headline_phrases,
                    freshness_timezone=freshness_timezone,
                    source_priorities=candidate_priorities() if candidate_priorities else None)
            if media_triage:
                heartbeat["media_triage"] = media_triage
            first_comparison = {row["raw_item_id"] for row in manifest["candidates"]
                                if row.get("deadline_new") is True}
            if discarded := manifest.get("freshness_discarded"):
                heartbeat["queue_freshness_discarded"] = discarded
            gpt_waiting = False
            gpt_candidate_ids: list[int] = []
            protected_count = 0
            early_ids: set[int] = set()
            advanced_media_id = None
            older_media: list[int] = []
            recovery_pool: list[dict[str, Any]] = []
            pressure_media_id = None
            if preselect is not None:
                next_stage("batch_preselection")
                candidates = manifest["candidates"]
                protected = [candidate for candidate in candidates if (
                    candidate["raw_item_id"] in priority_ids
                    or protected_source(candidate["source"]["ownership"],
                                        candidate["source"]["type"], candidate["evidence"]["title"])
                )][:normal_limit]
                protected_ids = {item["raw_item_id"] for item in protected}
                pool = [item for item in candidates if item["raw_item_id"] not in protected_ids]
                local_first = next((item for item in candidates
                                    if item.get("local_first_attempt") is True), None)
                # Срочное местное перекрытие из СМИ сохраняет последний свободный слот.
                free = normal_limit - len(protected)
                if (local_first is not None and local_first in pool and free > 0
                        and (free > 1
                             or not any(item.get("local_road_closure") is True for item in pool))):
                    protected.append(local_first)
                    pool.remove(local_first)
                local_selection = {}
                if local_first is not None and local_first in protected:
                    local_id = local_first["raw_item_id"]
                    local_selection["local_first_attempt_id"] = local_id
                    if local_first.get("local_deadline_first_attempt"):
                        local_selection["local_deadline_first_attempt_id"] = local_id
                base_protected_count = len(protected)
                rescue = next((item for item in candidates if item.get("first_attempt_rescue")),
                              None)
                # Оставляем обычному отбору хотя бы одно место, в том числе для перекрытия.
                if rescue is not None:
                    if rescue in pool and normal_limit - len(protected) >= 2:
                        protected.append(rescue)
                        pool.remove(rescue)
                    if rescue in protected:
                        local_selection["first_attempt_rescue_id"] = rescue["raw_item_id"]
                        local_selection["first_attempt_rescue_scope"] = rescue[
                            "first_attempt_rescue"]
                extras = sorted((item for item in pool if "first_attempt_priority" in item),
                                key=lambda item: item["first_attempt_priority"])
                if "first_attempt_rescue_id" not in local_selection:
                    extras = []
                # В полном расширенном проходе сохраняем оба места повторов.
                # В смешанном переносим только первую несрочную проверку отказа,
                # если дополнительно есть кому отдать это место.
                borrow = (bool(extras) if limit == SMALL_PASS else
                          queue_only and len(candidates) > normal_limit
                          and sum(row["raw_item_id"] in (deadlines or {})
                                  for row in candidates) > normal_limit)
                if borrow and can_defer_audit and len(protected) < normal_limit:
                    retry_ids = retry_ids[:1]
                    normal_limit += 1
                    heartbeat["rejection_audit_deferred"] = True
                # За счёт переноса открывается одно место. Другие берём только
                # из свободных, сохраняя последний слот для обычного отбора.
                spare = max(0, normal_limit - len(protected) - 1)
                for extra in extras[:spare]:
                    protected.append(extra)
                    pool.remove(extra)
                # Распределяем очередь до того, как вся группа станет срочной.
                # Не переносим повторы ради этой позиции, оставляем место модели.
                second_early = False
                if (deadlines and manifest.get("early_media_count", 0) >= 5
                        and normal_limit - len(protected) >= 2):
                    advance = _reserve_early_media(
                        protected, pool, queue_only=queue_only, deadlines=deadlines,
                        until=aware_datetime(window["until"]))
                    if advance is not None:
                        second_early = any("early_media_order" in row for row in protected)
                        advanced_media_id = advance["raw_item_id"]
                        protected.append(advance)
                        pool.remove(advance)
                has_early = any("early_media_order" in row for row in protected)
                protected_count = len(protected)
                batch_slots = normal_limit - len(protected)
                if has_early:
                    for row in pool:
                        row.pop("later_media", None)
                elif (batch_slots == 1 and len(retry_ids) == 2
                      and "local_first_attempt_id" in local_selection
                      and _missed_early_media(previous)):
                    # Сохраняем первое местное место. При повторном заторе
                    # может подождать ещё одна местная тема с запасом свыше двух часов.
                    for row in pool:
                        if row.get("later_local_media") is True:
                            row["later_media"] = True
                if _recent_gemini_failure(previous, now):
                    heartbeat["recent_gemini_failure"] = True
                    for row in pool:
                        if "media_pressure_order" in row:
                            row["after_gemini_failure"] = True
                if panel is not None:
                    # Один вызов за основной проход вне читающей транзакции.
                    # Защищённые места уже отделены и не участвуют в отсеве.
                    panel.score(pool)
                    with Session(engine) as session:
                        closed = panel.apply(
                            session, now=now + timedelta(seconds=monotonic() - cycle_started),
                            protected=priority_ids | {row["raw_item_id"] for row in protected},
                        )
                        session.commit()
                    if closed:
                        pool = [row for row in pool if row["raw_item_id"] not in closed]
                        deferred.update(closed)
                        if deadlines:
                            for key in closed:
                                deadlines.pop(key, None)
                    heartbeat["jev_media"] = panel.record
                if extend_media and prioritize_expiring and deadlines and limit == MIXED_PASS:
                    older_media = _older_media(pool, deadlines, aware_datetime(window["until"]))
                if queue_check:
                    recovery_pool = pool
                    pool = _recovery_pool(pool, older_media)
                selected, audit = preselect(pool, batch_slots)
                if "deadline_group" in media_triage:
                    # Контрольная выборка и отсев Jev могут сузить исходный список.
                    ranked = set()
                    if audit.get("status") == "ranked":
                        ranked.update(audit.get("selected_ids", []))
                        ranked.update(audit.get("deferred_ids", []))
                    media_triage["deadline_ranked"] = len(first_comparison & ranked)
                if (not queue_check and not submissions_only and deadlines and offer_waiting_media
                        and gemini_preselection_phase({"batch_preselection": audit})
                        == "http_error_429"):
                    selected = _quota_order(
                        pool, selected, audit, deadlines,
                        now + timedelta(seconds=monotonic() - cycle_started),
                        panel.preferred() if panel is not None else set())
                if panel is not None:
                    panel.compare(audit)
                    if (not queue_check and audit.get("status") == "fallback"
                            and _error_tail_order(audit, pool) and selected
                            and [row["raw_item_id"] for row in selected] == audit["selected_ids"]):
                        by_id = {row["raw_item_id"]: row for row in pool}
                        jev_order = panel.fallback_order(
                            selected + [by_id[i] for i in audit["deferred_ids"]])
                        selected = jev_order[:len(selected)]
                        audit["selected_ids"] = [row["raw_item_id"] for row in selected]
                        audit["deferred_ids"] = [
                            row["raw_item_id"] for row in jev_order[len(selected):]]
                if advanced_media_id is None:
                    advanced_media_id = audit.get("advanced_media_id")
                if (len(selected) > batch_slots
                        or any(type(item.get("raw_item_id")) is not int for item in selected)
                        or len({item["raw_item_id"] for item in selected}) != len(selected)
                        or any(not any(item is original for original in pool)
                               for item in selected)):
                    raise ValueError("preselection returned invalid candidate objects")
                if manifest.get("early_media_count", 0) >= 5:
                    provider_failed = audit.get("status") == "fallback" and provider_handoff(audit)
                    if second_early:
                        route = "second_reserved"
                    elif has_early:
                        route = "reserved" if advanced_media_id is not None else "protected"
                    elif advanced_media_id is not None:
                        route = "after_miss" if audit.get("late_local_deferred") else "advanced"
                        if provider_failed:
                            route = "fallback_" + route
                    elif any("early_media_order" in row for row in selected):
                        route = "selected"
                    elif not batch_slots:
                        route = "no_slot"
                    elif not any("early_media_order" in row for row in pool):
                        route = "outside_pool"
                    elif audit.get("status") != "ranked" and not provider_failed:
                        route = "not_ranked"
                    elif not audit.get("early_media_eligible"):
                        route = "not_eligible"
                    else:
                        route = "kept_selection"
                    manifest["media_early_route"] = route
                if (defer_failed_batch and audit.get("status") == "fallback"
                        and provider_handoff(audit) and batch_slots):
                    # Только исходные кандидаты из того же окна, которые прошли
                    # проверку свежести перед запросом Gemini.
                    order = [row["raw_item_id"] for row in selected] + audit["deferred_ids"]
                    pool_ids = {row["raw_item_id"] for row in pool}
                    if (any(type(raw_id) is not int or raw_id not in pool_ids for raw_id in order)
                            or len(set(order)) != len(order)):
                        raise ValueError("preselection returned invalid fallback IDs")
                    public_ids = {row["raw_item_id"] for row in pool
                                  if row["source"]["ownership"] in {"official", "media"}
                                  and row["raw_item_id"] not in priority_ids}
                    gpt_candidate_ids = [raw_id for raw_id in order if raw_id in public_ids]
                    gpt_waiting = bool(gpt_candidate_ids)
                    if gpt_waiting:
                        audit = {**audit, "status": "gpt_waiting",
                                 "gpt_candidate_ids": gpt_candidate_ids,
                                 "gpt_slots": batch_slots,
                                 "selected_ids": [], "deferred_ids": gpt_candidate_ids}
                        selected = []
                        heartbeat["fallback_required"] = True
                manifest["batch_preselection"] = {**audit,
                    "protected_ids": [item["raw_item_id"] for item in protected],
                    **local_selection}
                manifest["candidates"] = [*protected, *selected]
                if limit > SMALL_PASS and heartbeat.get("rejection_audit_deferred"):
                    # Отбор мог исключить устаревшие материалы. Возвращаем
                    # проверку, если дополнительная первая попытка не выбрана.
                    chosen = manifest["candidates"]
                    if (len(chosen) < normal_limit
                            or chosen[-1]["raw_item_id"] not in (deadlines or {})):
                        retry_ids = due[:2]
                        normal_limit -= 1
                        del chosen[normal_limit:]
                        selected = chosen[len(protected):]
                        del heartbeat["rejection_audit_deferred"]
                if selected and selected[0].get("local_road_closure") is True:
                    # Защита от пересмотра и приоритет перед дополнительными позициями.
                    protected_count += 1
                    manifest["candidates"] = [
                        *protected[:base_protected_count], selected[0],
                        *protected[base_protected_count:], *selected[1:]]
                if ("local_deadline_first_attempt_id" in local_selection
                        or "first_attempt_rescue_id" in local_selection):
                    # До возможной паузы по квоте успеваем начать срочные темы.
                    early_ids = {item["raw_item_id"]
                                 for item in manifest["candidates"][:protected_count]}
                for item in selected:
                    if ("media_pressure_order" in item
                            and item["raw_item_id"] == audit.get("pressure_media_id")):
                        pressure_media_id = item["raw_item_id"]
                        # Переносим вместе с защищёнными темами только первый выбор.
                        # Нельзя обойти более высокие позиции, в том числе перекрытия.
                        if early_ids and item is selected[0]:
                            early_ids.add(pressure_media_id)
                manifest["candidate_count"] = len(manifest["candidates"])
                heartbeat["batch_preselection"] = manifest["batch_preselection"]
            if reassessment_ids is not None and not gpt_waiting:
                occupied = deferred | {c["raw_item_id"] for c in manifest["candidates"]}
                corrections = [i for i in dict.fromkeys(corrections)
                               if i not in occupied and (allowed is None or i in allowed)]
                occupied.update(corrections)
                policy_holds = [i for i in dict.fromkeys(policy_holds)
                                if i not in occupied and (allowed is None or i in allowed)]
                # Для пересмотра выделяем одно место. При срочной нагрузке два
                # назначенных повтора уже исчерпали резерв, свободные места можно занять.
                if (corrections and protected_count < normal_limit
                        and ((not early_ids and limit <= SMALL_PASS) or not two_retries_reserved
                             or len(manifest["candidates"]) < normal_limit)):
                    manifest["candidates"].insert(0, {
                        "raw_item_id": corrections[0], "reassessment": True,
                    })
                    del manifest["candidates"][normal_limit:]
                slots = max(0, normal_limit - len(manifest["candidates"]))
                manifest["candidates"].extend({"raw_item_id": i, "reassessment": True}
                    for i in (corrections[1:] + policy_holds)[:slots])
                manifest["candidate_count"] = len(manifest["candidates"])
                manifest["reassessment_count"] = len(corrections) + len(policy_holds)
            if due_ids:
                # Места для наступивших повторов и проверки отказов. Новый
                # поток сохраняет штатный отбор, но не вытесняет старые ошибки.
                manifest["candidates"] = [
                    *({"raw_item_id": raw_id, "lifecycle_retry": True} for raw_id in retry_ids),
                    *manifest["candidates"][:normal_limit],
                ]
                manifest["candidate_count"] = len(manifest["candidates"])
                heartbeat["lifecycle_due_count"] = len(due)
            if queue_check and heartbeat["batch_preselection"].get("status") != "ranked":
                # Первичный разбор и доставка остаются на паузе. Для отдельной
                # проверки GPT берём только открытые первые попытки публичных СМИ.
                heartbeat["queue_recovery_paused"] = True
                if offer_comparison_media and deadlines:
                    comparison_ids = _comparison_media(
                        pool, protected, heartbeat["batch_preselection"], deadlines,
                        offer_comparison_media, datetime.now(UTC))
                    if comparison_ids:
                        heartbeat["lifecycle_fallback_ids"] = comparison_ids
                        heartbeat["comparison_fallback_count"] = len(comparison_ids)
                        heartbeat["fallback_required"] = True
                manifest["candidates"] = []
                manifest["candidate_count"] = 0
            if early_ids:
                manifest["candidates"].sort(key=lambda item: item["raw_item_id"] not in early_ids)
            quota_candidates: list[dict[str, Any]] = []
            extra_ids: set[int] = set()
            extra_early: set[int] = set()
            if (extend_media and limit == MIXED_PASS and (not queue_first or queue_check)
                    and preselect is not None and prioritize_expiring and deadlines
                    and len(manifest["candidates"]) == limit):
                batch = manifest["batch_preselection"]
                extra = _media_extension(
                    pool, batch, deadlines,
                    occupied={row["raw_item_id"] for row in manifest["candidates"]},
                    review_at=now + timedelta(seconds=monotonic() - cycle_started),
                    review_budget=review_budget, early_count=manifest["early_media_count"],
                    older_media=older_media,
                    fill_ranked=(city == "belgrade" and close_window and not queue_only
                                 and not submissions_only and allowed is None),
                )
                if extra:
                    extra_ids = {row["raw_item_id"] for row in extra}
                    manifest["candidates"].extend(extra)
                    manifest["candidate_count"] = len(manifest["candidates"])
                    batch["media_extension_ids"] = [row["raw_item_id"] for row in extra]
                    batch["deferred_ids"] = [i for i in batch["deferred_ids"] if i not in extra_ids]
                if offer_waiting_media:
                    quota_candidates = _reserve_candidates(
                        pool, batch, manifest["candidates"], deadlines)
            # Перепроверки занимают только свободные места после обычного
            # отбора, включая срочные темы, исправления и дополнительные СМИ.
            extended_audits: set[int] = set()
            if (len(manifest["candidates"]) < MAX_PRIMARY_ITEMS
                    and rejection_audits and len(retry_ids) == lifecycle_retry_slots == 2
                    and limit == MIXED_PASS and extend_media and preselect is not None
                    and allowed is None and not submissions_only and (close_window or queue_only)
                    and heartbeat["batch_preselection"].get("status") in ("ranked", "not_needed")):
                audits = rejection_audits().intersection(due)
                # №25056. Две свежие темы и двадцать готовых перепроверок.
                # При накоплении проверок отдаём им весь остаток пакета.
                free = max(0, limit - len(manifest["candidates"]))
                spare = min(free, SMALL_PASS - len(retry_ids))
                if (city == "belgrade" and len(audits) >= MIXED_PASS
                        and not manifest.get("media_30m_count")
                        and not manifest.get("early_media_count")
                        and not extra_ids and not heartbeat.get("rejection_audit_deferred")):
                    capacity = MAX_PRIMARY_ITEMS if len(audits) >= MAX_PRIMARY_ITEMS else limit
                    spare = max(0, capacity - len(manifest["candidates"]))
                occupied = {c["raw_item_id"] for c in manifest["candidates"]}
                extra_audits = [i for i in due if i in audits and i not in occupied][:spare]
                if extra_audits:
                    extended_audits.update(extra_audits[SMALL_PASS - len(retry_ids):])
                    retry_ids.extend(extra_audits)
                    manifest["candidates"].extend(
                        {"raw_item_id": i, "lifecycle_retry": True} for i in extra_audits)
                    manifest["candidate_count"] = len(manifest["candidates"])
                    heartbeat["spare_audit_count"] = len(extra_audits)
            reassessments = sum(c.get("reassessment") is True for c in manifest["candidates"])
            heartbeat["queue_selection"] = {
                "fresh": len(manifest["candidates"]) - len(retry_ids) - reassessments,
                "retries_and_audits": len(retry_ids), "reassessments": reassessments,
            }
            if preselect is not None:
                heartbeat["batch_preselection"]["full_review_ids"] = [
                    candidate["raw_item_id"] for candidate in manifest["candidates"]]
                if panel is not None:
                    panel.track_reviews(heartbeat["batch_preselection"]["full_review_ids"])
            # Независимый пробный режим по официальным источникам.
            if jev_enabled():
                try:
                    manifest["jev_shadow"] = rank_shadow(manifest["candidates"], city=city)
                except Exception as error:
                    # No model errors or secrets may block the editorial checkpoint.
                    manifest["jev_shadow"] = {
                        "mode": "shadow_only",
                        "decision_effect": "none",
                        "status": "unavailable",
                        "error_type": type(error).__name__,
                    }
            (output / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            next_stage("material_review")
            review_start = now + timedelta(seconds=stage_started - cycle_started)
            review_end = review_start + review_budget
            processed = []
            processing_errors: list[dict[str, Any]] = []
            quota_deferred: set[int] = set()
            quota_fallback: list[int] = []
            for position, candidate in enumerate(manifest["candidates"]):
                # После базовых пяти не захватываем новые карточки на паузе
                # провайдера или при затянувшемся разборе. Хвост остаётся в БД.
                if position >= SMALL_PASS:
                    if quota_deferred:
                        heartbeat["extension_stop"] = "quota"
                    # Сбой аудита может быть передан резерву без исключения.
                    # Два таких сбоя оставляют дополнительные проверки в очереди.
                    elif (len(processing_errors) >= SMALL_PASS or (
                            candidate["raw_item_id"] in extended_audits
                            and len(heartbeat.get("deferred_audit_ids", []))
                            + len(heartbeat.get("scheduled_audit_retry_ids", [])) >= 2)):
                        heartbeat["extension_stop"] = "errors"
                    elif monotonic() - stage_started >= review_budget.total_seconds():
                        heartbeat["extension_stop"] = "time"
                    if "extension_stop" in heartbeat:
                        count = len(manifest["candidates"]) - position
                        heartbeat["extension_deferred_count"] = count
                        if (heartbeat["extension_stop"] == "quota" and offer_waiting_media
                                and deadlines and not submissions_only
                                and len(processing_errors) < SMALL_PASS):
                            # Резервные места не входят в отбор и попытки Gemini.
                            offers = _offer_quota_tail(
                                [*manifest["candidates"][position:], *quota_candidates], deadlines,
                                slots=MAX_PRIMARY_ITEMS - position,
                                review_end=review_end,
                                clock=lambda: now + timedelta(seconds=monotonic() - cycle_started),
                                offer=offer_waiting_media,
                            )
                            if offers:
                                heartbeat["quota_media_tail_ids"] = offers
                                quota_fallback.extend(offers)
                                quota_deferred.update(offers)
                        break
                raw_id = candidate["raw_item_id"]
                if deadlines and raw_id in extra_ids:
                    at = now + timedelta(seconds=monotonic() - cycle_started)
                    # Если Gemini уже отказал, нельзя тратить остаток окна GPT
                    # на дополнительные позиции. При остатке меньше пяти минут
                    # резерв эту карточку уже не примет.
                    if any(
                        error["error_type"] == "GeminiWorkerError"
                        and (due_at := deadlines.get(error["raw_item_id"])) is not None
                        and at <= due_at - RESERVE_MIN_REMAINING <= review_end
                        for error in processing_errors
                    ):
                        heartbeat["extension_stop"] = "reserve_deadline"
                        heartbeat["extension_deferred_count"] = len(extra_ids) - (position - limit)
                        break
                    if deadlines[raw_id] > at + NEXT_COLLECTION_WINDOW:
                        extra_early.add(raw_id)
                try:
                    result = process(raw_id)
                except Exception as error:
                    if not continue_on_error:
                        raise
                    with Session(engine) as session:
                        failed_id = source_replacement_target(session, raw_id) or raw_id
                        record = _read_record(session, failed_id) if lifecycle_due else None
                        snapshot = lifecycle_at_error(record.details if record else None)
                    processing_errors.append({
                        "raw_item_id": failed_id, **material_failure(error), **snapshot,
                    })
                    continue
                if result.get("status") == "quota_deferred":
                    quota_deferred.add(raw_id)
                    if result.get("offer_fallback") is True and raw_id not in quota_fallback:
                        quota_fallback.append(raw_id)
                    continue
                # Ошибку проверки отказа жизненный цикл может сам передать GPT.
                # Это отдельный маршрут, не исключение в processing_errors.
                if ((result.get("status") == "waiting_fallback"
                     and result.get("reason") == "rejection_audit_model_unavailable")
                        or _exhausted_audit_fallback(raw_id, result)):
                    heartbeat.setdefault("deferred_audit_ids", []).append(raw_id)
                elif _scheduled_audit_retry(raw_id, result):
                    heartbeat.setdefault("scheduled_audit_retry_ids", []).append(raw_id)
                (output / f"editorial-{raw_id}.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                if result.get("replaced_unavailable_raw_item_id") == raw_id:
                    with Session(engine) as session:
                        raw_id = source_replacement_target(session, raw_id) or raw_id
                if raw_id not in processed:
                    processed.append(raw_id)
            next_stage("remaining_scan")
            with Session(engine) as session:
                if deadlines is not None:
                    # Отбор и даже вызов process не доказывают начало попытки.
                    # Квота или истечение срока могут остановить её до захвата.
                    first_ids = [row["raw_item_id"] for row in manifest["candidates"]
                                 if row["raw_item_id"] in deadlines]
                    early_media_ids = {row["raw_item_id"] for row in manifest["candidates"]
                                       if "early_media_order" in row}
                    media_ids = {row["raw_item_id"] for row in manifest["candidates"]
                                 if row.get("urgent_media") is True}
                    started = 0
                    telegram_started = 0
                    early_media_started = 0
                    advanced_media_started = 0
                    pressure_media_started = 0
                    extra_started: set[int] = set()
                    media_started = 0
                    media_30m_started = 0
                    deadline_started = 0
                    before_collection = aware_datetime(window["until"]) + NEXT_COLLECTION_WINDOW
                    for first_id in first_ids:
                        record = _read_record(session, first_id)
                        attempts = record.details.get("attempts") if record else None
                        if type(attempts) is int and attempts > 0:
                            started += 1
                            deadline_started += int(first_id in first_comparison)
                            telegram_started += int(first_id in telegram_ids)
                            if first_id in extra_ids:
                                extra_started.add(first_id)
                            pressure_media_started += int(first_id == pressure_media_id)
                            if first_id in early_media_ids:
                                early_media_started += 1
                                advanced_media_started += int(first_id == advanced_media_id)
                            if first_id in media_ids:
                                media_started += 1
                                media_30m_started += int(deadlines[first_id] <= before_collection)
                    if "deadline_group" in media_triage:
                        media_triage["deadline_started"] = deadline_started
                    telegram = collection.get("telegram_discovery")
                    if not queue_only and not submissions_only and isinstance(telegram, dict):
                        heartbeat["telegram_discovery"] = {
                            **telegram, "eligible": len(telegram_ids.intersection(deadlines)),
                            "primary_started": telegram_started,
                        }
                    heartbeat["first_attempts"] = {
                        "selected": len(first_ids), "started": started,
                        "urgent_local": manifest["local_deadline_count"],
                        "urgent_city_source": manifest["city_source_deadline_count"],
                        "urgent_media": manifest["media_deadline_count"],
                        "media_30m": manifest["media_30m_count"],
                        "media_selected": len(media_ids),
                        "media_started": media_started,
                        "media_30m_started": media_30m_started,
                        **({"media_early": manifest["early_media_count"],
                            "media_early_started": early_media_started,
                            "media_advanced_started": advanced_media_started}
                           if "early_media_count" in manifest else {}),
                    }
                    if first_ids:
                        closest = min(deadlines[key] for key in first_ids)
                        heartbeat["first_attempts"]["min_seconds_at_window_end"] = max(
                            0, int((closest - aware_datetime(window["until"])).total_seconds()))
                    if extra_ids:
                        heartbeat["first_attempts"].update(
                            media_extra_selected=len(extra_ids),
                            media_extra_started=len(extra_started),
                            media_extra_early_started=len(extra_started & extra_early),
                        )
                    if route_name := manifest.get("media_early_route"):
                        heartbeat["first_attempts"]["media_early_route"] = route_name
                    if pressure_media_id is not None and pressure_media_id in first_ids:
                        heartbeat["first_attempts"].update(
                            media_pressure_seconds=int(
                                (deadlines[pressure_media_id]
                                 - aware_datetime(window["until"])).total_seconds()),
                            media_pressure_started=pressure_media_started,
                            media_pressure_offered=int(pressure_media_id in quota_fallback),
                        )
                    if advanced_media_started and advanced_media_id is not None:
                        heartbeat["first_attempts"]["media_advanced_seconds"] = int(
                            (deadlines[advanced_media_id] - aware_datetime(window["until"]))
                            .total_seconds())
                # Повторный sweep учитывает только что завершённые попытки.
                if lifecycle_due:
                    remaining_due, lifecycle_excluded = lifecycle_due()
                else:
                    remaining_due = []
                remaining_allowed = allowed_items() if allowed_items else None
                due_tail = {i for i in remaining_due
                            if remaining_allowed is None or i in remaining_allowed}
                if rejection_audits and lifecycle_due:
                    heartbeat["remaining_audit_count"] = len(due_tail & rejection_audits())
                remaining = select_candidates(session, city=city,
                    since=aware_datetime(window["since"]),
                    until=aware_datetime(window["until"]), limit=1,
                    allowed_raw_ids=remaining_allowed,
                    excluded_raw_ids=lifecycle_excluded | due_tail,
                    deferred_raw_ids=gpt_deferred.union(gpt_candidate_ids),
                    priority_raw_ids=priority_ids,
                    first_attempt_deadlines=(first_attempt_deadlines()
                                             if first_attempt_deadlines and preselect else None),
                    locality_aliases=locality_aliases,
                    local_place_aliases=local_place_aliases,
                    outside_headline_phrases=outside_headline_phrases,
                    freshness_timezone=freshness_timezone)
                revision_count = session.scalar(select(func.count()).select_from(
                    SourceRevision).join(RawItem).join(Source).where(Source.city == city))
            additional_remaining = (len(due_tail) if lifecycle_due else
                sum(map(len, reassessment_ids())) if reassessment_ids else 0)
            if len(processing_errors) == 1 and processing_errors[0].get("scope"):
                failed_id = processing_errors[0]["raw_item_id"]
                if (failed_id in lifecycle_excluded or failed_id in gpt_deferred
                        or failed_id in due_tail):
                    processing_errors[0]["excluded_from_queue"] = True
            pending_ids = lifecycle_fallback_items() if lifecycle_fallback_items else set()
            ordered = pending_ids if isinstance(pending_ids, list) else sorted(pending_ids)
            fallback_ids = ordered[:limit + len(extra_ids)]
            # №24679. При 429 в конце дополнительного прохода не будет
            # следующей позиции, на которой сработал бы обычный перенос.
            # Заполняем свободные места первого пакета GPT. До захвата
            # резервом это по-прежнему ожидание, без списания попытки.
            if (queue_first and not queue_check and offer_waiting_media and deadlines
                    and not quota_deferred and not fallback_ids and not isolated
                    and "extension_stop" not in heartbeat
                    and 0 < len(processing_errors) < SMALL_PASS
                    and len(processed) + len(processing_errors) == MAX_PRIMARY_ITEMS
                    and processing_errors[-1]["raw_item_id"]
                    == manifest["candidates"][-1]["raw_item_id"]
                    and processing_errors[-1].get("error_phase") == "http_error_429"
                    and all(e["error_type"] == "GeminiWorkerError" for e in processing_errors)
                    and all(e.get("scope") == "gemini_5xx" for e in processing_errors[:-1])
                    and heartbeat["batch_preselection"].get("status") == "ranked"):
                unselected = verified_unselected(heartbeat["batch_preselection"])
                unselected.difference_update(processed, gpt_deferred, lifecycle_excluded, due_tail,
                                             (e["raw_item_id"] for e in processing_errors))
                urgent = [row for row in pool if row["raw_item_id"] in unselected
                          and row["raw_item_id"] in deadlines
                          and deadlines[row["raw_item_id"]] <= review_start + NEXT_COLLECTION_WINDOW
                          and _public_media(row) and row["source"].get("auto_publish") is True
                          and row["source"].get("high_risk") is False
                          and not row.get("local_road_closure")]
                offers = _offer_quota_tail(
                    urgent, deadlines, slots=SMALL_PASS - len(processing_errors),
                    review_end=review_end,
                    clock=lambda: now + timedelta(seconds=monotonic() - cycle_started),
                    offer=offer_waiting_media,
                )
                if offers:
                    heartbeat["quota_media_tail_ids"] = offers
                    quota_fallback.extend(offers)
                    quota_deferred.update(offers)
            if (not queue_only and not submissions_only and close_window and deadlines
                    and offer_waiting_media and quota_fallback and not processing_errors
                    and not processed and gemini_preselection_phase(heartbeat) == "http_error_429"
                    and heartbeat["batch_preselection"].get("quota_screened")):
                # Сроки и разрешения перепроверяются при захвате после приёма заявок.
                # Здесь только сохраняем нетронутые темы, не создавая попытку.
                spares = _outage_media(
                    pool, heartbeat["batch_preselection"], deadlines,
                    set(fallback_ids).union(quota_fallback, gpt_deferred, isolated),
                    now + timedelta(seconds=monotonic() - cycle_started))
                if spares:
                    heartbeat["quota_spare_ids"] = spares
            # Проверочное сравнение остаётся коротким. Из прошлого полного сбора
            # запоминаем только ещё доступные темы, не захватывая их для GPT.
            paused = heartbeat.get("queue_recovery_paused") is True
            if (queue_check and recovery_pool and offer_error_media and deadlines
                    and previous and verified_deferred_media(previous, paused=paused)
                    and not quota_deferred and "extension_stop" not in heartbeat
                    and ((paused
                          and heartbeat["batch_preselection"].get("error_phase") == "http_error_5xx"
                          and heartbeat.get("comparison_fallback_count") == MAX_PRIMARY_ITEMS)
                         or (2 <= len(processing_errors) <= SMALL_PASS
                             and all(e.get("scope") == "gemini_5xx" for e in processing_errors)
                             and heartbeat["batch_preselection"].get("status") == "ranked"))):
                excluded = set(heartbeat["batch_preselection"]["full_review_ids"])
                excluded.update(heartbeat.get("lifecycle_fallback_ids", []))
                spares = _outage_media(
                    recovery_pool, previous["batch_preselection"], deadlines,
                    excluded.union(processed, fallback_ids, gpt_deferred, isolated),
                    now + timedelta(seconds=monotonic() - cycle_started),
                )
                if spares:
                    heartbeat.update(recheck_source_id=previous["run_id"], recheck_spare_ids=spares)
            # После пяти отказов Gemini прекращаем первичные вызовы. Уже открытые
            # задания и ошибки текущего прохода сохраняют свои места перед остатком.
            if (heartbeat.get("extension_stop") == "errors" and offer_error_media
                    and deadlines and prioritize_expiring and not quota_deferred
                    and preselect is not None
                    and _error_tail_order(heartbeat["batch_preselection"], pool)
                    and len(processing_errors) == SMALL_PASS
                    and all(e.get("scope") == "gemini_5xx" for e in processing_errors)):
                occupied_ids = set(fallback_ids).union(e["raw_item_id"] for e in processing_errors)
                unstarted = manifest["candidates"][-heartbeat["extension_deferred_count"]:]
                tail = _offer_quota_tail(
                    [row for row in unstarted if row["raw_item_id"] not in occupied_ids],
                    deadlines, slots=MAX_PRIMARY_ITEMS - len(occupied_ids),
                    review_end=review_end,
                    clock=lambda: now + timedelta(seconds=monotonic() - cycle_started),
                    offer=offer_error_media,
                )
                if tail:
                    fallback_ids.extend(tail)
                    heartbeat["error_media_tail_ids"] = tail
                    heartbeat["error_media_tail_count"] = len(tail)
                if not queue_only and not submissions_only and close_window:
                    fresh = _outage_media(
                        pool, heartbeat["batch_preselection"], deadlines,
                        set(fallback_ids).union(gpt_deferred, processed, occupied_ids),
                        now + timedelta(seconds=monotonic() - cycle_started),
                    )
                    if fresh:
                        heartbeat["outage_media_ids"] = fresh
            # В №22984 предложение истекло за 96 минут до возвращения Gemini.
            # Только полный сбор, свободные места после всех текущих заданий.
            if (renew_unstarted and city == "belgrade" and close_window and not queue_only
                    and not submissions_only and allowed_items is None and not gpt_waiting
                    and lifecycle_due and not heartbeat.get("outage_media_ids")
                    and not (remaining["eligible_count"]
                             and (processing_errors or quota_deferred))):
                occupied = set(fallback_ids).union(quota_fallback, gpt_candidate_ids,
                                                   (e["raw_item_id"] for e in processing_errors))
                slots = MAX_PRIMARY_ITEMS - len(occupied)
                if slots > 0:
                    with Session(engine) as session:
                        renewed = renew_quota_media(session, now=datetime.now(UTC), slots=slots)
                    renewed = [i for i in renewed if i not in occupied and i in lifecycle_excluded]
                    if renewed:
                        fallback_ids.extend(renewed)
                        heartbeat["renewed_quota_media_count"] = len(renewed)
                    if (not remaining["eligible_count"] and not gpt_deferred
                            and not renewed and len(pending_ids) <= len(fallback_ids)):
                        with Session(engine) as session, session.begin():
                            audits_for_gpt = reserve_quota_audits(
                                session, now=datetime.now(UTC), slots=slots,
                                eligible=set(lifecycle_excluded) - occupied,
                            )
                        if audits_for_gpt:
                            fallback_ids.extend(audits_for_gpt)
                            heartbeat["quota_audit_fallback_count"] = len(audits_for_gpt)
            if quota_deferred:
                heartbeat["quota_deferred_count"] = len(quota_deferred)
            if quota_fallback:
                heartbeat["quota_fallback_count"] = len(quota_fallback)
                heartbeat["quota_fallback_ids"] = quota_fallback
                heartbeat["fallback_required"] = True
            if fallback_ids:
                heartbeat["fallback_required"] = True
                heartbeat["lifecycle_fallback_ids"] = fallback_ids
            complete = (remaining["eligible_count"] + additional_remaining == 0
                        and not processing_errors and not gpt_waiting and not fallback_ids
                        and not quota_deferred and close_window)
            heartbeat.update(status="PRIMARY_OK" if complete else "PRIMARY_PARTIAL",
                window_complete=complete, processed_raw_item_ids=processed,
                processing_errors=processing_errors,
                gpt_deferred_count=len(gpt_deferred.union(gpt_candidate_ids)),
                lifecycle_excluded_count=len(lifecycle_excluded),
                remaining_count=remaining["eligible_count"] + additional_remaining,
                remaining_eligible_count=remaining["eligible_count"],
                remaining_due_count=len(due_tail),
                remaining_gpt_event_count=remaining["deferred_event_count"],
                remaining_local_deadline_count=remaining.get("local_deadline_count", 0),
                remaining_city_source_deadline_count=remaining.get("city_source_deadline_count", 0),
                remaining_media_deadline_count=remaining.get("media_deadline_count", 0),
                remaining_media_30m_count=remaining.get("media_30m_count", 0),
                missing_published_at_count=remaining["missing_published_at_count"],
                review_required=collection.get("review_required", 0),
                revision_snapshots=revision_count)
            if "quota_spare_ids" in heartbeat and not quota_spare_target(heartbeat):
                del heartbeat["quota_spare_ids"]
        except Exception as error:
            # Do not persist exception messages: API errors can contain secrets.
            heartbeat["error_type"] = type(error).__name__
        finally:
            stage_seconds[active_stage] = round(monotonic() - stage_started, 3)
            heartbeat["stage_seconds"] = stage_seconds
        with Session(engine) as session:
            stored = session.get(SchedulerRun, run_id)
            assert stored is not None
            stored.status = ("success" if heartbeat["window_complete"] else
                             "partial" if heartbeat["status"] == "PRIMARY_PARTIAL"
                             else "failed")
            stored.finished_at = datetime.now(UTC)
            stored.details = heartbeat
            session.commit()
        (output / "heartbeat.json").write_text(
            json.dumps(heartbeat, ensure_ascii=False, indent=2), encoding="utf-8")
        return heartbeat


def main() -> None:
    parser = argparse.ArgumentParser(description="Подготовить ограниченную пачку без потери хвоста")
    parser.add_argument("--city", default="belgrade")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if os.environ.get("APP_ENV", "").lower() != "staging" or not os.getenv("DATABASE_URL"):
        parser.exit(1, "Нужны явные APP_ENV=staging и DATABASE_URL.\n")
    if not os.getenv("GEMINI_API_KEY"):
        parser.exit(1, "Не настроен GEMINI_API_KEY.\n")
    from relocant_media.ops.collect_cli import collect
    from relocant_media.ops.editorial_cli import _run

    if args.city != "belgrade":
        parser.exit(1, "Пока настроен только Белград.\n")
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        result = run_cycle(engine, city=args.city, output=args.output, now=datetime.now(UTC),
            ingest=lambda: asyncio.run(collect(args.city, Path("cities/belgrade/sources"),
                                              ("city_beograd_news", "cukarica_news"))),
            process=lambda raw_id: asyncio.run(_run(raw_id, False, "fake")))
    except Exception:
        parser.exit(1, "Primary не завершён: проверьте БД, схему и журнал запуска.\n")
    finally:
        engine.dispose()
    print(json.dumps(result, ensure_ascii=False))
    if result["status"] != "PRIMARY_OK":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
