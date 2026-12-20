import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from test_editorial_package import bind_context, event_payload, parse
from test_event_place import PROFILE, document, html
from test_event_place_adapters import _source, gallery_article

from relocant_media.ai.models import EvidenceDocument, RussianDraft
from relocant_media.ai.package import canonical_json, draft_sha256
from relocant_media.collectors.base import RawItem as CollectedItem
from relocant_media.domain.map_links import map_event_id
from relocant_media.ingestion.persistence import capture_collected_batch
from relocant_media.ops import events_export as event_projection
from relocant_media.ops.events_export import export_events, export_events_snapshot, read_events_feed
from relocant_media.ops.map_backfill import plan_event_buttons
from relocant_media.ops.newsroom_publish import EVENTS_PATH, _publish_events
from relocant_media.ops.pages_assets import copy_assets
from relocant_media.services.editorial import _reviewed_event_match
from relocant_media.services.event_place import resolve_saved_event_place
from relocant_media.services.material_lifecycle import authorize_retry, lifecycle_state
from relocant_media.storage.media_models import RawItemMediaSnapshot
from relocant_media.storage.models import Base, EditorialRun, Post, RawItem, Source, Submission

NOW = datetime(2026, 11, 13, 10, tzinfo=UTC)


def persist_package(run, payload):
    bind_context(payload)
    persisted = parse(payload).model_dump(mode="json")
    run.outcome = {
        "_package": persisted,
        "_package_sha256": hashlib.sha256(canonical_json(persisted).encode()).hexdigest(),
    }


def seed(session, *, doc=None, source_html=None, attested=True):
    doc = doc or document()
    source_html = source_html or html()
    session.add(
        Source(
            id=doc.source_id,
            city="belgrade",
            name="Official test venue",
            url=doc.url,
            ownership="official",
            enabled=True,
            trust=1,
            source_type="official_venue_events",
        )
    )
    session.commit()
    capture_collected_batch(
        session, [CollectedItem(**doc.model_dump(), external_id="concert", source_html=source_html)]
    )
    item = session.scalar(select(RawItem))
    draft = RussianDraft(
        title="Концерт 16 ноября", body="Публичное объявление", claim_ids=("date",)
    )
    payload = event_payload()
    payload.update(
        raw_item_id=item.id,
        source_id=doc.source_id,
        article_id="concert",
        evidence=doc.model_dump(mode="json"),
    )
    payload["event"]["documents"] = [
        {
            **payload["evidence"],
            "raw_item_id": item.id,
            "ownership": "official",
            "high_risk": False,
            "auto_publish": True,
        }
    ]
    payload["outcome"]["ranking"]["category"] = "events"
    payload["outcome"]["draft"] = draft.model_dump(mode="json")
    payload["outcome"]["claims"] = {
        "claims": [
            {
                "claim_id": "date",
                "text": "Дата и место",
                "material": True,
                "citations": [{"source_id": doc.source_id, "url": doc.url, "quote": doc.body}],
            }
        ]
    }
    payload["outcome"]["verification"] = {
        "claims": [{"claim_id": "date", "supported": True, "confidence": 0.99, "reason": "Checked"}]
    }
    if attested:
        payload["presentation"] = {
            "profile_sha256": "0" * 64,
            "rubric_id": "weekend",
            "rubric_name": "Планы",
            "illustration": {},
            "event_place": resolve_saved_event_place(session, doc, [item.id], profile=PROFILE),
        }
    for review in payload["reviews"]:
        review.update(
            source_id=doc.source_id,
            article_id="concert",
            reviewed_at=NOW.isoformat(),
            draft_sha256=draft_sha256(draft),
        )
    post = Post(
        city="belgrade",
        category="events",
        title=draft.title,
        body=draft.body,
        status="ready",
        confidence=1,
        published_at=NOW,
        telegram_message_id=100,
    )
    session.add(post)
    session.flush()
    run = EditorialRun(
        raw_item_id=item.id,
        post_id=post.id,
        delivery_status="sent",
        outcome={},
        evidence={"private": "PRIVATE_INTAKE"},
    )
    persist_package(run, payload)
    session.add(run)
    session.commit()
    return item, run, post, payload


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.mark.parametrize("category", ["events", "culture", "sport"])
def test_reviewed_attendance_map_does_not_depend_on_old_events_category(session, category):
    item, run, post, payload = seed(session)
    payload["outcome"]["ranking"]["category"] = category
    post.category = category
    persist_package(run, payload)
    session.commit()
    feed = export_events(session, observed_at=NOW)
    assert len(feed.events) == 1
    assert feed.events[0].post_url == "https://t.me/eduvbelgrad/100"


