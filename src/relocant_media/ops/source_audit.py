"""Audit registered sources without database, model calls or Telegram access."""

import argparse
import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from relocant_media.collectors.base import ArticleBatchError, RawItem
from relocant_media.collectors.euprava_service import EupravaServiceUnavailable
from relocant_media.collectors.factory import build_collector
from relocant_media.collectors.news_discovery import (
    NEWS_DISCOVERY_REGISTRY,
    collect_news_feed,
    load_verified_news_feeds,
)
from relocant_media.collectors.rhmz_forecast import collect_weather
from relocant_media.collectors.tls import (
    MISSING_INTERMEDIATE_HINT,
    is_missing_intermediate,
    source_ssl_context,
)
from relocant_media.domain.freshness import freshness_decision
from relocant_media.ops.source_silence import update_source_silence
from relocant_media.sources.registry import SourceConfig, load_source_registry

_TRANSPORT_ATTEMPTS = 3
_TRANSPORT_RETRY_DELAYS = (1.0, 3.0)
_MAX_ERROR_MESSAGE = 240


def _error_message(error: BaseException) -> str:
    """Keep CI diagnostics bounded and single-line; collector messages must be static/contextual."""
    return " ".join(str(error).split())[:_MAX_ERROR_MESSAGE]


async def _collect_with_transport_retry(
    source: SourceConfig,
    client: httpx.AsyncClient,
) -> tuple[list[RawItem], list[dict[str, str]], int, str | None, int]:
    """Retry bounded transport failures; extraction/data errors remain immediate."""
    for attempt in range(1, _TRANSPORT_ATTEMPTS + 1):
        collector = build_collector(source, client)
        try:
            items = await collector.collect()
            failures = getattr(collector, "item_failures", [])
            return (
                items, failures, attempt, getattr(collector, "empty_reason", None),
                getattr(collector, "skipped_video_only", 0),
            )
        except httpx.TransportError:
            if attempt >= _TRANSPORT_ATTEMPTS:
                raise
            await asyncio.sleep(_TRANSPORT_RETRY_DELAYS[attempt - 1])
    raise AssertionError("unreachable")


