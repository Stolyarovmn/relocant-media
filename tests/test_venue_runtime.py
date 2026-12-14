"""Venue integration checks use public feed fixtures and no AI/network services."""
import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from relocant_media.ai.models import EvidenceDocument
from relocant_media.ai.package import EditorialPackage
from relocant_media.collectors import venue_feed
from relocant_media.collectors.base import RawItem as CollectedRawItem
from relocant_media.ops import server_cycle
from relocant_media.sources.registry import ExtractionConfig, load_source_registry
from relocant_media.storage.models import RawItem
from relocant_media.storage.sqlite_schema import initialize_sqlite

NOW = datetime(2026, 10, 20, 20, tzinfo=UTC)
URL = "https://museum.example/event/"
BODY = "Koncert 25. oktobra 2026. u 20 časova u muzeju. " * 8


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    path = tmp_path / 'venue.sqlite3'
    initialize_sqlite(path)
    engine = create_engine(f'sqlite:///{path}')
    original = load_source_registry(Path('cities/belgrade/sources'))[0]
    venue = original.model_copy(update={
        'id': 'test_venue', 'url': 'https://museum.example/feed/',
        'source_type': 'official_venue_events',
        'extraction': ExtractionConfig(strategy='venue_feed', status='active'),
    })
    venues = {venue.id: venue}
    contents = {'body': BODY}
    requests = []
    real_client = httpx.AsyncClient

    def handle(request):
        requests.append(str(request.url))
        if request.url.host == 'museum.example':
            return httpx.Response(200, text=(
                '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/">'
                '<channel><item><title>' + contents.get('title', 'Koncert') + '</title><link>'
                + URL + '</link>'
                '<pubDate>Tue, 20 Oct 2026 18:00:00 +0000</pubDate>'
                '<content:encoded><![CDATA[<p>' + contents['body'] + '</p>]]>'
                '</content:encoded></item></channel></rss>'
            ))
        if request.url.host == 'broken.example':
            return httpx.Response(503)
        return httpx.Response(200, text='No current cards')

    monkeypatch.setattr(server_cycle, 'venue_sources', lambda: venues)
    monkeypatch.setattr(server_cycle.httpx, 'AsyncClient', lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    monkeypatch.setattr(server_cycle, 'parse_beograd_news_list', lambda *_: [])
    monkeypatch.setattr(server_cycle, 'parse_cukarica_news_list', lambda *_: [])

    async def topics(*args, **kwargs):
        return []

    monkeypatch.setattr(server_cycle, 'collect_topics', topics)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(server_cycle, 'datetime', Clock)
    # Feed freshness and readback use the collector clock independently of the
    # runtime. Keep both on the dated fixture, including consumers of this fixture.
    monkeypatch.setattr(venue_feed, 'datetime', Clock)

    def no_ai(*args, **kwargs):
        raise AssertionError('Сбор и предварительный отсев не вызывают ИИ')

    monkeypatch.setattr(server_cycle.ServerAI, 'generate_json', no_ai)
    yield engine, venue, venues, contents, requests
    engine.dispose()


def stored(engine):
    with Session(engine) as session:
        return [EvidenceDocument(source_id=row.source_id, url=row.url, title=row.title,
                                 body=row.body, published_at=row.published_at.replace(tzinfo=UTC))
                for row in session.scalars(select(RawItem))]


@pytest.mark.asyncio
async def test_current_venue_announcement_ingested_without_ai(runtime):
    engine, _, _, _, _ = runtime
    stats = await server_cycle.collect_sources(engine)
    assert stats['venue_sources'] == 1
    assert stats['venue_items'] == 1
    assert stats['venue_deferred'] == 0
    assert stats['raw_items_written'] == 1
    assert stored(engine)[0].body == BODY.strip()
    assert stats['collection_seconds']['venues'] >= 0


@pytest.mark.asyncio
@pytest.mark.parametrize('body', [
    'Koncert održan 10. oktobra 2026. ' * 8,
    'Najava koncerta bez datuma događaja. ' * 8,
])
async def test_expired_or_undated_venue_is_filtered_before_ai(runtime, body):
    engine, _, _, contents, _ = runtime
    contents['body'] = body
    stats = await server_cycle.collect_sources(engine)
    assert stats['venue_deferred'] == 1
    assert stats['raw_items_written'] == 0
    assert stored(engine) == []


@pytest.mark.asyncio
async def test_official_and_feed_requests_overlap_and_isolate_failures(runtime, monkeypatch):
    engine, _, _, _, _ = runtime
    waiting = asyncio.Barrier(4)
    map_started = asyncio.Event()
    water_done = asyncio.Event()
    map_before_slot = []
    hosts = {"www.beograd.rs", "www.bvk.rs", "www.bgsaobracaj.rs", "museum.example"}
    entered = set()
    handle = httpx.MockTransport.handle_async_request

    async def delayed(transport, request):
        host = request.url.host
        if host == "www.bgprevoz.rs":
            if not water_done.is_set():
                map_before_slot.append(host)
            map_started.set()
            raise ValueError("ошибка карты")
        if host in hosts and host not in entered:
            entered.add(host)
            await waiting.wait()
            if host == "www.bvk.rs":
                water_done.set()
                raise TimeoutError
            await map_started.wait()
            if host == "www.bgsaobracaj.rs":
                raise httpx.ReadTimeout("тайм-аут")
        return await handle(transport, request)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", delayed)
    async with asyncio.timeout(10):
        stats = await server_cycle.collect_sources(engine)
    assert entered == hosts
    assert map_started.is_set() and not map_before_slot
    assert stats["bvk_outage_source_error"] == "TimeoutError"
    assert stats["traffic_secretariat_error"] == "ReadTimeout"
    assert stats["transport_map_source_error"] == "ValueError"
    assert stats["venue_items"] == stats["raw_items_written"] == 1
    seconds = stats["collection_seconds"]
    assert seconds["parallel_sources"] >= max(seconds[key] for key in (
        "city_pages", "water_utility", "traffic_secretariat", "transport_map", "venues",
    ))


@pytest.mark.asyncio
async def test_official_and_feed_share_redirect_lock(runtime, monkeypatch):
    engine, venue, venues, _, _ = runtime
    venues[venue.id] = venue.model_copy(update={
        "extraction": venue.extraction.model_copy(update={"approved_hosts": ("bvk.rs",)}),
    })
    handle = httpx.MockTransport.handle_async_request
    active, entered = set(), set()
    overlap = []

    async def delayed(transport, request):
        host = request.url.host
        if host in {"www.bvk.rs", "museum.example"}:
            if active:
                overlap.append(host)
            active.add(host)
            entered.add(host)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            active.remove(host)
        return await handle(transport, request)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", delayed)
    stats = await server_cycle.collect_sources(engine)
    assert entered == {"www.bvk.rs", "museum.example"} and not overlap
    assert stats["venue_items"] == 1


@pytest.mark.asyncio
async def test_collection_cancellation_drains_requests_before_client_close(runtime, monkeypatch):
    engine, _, _, _, _ = runtime
    active = set()
    ready = asyncio.Event()
    pending = asyncio.Event()

    async def blocked(transport, request):
        active.add(request.url.host)
        if {"www.beograd.rs", "www.bvk.rs", "www.bgsaobracaj.rs", "museum.example"} <= active:
            ready.set()
        try:
            await pending.wait()
        finally:
            active.remove(request.url.host)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", blocked)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(server_cycle.collect_sources(engine))
        await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not active
    assert stored(engine) == []


@pytest.mark.asyncio
async def test_media_collection_keeps_registry_order_and_isolates_errors(runtime, monkeypatch):
    engine, venue, _, _, _ = runtime
    media = {key: venue.model_copy(update={
        "id": key, "source_type": "news_media", "ownership": "media",
        "url": f"https://{key}.example/feed/",
    }) for key in ("slow", "broken", "fast")}
    build = server_cycle.build_collector
    finished = []

    class Feed:
        def __init__(self, key):
            self.key = key

        async def collect(self):
            if self.key == "slow":
                await asyncio.sleep(0)
            if self.key == "broken":
                raise ValueError("Неверный ответ")
            finished.append(self.key)
            return [CollectedRawItem(self.key, self.key, f"https://{self.key}.example/article",
                                     self.key, BODY, NOW)]

    monkeypatch.setattr(server_cycle, "media_sources", lambda: media)
    monkeypatch.setattr(server_cycle, "build_collector", lambda source, client:
                        Feed(source.id) if source.id in media else build(source, client))
    stats = await server_cycle.collect_sources(engine)
    assert finished == ["fast", "slow"] and stats["failures"] >= 1
    assert stats["media_items"] == 2 and stats["collection_seconds"]["persist_articles"] >= 0
    with Session(engine) as session:
        assert list(session.scalars(select(RawItem.source_id).where(
            RawItem.source_id.in_(list(media))).order_by(RawItem.id))) == ["slow", "fast"]


@pytest.mark.asyncio
async def test_failed_venue_does_not_block_other_sources(runtime):
    engine, venue, venues, _, requests = runtime
    bad = venue.model_copy(update={'id': 'broken', 'url': 'https://broken.example/feed/'})
    venues.clear()
    venues.update({bad.id: bad, venue.id: venue})
    stats = await server_cycle.collect_sources(engine)
    assert stats['venue_sources'] == 2
    assert stats['venue_items'] == 1
    assert stats['raw_items_written'] == 1
    assert stats['failures'] >= 1
    assert any('beograd.rs' in url for url in requests)
    assert any('museum.example' in url for url in requests)


@pytest.mark.asyncio
async def test_venue_collection_bounds_concurrency_and_preserves_source_order(runtime):
    _, venue, _, _, _ = runtime
    hosts = {
        'first': 'museum.example',
        'redirect': 'ticket.example',
        'second': 'hall.example',
        'third': 'theatre.example',
        'fourth': 'stage.example',
    }
    sources = {
        name: venue.model_copy(update={'id': name, 'url': f'https://{host}/feed/'})
        for name, host in hosts.items()
    }
    sources['redirect'] = sources['redirect'].model_copy(update={
        'extraction': venue.extraction.model_copy(
            update={'approved_hosts': ('www.museum.example',)},
        ),
    })
    running: set[str] = set()
    finished: list[str] = []
    peak = 0

    class StubCollector:
        def __init__(self, name):
            self.name = name

        async def collect(self):
            nonlocal peak
            if self.name == 'redirect':
                assert 'first' in finished
            running.add(self.name)
            peak = max(peak, len(running))
            await asyncio.sleep(0)
            if self.name == 'first':
                await asyncio.sleep(0)
            running.remove(self.name)
            finished.append(self.name)
            url = f'https://{hosts[self.name]}/event/'
            return [CollectedRawItem(self.name, url, url, 'Koncert', BODY, NOW)]

    outcomes = await server_cycle._collect_venues(
        sources, {name: StubCollector(name) for name in sources},
    )
    assert peak == 3
    assert finished[0] == 'second'
    assert all(isinstance(items, list) for items in outcomes)
    assert [items[0].source_id for items in outcomes] == list(sources)


def package(document):
    return EditorialPackage.model_construct(event=SimpleNamespace(documents=(document,)))


@pytest.mark.asyncio
async def test_canonical_venue_evidence_matches_live_readback(runtime):
    engine, _, _, _, _ = runtime
    await server_cycle.collect_sources(engine)
    documents = stored(engine)
    live = await asyncio.to_thread(server_cycle.fetch_documents, package(documents[0]))
    assert live == tuple(documents)


@pytest.mark.parametrize('source_id,url', [
    ('unknown_source', 'https://museum.example/event/'),
    ('test_venue', 'https://127.0.0.1/private'),
    ('test_venue', 'https://museum.example.evil.test/event/'),
])
def test_unknown_source_or_private_url_fails_closed(runtime, source_id, url):
    _, _, _, _, requests = runtime
    document = EvidenceDocument(source_id=source_id, url=url, title='Koncert', body=BODY,
                                published_at=NOW)
    with pytest.raises(ValueError):
        server_cycle.fetch_documents(package(document))
    assert requests == []