def test_postponement_hides_only_confirmed_start_from_map_and_reminder(session, monkeypatch):
    from relocant_media.ops.belgrade_digests import _tomorrow_entries

    _, run, post, _ = seed(session)
    event, = export_events(session, observed_at=NOW).events
    before = event.starts_at - timedelta(days=1)
    assert any(row.map_id == event.id for row in _tomorrow_entries(session, before))
    evidence = {
        "source_url": event.source_url, "starts_at": event.starts_at.astimezone(UTC),
        "checked_at": before, "notice_url": "https://festival.example.org/notice",
        "program_url": "https://festival.example.org/program",
    }
    for changes, hidden in [
        ({"checked_at": before + timedelta(seconds=1)}, False),
        ({"source_url": event.source_url + "other/"}, False),
        ({"starts_at": event.starts_at + timedelta(hours=1)}, False),
        ({"occurrence_key": "another"}, False),
        ({}, True),
    ]:
        notice = event_projection.EventPostponement.model_validate(evidence | changes)
        monkeypatch.setattr(event_projection, "_postponements", lambda city, n=notice: (n,))
        assert bool(export_events(session, observed_at=before).events) is not hidden
        reminders = _tomorrow_entries(session, before)
        assert any(row.map_id == event.id for row in reminders) is not hidden
    assert run.delivery_status == "sent" and post.telegram_message_id == 100
    assert not session.dirty and not session.new and not session.deleted


@pytest.mark.parametrize("field, value", [
    ("starts_at", "2026-12-14T19:00:00"),
    ("checked_at", "2026-12-13"),
    ("notice_url", ""),
    ("program_url", "http://example.org/"),
    ("source_url", "file:///source"),
])
def test_postponements_require_specific_time_and_public_evidence(field, value):
    evidence = {
        "source_url": "https://venue.example.org/event",
        "starts_at": "2026-12-14T19:00:00+01:00",
        "checked_at": NOW, "notice_url": "https://festival.example.org/notice",
        "program_url": "https://festival.example.org/program",
    }
    with pytest.raises(ValidationError):
        event_projection.EventPostponement.model_validate(evidence | {field: value})


def test_feed_only_exposes_allowlisted_published_fields_and_keeps_archive_id(session):
    item, run, post, payload = seed(session)
    first = export_events(session, observed_at=NOW)
    assert len(first.events) == 1
    event = first.events[0]
    assert event.post_url == "https://t.me/eduvbelgrad/100"
    assert event.published_at == post.published_at
    assert event.published_at != event.starts_at
    assert event.ends_at is None and not event.archived
    limit = event.expires_at + timedelta(days=14)
    later = export_events(session, observed_at=limit)
    assert later.events[0].archived and later.events[0].id == event.id
    assert export_events(session, observed_at=limit + timedelta(seconds=1)).events == ()
    assert "PRIVATE_INTAKE" not in first.model_dump_json()
    assert "reviews" not in first.model_dump_json() and "raw_item_id" not in first.model_dump_json()
    assert "courses" not in event.model_dump()
    assert not session.dirty and not session.new and not session.deleted


def test_new_event_card_and_button_link_to_the_same_published_event(session):
    item, _, post, _ = seed(session)
    post.telegram_message_id = 642
    session.commit()
    feed = export_events(session, observed_at=NOW)
    event, = feed.events
    app = "https://t.me/relocant_media_belgrade_bot"
    assert event.id == map_event_id(item.url)
    assert event.post_url == "https://t.me/eduvbelgrad/642"
    assert plan_event_buttons(session, {642: event.id}, feed, app, observed_at=NOW) == {
        642: f"{app}?startapp=places_{event.id}",
    }
    with pytest.raises(ValueError, match="confirmed afisha card"):
        plan_event_buttons(session, {643: event.id}, feed, app, observed_at=NOW)


