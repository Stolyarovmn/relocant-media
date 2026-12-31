"""Ограниченная обработка накопившихся событий между двумя полными сборами."""
from datetime import datetime, timedelta
from typing import Any

from relocant_media.ai.diagnostics import gemini_preselection_phase
from relocant_media.ai.openai_responses import MAX_CALLS, MIN_CALLS_TO_START
from relocant_media.ops.material_errors import (
    isolated_material_error,
    local_validation_failure,
    recovered_response,
    reserve_audit_scheduled,
    resolved_by_reserve,
)
from relocant_media.queue_limits import MAX_PRIMARY_ITEMS, MIXED_PASS, SMALL_PASS

LARGE_QUEUE = 10
MAX_EXTRA_PASSES = 3
SERIES_WINDOW = timedelta(minutes=22)
URGENT_RECOVERY_WINDOW = timedelta(minutes=25)
RESERVE_START_GRACE = timedelta(minutes=1)
PASS_DELAY = timedelta(minutes=4)


def has_time_for_extra(full: str, finished: str) -> bool:
    """Учесть обязательную паузу уже при назначении следующего прохода."""
    try:
        start, end = datetime.fromisoformat(full), datetime.fromisoformat(finished)
    except (TypeError, ValueError):
        return False
    return (start.tzinfo is not None and end.tzinfo is not None and start <= end
            and end - start + PASS_DELAY < SERIES_WINDOW)


def available_events(report: dict[str, Any]) -> int | None:
    remaining = report.get("remaining_eligible_count")
    deferred = report.get("gpt_deferred_count")
    # Старые отчёты содержат только число материалов. В новых одна полностью
    # отложенная группа вычитается один раз, даже при нескольких источниках.
    held = report.get("remaining_gpt_event_count", deferred)
    if (type(remaining) is not int or type(deferred) is not int or type(held) is not int
            or remaining < 0 or not 0 <= held <= deferred):
        return None
    return remaining - held


def series_due(series: object, full: datetime, intake: datetime, now: datetime) -> bool:
    if not isinstance(series, dict) or series.get("full") != full.isoformat():
        return False
    done = series.get("done")
    kind = series.get("kind")
    recovery = kind in ("urgent_after_recheck", "reserve_after_recheck", "large_after_recheck")
    probe = kind in ("recheck", "primary_probe")
    after_reserve = kind == "probe_after_reserve"
    if (type(done) is not int or not 0 <= done < MAX_EXTRA_PASSES
            or (not recovery and not probe and not after_reserve
                and kind not in ("backlog", "reserve", "after_recheck"))
            or ((probe or kind == "reserve") and done)
            or ((recovery or after_reserve or kind == "after_recheck") and done != 1)
            or (kind in ("reserve", "reserve_after_recheck")
                and not valid_reserve_target(series.get("target")))):
        return False
    try:
        last = datetime.fromisoformat(series["last"])
    except (KeyError, ValueError, TypeError):
        return False
    delay = timedelta(minutes=10) if probe else PASS_DELAY
    window = URGENT_RECOVERY_WINDOW if recovery else SERIES_WINDOW
    # Приём должен завершиться в обычном окне. Даём следующему заданию
    # Actions минуту на запуск только для уже назначенного последнего пакета GPT.
    if (kind == "reserve_after_recheck" and intake < full + window
            and now - intake <= PASS_DELAY):
        window += RESERVE_START_GRACE
    return (last.tzinfo is not None and full <= last < intake <= now
            and (not after_reserve or (full < last and now - full >= timedelta(minutes=10)))
            and (not recovery or timedelta(minutes=10) <= last - full < SERIES_WINDOW - PASS_DELAY)
            and now - last >= delay and now - full < window)


def isolated_format(report: dict[str, Any]) -> bool:
    """Вызывается после проверки одиночной ошибки и успешных вызовов провайдеров."""
    hosted = report.get("hosted_gpt_fallback", {})
    rows = hosted.get("materials", [])
    failed_id = report["processing_errors"][0]["raw_item_id"]
    matches = [row for row in rows if row.get("raw_item_id") == failed_id]
    if not matches:
        # При следующем проходе номер исключён из первичного и резервного разбора.
        return True
    if len(matches) != 1 or hosted.get("status") != "processed":
        return False
    row = matches[0]
    if type(row["raw_item_id"]) is not int:
        return False
    if reserve_audit_scheduled(row):
        return True
    if row.get("status") == "human_review" and row.get("lifecycle_state") == "waiting":
        # Подготовка ручного согласования остаётся отдельной задачей.
        return row.get("lifecycle_reason") in (
            "waiting_for_owner_review_preparation", "waiting_for_owner_approval")
    return ((row.get("status") == "ready" and row.get("lifecycle_state") == "ready")
            or (row.get("status") in ("human_review", "blocked", "skipped")
                and row.get("lifecycle_state") == "blocked"))


def made_progress(report: dict[str, Any], calls: list[Any]) -> bool:
    attempts = report.get("first_attempts")
    started = attempts.get("started") if isinstance(attempts, dict) else None
    return (type(started) is int and 0 < started <= MAX_PRIMARY_ITEMS
            and any(call.get("provider") == "gemini" and call.get("status") == "completed"
                    for call in calls if isinstance(call, dict)))


def _reserve_tasks(hosted: dict[str, Any], calls: list[Any]) -> dict[int, list[str]]:
    """Сопоставить последовательные решения с непересекающимися вызовами GPT."""
    count = hosted.get("model_calls")
    reserve = [row for row in calls if isinstance(row, dict) and row.get("provider") == "openai"]
    if (hosted.get("status") not in ("processed", "budget_or_provider_unavailable")
            or type(count) is not int
            or not 1 <= count <= MAX_CALLS or count != len(reserve) or calls[-count:] != reserve
            or any(row.get("status") != "completed" or row.get("error_phase")
                   or not isinstance(row.get("task"), str) for row in reserve)):
        return {}
    offset = 0
    result: dict[int, list[str]] = {}
    owner: dict[str, Any] | None = None
    for row in hosted.get("materials", []):
        key, start, size = row.get("raw_item_id"), row.get("call_offset"), row.get("call_count")
        if (type(key) is not int or key <= 0 or key in result or type(start) is not int
                or start != offset or type(size) is not int or not 1 <= size <= count - offset):
            return {}
        offset += size
        result[key] = [item["task"] for item in reserve[start:offset]]
        if "owner_review_offset" in row:
            if owner is not None:
                return {}
            owner = row
    if "reserve_audit_calls" in hosted or "reserve_audit_offset" in hosted:
        # Запрос независимой проверки идёт после пакета и не является его решением.
        evidence = [hosted[k] for k in ("reserve_audit_confirmed", "reserve_audit_retry",
                                        "reserve_audit_deferred") if k in hosted]
        if (len(evidence) != 1 or type(evidence[0]) is not int or evidence[0] != 1
                or "reserve_audit_error" in hosted
                or owner is not None or not result or hosted.get("status") != "processed"
                or hosted.get("omitted") or hosted.get("not_started_count")
                or hosted.get("stop_reason") or "owner_review_calls" in hosted
                or any(k.startswith("owner_retry_") for k in hosted)
                or type(hosted.get("reserve_audit_calls")) is not int
                or hosted["reserve_audit_calls"] != 1
                or type(hosted.get("reserve_audit_offset")) is not int
                or hosted["reserve_audit_offset"] != offset or offset + 1 != count
                or count + MIN_CALLS_TO_START > MAX_CALLS
                or reserve[-1]["task"] != "audit_rejection"
                or any(row.get("settled_for_queue") is not True for row in hosted["materials"])):
            return {}
        offset += 1
    if "owner_retry_calls" in hosted or "owner_retry_offset" in hosted:
        # Отдельный старый черновик не входит в решения текущего пакета.
        # Проверяем его вызовы отдельно, не отдавая их бюджет следующему проходу.
        size = hosted.get("owner_retry_calls")
        prepared = hosted.get("owner_retry_prepared")
        blocked = hosted.get("owner_retry_blocked")
        tail = [item["task"] for item in reserve[offset:]]
        if (owner is not None or "owner_review_calls" in hosted or not result
                or hosted.get("status") != "processed" or hosted.get("omitted")
                or hosted.get("stop_reason") or hosted.get("not_started_count")
                or "owner_retry_error" in hosted
                or type(hosted.get("owner_retry_offset")) is not int
                or hosted["owner_retry_offset"] != offset
                or type(size) is not int or not 1 <= size <= MIN_CALLS_TO_START
                or offset + MIN_CALLS_TO_START > MAX_CALLS or size != len(tail)
                or type(prepared) is not int or type(blocked) is not int
                or (prepared, blocked) not in ((1, 0), (0, 1))
                or tail[0] != "independent_facts"
                or set(tail) - {"independent_facts", "independent_utility", "repair_draft"}
                or (prepared and tail[-1] != "independent_utility")
                or any(row.get("settled_for_queue") is not True for row in hosted["materials"])):
            return {}
        offset += size
    if owner is not None:
        size = hosted.get("owner_review_calls")
        extra = [item["task"] for item in reserve[offset:]]
        if (type(size) is not int or size < 1 or size != len(extra)
                or type(owner["owner_review_offset"]) is not int
                or owner["owner_review_offset"] != offset or hosted.get("omitted")
                or hosted.get("status") != "processed" or owner.get("status") != "human_review"
                or owner.get("settled_for_queue") is not True
                or owner.get("lifecycle_state") != "waiting"
                or result[owner["raw_item_id"]][-1] != "draft"
                or (owner.get("reason") == "package_requires_review"
                    and (not extra or extra[-1] != "independent_utility"))
                or (owner.get("reason"), owner.get("lifecycle_reason")) not in (
                    ("policy_requires_human_review", "waiting_for_owner_review_preparation"),
                    ("package_requires_review", "waiting_for_owner_approval"))
                or extra[0] != "independent_facts"
                or set(extra) - {"independent_facts", "independent_utility", "repair_draft"}):
            return {}
        result[owner["raw_item_id"]].extend(extra)
        offset += size
    return result if offset == count and len(result) <= MAX_PRIMARY_ITEMS else {}


def settled_reserve(report: dict[str, Any], calls: list[Any]) -> list[int] | None:
    """Только полный журнал GPT и подтверждённые решения текущего сбора."""
    run_id = report.get("run_id")
    hosted = report.get("hosted_gpt_fallback")
    if (type(run_id) is not int or run_id <= 0 or report.get("queue_only")
            or not isinstance(hosted, dict) or hosted.get("status") != "processed"
            or hosted.get("omitted") or hosted.get("stop_reason")
            or not isinstance(hosted.get("materials"), list)
            or not all(isinstance(row, dict) for row in hosted["materials"])):
        return None
    tasks = _reserve_tasks(hosted, calls)
    if (not tasks or hosted["model_calls"] >= MAX_CALLS
            or not all(_assigned_decision(row, tasks) for row in hosted["materials"])):
        return None
    return [run_id, hosted["model_calls"]]


def ranked_reserve_balance(
    report: dict[str, Any], calls: list[Any], target: list[int],
) -> list[int] | None:
    """Один 429 после сравнения, полностью завершённый резерв и второй пакет."""
    hosted = report.get("hosted_gpt_fallback")
    if (len(target) <= 6 or ranking_result(report) != "ranked"
            or target != ranked_quota_target(report)
            or len(report["processing_errors"]) != 1 or report.get("deferred_audit_ids")
            or not isinstance(hosted, dict) or hosted.get("status") != "processed"
            or hosted.get("omitted")
            or not _ranked_quota_verified(report, calls, hosted)
            or any(row.get("reason") == "draft_requires_russian_translation"
                   for row in hosted["materials"])
            or hosted["model_calls"] >= MAX_CALLS):
        return None
    return [target[0], hosted["model_calls"]]


def previous_reserve_calls(state: dict[str, Any]) -> int | None:
    series = state.get("queue_series")
    last = state.get("last_cycle")
    if (not isinstance(series, dict) or series.get("kind") not in ("recheck", "reserve")
            or series.get("done") != 0 or series.get("full") != state.get("last_editorial_at")
            or not isinstance(last, dict) or type(last.get("run_id")) is not int):
        return None
    if series["kind"] == "reserve":
        target = series.get("target")
        if (not valid_reserve_target(target) or not isinstance(target, list)
                or target[0] != last["run_id"] or len(target) <= 6
                or series.get("last") != series.get("full") or last.get("queue_only")):
            return None
    recorded = series.get("settled_reserve")
    hosted = last.get("hosted_gpt_fallback")
    if (not isinstance(recorded, list) or len(recorded) != 2
            or not all(type(i) is int and i > 0 for i in recorded)
            or recorded[0] != last["run_id"] or recorded[1] >= MAX_CALLS
            or not isinstance(hosted, dict) or hosted.get("status") != "processed"
            or type(hosted.get("model_calls")) is not int or hosted["model_calls"] != recorded[1]):
        return None
    return int(recorded[1])


def valid_reserve_target(target: object) -> bool:
    """Номер исходного цикла и только те номера, до которых резерв не дошёл."""
    return (isinstance(target, list) and 2 <= len(target) <= MAX_PRIMARY_ITEMS + 1
            and all(type(i) is int and 0 < i < 2**63 for i in target)
            and len(set(target[1:])) == len(target) - 1)


def _quota_group(report: dict[str, Any], primary: list[Any], offered: list[int],
                 decided: set[int]) -> set[int] | None:
    """Сверить точку остановки Gemini с журналом попытки и решениями резерва."""
    if (not 1 <= len(primary) <= 2 or any(
            not isinstance(call, dict) or call.get("provider") != "gemini" for call in primary)):
        return None
    failed = primary[-1]
    if failed.get("status") != "failed" or failed.get("error_phase") != "http_error_429":
        return None
    errors = report.get("processing_errors")
    if len(primary) == 1:
        if (failed.get("task") == "batch_preselect" and errors == []
                and gemini_preselection_phase(report) == "http_error_429"):
            return set(offered)
        return None
    order, batch = primary[0], report.get("batch_preselection")
    if (order.get("task") != "batch_preselect" or order.get("status") != "completed"
            or order.get("error_phase") or not isinstance(batch, dict)
            or batch.get("status") != "ranked" or failed.get("task") != "rank"
            or not isinstance(errors, list) or len(errors) != 1 or not isinstance(errors[0], dict)):
        return None
    error = errors[0]
    key, state = error.get("raw_item_id"), error.get("lifecycle_at_error")
    if (type(key) is not int or key not in decided or key in offered
            or error.get("error_type") != "GeminiWorkerError"
            or error.get("error_phase") != "http_error_429" or not isinstance(state, dict)
            or state.get("state") != "waiting" or state.get("reason") != "processing_error"
            or any(type(state.get(k)) is not int or state[k] != n for k, n in (
                ("attempts", 1), ("fallback_attempts", 0), ("audit_attempts", 0)))):
        return None
    return {*offered, key}


def ranked_quota_target(report: dict[str, Any]) -> list[int] | None:
    """При 429 берём нетронутые темы сравнения, включая исходный порядок после 5xx."""
    batch = report.get("batch_preselection")
    errors = report.get("processing_errors")
    processed = report.get("processed_raw_item_ids")
    offered = report.get("quota_fallback_ids", [])
    retries = report.get("lifecycle_fallback_ids", [])
    if (report.get("status") != "PRIMARY_PARTIAL" or report.get("queue_only")
            or report.get("scope_limited") or report.get("submissions_only")
            or report.get("outage_media_ids") or report.get("recheck_spare_ids")
            or (available_events(report) or 0) < LARGE_QUEUE
            or not isinstance(batch, dict)
            or not (batch.get("status") == "ranked" or _comparison_outage(batch))
            or not isinstance(errors, list) or not 1 <= len(errors) <= 5
            or not isinstance(processed, list) or not processed
            or len(errors) + len(processed) > MAX_PRIMARY_ITEMS):
        return None
    failed = []
    for index, error in enumerate(errors):
        phase = "http_error_429" if index == len(errors) - 1 else "http_error_5xx"
        if (not isinstance(error, dict) or error.get("error_type") != "GeminiWorkerError"
                or error.get("error_phase") != phase):
            return None
        failed.append(error.get("raw_item_id"))
    order, selected = batch.get("deferred_ids"), batch.get("selected_ids")
    extra, full = batch.get("media_extension_ids", []), batch.get("full_review_ids")
    if (not order or not selected or not full or not all(
            isinstance(ids, list) and all(type(i) is int and i > 0 for i in ids)
            and len(ids) == len(set(ids)) for ids in (
                order, selected, extra, full, processed + failed, offered, retries))):
        return None
    compared = order + selected + extra
    if (type(batch.get("submitted_count")) is not int
            or not len(compared) == len(set(compared)) == batch.get("submitted_count")
            or len(compared) > 30 or len(full) > MAX_PRIMARY_ITEMS
            or type(report.get("quota_deferred_count", 0)) is not int
            or type(report.get("quota_fallback_count", 0)) is not int
            or not set(selected + extra + processed + failed + offered) <= set(full)
            or not set(offered).isdisjoint(processed + failed)
            or report.get("quota_deferred_count", 0) != len(offered)
            or report.get("quota_fallback_count", 0) != len(offered)
            or not set(order).isdisjoint(full + retries)):
        return None
    target = [report.get("run_id"), *order[:MAX_PRIMARY_ITEMS]]
    return target if valid_reserve_target(target) else None


