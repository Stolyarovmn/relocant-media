from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from facts_check_helpers import bind_facts_check
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from test_editorial_integration import prepare_service
from test_editorial_package import bind_context, package_payload, parse

from relocant_media.ai.package import draft_sha256
from relocant_media.bot.api import PhotoUpload
from relocant_media.domain.dedup import event_key
from relocant_media.services import channel_delivery
from relocant_media.services.channel_delivery import (
    APPROVED_CHANNEL_ID,
    APPROVED_CHANNELS_BY_CITY,
    deliver_reviewed,
)
from relocant_media.services.editorial import DeliveryBlockedError, _candidate, _snapshot_member
from relocant_media.services.package_import import import_package
from relocant_media.services.rich_delivery import PreparedNativeMessage
from relocant_media.storage.models import EditorialRun, Post, RawItem, Source, Submission
from relocant_media.storage.sqlite_schema import initialize_sqlite


@pytest.fixture
def reviewed(tmp_path, request, monkeypatch):
    public = getattr(request, "param", "test") == "public"
    if public:
        monkeypatch.setenv("EDITORIAL_CHANNEL_MODE", "public")
    path = tmp_path / "editorial.sqlite3"
    initialize_sqlite(path)
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as session:
        _, _, item_id = prepare_service(session)
        item = session.get(RawItem, item_id)
        source = session.get(Source, item.source_id)
        payload = package_payload()
        if getattr(request, "param", "test") == "legacy_procurement":
            item.body += " Бесплатная мастерская по государственным закупкам 30 октября."
            payload["evidence"]["body"] = item.body
            session.commit()
        payload.update(version=2, policy_version="subscription-editorial-v2", raw_item_id=item_id)
        if not public:
            payload["outcome"]["draft"]["title"] = (
                "[тестовый запуск] " + payload["outcome"]["draft"]["title"])
        payload["event"] = {
            "event_key": event_key(_candidate(item)),
            "editorial_rule_version": "belgrade-editorial-v2",
            "documents": [_snapshot_member(item, source)],
        }
        draft = parse({**payload, "reviews": payload["reviews"]}).outcome.draft
        for review in payload["reviews"]:
            review["reviewed_at"] = datetime.now(UTC).isoformat()
            review["draft_sha256"] = draft_sha256(draft)
        bind_facts_check(payload)
        bind_context(payload)
        run = import_package(session, parse(payload))
        yield session, run
    engine.dispose()


class FakePublisher:
    def __init__(self, result=42, error=None):
        self.calls = []
        self.result = result
        self.error = error

    async def publish(self, text):
        self.calls.append(text)
        if self.error:
            raise self.error
        return self.result


async def send(session, run, publisher, **kwargs):
    return await deliver_reviewed(session, run.raw_item_id, publisher,
                                  target_channel_id=APPROVED_CHANNEL_ID, enabled=True, **kwargs)


@pytest.mark.asyncio
async def test_reader_files_cannot_be_published_without_human_moderation(reviewed):
    from test_reader_publication import material

    from relocant_media.services.reader_publication import material_fingerprint

    session, run = reviewed
    payload = {**material(), "text": ""}
    payload["reader_publication"]["material_sha256"] = material_fingerprint(payload)
    payload["raw_item_ids"] = [run.raw_item_id]
    row = Submission(kind="news_tip", status="reader_review", payload=payload)
    session.add(row)
    session.flush()
    run.outcome = {**run.outcome, "_reader_submission_id": row.id}
    session.commit()
    publisher = FakePublisher()
    # A photo-only submission has nothing to publish until the owner reviews the file.
    with pytest.raises(DeliveryBlockedError, match="ручной"):
        await send(session, run, publisher)
    assert publisher.calls == []
    assert run.delivery_status == "pending"


