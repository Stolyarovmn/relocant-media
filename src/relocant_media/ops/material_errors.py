"""Bounded diagnostics for one editorial item. No exception text or model payloads."""

import json
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from relocant_media.ai.diagnostics import (
    AI_PHASES,
    REVIEW_FORMAT_CODES,
    ReviewEvidenceChanged,
    review_format_summary,
)
from relocant_media.ai.gemini_process import GeminiWorkerError
from relocant_media.ai.provider import StructuredOutputError


def lifecycle_at_error(data: object) -> dict[str, Any]:
    """Allowlisted ledger snapshot at primary failure, before any hosted GPT claim."""
    if not isinstance(data, dict):
        return {}
    result: dict[str, Any] = {}
    for key in ("attempts", "fallback_attempts", "audit_attempts", "flight_review_attempts"):
        value = data.get(key)
        if type(value) is int and 0 <= value <= 3:
            result[key] = value
    if data.get("state") in ("waiting", "waiting_fallback", "processing", "blocked", "published"):
        result["state"] = data["state"]
    if data.get("reason") in (
        "attempt_budget_exhausted", "primary_attempt_budget_exhausted", "processing_error",
        "fallback_attempt_failed", "fallback_deadline_exceeded", "material_deadline_exceeded",
        "source_or_evidence_changed", "separate_publication_approval_required",
        "delivery_reconciliation_required", "rejection_audit_error",
    ):
        result["reason"] = data["reason"]
    return {"lifecycle_at_error": result} if result else {}


def material_failure(error: Exception) -> dict[str, Any]:
    frame = error.__traceback__
    while frame is not None and frame.tb_next is not None:
        frame = frame.tb_next
    site = (f"{Path(frame.tb_frame.f_code.co_filename).name}:{frame.tb_lineno}"
            if frame is not None else "unknown")
    result: dict[str, Any] = {"error_type": type(error).__name__, "error_site": site}
    phase = getattr(error, "phase", None)
    if isinstance(phase, str) and phase in AI_PHASES:
        result["error_phase"] = phase
    if (type(error) is StructuredOutputError
            and isinstance(error.__cause__, (ValidationError, json.JSONDecodeError))):
        result["scope"] = "material_format"
        if (error.stage in ("independent_facts", "independent_utility")
                and isinstance(error.__cause__, ValidationError)):
            issues = error.__cause__.errors(
                include_url=False, include_context=False, include_input=False)
            code = issues[0]["type"] if issues else "other"
            result.update(review_format_summary({
                "stage": error.stage, "code": code if code in REVIEW_FORMAT_CODES else "other",
            }))
    elif type(error) is ReviewEvidenceChanged:
        result["scope"] = "evidence_changed"
    elif (type(error) is GeminiWorkerError and error.invalid_response
          and error.phase == "http_body_received" and error.call_started_at and not error.quota):
        # A bad worker response is only a candidate. The scheduler must also confirm
        # that the same model subsequently returned a valid response for another call.
        result.update(scope="gemini_response", call_started_at=error.call_started_at)
    elif (type(error) is GeminiWorkerError and error.phase == "http_error_5xx"
          and error.call_started_at and not error.quota):
        result.update(scope="gemini_5xx", call_started_at=error.call_started_at)
    return result


def local_validation_failure(row: dict[str, Any]) -> bool:
    return (row.get("error_type"), row.get("scope")) in (
        ("StructuredOutputError", "material_format"),
        ("ReviewEvidenceChanged", "evidence_changed"),
    ) and not row.get("error_phase")


def isolated_material_error(report: dict[str, Any]) -> int | None:
    """One failed ID and at least one independent completed item."""
    errors = report.get("processing_errors")
    processed = report.get("processed_raw_item_ids")
    if (not isinstance(errors, list) or len(errors) != 1 or not isinstance(errors[0], dict)
            or not isinstance(processed, list) or not processed
            or not all(type(i) is int and i > 0 for i in processed)):
        return None
    error = errors[0]
    raw_id = error.get("raw_item_id")
    if type(raw_id) is not int or raw_id <= 0 or raw_id in processed:
        return None
    if local_validation_failure(error) or (
        error.get("error_type") == "GeminiWorkerError"
        and (error.get("scope"), error.get("error_phase")) in (
            ("gemini_response", "http_body_received"), ("gemini_5xx", "http_error_5xx"))
        and isinstance(error.get("call_started_at"), str) and error["call_started_at"]
    ):
        return raw_id
    return None


