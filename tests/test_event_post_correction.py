import hashlib
import json
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from test_correction_delivery import (
    TOKEN,
    MemoryStorage,
)
from test_event_place_adapters import gallery_article
from test_events_export import persist_package, seed

from relocant_media.ai.package import canonical_json
from relocant_media.bot.formatting import editorial_caption
from relocant_media.domain.map_links import map_event_id
from relocant_media.ops import correction_delivery as worker
from relocant_media.ops.actions_runtime import bootstrap_record
from relocant_media.ops.event_post_correction import (
    EventPostCorrectionPlan,
    deployed_event,
    prepared_event_edit,
)
from relocant_media.ops.events_export import export_events
from relocant_media.ops.sqlite_backup_cli import create_snapshot
from relocant_media.storage.sqlite_schema import initialize_sqlite

NOW = datetime(2026, 11, 17, 20, tzinfo=UTC)


@pytest.fixture
def event_edit(tmp_path):
    database = tmp_path / "canonical.sqlite3"
    initialize_sqlite(database)
    engine = create_engine(f"sqlite:///{database.as_posix()}")
    with Session(engine) as session:
        article, html = gallery_article()
        raw, run, post, payload = seed(session, doc=article, source_html=html)
        post.published_at = NOW
        for review in payload["reviews"]:
            review["reviewed_at"] = NOW.isoformat()
        payload["presentation"]["illustration"] = {
            "illustration_mode": "source_preview", "source_url": raw.url,
        }
        persist_package(run, payload)
        session.commit()
        old_text, _ = editorial_caption(
            f"{post.title}\n\n{post.body}\n\nИсточник: {raw.url}")
        feed = export_events(session, observed_at=NOW)
        card, = feed.events
        plan = {"version": 3, "city": "belgrade", "raw_item_id": raw.id,
            "message_id": post.telegram_message_id,
            "old_package_sha256": run.outcome["_package_sha256"],
            "old_text_sha256": hashlib.sha256(old_text.encode()).hexdigest(),
            "title": "Выставка в галерее «Старт»", "body": "Когда: 18 ноября, в 19:00.",
            "source_url": raw.url,
            "map_event_sha256": worker._digest(card.model_dump(mode="json")),
            "evidence": [{"url": url, "text": "18 ноября в 19:00"}
                         for url in (raw.url, card.venue_source_url)]}
        context = worker._digest(plan)
        plan["reviews"] = [{"reviewer_id": role, "role": role, "context_sha256": context,
            "reviewed_at": NOW.isoformat(), "verdict": "approve", "score": 95,
            "flags": [], "live_source_checked": True} for role in ("facts", "utility")]
    data = canonical_json(plan).encode()
    sha = hashlib.sha256(data).hexdigest()
    snapshot = tmp_path / "event-snapshot"
    manifest = create_snapshot(database, snapshot)
    manifest["created_at"] = NOW.isoformat()
    manifest["drive_file_id"] = manifest["sha256"]
    storage = MemoryStorage(bootstrap_record(manifest, now=NOW), {
        manifest["sha256"]: (snapshot / "editorial.sqlite3").read_bytes(), sha: data,
    })
    yield engine, storage, plan, sha, feed, old_text, database
    engine.dispose()


def embed(post_id, visible, source):
    import html

    text = html.escape(visible.removesuffix("Источник")).replace("\n", "<br>")
    return (f'<div data-post="eduvbelgrad/{post_id}" class="tgme_widget_message">'
            f'<div class="tgme_widget_message_text">{text}'
            f'<a href="{source}">Источник</a></div></div>')


@pytest.mark.parametrize(
    "mutation", [None, "feed", "changed_card", "source", "public", "state", "review"],
)
def test_event_correction_is_audited_and_fail_closed(event_edit, tmp_path, mutation):
    _, storage, plan, sha, feed, old, database = event_edit
    before = database.read_bytes()
    if mutation == "state":
        storage.change_state = True
    if mutation == "changed_card":
        card = feed.events[0].model_copy(update={"title": "Изменённая карточка"})
        feed = feed.model_copy(update={"events": (card,)})
        plan["map_event_sha256"] = worker._digest(card.model_dump(mode="json"))
        context = worker._digest({key: value for key, value in plan.items() if key != "reviews"})
        for review in plan["reviews"]:
            review["context_sha256"] = context
    elif mutation == "review":
        plan["reviews"][0]["context_sha256"] = "0" * 64
    elif mutation == "feed":
        feed = feed.model_copy(update={"events": ()})
    if mutation in {"review", "changed_card"}:
        content = canonical_json(plan).encode()
        sha = hashlib.sha256(content).hexdigest()
        storage.blobs[sha] = content
    sends = []

    def respond(request):
        if request.method == "GET":
            if str(request.url).endswith("events.json"):
                return httpx.Response(200, text=feed.model_dump_json())
            if str(request.url) in {row["url"] for row in plan["evidence"]}:
                return httpx.Response(200, text="Изменено" if mutation == "source"
                                      else "<p>18 ноября в 19:00</p>")
            return httpx.Response(200, text=embed(plan["message_id"],
                "Иной текст\n\nИсточник" if mutation == "public" else old, plan["source_url"]))
        sends.append(json.loads(request.content))
        payload = sends[-1]
        assert request.url.path.endswith("/editMessageText")
        return httpx.Response(200, json={"ok": True, "result": {
            "message_id": payload["message_id"],
            "chat": {"id": payload["chat_id"], "type": "channel"},
            "text": payload["text"], "entities": list(reversed(payload["entities"])),
            "reply_markup": payload["reply_markup"]}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        if mutation:
            with pytest.raises(ValueError):
                worker.execute(storage, sha, tmp_path / "edit", client, token=TOKEN, now=NOW)
            assert sends == []
        else:
            result = worker.execute(storage, sha, tmp_path / "edit", client, token=TOKEN, now=NOW)
            assert result["status"] == "corrected"
            assert len(sends) == 1 and sends[0]["message_id"] == plan["message_id"]
            assert sends[0]["reply_markup"]["inline_keyboard"][0][0]["url"].endswith(
                "places_" + map_event_id(plan["source_url"]))
            assert [audit.get("operation") for audit in storage.audits] == ["editMessageText", None]
    assert database.read_bytes() == before


def test_deployed_card_and_original_package_are_bound_to_correction(event_edit):
    engine, _, value, _, feed, _, _ = event_edit
    plan = EventPostCorrectionPlan.model_validate_json(canonical_json(value))
    event = deployed_event(plan, feed, NOW)
    assert event.expires_at.isoformat() == "2026-11-19T00:00:00+01:00"
    url = f"https://t.me/relocant_media_belgrade_bot?startapp=places_{event.id}"
    with Session(engine) as session:
        edit = prepared_event_edit(session, plan, event, url)
        assert "18 ноября" in edit["payload"]["text"]
        for field in ("old_text_sha256", "old_package_sha256"):
            changed = plan.model_copy(update={field: "0" * 64})
            with pytest.raises(ValueError):
                prepared_event_edit(session, changed, event, url)
    with pytest.raises(ValueError, match="источниками"):
        deployed_event(plan.model_copy(update={"evidence": (
            plan.evidence[0].model_copy(update={"url": "https://evil.example/new"}),
            plan.evidence[1],
        )}), feed, NOW)
    with pytest.raises(ValueError, match="действующей карточкой"):
        deployed_event(plan, feed, event.expires_at)