@pytest.fixture
def late_official_event(session, monkeypatch):
    text = (
        "U ponedeljak, 16. novembra u 19 časova, u Galeriji Umetničkog centra "
        "(Studentski trg 5, Beograd) biće otvorena izložba „Granice svetla“."
    )
    media_doc = EvidenceDocument(
        source_id="media_test", url="https://media.example/vest/festival",
        title="Autorka na fotografskom festivalu", body=text,
        published_at=NOW - timedelta(hours=1),
    )
    media, run, post, payload = seed(session, doc=media_doc, attested=False)
    media_source = session.get(Source, media.source_id)
    media_source.ownership = "media"
    media_source.source_type = "news_media"
    draft = RussianDraft(
        title="В Белграде откроется выставка «Granice svetla»",
        body=("16 ноября в 18:00 — разговор с художницей, а в 19:00 — открытие выставки.\n"
              "Где: Studentski trg 5, Белград."),
        claim_ids=("date",),
    )
    post.title, post.body = draft.title, draft.body
    payload["outcome"]["draft"] = draft.model_dump(mode="json")
    for review in payload["reviews"]:
        review["draft_sha256"] = draft_sha256(draft)
    persist_package(run, payload)
    official_source = Source(
        id="venue_test", city="belgrade", name="Official test venue",
        url="https://venue.example/", ownership="official", enabled=True,
        trust=1, source_type="official_venue_events", auto_publish=True,
    )
    session.add(official_source)
    session.flush()
    official = RawItem(
        source_id=official_source.id, external_id="official-exhibition",
        url="https://venue.example/galerija/granice-svetla/",
        title="Autorka „Granice svetla“", body="Zvanicna objava.",
        ingested_at=NOW + timedelta(minutes=1), published_at=NOW,
    )
    session.add(official)
    session.commit()
    venue = {
        "name": "Umetnički centar · Galerija", "address": "Studentski trg 5, Beograd",
        "latitude": 44.8193, "longitude": 20.4566,
    }
    place = {
        "version": 1, "id": map_event_id(official.url), "event_name": "Granice svetla",
        "starts_at": "2026-11-16T19:00:00+01:00", "ends_at": None,
        "expires_at": "2026-11-17T00:00:00+01:00", "timezone": "Europe/Belgrade",
        "venue": venue, "coordinate_source_url": official.url, "venue_source_url": official.url,
    }
    monkeypatch.setattr(event_projection, "registered_event_venues", lambda profile: [
        {"venue": venue, "aliases": ["Galeriji Umetničkog centra"]},
    ])
    monkeypatch.setattr(
        event_projection, "resolve_saved_event_place",
        lambda session, document, ids, *, profile: place if document.url == official.url else None,
    )
    return official, official_source, media, run, post, payload, place


def test_late_official_event_uses_existing_post_and_suppresses_duplicate(
    session, late_official_event,
):
    official, source, media, run, post, _, place = late_official_event
    moment = NOW + timedelta(minutes=2)
    old_outcome = run.outcome.copy()
    event, = export_events(session, observed_at=moment).events
    assert event.post_url == f"https://t.me/eduvbelgrad/{post.telegram_message_id}"
    assert (event.source_url, event.id) == (official.url, place["id"])
    assert plan_event_buttons(
        session, {post.telegram_message_id: event.id}, export_events(session, observed_at=moment),
        "https://t.me/relocant_media_belgrade_bot", observed_at=moment,
    ) == {post.telegram_message_id: f"https://t.me/relocant_media_belgrade_bot"
                                  f"?startapp=places_{event.id}"}
    duplicate = _reviewed_event_match(session, anchor=official, anchor_source=source, now=moment)
    assert duplicate is not None and duplicate[0] is media and duplicate[1].kind == "published"
    assert run.outcome == old_outcome and not session.dirty