def _later_same_task(failed: dict[str, Any], success: dict[str, Any]) -> bool:
    # Parallel reviews may finish out of order. Require a new request after the failure.
    task = failed.get("task")
    duration = failed.get("duration_seconds")
    if (not isinstance(task, str) or not task or task != success.get("task")
            or not isinstance(duration, (int, float)) or isinstance(duration, bool)
            or not 0 <= duration <= 86400):
        return False
    try:
        start = datetime.fromisoformat(failed["occurred_at"])
        later = datetime.fromisoformat(success["occurred_at"])
        # Durations in the call log are rounded to milliseconds.
        return (start.tzinfo is not None and later.tzinfo is not None
                and (later - start).total_seconds() > duration + 0.001)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def recovered_response(error: dict[str, Any], calls: object) -> bool:
    """Do not bypass a second failure, an incomplete audit or a provider outage."""
    if not isinstance(calls, list) or not calls or len(calls) >= 200:
        return False
    failed: dict[str, Any] | None = None
    recovered = False
    for call in calls:
        if not isinstance(call, dict):
            return False
        if call.get("status") == "completed" and not call.get("error_phase"):
            if (failed and call.get("provider") == "gemini"
                    and call.get("model") == failed["model"]
                    and (error["scope"] != "gemini_5xx" or _later_same_task(failed, call))):
                recovered = True
            continue
        if (failed or call.get("status") != "failed" or call.get("provider") != "gemini"
                or call.get("error_phase") != error["error_phase"]
                or call.get("occurred_at") != error.get("call_started_at")
                or not isinstance(call.get("model"), str) or not call["model"]):
            return False
        failed = call
    return recovered


def recovered_rank_index(report: dict[str, Any], calls: list[Any]) -> int | None:
    """Пара запросов первой оценки. Сверяем только первый сбой всего прохода."""
    stamp = report.get("recovered_rank_at")
    if (not isinstance(stamp, str) or not stamp or "recovered_claims_at" in report
            or report.get("submissions_only") or not 2 <= len(calls) < 200
            or not all(isinstance(row, dict) for row in calls)
            or sum(row.get("occurred_at") == stamp for row in calls) != 1):
        return None
    for index, failed in enumerate(calls[:-1]):
        if failed.get("status") == "completed" and not failed.get("error_phase"):
            continue
        retry = calls[index + 1]
        if (failed.get("status") == "failed" and failed.get("occurred_at") == stamp
                and failed.get("task") == "rank" and failed.get("error_phase") == "http_error_5xx"
                and failed.get("provider") == retry.get("provider") == "gemini"
                and not failed.get("quota") and not retry.get("quota")
                and isinstance(failed.get("model"), str) and failed["model"]
                and retry.get("model") == failed["model"]
                and retry.get("status") == "completed" and not retry.get("error_phase")
                and _later_same_task(failed, retry) and failed["duration_seconds"] <= 10):
            return index
        break
    return None


def recovered_comparison(report: dict[str, Any], calls: list[Any]) -> bool:
    """Ровно один подтверждённый повтор сравнения после быстрого 5xx."""
    batch = report.get("batch_preselection")
    if (not isinstance(batch, dict) or batch.get("status") != "ranked"
            or batch.get("retry_reason") != "http_error_5xx" or batch.get("retry_block")
            or type(batch.get("submitted_count")) is not int
            or not 1 <= batch["submitted_count"] <= 30
            or not 2 <= len(calls) < 200 or not all(isinstance(row, dict) for row in calls)):
        return False
    first, retry = calls[:2]
    return (first.get("provider") == retry.get("provider") == "gemini"
            and first.get("task") == retry.get("task") == "batch_preselect"
            and isinstance(first.get("model"), str) and first["model"] == retry.get("model")
            and bool(first["model"]) and first.get("status") == "failed"
            and first.get("error_phase") == "http_error_5xx"
            and retry.get("status") == "completed" and not retry.get("error_phase")
            and not first.get("quota") and not retry.get("quota")
            and _later_same_task(first, retry) and first["duration_seconds"] <= 10)


def recovered_claims(report: dict[str, Any], calls: object) -> bool:
    """Повтор самой операции завершён внутри первичного разбора той же карточки."""
    stamp = report.get("recovered_claims_at")
    processed = report.get("processed_raw_item_ids")
    if (not isinstance(stamp, str) or not stamp or report.get("processing_errors") != []
            or report.get("submissions_only") or report.get("scope_limited")
            or not isinstance(processed, list) or not processed
            or not all(type(i) is int and i > 0 for i in processed)
            or not isinstance(calls, list) or not 2 <= len(calls) < 200):
        return False
    found = False
    for index, call in enumerate(calls):
        if not isinstance(call, dict):
            return False
        if call.get("status") == "completed" and not call.get("error_phase"):
            continue
        if (found or index + 1 == len(calls) or call.get("status") != "failed"
                or call.get("occurred_at") != stamp or call.get("provider") != "gemini"
                or call.get("task") != "claims" or call.get("error_phase") != "http_error_5xx"
                or not isinstance(call.get("model"), str) or not call["model"]):
            return False
        following = calls[index + 1]
        if (not isinstance(following, dict) or following.get("provider") != "gemini"
                or following.get("model") != call["model"]
                or not _later_same_task(call, following) or call["duration_seconds"] > 10):
            return False
        found = True
    return found


