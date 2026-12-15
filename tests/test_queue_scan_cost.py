"""Стоимость двух проходов по очереди на изолированной базе без сети и отправки."""

import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from test_editorial_package import bind_context, package_payload

from relocant_media.ai.package import canonical_json
from relocant_media.domain.dedup import EventCandidate
from relocant_media.ops.candidates_cli import select_candidates
from relocant_media.services import editorial
from relocant_media.services.editorial import _snapshot_member
from relocant_media.services.material_lifecycle_runtime import MaterialLifecycleRuntime
from relocant_media.storage.models import EditorialRun, Post, RawItem, Source
from relocant_media.storage.sqlite_schema import initialize_sqlite

NOW = datetime(2026, 12, 13, 6, tzinfo=UTC)


def seed(session, fresh, archived):
    template = package_payload()
    for key in (template["source_id"], "queue"):
        session.add(Source(id=key, city="belgrade", name=key, url=f"https://{key}.example",
                           source_type="news_media", trust=1, enabled=True, auto_publish=True,
                           ownership="media", high_risk=False))
    session.flush()
    source = session.get(Source, template["source_id"])
    for i in range(1, archived + fresh + 1):
        old = i <= archived
        doc = template["evidence"]
        published = NOW - timedelta(days=i % 30 if old else 0, minutes=i)
        item = RawItem(id=i, source_id=source.id if old else "queue", external_id=str(i),
                       url=f"https://example.test/story/{i}",
                       title=doc["title"] if old else f"Представление в театре {i}",
                       body=doc["body"] if old else f"Отдельная новость {i}. " + (
                           "Сегодня в театре открывается сезон. " * 12),
                       published_at=published, published_at_precision="instant",
                       ingested_at=NOW - timedelta(seconds=i))
        session.add(item)
        if not old:
            continue
        post = Post(city="belgrade", category="transport", status="published",
                    title=item.title, body="Текст", confidence=0.9, telegram_message_id=i,
                    published_at=published)
        session.add(post)
        session.flush()
        snap = _snapshot_member(item, source)
        payload = copy.deepcopy(template)
        payload["raw_item_id"] = i
        bind_context(payload)
        digest = hashlib.sha256(canonical_json(payload).encode()).hexdigest()
        session.add(EditorialRun(raw_item_id=i, post_id=post.id, created_at=published,
            delivery_status="sent", outcome={**payload["outcome"], "_package": payload,
                                             "_package_sha256": digest},
            evidence={**snap, "city": "belgrade", "documents": [snap]}))
    session.commit()


def measure(path, fresh, archived):
    initialize_sqlite(path)
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        with Session(engine) as session:
            seed(session, fresh, archived)
        runtime = MaterialLifecycleRuntime(engine, "belgrade", None, now=NOW, fallback_enabled=True)
        reads = []

        @event.listens_for(engine, "before_cursor_execute")
        def count(conn, cursor, statement, params, context, many):
            if statement.lstrip().startswith("SELECT"):
                reads.append(1)

        result = []
        for limit in (30, 1):
            reads.clear()
            start = perf_counter()
            sweep = runtime.reconcile(reissue_event_fallback=True)
            with Session(engine) as session:
                manifest = select_candidates(
                    session, city="belgrade", since=NOW - timedelta(days=1), until=NOW,
                    limit=limit, newest_first=limit == 30, freshness_timezone="Europe/Belgrade",
                    excluded_raw_ids=set(sweep.excluded_ids),
                    first_attempt_deadlines=sweep.first_attempt_deadlines if limit == 30 else None,
                )
            elapsed = perf_counter() - start
            assert len(sweep.first_attempt_deadlines) == fresh and not sweep.due_ids
            assert manifest["eligible_count"] == fresh
            assert manifest["candidate_count"] == min(fresh, limit)
            del manifest["exported_at"]
            digest = hashlib.sha256(canonical_json(manifest).encode()).hexdigest()
            result.append({"limit": limit, "selects": len(reads), "seconds": round(elapsed, 3),
                           "manifest_sha256": digest})
        return result
    finally:
        engine.dispose()


def test_queue_scans_do_not_reload_history_per_candidate(tmp_path):
    small = measure(tmp_path / "small.db", 1, 4)
    large = measure(tmp_path / "large.db", 12, 4)
    for previous, current in zip(small, large, strict=True):
        assert current["selects"] == previous["selects"] <= 9


def test_unrelated_packages_are_encoded_once_per_sweep(tmp_path, monkeypatch):
    encodings = []

    def count(value, *args, **kwargs):
        if isinstance(value, dict) and value.get("policy_version") == "subscription-editorial-v1":
            encodings.append(value["raw_item_id"])
        return json.dumps(value, *args, **kwargs)

    monkeypatch.setattr(editorial, "json", SimpleNamespace(dumps=count, loads=json.loads))
    cached = measure(tmp_path / "cached.db", 12, 4)
    # Два прохода. В каждом свои снимки для проверки сроков и для отбора.
    snapshots = 2 * 2
    assert sorted(encodings) == [item for item in range(1, 5) for _ in range(snapshots)]

    # Контрольная очередь проходит полную проверку пакета на каждой паре.
    original = editorial.ReviewedEventInputs.package_candidates

    def full_check(self, run, city, *, anchor=None):
        return original(self, run, city)

    encodings.clear()
    monkeypatch.setattr(editorial.ReviewedEventInputs, "package_candidates", full_check)
    full = measure(tmp_path / "full.db", 12, 4)
    assert len(encodings) == 12 * 4 * snapshots
    for before, after in zip(full, cached, strict=True):
        assert before["manifest_sha256"] == after["manifest_sha256"]


def test_possible_match_rechecks_live_package_and_new_digest():
    payload = package_payload()
    run = EditorialRun(raw_item_id=payload["raw_item_id"], outcome={
        "_package": payload, "_package_sha256": hashlib.sha256(
            canonical_json(payload).encode()).hexdigest(),
    })
    inputs = editorial.ReviewedEventInputs()

    def matches(url):
        anchor = EventCandidate(42, "queue", url, "Театр", "Отдельная новость", None)
        return editorial._possible_saved_package_match(run, anchor, "belgrade", inputs)

    first = payload["evidence"]["url"]
    second = "https://example.test/another-story"
    assert not matches(second)
    assert matches(first)
    assert not inputs.package_candidates(run, "novi-sad")

    payload["evidence"]["body"] += " Изменение без пересчёта хеша."
    assert not matches(first)
    assert not inputs.package_candidates(run, "belgrade")

    payload["evidence"]["url"] = second
    bind_context(payload)
    run.outcome["_package_sha256"] = hashlib.sha256(canonical_json(payload).encode()).hexdigest()
    assert matches(second)
    assert not matches(first)


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        print(json.dumps(measure(Path(folder) / "bench.db", 90, 200), indent=2))