@pytest.mark.parametrize("conflict", [
    "hour", "title", "room", "changed_media", "unconfirmed",
])
def test_late_official_event_requires_the_same_independently_reviewed_event(
    session, late_official_event, conflict,
):
    official, source, _, run, post, _, place = late_official_event
    if conflict == "hour":
        place["starts_at"] = "2026-11-16T18:00:00+01:00"
    elif conflict == "title":
        place["event_name"] = "Mračna soba"
    elif conflict == "room":
        place["venue"] = {**place["venue"], "name": "Druga galerija"}
    elif conflict == "changed_media":
        post.body = post.body.replace("19:00", "18:00")
    elif conflict == "unconfirmed":
        run.delivery_status = "uncertain"
    session.commit()
    moment = NOW + timedelta(minutes=2)
    assert export_events(session, observed_at=moment).events == ()
    assert _reviewed_event_match(session, anchor=official, anchor_source=source, now=moment) is None


def test_missing_map_citation_stops_duplicate_without_allowing_map_or_retry(
    session, late_official_event,
):
    official, source, media, run, _, payload, _ = late_official_event
    quote = payload["outcome"]["claims"]["claims"][0]["citations"][0]
    quote["quote"] = "biće otvorena izložba „Granice svetla“."
    persist_package(run, payload)
    session.commit()
    moment = NOW + timedelta(minutes=2)
    assert export_events(session, observed_at=moment).events == ()
    match = _reviewed_event_match(session, anchor=official, anchor_source=source, now=moment)
    assert match is not None and match[0] is media and match[1].kind == "delivery_reconciliation"
    lifecycle = lifecycle_state(session, official.id, now=moment)
    assert lifecycle["state"] == "blocked"
    assert lifecycle["reason"] == "related_delivery_reconciliation_required"
    assert lifecycle["rejection_review"]["context_sha256"] == match[1].context_sha256
    session.commit()
    assert not authorize_retry(session, official.id, now=moment + timedelta(hours=12))
    assert export_events(session, observed_at=moment + timedelta(hours=12)).events == ()


def test_feed_exports_both_attested_courses_and_ignores_changed_geometry(session, monkeypatch):
    _, run, _, payload = seed(session)
    presentation = payload["presentation"]
    courses = [
        {"name": "21,1 км", "coordinates": [[20.45, 44.81], [20.43, 44.83], [20.45, 44.81]]},
        {"name": "10 км", "coordinates": [[20.45, 44.81], [20.40, 44.82]]},
    ]
    place = {**presentation["event_place"], "courses": courses}
    presentation["event_place"] = place
    persist_package(run, payload)
    session.commit()
    monkeypatch.setattr(
        event_projection, "resolve_saved_event_place", lambda *_args, **_kwargs: place,
    )

    feed = export_events(session, observed_at=NOW)
    assert read_events_feed(feed.model_dump_json().encode()).events == feed.events
    event, = feed.events
    assert event.model_dump(mode="json")["courses"] == courses

    changed = [{**courses[0], "coordinates": [[20.45, 44.81], [20.44, 44.83]]}, courses[1]]
    monkeypatch.setattr(
        event_projection, "resolve_saved_event_place",
        lambda *_args, **_kwargs: {**place, "courses": changed},
    )
    assert export_events(session, observed_at=NOW).events == ()


@pytest.mark.parametrize(
    "coordinates",
    [
        [[20.45, 44.81]],
        [[20.45, 44.81], [20.45, 44.81]],
        [[20.45, 44.81], [22.0, 44.81]],
        [[20.45, 44.81], [20.43, True]],
        [[20.45, 44.81], ["20.43", 44.83]],
        [[20.45, 44.81], [20.43, float("nan")]],
        [[20.45, 44.81], [20.43, 44.83, 0]],
        [[20.45, 44.81], [20.43, 44.83]] * 2049,
    ],
)
def test_feed_rejects_invalid_course_geometry(session, coordinates):
    seed(session)
    payload = export_events(session, observed_at=NOW).model_dump(mode="json")
    payload["events"][0]["courses"] = [{"name": "10 км", "coordinates": coordinates}]
    with pytest.raises(ValidationError):
        read_events_feed(json.dumps(payload).encode())