def _closed_citation_blocks(materials: list[Any], calls: list[Any]) -> bool:
    """Резерв последовательно обработал только отказы из-за неподтверждённых цитат."""
    # Идентификаторы проверены в resolved_by_reserve. Смешанную пачку без
    # однозначного соответствия вызовов каждой карточке не интерпретируем.
    if (len({row["raw_item_id"] for row in materials}) != len(materials)
            or any(row["raw_item_id"] <= 0 or row.get("status") != "blocked"
                   or row.get("reason") != "ungrounded_citation"
                   or row.get("lifecycle_state") != "blocked"
                   or row.get("lifecycle_reason") != "separate_publication_approval_required"
                   for row in materials)):
        return False
    # На этом пути нет кэша GPT. Каждому решению соответствуют одна оценка
    # и две неудачные проверки привязки цитат к источнику.
    expected = ["rank", "claims", "claims"] * len(materials)
    reserve = [c for c in calls if c.get("provider") == "openai"]
    if (reserve != calls[-len(expected):] or [c.get("task") for c in reserve] != expected
            or not isinstance(reserve[0].get("model"), str) or not reserve[0]["model"]
            or any(c.get("model") != reserve[0]["model"] or c.get("status") != "completed"
                   or c.get("error_phase") for c in reserve)):
        return False
    failure = next((c for c in calls if c.get("provider") == "gemini"
                    and c.get("error_phase") == "http_error_5xx"), None)
    if not failure or not _later_same_task(failure, reserve[0]):
        return False
    try:
        stamps = [datetime.fromisoformat(c["occurred_at"]) for c in reserve]
        return all(a < b for a, b in pairwise(stamps))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def reserve_audit_scheduled(row: dict[str, Any]) -> bool:
    """Решение сохранено для независимой проверки, резерв повторять нельзя."""
    return (row.get("settled_for_queue") is True
            and row.get("status") == "skipped" and row.get("reason") == "ranking_rejected"
            and row.get("lifecycle_state") == "waiting"
            and row.get("lifecycle_reason") == "rejection_requires_audit")


def resolved_by_reserve(hosted: dict[str, Any], raw_id: int, calls: list[Any]) -> bool:
    """After a 5xx require an audited, committed decision for this exact item."""
    count = hosted.get("model_calls")
    materials = hosted.get("materials")
    if (hosted.get("status") != "processed" or type(count) is not int or count < 1
            or count != sum(call.get("provider") == "openai" and call.get("status") == "completed"
                            for call in calls if isinstance(call, dict))
            or not isinstance(materials, list)):
        return False
    matches = []
    for row in materials:
        if (not isinstance(row, dict) or type(row.get("raw_item_id")) is not int
                or row.get("status") not in ("ready", "human_review", "blocked", "skipped")):
            return False
        if row["raw_item_id"] == raw_id:
            matches.append((row["status"], row.get("lifecycle_state"), row.get("lifecycle_reason")))
    if len(matches) != 1:
        return False
    if matches[0] == ("skipped", "waiting", "rejection_requires_audit"):
        return any(row["raw_item_id"] == raw_id and reserve_audit_scheduled(row)
                   for row in materials)
    if matches[0] == ("blocked", "blocked", "separate_publication_approval_required"):
        return _closed_citation_blocks(materials, calls)
    if matches[0] == ("skipped", "blocked", "separate_publication_approval_required"):
        # При отказе на оценке темы запрет категории фиксируется раньше общей
        # причины отказа. Только однозначная связь единственного вызова резерва
        # с этой карточкой позволяет продолжить обработку остальных материалов.
        if (len(materials) != 1 or count != 1
                or materials[0].get("reason") != "ranking_rejected"):
            return False
        failure = next((call for call in calls if call.get("provider") == "gemini"
                        and call.get("error_phase") == "http_error_5xx"), None)
        return bool(failure and failure.get("task") == "rank" and any(
            call.get("provider") == "openai" and call.get("status") == "completed"
            and not call.get("error_phase") and _later_same_task(failure, call) for call in calls
        ))
    return matches[0] in (
        ("human_review", "blocked", "separate_publication_approval_required"),
        ("human_review", "waiting", "waiting_for_owner_approval"),
        ("ready", "ready", "reviewed_ready"),
        ("skipped", "blocked", "fallback_editorial_rejection"),
        ("blocked", "blocked", "fallback_editorial_rejection"),
    )