@pytest.mark.asyncio
async def test_unreviewed_reader_files_do_not_block_the_permitted_text(reviewed):
    from test_reader_publication import material

    session, run = reviewed
    payload = material(mode="anonymous")
    payload["raw_item_ids"] = [run.raw_item_id]
    row = Submission(kind="news_tip", status="reader_review", payload=payload)
    session.add(row)
    session.flush()
    run.outcome = {**run.outcome, "_reader_submission_id": row.id}
    session.commit()
    publisher = FakePublisher()
    result = await send(session, run, publisher)
    # Only the reviewed text goes out; delivery never attaches the reader's file.
    assert result.message_id == 42 and len(publisher.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reviewed", ["legacy_procurement"], indirect=True)
async def test_old_approved_package_cannot_bypass_new_audience_rule(reviewed):
    session, run = reviewed
    publisher = FakePublisher()
    with pytest.raises(DeliveryBlockedError, match="audience policy"):
        await send(session, run, publisher)
    assert not publisher.calls
    assert run.delivery_status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("reviewed", ["public"], indirect=True)
async def test_public_reviewed_package_delivery_and_at_most_once(reviewed):
    session, run = reviewed
    publisher = FakePublisher()
    result = await send(session, run, publisher)
    assert result.message_id == 42
    assert not publisher.calls[0].startswith("[тестовый запуск]")
    await send(session, run, publisher)
    assert len(publisher.calls) == 1


@pytest.mark.asyncio
async def test_legacy_pending_package_is_blocked_after_public_cutover(reviewed, monkeypatch):
    session, run = reviewed
    monkeypatch.setenv("EDITORIAL_CHANNEL_MODE", "public")
    publisher = FakePublisher()
    with pytest.raises(DeliveryBlockedError, match="presentation"):
        await send(session, run, publisher)
    assert not publisher.calls


@pytest.mark.asyncio
async def test_channel_receipt_and_duplicate_without_network(reviewed):
    session, run = reviewed

    class DurablePublisher(FakePublisher):
        async def publish(self, text):
            with Session(session.get_bind()) as other:
                assert other.get(EditorialRun, run.raw_item_id).delivery_status == "sending"
            return await super().publish(text)

    publisher = DurablePublisher()
    result = await send(session, run, publisher)
    post = session.get(Post, run.post_id)
    assert result.message_id == post.telegram_message_id == 42
    assert post.published_at.tzinfo is not None
    assert run.delivery_status == "sent" and run.staging_message_id is None
    again = await send(session, run, publisher)
    assert again.message_id == 42 and len(publisher.calls) == 1


@pytest.mark.asyncio
async def test_reviewed_rich_cover_keeps_one_canonical_receipt_per_transport(reviewed, monkeypatch):
    session, run = reviewed
    photo = PhotoUpload("cover.png", b"fixture")
    rendered = PreparedNativeMessage("<p>Извещение</p>", photo, "a" * 64)
    asset = SimpleNamespace(sha256="a" * 64)
    media = SimpleNamespace(
        caption="Проверенная подпись",
        release=SimpleNamespace(release_id="source-cover", assets=(asset,)),
        uploads=(photo,), release_sha256="b" * 64,
    )
    publisher = FakePublisher()
    calls = []

    async def send_rich_message(target, html, *, photo):
        calls.append((target, html, photo))
        with Session(session.get_bind()) as other:
            pending = other.get(EditorialRun, run.raw_item_id)
            assert pending.outcome["_rich_delivery"]["state"] == "sending"
            assert pending.outcome["_media_delivery"]["state"] == "sending"
        return 43

    bot = SimpleNamespace(send_rich_message=send_rich_message)
    monkeypatch.setattr(channel_delivery, "prepare_production_media", lambda **options: media)
    monkeypatch.setattr(channel_delivery, "prepare_native_transport",
                        lambda *args, **options: (bot, rendered))
    result = await send(session, run, publisher)
    assert result.message_id == 43
    assert run.outcome["_rich_delivery"]["message_ids"] == [43]
    assert run.outcome["_media_delivery"]["message_ids"] == [43]
    assert (await send(session, run, publisher)).message_id == 43
    assert calls == [(APPROVED_CHANNEL_ID, rendered.html, photo)] and not publisher.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError("secret"), KeyboardInterrupt(), 0, True, "42"])
