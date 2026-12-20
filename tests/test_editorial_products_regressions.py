from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session
from test_server_cycle import seeded as server_seeded

from relocant_media.ai.package import context_sha256, draft_sha256
from relocant_media.domain.dedup import find_repeated_publication
from relocant_media.ops import server_cycle
from relocant_media.services.editorial_products import present_draft, recent_publications
from relocant_media.storage.models import EditorialRun, Post, RawItem

seeded = server_seeded


def _history_row(
    session, source_id, token, *, created_at, published_at=None,
    status="ready", delivery_status="sent", body="Опубликованная городская новость.",
):
    raw = RawItem(
        source_id=source_id, external_id=f"history-{token}",
        url=f"https://example.com/history/{token}",
        title=f"Отдельный источник {token}", body=f"Самостоятельный исходник {token}",
        published_at=None,
    )
    post = Post(
        city="belgrade", category="transport", status=status,
        title=f"Публикация {token}", body=body, confidence=Decimal("0.99"),
        created_at=created_at, published_at=published_at,
    )
    session.add_all([raw, post])
    session.flush()
    session.add(EditorialRun(
        raw_item_id=raw.id, post_id=post.id, evidence={},
        outcome={"status": status, "ranking": {"selection": {"rubric_id": "city_changes"}}},
        delivery_status=delivery_status,
    ))
    return post


def test_utility_comparisons_only_receive_recent_public_receipts():
    from relocant_media.services.editorial_products import published_comparisons

    now = datetime.now(UTC)
    row = dict(published_at=now.isoformat(), status="published", telegram_message_id=40,
               title="Событие", body="Опубликованный текст", internal="закрытые данные")
    hidden = [
        dict(row, status="ready"), dict(row, telegram_message_id=None),
        dict(row, telegram_message_id=True), dict(row, telegram_message_id=0),
        dict(row, published_at=(now - timedelta(hours=25)).isoformat()),
        dict(row, published_at=(now + timedelta(minutes=1)).isoformat()),
    ]
    assert published_comparisons([*hidden, row], now=now) == (
        (now.isoformat(), row["title"], row["body"]),)


def test_shorter_retelling_is_a_hint_even_with_different_word_endings():
    from relocant_media.domain.dedup import related_publications

    heading = "Жители Озёрного и Горного попросили перенести производство"
    old = ("Жители Озёрного и Горного вышли на протест с требованием перенести "
           "производство из бывшего депо. Жители уже направили обращение в мэрию.")
    new = ("Жители Озёрного и Горного провели протест с требованием переноса "
           "производства из бывшего депо.")
    title = "Жители Озёрного и Горного попросили перенести предприятие"
    assert find_repeated_publication(title, new, [(1, heading, old)]) is None
    related = related_publications(title, new, [("дата", heading, old)] * 3)
    assert len(related) == 2 and related[0]["body"] == old
    assert not related_publications(title, new, [("дата", heading, "Другой сюжет")])


def test_forty_newer_held_drafts_do_not_hide_published_history(seeded):
    engine, raw_id, _ = seeded
    now = datetime.now(UTC)
    with Session(engine) as session:
        source_id = session.get(RawItem, raw_id).source_id
        sent = _history_row(
            session, source_id, "sent", created_at=now - timedelta(hours=2),
            published_at=now - timedelta(hours=1),
        )
        queued = _history_row(
            session, source_id, "queued", created_at=now - timedelta(minutes=50),
            delivery_status="pending",
        )
        for index in range(40):
            _history_row(
                session, source_id, f"held-{index}",
                created_at=now - timedelta(minutes=40 - index),
                status="human_review", delivery_status="pending",
            )
        session.commit()

        history = recent_publications(session, "belgrade", now=now)

        assert [(item["id"], item["status"]) for item in history] == [
            (queued.id, "ready"), (sent.id, "published"),
        ]
        assert all(item["rubric_id"] == "city_changes" for item in history)


def test_history_window_uses_actual_publication_date_for_delayed_draft(seeded):
    engine, raw_id, _ = seeded
    now = datetime.now(UTC)
    with Session(engine) as session:
        source_id = session.get(RawItem, raw_id).source_id
        delayed = _history_row(
            session, source_id, "delayed", created_at=now - timedelta(days=10),
            published_at=now - timedelta(hours=1),
        )
        _history_row(
            session, source_id, "old", created_at=now - timedelta(days=10),
            published_at=now - timedelta(days=8),
        )
        session.commit()

        history = recent_publications(session, "belgrade", now=now)

        assert [item["id"] for item in history] == [delayed.id]
        assert datetime.fromisoformat(history[0]["published_at"]) == now - timedelta(hours=1)


