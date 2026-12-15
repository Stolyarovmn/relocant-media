import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from facts_check_helpers import bind_facts_check, reviewed_package_for
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from test_cycle_audit import report
from test_editorial_package import bind_context, parse

from relocant_media.ai.models import EvidenceDocument
from relocant_media.domain.quiet_hours import QUIET_ZONE
from relocant_media.domain.roundup_receipt import ROUNDUP_RECEIPT
from relocant_media.ingestion.persistence import sync_source
from relocant_media.ops import server_cycle
from relocant_media.ops.cycle_audit import audit_cycle
from relocant_media.ops.editorial_cycle_observation import observe_day
from relocant_media.services import news_roundup
from relocant_media.services.channel_delivery import CHANNEL_RESERVATION
from relocant_media.services.daily_brief import collect_daily_brief
from relocant_media.services.kpi import compute_kpi
from relocant_media.services.linked_updates import published_post_reference
from relocant_media.services.news_roundup import WAIT_TIME, deliver_roundup, roundup_candidate
from relocant_media.services.package_import import import_package
from relocant_media.sources.registry import load_source_file
from relocant_media.storage.models import EditorialRun, Post, RawItem, Source
from relocant_media.storage.sqlite_schema import initialize_sqlite

_NEWS = (
    ("FK Partizan je u Beogradu pobedio Vojvodinu sa 2:1.",
     "«Партизан» победил «Войводину» со счётом 2:1",
     "Футбольный матч прошёл в Белграде.\n\nРечь о товарищеской встрече."),
    ("Crvena zvezda je osvojila evropsku titulu u mačevanju.",
     "Рапиристы «Црвены звезды» выиграли клубный титул",
     "Белградская команда стала победителем европейского турнира."),
)


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITORIAL_CHANNEL_MODE", "public")
    monkeypatch.setenv("EDITORIAL_MEDIA_RELEASE_DIR", str(tmp_path / "no-media"))
    path = tmp_path / "news.sqlite"
    initialize_sqlite(path)
    engine = create_engine(f"sqlite:///{path}")
    real_now = datetime.now(UTC)
    local_now = real_now.astimezone(QUIET_ZONE)
    monkeypatch.setattr(server_cycle.quiet_hours, "utc_now", lambda: local_now)
    monkeypatch.setattr(server_cycle, "morning_release", lambda **_kwargs: None)
    monkeypatch.setattr(news_roundup, "is_quiet_time", lambda _now: False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "unused-test-token")
    with Session(engine) as session:
        config = load_source_file(Path("cities/belgrade/sources/media_danas.yaml"))
        sync_source(session, "belgrade", config)
        source = session.get(Source, config.id)
        assert source is not None
        raw_ids = []
        for index, (original, title, body) in enumerate(_NEWS, start=1):
            raw = RawItem(source_id=config.id, external_id=str(index),
                          url=f"https://www.danas.rs/sport/belgrade-{index}/",
                          title=original, body=original, published_at=real_now-timedelta(hours=18),
                          published_at_precision="instant")
            session.add(raw)
            session.commit()
            payload = reviewed_package_for(raw, source, title=title, body=body, now=real_now)
            payload["outcome"]["ranking"]["category"] = "sport"
            bind_facts_check(payload)
            bind_context(payload)
            run = import_package(session, parse(payload))
            assert run.outcome["status"] == "ready", run.outcome.get("reason")
            raw_ids.append(raw.id)

    def live(package):
        return tuple(EvidenceDocument.model_validate(
            doc.model_dump(include=set(EvidenceDocument.model_fields)),
        ) for doc in package.event.documents)

    monkeypatch.setattr(server_cycle, "fetch_documents", live)
    yield engine, path, raw_ids, local_now
    engine.dispose()