async def test_unknown_outcome_never_retries(reviewed, failure):
    session, run = reviewed
    publisher = (FakePublisher(error=failure) if isinstance(failure, BaseException)
                 else FakePublisher(result=failure))
    expected = type(failure) if isinstance(failure, BaseException) else DeliveryBlockedError
    with pytest.raises(expected):
        await send(session, run, publisher)
    session.refresh(run)
    assert run.delivery_status == "uncertain"
    assert run.outcome["_delivery_failure"] == (
        "timeout" if isinstance(failure, TimeoutError) else
        "interrupted" if isinstance(failure, KeyboardInterrupt) else "invalid_receipt")
    assert "secret" not in str(run.outcome["_delivery_failure"])
    assert session.get(Post, run.post_id).telegram_message_id is None
    with pytest.raises(DeliveryBlockedError, match="reconciliation"):
        await send(session, run, publisher)
    assert len(publisher.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["package", "prefix", "evidence", "sending", "staging"])
async def test_channel_guards_before_network(reviewed, mutation):
    session, run = reviewed
    if mutation == "package":
        run.outcome = {key: value for key, value in run.outcome.items() if key != "_package"}
    elif mutation == "prefix":
        session.get(Post, run.post_id).title = "No prefix"
    elif mutation == "evidence":
        session.get(RawItem, run.raw_item_id).body += " changed"
    elif mutation == "staging":
        run.staging_message_id = 99
    else:
        run.delivery_status = "sending"
    session.commit()
    publisher = FakePublisher()
    with pytest.raises(DeliveryBlockedError):
        await send(session, run, publisher)
    assert publisher.calls == []


@pytest.mark.asyncio
async def test_belgrade_channel_rejects_novi_sad_source(reviewed):
    session, run = reviewed
    item = session.get(RawItem, run.raw_item_id)
    source = session.get(Source, item.source_id)
    source.city = "novi_sad"
    session.commit()

    publisher = FakePublisher()
    with pytest.raises(DeliveryBlockedError, match="source city"):
        await send(session, run, publisher)

    assert APPROVED_CHANNELS_BY_CITY == {"belgrade": APPROVED_CHANNEL_ID}
    assert publisher.calls == []
    assert run.delivery_status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("target,enabled", [(APPROVED_CHANNEL_ID, False), (-100123, True),
                                           (str(APPROVED_CHANNEL_ID), True)])
async def test_explicit_enable_and_numeric_target_required(reviewed, target, enabled):
    session, run = reviewed
    publisher = FakePublisher()
    with pytest.raises(DeliveryBlockedError):
        await deliver_reviewed(session, run.raw_item_id, publisher,
                               target_channel_id=target, enabled=enabled)
    assert publisher.calls == []


@pytest.mark.asyncio
async def test_related_flight_stops_before_bot_and_preserves_pending_receipt(reviewed, monkeypatch):
    from relocant_media.services.flight_review import FlightParent, FlightReviewRequired

    session, run = reviewed
    def guard(*a, **kw):
        raise FlightReviewRequired(FlightParent(12, 153))
    monkeypatch.setattr(channel_delivery, "guard_flight_delivery", guard)
    publisher = FakePublisher()
    with pytest.raises(DeliveryBlockedError, match="requires verified linked update"):
        await send(session, run, publisher)
    session.refresh(run)
    assert publisher.calls == []
    assert run.delivery_status == "pending"
    assert run.staging_message_id is None


@pytest.mark.asyncio
async def test_verified_followup_keeps_reply_path(reviewed, monkeypatch):
    from relocant_media.services import flight_review

    session, run = reviewed
    # Проверка реальной валидации linked/source-revision отдельно покрыта test_linked_updates.
    monkeypatch.setattr(channel_delivery, "revision_reply_target", lambda *a, **kw: 153)
    def forbidden(*a, **kw):
        raise AssertionError("Подтверждённое обновление уже прошло каноническую связь")
    monkeypatch.setattr(flight_review, "find_related_flight_cancellation", forbidden)
    class ReplyPublisher(FakePublisher):
        async def publish_followup(self, text, reply_to):
            self.calls.append((text, reply_to))
            return 156
    publisher = ReplyPublisher()
    result = await send(session, run, publisher)
    assert result.status == "sent"
    assert len(publisher.calls) == 1