async def audit_sources(
    directory: Path,
    *,
    online: bool = False,
    source_ids: tuple[str, ...] = (),
    check_belgrade_weather: bool = False,
    check_news_discovery: bool = False,
    silence_state: Path | None = None,
) -> dict[str, Any]:
    sources = load_source_registry(directory)
    if source_ids:
        if set(source_ids) - {source.id for source in sources}:
            raise ValueError("unknown source id")
        sources = tuple(source for source in sources if source.id in source_ids)

    rows = []
    async with httpx.AsyncClient(
        timeout=25, trust_env=False, verify=source_ssl_context(),
    ) as client:
        for source in sources:
            row: dict[str, Any] = {
                "id": source.id,
                "name": source.name,
                "url": str(source.url),
                "type": source.source_type,
                "strategy": source.extraction.strategy,
                "auto_publish": source.policy.auto_publish,
                "status": ("configured" if source.extraction.status == "active"
                           else "disabled" if source.extraction.status == "inactive"
                           else "planned"),
            }
            if source.extraction.status != "active" and source.extraction.inactive_reason:
                row["inactive_reason"] = source.extraction.inactive_reason
            if row["status"] == "configured" and online:
                try:
                    items, item_failures, attempts, empty_reason, skipped_video_only = (
                        await _collect_with_transport_retry(source, client)
                    )
                    now = datetime.now(UTC)
                    fresh = [
                        item
                        for item in items
                        if freshness_decision(
                            item.title,
                            item.body,
                            item.published_at,
                            now,
                            published_at_precision=item.published_at_precision,
                        ).action
                        == "keep"
                    ]
                    row.update(
                        status="ok" if fresh else "empty",
                        fetched_items=len(items),
                        fresh_items=len(fresh),
                        attempts=attempts,
                        examples=[
                            {
                                "title": item.title,
                                "url": item.url,
                                "published_at": (
                                    item.published_at.isoformat() if item.published_at else None
                                ),
                            }
                            for item in fresh[:2]
                        ],
                    )
                    row["item_failures"] = item_failures
                    if skipped_video_only:
                        row["skipped_video_only"] = skipped_video_only
                    if item_failures:
                        row["status"] = "partial"
                    elif not fresh:
                        if any(item.published_at is None or item.published_at.tzinfo is None
                               for item in items):
                            row["empty_reason"] = "publication_date_unknown"
                        elif items or empty_reason:
                            row["empty_reason"] = "empty_fresh" if items else empty_reason
                except httpx.TransportError as error:
                    row.update(
                        status="transport_error",
                        error_type=type(error).__name__,
                        error_message=_error_message(error),
                        attempts=_TRANSPORT_ATTEMPTS,
                    )
                    if is_missing_intermediate(error):
                        row["tls_hint"] = MISSING_INTERMEDIATE_HINT
                except Exception as error:
                    row.update(
                        status="error",
                        error_type=type(error).__name__,
                        error_message=_error_message(error),
                    )
                    if isinstance(error, EupravaServiceUnavailable) or isinstance(
                        error.__cause__, EupravaServiceUnavailable
                    ):
                        row["provider_reason"] = "service_unavailable_page"
                    if isinstance(error, ArticleBatchError):
                        row["item_failures"] = error.item_failures
                    if isinstance(error, httpx.HTTPStatusError):
                        row["http_status"] = error.response.status_code
            rows.append(row)
        weather = (await collect_weather(client, datetime.now(UTC))).statuses() if (
            online and check_belgrade_weather
        ) else None
        discovery_rows: list[dict[str, Any]] = []
        if online and check_news_discovery:
            for feed in load_verified_news_feeds(NEWS_DISCOVERY_REGISTRY):
                observation: dict[str, Any] = {}
                try:
                    await collect_news_feed(feed, client, observation=observation)
                except (httpx.HTTPError, ValueError):
                    pass
                discovery_rows.append(observation)

    checked_at = datetime.now(UTC)
    silence_saved = (
        update_source_silence(rows, silence_state, checked_at)
        if online and silence_state is not None else None
    )
    return {
        "checked_at": checked_at.isoformat(),
        "online": online,
        "ai_calls": 0,
        "sources": rows,
        "active_count": sum(row["status"] not in {"planned", "disabled"} for row in rows),
        "disabled_count": sum(row["status"] == "disabled" for row in rows),
        "working_count": sum(row["status"] in {"ok", "empty", "partial"} for row in rows),
        "partial_count": sum(row["status"] == "partial" for row in rows),
        "transport_error_count": sum(row["status"] == "transport_error" for row in rows),
        "error_count": sum(row["status"] == "error" for row in rows),
        **({"weather_sources": weather} if weather is not None else {}),
        **({"news_discovery_feeds": discovery_rows} if online and check_news_discovery else {}),
        **({"silence_history_saved": silence_saved} if silence_saved is not None else {}),
    }


def source_health_exit_code(
    result: dict[str, Any],
    *,
    fail_on_error: bool = False,
    fail_on_partial: bool = False,
    fail_on_transport: bool = False,
    require_active: bool = False,
) -> int:
    """Return a CI-friendly exit code without changing audit result semantics."""
    active_count = result.get("active_count", 0)
    error_count = result.get("error_count", 0)
    partial_count = result.get("partial_count", 0)
    transport_error_count = result.get("transport_error_count", 0)

    if require_active and (not isinstance(active_count, int) or active_count <= 0):
        return 1
    if fail_on_error and (not isinstance(error_count, int) or error_count > 0):
        return 1
    if fail_on_partial and (not isinstance(partial_count, int) or partial_count > 0):
        return 1
    if fail_on_transport and (
        not isinstance(transport_error_count, int) or transport_error_count > 0
    ):
        return 1
    return 0