def test_duplicate_created_by_repair_is_rejected_before_package_import(
    seeded, tmp_path, monkeypatch,
):
    engine, raw_id, provider = seeded
    now = datetime.now(UTC)
    previous_body = provider._responses["draft"].body
    provider._responses["draft"] = provider._responses["draft"].model_copy(update={
        "body": previous_body + " После работ компания обещает проверить качество воды.",
    })
    with Session(engine) as session:
        source_id = session.get(RawItem, raw_id).source_id
        previous = _history_row(
            session, source_id, "previous", created_at=now - timedelta(hours=2),
            published_at=now - timedelta(hours=1), body=previous_body,
        )
        session.commit()
        previous_id, previous_title = previous.id, previous.title

    repairs = []

    def repair_and_review(package, provider, live_documents, **kwargs):
        # Первый текст ещё содержит добавочную деталь и не совпадает с прошлым постом.
        assert find_repeated_publication(
            package.outcome.draft.title, package.outcome.draft.body,
            [(previous_id, previous_title, previous_body)],
        ) is None
        repaired = present_draft(
            package.outcome.draft.model_copy(update={"body": previous_body}),
            package.presentation,
            category=package.outcome.ranking.category,
        )
        package = package.model_copy(update={
            "outcome": package.outcome.model_copy(update={"draft": repaired}),
        })
        digest = context_sha256(package)
        reviews = tuple(review.model_copy(update={
            "context_sha256": digest, "draft_sha256": draft_sha256(repaired),
            "reviewed_at": datetime.now(UTC), "verdict": "approve", "score": 94,
            "flags": (), "live_source_checked": True,
        }) for review in package.reviews)
        repairs.append(True)
        return package.model_copy(update={"reviews": reviews})

    def forbidden_import(*args, **kwargs):
        raise AssertionError("Повтор после ремонта не должен попадать в импорт готового пакета")

    monkeypatch.setattr(server_cycle, "review_with_repairs", repair_and_review)
    monkeypatch.setattr(server_cycle, "import_package", forbidden_import)

    result = server_cycle.prepare_reviewed(engine, raw_id, provider, tmp_path)

    assert repairs == [True]
    assert provider.calls == ["rank", "claims", "verify", "draft"]
    assert result["status"] == "skipped"
    assert result["reason"] == f"draft_repeats_recent_post:{previous_id}"
    with Session(engine) as session:
        run = session.get(EditorialRun, raw_id)
        assert run.outcome["status"] == "skipped"
        assert run.outcome["draft"] is None
        assert run.post_id is None
        assert session.scalars(select(Post.id)).all() == [previous_id]


def test_retold_transport_story_is_skipped_before_reviews(seeded, tmp_path, monkeypatch):
    # #333: другой источник пересказал ту же новость про линию 82 — второго поста нет.
    engine, raw_id, provider = seeded
    now = datetime.now(UTC)
    provider._responses["draft"] = provider._responses["draft"].model_copy(update={
        "title": "Автобус №82 изменит маршрут до 11 декабря",
        "body": "С 17 ноября по 11 декабря автобус №82 идёт в объезд из-за работ.",
    })
    with Session(engine) as session:
        source_id = session.get(RawItem, raw_id).source_id
        previous = _history_row(
            session, source_id, "line-82", created_at=now - timedelta(hours=5),
            published_at=now - timedelta(hours=4),
            body="Маршрут 82 с 17.11 до 11.12 пойдёт по временной схеме.",
        )
        previous.title = "Линия 82: объезд с 17.11 по 11.12"
        session.commit()
        previous_id = previous.id

    def forbidden_reviews(*args, **kwargs):
        raise AssertionError("Повтор истории не должен тратить независимые ревью")

    monkeypatch.setattr(server_cycle, "review_with_repairs", forbidden_reviews)
    result = server_cycle.prepare_reviewed(engine, raw_id, provider, tmp_path)

    assert result["status"] == "skipped"
    assert result["reason"] == f"draft_repeats_recent_story:{previous_id}"
