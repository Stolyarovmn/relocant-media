import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_editorial_integration import editorial_session as _editorial_session

from relocant_media.ops.candidates_cli import (
    aware_datetime,
    evidence_sha256,
    export_candidates,
    select_candidates,
)
from relocant_media.storage.models import EditorialRun, Post, RawItem, Source

editorial_session = _editorial_session
NOW = datetime(2026, 10, 19, tzinfo=UTC)


def test_local_practical_media_precedes_newer_national_news_without_changing_eligibility() -> None:
    from sqlalchemy import create_engine

    from relocant_media.storage.models import Base

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = Session(engine)
    for key, kind, title, hour in [
        ("world", "news_media", "Обсуждение международной политики", 5),
        ("sport", "news_media", "Матч в Белграде: результат игры", 4),
        ("local", "news_media", "У Београду изложба отвара врата посетиоцима", 1),
        ("official", "official", "Радови на градској мрежи", 0),
    ]:
        session.add(Source(id=key, city="belgrade", name=key, url=f"https://{key}.example.org",
                           source_type=kind, trust=1, enabled=True))
        session.flush()
        session.add(RawItem(source_id=key, external_id=key, url=f"https://{key}.example.org/1",
                            title=title, body=title, published_at=NOW + timedelta(hours=hour)))
    session.commit()
    result = select_candidates(
        session, city="belgrade", since=NOW, until=NOW + timedelta(days=1), limit=10,
        newest_first=True, source_priorities={"official": 2},
        locality_aliases=("Београд", "Београду", "Белград"), recent_source_counts={"local": 5},
    )
    assert [row["article_id"] for row in result["candidates"]] == [
        "official", "sport", "local", "world",
    ]
    assert result["eligible_count"] == 4
    assert session.scalar(select(func.count()).select_from(EditorialRun)) == 0
    session.close()
    engine.dispose()


def test_configured_place_prioritizes_gallery_without_promoting_national_organization() -> None:
    from sqlalchemy import create_engine

    from relocant_media.domain.city_profile import load_city_profile, load_queue_place_aliases
    from relocant_media.storage.models import Base

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        source = Source(id="media_nova", city="belgrade", name="Nova", url="https://nova.rs/",
                        source_type="news_media", ownership="media", auto_publish=True,
                        high_risk=False, trust=0.8, enabled=True)
        session.add(source)
        session.flush()
        fixtures = [
            ("national", "SANU predlaže izmene zakona o nauci",
             "Akademija je predstavila stavove o nacionalnoj politici nauke.", 5),
            ("foreign", "Otvara se nova galerija u Nišu",
             "Galerija u centru Niša predstavlja radove lokalnih umetnika.", 4),
            ("gallery", "SANU otvara novu galeriju u Knez Mihailovoj",
             "Galerija će biti otvorena u Ulici kneza Mihaila 36. Posetioci mogu da vide izložbu.",
             1),
        ]
        for key, title, body, hour in fixtures:
            session.add(RawItem(source_id=source.id, external_id=key,
                                url=f"https://nova.rs/kultura/{key}/", title=title, body=body,
                                published_at=NOW + timedelta(hours=hour)))
        session.commit()
        options = dict(city="belgrade", since=NOW, until=NOW + timedelta(days=1), limit=10,
                       newest_first=True, source_priorities={source.id: -1},
                       locality_aliases=load_city_profile("belgrade").geography.city_aliases)
        before = select_candidates(session, **options)
        assert [row["article_id"] for row in before["candidates"]] == [
            "national", "foreign", "gallery",
        ]
        after = select_candidates(session, **options,
                                  local_place_aliases=load_queue_place_aliases("belgrade"))
        assert [row["article_id"] for row in after["candidates"]] == [
            "gallery", "national", "foreign",
        ]
        assert before["eligible_count"] == after["eligible_count"] == 3
        assert session.scalar(select(func.count()).select_from(EditorialRun)) == 0
        assert (source.ownership, source.auto_publish, source.high_risk) == ("media", True, False)
    engine.dispose()