def _comparison_outage(batch: dict[str, Any]) -> bool:
    return (batch.get("status") == "fallback" and batch.get("error_stage") == "provider"
            and batch.get("error_type") == "GeminiWorkerError"
            and batch.get("error_phase") == "http_error_5xx" and "retry_reason" not in batch)


def verified_deferred_media(previous: dict[str, Any], *, paused: bool,
                            quota: bool = False) -> set[int]:
    """Сверить состав предыдущего сравнения, включая исходный список при 5xx."""
    batch = previous.get("batch_preselection")
    if (previous.get("status") != "PRIMARY_PARTIAL" or previous.get("queue_only")
            or previous.get("submissions_only") or previous.get("scope_limited")
            or type(previous.get("run_id")) is not int or previous["run_id"] <= 0
            or not isinstance(batch, dict) or not (
                batch.get("status") == "ranked" or paused and _comparison_outage(batch)
                or quota and gemini_preselection_phase(previous) == "http_error_429")):
        return set()
    return verified_unselected(batch)


def verified_unselected(batch: dict[str, Any]) -> set[int]:
    """Нетронутая часть сравнения, без пересечений с полным разбором."""
    return _checked_unselected(batch) or set()


def _checked_unselected(batch: dict[str, Any]) -> set[int] | None:
    """Пустой остаток допустим, повреждённый список отличаем от пустого."""
    selected, deferred = batch.get("selected_ids"), batch.get("deferred_ids")
    full, extra = batch.get("full_review_ids"), batch.get("media_extension_ids", [])
    if not all(isinstance(ids, list) and all(type(i) is int and i > 0 for i in ids)
               for ids in (selected, deferred, full, extra)):
        return None
    assert isinstance(selected, list) and isinstance(deferred, list) and isinstance(full, list)
    compared = selected + deferred + extra
    if (not selected or not 0 < len(full) == len(set(full)) <= MAX_PRIMARY_ITEMS
            or not set(selected + extra) <= set(full) or set(full).intersection(deferred)
            or type(batch.get("submitted_count")) is not int
            or not len(compared) == len(set(compared)) == batch["submitted_count"] <= 30):
        return None
    return set(deferred)


def _comparison_group(report: dict[str, Any], batch: dict[str, Any]) -> set[int]:
    """№23177. Вся короткая группа передана резерву без первичного разбора."""
    selected, deferred = batch.get("selected_ids"), batch.get("deferred_ids")
    offered = report.get("lifecycle_fallback_ids")
    if (not _comparison_outage(batch) or batch.get("retry_block") != "server_delay"
            or batch.get("full_review_ids") != [] or batch.get("protected_ids")
            or batch.get("media_extension_ids") or report.get("processing_errors") != []
            or report.get("processed_raw_item_ids") != []
            or type(batch.get("submitted_count")) is not int
            or batch["submitted_count"] != MAX_PRIMARY_ITEMS
            or type(report.get("comparison_fallback_count")) is not int
            or report["comparison_fallback_count"] != MAX_PRIMARY_ITEMS
            or not isinstance(selected, list) or not isinstance(deferred, list)
            or not isinstance(offered, list) or len(offered) != MAX_PRIMARY_ITEMS
            or not all(type(i) is int and i > 0 for i in selected + deferred + offered)):
        return set()
    items = selected + deferred
    if (len(items) != MAX_PRIMARY_ITEMS or len(set(items)) != len(items)
            or set(items) != set(offered)):
        return set()
    return set(items)


def recheck_spares(report: dict[str, Any]) -> list[int] | None:
    """Текущая десятка завершена. Повторы, пропуски и пересечения запрещены."""
    spare = report.get("recheck_spare_ids")
    source, origin = report.get("recheck_source_id"), report.get("run_id")
    errors, done = report.get("processing_errors"), report.get("processed_raw_item_ids")
    batch, attempts = report.get("batch_preselection"), report.get("first_attempts")
    if (type(origin) is not int or not isinstance(spare, list)
            or not valid_reserve_target([origin, *spare])
            or type(source) is not int or not 0 < source < origin
            or report.get("queue_only") is not True or report.get("queue_first") is not True
            or report.get("scope_limited") is not True or report.get("submissions_only")
            or report.get("status") != "PRIMARY_PARTIAL" or report.get("extension_stop")
            or any(report.get(k) for k in ("quota_deferred_count", "quota_fallback_ids",
                "deferred_audit_ids", "scheduled_audit_retry_ids", "flight_review_ids"))
            or (available_events(report) or 0) < LARGE_QUEUE
            or not isinstance(batch, dict) or not isinstance(attempts, dict)
            or type(attempts.get("started")) is not int):
        return None
    if report.get("queue_recovery_paused"):
        group = _comparison_group(report, batch)
        # В этом режиме остаток посчитан до работы GPT и включает первую десятку.
        if (report["queue_recovery_paused"] is not True or attempts["started"] != 0
                or not group or not group.isdisjoint(spare)
                or (available_events(report) or 0) < LARGE_QUEUE + len(group)):
            return None
        return [origin, *spare]
    if (report.get("lifecycle_fallback_ids") or batch.get("status") != "ranked"
            or attempts["started"] != MAX_PRIMARY_ITEMS
            or not isinstance(errors, list) or not 2 <= len(errors) <= 5
            or not isinstance(done, list)):
        return None
    failed = [e.get("raw_item_id") for e in errors if isinstance(e, dict)
              and e.get("error_type") == "GeminiWorkerError" and e.get("scope") == "gemini_5xx"
              and e.get("error_phase") == "http_error_5xx"]
    full = batch.get("full_review_ids")
    if (len(failed) != len(errors) or not isinstance(full, list)
            or not all(type(i) is int and i > 0 for i in full + done + failed)
            or not len(full) == len(done + failed) == len(set(full)) == MAX_PRIMARY_ITEMS
            or set(done + failed) != set(full) or not set(full).isdisjoint(spare)):
        return None
    return [origin, *spare]


def verified_recheck_spares(report: dict[str, Any], calls: list[Any]) -> list[int] | None:
    """После нескольких 5xx на оценке нужен полный, непрерывный журнал решений GPT."""
    target = recheck_spares(report)
    hosted = report.get("hosted_gpt_fallback")
    if not target or not isinstance(hosted, dict) or not 1 < len(calls) < 200:
        return None
    rows = hosted.get("materials")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return None
    tasks = _reserve_tasks(hosted, calls)
    if report.get("queue_recovery_paused"):
        if (not _complete_reserve(hosted, tasks)
                or set(tasks) != set(report["lifecycle_fallback_ids"])
                or len(calls) != hosted["model_calls"] + 1 or not isinstance(calls[0], dict)
                or calls[0].get("provider") != "gemini" or calls[0].get("task") != "batch_preselect"
                or calls[0].get("status") != "failed"
                or calls[0].get("error_phase") != "http_error_5xx"):
            return None
        return target if all(
            _assigned_decision(row, tasks, allow_rank_retry=True) or _claim_blocked(row, tasks)
            or (_evidence_held(row, tasks) and set(tasks[row["raw_item_id"]]) == {"rank"})
            for row in rows
        ) else None
    errors = report["processing_errors"]
    if (not _complete_reserve(hosted, tasks)
            or set(tasks) != {e["raw_item_id"] for e in errors}):
        return None
    # №23157. Отказ из-за неподтверждённой цитаты завершает только свою
    # тему. Требуем все три вызова именно для неё и окончательную блокировку.
    if not all(_assigned_decision(row, tasks, allow_rank_retry=True)
               or (row.get("status") == row.get("lifecycle_state") == "blocked"
                   and row.get("lifecycle_reason") == "fallback_editorial_rejection"
                   and row.get("reason") == "ungrounded_citation"
                   and tasks[row["raw_item_id"]] == ["rank", "claims", "claims"])
               for row in rows):
        return None
    primary = calls[:-hosted["model_calls"]]
    if (not primary or not all(isinstance(c, dict) and c.get("provider") == "gemini"
                               for c in primary) or primary[0].get("task") != "batch_preselect"
            or primary[0].get("status") != "completed" or primary[0].get("error_phase")
            or not MAX_PRIMARY_ITEMS <= sum(c.get("task") == "rank" for c in primary)
            <= 2 * MAX_PRIMARY_ITEMS
            or any(c.get("task") not in ("rank", "claims", "verify", "draft", "repair_draft",
                                         "independent_facts", "independent_utility")
                   for c in primary[1:])):
        return None
    failed = [c for c in primary if c.get("status") != "completed" or c.get("error_phase")]
    # Этап сбоя не определяет готовность следующей группы. Типы операций
    # ограничены выше, все сбойные номера уже сверены с решениями резерва.
    return target if len(failed) == len(errors) and all(
        c.get("status") == "failed"
        and c.get("error_phase") == "http_error_5xx" for c in failed
    ) else None


def outage_media_target(report: dict[str, Any]) -> list[int] | None:
    """Только отдельная группа, не вошедшая в разбор остановленного прохода."""
    ids = report.get("outage_media_ids")
    errors = report.get("processing_errors")
    attempts = report.get("first_attempts")
    batch = report.get("batch_preselection")
    if (not isinstance(ids, list) or not valid_reserve_target([report.get("run_id"), *ids])
            or report.get("status") != "PRIMARY_PARTIAL" or report.get("queue_only")
            or report.get("scope_limited") or report.get("submissions_only")
            or (available_events(report) or 0) < LARGE_QUEUE or report.get("quota_deferred_count")
            or report.get("quota_fallback_ids") or report.get("extension_stop") != "errors"
            or not isinstance(errors, list) or len(errors) != 5
            or not isinstance(attempts, dict) or type(attempts.get("started")) is not int
            or not 0 < attempts["started"] <= MAX_PRIMARY_ITEMS or not isinstance(batch, dict)
            or ranking_result(report) not in ("ranked", "http_error_5xx")):
        return None
    failed = []
    for error in errors:
        if (not isinstance(error, dict) or error.get("error_type") != "GeminiWorkerError"
                or error.get("scope") != "gemini_5xx"
                or error.get("error_phase") != "http_error_5xx"):
            return None
        failed.append(error.get("raw_item_id"))
    full, deferred = batch.get("full_review_ids"), batch.get("deferred_ids")
    selected, extra = batch.get("selected_ids"), batch.get("media_extension_ids", [])
    processed = report.get("processed_raw_item_ids")
    other = [report.get(name, []) for name in (
        "lifecycle_fallback_ids", "flight_review_ids", "error_media_tail_ids",
        "deferred_audit_ids")]
    if (not full or not deferred or not selected or not isinstance(processed, list)
            or not all(isinstance(group, list) and all(type(i) is int and i > 0 for i in group)
                       and len(group) == len(set(group))
                       for group in (full, deferred, selected, extra, processed, failed, *other))):
        return None
    compared = deferred + selected + extra
    if (type(batch.get("submitted_count")) is not int
            or not len(compared) == len(set(compared)) == batch["submitted_count"] <= 30
            or len(full) > MAX_PRIMARY_ITEMS or not set(failed + processed) <= set(full)
            or not set(failed).isdisjoint(processed) or not set(ids) <= set(deferred)
            or not set(ids).isdisjoint(full) or any(set(ids).intersection(g) for g in other)):
        return None
    return [report["run_id"], *ids]


def verified_outage_target(report: dict[str, Any], calls: list[Any]) -> list[int] | None:
    """Не возобновлять старые задания. Проверить доступность резерва и журнал."""
    target = outage_media_target(report)
    hosted = report.get("hosted_gpt_fallback")
    if not target or not isinstance(hosted, dict) or not 1 < len(calls) < 200:
        return None
    rows, omitted = hosted.get("materials"), hosted.get("omitted", {})
    if (not isinstance(rows, list) or not isinstance(omitted, dict)
            or any(not isinstance(row, dict) or row.get("status") not in (
                "ready", "human_review", "blocked", "skipped")
                or row.get("lifecycle_state") not in ("ready", "waiting", "blocked")
                for row in rows)):
        return None
    tasks = _reserve_tasks(hosted, calls)
    if (not tasks or not set(target[1:]).isdisjoint(tasks)
            or any(str(i) in omitted for i in target[1:])
            or any(v not in ("not_pending", "reserve_stopped") for v in omitted.values())):
        return None
    # При сопоставлении не требуется повторно трактовать решение по старой теме.
    expected = {e["raw_item_id"] for e in report["processing_errors"]}
    expected.update(report.get("lifecycle_fallback_ids", []))
    expected.update(report.get("flight_review_ids", []))
    decided = {str(i) for i in tasks}
    if not decided.isdisjoint(omitted) or not {str(i) for i in expected} <= decided.union(omitted):
        return None
    stopped = sum(reason == "reserve_stopped" for reason in omitted.values())
    count = len(tasks) + stopped
    if (count > MAX_PRIMARY_ITEMS or type(hosted.get("not_started_count", 0)) is not int
            or hosted.get("packet_sizes") != [
            min(5, count - i) for i in range(0, count, 5)]
            or hosted.get("not_started_count", 0) != stopped):
        return None
    if stopped:
        if (hosted["status"] != "budget_or_provider_unavailable"
                or hosted.get("stop_reason") != "call_budget"
                or hosted["model_calls"] + MIN_CALLS_TO_START <= MAX_CALLS):
            return None
    elif hosted["status"] != "processed" or hosted.get("stop_reason"):
        return None
    primary = calls[:-hosted["model_calls"]]
    return target if _outage_trace(report, primary) else None


def _outage_trace(report: dict[str, Any], primary: list[Any]) -> bool:
    """Сверить отдельно сравнение, обработку материалов и перепроверки отказов."""
    if (not primary or any(not isinstance(c, dict) or c.get("provider") != "gemini"
                           or not c.get("task") for c in primary)
            or primary[0]["task"] != "batch_preselect"
            or sum(c["task"] == "batch_preselect" for c in primary) != 1
            or (primary[0].get("status") == "failed") != (
                ranking_result(report) == "http_error_5xx")):
        return False
    failed = [c for c in primary if c.get("status") != "completed" or c.get("error_phase")]
    audits = report.get("deferred_audit_ids", [])
    return (isinstance(audits, list)
            and all(c.get("status") == "failed" and c.get("error_phase") == "http_error_5xx"
                    for c in failed)
            and sum(c["task"] not in ("batch_preselect", "audit_rejection") for c in failed)
            == len(report["processing_errors"])
            and sum(c["task"] == "audit_rejection" for c in failed) == len(audits))


def _closed_prepare_error(row: dict[str, Any]) -> bool:
    return (row.get("status") == "failed" and row.get("error_type") == "OpenAIReserveError"
            and row.get("failure_step") == "prepare" and row.get("lifecycle_state") == "blocked"
            and row.get("lifecycle_reason") == "fallback_attempt_failed")