def fake_bot(monkeypatch, engine, raw_ids, *, error=None):
    calls = []

    class Bot:
        def __init__(self, token, client):
            pass

        async def send_digest_message(self, chat, html):
            assert chat == server_cycle.APPROVED_CHANNEL_ID
            with Session(engine) as session:
                for raw_id in raw_ids:
                    run = session.get(EditorialRun, raw_id)
                    assert run.delivery_status == "sending"
                    assert run.outcome[ROUNDUP_RECEIPT]["member_ids"] == raw_ids
            calls.append(html)
            if error:
                raise error
            return 327

        async def send_message(self, *_args):
            pytest.fail("unexpected standalone publish")

        async def send_notice_message(self, *_args, **_kwargs):
            pytest.fail("unexpected standalone publish")

    monkeypatch.setattr(server_cycle, "TelegramBotAPI", Bot)
    return calls


def test_evacuation_is_not_queued_for_a_news_roundup_even_with_low_urgency(queue, monkeypatch):
    engine, _, raw_ids, _ = queue
    with Session(engine) as session:
        ordinary, urgent = raw_ids
        assert roundup_candidate(session, ordinary) is not None
        run = session.get(EditorialRun, urgent)
        post = session.get(Post, run.post_id)
        post.title = "Школу на Садовой улице эвакуируют из-за пожара"
        post.category = "city"
        package = dict(run.outcome["_package"])
        package["outcome"] = {**package["outcome"], "ranking": {
            **package["outcome"]["ranking"], "category": "city",
        }}
        run.outcome = {**run.outcome, "_package": package}
        session.commit()
        assert roundup_candidate(session, urgent) is None
        monkeypatch.setattr(news_roundup, "facility_evacuation", lambda _title: False)
        assert roundup_candidate(session, urgent) is not None


@pytest.mark.asyncio
async def test_pending_cycle_sends_one_news_roundup_and_never_resends_members(queue, monkeypatch):
    engine, path, raw_ids, local_now = queue
    calls = fake_bot(monkeypatch, engine, raw_ids)
    # The fallback-scoped entry point must not pull an unrelated pending member.
    assert await server_cycle.publish_pending(engine, enabled=True, only_raw_ids={raw_ids[0]}) == []
    assert await server_cycle.publish_pending(engine, enabled=True) == [327]
    assert await server_cycle.publish_pending(engine, enabled=True) == []
    assert len(calls) == 1 and "Новости Белграда" in calls[0]
    for index, (_, title, body) in enumerate(_NEWS, start=1):
        assert f"<b>{title}</b>" in calls[0] and body in calls[0]
        assert f"https://www.danas.rs/sport/belgrade-{index}/" in calls[0]
    with Session(engine) as session:
        for raw_id in raw_ids:
            run = session.get(EditorialRun, raw_id)
            assert run.delivery_status == "sent"
            assert session.get(Post, run.post_id).telegram_message_id == 327
        audit = audit_cycle(session, report([327]))
        assert audit["checks"]["receipts_match_database"]
        assert audit["messages"][0]["roundup_member_ids"] == raw_ids
        assert compute_kpi(session, "belgrade", now=local_now)["published"]["last_24h"] == 1
        brief = collect_daily_brief(session, "belgrade", now=local_now, zone=QUIET_ZONE)
        assert brief["days"][-1]["post_count"] == 1
        assert brief["days"][-1]["composition"] == {
            "standalone": 0, "roundups": 1, "materials": 2, "unclassified": 0,
        }
    day = observe_day(path, local_now + timedelta(seconds=1))
    assert day["published_message_ids"] == [327]
    assert day["standalone_published_count"] == 0
    assert day["published_material_count"] == 2
    assert day["news_roundups"] == [{"message_id": 327, "materials": 2}]