def test_local_interest_changes_order_but_transport_warning_stays_first(
    editorial_session: Session,
) -> None:
    session = editorial_session
    for key, title, hour in [
        ("warning", "Obustava saobraćaja u Geteovoj ulici", 0),
        ("mentioned", "Концерт джазового квартета", 1),
        ("unknown", "Выставка ботанической фотографии", 2),
    ]:
        session.add(Source(id=key, city="belgrade", name=key,
                           url=f"https://{key}.example.org", source_type="official",
                           trust=1, enabled=True))
        session.flush()
        session.add(RawItem(source_id=key, external_id=key,
                            url=f"https://{key}.example.org/event", title=title,
                            body=title, published_at=NOW + timedelta(hours=hour)))
    session.commit()
    result = select_candidates(session, city="belgrade", since=NOW,
                               until=NOW + timedelta(days=1), limit=3, newest_first=True,
                               source_priorities={"mentioned": 2})
    assert [row["article_id"] for row in result["candidates"]] == [
        "warning", "mentioned", "unknown"]
    assert session.scalar(select(func.count()).select_from(EditorialRun)) == 0


def test_weather_and_airport_disruptions_do_not_wait_behind_foreign_cancellations(
    editorial_session: Session,
) -> None:
    from relocant_media.ops.server_cycle import queue_priorities

    session = editorial_session
    fixtures = [
        ("foreign", "Obustava saobraćaja u Zagrebu", 5),
        ("national", "Американские выборы: новый опрос", 4),
        ("flood", "Ulice u Beogradu pod vodom zbog kiše", 2),
        ("flight", "Air Serbia: Poremećaji u avio-saobraćaju u Beogradu", 1),
        ("official", "Новая общая городская заметка", 0),
    ]
    for key, title, hour in fixtures:
        session.add(Source(id=key, city="belgrade", name=key,
                           url=f"https://{key}.example.org", trust=1, enabled=True,
                           source_type="official" if key == "official" else "news_media"))
        session.flush()
        session.add(RawItem(source_id=key, external_id=key,
                            url=f"https://{key}.example.org/1", title=title,
                            body=title, published_at=NOW + timedelta(hours=hour)))
    session.commit()
    options = dict(city="belgrade", since=NOW, until=NOW + timedelta(days=1),
                   newest_first=True, locality_aliases=("Београд", "Beograd"),
                   source_priorities=queue_priorities({}, [key for key, _, _ in fixtures
                                                          if key != "official"]))
    first = select_candidates(session, **options, limit=2)
    assert [row["article_id"] for row in first["candidates"]] == ["flood", "flight"]
    all_rows = select_candidates(session, **options, limit=10)
    assert all_rows["eligible_count"] == 5
    assert {row["article_id"] for row in all_rows["candidates"]} == {key for key, _, _ in fixtures}
    assert session.scalar(select(func.count()).select_from(EditorialRun)) == 0


def seed(session: Session) -> None:
    session.add_all([
        Source(id=key, city=city, name=key, url=f"https://example.org/{key}",
               source_type="official", trust=1, enabled=enabled)
        for key, city, enabled in [
            ("a", "belgrade", True), ("b", "belgrade", False), ("c", "other", True),
        ]
    ])
    session.flush()
    for external_id, source_id, date, url in [
        ("first", "a", NOW, "first"),
        ("second", "a", NOW + timedelta(hours=1), "second"),
        ("until", "a", NOW + timedelta(days=1), "until"),
        ("old", "a", NOW - timedelta(seconds=1), "old"),
        ("missing", "a", None, "missing"),
        ("disabled", "b", NOW, "disabled"),
        ("other", "c", NOW, "other"),
        ("reviewed", "a", NOW, "reviewed"),
        ("duplicate", "a", NOW, "reviewed"),
    ]:
        session.add(RawItem(
            source_id=source_id,
            external_id=external_id,
            url=f"https://example.org/{url}",
            title=f"Точный заголовок {url}",
            body=f"Точный\nтекст с пробелами  {url}",
            published_at=date,
        ))
    session.flush()
    reviewed = session.scalar(select(RawItem.id).where(RawItem.external_id == "reviewed"))
    assert reviewed is not None
    post = Post(city="belgrade", category="city", status="ready", title="Синтетическая квитанция",
                body="Уже отправленный синтетический материал", confidence=1,
                telegram_message_id=321)
    session.add(post)
    session.flush()
    session.add(EditorialRun(raw_item_id=reviewed, post_id=post.id,
                             outcome={"status": "ready"}, evidence={}, delivery_status="sent"))
    session.commit()