def _verified_partial_packet(hosted: dict[str, Any], calls: list[Any],
                             failed: set[int]) -> bool:
    """Один закрытый сбой подготовки внутри обработанного пакета, включая последнюю тему."""
    rows = hosted["materials"]
    count = hosted["model_calls"]
    errors = [r for r in rows if r.get("status") == "failed"]
    if (len(errors) != 1 or len(rows) < 2 or not _closed_prepare_error(errors[0])
            or errors[0]["raw_item_id"] not in failed or hosted.get("stop_reason")
            or hosted.get("omitted") or hosted.get("not_started_count")):
        return False
    # При исключении адаптер не записывает смещения. Единственный пропуск
    # однозначно ограничен обеими соседними группами и общим числом вызовов.
    index = rows.index(errors[0])
    recorded = [r for r in rows if r is not errors[0]]
    if not all(type(r.get("call_count")) is int and type(r.get("call_offset")) is int
               for r in recorded):
        return False
    start = sum(r["call_count"] for r in rows[:index])
    end = count - sum(r["call_count"] for r in rows[index+1:])
    if (not 0 <= start < end <= count
            or "call_count" in errors[0] or "call_offset" in errors[0]):
        return False
    reserve = calls[-count:]
    gap = reserve[start:end]
    if (any(not isinstance(c, dict) or c.get("provider") != "openai" or c.get("error_phase")
            or c.get("task") not in ("rank", "claims", "verify", "draft", "repair_draft",
                                     "independent_facts", "independent_utility") for c in gap)
            or gap[0]["task"] != "rank" or gap[-1].get("status") != "failed"
            or any(c.get("status") != "completed" for c in gap[:-1])):
        return False
    # Только для сверки остальных решений. Расход и квитанции остаются неизменными.
    settled = rows[:index] + [
        {**r, "call_offset": r["call_offset"] - (end - start)} for r in rows[index+1:]]
    tasks = _reserve_tasks({**hosted, "materials": settled, "model_calls": count - (end - start)},
                           [*calls[:-count], *reserve[:start], *reserve[end:]])
    if not tasks:
        return False
    for row in settled:
        sequence = tasks[row["raw_item_id"]]
        held = (row.get("status") == "human_review" and row.get("lifecycle_state") == "blocked"
                and row.get("reason") == row.get("lifecycle_reason") == "draft_coverage_unsupported"
                and sequence[:1] == ["rank"] and {"claims", "verify", "draft",
                     "independent_facts", "independent_utility"} <= set(sequence))
        if not (held or _assigned_decision(row, tasks, allow_rank_retry=True)
                or _translation_held(row, tasks) or _claim_blocked(row, tasks)):
            return False
    return True


def probe_after_provider_outage(
    report: dict[str, Any], calls: list[Any], quota: dict[str, Any] | None,
) -> bool:
    """Только свежее сравнение после сбоя Gemini и отказа первого запроса GPT."""
    hosted = report.get("hosted_gpt_fallback")
    errors = report.get("processing_errors")
    if (not isinstance(hosted, dict) or hosted.get("materials") != []
            or hosted.get("status") not in ("provider_quota_exceeded", "provider_unavailable",
                                            "budget_or_provider_unavailable")
            or type(hosted.get("model_calls")) is not int or hosted["model_calls"] not in (0, 1)
            or hosted.get("stop_reason") not in (None, "provider_unavailable")
            or (hosted.get("status") == "budget_or_provider_unavailable"
                and hosted.get("stop_reason") != "provider_unavailable")
            or hosted.get("decisions")
            or not isinstance(errors, list) or len(errors) > MAX_PRIMARY_ITEMS
            or not 0 < len(calls) < 200 or not all(isinstance(c, dict) for c in calls)
            or (available_events(report) or 0) < LARGE_QUEUE
            or report.get("flight_review_ids") or report.get("scheduled_audit_retry_ids")
            or not verified_deferred_media(report, paused=True, quota=True)):
        return False
    primary = calls
    if hosted["model_calls"]:
        if (calls[-1].get("provider") != "openai" or calls[-1].get("status") != "failed"
                or calls[-1].get("task") != "rank"):
            return False
        primary = calls[:-1]
    if (not primary or any(c.get("provider") != "gemini" or not c.get("task") for c in primary)
            or primary[0]["task"] != "batch_preselect"
            or sum(c["task"] == "batch_preselect" for c in primary) != 1):
        return False
    batch = report["batch_preselection"]
    failed = [c for c in primary if c.get("status") != "completed" or c.get("error_phase")]
    if not failed or any(c.get("status") != "failed" for c in failed):
        return False
    if quota is not None:
        # Сравнение в пробе начнётся не раньше чем через десять минут.
        return (len(failed) == 1 and _short_quota(quota)
                and failed[0].get("error_phase") == "http_error_429"
                and not report.get("deferred_audit_ids")
                and ((not errors and len(primary) == 1
                      and gemini_preselection_phase(report) == "http_error_429")
                     or (len(errors) == 1 and isinstance(errors[0], dict)
                         and errors[0].get("error_type") == "GeminiWorkerError"
                         and errors[0].get("error_phase") == "http_error_429"
                         and errors[0].get("raw_item_id") in batch["full_review_ids"]
                         and batch.get("status") == "ranked")))
    if (report.get("quota_deferred_count") or report.get("quota_fallback_ids")
            or (not errors and not _comparison_outage(batch))):
        return False
    ids = set()
    for error in errors:
        if (not isinstance(error, dict) or error.get("scope") != "gemini_5xx"
                or error.get("error_type") != "GeminiWorkerError"
                or error.get("error_phase") != "http_error_5xx"
                or type(error.get("raw_item_id")) is not int
                or error["raw_item_id"] not in batch["full_review_ids"]):
            return False
        ids.add(error["raw_item_id"])
    return len(ids) == len(errors) and _outage_trace(report, primary)


def primary_probe_after_stop(report: dict[str, Any], calls: list[Any], *,
                             settled_only: bool = False) -> bool:
    """Проверить только новые темы через Gemini, без повторов GPT."""
    hosted = report.get("hosted_gpt_fallback")
    deferred = verified_deferred_media(report, paused=True)
    if (not deferred or not isinstance(hosted, dict) or not 1 < len(calls) < 200
            or hosted.get("status") not in ("budget_or_provider_unavailable", "processed")
            or (available_events(report) or 0) < LARGE_QUEUE or report.get("quota_deferred_count")
            or report.get("quota_fallback_ids") or report.get("flight_review_ids")
            or report.get("scheduled_audit_retry_ids")):
        return False
    count, rows = hosted.get("model_calls"), hosted.get("materials")
    done, errors = report.get("processed_raw_item_ids"), report.get("processing_errors")
    pending = report.get("lifecycle_fallback_ids", [])
    if (type(count) is not int or not 1 <= count <= MAX_CALLS or count >= len(calls)
            or not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows)
            or not isinstance(errors, list) or not 1 <= len(errors) <= 5
            or not all(isinstance(e, dict) for e in errors)
            or not isinstance(done, list) or not done or not isinstance(pending, list)
            or not made_progress(report, calls[1:-count])):
        return False
    outages = [e for e in errors if e.get("scope") == "gemini_5xx"
               and e.get("error_type") == "GeminiWorkerError"
               and e.get("error_phase") == "http_error_5xx"]
    # Ошибка разбора формата относится к ответу на завершённый запрос.
    # Её материал остаётся в полном списке для сверки с решениями резерва.
    formats = [e for e in errors if settled_only and e.get("scope") == "material_format"
               and e.get("error_type") == "StructuredOutputError" and not e.get("error_phase")]
    if (not outages or len(formats) > 1 or len(outages) + len(formats) != len(errors)
            or not _outage_trace({**report, "processing_errors": outages}, calls[:-count])):
        return False
    audits = report.get("deferred_audit_ids", [])
    failed = [e.get("raw_item_id") for e in errors]
    claimed = [r.get("raw_item_id") for r in rows]
    if not all(all(type(key) is int and key > 0 for key in group)
               and len(group) == len(set(group))
               for group in (claimed, done + failed, pending, audits)):
        return False
    offered = set(failed + pending)
    stopped = offered.difference(claimed)
    # №24191. Закрытая до резерва тема не требует решения GPT.
    # Для единственного пропуска сверяем состояние в момент ошибки, обе
    # первичные попытки и попытку резерва. Остальные решения проверяем ниже.
    closed_id = None
    # №24219. Отдельная перепроверка из уже обработанной части того же
    # списка допустима только с подтверждённым решением в данном пакете.
    if (settled_only and len(stopped) == 1 and stopped <= set(failed)
            and set(pending) <= set(done) and not audits and not formats
            and set(claimed) < offered and ranking_result(report) == "ranked"):
        key, = stopped
        before = next(e for e in errors if e["raw_item_id"] == key).get("lifecycle_at_error")
        if (isinstance(before, dict) and before.get("state") == "blocked"
                and before.get("reason") == "attempt_budget_exhausted"
                and all(type(before.get(k)) is int and before[k] == n for k, n in (
                    ("attempts", 2), ("fallback_attempts", 1), ("audit_attempts", 0)))):
            closed_id = key
    # №24114. До формирования пакета у одной темы закончился срок резерва.
    # Она уже проходила первичную обработку и не должна попасть в пробу.
    if (not settled_only and len(stopped) == 1 and not pending and not audits
            and not formats and ranking_result(report) == "ranked"
            and report["first_attempts"]["started"] == len(done + failed)
            and set(done + failed) == set(report["batch_preselection"]["full_review_ids"])
            and set(claimed) < set(failed) and len(deferred) >= LARGE_QUEUE):
        key, = stopped
        error = next(e for e in errors if e["raw_item_id"] == key)
        before = error.get("lifecycle_at_error")
        tasks = _reserve_tasks(hosted, calls)
        if (isinstance(before, dict) and before.get("state") == "waiting"
                and before.get("reason") == "processing_error"
                and all(type(before.get(k)) is int and before[k] == n for k, n in (
                    ("attempts", 1), ("fallback_attempts", 0), ("audit_attempts", 0)))
                and _complete_reserve(hosted, tasks, omitted_deadline=key)
                and all(type(n) is int for n in hosted["packet_sizes"])
                and all(_assigned_decision(r, tasks) or (
                    r.get("status") == r.get("lifecycle_state") == "ready"
                    and r.get("lifecycle_reason") == "reviewed_ready"
                    and {"rank", "independent_facts", "independent_utility"}
                    <= set(tasks[r["raw_item_id"]])) for r in rows)):
            return True
    packet_total = len(claimed) if closed_id is not None else len(offered)
    if (not set(done + failed) <= set(report["batch_preselection"]["full_review_ids"])
            or not set(audits) <= set(done).intersection(pending)
            or not offered.isdisjoint(deferred) or not set(claimed) <= offered
            or not len(stopped) < len(offered) <= MAX_PRIMARY_ITEMS
            or not isinstance(hosted.get("packet_sizes"), list)
            or not all(type(size) is int for size in hosted["packet_sizes"])
            or hosted.get("packet_sizes") != [
                min(5, packet_total - i) for i in range(0, packet_total, 5)]):
        return False
    if settled_only:
        # №23929 и №23965. Отдельное решение о расписании не меняет итог
        # редакционной проверки и не даёт права повторно брать эти карточки.
        full = report["batch_preselection"]["full_review_ids"]
        tasks = _reserve_tasks(hosted, calls)
        return ((not stopped or closed_id is not None) and set(done + failed) == set(full)
                and (closed_id is not None or set(pending).difference(failed) == set(audits))
                and len(deferred) >= LARGE_QUEUE
                and (ranking_result(report) == "ranked"
                     or (not formats and ranking_result(report) == "http_error_5xx"))
                and (available_events(report) or 0) >= 2 * LARGE_QUEUE
                and _complete_reserve(hosted, tasks, closed=closed_id)
                and all(row.get("settled_for_queue") is True
                        and row.get("status") in ("skipped", "blocked", "human_review")
                        and (row.get("lifecycle_state") == "blocked"
                             or reserve_audit_scheduled(row)
                             or (row["status"] == "human_review"
                                 and row.get("lifecycle_state") == "waiting"))
                        and tasks[row["raw_item_id"]][0] == "rank"
                        for row in rows))
    if hosted["status"] == "processed":
        full = report["batch_preselection"]["full_review_ids"]
        return (not stopped and set(done + failed) == set(full)
                and _verified_partial_packet(hosted, calls, set(failed)))
    if (not stopped or type(hosted.get("not_started_count")) is not int
            or hosted["not_started_count"] != len(stopped)
            or hosted.get("omitted") != {str(key): "reserve_stopped" for key in stopped}):
        return False
    if hosted.get("stop_reason") == "provider_unavailable":
        # У последней ошибки нет смещений вызовов. Её попытка должна быть закрыта
        # до доставки, а все предшествующие решения проверяем обычным способом.
        last, rows = rows[-1], rows[:-1]
        if not _closed_prepare_error(last):
            return False
        if not all(type(r.get("call_count")) is int for r in rows):
            return False
        completed = sum(r["call_count"] for r in rows)
        if not 0 <= completed < count:
            return False
        tail = calls[completed - count:]
        if (not all(isinstance(c, dict) and c.get("provider") == "openai"
                    and isinstance(c.get("task"), str) and c.get("task")
                    and not c.get("error_phase") for c in tail)
                or tail[0]["task"] != "rank" or tail[-1].get("status") != "failed"
                or any(c.get("status") != "completed" for c in tail[:-1])):
            return False
        if not rows:
            return True
        hosted = {**hosted, "materials": rows, "model_calls": completed}
        calls = calls[:-len(tail)]
    elif hosted.get("stop_reason") != "call_budget" or count + MIN_CALLS_TO_START <= MAX_CALLS:
        return False
    tasks = _reserve_tasks(hosted, calls)
    return bool(tasks) and all(_assigned_decision(r, tasks) for r in rows)


def _reviewed_hold(row: dict[str, Any], sequence: list[str]) -> bool:
    """Учет завершённой работы GPT только для запуска других тем после 429."""
    if (row.get("status") != "human_review" or row.get("lifecycle_state") != "waiting"
            or sequence[:4] != ["rank", "claims", "verify", "draft"]):
        return False
    if row.get("reason") == "package_requires_review":
        # Пакет может быть проверен в рамках одной темы, без отдельного
        # owner_review_offset. Он остаётся на согласовании у владельца.
        if (row.get("lifecycle_reason") != "waiting_for_owner_approval"
                or row.get("settled_for_queue") is not True or row.get("failure_step")
                or row.get("retry_released") or "owner_review_offset" in row
                or row.get("call_count") != len(sequence)
                or sequence[-2:] != ["independent_facts", "independent_utility"]):
            return False
    elif (row.get("reason") != "event_place_requires_verification"
          or row.get("lifecycle_reason") != row["reason"]):
        return False
    # Обе проверки должны относиться к последней редакции текста.
    reviews: set[str] = set()
    for task in sequence[4:]:
        if task == "repair_draft":
            reviews.clear()
        elif task in ("independent_facts", "independent_utility"):
            reviews.add(task)
        else:
            return False
    return reviews == {"independent_facts", "independent_utility"}


def _claims_quota_resolved(primary: list[Any], errors: list[Any],
                           rows: list[Any], tasks: dict[int, list[str]]) -> bool:
    """429 при извлечении фактов после успешной оценки. GPT закончил тот же черновик."""
    if (not errors or len(primary) < 3 or primary[-1].get("task") != "claims"
            or primary[-1].get("error_phase") != "http_error_429"
            or primary[-2].get("task") != "rank"
            or primary[-2].get("status") != "completed" or primary[-2].get("error_phase")):
        return False
    # В начале серии допустимы только предыдущие 5xx оценки. Все их номера,
    # решения и порядок ошибок также сверяются в _ranked_quota_verified.
    earlier = [c for c in primary[:-2] if c.get("status") != "completed" or c.get("error_phase")]
    if (len(earlier) != len(errors) - 1 or any(
            c.get("task") != "rank" or c.get("status") != "failed"
            or c.get("error_phase") != "http_error_5xx" for c in earlier)):
        return False
    key = errors[-1]["raw_item_id"]
    if tasks.get(key) != ["rank", "claims", "verify", "draft"]:
        return False
    return any(row["raw_item_id"] == key and row.get("status") == "human_review"
               and row.get("reason") == "policy_requires_human_review"
               and _assigned_decision(row, tasks) for row in rows)


