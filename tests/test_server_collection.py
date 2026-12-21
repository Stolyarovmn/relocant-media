import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from test_transport_map import _map_html, _notice

from relocant_media.collectors.base import RawItem as CollectedItem
from relocant_media.collectors.cukarica_news import CukaricaExtractionError
from relocant_media.collectors.news_discovery import NewsDiscoveryFeed, NewsLead
from relocant_media.collectors.telegram_topics import TopicLead
from relocant_media.ops import collection_timing, server_cycle
from relocant_media.ops.server_cycle import municipal_feeds
from relocant_media.storage.models import EditorialRun, RawItem
from relocant_media.storage.sqlite_schema import initialize_sqlite

NOW = datetime(2026, 10, 20, 18, tzinfo=UTC)
BEOGRAD = "https://www.beograd.rs/lat/beoinfo-vesti/a116299/radovi.html"
CUKARICA = "https://www.cukarica.rs/vest/123-radovi/"


@pytest.fixture
def collection(tmp_path, monkeypatch):
    path = tmp_path / "test.sqlite3"
    initialize_sqlite(path)
    engine = create_engine(f"sqlite:///{path}")
    cards, articles, requests, channel_results = [], {}, [], {}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(server_cycle, "datetime", Clock)
    monkeypatch.setattr(server_cycle, "venue_sources", lambda: {})
    monkeypatch.setattr(server_cycle, "sports_sources", lambda: {})
    monkeypatch.setattr(server_cycle, "municipal_feeds", lambda: {})
    monkeypatch.setattr(server_cycle, "parse_beograd_news_list", lambda *_: cards)
    monkeypatch.setattr(server_cycle, "parse_cukarica_news_list", lambda *_: [])
    monkeypatch.setattr(server_cycle, "load_verified_news_feeds", lambda _: ())
    real_client = httpx.AsyncClient

    def handle(request):
        requests.append(str(request.url))
        return httpx.Response(200, text="Публичная страница")

    monkeypatch.setattr(server_cycle.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs
    ))

    class Collector:
        def __init__(self, source, client):
            self.client = client

        async def collect_url(self, url):
            await self.client.get(url, follow_redirects=False)
            return articles[url]

    monkeypatch.setattr(server_cycle, "BelgradeArticleCollector", Collector)
    monkeypatch.setattr(server_cycle, "CukaricaNewsCollector", Collector)

    async def topics(channel, client, **kwargs):
        value = channel_results.get(channel, [])
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(server_cycle, "collect_topics", topics)

    def no_ai(*args, **kwargs):
        raise AssertionError("Сбор и отсев не должны вызывать ИИ")

    monkeypatch.setattr(server_cycle.ServerAI, "generate_json", no_ai)
    yield engine, cards, articles, requests, channel_results
    engine.dispose()


def item(age, *, url=BEOGRAD, body="Самостоятельный первоисточник"):
    return CollectedItem(
        source_id="cukarica_news" if url == CUKARICA else "city_beograd_news",
        external_id="123" if url == CUKARICA else "116299", url=url,
        title="Изменение городской инфраструктуры", body=body,
        published_at=NOW - age,
    )


def rows(engine):
    with Session(engine) as session:
        return [(r.source_id, r.url, r.body) for r in session.scalars(select(RawItem))]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["intake", "full", "timeout"])