def test_published_gallery_backfill_requires_reviewed_time_and_saved_exact_article(session):
    article, page = gallery_article()
    item, run, post, payload = seed(session, doc=article, source_html=page, attested=False)
    post.telegram_message_id = 128
    session.commit()
    feed = export_events(session, observed_at=datetime(2026, 11, 17, 20, tzinfo=UTC))
    event, = feed.events
    assert event.post_url == "https://t.me/eduvbelgrad/128"
    assert event.starts_at.isoformat() == "2026-11-18T19:00:00+01:00"
    assert not event.archived and event.ends_at is None
    payload["outcome"]["claims"]["claims"][0]["citations"][0]["quote"] = "Улаз је слободан."
    persist_package(run, payload)
    session.commit()
    assert export_events(session, observed_at=NOW).events == ()


def test_published_item_without_saved_html_is_not_mapped_by_story_specific_code(session):
    article = _source().model_copy(update={"body": (
        "Publika će 16. novembra od 20 časova u Domu omladine Beograda "
        "imati priliku da doživi El Sonido de la Vida."
    )})
    item, _, _, _ = seed(session, doc=article, attested=False)
    session.delete(session.get(RawItemMediaSnapshot, item.id))
    session.commit()
    assert resolve_saved_event_place(session, article, [item.id], profile=PROFILE) is None
    assert export_events(session, observed_at=NOW).events == ()


@pytest.mark.parametrize(
    "mutation",
    [
        "pending",
        "uncertain",
        "private_source",
        "other_city",
        "no_receipt",
        "changed_post",
        "changed_html",
        "changed_raw",
        "changed_hash",
        "unreviewed_place",
        "not_live",
        "other_host",
    ],
)
def test_unpublished_private_unbound_or_changed_material_is_excluded(session, mutation):
    item, run, post, payload = seed(session)
    if mutation in {"pending", "uncertain"}:
        run.delivery_status = mutation
    elif mutation == "private_source":
        session.get(Source, item.source_id).ownership = "unknown"
    elif mutation == "other_city":
        session.get(Source, item.source_id).city = "novi_sad"
    elif mutation == "no_receipt":
        post.telegram_message_id = None
    elif mutation == "changed_post":
        post.body += " изменено после ревью"
    elif mutation == "changed_html":
        session.get(RawItemMediaSnapshot, item.id).source_html += "changed"
    elif mutation == "changed_raw":
        item.body += "changed"
    elif mutation == "changed_hash":
        run.outcome = {**run.outcome, "_package_sha256": "0" * 64}
    elif mutation == "unreviewed_place":
        payload["presentation"]["event_place"]["venue"]["latitude"] = 40
        persist_package(run, payload)
    elif mutation == "not_live":
        payload["reviews"][0]["live_source_checked"] = False
        persist_package(run, payload)
    elif mutation == "other_host":
        session.get(Source, item.source_id).url = "https://other.example/"
    session.commit()
    assert export_events(session, observed_at=NOW).events == ()


def test_legacy_exact_supported_date_and_venue_can_be_backfilled(session):
    seed(session, attested=False)
    assert len(export_events(session, observed_at=NOW).events) == 1


@pytest.mark.parametrize("mutation", ["missing_time", "unsupported", "not_in_draft"])
def test_legacy_backfill_requires_supported_and_used_time_claims(session, mutation):
    item, run, post, payload = seed(session, attested=False)
    if mutation == "missing_time":
        payload["outcome"]["claims"]["claims"][0]["citations"][0]["quote"] = "Mali koncert"
    elif mutation == "unsupported":
        payload["outcome"]["verification"]["claims"][0]["supported"] = False
    else:
        payload["outcome"]["draft"]["claim_ids"] = ["other"]
    for review in payload["reviews"]:
        review["draft_sha256"] = draft_sha256(
            RussianDraft.model_validate(payload["outcome"]["draft"])
        )
    persist_package(run, payload)
    session.commit()
    assert export_events(session, observed_at=NOW).events == ()