def render_source_health_markdown(result: dict[str, Any]) -> str:
    """Render a compact Actions summary without relying on artifact storage."""
    lines = [
        "## Source health",
        "",
        f"- checked_at: `{result.get('checked_at', 'unknown')}`",
        f"- active: **{result.get('active_count', 0)}**",
        f"- working: **{result.get('working_count', 0)}**",
        f"- partial: **{result.get('partial_count', 0)}**",
        f"- transport errors: **{result.get('transport_error_count', 0)}**",
        f"- extraction/protocol errors: **{result.get('error_count', 0)}**",
    ]
    if result.get("silence_history_saved") is False:
        lines.append("- Историю проверок источников не удалось сохранить.")
    lines.extend(
        f"- {row['status']} `{row.get('id')}` — {row.get('inactive_reason', 'причина не указана')}"
        for row in result.get("sources", []) if row.get("status") in {"planned", "disabled"}
    )
    lines.extend((
        "",
        "| Source | Status | Fresh | Details |",
        "|---|---|---:|---|",
    ))
    for row in result.get("sources", []):
        if row.get("status") in {"planned", "disabled"}:
            continue
        details = ""
        if row.get("status") in {"error", "transport_error"}:
            details = str(row.get("error_type", "error"))
            message = str(row.get("error_message", "")).strip()
            if message:
                details += f": {message}"
            if row.get("attempts", 1) > 1:
                details += f" after {row['attempts']} attempts"
            if row.get("provider_reason") == "service_unavailable_page":
                details += " (портал вернул страницу недоступности услуги)"
            if row.get("tls_hint"):
                details += f" ({row['tls_hint']})"
        elif row.get("status") == "partial":
            if row.get("health_reason"):
                details = f"{row['health_reason']}, {row['empty_reason']}"
            else:
                details = f"item_failures={len(row.get('item_failures', []))}"
        else:
            parts = []
            if row.get("empty_reason"):
                parts.append(str(row["empty_reason"]))
                if row.get("fetched_items"):
                    parts.append(f"fetched={row['fetched_items']}")
            if row.get("attempts", 1) > 1:
                parts.append(f"attempts={row['attempts']}")
            details = ", ".join(parts)
        if skipped := row.get("skipped_video_only"):
            details += (", " if details else "") + f"пропущено видео без анонса: {skipped}"
        if "silence_hours" in row:
            details += (f", тишина {row['silence_hours']} ч с `{row['silence_since']}`"
                        f", порог {row['silence_warning_days']} дн.")
        lines.append(
            "| {id} | {status} | {fresh} | {details} |".format(
                id=row.get("id", "unknown"),
                status=row.get("status", "unknown"),
                fresh=row.get("fresh_items", "-"),
                details=details,
            )
        )
    if weather := result.get("weather_sources"):
        lines.extend((
            "", "## Погода в утренней сводке", "",
            f"- РХМЗ: `{weather['rhmz_forecast']}`",
            f"- MeteoAlarm: `{weather['meteoalarm']}`",
        ))
    if "news_discovery_feeds" in result:
        lines.extend((
            "", "## Новостные ленты для поиска поводов", "",
            "| Источник | Состояние | Свежие | Ошибки записей |",
            "|---|---|---:|---:|",
        ))
        for feed in result["news_discovery_feeds"]:
            lines.append("| {source_id} | {status} | {fresh} | {errors} |".format(
                source_id=feed["source_id"], status=feed["status"],
                fresh=feed.get("fresh_items", "-"), errors=len(feed["item_failures"]),
            ))
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=Path, default=Path("cities/belgrade/sources"))
    parser.add_argument("--online", action="store_true")
    parser.add_argument("--source-id", action="append", default=[])
    parser.add_argument("--check-belgrade-weather", action="store_true")
    parser.add_argument("--check-news-discovery", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--silence-state", type=Path)
    parser.add_argument("--fail-on-error", action="store_true")
    parser.add_argument("--fail-on-partial", action="store_true")
    parser.add_argument("--fail-on-transport", action="store_true")
    parser.add_argument("--require-active", action="store_true")
    args = parser.parse_args()

    result = asyncio.run(
        audit_sources(
            args.sources,
            online=args.online,
            source_ids=tuple(args.source_id),
            check_belgrade_weather=args.check_belgrade_weather,
            check_news_discovery=args.check_news_discovery,
            silence_state=args.silence_state,
        )
    )
    if args.output:
        args.output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if args.summary:
        args.summary.write_text(render_source_health_markdown(result), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    if result.get("silence_history_saved") and (output_path := os.environ.get("GITHUB_OUTPUT")):
        with Path(output_path).open("a", encoding="utf-8") as output:
            output.write("silence_history_saved=true\n")

    exit_code = source_health_exit_code(
        result,
        fail_on_error=args.fail_on_error,
        fail_on_partial=args.fail_on_partial,
        fail_on_transport=args.fail_on_transport,
        require_active=args.require_active,
    )
    if exit_code:
        raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