async def test_municipal_notices_only_enter_the_full_cycle_when_fresh(
    collection, monkeypatch, mode,
):
    from relocant_media.collectors.obrenovac_news import ObrenovacNewsCollector

    engine, _, _, _, _ = collection
    monkeypatch.setattr(server_cycle, "municipal_feeds", municipal_feeds)
    calls = []
    url = "https://obrenovac.rs/obavestenje-gradjanima/"
    fresh = CollectedItem(
        "obrenovac_news", url, url, "Радови у Обреновцу", "Промена режима саобраћаја.",
        NOW - timedelta(hours=1), published_at_precision="instant",
    )

    async def notices(self):
        calls.append(self)
        if mode == "timeout":
            raise TimeoutError
        self.item_failures = [{"error_type": "ValueError"}]
        return [fresh, replace(fresh, url=url + "old/", external_id="old",
                               published_at=NOW - timedelta(days=6))]

    monkeypatch.setattr(ObrenovacNewsCollector, "collect", notices)
    result = await server_cycle.collect_sources(engine, submissions_only=mode == "intake")
    assert rows(engine) == ([(fresh.source_id, url, fresh.body)] if mode == "full" else [])
    if mode == "intake":
        assert not calls and "municipal_feeds" not in result["collection_seconds"]
        return
    assert len(calls) == 1 and "municipal_feeds" in result["collection_seconds"]
    counts = result["source_counts"][fresh.source_id]
    if mode == "timeout":
        assert counts["municipal_failed"] == 1
    else:
        assert counts == {"articles": 2, "deferred": 1, "article_errors": 1, "beyond_limit": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("submissions_only", [True, False])
async def test_sports_sources_are_polled_only_during_editorial_collection(
    collection, monkeypatch, submissions_only,
):
    from pathlib import Path

    from relocant_media.sources.registry import load_source_file

    engine, _, _, _, _ = collection
    directory = Path("cities/belgrade/sources")
    local = load_source_file(directory / "basketball_crvena_zvezda.yaml")
    sources = {local.id: local}
    monkeypatch.setattr(server_cycle, "sports_sources", lambda: sources)
    url = "https://kkcrvenazvezda.rs/news/rezultat-evrolige"
    result_item = CollectedItem(
        local.id, url, url, "Результат матча Евролиги в Белграде", "Местный клуб выиграл 84:78.",
        NOW - timedelta(hours=1), published_at_precision="instant",
    )
    collected = []

    class SportsCollector:
        def __init__(self, source_id):
            self.source_id = source_id

        async def collect(self):
            collected.append(self.source_id)
            return [result_item]

    build = server_cycle.build_collector
    monkeypatch.setattr(
        server_cycle, "build_collector",
        lambda source, client: SportsCollector(source.id) if source.id in sources
        else build(source, client),
    )
    result = await server_cycle.collect_sources(engine, submissions_only=submissions_only)
    assert collected == ([] if submissions_only else [local.id])
    assert ("parallel_sources" in result["collection_seconds"]) is not submissions_only
    assert result["sports_items"] == (0 if submissions_only else 1)
    assert ((local.id, url, result_item.body) in rows(engine)) is not submissions_only


@pytest.mark.asyncio
async def test_road_map_notices_are_collected_without_an_editorial_anchor(collection, monkeypatch):
    engine, _, _, _, _ = collection
    document = _notice()

    class MapCollector:
        def __init__(self, source, client):
            pass

        async def collect(self, *, limit):
            assert limit > 0
            return [CollectedItem(**document.model_dump(), external_id="bgprevoz-1151",
                                  source_html=_map_html(line=True))]

    monkeypatch.setattr(server_cycle, "BgprevozChangesCollector", MapCollector)
    result = await server_cycle.collect_sources(engine)
    assert result["transport_map_notices"] == 1
    assert {"city_pages", "water_utility", "transport_map", "queue_triage"} <= (
        result["collection_seconds"].keys()
    )
    with Session(engine) as session:
        raw = session.scalar(select(RawItem).where(RawItem.url == document.url))
        assert raw is not None and raw.published_at is None
        assert session.get(EditorialRun, raw.id) is None


def test_collection_timer_counts_repeated_and_interrupted_attempts(monkeypatch):
    ticks = iter((10, 11, 20, 24))
    monkeypatch.setattr(collection_timing, "monotonic", lambda: next(ticks))
    durations = {}
    with collection_timing.measure_collection(durations, "city_pages"):
        pass
    with pytest.raises(TimeoutError), collection_timing.measure_collection(durations, "city_pages"):
        raise TimeoutError
    assert durations == {"city_pages": 5}


@pytest.mark.asyncio
async def test_traffic_secretariat_notice_is_ingested_with_nights_and_stable_identity(
    collection, monkeypatch,
):
    from test_bgsaobracaj_notices import ARTICLE, SOURCE, article_html

    from relocant_media.collectors.bgsaobracaj_notices import parse_notice_article
    from relocant_media.ops.candidates_cli import select_candidates

    engine, _, _, _, _ = collection
    now = datetime(2026, 11, 23, 5, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(server_cycle, "datetime", Clock)
    notice = parse_notice_article(article_html(), SOURCE, ARTICLE)
    archived_article_url = ARTICLE.replace("/5437/", "/5423/")
    older_notice = parse_notice_article(
        article_html().replace("20/11/2026", "13/11/2026"), SOURCE, archived_article_url,
    )

    class Collector:
        async def collect(self):
            return [notice, older_notice]

    build = server_cycle.build_collector
    monkeypatch.setattr(server_cycle, "build_collector", lambda source, client:
                        Collector() if source.id == SOURCE.id else build(source, client))
    result = await server_cycle.collect_sources(engine)
    assert result["traffic_secretariat_items"] == 2
    assert result["traffic_secretariat_map_only"] == 1
    with Session(engine) as session:
        saved = session.scalar(select(RawItem).where(RawItem.url == archived_article_url))
        assert saved is not None
        manifest = select_candidates(session, city="belgrade", since=now - timedelta(days=5),
                                     until=now, limit=10)
        assert [item["article_id"] for item in manifest["candidates"]] == ["5437"]
        assert manifest["candidates"][0]["evidence"]["url"] == ARTICLE
        assert manifest["candidates"][0]["evidence"]["body"] == notice.body


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, 404, 410, 429, 503])
async def test_broken_city_card_does_not_hide_its_neighbour(collection, monkeypatch, status):
    engine, cards, _, _, _ = collection
    good = item(timedelta(hours=1))
    bad = replace(good, url=BEOGRAD.replace("116299", "116298"), external_id="116298")
    cards.extend([bad, good])
    calls = []

    class Collector:
        def __init__(self, *args):
            pass

        async def collect_url(self, url):
            calls.append(url)
            if url == bad.url:
                if status is None:
                    raise server_cycle.ArticleExtractionError("PRIVATE")
                httpx.Response(status, request=httpx.Request("GET", url)).raise_for_status()
            return good

    monkeypatch.setattr(server_cycle, "BelgradeArticleCollector", Collector)
    result = await server_cycle.collect_sources(engine)
    counts = result["source_counts"]["city_beograd_news"]
    if status in (429, 503):
        assert counts["list_failed"] >= 1 and good.url not in calls
        assert not rows(engine)
    else:
        assert counts["invalid_article" if status is None else "removed_article"] >= 1
        assert good.url in calls and rows(engine) == [("city_beograd_news", good.url, good.body)]
    assert "PRIVATE" not in json.dumps(counts) and bad.url not in json.dumps(counts)