def _ranked_quota_verified(report: dict[str, Any], calls: list[Any],
                           hosted: dict[str, Any]) -> bool:
    """Сверить ответы резерва и остаток без захвата после отказа Gemini."""
    rows = hosted.get("materials")
    if (not isinstance(rows, list) or not rows or len(calls) >= 200
            or not all(isinstance(row, dict) for row in rows)):
        return False
    tasks = _reserve_tasks(hosted, calls)
    if not tasks:
        return False
    for row in rows:
        sequence = tasks[row["raw_item_id"]]
        ready = (row.get("status") == row.get("lifecycle_state") == "ready"
                 and row.get("lifecycle_reason") == "reviewed_ready"
                 and {"independent_facts", "independent_utility"} <= set(sequence))
        closed = (row.get("status") in ("human_review", "blocked", "skipped")
                  and row.get("lifecycle_state") == "blocked")
        # Удержанный перевод остаётся на проверке. Подтверждённая работа по
        # нему разрешает только разбор нетронутых тем в отдельном проходе.
        if sequence[:1] != ["rank"] or not (
                ready or closed or _assigned_decision(row, tasks)
                or _reviewed_hold(row, sequence) or _translation_held(row, tasks)):
            return False
    errors = report["processing_errors"]
    pending = {error["raw_item_id"] for error in errors}
    pending.update(report.get("quota_fallback_ids", []))
    pending.update(report.get("lifecycle_fallback_ids", []))
    # При обработке повтора его номер может уже быть среди первичных решений.
    pending.update(tasks.keys() & set(report["processed_raw_item_ids"]))
    # №24574. Ещё до 429 одна повторная попытка Gemini могла исчерпать
    # срок. Это не вызов GPT. Исключаем её только по совпадению снимка
    # ошибки и единственного пропуска в полностью обработанном пакете.
    expired = False
    if (hosted.get("omitted") and report["batch_preselection"].get("status") == "ranked"
            and not any(report.get(k) for k in (
                "lifecycle_fallback_ids", "flight_review_ids", "deferred_audit_ids",
                "scheduled_audit_retry_ids"))):
        for error in errors[:-1]:
            if (error["error_phase"] == "http_error_5xx" and _expired_retry(error, hosted, tasks)
                    and error["lifecycle_at_error"].get("audit_attempts") == 0
                    and type(error["lifecycle_at_error"]["audit_attempts"]) is int
                    and pending == tasks.keys() | {error["raw_item_id"]}):
                pending.remove(error["raw_item_id"])
                expired = True
                break
    # №24015. При сборке пакета GPT уже не мог начать часть материалов.
    # Сверяем ВСЕ пропуски и все вызовы до перехода к другим, нетронутым темам.
    deadline_only = (not expired and hosted.get("status") == "processed"
                     and bool(hosted.get("omitted")))
    if deadline_only:
        missing = pending - tasks.keys()
        if (not missing or len(errors) != 1 or report.get("lifecycle_fallback_ids")
                or report.get("flight_review_ids") or report.get("deferred_audit_ids")
                or report["batch_preselection"].get("status") != "ranked"
                or len(pending) > MAX_PRIMARY_ITEMS
                or hosted["omitted"] != {str(i): "deadline" for i in missing}
                or hosted.get("stop_reason") or hosted.get("not_started_count")):
            return False
        # Размеры пакетов записаны до обращения к модели. Пропуск непосредственно
        # перед вызовом входит в размер, пропуск при сборке не входит.
        packets = hosted.get("packet_sizes")
        if (not isinstance(packets, list) or not 1 <= len(packets) <= 2
                or not all(type(n) is int and 1 <= n <= 5 for n in packets)):
            return False
        if not len(tasks) <= sum(packets) <= len(pending):
            return False
        packet_total = sum(packets)
        pending.difference_update(missing)
    else:
        packet_total = len(pending)
    sizes = [min(5, packet_total - start) for start in range(0, packet_total, 5)]
    if (not tasks.keys() <= pending or hosted.get("packet_sizes") != sizes
            or not all(type(size) is int for size in hosted["packet_sizes"])):
        return False
    pending.difference_update(tasks)
    if pending:
        if (hosted.get("status") != "budget_or_provider_unavailable"
                or hosted.get("stop_reason") != "call_budget"
                or hosted["model_calls"] + MIN_CALLS_TO_START <= MAX_CALLS
                or type(hosted.get("not_started_count")) is not int
                or hosted["not_started_count"] != len(pending)
                or hosted.get("omitted") != {str(i): "reserve_stopped" for i in pending}):
            return False
    elif (hosted.get("status") != "processed"
          or (hosted.get("omitted") and not (deadline_only or expired))
          or hosted.get("stop_reason") or hosted.get("not_started_count")):
        return False
    primary = calls[:-hosted["model_calls"]]
    comparison_failed = _comparison_outage(report["batch_preselection"])
    if (not primary or not all(isinstance(c, dict) and c.get("provider") == "gemini"
                               for c in primary)
            or primary[0].get("task") != "batch_preselect"
            or primary[0].get("status") != ("failed" if comparison_failed else "completed")
            or sum(c.get("task") == "batch_preselect" for c in primary) != 1
            or primary[-1].get("status") != "failed"):
        return False
    # №23650. Первичная оценка продолжалась после сбоя сравнения. Проверяем
    # журнал отдельно и не приписываем вызов сравнения ни одной карточке.
    if comparison_failed:
        if (primary[0].get("error_phase") != "http_error_5xx" or len(primary) < 3
                or not made_progress(report, primary[1:])):
            return False
        primary = primary[1:]
    if (primary[-1].get("task") != "rank"
            and not _claims_quota_resolved(primary, errors, rows, tasks)):
        return False
    failed = [c for c in primary if c.get("status") != "completed" or c.get("error_phase")]
    if any(c.get("status") != "failed" or not c.get("task") for c in failed):
        return False
    # Сбой перепроверки отказа регистрируется отдельно от ошибок обработки.
    # В pending остались только точные номера без захвата при исчерпании лимита.
    audits = [c for c in failed if c["task"] == "audit_rejection"]
    if audits or report.get("deferred_audit_ids"):
        if (not audits or any(c.get("error_phase") != "http_error_5xx" for c in audits)
                or not _confirmed_audits(report, rows, len(audits), tasks, pending)):
            return False
    phases = [c.get("error_phase") for c in failed if c["task"] != "audit_rejection"]
    return phases == [e["error_phase"] for e in errors]


def quota_spare_target(report: dict[str, Any]) -> list[int] | None:
    """Повторно проверяем исходное сравнение и непересечение при чтении из БД."""
    ids = report.get("quota_spare_ids")
    offered = report.get("quota_fallback_ids")
    batch = report.get("batch_preselection")
    if (not isinstance(ids, list) or not valid_reserve_target([report.get("run_id"), *ids])
            or not isinstance(batch, dict) or "retry_reason" in batch
            or gemini_preselection_phase(report) != "http_error_429"
            or type(batch.get("quota_screened")) is not int
            or not len(ids) <= batch["quota_screened"] <= 30
            or report.get("processed_raw_item_ids") != [] or report.get("processing_errors") != []
            or report.get("flight_review_ids") or report.get("deferred_audit_ids")
            or report.get("outage_media_ids") or report.get("recheck_spare_ids")
            or not isinstance(offered, list) or not 1 <= len(offered) <= MAX_PRIMARY_ITEMS
            or not all(type(k) is int and k > 0 for k in offered)
            or type(report.get("quota_fallback_count")) is not int
            or type(report.get("quota_deferred_count")) is not int
            or not len(set(offered)) == len(offered) == report["quota_fallback_count"]
            or report["quota_deferred_count"] < len(offered)
            or (available_events(report) or 0) < LARGE_QUEUE):
        return None
    deferred = verified_deferred_media(report, paused=False, quota=True)
    pending = report.get("lifecycle_fallback_ids", [])
    if (not deferred or not set(ids) <= deferred or not isinstance(pending, list)
            or not all(type(k) is int and k > 0 for k in pending)
            or len(set(pending)) != len(pending)
            or not set(offered) <= deferred.union(batch["full_review_ids"])
            or not set(ids).isdisjoint(offered + pending)):
        return None
    return [report["run_id"], *ids]


def verified_quota_spares(report: dict[str, Any], calls: list[Any]) -> list[int] | None:
    """Один 429 на сравнении. Пропуск из-за срока не возвращает тему в резерв."""
    target = quota_spare_target(report)
    hosted = report.get("hosted_gpt_fallback")
    if (not target or not isinstance(hosted, dict) or not 1 <= len(calls) <= MAX_CALLS + 1
            or not isinstance(calls[0], dict) or calls[0].get("provider") != "gemini"
            or calls[0].get("task") != "batch_preselect" or calls[0].get("status") != "failed"
            or calls[0].get("error_phase") != "http_error_429"
            or hosted.get("stop_reason") or hosted.get("not_started_count")):
        return None
    rows = hosted.get("materials")
    if (not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows)
            or type(hosted.get("model_calls")) is not int
            or hosted["model_calls"] != len(calls) - 1):
        return None
    expected = set(report["quota_fallback_ids"]).union(report.get("lifecycle_fallback_ids", []))
    tasks = _reserve_tasks(hosted, calls)
    if (not tasks.keys() <= expected or len(expected) > MAX_PRIMARY_ITEMS
            or hosted.get("omitted", {}) != {str(i): "deadline" for i in expected - tasks.keys()}):
        return None
    if not rows:
        return target if (hosted.get("status") == "no_pending_candidates"
                          and len(calls) == 1 and not hosted.get("packet_sizes")) else None
    if (not tasks or hosted.get("status") != "processed"
            or hosted.get("packet_sizes") != [min(5, len(rows) - pos)
                                             for pos in range(0, len(rows), 5)]
            or not all(type(size) is int for size in hosted["packet_sizes"])):
        return None
    for row in rows:
        sequence = tasks[row["raw_item_id"]]
        ready = (row.get("status") == row.get("lifecycle_state") == "ready"
                 and row.get("lifecycle_reason") == "reviewed_ready"
                 and {"independent_facts", "independent_utility"} <= set(sequence))
        closed = (row.get("settled_for_queue") is True and row.get("lifecycle_state") == "blocked"
                  and row.get("status") in ("skipped", "blocked", "human_review"))
        if sequence[0] != "rank" or not (ready or closed or _translation_held(row, tasks)
                                        or _assigned_decision(row, tasks, allow_rank_retry=True)):
            return None
    return target


def reserve_target(report: dict[str, Any], calls: list[Any]) -> list[int] | None:
    """Один проход без Gemini для не начатой части текущей или более ранней группы."""
    hosted = report.get("hosted_gpt_fallback")
    offered = report.get("quota_fallback_ids")
    ranked = ranked_quota_target(report)
    if ranked and isinstance(hosted, dict) and _ranked_quota_verified(report, calls, hosted):
        return ranked
    released = _released_retry(hosted, calls, quota=True) if isinstance(hosted, dict) else None
    if released is not None:
        # Лимит исчерпан до отправки последнего вызова. Возвращённая тема
        # остаётся на паузе, сверяем все фактические вызовы и остаток отдельно.
        calls = calls[:-1]
    if (report.get("status") != "PRIMARY_PARTIAL" or report.get("queue_only")
            or report.get("scope_limited") or report.get("submissions_only")
            or report.get("processed_raw_item_ids") != []
            or not isinstance(offered, list) or not 1 <= len(offered) <= MAX_PRIMARY_ITEMS
            or not all(type(i) is int and i > 0 for i in offered)
            or len(set(offered)) != len(offered)
            or report.get("quota_fallback_count") != len(offered)
            or not isinstance(hosted, dict)
            or not 1 < len(calls) <= MAX_CALLS + 2):
        return None
    rows = hosted.get("materials")
    if (not isinstance(rows, list) or not 0 < len(rows) <= MAX_PRIMARY_ITEMS
            or any(not isinstance(row, dict) for row in rows)):
        return None
    tasks = _reserve_tasks(hosted, calls)
    if not tasks:
        return None
    group = _quota_group(report, calls[:-hosted["model_calls"]], offered, set(tasks))
    if not group or len(group) > MAX_PRIMARY_ITEMS or not tasks.keys() <= group:
        return None
    finished = hosted["status"] == "processed"
    # №24048, №24058 и №24097. Возобновляем только нетронутый остаток.
    budget_tail = (
        not finished and hosted.get("stop_reason") == "call_budget"
        and (len(calls) == hosted["model_calls"] + 1 or released is not None)
        and not report.get("lifecycle_fallback_ids") and not report.get("deferred_audit_ids")
        and not report.get("flight_review_ids")
        and hosted.get("packet_sizes") == [min(5, len(group)-i) for i in range(0, len(group), 5)]
        and all(type(n) is int for n in hosted["packet_sizes"])
        and hosted.get("omitted") == {str(i): "reserve_stopped" for i in group - tasks.keys()}
    )
    if released is not None:
        if (not budget_tail or released not in offered
                or report.get("quota_deferred_count") != len(offered)
                or tasks[released][0] != "rank"):
            return None
        rows = rows[:-1]
    for row in rows:
        ready = row.get("status") == "ready" and row.get("lifecycle_state") == "ready"
        # Решение о ручной проверке сохраняется. К этой теме больше не обращаемся.
        held = finished and _evidence_held(row, tasks)
        if budget_tail and tasks[row["raw_item_id"]][0] == "rank":
            closed = (row.get("settled_for_queue") is True
                      and row.get("lifecycle_state") == "blocked"
                      and row.get("status") in ("skipped", "blocked", "human_review"))
            if (closed or _evidence_held(row, tasks) or _translation_held(row, tasks)
                    or (reserve_audit_scheduled(row)
                        and _assigned_decision(row, tasks, allow_rank_retry=True))):
                continue
        if not ready and not held and not _assigned_decision(row, tasks):
            return None
    if finished:
        prior = report.get("prior_quota_media_ids")
        if (group != tasks.keys() or hosted.get("stop_reason") or hosted.get("omitted")
                or hosted.get("not_started_count") or not isinstance(prior, list)):
            return None
        target = [report.get("run_id", 0), *prior]
        return target if valid_reserve_target(target) and group.isdisjoint(prior) else None
    if (hosted.get("stop_reason") != "call_budget"
            or hosted["model_calls"] + MIN_CALLS_TO_START <= MAX_CALLS):
        return None
    # Не смешиваем пропуск по времени с остановкой по числу вызовов.
    # В повтор идут только незахваченные позиции из подтверждённого остатка.
    omitted = hosted.get("omitted")
    if not isinstance(omitted, dict):
        return None
    expired = {i for i in offered if i not in tasks and omitted.get(str(i)) == "deadline"}
    if expired:
        sizes = [min(5, len(group) - pos) for pos in range(0, len(group), 5)]
        if (type(report.get("quota_deferred_count")) is not int
                or report["quota_deferred_count"] != len(offered)
                or hosted.get("packet_sizes") != sizes):
            return None
    pending = [i for i in offered if i not in tasks and i not in expired]
    target = [report.get("run_id", 0), *pending]
    expected = {str(i): "reserve_stopped" for i in pending}
    expected.update({str(i): "deadline" for i in expired})
    if (not valid_reserve_target(target)
            or omitted != expected
            or type(hosted.get("not_started_count")) is not int
            or hosted["not_started_count"] != len(pending)):
        return None
    return target


