"""Bounded primary preparation with durable PostgreSQL windows; no real publisher."""
import argparse
import asyncio
import hashlib
import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any

from pydantic import ValidationError
from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from relocant_media.ai.batch_preselection import provider_handoff
from relocant_media.ai.jev import jev_enabled, rank_shadow
from relocant_media.ai.provider import StructuredOutputError
from relocant_media.domain.freshness import GUIDE_SOURCE_TYPE
from relocant_media.ops.candidates_cli import aware_datetime, select_candidates
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services.editorial import source_replacement_target
from relocant_media.storage.models import EditorialRun, RawItem, Source, SourceRevision
from relocant_media.storage.primary_lock import primary_lock
from relocant_media.storage.sqlite_schema import verify_sqlite_schema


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


def isolated_format_error(report: dict[str, Any]) -> int | None:
    """Только одна локальная ошибка разбора при завершённой обработке других тем."""
    errors = report.get("processing_errors")
    processed = report.get("processed_raw_item_ids")
    if (not isinstance(errors, list) or len(errors) != 1 or not isinstance(errors[0], dict)
            or not isinstance(processed, list) or not processed
            or not all(type(i) is int and i > 0 for i in processed)):
        return None
    error = errors[0]
    raw_id = error.get("raw_item_id")
    if (error.get("error_type") == "StructuredOutputError"
            and error.get("scope") == "material_format"
            and type(raw_id) is int and raw_id > 0 and raw_id not in processed):
        return raw_id
    return None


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
    lifecycle_fallback_items: Callable[[], set[int]] | None = None,
    first_attempt_deadlines: Callable[[], dict[int, datetime]] | None = None,
    outside_headline_phrases: tuple[str, ...] = (),
    lifecycle_retry_slots: int = 2,
    close_window: bool = True,
) -> dict[str, Any]:
    if (engine.dialect.name not in {"postgresql", "sqlite"}
            or not city.strip() or not 1 <= limit <= 5
            or type(lifecycle_retry_slots) is not int or not 0 <= lifecycle_retry_slots <= 5
            or type(close_window) is not bool):
        raise ValueError("supported database, city and limit 1..5 required")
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

        def next_stage(name: str) -> None:
            nonlocal active_stage, stage_started
            transition = monotonic()
            stage_seconds[active_stage] = round(transition - stage_started, 3)
            active_stage, stage_started = name, transition

        if not close_window:
            heartbeat["scope_limited"] = True
        try:
            collection = ingest()
            (output / "ingest.json").write_text(json.dumps(collection), encoding="utf-8")
            isolated: set[int] = set()
            if collection.get("queue_only") is True:
                heartbeat["queue_only"] = True
                # У приёма обращений другой ключ. Следующий полный сбор не наследует запрет.
                with Session(engine) as session:
                    previous = session.scalar(select(SchedulerRun.details).where(
                        SchedulerRun.task_key == f"editorial-primary:{city}",
                        SchedulerRun.id < run_id,
                    ).order_by(SchedulerRun.id.desc()).limit(1))
                if previous and (failed := isolated_format_error(previous)) is not None:
                    isolated.add(failed)
            else:
                heartbeat["collection_failures"] = collection["failures"]
            if collection_seconds := collection.get("collection_seconds"):
                heartbeat["collection_seconds"] = collection_seconds
            if collection["failures"] and not allow_partial_ingest:
                raise ValueError("source collection incomplete")
            next_stage("candidate_selection")
            corrections, policy_holds = reassessment_ids() if reassessment_ids else ([], [])
            priority_ids = priority_items() if priority_items else set()
            due_ids, lifecycle_excluded = lifecycle_due() if lifecycle_due else ([], set())
            allowed = allowed_items() if allowed_items else None
            retry_ids = [raw_id for raw_id in dict.fromkeys(due_ids)
                         if raw_id not in isolated and (allowed is None or raw_id in allowed)][
                             :min(lifecycle_retry_slots, limit)]
            normal_limit = limit - len(retry_ids)
            with Session(engine) as session:
                gpt_pending = deferred_items(session) if deferred_items else set()
                gpt_deferred = gpt_pending - set(due_ids)
                # Просроченные/закрытые материалы и ещё не наступившие повторы
                # исключаются независимо от наличия резервного обработчика.
                deferred = gpt_deferred | lifecycle_excluded | isolated
                manifest = select_candidates(session, city=city,
                    since=aware_datetime(window["since"]),
                    until=aware_datetime(window["until"]),
                    limit=30 if preselect else limit, newest_first=newest_first,
                    priority_raw_ids=priority_ids,
                    allowed_raw_ids=allowed_items() if allowed_items else None,
                    excluded_raw_ids=deferred | set(retry_ids),
                    recent_source_counts=recent_source_counts() if recent_source_counts else None,
                    locality_aliases=locality_aliases,
                    local_place_aliases=local_place_aliases,
                    local_sports_club_aliases=local_sports_club_aliases,
                    first_attempt_deadlines=(first_attempt_deadlines()
                                             if first_attempt_deadlines and preselect else None),
                    outside_headline_phrases=outside_headline_phrases,
                    freshness_timezone=freshness_timezone,
                    source_priorities=candidate_priorities() if candidate_priorities else None)
            if discarded := manifest.get("freshness_discarded"):
                heartbeat["queue_freshness_discarded"] = discarded
            gpt_waiting = False
            gpt_candidate_ids: list[int] = []
            protected_count = 0
            if preselect is not None:
                next_stage("batch_preselection")
                candidates = manifest["candidates"]
                protected = [candidate for candidate in candidates if (
                    candidate["raw_item_id"] in priority_ids
                    or candidate["source"]["type"] == GUIDE_SOURCE_TYPE
                    or candidate["source"]["ownership"] == "official" and re.search(
                        r"obustav|izmen.*saobra|preusmer|затвор|обустав|измен.*саобра",
                        candidate["evidence"]["title"], re.IGNORECASE,
                    )
                )][:normal_limit]
                protected_ids = {item["raw_item_id"] for item in protected}
                pool = [item for item in candidates if item["raw_item_id"] not in protected_ids]
                local_due = next((item for item in candidates
                                  if item.get("local_deadline_first_attempt") is True), None)
                # Срочное местное перекрытие из СМИ сохраняет последний свободный слот.
                if (local_due is not None and local_due in pool and len(protected) < normal_limit
                        and (normal_limit - len(protected) > 1
                             or not any(item.get("local_road_closure") is True for item in pool))):
                    protected.append(local_due)
                    pool.remove(local_due)
                prioritized_local_id = (
                    local_due["raw_item_id"] if local_due is not None and local_due in protected
                    else None
                )
                protected_count = len(protected) if prioritized_local_id is not None else 0
                batch_slots = normal_limit - len(protected)
                selected, audit = preselect(pool, batch_slots)
                if (len(selected) > batch_slots
                        or any(type(item.get("raw_item_id")) is not int for item in selected)
                        or len({item["raw_item_id"] for item in selected}) != len(selected)
                        or any(not any(item is original for original in pool)
                               for item in selected)):
                    raise ValueError("preselection returned invalid candidate objects")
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
                    **({"local_deadline_first_attempt_id": prioritized_local_id}
                       if prioritized_local_id is not None else {})}
                manifest["candidates"] = [*protected, *selected]
                manifest["candidate_count"] = len(manifest["candidates"])
                heartbeat["batch_preselection"] = manifest["batch_preselection"]
            if reassessment_ids is not None and not gpt_waiting:
                selected_ids = {candidate["raw_item_id"] for candidate in manifest["candidates"]}
                corrections = [i for i in corrections
                               if i not in selected_ids and i not in deferred]
                policy_holds = [i for i in policy_holds
                                if i not in selected_ids and i not in deferred]
                # Repair one previously stalled decision even if the fresh queue is full.
                if corrections and protected_count < normal_limit:
                    manifest["candidates"].insert(0, {
                        "raw_item_id": corrections[0], "reassessment": True,
                    })
                    del manifest["candidates"][normal_limit:]
                slots = normal_limit - len(manifest["candidates"])
                manifest["candidates"].extend({"raw_item_id": i, "reassessment": True}
                    for i in (corrections[1:] + policy_holds)[:slots])
                manifest["candidate_count"] = len(manifest["candidates"])
                manifest["reassessment_count"] = len(corrections) + len(policy_holds)
            if due_ids:
                # Места для наступивших повторов и проверки отказов. Новый
                # поток сохраняет штатный отбор, но не вытесняет старые ошибки.
                retry_set = set(retry_ids)
                manifest["candidates"] = [
                    *({"raw_item_id": raw_id, "lifecycle_retry": True} for raw_id in retry_ids),
                    *(item for item in manifest["candidates"]
                      if item["raw_item_id"] not in retry_set),
                ][:limit]
                manifest["candidate_count"] = len(manifest["candidates"])
                heartbeat["lifecycle_due_count"] = len(due_ids)
            if preselect is not None:
                heartbeat["batch_preselection"]["full_review_ids"] = [
                    candidate["raw_item_id"] for candidate in manifest["candidates"]]
            # Jev is a non-authoritative, optional observer; it never edits the queue.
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
            processed = []
            processing_errors = []
            quota_deferred: set[int] = set()
            quota_fallback: list[int] = []
            for candidate in manifest["candidates"]:
                raw_id = candidate["raw_item_id"]
                try:
                    result = process(raw_id)
                except Exception as error:
                    if not continue_on_error:
                        raise
                    frame = error.__traceback__
                    while frame is not None and frame.tb_next is not None:
                        frame = frame.tb_next
                    with Session(engine) as session:
                        failed_id = source_replacement_target(session, raw_id) or raw_id
                    # Незавершённый вызов модели тоже даёт StructuredOutputError,
                    # но без локальной ошибки проверки схемы ответа.
                    local_format = (
                        type(error) is StructuredOutputError
                        and isinstance(error.__cause__, (ValidationError, json.JSONDecodeError))
                    )
                    processing_errors.append({"raw_item_id": failed_id,
                        **({"scope": "material_format"} if local_format else {}),
                        "error_type": type(error).__name__,
                        "error_site": (f"{Path(frame.tb_frame.f_code.co_filename).name}:"
                                       f"{frame.tb_lineno}" if frame is not None else "unknown")})
                    continue
                if result.get("status") == "quota_deferred":
                    quota_deferred.add(raw_id)
                    if result.get("offer_fallback") is True and raw_id not in quota_fallback:
                        quota_fallback.append(raw_id)
                    continue
                (output / f"editorial-{raw_id}.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                if result.get("replaced_unavailable_raw_item_id") == raw_id:
                    with Session(engine) as session:
                        raw_id = source_replacement_target(session, raw_id) or raw_id
                if raw_id not in processed:
                    processed.append(raw_id)
            next_stage("remaining_scan")
            with Session(engine) as session:
                # Повторный sweep учитывает только что завершённые попытки.
                if lifecycle_due:
                    remaining_due, lifecycle_excluded = lifecycle_due()
                else:
                    remaining_due = []
                remaining = select_candidates(session, city=city,
                    since=aware_datetime(window["since"]),
                    until=aware_datetime(window["until"]), limit=1,
                    allowed_raw_ids=allowed_items() if allowed_items else None,
                    excluded_raw_ids=lifecycle_excluded, priority_raw_ids=priority_ids,
                    freshness_timezone=freshness_timezone)
                revision_count = session.scalar(select(func.count()).select_from(
                    SourceRevision).join(RawItem).join(Source).where(Source.city == city))
            additional_remaining = (len(remaining_due) if lifecycle_due else
                sum(map(len, reassessment_ids())) if reassessment_ids else 0)
            if len(processing_errors) == 1 and processing_errors[0].get("scope"):
                failed_id = processing_errors[0]["raw_item_id"]
                if failed_id in lifecycle_excluded or failed_id in gpt_deferred:
                    processing_errors[0]["excluded_from_queue"] = True
            fallback_ids = sorted(lifecycle_fallback_items())[:limit] if (
                lifecycle_fallback_items) else []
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
                missing_published_at_count=remaining["missing_published_at_count"],
                review_required=collection.get("review_required", 0),
                revision_snapshots=revision_count)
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
