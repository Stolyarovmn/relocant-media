"""Разовый опыт с открытыми лентами СМИ. Без редакционной базы и публикаций."""

import asyncio
import json
import os
import re
from datetime import UTC, datetime, timedelta
from itertools import combinations
from pathlib import Path
from typing import Any

import httpx

from relocant_media.ai.jev import _noul, _request, jev_enabled
from relocant_media.collectors.venue_feed import VenueFeedCollector
from relocant_media.sources.registry import SourceConfig, load_source_registry

_FEEDS = frozenset({"media_danas", "media_n1_srbija", "media_nova", "media_rts"})
_CONTACT = re.compile(r"https?://\S+|www\.\S+|\S*@\S+|\+?\d(?:[ -]?\d){7,}", re.I)
_CONTROLS = [
    "Zbog radova tramvaj 7 u Beogradu ne vozi 18. maja od 8 do 12 sati.",
    "У Београду 18. маја од осам до поднева прекид на трамвајској линији седам због радова.",
    "Izmena za 18. maj: obustava tramvaja 7 u Beogradu produžena do 16 sati.",
    "U Nišu 18. maja autobus 7 ne vozi od 8 do 12 zbog radova.",
]


def _excerpt(text: str, limit: int) -> str:
    return " ".join(_CONTACT.sub(" ", text).split())[:limit]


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
            for entry in entries[:5]:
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
                if len(result) == 3:
                    break
    except (ValueError, httpx.HTTPError, TimeoutError):
        pass
    return result


def _evaluate(items: list[dict[str, str]]) -> dict[str, Any]:
    if not 2 <= len(items) <= 12:
        return {"status": "insufficient_sample"}
    questions = {}
    for i in range(len(items)):
        questions[f"local_{i}"] = _noul(
            f"Does news[{i}] describe a concrete change or event relevant to Belgrade residents?"
        )
        questions[f"useful_{i}"] = _noul(
            f"Does news[{i}] contain an actionable change for residents, such as a service "
            "disruption, deadline, eligibility, relocation or route? Exclude match results."
        )

    def compare(name: str, pair: str) -> None:
        questions["repeat_" + name] = _noul(
            f"Are {pair} retellings of one specific incident with the same practical facts, "
            "even in different words or scripts? Exclude changes of time, status, place, "
            "amount, cancellation, correction or denial. A shared subject is insufficient."
        )
        questions["update_" + name] = _noul(
            f"Do {pair} refer to the same incident but differ in a material fact, such as "
            "a corrected time, cancellation, reopening or new instruction? Exclude separate events."
        )

    pairs = list(combinations(range(len(items)), 2))
    for k, (i, j) in enumerate(pairs):
        compare(str(k), f"news[{i}] and news[{j}]")
    for i in (1, 2, 3):
        compare(f"test{i}", f"controls[0] and controls[{i}]")
    result = _request({"news": items, "controls": _CONTROLS}, questions)
    if result["status"] != "ok":
        return {"status": result["status"]}
    scores = result["probabilities"]
    return {
        "status": "ok", "pairs": len(pairs), "questions": len(questions),
        "duration_ms": result["duration_ms"], "input_tokens": result["input_tokens"],
        "output_tokens": result["output_tokens"],
        "above_080": {
            name: sum(scores[f"{name}_{i}"] >= 0.8 for i in range(size))
            for name, size in (("local", len(items)), ("useful", len(items)),
                               ("repeat", len(pairs)), ("update", len(pairs)))
        },
        "controls": {
            label: [scores[f"repeat_test{i}"], scores[f"update_test{i}"]]
            for i, label in enumerate(("repeat", "update", "unrelated"), start=1)
        },
    }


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