def verified_validation_stop(report: dict[str, Any], calls: list[Any]) -> bool:
    """Один восстановившийся 5xx и ошибки проверки отдельных первых попыток."""
    batch = report.get("batch_preselection")
    attempts = report.get("first_attempts")
    done = report.get("processed_raw_item_ids")
    errors = report.get("processing_errors")
    hosted = report.get("hosted_gpt_fallback")
    if (report.get("status") != "PRIMARY_PARTIAL" or report.get("queue_only") is not True
            or report.get("queue_first") is not True or report.get("submissions_only")
            or report.get("extension_stop") or report.get("quota_deferred_count")
            or report.get("lifecycle_fallback_ids") or report.get("quota_fallback_ids")
            or report.get("queue_recovery_paused") or "recovered_rank_at" in report
            or (available_events(report) or 0) < 2 * LARGE_QUEUE
            or not isinstance(batch, dict) or batch.get("status") != "ranked"
            or not verified_unselected(batch)
            or not isinstance(attempts, dict) or type(attempts.get("started")) is not int
            or attempts["started"] != MAX_PRIMARY_ITEMS
            or not isinstance(done, list) or not all(type(k) is int and k > 0 for k in done)
            or not isinstance(errors, list) or not 2 <= len(errors) < MAX_PRIMARY_ITEMS // 2
            or len(errors) + len(done) != MAX_PRIMARY_ITEMS or not isinstance(hosted, dict)):
        return False
    failed: set[int] = set()
    outage = None
    for error in errors:
        if not isinstance(error, dict):
            return False
        key = error.get("raw_item_id")
        state = error.get("lifecycle_at_error")
        if (type(key) is not int or key <= 0 or not isinstance(state, dict)
                or state.get("state") != "waiting" or state.get("reason") != "processing_error"
                or any(type(state.get(k)) is not int or state[k] != n for k, n in (
                    ("attempts", 1), ("fallback_attempts", 0), ("audit_attempts", 0)))):
            return False
        failed.add(key)
        if local_validation_failure(error):
            continue
        if (outage or error.get("error_type") != "GeminiWorkerError"
                or error.get("scope") != "gemini_5xx"
                or error.get("error_phase") != "http_error_5xx"
                or not error.get("call_started_at")):
            return False
        outage = error
    group = failed.union(done)
    if (len(group) != MAX_PRIMARY_ITEMS or group != set(batch["full_review_ids"])
            or not outage or not recovered_response(outage, calls)):
        return False
    # Нетронутые повторы остаются за обычным циклом. По резерву нужны
    # квитанции всех вызовов и закрытие захватов до попытки доставки.
    rows = hosted.get("materials")
    if (not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows)
            or hosted.get("call_limit") is not None):
        return False
    tasks = _reserve_tasks(hosted, calls)
    if (not tasks or not tasks.keys() <= failed or outage["raw_item_id"] not in tasks
            or not _complete_reserve(hosted, tasks)):
        return False
    primary = calls[:-hosted["model_calls"]]
    if (not primary or primary[0].get("task") != "batch_preselect"
            or primary[0].get("status") != "completed"
            or sum(c.get("task") == "rank" for c in primary) < MAX_PRIMARY_ITEMS
            or not all(c.get("provider") == "gemini" for c in primary)):
        return False
    for row in rows:
        sequence = tasks[row["raw_item_id"]]
        if (sequence[0] != "rank" or row.get("status") != "failed"
                or row.get("failure_step") != "prepare" or not local_validation_failure(row)
                or row.get("lifecycle_state") != "blocked"
                or row.get("lifecycle_reason") != "fallback_attempt_failed"):
            return False
        if row["scope"] == "material_format":
            if (sequence[-1] != row.get("error_stage")
                    or sequence[-1] not in ("rank", "claims", "verify", "draft", "repair_draft",
                                            "independent_facts", "independent_utility")):
                return False
        elif "verify" not in sequence or "draft" not in sequence:
            return False
    return True


def verified_fresh_reserve(series: dict[str, Any], report: dict[str, Any],
                           calls: list[Any]) -> bool:
    """Вернуться к Gemini только после полного учёта отдельной группы свежих СМИ."""
    target = series.get("target")
    hosted = report.get("hosted_gpt_fallback")
    if (series.get("kind") != "reserve" or series.get("done") != 0
            or series.get("large_outage") is not True or series.get("last") != series.get("full")
            or not isinstance(target, list) or not valid_reserve_target(target)
            or report.get("status") != "PRIMARY_PARTIAL" or report.get("queue_only") is not True
            or report.get("reserve_from_outage") is not True or report.get("reserve_from_ranked")
            or report.get("submissions_only") or report.get("processing_errors") != []
            or report.get("processed_raw_item_ids") != [] or not isinstance(hosted, dict)
            or type(report.get("run_id")) is not int or report["run_id"] <= target[0]
            or report.get("lifecycle_fallback_ids") != target[1:]):
        return False
    rows = hosted.get("materials")
    if (not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows)
            or not 1 <= len(calls) <= MAX_CALLS or hosted.get("model_calls") != len(calls)
            or hosted.get("call_limit") is not None
            or not isinstance(hosted.get("packet_sizes"), list)
            or not all(type(size) is int for size in hosted["packet_sizes"])
            or hosted["packet_sizes"] != [min(5, len(target) - 1 - i)
                                           for i in range(0, len(target) - 1, 5)]):
        return False
    tasks = _reserve_tasks(hosted, calls)
    if not tasks or not tasks.keys() <= set(target[1:]):
        return False
    stopped = set(target[1:]).difference(tasks)
    if stopped:
        if (hosted.get("status") != "budget_or_provider_unavailable"
                or hosted.get("stop_reason") != "call_budget"
                or len(calls) + MIN_CALLS_TO_START <= MAX_CALLS
                or type(hosted.get("not_started_count")) is not int
                or hosted["not_started_count"] != len(stopped)
                or hosted.get("omitted") != {str(k): "reserve_stopped" for k in stopped}):
            return False
    elif not _complete_reserve(hosted, tasks):
        return False
    finished = 0
    held = 0
    for row in rows:
        sequence = tasks[row["raw_item_id"]]
        ready = (row.get("status") == row.get("lifecycle_state") == "ready"
                 and row.get("lifecycle_reason") == "reviewed_ready"
                 and sequence[:1] == ["rank"] and {"verify", "draft", "independent_facts",
                                                    "independent_utility"} <= set(sequence))
        if ready or _assigned_decision(row, tasks, allow_rank_retry=True):
            finished += 1
            continue
        # №24690. Неподтверждённая цитата остаётся на проверке. Она не
        # мешает начать другие темы, когда завершены только оценки отбора.
        if (_evidence_held(row, tasks) and sequence in (["rank"], ["rank", "rank"])
                and not row.get("failure_step") and not row.get("error_type")):
            held += 1
            continue
        if not (row.get("status") == "failed" and row.get("failure_step") == "prepare"
                and row.get("error_type") == "ReviewEvidenceChanged"
                and row.get("lifecycle_state") == "blocked"
                and row.get("lifecycle_reason") == "fallback_attempt_failed"
                and sequence[:1] == ["rank"] and "verify" in sequence and "draft" in sequence):
            return False
    return finished > 0 and len(rows) - finished - held <= 1


def _complete_reserve(hosted: dict[str, Any], tasks: dict[int, list[str]], *,
                      omitted_deadline: int | None = None, closed: int | None = None,
                      invalid: int | None = None) -> bool:
    expected = {}
    if omitted_deadline is not None:
        expected[str(omitted_deadline)] = "deadline"
    if closed is not None:
        expected[str(closed)] = "not_pending"
    if invalid is not None:
        expected[str(invalid)] = "candidate_invalid"
    return (bool(tasks) and hosted.get("status") == "processed" and not hosted.get("stop_reason")
            and (hosted.get("omitted") or {}) == expected
            and not hosted.get("not_started_count")
            and hosted.get("packet_sizes") == [
                min(5, len(tasks) - i) for i in range(0, len(tasks), 5)])


def _evidence_held(row: dict[str, Any], tasks: dict[int, list[str]]) -> bool:
    return (row.get("status") == "human_review"
            and row.get("reason") == row.get("lifecycle_reason") == "selection_ungrounded_evidence"
            and row.get("lifecycle_state") == "waiting"
            and tasks.get(row["raw_item_id"], [])[:1] == ["rank"])


def _claim_blocked(row: dict[str, Any], tasks: dict[int, list[str]], *,
                   allow_rank_retry: bool = False) -> bool:
    sequence = tasks.get(row["raw_item_id"], [])
    if (row.get("status") != "blocked" or row.get("lifecycle_state") != "blocked"
            or row.get("lifecycle_reason") != "separate_publication_approval_required"):
        return False
    if row.get("reason") == "ungrounded_citation":
        return (sequence == ["rank", "claims", "claims"]
                or (allow_rank_retry and sequence == ["rank", "rank", "claims", "claims"]))
    return (row.get("reason") == "unsupported_material_claim"
            and sequence[:1] == ["rank"] and "claims" in sequence and sequence[-1] == "verify")


def _assigned_decision(row: dict[str, Any], tasks: dict[int, list[str]], *,
                       allow_rank_retry: bool = False) -> bool:
    """Решение только для проверки других тем. Ожидание владельца не снимается."""
    sequence = tasks.get(row["raw_item_id"], [])
    outcome = (row.get("status"), row.get("reason"),
               row.get("lifecycle_state"), row.get("lifecycle_reason"))
    if (reserve_audit_scheduled(row)
            or (outcome[:3] == ("skipped", "ranking_rejected", "blocked")
                and outcome[3] in ("separate_publication_approval_required",
                                   "fallback_editorial_rejection"))):
        return sequence == ["rank"] or (allow_rank_retry and sequence == ["rank", "rank"])
    if (outcome[0] == "human_review"
            and outcome[2:] == ("blocked", "separate_publication_approval_required")):
        return sequence[:1] == ["rank"]
    if outcome == ("human_review", "package_requires_review", "waiting",
                   "waiting_for_owner_approval"):
        # Согласование всё ещё обязательно. Отдельная проверка текущего пакета
        # сохраняет возможность разбора других тем с учётом всех вызовов.
        size = row.get("call_count")
        return (type(row.get("owner_review_offset")) is int and type(size) is int
                and 0 < size < len(sequence) and row.get("settled_for_queue") is True
                and sequence[0] == "rank" and "verify" in sequence[:size]
                and sequence[size-1:size+1] == ["draft", "independent_facts"]
                and sequence[-1] == "independent_utility")
    return (outcome == ("human_review", "policy_requires_human_review", "waiting",
                        "waiting_for_owner_review_preparation")
            and sequence[:1] == ["rank"] and "verify" in sequence and sequence[-1] == "draft")


def _only_retry_left(report: dict[str, Any], hosted: dict[str, Any],
                     materials: list[Any], tasks: dict[int, list[str]]) -> bool:
    """Лимит остановил резерв до захвата одной отдельной повторной проверки."""
    pending = report.get("lifecycle_fallback_ids")
    omitted = hosted.get("omitted")
    sizes = hosted.get("packet_sizes")
    if (not tasks or hosted.get("stop_reason") != "call_budget"
            or hosted["model_calls"] + MIN_CALLS_TO_START <= MAX_CALLS
            or type(hosted.get("not_started_count")) is not int or hosted["not_started_count"] != 1
            or not isinstance(sizes, list) or not 1 <= len(sizes) <= 2
            or not all(type(n) is int and 1 <= n <= 5 for n in sizes)
            or sum(sizes) != len(materials) + 1
            or not isinstance(omitted, dict) or len(omitted) != 1
            or not isinstance(pending, list) or not all(type(i) is int and i > 0 for i in pending)
            or len(pending) != len(set(pending))):
        return False
    return (any(omitted == {str(i): "reserve_stopped"} and i not in tasks for i in pending)
            and all(_assigned_decision(row, tasks) for row in materials))


def _released_retry(hosted: dict[str, Any], calls: list[Any], *, quota: bool = False) -> int | None:
    """Последний шаг не покинул процесс. Захват снят и первичный повтор восстановлен."""
    rows = hosted.get("materials")
    if (hosted.get("status") != "budget_or_provider_unavailable"
            or hosted.get("stop_reason") != "call_budget" or hosted.get("model_calls") != MAX_CALLS
            or not isinstance(rows, list) or not 1 < len(rows) <= MAX_PRIMARY_ITEMS
            or not isinstance(rows[-1], dict) or not calls or not isinstance(calls[-1], dict)):
        return None
    row, last = rows[-1], calls[-1]
    key = row.get("raw_item_id")
    if (type(key) is not int or key <= 0 or row.get("retry_released") is not True
            or row.get("status") != "waiting" or row.get("reason") != "cycle_budget_exhausted"
            or row.get("lifecycle_state") != "waiting"
            or row.get("lifecycle_reason") != ("primary_quota_cooldown" if quota
                                              else "processing_error")
            or last.get("provider") != "openai" or last.get("status") != "failed"
            or last.get("error_phase") or last.get("task") not in (
                "independent_facts", "independent_utility", "draft", "repair_draft")):
        return None
    return key


def _translation_held(row: dict[str, Any], tasks: dict[int, list[str]]) -> bool:
    sequence = tasks.get(row["raw_item_id"], [])
    if (row.get("lifecycle_state") == "blocked"
            and set(sequence[-2:]) != {"independent_facts", "independent_utility"}):
        return False
    return (row.get("status") == "human_review"
            and row.get("reason") == "draft_requires_russian_translation"
            and (row.get("lifecycle_state"), row.get("lifecycle_reason")) in (
                ("waiting", "draft_requires_russian_translation"),
                ("blocked", "draft_coverage_unsupported"))
            and sequence[:1] == ["rank"] and {"verify", "draft", "independent_facts",
                                              "independent_utility"} <= set(sequence))


def _unstarted_after_limit(report: dict[str, Any], hosted: dict[str, Any],
                           tasks: dict[int, list[str]], released: int | None = None) -> set[int]:
    """Проверить весь состав резерва, включая остановленные до захвата темы."""
    pending = report.get("lifecycle_fallback_ids", [])
    errors = report["processing_errors"]
    sizes = hosted.get("packet_sizes")
    left = hosted.get("not_started_count")
    if (not tasks or hosted.get("stop_reason") != "call_budget"
            or hosted["model_calls"] + MIN_CALLS_TO_START <= MAX_CALLS
            or type(left) is not int or not 1 <= left <= MAX_PRIMARY_ITEMS - len(tasks)
            or not isinstance(sizes, list) or not 1 <= len(sizes) <= 2
            or not all(type(n) is int and 1 <= n <= 5 for n in sizes)
            or sum(sizes) != len(tasks) + left
            or not isinstance(pending, list) or not all(type(i) is int and i > 0 for i in pending)
            or len(pending) != len(set(pending)) or report.get("flight_review_ids")
            or not 1 <= len(errors) <= 5
            or any(not isinstance(e, dict) or type(e.get("raw_item_id")) is not int
                   or e["raw_item_id"] <= 0 or e.get("scope") != "gemini_5xx" for e in errors)):
        return set()
    failed = {e["raw_item_id"] for e in errors}
    group = failed.union(pending)
    stopped = group.difference(tasks)
    late: set[int] = set()
    if released is not None:
        if (released not in failed or tasks.get(released, [])[:1] != ["rank"]
                or not any(e["raw_item_id"] == released
                           and isinstance(e.get("lifecycle_at_error"), dict)
                           and e["lifecycle_at_error"].get("state") == "waiting"
                           and e["lifecycle_at_error"].get("reason") == "processing_error"
                           for e in errors)):
            return set()
    if released is None and not stopped.intersection(failed):
        # Все ошибки уже проверены. Допускается только точно известный
        # остаток первоначального отбора, до которого GPT не дошёл.
        tail = report.get("error_media_tail_ids")
        batch = report.get("batch_preselection")
        full = batch.get("full_review_ids") if isinstance(batch, dict) else None
        processed = report.get("processed_raw_item_ids")
        # Перепроверка с истекающим сроком отсеивается до формирования
        # пакетов. В not_started_count входят только места из самих пакетов.
        if (isinstance(processed, list) and len(processed) == 1 and type(processed[0]) is int
                and processed[0] in stopped and report.get("deferred_audit_ids") == processed):
            late.add(processed[0])
        if (len(failed) != 5 or report.get("extension_stop") != "errors"
                or ranking_result(report) not in ("ranked", "http_error_5xx")
                or not isinstance(tail, list) or not all(type(i) is int and i > 0 for i in tail)
                or len(tail) != len(set(tail))
                or type(report.get("error_media_tail_count")) is not int
                or len(tail) != report["error_media_tail_count"]
                or not stopped - late <= set(tail) <= set(pending)
                or not isinstance(processed, list) or not isinstance(full, list)
                or not all(type(i) is int and i > 0 for i in processed + full)
                or not len(set(full)) == len(full) <= MAX_PRIMARY_ITEMS
                or len(processed) != len(set(processed)) or not failed.isdisjoint(processed)
                or set(full[:len(processed) + 5]) != failed.union(processed)
                or not set(tail) <= set(full[len(processed) + 5:])):
            return set()
        if late:
            offered = len(group - late)
            if (report.get("quota_fallback_ids") or report.get("scheduled_audit_retry_ids")
                    or ranking_result(report) != "ranked" or set(full) != group
                    or set(tail) != group - failed - late
                    or sizes != [min(5, offered - i) for i in range(0, offered, 5)]
                    or not all(_assigned_decision(row, tasks) for row in hosted["materials"])):
                return set()
    expected = {str(i): "deadline" if i in late else "reserve_stopped" for i in stopped}
    if (not tasks.keys() <= group or len(stopped - late) != left
            or hosted.get("omitted") != expected
            or not all(row["raw_item_id"] == released or _assigned_decision(row, tasks)
                       or _claim_blocked(row, tasks) or _evidence_held(row, tasks)
                       or _translation_held(row, tasks)
                       for row in hosted["materials"])):
        return set()
    # Возвращённая попытка тоже остаётся вне дополнительного отбора.
    if released is not None:
        stopped.add(released)
    for error in errors:
        if error["raw_item_id"] not in stopped:
            continue
        state = error.get("lifecycle_at_error")
        if (not isinstance(state, dict) or type(state.get("attempts")) is not int
                or state["attempts"] < 1 or type(state.get("fallback_attempts")) is not int
                or state["fallback_attempts"] != 0
                or (state.get("state"), state.get("reason")) not in (
                    ("waiting", "processing_error"),
                    ("waiting_fallback", "primary_attempt_budget_exhausted"))):
            return set()
    return stopped