@pytest.mark.asyncio
async def test_bad_roundup_receipt_is_flagged_in_both_reports(queue, monkeypatch):
    engine, path, raw_ids, local_now = queue
    fake_bot(monkeypatch, engine, raw_ids)
    assert await server_cycle.publish_pending(engine, enabled=True) == [327]
    with Session(engine) as session:
        run = session.get(EditorialRun, raw_ids[-1])
        run.outcome = {key: value for key, value in run.outcome.items() if key != ROUNDUP_RECEIPT}
        session.commit()
        assert not audit_cycle(session, report([327]))["checks"]["receipts_match_database"]
        assert compute_kpi(session, "belgrade", now=local_now)["published"]["last_24h"] == 0
        brief = collect_daily_brief(session, "belgrade", now=local_now, zone=QUIET_ZONE)
        assert brief["days"][-1]["composition"] == {
            "standalone": 0, "roundups": 0, "materials": 0, "unclassified": 1,
        }
        with pytest.raises(ValueError, match="подборку"):
            published_post_reference(session, raw_ids[-1], city="belgrade", now=local_now)
    day = observe_day(path, local_now + timedelta(seconds=1))
    assert day["unconfirmed_roundups"] == [327]
    assert day["standalone_published_count"] == 0
    assert day["news_roundups"] == []


@pytest.mark.asyncio
async def test_unreviewed_text_with_matching_hash_is_rejected(queue, monkeypatch):
    engine, path, raw_ids, local_now = queue
    fake_bot(monkeypatch, engine, raw_ids)
    assert await server_cycle.publish_pending(engine, enabled=True) == [327]
    with Session(engine) as session:
        for raw_id in raw_ids:
            run = session.get(EditorialRun, raw_id)
            receipt = dict(run.outcome[ROUNDUP_RECEIPT])
            html = receipt["html"].replace("#Сводка", "Лишний абзац.\n\n#Сводка")
            receipt.update(html=html, html_sha256=hashlib.sha256(html.encode()).hexdigest())
            run.outcome = {**run.outcome, ROUNDUP_RECEIPT: receipt}
        session.commit()
        assert not audit_cycle(session, report([327]))["checks"]["receipts_match_database"]
    assert observe_day(path, local_now)["unconfirmed_roundups"] == [327]


@pytest.mark.asyncio
async def test_roundup_timeout_holds_all_members_from_retry(queue, monkeypatch):
    engine, _, raw_ids, _ = queue
    calls = fake_bot(monkeypatch, engine, raw_ids, error=TimeoutError())
    with pytest.raises(TimeoutError):
        await server_cycle.publish_pending(engine, enabled=True)
    with Session(engine) as session:
        for raw_id in raw_ids:
            run = session.get(EditorialRun, raw_id)
            assert run.delivery_status == "uncertain"
            assert run.outcome[ROUNDUP_RECEIPT]["state"] == "uncertain"
            assert session.get(Post, run.post_id).telegram_message_id is None
    assert await server_cycle.publish_pending(engine, enabled=True) == []
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_changed_live_article_does_not_enter_roundup(queue, monkeypatch):
    engine, _, raw_ids, _ = queue
    calls = fake_bot(monkeypatch, engine, raw_ids)
    fetch = server_cycle.fetch_documents

    def live(package):
        documents = fetch(package)
        return (documents[0].model_copy(update={"title": "Изменённый заголовок"}),) if (
            package.raw_item_id == raw_ids[1]
        ) else documents

    monkeypatch.setattr(server_cycle, "fetch_documents", live)
    assert await server_cycle.publish_pending(engine, enabled=True) == []
    assert calls == []
    with Session(engine) as session:
        for raw_id in raw_ids:
            assert session.get(EditorialRun, raw_id).delivery_status == "pending"


