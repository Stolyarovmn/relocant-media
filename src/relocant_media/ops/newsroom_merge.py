"""Merge a public runtime projection into a fresh catalog without changing its observation date."""
from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from relocant_media.ai.diagnostics import AI_PHASES
from relocant_media.bot.transport import DELIVERY_FAILURES
from relocant_media.ops.public_observations import public_coverage
from relocant_media.services.daily_brief import public_daily_brief
from relocant_media.services.editorial_flow import public_editorial_flow
from relocant_media.services.kpi import public_kpi
from relocant_media.services.newsroom_control import public_delivery_checks

GPT_DECISIONS = ("ready", "human_review", "blocked", "skipped", "failed", "waiting", "unknown")
_GPT_STATUSES = (
    "not_configured", "no_pending_candidates", "provider_unavailable",
    "budget_or_provider_unavailable", "provider_quota_exceeded", "no_valid_candidates",
    "processed", "failed",
)


def public_hosted_fallback(value: object) -> dict[str, Any] | None:
    """Только исход прохода и счётчики. Поля материалов остаются в закрытом отчёте."""
    if not isinstance(value, dict) or value.get("status") not in _GPT_STATUSES:
        return None
    result = {"status": value["status"]}
    if value["status"] == "budget_or_provider_unavailable":
        if value.get("stop_reason") in ("call_budget", "time_budget", "provider_unavailable"):
            result["stop_reason"] = value["stop_reason"]
        pending = value.get("not_started_count")
        if type(pending) is int and pending >= 0:
            result["not_started_count"] = pending
    calls = value.get("model_calls")
    if type(calls) is int and calls >= 0:
        result["model_calls"] = calls
    deadline = value.get("first_respond_by")
    if isinstance(deadline, str) and result.get("not_started_count"):
        try:
            stamp = datetime.fromisoformat(deadline)
        except ValueError:
            pass
        else:
            if stamp.tzinfo is not None:
                result["first_respond_by"] = stamp.astimezone(UTC).isoformat()
    decisions = value.get("decisions")
    if isinstance(decisions, dict):
        result["decisions"] = {
            key: decisions[key] for key in GPT_DECISIONS
            if type(decisions.get(key)) is int and decisions[key] > 0
        }
    return result


def safe_ai_phase(value: Any) -> str | None:
    return value if isinstance(value, str) and value in AI_PHASES else None


def rows(value: Any, keys: tuple[str, ...]) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("snapshot rows must be a list")
    return [{key: row.get(key) for key in keys} for row in value if isinstance(row, dict)]