def _separate_audits(report: dict[str, Any], calls: list[Any], hosted: dict[str, Any],
                     tasks: dict[int, list[str]], failures: int) -> bool:
    """Перепроверка осталась на повторе либо для неё уже не хватало времени."""
    scheduled = report.get("scheduled_audit_retry_ids")
    ids = scheduled or report.get("deferred_audit_ids")
    processed = report.get("processed_raw_item_ids")
    if (not tasks or not isinstance(ids, list) or not 1 <= len(ids) == failures <= 2
            or not all(type(i) is int and i > 0 for i in ids) or len(set(ids)) != len(ids)
            or not isinstance(processed, list) or not all(processed.count(i) == 1 for i in ids)
            or not set(ids).isdisjoint(tasks) or report.get("quota_fallback_ids")
            or ranking_result(report) != "ranked" or not made_progress(report, calls)
            or set(tasks) != {e["raw_item_id"] for e in report["processing_errors"]}):
        return False
    pending = report.get("lifecycle_fallback_ids")
    late_audit = None
    if scheduled:
        if pending or report.get("deferred_audit_ids"):
            return False
    else:
        # Только один пропуск до захвата. Решения по всем остальным
        # ошибкам должны быть подтверждены независимо от перепроверки.
        if (failures != 1 or not isinstance(pending, list) or pending != ids
                or type(pending[0]) is not int
                or not all(_assigned_decision(row, tasks) for row in hosted["materials"])):
            return False
        late_audit = ids[0]
    return (_complete_reserve(hosted, tasks, omitted_deadline=late_audit)
            and _confirmed_batch(report, calls, hosted, tasks))


def _confirmed_audits(report: dict[str, Any], materials: list[Any], failures: int,
                      tasks: dict[int, list[str]], stopped: set[int]) -> bool:
    ids = report.get("deferred_audit_ids")
    if (not isinstance(ids, list) or len(ids) != failures or not 1 <= failures <= 2
            or not all(type(i) is int and i > 0 for i in ids) or len(set(ids)) != len(ids)
            or (failures > 1 and not tasks)):
        return False
    for key in ("processed_raw_item_ids", "lifecycle_fallback_ids"):
        rows = report.get(key)
        if (not isinstance(rows, list) or not all(type(i) is int for i in rows)
                or any(rows.count(i) != 1 for i in ids)):
            return False
    for raw_id in ids:
        if raw_id in stopped:
            continue
        matches = [row for row in materials if row.get("raw_item_id") == raw_id]
        if len(matches) != 1 or type(matches[0]["raw_item_id"]) is not int:
            return False
        row = matches[0]
        if row.get("lifecycle_state") == "blocked" or _assigned_decision(row, tasks):
            continue
        complete = _complete_reserve(report["hosted_gpt_fallback"], tasks)
        if (stopped or complete) and _evidence_held(row, tasks):
            continue
        # Оценка и её коррекция не дали обоснования. Карточка остаётся
        # на проверке. Сверяем завершение всего пакета и обе оценки.
        if not (complete and tasks.get(raw_id) == ["rank", "rank"]
                and row.get("status") == "human_review" and row.get("lifecycle_state") == "waiting"
                and row.get("reason") == row.get("lifecycle_reason") == "selection_brief_missing"):
            return False
    return True


def small_queue_recovered(report: dict[str, Any], calls: list[Any], *,
                          primary_error_id: int | None = None,
                          selection_repair: bool = False) -> bool:
    """Сверить весь пакет после единственного сбоя проверки или первичной обработки."""
    available = available_events(report)
    if (available is None or not 0 <= available < SMALL_PASS or not isinstance(calls, list)
            or not 0 < len(calls) < 200 or not all(isinstance(c, dict) for c in calls)
            or (primary_error_id is None and report.get("processing_errors") != [])
            or any(report.get(k) for k in (
                "queue_only", "submissions_only", "scope_limited", "quota_deferred_count",
                "quota_fallback_ids", "gpt_deferred_count", "scheduled_audit_retry_ids",
                "flight_review_ids", "extension_stop", "error_media_tail_ids"))):
        return False
    hosted = report.get("hosted_gpt_fallback")
    if not isinstance(hosted, dict):
        return False
    rows = hosted.get("materials")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return False
    tasks = _reserve_tasks(hosted, calls)
    if not _complete_reserve(hosted, tasks) or rows[0].get("settled_for_queue") is not True:
        return False
    if selection_repair:
        # №25057. После восстановления Gemini обе оценки GPT сохранены.
        # Исправление обоснования остаётся отдельной задачей исходной темы.
        if (primary_error_id is None or ranking_result(report) != "ranked"
                or not made_progress(report, calls) or report.get("lifecycle_fallback_ids")
                or not _selection_held(rows[0], tasks)
                or not any(c.get("provider") == "gemini" and c.get("task") == "rank"
                           and c.get("error_phase") == "http_error_5xx" for c in calls)):
            return False
    elif (not (rows[0].get("lifecycle_state") == "blocked" or reserve_audit_scheduled(rows[0]))
          or not _assigned_decision(rows[0], tasks, allow_rank_retry=True)):
        return False
    done = report.get("processed_raw_item_ids")
    batch = report.get("batch_preselection")
    if (not isinstance(done, list) or not isinstance(batch, dict)
            or not all(type(i) is int and i > 0 for i in done) or len(set(done)) != len(done)):
        return False
    selected = batch.get("full_review_ids")
    if (not isinstance(selected, list) or not 2 <= len(selected) <= MAX_PRIMARY_ITEMS
            or not all(type(i) is int and i > 0 for i in selected)):
        return False
    if primary_error_id is not None:
        # Вызывается после recovered_response и подтверждённого решения или
        # проверенного выше назначения исправления.
        # В отличие от перепроверки, первичная ошибка вынесена из processed.
        return (list(tasks) == [primary_error_id] and primary_error_id not in done
                and not report.get("deferred_audit_ids")
                and report.get("lifecycle_fallback_ids", []) in ([], [primary_error_id])
                and selected.count(primary_error_id) == 1
                and [i for i in selected if i != primary_error_id] == done)
    if (selected != done or report.get("lifecycle_fallback_ids") != list(tasks)
            or not _confirmed_audits(report, rows, 1, tasks, set())):
        return False
    primary = calls[:-hosted["model_calls"]]
    if any(c.get("provider") != "gemini" or not c.get("task") for c in primary):
        return False
    failed = [i for i, c in enumerate(primary)
              if c.get("status") != "completed" or c.get("error_phase")]
    if len(failed) != 1:
        return False
    error = primary[failed[0]]
    return (error.get("status") == "failed" and error.get("task") == "audit_rejection"
            and error.get("error_phase") == "http_error_5xx"
            and any(c.get("task") == "audit_rejection" for c in primary[failed[0] + 1:]))


def completed_audit_reserve(report: dict[str, Any], calls: list[Any]) -> bool:
    """№25068. Резерв закончил назначенные проверки, хотя свежих тем уже нет."""
    hosted = report.get("hosted_gpt_fallback")
    if (not isinstance(hosted, dict) or not isinstance(hosted.get("materials"), list)
            or not all(isinstance(r, dict) for r in hosted["materials"])
            or report.get("processing_errors") != [] or report.get("fallback_required") is not True
            or report.get("queue_only")
            or ranking_result(report) != "ranked" or not 0 < len(calls) < 200
            or any(not isinstance(c, dict) or c.get("status") != "completed"
                   or c.get("error_phase") or c.get("quota") for c in calls)):
        return False
    batch = report["batch_preselection"]
    deferred = _checked_unselected(batch)
    protected = batch.get("protected_ids", [])
    tasks = _reserve_tasks(hosted, calls)
    # Это список передач на момент работы Gemini. После завершения GPT
    # у каждой переданной темы должно быть проверенное окончательное решение.
    handed_off = report.get("deferred_audit_ids", [])
    if (deferred is None or len(deferred) != available_events(report)
            or not isinstance(handed_off, list) or not all(type(i) is int for i in handed_off)
            or len(set(handed_off)) != len(handed_off) or not set(handed_off) <= tasks.keys()
            or not isinstance(protected, list) or not all(type(i) is int for i in protected)
            or not set(protected) <= set(batch["full_review_ids"])
            or tasks.keys() & set(protected)):
        return False
    return _only_audits_settled(report, calls, hosted, tasks, clean=True)


def audit_backlog_after_outage(report: dict[str, Any], calls: list[Any]) -> bool:
    """№25074. Подтверждаем работу перепроверок независимо от сбоя сравнения."""
    available = available_events(report)
    audits, due = report.get("remaining_audit_count"), report.get("remaining_due_count")
    batch = report.get("batch_preselection")
    if (available is None or not 0 <= available < SMALL_PASS
            or type(audits) is not int or type(due) is not int or not SMALL_PASS <= audits <= due
            or report.get("status") != "PRIMARY_PARTIAL"
            or not isinstance(batch, dict) or not _comparison_outage(batch)
            or batch.get("retry_block") or report.get("fallback_required") is not True
            or not 0 < len(calls) < 200 or any(not isinstance(c, dict) or c.get("quota")
                                              for c in calls)
            or any(report.get(k) for k in (
                "queue_only", "scope_limited", "submissions_only", "quota_deferred_count",
                "quota_fallback_ids", "gpt_deferred_count", "scheduled_audit_retry_ids",
                "flight_review_ids", "error_media_tail_ids", "extension_stop", "deferred_audit_ids",
                "outage_media_ids", "recheck_spare_ids", "quota_spare_ids"))):
        return False
    deferred = _checked_unselected(batch)
    pending = report.get("lifecycle_fallback_ids")
    hosted = report.get("hosted_gpt_fallback")
    if (deferred is None or len(deferred) != available
            or not isinstance(pending, list) or not 1 <= len(pending) <= 2
            or not all(type(i) is int for i in pending) or len(set(pending)) != len(pending)
            or not isinstance(hosted, dict) or not isinstance(hosted.get("materials"), list)
            or not all(isinstance(r, dict) and r.get("settled_for_queue") is True
                       and (r.get("lifecycle_state") == "blocked" or reserve_audit_scheduled(r))
                       and not r.get("failure_step")
                       and not r.get("retry_released") for r in hosted["materials"])):
        return False
    full = batch["full_review_ids"]
    failed = isolated_material_error(report)
    expected = set(pending)
    if failed is not None:
        error = report["processing_errors"][0]
        if (error["scope"] != "gemini_5xx" or error.get("excluded_from_queue") is not True
                or failed not in batch["selected_ids"]):
            return False
        expected.add(failed)
    elif report.get("processing_errors") != []:
        return False
    tasks = _reserve_tasks(hosted, calls)
    if (set(tasks) != expected or not _complete_reserve(hosted, tasks)
            or report.get("processed_raw_item_ids") != [i for i in full if i != failed]
            or not all(tasks[r["raw_item_id"]] in (["rank"], ["rank", "rank"])
                       and _assigned_decision(r, tasks, allow_rank_retry=True)
                       for r in hosted["materials"])):
        return False
    primary = calls[:-hosted["model_calls"]]
    if not _outage_trace(report, primary):
        return False
    last = max(i for i, c in enumerate(primary) if c["status"] == "failed")
    if failed is not None and (
            primary[last].get("occurred_at") != error.get("call_started_at")
            or primary[last]["task"] not in ("rank", "claims")):
        return False
    # Проверяем фактическую работу оценки после ошибки, без вывода о
    # восстановлении извлечения фактов. Не запрашиваем новый резерв заранее.
    return (any(c["task"] == "rank" for c in primary[last + 1:])
            and _mixed_audit_order(report, primary, full, pending))


def _mixed_audit_order(report: dict[str, Any], primary: list[Any], full: list[int],
                       audits: list[int], *, clean: bool = False) -> bool:
    batch = report["batch_preselection"]
    attempts = report.get("first_attempts")
    started = attempts.get("started") if isinstance(attempts, dict) else None
    protected = batch.get("protected_ids", [])
    if (type(started) is not int or started < SMALL_PASS or not isinstance(protected, list)
            or not all(type(i) is int for i in protected)):
        return False
    checked = len(full) - started
    fresh = batch["selected_ids"] + batch.get("media_extension_ids", []) + protected
    order = [c.get("task") for c in primary]
    if not 1 <= checked <= 2:
        return False
    prefix = ["batch_preselect", "audit_rejection"]
    if checked == 2:
        # №25089. Первую тему после оспоренного отказа заново оценили
        # до второй перепроверки. Эти вызовы не засчитываем свежим темам.
        if clean and full[0] not in audits and order[2:3] == ["rank"]:
            prefix.append("rank")
            if order[3:4] == ["rank"]:
                prefix.append("rank")
        prefix.append("audit_rejection")
    return (set(audits) <= set(full[:checked])
            and len(fresh) == started and set(fresh) == set(full[checked:])
            and all(c.get("provider") == "gemini" for c in primary)
            and order[:len(prefix)] == prefix
            and order.count("batch_preselect") == 1 and order.count("audit_rejection") == checked
            and order[len(prefix):].count("rank") >= started)


def _only_audits_settled(report: dict[str, Any], calls: list[Any],
                         hosted: dict[str, Any], tasks: dict[int, list[str]], *,
                         clean: bool = False) -> bool:
    """Состав пакета и решение резерва проверяем и при успешной работе Gemini."""
    if (not _complete_reserve(hosted, tasks)
            or (not clean and not verified_deferred_media(report, paused=False))
            or any(report.get(k) for k in ("quota_deferred_count", "quota_fallback_ids",
                                           "flight_review_ids", "error_media_tail_ids",
                                           "extension_stop", "scheduled_audit_retry_ids"))):
        return False
    batch = report["batch_preselection"]
    done = report.get("processed_raw_item_ids")
    audits = report.get("lifecycle_fallback_ids")
    attempts = report.get("first_attempts")
    if (not isinstance(done, list) or not isinstance(audits, list)
            or not all(type(i) is int and i > 0 for i in done + audits)
            or done != batch["full_review_ids"] or not 1 <= len(audits) == len(tasks) <= 2
            or set(audits) != tasks.keys() or not set(audits) <= set(done)
            or tasks.keys() & set(batch["selected_ids"] + batch.get("media_extension_ids", []))
            or not isinstance(attempts, dict) or type(attempts.get("started")) is not int
            or not SMALL_PASS <= attempts["started"] <= len(done) - len(audits)):
        return False
    for row in hosted["materials"]:
        sequence = tasks[row["raw_item_id"]]
        exhausted = (row.get("status") == "human_review"
                     and row.get("reason") == "selection_ungrounded_evidence"
                     and row.get("lifecycle_reason") == "attempt_budget_exhausted"
                     and sequence == ["rank", "rank"])
        if (row.get("settled_for_queue") is not True or row.get("lifecycle_state") != "blocked"
                or sequence not in (["rank"], ["rank", "rank"])
                or not (exhausted or _assigned_decision(row, tasks, allow_rank_retry=True))):
            return False
    primary = calls[:-hosted["model_calls"]]
    order = [call.get("task") for call in primary]
    if clean:
        return _mixed_audit_order(report, primary, done, audits, clean=True)
    # Единственные ошибки в журнале — уже сверенные 5xx перепроверок.
    last_failure = max(i for i, call in enumerate(primary) if call.get("status") == "failed")
    return (all(call.get("provider") == "gemini" for call in primary)
            and order[0] == "batch_preselect" and order.count("batch_preselect") == 1
            and order.count("audit_rejection") == len(audits)
            and order[last_failure + 1:].count("rank") >= attempts["started"])


