"""Разовый опыт с открытыми лентами СМИ. Без редакционной базы и публикаций."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from relocant_media.ai.jev import jev_enabled
from relocant_media.ai.jev_media import MAX_ITEMS, MEDIA_MODEL, _excerpt, evaluate
from relocant_media.collectors.venue_feed import VenueFeedCollector
from relocant_media.sources.registry import SourceConfig, load_source_registry

_FEEDS = frozenset({"media_danas", "media_n1_srbija", "media_nova", "media_rts"})


def _approved(source: SourceConfig) -> bool:
    return (source.id in _FEEDS and source.ownership == "media"
            and source.source_type == "news_media" and source.policy.auto_publish
            and not source.policy.high_risk and source.extraction.strategy == "venue_feed"
            and source.extraction.status == "active" and bool(source.extraction.feed_url))


async def _sample(source: SourceConfig, client: httpx.AsyncClient) -> list[dict[str, str]]:
    if not _approved(source):
        return []
    collector = VenueFeedCollector(source, client)
    result: list[dict[str, str]] = []
    try:
        async with asyncio.timeout(35):
            entries = await collector._entries()
            now = datetime.now(UTC)
            for entry in entries[:10]:
                if (not entry.published_at
                        or not now - timedelta(days=1) <= entry.published_at <= now):
                    continue
                try:
                    article = await collector._collect_article(entry.url, entry, require_page=True)
                except (ValueError, httpx.HTTPError, TimeoutError):
                    continue
                if (article.source_id != source.id or not article.published_at
                        or not now - timedelta(days=1) <= article.published_at <= now):
                    continue
                title, lead = _excerpt(article.title, 160), _excerpt(article.body, 280)
                if title and lead:
                    result.append({"title": title, "lead": lead})
                if len(result) == MAX_ITEMS // len(_FEEDS):
                    break
    except (ValueError, httpx.HTTPError, TimeoutError):
        pass
    return result


def _evaluate(items: list[dict[str, str]]) -> dict[str, Any]:
    if not 2 <= len(items) <= MAX_ITEMS:
        return {"status": "insufficient_sample"}
    stats, _ = evaluate(items)
    return {"model": MEDIA_MODEL, **stats}


async def trial() -> dict[str, Any]:
    if not jev_enabled():
        return {"status": "disabled"}
    if not os.getenv("TYPESAFE_API_KEY", "").strip():
        return {"status": "missing_api_key"}
    sources = load_source_registry(Path("cities/belgrade/sources"))
    async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
        batches = await asyncio.gather(*(_sample(s, client) for s in sources if _approved(s)))
    items = [row for batch in batches for row in batch]
    return {"sources": sum(bool(b) for b in batches), "items": len(items), **_evaluate(items)}


if __name__ == "__main__":
    try:
        output = asyncio.run(trial())
    except Exception as error:
        output = {"status": "failed", "error_type": type(error).__name__}
    print(json.dumps({"jev_media_trial": output, "decision_effect": "none"}))
    if output["status"] != "ok":
        raise SystemExit(1)