def merge(catalog: dict[str, Any], runtime: dict[str, Any]) -> dict[str, Any]:
    if (runtime.get("schema_version") != 1 or runtime.get("mode") != "public_read_only"
            or not isinstance(runtime.get("cities"), list)):
        raise ValueError("unsupported runtime snapshot")
    attempt = runtime.get("last_attempt")
    if isinstance(attempt, dict):
        catalog["last_attempt"] = {key: attempt.get(key) for key in (
            "status", "mode", "run_id", "run_attempt", "observed_at", "projection",
        )}
    for city in catalog["cities"]:
        recorded = next((item for item in runtime["cities"] if item.get("id") == city["id"]), None)
        if recorded is None:
            continue
        # Older exporters marked empty cities as available merely because the
        # Belgrade database was readable. Require a city-specific observation.
        runtime_sources = recorded.get("sources", [])
        source_count = recorded.get("runtime_source_count")
        event_count = recorded.get("total_events")
        has_runtime = ((type(source_count) is int and source_count > 0)
                       or (type(event_count) is int and event_count > 0)
                       or any(row.get("runtime_enabled") is not None for row in runtime_sources)
                       or bool(recorded.get("items")) or bool(recorded.get("runs"))
                       or bool(recorded.get("ai_usage")))
        if recorded.get("runtime_status") == "available" and not has_runtime:
            continue
        # Ignore unknown top-level and per-city fields; catalog definitions come from main.
        for key in ("runtime_status", "observed_at", "counts", "total_events", "returned_events",
                    "items", "runs", "ai_usage", "last_cycle", "runtime_source_count"):
            if key in recorded:
                city[key] = recorded[key]
        if "kpi" in recorded:
            city["kpi"] = public_kpi(recorded["kpi"])
        if "daily_brief" in recorded:
            city["daily_brief"] = public_daily_brief(recorded["daily_brief"])
        if "delivery_checks" in recorded:
            city["delivery_checks"] = public_delivery_checks(recorded["delivery_checks"])
        if "editorial_flow" in recorded:
            city["editorial_flow"] = public_editorial_flow(
                recorded["editorial_flow"], {source["id"] for source in city["sources"]},
            )
        if city.get("items") is not None:
            city["items"] = rows(city["items"], (
                "event_key", "state", "reason_code", "raw_item_ids", "published_at",
                "review_status", "delivery_status", "post_id", "telegram_message_id",
                "editorial_rule_version", "source_revision_count", "title", "source_id",
                "discovered_by", "editor_model", "reviews",
                "published_at_precision", "delivery_failure",
                "url",
            ))
            for event in city["items"]:
                failure = event.get("delivery_failure")
                if (event.get("delivery_status") != "uncertain"
                        or not isinstance(failure, str) or failure not in DELIVERY_FAILURES):
                    event.pop("delivery_failure", None)
                event["reviews"] = rows(event.get("reviews", []), (
                    "role", "verdict", "score", "reviewed_at", "live_source_checked",
                )) or []
        city["runs"] = rows(city.get("runs"), (
            "id", "status", "started_at", "finished_at", "error_type",
        ))
        city["ai_usage"] = rows(city.get("ai_usage"), (
            "provider", "model", "task", "status", "occurred_at", "input_tokens", "output_tokens",
        ))
        cycle = city.get("last_cycle")
        if isinstance(cycle, dict):
            safe_cycle: dict[str, Any] = {
                key: cycle.get(key) for key in ("status", "observed_at", "error_type")
            }
            if cycle.get("queue_only") is True:
                safe_cycle["queue_only"] = True
            error_count = cycle.get("processing_error_count")
            safe_cycle["processing_error_count"] = (
                error_count if type(error_count) is int and error_count >= 0 else None)
            fallback = cycle.get("fallback_required")
            safe_cycle["fallback_required"] = fallback if isinstance(fallback, bool) else None
            run_id = cycle.get("run_id")
            if type(run_id) is int and run_id > 0:
                safe_cycle["run_id"] = run_id
            if hosted := public_hosted_fallback(cycle.get("hosted_gpt_fallback")):
                safe_cycle["hosted_gpt_fallback"] = hosted
            safe_cycle["ai_calls"] = rows(cycle.get("ai_calls", []), (
                "provider", "model", "task", "status", "occurred_at", "duration_seconds",
                "error_phase",
            ))
            for call in safe_cycle["ai_calls"] or []:
                phase = safe_ai_phase(call.get("error_phase"))
                if phase is None:
                    call.pop("error_phase", None)
                else:
                    call["error_phase"] = phase
            safe_cycle["messenger_coverage"] = public_coverage(
                cycle.get("messenger_coverage"), city["sources"])
            jev = cycle.get("jev")
            safe_cycle["jev"] = None
            if isinstance(jev, dict):
                safe_cycle["jev"] = {key: jev.get(key) for key in (
                    "status", "mode", "decision_effect", "evaluated", "model",
                )}
                safe_cycle["jev"]["signals"] = rows(jev.get("signals", []), (
                    "raw_item_id", "local_relevance_probability", "practical_value_probability",
                ))
            city["last_cycle"] = safe_cycle
        by_id = {source["id"]: source for source in recorded.get("sources", [])}
        for source in city["sources"]:
            old = by_id.get(source["id"])
            if old:
                source["runtime_enabled"] = old.get("runtime_enabled")
    return catalog


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--runtime", required=True, type=Path)
    args = parser.parse_args()
    catalog = json.loads(args.catalog.read_text())
    runtime = json.loads(args.runtime.read_text())
    args.catalog.write_text(json.dumps(merge(catalog, runtime), ensure_ascii=False, indent=2),
                           encoding="utf-8")


if __name__ == "__main__":
    main()