@pytest.mark.asyncio
async def test_media_feed_failures_are_separate_from_usable_articles(collection, monkeypatch):
    engine, *_ = collection
    configs = server_cycle.media_sources()
    media = {name: configs[name] for name in ("media_nova", "media_danas")}
    monkeypatch.setattr(server_cycle, "media_sources", lambda: media)
    real_build = server_cycle.build_collector

    class Collector:
        item_failures = [{"url": "PRIVATE"}]
        beyond_limit = 2

        def __init__(self, key):
            self.key = key

        async def collect(self):
            if self.key == "media_nova":
                raise ValueError("PRIVATE")
            return [replace(item(timedelta(hours=2)), source_id=self.key,
                            url="https://www.danas.rs/vesti/drustvo/vest/")]

    monkeypatch.setattr(server_cycle, "build_collector", lambda s, c: (
        Collector(s.id) if s.id in media else real_build(s, c)))
    result = await server_cycle.collect_sources(engine)
    counts = result["source_counts"]
    assert counts["media_nova"]["media_failed"] == 1
    assert counts["media_danas"] == {
        "articles": 1, "deferred": 0, "article_errors": 1, "beyond_limit": 2,
    }
    assert "PRIVATE" not in json.dumps(counts)
    assert rows(engine)[0][0] == "media_danas"
    intake = await server_cycle.collect_sources(engine, submissions_only=True)
    assert "source_counts" not in intake


@pytest.mark.asyncio
async def test_broken_municipal_article_does_not_hide_next_card(collection, monkeypatch):
    engine, _, _, _, _ = collection
    good = item(timedelta(hours=1), url=CUKARICA)
    bad = replace(good, url=CUKARICA.replace("123-", "122-"), external_id="122")

    class MunicipalCollector:
        def __init__(self, source, client):
            pass

        async def collect_url(self, url):
            if url == bad.url:
                raise CukaricaExtractionError("article excerpt missing")
            return good

    monkeypatch.setattr(server_cycle, "parse_cukarica_news_list", lambda *_: [bad, good])
    monkeypatch.setattr(server_cycle, "CukaricaNewsCollector", MunicipalCollector)
    result = await server_cycle.collect_sources(engine)
    assert result["failures"] >= 1
    assert rows(engine) == [("cukarica_news", CUKARICA, good.body)]