def _closed_after_last_attempt(error: dict[str, Any], row: dict[str, Any],
                               tasks: dict[int, list[str]]) -> bool:
    """Резерв закончил проверку после последней первичной попытки. Блокировка остаётся."""
    before = error.get("lifecycle_at_error")
    key = error["raw_item_id"]
    return (row.get("raw_item_id") == key and error.get("scope") == "gemini_5xx"
            and isinstance(before, dict) and before.get("state") == "waiting_fallback"
            and before.get("reason") == "primary_attempt_budget_exhausted"
            and type(before.get("attempts")) is int and before["attempts"] == 2
            and type(before.get("fallback_attempts")) is int and before["fallback_attempts"] == 0
            and row.get("status") == "human_review"
            and row.get("reason") == "selection_ungrounded_evidence"
            and row.get("lifecycle_state") == "blocked"
            and row.get("lifecycle_reason") == "attempt_budget_exhausted"
            and tasks.get(key, [])[:1] == ["rank"])


def _expired_retry(error: dict[str, Any], hosted: dict[str, Any],
                   tasks: dict[int, list[str]]) -> bool:
    """Закрытый повтор не является решением GPT и не возвращается в отбор."""
    before = error.get("lifecycle_at_error")
    key = error["raw_item_id"]
    return (bool(tasks) and key not in tasks and error.get("scope") == "gemini_5xx"
            and hosted.get("status") == "processed" and not hosted.get("stop_reason")
            and not hosted.get("not_started_count")
            and hosted.get("omitted") == {str(key): "not_pending"}
            and hosted.get("packet_sizes") == [
                min(5, len(tasks) - i) for i in range(0, len(tasks), 5)]
            and isinstance(before, dict) and before.get("state") == "blocked"
            and before.get("reason") == "fallback_deadline_exceeded"
            and type(before.get("attempts")) is int and before["attempts"] == 2
            and type(before.get("fallback_attempts")) is int and before["fallback_attempts"] == 0)


def _selection_held(row: dict[str, Any], tasks: dict[int, list[str]]) -> bool:
    """Обе оценки состоялись, но обоснование не пригодно для публикации."""
    return (row.get("status") == "human_review" and row.get("lifecycle_state") == "waiting"
            and row.get("reason") == row.get("lifecycle_reason")
            and row.get("reason") in ("selection_rubric_mismatch", "selection_brief_missing")
            and tasks.get(row["raw_item_id"]) == ["rank", "rank"])


def _closed_audit_batch(report: dict[str, Any], tasks: dict[int, list[str]],
                        processed: list[int], failed: list[int], rows: list[Any]) -> bool:
    """№23843. Один повтор оценки в полностью закрытом пакете с отдельным аудитом."""
    audit = report.get("deferred_audit_ids")
    pending = report.get("lifecycle_fallback_ids")
    if (report.get("scheduled_audit_retry_ids") or ranking_result(report) != "ranked"
            or not isinstance(pending, list)
            or not isinstance(audit, list) or len(audit) != 1
            or any(type(i) is not int or i <= 0 for i in pending + audit)
            or len(pending) != len(set(pending)) or audit[0] not in processed
            or set(pending).difference(failed) != set(audit) or set(tasks) != set(failed + audit)
            or sum(seq[:2] == ["rank", "rank"] for seq in tasks.values()) != 1):
        return False
    return all((row.get("lifecycle_state") == "blocked" or reserve_audit_scheduled(row))
               and (_assigned_decision(row, tasks, allow_rank_retry=True)
                    or _claim_blocked(row, tasks, allow_rank_retry=True)) for row in rows)


def _confirmed_batch(report: dict[str, Any], calls: list[Any], hosted: dict[str, Any],
                     tasks: dict[int, list[str]], stopped: set[int] | None = None) -> bool:
    """При массовом сбое проверяем каждое решение резерва до разрешения пробы."""
    processed = report.get("processed_raw_item_ids")
    errors = report["processing_errors"]
    if (not isinstance(processed, list) or len(processed) + len(errors) > MAX_PRIMARY_ITEMS
            or any(type(i) is not int or i <= 0 for i in processed)
            or any(error.get("scope") not in ("gemini_5xx", "material_format")
                   for error in errors)):
        return False
    failed = [error["raw_item_id"] for error in errors]
    materials = hosted.get("materials", [])
    reserved = [row.get("raw_item_id") for row in materials]
    complete = _complete_reserve(hosted, tasks)
    released = bool(stopped) and hosted.get("status") == "budget_or_provider_unavailable"
    # Отдельная перепроверка оценки может закончиться отказом или ожиданием.
    # Для продолжения сверяем весь исходный отбор и точный состав резерва.
    batch = report.get("batch_preselection")
    full = batch.get("full_review_ids") if isinstance(batch, dict) else None
    checked_full = (complete and not stopped and not report.get("quota_fallback_ids")
                    and not report.get("queue_only") and made_progress(report, calls)
                    and all(error.get("scope") == "gemini_5xx" for error in errors)
                    and isinstance(full, list) and all(type(i) is int for i in full)
                    and len(full) == len(processed) + len(failed)
                    and set(full) == set(processed + failed))
    checked_ranks = (checked_full and not report.get("lifecycle_fallback_ids")
                     and ranking_result(report) in ("ranked", "http_error_5xx")
                     and set(tasks) == set(failed))
    audited = checked_full and _closed_audit_batch(report, tasks, processed, failed, materials)
    return (len(set(processed + failed)) == len(processed) + len(failed)
            and all(type(i) is int and i > 0 for i in reserved)
            and len(set(reserved)) == len(reserved)
            and all(audited or error["raw_item_id"] in (stopped or ())
                    or resolved_by_reserve(hosted, error["raw_item_id"], calls)
                    or _expired_retry(error, hosted, tasks)
                    or any(row["raw_item_id"] == error["raw_item_id"] and (
                        ((complete or released) and _evidence_held(row, tasks))
                        or ((complete or released) and _claim_blocked(row, tasks))
                        or _assigned_decision(row, tasks, allow_rank_retry=checked_ranks)
                        or (checked_ranks and _selection_held(row, tasks))
                        or ((complete or released) and _translation_held(row, tasks))
                        or (hosted.get("status") == "processed"
                            and _closed_after_last_attempt(error, row, tasks)))
                        for row in materials)
                    for error in errors))


def confirmed_owner_drafts(report: dict[str, Any], calls: list[Any], key: int) -> bool:
    """После isolated_material_error и recovered_response сверить весь пакет сбора."""
    if (ranking_result(report) != "ranked" or not made_progress(report, calls)
            or any(report.get(k) for k in (
                "queue_only", "queue_first", "submissions_only", "scope_limited",
                "quota_deferred_count", "quota_fallback_ids", "gpt_deferred_count",
                "remaining_gpt_event_count", "scheduled_audit_retry_ids", "deferred_audit_ids",
                "flight_review_ids", "extension_stop", "error_media_tail_ids"))
            or report["processing_errors"][0].get("excluded_from_queue") is not True):
        return False
    done = report["processed_raw_item_ids"]
    selected = report["batch_preselection"].get("full_review_ids")
    audits = report.get("lifecycle_fallback_ids", [])
    if (not isinstance(selected, list) or not 2 <= len(selected) <= MAX_PRIMARY_ITEMS
            or not all(type(i) is int and i > 0 for i in selected)
            or len(set(selected)) != len(selected) or selected.count(key) != 1
            or [i for i in selected if i != key] != done
            or not isinstance(audits, list) or not all(type(i) is int and i in done for i in audits)
            or len(set(audits)) != len(audits)):
        return False
    hosted = report["hosted_gpt_fallback"]
    rows = hosted.get("materials")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return False
    tasks = _reserve_tasks(hosted, calls)
    if not _complete_reserve(hosted, tasks) or set(tasks) != {key, *audits}:
        return False
    primary = calls[:-hosted["model_calls"]]
    if (any(c.get("quota") for c in calls)
            or any(c.get("provider") != "gemini" for c in primary)
            or [c.get("task") for c in primary if c.get("status") == "failed"] != ["rank"]):
        return False
    # №24863. Проверка отказа и первая попытка могут обе дать черновики.
    # Подтверждение сохранения требуется отдельно для каждой версии.
    draft = ["rank", "claims", "verify", "draft"]
    return all(row.get("settled_for_queue") is True and row.get("status") == "human_review"
               and row.get("reason") in ("policy_requires_human_review",
                                         "sensitive_topic_requires_human_review")
               and row.get("lifecycle_state") == "waiting"
               and row.get("lifecycle_reason") == "waiting_for_owner_review_preparation"
               and tasks[row["raw_item_id"]] in (draft, ["rank", *draft]) for row in rows)


def confirmed_owner_handoff(report: dict[str, Any], calls: list[Any], key: int) -> bool:
    """Одна тема из проверочного прохода осталась на подготовке к согласованию."""
    hosted = report.get("hosted_gpt_fallback")
    if (report.get("queue_only") is not True or report.get("queue_first") is not True
            or report.get("scope_limited") is not True or not isinstance(hosted, dict)):
        return False
    rows = hosted.get("materials")
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or rows[0].get("raw_item_id") != key or rows[0].get("lifecycle_state") != "waiting"):
        return False
    tasks = _reserve_tasks(hosted, calls)
    return (_complete_reserve(hosted, tasks) and _assigned_decision(rows[0], tasks)
            and tasks[key] == ["rank", "claims", "verify", "draft"])


def audit_backlog_after_recheck(report: dict[str, Any]) -> bool:
    """После восстановления Gemini учитываем обе части смешанной очереди."""
    available = available_events(report)
    audits = report.get("remaining_audit_count")
    due = report.get("remaining_due_count")
    urgent = report.get("remaining_media_30m_count")
    if (available is None or not 0 <= available < LARGE_QUEUE
            or type(audits) is not int or type(due) is not int or not SMALL_PASS <= audits <= due):
        return False
    # В №24978 две новые темы и девять проверок вместе заполняли проход.
    # primary_cycle исключает due_tail из remaining_eligible_count. Суммировать
    # их можно после чистой проверки, без недоделанных позиций резерва.
    if audits < LARGE_QUEUE:
        hosted = report.get("hosted_gpt_fallback")
        if (available + audits < LARGE_QUEUE or report.get("processing_errors") != []
                or report.get("fallback_required") or not isinstance(hosted, dict)
                or hosted.get("status") not in ("no_pending_candidates", "not_configured")
                or hosted.get("materials") or hosted.get("model_calls")):
            return False
    return (report.get("queue_only") is True and report.get("queue_first") is True
            and report.get("scope_limited") is True
            and type(urgent) is int and urgent == 0
            and not any(report.get(k) for k in (
                "gpt_deferred_count", "quota_fallback_ids", "quota_deferred_count",
                "extension_stop", "lifecycle_fallback_ids", "deferred_audit_ids",
                "scheduled_audit_retry_ids", "recovered_rank_at", "recovered_claims_at")))


def completed_recheck(report: dict[str, Any], calls: list[Any], reason: str) -> bool:
    """Вызывается только после сверки успешных вызовов и обычных проверок очереди."""
    if (report.get("queue_only") is not True or report.get("queue_first") is not True
            or report.get("submissions_only") or report.get("extension_stop")
            or ranking_result(report) != "ranked" or not made_progress(report, calls)
            or report["first_attempts"]["started"] < MIXED_PASS
            or calls[0].get("provider") != "gemini" or calls[0].get("task") != "batch_preselect"
            or sum(row.get("task") == "batch_preselect" for row in calls) != 1):
        return False
    hosted = report.get("hosted_gpt_fallback", {})
    processed, errors = report.get("processed_raw_item_ids"), report.get("processing_errors")
    available = available_events(report) or 0
    if (not isinstance(processed, list) or not isinstance(errors, list)
            or len(processed) + len(errors) != report["first_attempts"]["started"]
            or any(type(i) is not int or i <= 0 for i in processed)
            or len(processed) != len(set(processed))):
        return False
    audits = audit_backlog_after_recheck(report)
    if audits:
        selected = report["batch_preselection"].get("full_review_ids")
        missed = {e["raw_item_id"] for e in errors}
        if (not isinstance(selected, list) or len(selected) != len(processed) + len(errors)
                or any(type(k) is not int or k <= 0 for k in selected)
                or any(c.get("quota") for c in calls)
                or sum(c.get("provider") == "gemini" and c.get("task") == "rank"
                       for c in calls) < len(selected)
                or [k for k in selected if k not in missed] != processed):
            return False
    if reason == "backlog":
        return ((available >= LARGE_QUEUE or audits) and not errors and not hosted.get("materials")
                and all(row.get("provider") == "gemini" for row in calls))
    if reason not in ("isolated_format_error", "recovered_gemini_5xx") or len(errors) != 1:
        return False
    if errors[0].get("excluded_from_queue") is not True:
        available -= 1
    tasks = _reserve_tasks(hosted, calls)
    if audits:
        key = errors[0]["raw_item_id"]
        if (reason != "recovered_gemini_5xx" or errors[0].get("excluded_from_queue") is not True
                or [c.get("task") for c in calls if c.get("status") == "failed"] != ["rank"]
                or tasks != {key: ["rank"]} or not _complete_reserve(hosted, tasks)
                or hosted["materials"][0].get("settled_for_queue") is not True
                or not _assigned_decision(hosted["materials"][0], tasks)):
            return False
    return ((available >= LARGE_QUEUE or audits) and set(tasks) == {errors[0]["raw_item_id"]}
            and (reason == "recovered_gemini_5xx" or isolated_format(report))
            and _confirmed_batch(report, calls, hosted, tasks))


def ranking_result(report: dict[str, Any]) -> str:
    """В журнал попадают только разрешённые коды без входных данных модели."""
    batch = report.get("batch_preselection")
    if not isinstance(batch, dict):
        return "absent"
    if batch.get("status") in ("ranked", "not_needed"):
        return str(batch["status"])
    if batch.get("status") == "fallback" and batch.get("error_stage") == "response":
        if batch.get("error_detail") in ("invalid_json", "invalid_schema", "invalid_permutation"):
            return str(batch["error_detail"])
    return gemini_preselection_phase(report) or "unknown"


def can_recheck(report: dict[str, Any], calls: list[Any],
                quota: dict[str, Any] | None) -> bool:
    return recheck_gate(report, calls, quota) == "eligible"


def _short_quota(quota: dict[str, Any]) -> bool:
    reports = quota.get("reports")
    if not isinstance(reports, list) or len(reports) != 1 or not isinstance(reports[0], dict):
        return False
    delay = reports[0].get("retry_seconds")
    limits = reports[0].get("limits", [])
    return (isinstance(delay, (int, float)) and not isinstance(delay, bool)
            and 0 < delay <= 600 and isinstance(limits, list)
            and all(isinstance(limit, dict) and limit.get("period") == "minute"
                    and limit.get("limit") != 0 for limit in limits))