@pytest.mark.asyncio
async def test_lonely_member_uses_normal_delivery_after_wait(queue, monkeypatch):
    engine, _, raw_ids, local_now = queue
    calls = []

    class Bot:
        def __init__(self, token, client):
            pass

        async def send_notice_message(self, chat, html, *, source_url):
            assert chat == server_cycle.APPROVED_CHANNEL_ID
            calls.append((html, source_url))
            return 328

    monkeypatch.setattr(server_cycle, "TelegramBotAPI", Bot)
    monkeypatch.setattr(server_cycle.quiet_hours, "utc_now", lambda: local_now + WAIT_TIME)
    assert await server_cycle.publish_pending(engine, enabled=True, only_raw_ids={raw_ids[0]}) == [
        328,
    ]
    assert len(calls) == 1 and _NEWS[0][1] in calls[0][0]
    with Session(engine) as session:
        run = session.get(EditorialRun, raw_ids[0])
        assert run.delivery_status == "sent" and ROUNDUP_RECEIPT not in run.outcome
        assert session.get(EditorialRun, raw_ids[1]).delivery_status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes,scoped,expected", [
    (89, False, []), (90, False, [329]), (120, True, []),
])
async def test_only_one_ready_after_long_gap(queue, monkeypatch, minutes, scoped, expected):
    engine, _, raw_ids, local_now = queue
    with Session(engine) as session:
        previous = session.get(EditorialRun, raw_ids[1])
        previous.delivery_status = "sent"
        post = session.get(Post, previous.post_id)
        post.published_at = local_now - timedelta(minutes=minutes)
        post.telegram_message_id = 328
        session.commit()
    calls = []

    class Bot:
        def __init__(self, token, client):
            pass

        async def send_notice_message(self, chat, html, *, source_url):
            assert chat == server_cycle.APPROVED_CHANNEL_ID
            calls.append(329)
            return 329

    monkeypatch.setattr(server_cycle, "TelegramBotAPI", Bot)
    scope = {raw_ids[0]} if scoped else None
    assert await server_cycle.publish_pending(engine, enabled=True, only_raw_ids=scope) == expected
    assert await server_cycle.publish_pending(engine, enabled=True, only_raw_ids=scope) == []
    assert calls == expected


@pytest.mark.asyncio
async def test_roundup_requires_pacing_for_each_member(queue, monkeypatch):
    engine, _, raw_ids, local_now = queue
    soon = local_now + timedelta(minutes=15)
    later = local_now + timedelta(hours=4)
    monkeypatch.setattr(news_roundup, "delivery_deadline",
                        lambda _session, raw_id: soon if raw_id == raw_ids[0] else later)
    observed_deadlines = []

    def pacing(**kwargs):
        observed_deadlines.append(kwargs["deadline_at"])
        return None if kwargs["deadline_at"] == soon else "pacing_min_gap"

    async def unexpected_send(_html):
        pytest.fail("a group cannot borrow the pacing exception of one member")

    monkeypatch.setattr(news_roundup, "pacing_hold", pacing)
    with Session(engine) as session:
        candidates = [roundup_candidate(session, raw_id) for raw_id in raw_ids]
        assert all(candidates)
        assert await deliver_roundup(
            session, candidates, now=lambda: local_now, check_live=lambda _candidate: None,
            send=unexpected_send,
        ) is None
        assert observed_deadlines == [soon, later]
        for raw_id in raw_ids:
            assert session.get(EditorialRun, raw_id).delivery_status == "pending"


@pytest.mark.asyncio
async def test_recent_unknown_send_preserves_single_post_wait(queue, monkeypatch):
    engine, _, raw_ids, local_now = queue
    later = local_now + WAIT_TIME
    monkeypatch.setattr(server_cycle.quiet_hours, "utc_now", lambda: later)
    calls = fake_bot(monkeypatch, engine, raw_ids)
    with Session(engine) as session:
        anchor = session.get(RawItem, raw_ids[0])
        raw = RawItem(source_id=anchor.source_id, external_id="uncertain",
                      title="Неопределённая отправка", body="Повод для сверки.",
                      url="https://www.danas.rs/sport/uncertain/")
        session.add(raw)
        session.flush()
        session.add(EditorialRun(raw_item_id=raw.id, delivery_status="uncertain", evidence={},
                                 outcome={CHANNEL_RESERVATION: later.astimezone(UTC).isoformat()}))
        session.commit()
    assert await server_cycle.publish_pending(engine, enabled=True) == []
    assert calls == []