def test_export_selects_exact_window_and_excludes_reviewed_url(editorial_session: Session) -> None:
    seed(editorial_session)
    result = select_candidates(editorial_session, city="belgrade", since=NOW,
                               until=NOW + timedelta(days=1), limit=1)
    assert result["eligible_count"] == 2 and result["truncated"] is True
    assert [item["article_id"] for item in result["candidates"]] == ["first"]
    evidence = result["candidates"][0]["evidence"]
    assert evidence["body"] == "Точный\nтекст с пробелами  first"
    assert result["candidates"][0]["evidence_sha256"] == evidence_sha256(evidence)
    assert result["candidates"][0]["event"]["member_count"] == 1
    assert result["missing_published_at_count"] == 1
    assert result["excluded_missing_published_at"][0]["article_id"] == "missing"
    assert editorial_session.scalar(select(func.count()).select_from(EditorialRun)) == 1


def test_guides_are_candidates_without_a_publication_date_and_go_first() -> None:
    from sqlalchemy import create_engine

    from relocant_media.storage.models import Base

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    editorial_session = Session(engine)
    seed(editorial_session)
    editorial_session.add(Source(id="g", city="belgrade", name="g", url="https://example.org/g",
                                 source_type="official_guide", trust=1, enabled=True))
    editorial_session.flush()
    for external_id, age in (("guide-fresh", 3), ("guide-expired", 40)):
        editorial_session.add(RawItem(
            source_id="g", external_id=external_id, url=f"https://example.org/{external_id}",
            title=external_id, body="Tekst vodiča " * 20, published_at=None,
            ingested_at=NOW - timedelta(days=age),
        ))
    editorial_session.commit()

    result = select_candidates(editorial_session, city="belgrade", since=NOW,
                               until=NOW + timedelta(days=1), limit=1, newest_first=True)

    assert [item["article_id"] for item in result["candidates"]] == ["guide-fresh"]
    assert result["candidates"][0]["evidence"]["published_at"] is None
    everything = select_candidates(editorial_session, city="belgrade", since=NOW,
                                   until=NOW + timedelta(days=1), limit=10)
    ids = [item["article_id"] for item in everything["candidates"]]
    assert "guide-expired" not in ids and "missing" not in ids  # undated news stay excluded


def test_export_manifest_without_loading_runtime(
    editorial_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import builtins
    import os

    seed(editorial_session)
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name.startswith(("relocant_media.config", "relocant_media.ai", "relocant_media.bot")):
            raise AssertionError("Экспорт не должен загружать настройки, AI или Telegram")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    output = tmp_path / "new"
    result = export_candidates(city="belgrade", since=NOW, until=NOW + timedelta(days=1),
                               limit=50, output=output)
    assert json.loads((output / "manifest.json").read_text(encoding="utf-8")) == result
    assert result["candidate_count"] == 2
    with pytest.raises(ValueError, match="существует"):
        export_candidates(city="belgrade", since=NOW, until=NOW + timedelta(days=1),
                          limit=50, output=output)


def test_unreviewed_urls_are_deduplicated_before_count_and_limit(
    editorial_session: Session,
) -> None:
    seed(editorial_session)
    for external_id, published_at in [
        ("same-time-copy", NOW), ("later-copy", NOW + timedelta(hours=2)),
    ]:
        editorial_session.add(RawItem(
            source_id="a", external_id=external_id, url="https://example.org/first",
            title="Другой заголовок", body="Другой текст", published_at=published_at,
        ))
    editorial_session.commit()
    result = select_candidates(editorial_session, city="belgrade", since=NOW,
                               until=NOW + timedelta(days=1), limit=2)
    assert result["eligible_count"] == result["candidate_count"] == 2
    assert result["truncated"] is False
    assert [item["article_id"] for item in result["candidates"]] == ["first", "second"]


def test_reviewed_event_from_another_source_does_not_reenter_queue(
    editorial_session: Session,
) -> None:
    seed(editorial_session)
    editorial_session.add(
        Source(
            id="d",
            city="belgrade",
            name="d",
            url="https://example.org/d",
            source_type="media",
            trust=1,
            enabled=True,
        )
    )
    editorial_session.flush()
    editorial_session.add(
        RawItem(
            source_id="d",
            external_id="reviewed-from-d",
            url="https://example.org/d/reviewed-story",
            title="Точный заголовок reviewed",
            body="Независимый пересказ того же события",
            published_at=NOW + timedelta(hours=2),
        )
    )
    editorial_session.commit()

    result = select_candidates(
        editorial_session,
        city="belgrade",
        since=NOW,
        until=NOW + timedelta(days=1),
        limit=50,
    )

    assert "reviewed-from-d" not in {
        item["article_id"] for item in result["candidates"]
    }


@pytest.mark.parametrize("environment", ["production", "prod", "development", ""])
def test_environment_rejected_before_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, environment: str,
) -> None:
    from relocant_media.ops import candidates_cli

    monkeypatch.setenv("APP_ENV", environment)
    monkeypatch.setattr(candidates_cli, "create_engine",
                        lambda *a, **kw: pytest.fail("БД не должна открываться"))
    with pytest.raises(ValueError, match="staging"):
        export_candidates(city="belgrade", since=NOW, until=NOW + timedelta(days=1),
                          limit=5, output=tmp_path / "new")