def test_legacy_dob_article_uses_exact_linked_card_year_and_room(session):
    from test_event_place_adapters import _INTERVIEW, _interview, _page, _slide, _source

    doc = _source().model_copy(
        update={
            "body": (
                "Publika će 16. novembra od 20 časova u Domu omladine Beograda doživeti "
                "El Sonido de la Vida – Zvuk života."
            )
        }
    )
    seed(session, doc=doc, source_html=_page(_INTERVIEW, _interview(), _slide()), attested=False)
    feed = export_events(session, observed_at=NOW)
    assert len(feed.events) == 1
    assert feed.events[0].starts_at.isoformat() == "2026-11-16T20:00:00+01:00"
    assert feed.events[0].venue.name.endswith(" · Amerikana")
    assert feed.events[0].coordinate_source_url.endswith("/way/41234985")


@pytest.mark.parametrize("valid", [True, False])
def test_owner_path_requires_matching_published_owner_receipt(session, valid):
    item, run, post, payload = seed(session)
    payload["outcome"]["status"] = "human_review"
    persist_package(run, payload)
    receipt = {
        "raw_item_id": item.id,
        "package_sha256": run.outcome["_package_sha256"],
        "draft_sha256": payload["reviews"][0]["draft_sha256"],
        "telegram_channel_message_id": 100 if valid else 101,
        "published_at": NOW.isoformat(),
        "private_comment": "SECRET",
    }
    session.add(Submission(kind="owner_editorial_review", status="published", payload=receipt))
    session.commit()
    assert len(export_events(session, observed_at=NOW).events) == int(valid)


def test_readonly_snapshot_and_pages_copy_preserve_feed(tmp_path):
    database = tmp_path / "editorial #1 database.sqlite3"
    engine = create_engine(f"sqlite:///{database}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        seed(session)
    engine.dispose()
    before = database.read_bytes()
    target = tmp_path / "site/map/events.json"
    export_events_snapshot(database, target, NOW.isoformat())
    assert database.read_bytes() == before
    content = target.read_bytes()
    assert len(read_events_feed(content).events) == 1
    copy_assets(Path.cwd(), target.parent.parent)
    assert target.read_bytes() == content


def test_missing_local_feed_restores_valid_remote_without_overwriting(tmp_path):
    calls = []
    payload = {"version": 1, "events": []}

    def handler(request):
        calls.append(request)
        assert request.method == "GET" and request.url.path.endswith(EVENTS_PATH)
        return httpx.Response(
            200, json=payload if "raw" in request.headers["Accept"] else {"sha": "a"}
        )

    path = tmp_path / "events.json"
    with httpx.Client(
        base_url="https://example.org/", transport=httpx.MockTransport(handler)
    ) as client:
        _publish_events(client, path)
    assert len(calls) == 2 and read_events_feed(path.read_bytes()).events == ()


def test_public_schema_rejects_extra_fields_and_missing_timezone():
    with pytest.raises(ValueError):
        read_events_feed(json.dumps({"version": 1, "events": [], "private": "SECRET"}).encode())
    with pytest.raises(ValueError):
        read_events_feed(b'{"version":1,"events":[],"generated_at":"2026-11-13T10:00:00"}')

def test_cafe_appears_only_inside_approved_paid_map_campaign():
    from relocant_media.ops.events_export import _sponsored_places

    row = {
        "channel_message_id": 112, "starts_at": "2026-11-14T07:00:00+01:00",
        "ends_at": "2026-11-17T20:00:00+01:00", "paid": True,
        "owner_approved": True, "map_featured": True,
        "place": {
            "title": "Кафе", "source_url": "https://example.org/cafe",
            "venue": {"name": "Кафе", "address": "Белград, 12",
                      "latitude": 44.81, "longitude": 20.46},
        },
    }
    now = datetime(2026, 11, 15, 8, tzinfo=UTC)
    zone = "Europe/Belgrade"
    unpaid = {"advertisements": [{**row, "paid": False}]}
    assert not _sponsored_places(unpaid, "belgrade", zone, now)
    cards = _sponsored_places({"advertisements": [row]}, "belgrade", zone, now)
    assert len(cards) == 1 and cards[0].kind == "sponsored_place"
    assert cards[0].post_url == "https://t.me/eduvbelgrad/112"
    end = datetime.fromisoformat(row["ends_at"])
    assert not _sponsored_places({"advertisements": [row]}, "belgrade", zone, end)
