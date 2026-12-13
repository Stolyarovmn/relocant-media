"""Bounded diagnostics for one editorial item. No exception text or model payloads."""

import json
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from relocant_media.ai.diagnostics import AI_PHASES, ReviewEvidenceChanged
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
    elif type(error) is ReviewEvidenceChanged:
        result["scope"] = "evidence_changed"
    elif (type(error) is GeminiWorkerError and error.invalid_response
          and error.phase == "http_body_received" and error.call_started_at and not error.quota):
        # A bad worker response is only a candidate. The scheduler must also confirm
        # that the same model subsequently returned a valid response for another call.
        result.update(scope="gemini_response", call_started_at=error.call_started_at)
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
        error.get("error_type") == "GeminiWorkerError" and error.get("scope") == "gemini_response"
        and error.get("error_phase") == "http_body_received"
        and isinstance(error.get("call_started_at"), str) and error["call_started_at"]
    ):
        return raw_id
    return None


def recovered_response(error: dict[str, Any], calls: object) -> bool:
    """Do not bypass a second failure, an incomplete audit or a provider outage."""
    if not isinstance(calls, list) or not calls or len(calls) >= 200:
        return False
    failed_model = None
    recovered = False
    for call in calls:
        if not isinstance(call, dict):
            return False
        if call.get("status") == "completed" and not call.get("error_phase"):
            if (failed_model and call.get("provider") == "gemini"
                    and call.get("model") == failed_model):
                recovered = True
            continue
        if (failed_model or call.get("status") != "failed" or call.get("provider") != "gemini"
                or call.get("error_phase") != "http_body_received"
                or call.get("occurred_at") != error.get("call_started_at")
                or not isinstance(call.get("model"), str) or not call["model"]):
            return False
        failed_model = call["model"]
    return recovered