def _format_then_quota_settled(report: dict[str, Any], calls: list[Any],
                               hosted: dict[str, Any], tasks: dict[int, list[str]]) -> bool:
    """После короткого 429 проверяем только другие темы, без нового резерва."""
    limited = hosted.get("status") == "budget_or_provider_unavailable"
    deferred = verified_deferred_media(report, paused=False)
    if (not tasks or report.get("extension_stop") != "quota"
            or len(deferred) < (2 if limited else LARGE_QUEUE)
            or any(report.get(k) for k in ("lifecycle_fallback_ids", "flight_review_ids",
                                           "error_media_tail_ids", "deferred_audit_ids",
                                           "scheduled_audit_retry_ids", "quota_spare_ids"))):
        return False
    failed = [e["raw_item_id"] for e in report["processing_errors"]]
    done, offered = report.get("processed_raw_item_ids"), report.get("quota_fallback_ids")
    if (not isinstance(done, list) or not done or not isinstance(offered, list) or not offered
            or not all(type(i) is int and i > 0 for i in done + offered)
            or type(report.get("quota_deferred_count")) is not int
            or type(report.get("quota_fallback_count")) is not int
            or report["quota_fallback_count"] != len(offered)
            or report["quota_deferred_count"] != len(offered)):
        return False
    full = report["batch_preselection"]["full_review_ids"]
    # Пропуск возможен только среди тем, до которых ещё не дошёл Gemini.
    # У каждой ошибки основного прохода должно быть подтверждённое решение.
    missing = set(offered) - tasks.keys()
    if (len(done + failed + offered) != len(full) or set(done + failed + offered) != set(full)
            or tasks.keys() != set(failed + offered) - missing):
        return False
    if limited:
        # №24943. Часть очереди числится за остановленным пакетом. Проверяем
        # точное разделение, но всю прежнюю группу исключаем из нового отбора.
        count = len(failed + offered)
        sizes = hosted.get("packet_sizes")
        available = available_events(report)
        if (not missing or hosted.get("stop_reason") != "call_budget"
                or hosted["model_calls"] + MIN_CALLS_TO_START <= MAX_CALLS
                or type(hosted.get("not_started_count")) is not int
                or hosted["not_started_count"] != len(missing)
                or hosted.get("omitted") != {str(k): "reserve_stopped" for k in missing}
                or sizes != [min(5, count - i) for i in range(0, count, 5)]
                or any(type(n) is not int for n in sizes)
                or available is None or available < len(deferred)
                or len(deferred) + len(missing) < SMALL_PASS
                or report.get("outage_media_ids") or report.get("recheck_spare_ids")):
            return False
    elif (len(missing) > 1
          or not _complete_reserve(hosted, tasks, invalid=next(iter(missing), None))):
        return False
    for row in hosted["materials"]:
        sequence = tasks[row["raw_item_id"]]
        if limited:
            if row.get("failure_step") or row.get("error_type") or row.get("retry_released"):
                return False
            if (row.get("status") == row.get("lifecycle_state") == "ready"
                    and row.get("lifecycle_reason") == "reviewed_ready"
                    and row.get("reason") == "package_independently_reviewed"
                    and sequence[0] == "rank"
                    and {"claims", "verify", "draft"} <= set(sequence)
                    and sequence[-2:] == ["independent_facts", "independent_utility"]):
                continue
        repair = (row.get("status") == "human_review" and row.get("lifecycle_state") == "waiting"
                  and row.get("reason") == row.get("lifecycle_reason")
                  and row.get("reason") in (
                      "selection_ungrounded_evidence", "package_requires_review"))
        if (row.get("settled_for_queue") is not True or sequence[0] != "rank"
                or not (repair or _assigned_decision(row, tasks, allow_rank_retry=True))):
            return False
    primary = calls[:-hosted["model_calls"]]
    return (len(primary) >= 3 and all(isinstance(c, dict) and c.get("provider") == "gemini"
                                     and c.get("task") for c in primary)
            and primary[0]["task"] == "batch_preselect"
            and sum(c["task"] == "batch_preselect" for c in primary) == 1
            and all(c.get("status") == "completed" and not c.get("error_phase")
                    for c in primary[:-1])
            and primary[-1]["task"] in (("rank", "claims", "verify", "draft")
                                        if limited else ("rank",))
            and primary[-1].get("status") == "failed"
            and primary[-1].get("error_phase") == "http_error_429")


def _short_quota_after_limit(report: dict[str, Any], calls: list[Any],
                              quota: dict[str, Any] | None) -> bool:
    """Одна короткая пауза при разборе, возможно после одной ошибки формата."""
    hosted = report.get("hosted_gpt_fallback")
    errors = report.get("processing_errors")
    if (not isinstance(hosted, dict) or hosted.get("status") != "budget_or_provider_unavailable"
            or not isinstance(quota, dict) or not _short_quota(quota)
            or not 0 < len(calls) < 200 or not isinstance(hosted.get("materials"), list)
            or not all(isinstance(r, dict) for r in hosted["materials"])
            or not isinstance(errors, list) or len(errors) not in (1, 2)
            or not all(isinstance(e, dict) and type(e.get("raw_item_id")) is int
                       and e["raw_item_id"] > 0 for e in errors)
            or errors[-1].get("error_type") != "GeminiWorkerError"
            or errors[-1].get("error_phase") != "http_error_429"
            or errors[-1].get("scope") is not None):
        return False
    if len(errors) == 2 and (errors[0].get("scope") != "material_format"
                             or errors[0].get("error_type") != "StructuredOutputError"
                             or errors[0].get("error_phase")):
        return False
    return _format_then_quota_settled(report, calls, hosted, _reserve_tasks(hosted, calls))


def _ranked_group_settled(report: dict[str, Any], calls: list[Any],
                          hosted: dict[str, Any]) -> bool:
    """№25008. Сравнение прошло, GPT закончил прерванные темы, Gemini продолжил отбор."""
    errors = report.get("processing_errors")
    rows = hosted.get("materials")
    if (not isinstance(errors, list) or not 1 <= len(errors) <= 5
            or not isinstance(rows, list) or len(rows) != len(errors)
            or not all(isinstance(e, dict) and type(e.get("raw_item_id")) is int
                       and e.get("error_type") == "GeminiWorkerError"
                       and e.get("scope") == "gemini_5xx"
                       and e.get("error_phase") == "http_error_5xx" for e in errors)
            or not all(isinstance(r, dict) and r.get("settled_for_queue") is True
                       and not r.get("failure_step") and not r.get("retry_released")
                       for r in rows)):
        return False
    failed = {e["raw_item_id"] for e in errors}
    batch = report["batch_preselection"]
    selected = set(batch["selected_ids"] + batch.get("media_extension_ids", []))
    tasks = _reserve_tasks(hosted, calls)
    if (not failed <= selected or set(tasks) != failed or not _complete_reserve(hosted, tasks)
            or report["processed_raw_item_ids"] != [
                i for i in batch["full_review_ids"] if i not in failed]
            or not all(_assigned_decision(r, tasks, allow_rank_retry=True) for r in rows)
            or not made_progress(report, calls)):
        return False
    primary = calls[:-hosted["model_calls"]]
    if not _outage_trace(report, primary) or primary[0].get("status") != "completed":
        return False
    last = max(i for i, c in enumerate(primary) if c.get("status") == "failed")
    # Не предполагаем восстановление Gemini на основании ответов другой модели.
    return (sum(c["task"] == "rank" and c.get("status") == "completed" for c in primary)
            >= SMALL_PASS and any(c["task"] == "rank" for c in primary[last + 1:]))


def _small_comparison_recovered(report: dict[str, Any], calls: list[Any]) -> bool:
    """Проба без GPT для оставшихся 5–9 тем после восстановления Gemini."""
    available = available_events(report) or 0
    if (not SMALL_PASS <= available < LARGE_QUEUE
            or not 0 < len(calls) < 200 or not all(isinstance(c, dict) for c in calls)
            or any(c.get("quota") for c in calls)
            or any(report.get(k) for k in (
                "quota_deferred_count", "quota_fallback_ids", "gpt_deferred_count",
                "scheduled_audit_retry_ids", "deferred_audit_ids", "lifecycle_fallback_ids",
                "flight_review_ids", "extension_stop", "error_media_tail_ids",
                "outage_media_ids", "recheck_spare_ids", "quota_spare_ids"))
            or len(verified_deferred_media(report, paused=True)) != available):
        return False
    hosted = report.get("hosted_gpt_fallback")
    done = report.get("processed_raw_item_ids")
    batch = report["batch_preselection"]
    if (len(batch["selected_ids"]) < SMALL_PASS
            or not isinstance(hosted, dict) or not isinstance(done, list)
            or not all(type(i) is int and i > 0 for i in done)):
        return False
    if batch.get("status") == "ranked":
        return _ranked_group_settled(report, calls, hosted)
    primary = calls
    if report.get("processing_errors") == []:
        if (done != batch["full_review_ids"] or report.get("fallback_required")
                or hosted.get("status") not in ("no_pending_candidates", "not_configured")
                or hosted.get("materials") or hosted.get("model_calls")):
            return False
    else:
        # Одна отдельная ошибка допустима только после её изоляции и
        # подтверждённого завершения всего резерва. Решение по тексту не меняем.
        failed = isolated_material_error(report)
        rows = hosted.get("materials")
        if (failed not in batch["selected_ids"] or not isinstance(rows, list)
                or len(rows) != 1 or not isinstance(rows[0], dict)
                or rows[0].get("settled_for_queue") is not True
                or not (rows[0].get("lifecycle_state") == "blocked"
                        or reserve_audit_scheduled(rows[0]))
                or rows[0].get("status") not in ("human_review", "skipped", "blocked")
                or rows[0].get("failure_step") or rows[0].get("retry_released")
                or done != [i for i in batch["full_review_ids"] if i != failed]):
            return False
        tasks = _reserve_tasks(hosted, calls)
        if list(tasks) != [failed] or not _complete_reserve(hosted, tasks):
            return False
        primary = calls[:-hosted["model_calls"]]
        error = report["processing_errors"][0]
        if (error.get("scope") != "gemini_5xx" or error.get("excluded_from_queue") is not True
                or not recovered_response(error, primary[1:])):
            return False
    return (_outage_trace(report, primary)
            and sum(c["task"] == "rank" and c["status"] == "completed" for c in primary)
            >= SMALL_PASS)


def recheck_gate(report: dict[str, Any], calls: list[Any],
                 quota: dict[str, Any] | None) -> str:
    """Разрешает одну попытку сравнения других тем. Успех GPT не доказывает
    восстановление Gemini. До успешного сравнения карточки не захватываются.
    """
    if (report.get("status") != "PRIMARY_PARTIAL" or report.get("queue_only")
            or report.get("scope_limited") or report.get("submissions_only")):
        return "scope"
    if _short_quota_after_limit(report, calls, quota):
        return "quota_tail_settled"
    if (available_events(report) or 0) < LARGE_QUEUE:
        if quota is None and _small_comparison_recovered(report, calls):
            return "comparison_tail_settled"
        return "small_queue"
    if not 0 < len(calls) < 200:
        return "call_count"
    hosted = report.get("hosted_gpt_fallback", {})
    if (not isinstance(hosted, dict) or hosted.get("status") not in (
            None, "not_configured", "processed", "no_pending_candidates",
            "budget_or_provider_unavailable")):
        return "reserve_status"
    materials = hosted.get("materials", [])
    released = _released_retry(hosted, calls)
    if released is not None:
        # Только локальная копия для решения о расписании. Журнал остаётся полным.
        calls = calls[:-1]
    if (not isinstance(materials, list) or any(
            not isinstance(row, dict) or row.get("status") not in (
                "ready", "skipped", "human_review", "blocked")
            for row in (materials[:-1] if released is not None else materials))):
        return "reserve_result"
    errors = report.get("processing_errors")
    if not isinstance(errors, list):
        return "missing_errors"
    tasks = _reserve_tasks(hosted, calls)
    limited = hosted.get("status") == "budget_or_provider_unavailable"
    stopped = _unstarted_after_limit(report, hosted, tasks, released) if limited else set()
    if released is not None and not stopped:
        return "reserve_unconfirmed"
    if limited and not stopped and not _only_retry_left(report, hosted, materials, tasks):
        return "reserve_status"
    format_id = None
    expected: list[str] = []
    phase = gemini_preselection_phase(report)
    batch = report.get("batch_preselection", {})
    if not isinstance(batch, dict):
        return "invalid_batch"
    invalid_order = batch.get("status") == "fallback" and not phase
    if invalid_order:
        orders = [call for call in calls
                  if isinstance(call, dict) and call.get("task") == "batch_preselect"]
        if (ranking_result(report) not in ("invalid_json", "invalid_schema", "invalid_permutation")
                or type(batch.get("submitted_count")) is not int
                or not 5 < batch["submitted_count"] <= 30 or len(orders) != 1
                or orders[0].get("provider") != "gemini" or orders[0].get("status") != "completed"
                or orders[0].get("error_phase")):
            return "invalid_batch"
    if phase:
        expected.append(phase)
    for error in errors:
        if (not isinstance(error, dict) or type(error.get("raw_item_id")) is not int
                or error["raw_item_id"] <= 0):
            return "material_error"
        if (error.get("error_type") == "StructuredOutputError"
                and error.get("scope") == "material_format" and not error.get("error_phase")
                and format_id is None and not limited):
            format_id = error["raw_item_id"]
            continue
        if (error.get("error_type") != "GeminiWorkerError"
                or error.get("scope") == "material_format"
                or error.get("error_phase") not in ("http_error_429", "http_error_5xx")):
            return "material_error"
        expected.append(error["error_phase"])
    require_trace = limited or format_id is not None
    if (format_id is not None and len(errors) == 2 and errors[0]["raw_item_id"] == format_id
            and expected == ["http_error_429"] and quota and _short_quota(quota)
            and _format_then_quota_settled(report, calls, hosted, tasks)):
        return "format_then_quota_settled"
    if require_trace:
        # Для незахваченного остатка допускается один подтверждённый сбой
        # сравнения, когда Gemini затем разобрал другие темы этой группы.
        comparisons = [call for call in calls
                       if isinstance(call, dict) and call.get("task") == "batch_preselect"]
        failed_order = bool(stopped) and phase == "http_error_5xx"
        # Пять свежих попыток могли занять начало отбора целиком. Допускаем
        # пробу только при решениях по всем пяти и точном незахваченном остатке.
        all_decided = (bool(stopped) and report.get("processed_raw_item_ids") == []
                       and len(errors) == 5 and report.get("extension_stop") == "errors"
                       and all(e["raw_item_id"] in tasks for e in errors)
                       and not any(e["raw_item_id"] in stopped for e in errors)
                       and isinstance(report.get("first_attempts"), dict)
                       and report["first_attempts"].get("started") == 5)
        if (not tasks or not expected or any(kind != "http_error_5xx" for kind in expected)
                or (not failed_order and ranking_result(report) != "ranked")
                or not made_progress(report, calls)
                or not (all_decided or report.get("processed_raw_item_ids"))
                or len(comparisons) != 1 or comparisons[0].get("provider") != "gemini"
                or comparisons[0].get("status") != ("failed" if failed_order else "completed")):
            return "reserve_unconfirmed"
        if format_id is not None:
            resolved = next((row for row in materials if row["raw_item_id"] == format_id), None)
            if resolved is None or not _assigned_decision(resolved, tasks):
                return "material_error"
            # Черновик остаётся на согласовании. Разрешить проверку других
            # тем можно только после полного разбора этой группы резервом.
            settled = (resolved.get("lifecycle_state") == "blocked"
                       or reserve_audit_scheduled(resolved))
            if not settled and not (
                    _complete_reserve(hosted, tasks)
                    and tasks[format_id] == ["rank", "claims", "verify", "draft"]
                    and all(_assigned_decision(row, tasks) for row in materials)):
                return "material_error"
    failures: list[str] = []
    audit_failures = 0
    for call in calls:
        if not isinstance(call, dict):
            return "invalid_call"
        if call.get("status") == "completed" and not call.get("error_phase"):
            continue
        if (call.get("provider") != "gemini" or call.get("status") != "failed"
                or call.get("error_phase") not in ("http_error_429", "http_error_5xx")
                or (call.get("task") == "batch_preselect") != (bool(phase) and not failures)):
            return "unexpected_failure"
        if call.get("task") == "audit_rejection":
            if (call["error_phase"] != "http_error_5xx"
                    or (hosted.get("status") != "processed" and not limited)):
                return "audit_unconfirmed"
            audit_failures += 1
        else:
            failures.append(call["error_phase"])
    scheduled = report.get("scheduled_audit_retry_ids")
    if not scheduled and bool(audit_failures) != bool(report.get("deferred_audit_ids")):
        return "audit_mismatch"
    if scheduled or (audit_failures and not _confirmed_audits(
            report, materials, audit_failures, tasks, stopped)):
        if (quota is not None or not failures or any(f != "http_error_5xx" for f in failures)
                or not _separate_audits(report, calls, hosted, tasks, audit_failures)):
            return "audit_unconfirmed"
    if (audit_failures and not failures and not errors and not expected and quota is None
            and released is None and not invalid_order
            and _only_audits_settled(report, calls, hosted, tasks)):
        return "audit_settled"
    if not failures or failures != expected:
        return "failure_mismatch"
    # Сравнение всей группы не занимает место отдельной темы.
    if len(errors) <= 5 and all(kind == "http_error_5xx" for kind in failures):
        if quota is not None or report.get("quota_deferred_count"):
            return "quota_conflict"
        manual_audit = audit_failures and not scheduled and any(
            row.get("raw_item_id") in report["deferred_audit_ids"]
            and row.get("lifecycle_state") == "waiting" for row in materials)
        if ((require_trace or len(errors) > 2 or manual_audit or audit_failures > 1)
                and not _confirmed_batch(report, calls, hosted, tasks, stopped)):
            return "reserve_unconfirmed"
        return "eligible"
    if invalid_order or audit_failures or failures != ["http_error_429"] or not quota:
        return "failure_limit"
    # Длительность и координаты лимита уже проверены safe_quota. Не пробуем
    # снова при суточном лимите, неизвестном периоде или отсутствии срока.
    if _short_quota(quota):
        return "eligible"
    return "quota_delay"