@pytest.mark.asyncio
async def test_ten_day_old_card_never_fetches_full_article_or_spends_ai(collection, tmp_path):
    engine, cards, _, requests, _ = collection
    cards.append(item(timedelta(days=10), body="Спектакль уже завершился"))
    result = await server_cycle.collect_sources(engine, output=tmp_path)
    assert BEOGRAD not in requests
    assert rows(engine) == []
    assert result["discarded_before_article_fetch"] == 2  # Две городские ленты.
    assert result["raw_items_written"] == 0
    triage = json.loads((tmp_path / "triage.json").read_text(encoding="utf-8"))
    assert triage["ai_calls"] == 0
    assert "Спектакль" not in json.dumps(triage, ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("age,expected", [(timedelta(hours=1), 1), (timedelta(days=3), 0)])
async def test_article_freshness_before_persistence_without_ai(collection, age, expected):
    engine, cards, articles, requests, _ = collection
    article = item(age)
    cards.append(article)
    articles[BEOGRAD] = article
    result = await server_cycle.collect_sources(engine)
    assert requests.count(BEOGRAD) == 1
    assert result["raw_items_written"] == expected
    assert len(rows(engine)) == expected
    assert result["discarded_before_persistence"] == 1 - expected


@pytest.mark.asyncio
async def test_day_precision_boundary_is_visible_as_hold_without_ai(collection, tmp_path):
    from relocant_media.storage.models import EditorialRun

    engine, cards, articles, _, _ = collection
    article = replace(item(timedelta(days=2)), published_at_precision='day')
    cards.append(article)
    articles[BEOGRAD] = article
    result = await server_cycle.collect_sources(engine, output=tmp_path)
    assert result['metadata_holds'] == 1 and result['raw_items_written'] == 1
    assert result['discarded_before_persistence'] == 0
    with Session(engine) as session:
        run = session.scalar(select(EditorialRun))
        assert run.outcome['status'] == 'human_review'
        assert run.outcome['reason'] == 'publication_day_straddles_news_window'
        assert run.outcome['ai_calls'] == 0


@pytest.mark.asyncio
async def test_channel_text_is_never_evidence_only_allowlisted_primary_links(collection, tmp_path):
    engine, _, articles, requests, channels = collection
    articles.update({BEOGRAD: item(timedelta(hours=1)),
                     CUKARICA: item(timedelta(hours=1), url=CUKARICA)})
    arbitrary = ("https://127.0.0.1/private", "https://evil.test/article",
                 "https://beograd.rs.evil.test/lat/beoinfo-vesti/a116299/radovi.html",
                 "http://www.beograd.rs/lat/beoinfo-vesti/a116299/radovi.html")
    channels[server_cycle.DEFAULT_CHANNELS[0]] = [TopicLead(
        channel=server_cycle.DEFAULT_CHANNELS[0], message_id=10,
        url="https://t.me/beogradske_vesti/10", published_at=NOW,
        observed_at=NOW, text="УНИКАЛЬНЫЙ ТЕКСТ КАНАЛА", views=None,
        outbound_urls=(BEOGRAD, CUKARICA, *arbitrary),
    )]
    result = await server_cycle.collect_sources(engine, output=tmp_path)
    assert result["raw_items_written"] == 2
    assert {r[1] for r in rows(engine)} == {BEOGRAD, CUKARICA}
    assert all(r[2] == "Самостоятельный первоисточник" for r in rows(engine))
    assert not set(arbitrary) & set(requests)
    audit = (tmp_path / "channel-topics.json").read_text(encoding="utf-8")
    assert "УНИКАЛЬНЫЙ ТЕКСТ КАНАЛА" not in audit
    assert '"body"' not in audit and '"text"' not in audit
    assert len(audit) < 2000
    assert json.loads(audit)["publication_evidence"] is False


@pytest.mark.asyncio
async def test_unavailable_channel_is_isolated_and_missing_primary_uses_no_ai(collection, tmp_path):
    engine, _, _, _, channels = collection
    channels[server_cycle.DEFAULT_CHANNELS[0]] = httpx.ReadTimeout("Недоступен")
    channels[server_cycle.DEFAULT_CHANNELS[1]] = [TopicLead(
        channel=server_cycle.DEFAULT_CHANNELS[1], message_id=1,
        url="https://t.me/sta_imas_beograd/1", published_at=NOW,
        observed_at=NOW, text="Непроверенная тема", outbound_urls=(), views=None,
    )]
    result = await server_cycle.collect_sources(engine, output=tmp_path)
    assert result["channel_failures"] == 1
    assert result["channel_leads"] == 1
    assert rows(engine) == []
    audit = json.loads((tmp_path / "channel-topics.json").read_text(encoding="utf-8"))
    assert audit["topics"][0]["status"] == "deferred_missing_primary_source"
    assert audit["topics"][0]["ai_calls"] == 0
    assert audit["failures"][0]["error_type"] == "ReadTimeout"


@pytest.mark.asyncio
async def test_repeated_channel_link_to_stale_primary_is_never_reported_resolved(
    collection, tmp_path,
):
    engine, _, articles, _, channels = collection
    articles[BEOGRAD] = item(timedelta(days=3))
    for channel in server_cycle.DEFAULT_CHANNELS[:2]:
        channels[channel] = [TopicLead(
            channel=channel, message_id=1, url=f"https://t.me/{channel}/1",
            published_at=NOW, observed_at=NOW, text="Непроверенная тема", views=None,
            outbound_urls=(BEOGRAD,),
        )]
    await server_cycle.collect_sources(engine, output=tmp_path)
    assert rows(engine) == []
    audit = json.loads((tmp_path / "channel-topics.json").read_text(encoding="utf-8"))
    assert len(audit["topics"]) == 2
    assert all(t["status"] == "deferred_missing_primary_source" for t in audit["topics"])


@pytest.mark.asyncio
async def test_news_rss_lead_only_persists_independent_primary_source(
    collection, tmp_path, monkeypatch,
):
    engine, _, articles, _, _ = collection
    articles[BEOGRAD] = item(timedelta(hours=1))
    feed = NewsDiscoveryFeed(
        source_id="rts_news",
        source_url="https://www.rts.rs/vesti/",
        feed_url="https://www.rts.rs/vesti/rss.html",
    )
    monkeypatch.setattr(server_cycle, "load_verified_news_feeds", lambda _: (feed,))

    async def news(*args, observation, **kwargs):
        observation.update(status="partial", fetched_items=2, fresh_items=1, item_failures=[
            {"url": feed.feed_url, "error_type": "ValueError",
             "error_message": "missing publication timestamp"},
        ])
        return [NewsLead(
            source_id="rts_news",
            url="https://www.rts.rs/vesti/drustvo/6067000/izmena.html",
            published_at=NOW,
            observed_at=NOW,
            text="УНИКАЛЬНЫЙ ТЕКСТ СМИ",
            outbound_urls=(BEOGRAD, "https://evil.example/story"),
        )]

    monkeypatch.setattr(server_cycle, "collect_news_feed", news)

    result = await server_cycle.collect_sources(engine, output=tmp_path)

    assert result["news_leads"] == 1
    assert result["raw_items_written"] == 1
    assert rows(engine) == [
        ("city_beograd_news", BEOGRAD, "Самостоятельный первоисточник")
    ]
    audit_text = (tmp_path / "news-topics.json").read_text(encoding="utf-8")
    assert "УНИКАЛЬНЫЙ ТЕКСТ СМИ" not in audit_text
    assert '"body"' not in audit_text and '"text"' not in audit_text
    audit = json.loads(audit_text)
    assert audit["publication_evidence"] is False
    assert audit["topics"][0]["status"] == "primary_source_resolved"
    assert audit["topics"][0]["source_id"] == "rts_news"
    assert audit["feeds"][0]["status"] == "partial"
    assert audit["feeds"][0]["item_failures"][0]["url"] == feed.feed_url


@pytest.mark.asyncio
async def test_runtime_union_coverage_and_blocked_messengers_are_observed(
    collection, tmp_path, monkeypatch,
):
    engine, _, _, _, _ = collection
    checked = []

    async def topics(channel, client, *, observation, **kwargs):
        checked.append(channel)
        observation.update(status="freshness_unknown", leads=0)
        return []

    monkeypatch.setattr(server_cycle, "collect_topics", topics)
    monkeypatch.setattr(server_cycle, "runtime_channels_for_city", lambda _: ("newchannel",))
    await server_cycle.collect_sources(engine, output=tmp_path)
    report = json.loads((tmp_path / "messenger-coverage.json").read_text())
    assert checked == ["newchannel"]
    assert report["interval_coverage"] == "partial"
    assert report["sources"][0] == {
        "channel": "newchannel", "status": "freshness_unknown", "leads": 0,
    }
    blocked = [row for row in report["sources"] if row.get("platform") in {"viber", "whatsapp"}]
    assert len(blocked) == 7
    assert all(row["status"] == "blocked_no_message_access" for row in blocked)
    assert report["web_fallback_is_messenger_access"] is False