@pytest.mark.parametrize("limit", [0, 51])
def test_invalid_window_limit_and_timezone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, limit: int,
) -> None:
    monkeypatch.setenv("APP_ENV", "staging")
    with pytest.raises(ValueError):
        export_candidates(city="belgrade", since=NOW, until=NOW,
                          limit=limit, output=tmp_path / "new")
    with pytest.raises(ValueError):
        aware_datetime("2026-10-19T00:00:00")


def test_verified_media_queue_behind_official_sources_even_when_newer() -> None:
    from sqlalchemy import create_engine

    from relocant_media.ops.server_cycle import queue_priorities
    from relocant_media.storage.models import Base

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = Session(engine)
    for source_id, source_type in (("off", "official_city_news"), ("med", "news_media")):
        session.add(Source(id=source_id, city="belgrade", name=source_id,
                           url=f"https://example.org/{source_id}", source_type=source_type,
                           trust=1, enabled=True))
    session.flush()
    for source_id, external_id, when in (("off", "official-older", NOW),
                                         ("med", "media-newer", NOW + timedelta(hours=3))):
        session.add(RawItem(source_id=source_id, external_id=external_id,
                            url=f"https://example.org/{external_id}", title=external_id,
                            body="Tekst " * 30, published_at=when,
                            published_at_precision="instant"))
    session.commit()
    window = dict(city="belgrade", since=NOW, until=NOW + timedelta(days=1), limit=1,
                  newest_first=True)

    newest = select_candidates(session, **window)
    ordered = select_candidates(session, **window,
                                source_priorities=queue_priorities({}, ["med"]))

    assert [c["article_id"] for c in newest["candidates"]] == ["media-newer"]  # the problem
    assert [c["article_id"] for c in ordered["candidates"]] == ["official-older"]
    assert queue_priorities({"off": 2, "x": -1}, ["med"]) == {"off": 2, "x": -1, "med": -2}


def test_full_window_excludes_stale_high_priority_and_keeps_local_away_sport(editorial_session):
    session = editorial_session
    for raw_id, kind, ownership, title, age in (
        (1001, "official_city_news", "official", "Прежняя запись совета", 9),
        (1002, "news_media", "media", "Партизан выиграл выездной матч", 0.3),
        (1003, "news_media", "media", "Результаты выборов в Аргентине", 0.1),
    ):
        source_id = f"freshness-{raw_id}"
        session.add(Source(id=source_id, city="belgrade", name=source_id,
                           url=f"https://example.org/{source_id}", source_type=kind,
                           trust=1, enabled=True, ownership=ownership))
        session.flush()
        session.add(RawItem(id=raw_id, source_id=source_id, external_id=str(raw_id),
                            url=f"https://example.org/{raw_id}", title=title, body=title,
                            published_at=NOW - timedelta(days=age),
                            published_at_precision="instant"))
    session.commit()
    options = {
        "city": "belgrade", "since": NOW - timedelta(days=10), "until": NOW,
        "limit": 1, "newest_first": True, "allowed_raw_ids": {1001, 1002, 1003},
        "source_priorities": {"freshness-1001": 4, "freshness-1002": -1, "freshness-1003": -1},
    }

    previous = select_candidates(session, **options)
    assert previous["candidates"][0]["raw_item_id"] == 1001
    supported = select_candidates(session, **options, freshness_timezone="Europe/Belgrade",
                                  local_sports_club_aliases=("Партизан",))
    assert supported["candidates"][0]["raw_item_id"] == 1002
    assert supported["freshness_discarded"] == {"publication_older_than_seven_days": 1}
    assert supported["eligible_count"] == 2
    assert session.get(EditorialRun, 1001) is None
