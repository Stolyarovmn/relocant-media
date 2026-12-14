"""Ограниченная обработка накопившихся событий между двумя полными сборами."""
from datetime import datetime, timedelta
from typing import Any

from relocant_media.ai.diagnostics import gemini_preselection_phase

LARGE_QUEUE = 10
MAX_EXTRA_PASSES = 3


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
    if (type(done) is not int or not 0 <= done < MAX_EXTRA_PASSES
            or kind not in ("backlog", "recheck") or (kind == "recheck" and done)):
        return False
    try:
        last = datetime.fromisoformat(series["last"])
    except (KeyError, ValueError, TypeError):
        return False
    delay = timedelta(minutes=10 if kind == "recheck" else 4)
    return (last.tzinfo is not None and full <= last < intake <= now
            and now - last >= delay and now - full < timedelta(minutes=22))


def made_progress(report: dict[str, Any], calls: list[Any]) -> bool:
    attempts = report.get("first_attempts")
    started = attempts.get("started") if isinstance(attempts, dict) else None
    return (type(started) is int and 0 < started <= 5
            and any(call.get("provider") == "gemini" and call.get("status") == "completed"
                    for call in calls if isinstance(call, dict)))


def _closed_audit(report: dict[str, Any], materials: list[Any]) -> bool:
    ids = report.get("deferred_audit_ids")
    if not isinstance(ids, list) or len(ids) != 1 or type(ids[0]) is not int or ids[0] <= 0:
        return False
    for key in ("processed_raw_item_ids", "lifecycle_fallback_ids"):
        rows = report.get(key)
        if (not isinstance(rows, list) or not all(type(i) is int for i in rows)
                or rows.count(ids[0]) != 1):
            return False
    matches = [row for row in materials if row.get("raw_item_id") == ids[0]]
    return (len(matches) == 1 and type(matches[0]["raw_item_id"]) is int
            and matches[0].get("lifecycle_state") == "blocked")


def can_recheck(report: dict[str, Any], calls: list[Any],
                quota: dict[str, Any] | None) -> bool:
    """Разрешает одну попытку сравнения других тем. Успех GPT не доказывает
    восстановление Gemini. До успешного сравнения карточки не захватываются.
    """
    if (report.get("status") != "PRIMARY_PARTIAL" or report.get("queue_only")
            or report.get("scope_limited") or report.get("submissions_only")
            or (available_events(report) or 0) < LARGE_QUEUE or not 0 < len(calls) < 200):
        return False
    hosted = report.get("hosted_gpt_fallback", {})
    if (not isinstance(hosted, dict) or hosted.get("status") not in (
            None, "not_configured", "processed", "no_pending_candidates")):
        return False
    materials = hosted.get("materials", [])
    if (not isinstance(materials, list) or any(
            not isinstance(row, dict) or row.get("status") not in (
                "ready", "skipped", "human_review", "blocked") for row in materials)):
        return False
    errors = report.get("processing_errors")
    if not isinstance(errors, list):
        return False
    expected: list[str] = []
    phase = gemini_preselection_phase(report)
    batch = report.get("batch_preselection", {})
    if not isinstance(batch, dict) or (batch.get("status") == "fallback" and not phase):
        return False
    if phase:
        expected.append(phase)
    for error in errors:
        if (not isinstance(error, dict) or error.get("error_type") != "GeminiWorkerError"
                or type(error.get("raw_item_id")) is not int or error["raw_item_id"] <= 0
                or error.get("error_phase") not in ("http_error_429", "http_error_5xx")):
            return False
        expected.append(error["error_phase"])
    failures: list[str] = []
    audit_failure = False
    for call in calls:
        if not isinstance(call, dict):
            return False
        if call.get("status") == "completed" and not call.get("error_phase"):
            continue
        if (call.get("provider") != "gemini" or call.get("status") != "failed"
                or call.get("error_phase") not in ("http_error_429", "http_error_5xx")
                or (call.get("task") == "batch_preselect") != (bool(phase) and not failures)):
            return False
        if call.get("task") == "audit_rejection":
            if (audit_failure or call["error_phase"] != "http_error_5xx"
                    or hosted.get("status") != "processed" or not _closed_audit(report, materials)):
                return False
            audit_failure = True
        else:
            failures.append(call["error_phase"])
    if audit_failure != bool(report.get("deferred_audit_ids")):
        return False
    if not failures or failures != expected:
        return False
    if failures in (["http_error_5xx"], ["http_error_5xx"] * 2):
        return quota is None and not report.get("quota_deferred_count")
    if audit_failure or failures != ["http_error_429"] or not quota:
        return False
    # Длительность и координаты лимита уже проверены safe_quota. Не пробуем
    # снова при суточном лимите, неизвестном периоде или отсутствии срока.
    reports = quota["reports"]
    return (len(reports) == 1 and 0 < reports[0].get("retry_seconds", 0) <= 600
            and all(limit["period"] == "minute" and limit.get("limit") != 0
                    for limit in reports[0].get("limits", [])))
