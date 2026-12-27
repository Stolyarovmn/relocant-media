from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest

from relocant_media.collectors.venue_feed import (
    OutsideArticleScope,
    VenueFeedCollector,
    _article,
    parse_venue_feed,
)
from relocant_media.services.event_eligibility import event_content_reason
from relocant_media.sources.registry import (
    ExtractionConfig,
    SourceConfig,
    load_source_file,
    load_source_registry,
)


@pytest.mark.parametrize("name", ["media_nova", "media_danas"])
def test_only_nova_discards_nested_news_cards(name):
    from relocant_media.domain.sensitivity import sensitive_signals

    src = load_source_file(Path(f"cities/belgrade/sources/{name}.yaml"))
    html = """<article><div class="post-content content">
    <h1>Običaji u Srbiji</h1>
    <p>Priča o lokalnim običajima i porodičnim okupljanjima u Srbiji tokom praznika.</p>
    <article class="related-news-block"><a href="/ime/"><h3 class="title">
    Najlepša imena za dečake</h3></a></article>
    <p>Porodice čuvaju uspomene na okupljanja pred novogodišnje praznike.</p>
    <a href="/drugi/">Tekst priče</a>
    </div></article>"""
    url = str(src.url) + "vesti/test/"
    item = _article(html, url, src, datetime.now(UTC))
    assert "Tekst priče" in item.body and "Porodice" in item.body
    assert ("minor" in sensitive_signals([item.body])) == (name != "media_nova")
    real = _article(html.replace("Porodice", "Dečak i porodice"), url, src, datetime.now(UTC))
    assert "minor" in sensitive_signals([real.body])


@pytest.fixture
def source() -> SourceConfig:
    original = load_source_registry(Path("cities/belgrade/sources"))[0]
    return original.model_copy(update={
        "url": httpx.URL("https://museum.example/feed/"),
        "extraction": ExtractionConfig(strategy="venue_feed"),
    })


@pytest.mark.asyncio
async def test_feed_reports_only_fresh_distinct_articles_outside_the_window(source, monkeypatch):
    from relocant_media.collectors.base import RawItem

    now = datetime.now(UTC)
    batch = [RawItem(source.id, str(i), f"https://museum.example/{i}/", "A", "B", now)
             for i in range(23)]

    async def entries():
        return [*batch, batch[0], RawItem(source.id, "old", "https://museum.example/old/",
                                         "A", "B", now - timedelta(days=8))]

    async def article(url, hint):
        return hint

    async with httpx.AsyncClient() as client:
        collector = VenueFeedCollector(source, client)
        monkeypatch.setattr(collector, "_entries", entries)
        monkeypatch.setattr(collector, "_collect_article", article)
        assert await collector.collect() == batch[:20]
        assert collector.beyond_limit == 3
        del batch[3:]
        assert await collector.collect() == batch
        assert collector.beyond_limit == 0


def feed(date: str, title: str = "Exhibition", extra: str = "") -> str:
    return (f"<rss><channel><item><title>{title}</title>"
            f"<link>https://museum.example/event/</link><pubDate>{date}</pubDate>"
            f"<description>Teaser</description>{extra}</item></channel></rss>")


def test_discovery_never_uses_teaser_as_evidence(source: SourceConfig) -> None:
    item = parse_venue_feed(feed("Tue, 20 Oct 2026 12:00:00 +0000"), source)[0]
    assert item.body == ""
    assert item.published_at == datetime(2026, 10, 20, 12, tzinfo=UTC)
    assert item.published_at_precision == "instant"


@pytest.mark.parametrize("xml", [
    '<!DOCTYPE rss [<!ENTITY x "bad">]><rss/>',
    "<!ENTITY x SYSTEM 'file:///etc/passwd'><rss/>",
])
def test_dtd_rejected(source: SourceConfig, xml: str) -> None:
    with pytest.raises(ValueError):
        parse_venue_feed(xml, source)


def test_updated_is_not_publication(source: SourceConfig) -> None:
    xml = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>A</title>'
           '<link href="https://museum.example/event/"/>'
           '<updated>2026-10-20T12:00:00Z</updated></entry></feed>')
    assert parse_venue_feed(xml, source) == []


@pytest.mark.parametrize("date,title", [("unknown", "A"), ("2026-10-20", "A"),
                                        ("2026-10-20T12:00:00", "A"),
                                        ("2026-10-20T12:00:00Z", "")])
def test_missing_title_or_real_date_is_skipped(source: SourceConfig, date: str, title: str) -> None:
    assert parse_venue_feed(feed(date, title), source) == []


@pytest.mark.asyncio
async def test_cross_host_redirect_not_requested(source: SourceConfig) -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/"})

    async with httpx.AsyncClient(trust_env=False, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError):
            await VenueFeedCollector(source, client).collect()
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_full_article_and_stable_feed_date(source: SourceConfig) -> None:
    source = source.model_copy(update={"ownership": "official", "categories": ("events",)})
    date = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    article = "<h1>Full title</h1><article>" + "Verified full announcement. " * 12 + "</article>"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=feed(date.isoformat()) if request.url.path == "/feed/"
                              else article)

    async with httpx.AsyncClient(trust_env=False, transport=httpx.MockTransport(handler)) as client:
        collector = VenueFeedCollector(source, client)
        items = await collector.collect()
        live = await collector.collect_url(items[0].url)
    assert items == [live]
    assert live.title == "Full title"
    assert live.published_at == date
    assert live.published_at_precision == "instant"
    assert "Verified full announcement" in live.body
    assert live.source_html == article


@pytest.mark.asyncio
async def test_organizer_feed_keeps_dated_local_event_and_skips_other_city() -> None:
    source = load_source_file(Path("cities/belgrade/sources/venue_longplay.yaml"))
    published = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    rss = "<rss><channel>" + "".join(
        f"<item><title>{slug}</title><link>https://longplay.rs/dogadjaj/{slug}/</link>"
        f"<pubDate>{format_datetime(published)}</pubDate></item>"
        for slug in ("local-concert", "another-city")
    ) + "</channel></rss>"
    event_date = "19.jun 2027"
    concerts = {
        "/dogadjaj/local-concert/": (
            "Luka Beograd",
            "Bend će održati veliki koncert na otvorenom u Luci Beograd, Open Air Corner. "
            "Ulaznice su u prodaji na svim prodajnim mestima organizatora.",
        ),
        "/dogadjaj/another-city/": (
            "GKC Užice",
            "Beogradski sastav održaće koncert u Gradskom kulturnom centru Užice od 20:00. "
            "Ulaznice su u prodaji na svim prodajnim mestima organizatora.",
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/feed/":
            assert request.url.params.get("post_type") == "dogadjaj"
            return httpx.Response(200, text=rss)
        venue, details = concerts[request.url.path]
        return httpx.Response(200, text=f"""
            <section class="single-event-section"><div class="container">
              <h2>{event_date}</h2><h1>Koncert</h1>
              <span>20:00</span><span class="single-event-location">{venue}</span>
              <div class="single-event-content"><p>{details}</p></div>
            </div></section>
            <footer>Organizator u Beogradu</footer>
        """)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        collector = VenueFeedCollector(source, client)
        items = await collector.collect()
        assert not collector.item_failures
        with pytest.raises(OutsideArticleScope):
            await collector.collect_url("https://longplay.rs/dogadjaj/another-city/")
        assert len(items) == 1
        assert items[0] == await collector.collect_url("https://longplay.rs/dogadjaj/local-concert/")
    assert items[0].published_at == published
    assert all(fact in items[0].body for fact in (event_date, "20:00", "Open Air Corner"))


@pytest.mark.asyncio
async def test_teaser_article_is_not_full_evidence(source: SourceConfig) -> None:
    async with httpx.AsyncClient(trust_env=False, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, text="<h1>Title</h1><article>Short</article>")
    )) as client:
        with pytest.raises(ValueError):
            await VenueFeedCollector(source, client).collect_url("https://museum.example/event/")


@pytest.mark.parametrize("body, category", [
    ("", "Обавештења"), ("Кратка вест", "Видеогалерија"),
])
def test_short_children_announcement_is_still_an_extraction_failure(body, category):
    source = load_source_file(Path("cities/belgrade/sources/venue_children_centre.yaml"))
    html = (
        '<h1>АНИМАПОЛИС 2026 – ВИДЕО</h1><div class="entry-content">'
        f'<iframe src="https://www.youtube.com/embed/AhrVYw4h0OE"></iframe>{body}</div>'
        f'<a rel="category tag">{category}</a>'
    )
    with pytest.raises(ValueError, match="body shorter than 120 characters"):
        _article(html, "https://www.dkcb.rs/video/", source, datetime.now(UTC))


def test_short_kolarac_concert_uses_date_from_heading(source):
    from relocant_media.collectors.venue_feed import _article

    source = source.model_copy(update={"id": "venue_kolarac"})
    url = "https://www.kolarac.rs/koncerti/recital/"
    article = (
        "<h1>НИКОЛАЈ ЛУГАНСКИ 13. 11. 2026. у 20 Велика дворана</h1>"
        "<article>НИКОЛАЈ ЛУГАНСКИ, клавир. Програм: Шуман, Шопен. "
        "Улазнице: 2.000, 3.000, 4.000 динара.</article>"
    )
    published = datetime.now(UTC) - timedelta(hours=1)
    assert "Велика дворана" in _article(article, url, source, published).body
    with pytest.raises(ValueError, match="shorter than"):
        _article(
            "<h1>НИКОЛАЈ ЛУГАНСКИ 13. 11. 2026. у 20</h1><article>ДЕТАЉНИЈЕ</article>",
            url, source, published,
        )


def test_complete_kolarac_concert_heading_is_evidence_with_image_only_body(source):
    from relocant_media.collectors.venue_feed import _article
    from relocant_media.domain.freshness import freshness_decision

    source = source.model_copy(update={"id": "venue_kolarac"})
    title = "БЕОГРАДСКЕ ПРОМЕНАДЕ 22. 11. 2026. у 11 Велика дворана"
    html = f'<h1>{title}</h1><div class="entry-content"><img src="/poster.jpg"></div>'
    url = "https://www.kolarac.rs/koncerti/beogradske-promenade/"
    published = datetime.fromisoformat("2026-11-19T17:40:13+00:00")
    item = _article(html, url, source, published)
    assert item.body == f"Концерт: {title}"
    assert item.published_at == published
    day_of_concert = datetime.fromisoformat("2026-11-22T08:20:00+00:00")
    keep = freshness_decision(item.title, item.body, item.published_at, day_of_concert)
    assert keep.action == "keep"
    assert keep.reason == "dated_event_still_relevant"
    discard = freshness_decision(
        item.title, item.body, item.published_at, day_of_concert + timedelta(days=1),
    )
    assert discard.reason == "event_expired"


@pytest.mark.parametrize("title", [
    "ДЕЧЈИ КОНЦЕРТИ У ДЕЦЕМБРУ",
    "Концерт 31. 11. 2026. у 11 Велика дворана",
    "Концерт 22. 11. 2026. у 11:99 Велика дворана",
    "22. 11. 2026. у 11 Велика дворана",
    "Концерт 22. 11. 2026. у 11 и 23. 11. 2026. у 11 Велика дворана",
])
def test_incomplete_kolarac_concert_poster_is_diagnostic(source, title):
    from relocant_media.collectors.venue_feed import PosterOnlyEvidence, _article

    source = source.model_copy(update={"id": "venue_kolarac"})
    html = f'<h1>{title}</h1><div class="entry-content"><img src="/poster.jpg"></div>'
    with pytest.raises(PosterOnlyEvidence, match="poster"):
        _article(html, "https://www.kolarac.rs/koncerti/test/", source, datetime.now(UTC))


@pytest.mark.asyncio
async def test_old_entries_do_not_fetch_articles(source: SourceConfig) -> None:
    requested = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, text=feed("Tue, 01 Jan 2019 12:00:00 +0000"))

    async with httpx.AsyncClient(trust_env=False, transport=httpx.MockTransport(handler)) as client:
        assert await VenueFeedCollector(source, client).collect() == []
    assert len(requested) == 1


@pytest.mark.asyncio
async def test_encoded_full_content_is_live_evidence(source: SourceConfig) -> None:
    date = datetime.now(UTC) - timedelta(hours=1)
    xml = feed(date.isoformat(), extra=(
        '<content:encoded xmlns:content="http://purl.org/rss/1.0/modules/content/">'
        '<![CDATA[<p>' + 'Full first party event announcement. ' * 10 +
        '</p>]]></content:encoded>'
    ))
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, text=xml)

    async with httpx.AsyncClient(trust_env=False, transport=httpx.MockTransport(handler)) as client:
        collector = VenueFeedCollector(source, client)
        item = (await collector.collect())[0]
        assert await collector.collect_url(item.url) == item
    assert all(url.endswith('/feed/') for url in requests)
    assert 'Full first party' in item.body


def test_future_pubdate_is_not_announcement_date(source: SourceConfig) -> None:
    future = (datetime.now(UTC) + timedelta(days=10)).isoformat()
    assert parse_venue_feed(feed(future), source) == []


@pytest.mark.asyncio
async def test_bad_article_does_not_hide_other_fresh_announcements(source: SourceConfig) -> None:
    date = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    xml = feed(date).replace('</channel>',
        f'<item><title>Concert</title><link>https://museum.example/good/</link>'
        f'<pubDate>{date}</pubDate></item></channel>')

    def handler(request: httpx.Request) -> httpx.Response:
        text = xml if request.url.path == '/feed/' else (
            '<h1>Concert 31. 10. 2026.</h1><article>' + 'Complete verified details. ' * 10
            + '</article>' if request.url.path == '/good/' else '<h1>Teaser</h1>')
        return httpx.Response(200, text=text)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        collector = VenueFeedCollector(source, client)
        items = await collector.collect()
        assert len(items) == 1 and items[0].url.endswith('/good/')
        assert collector.item_failures == [dict(
            url='https://museum.example/event/',
            error_type='ValueError',
            error_message='venue article body shorter than 120 characters',
        )]
        # Discovery skips an unusable page; a live evidence check still fails closed.
        with pytest.raises(ValueError):
            await collector.collect_url('https://museum.example/event/')


@pytest.mark.asyncio
async def test_all_bad_fresh_articles_are_a_failure_not_empty_success(source: SourceConfig) -> None:
    date = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    def handler(request: httpx.Request) -> httpx.Response:
        text = feed(date) if request.url.path == '/feed/' else '<h1>X</h1>'
        return httpx.Response(200, text=text)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        collector = VenueFeedCollector(source, client)
        with pytest.raises(ValueError, match='all fresh venue articles'):
            await collector.collect()
        assert len(collector.item_failures) == 1
        assert collector.item_failures[0]['error_message'] == (
            'venue article body shorter than 120 characters'
        )


@pytest.mark.asyncio
async def test_jsonld_publication_date_when_entry_has_disappeared(source: SourceConfig) -> None:
    article = ('<script type="application/ld+json">'
               '{"@type":"Article","headline":"Full title",'
               '"datePublished":"2026-10-01T10:15:00+02:00",'
               '"articleBody":"' + 'Complete verified announcement text. ' * 10 + '"}</script>')

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text='<rss><channel/></rss>'
                              if request.url.path == '/feed/' else article)

    async with httpx.AsyncClient(trust_env=False, transport=httpx.MockTransport(handler)) as client:
        item = await VenueFeedCollector(source, client).collect_url('https://museum.example/event/')
    assert item.published_at == datetime(2026, 10, 1, 8, 15, tzinfo=UTC)
    assert item.published_at_precision == "instant"
    assert item.title == 'Full title'


@pytest.mark.asyncio
@pytest.mark.parametrize('missing_lead', [False, True])
async def test_configured_header_lead_requires_article_not_encoded_feed(
    source: SourceConfig, missing_lead: bool,
) -> None:
    """Dom omladine puts concert time in a header omitted from content:encoded."""
    source = source.model_copy(update={'extraction': source.extraction.model_copy(update={
        'article_selectors': ('.entry-content',),
        'article_lead_selectors': ('article .entry-header .entry-excerpt',),
    })})
    date = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    fixture = Path('tests/fixtures/venue_header_lead.html').read_text(encoding='utf-8')
    if missing_lead:
        fixture = fixture.replace('class="entry-excerpt"', 'class="changed-template"')
    xml = feed(date.isoformat(), extra=(
        '<content:encoded xmlns:content="http://purl.org/rss/1.0/modules/content/">'
        '<![CDATA[<p>' + 'Interview body without the date or venue. ' * 8 +
        '</p>]]></content:encoded>'
    ))
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(200, text=xml if request.url.path == '/feed/' else fixture)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        collector = VenueFeedCollector(source, client)
        if missing_lead:
            with pytest.raises(ValueError, match='all fresh venue articles'):
                await collector.collect()
            assert collector.item_failures[0]['error_message'] == (
                'venue article lacks configured lead'
            )
            with pytest.raises(ValueError, match='configured lead'):
                await collector.collect_url('https://museum.example/event/')
        else:
            item = (await collector.collect())[0]
            assert await collector.collect_url(item.url) == item
            assert item.body.startswith('Concert on 22 October at 19:00 in the main hall.')
            assert 'complete interview body' in item.body
            assert 'Unrelated concert' not in item.body
            assert item.published_at == date
    assert '/event/' in requests


@pytest.mark.parametrize("room,expected", [
    ("<i>DOB//Velika sala</i>", None),
    ("", "venue_event_date_missing"),
])
def test_dob_header_distinguishes_schedule_from_publication_date(room, expected) -> None:
    source = load_source_file(Path("cities/belgrade/sources/venue_youth_centre.yaml"))
    now = datetime(2026, 12, 8, 19, 0, tzinfo=UTC)
    article = f"""
    <main id="content"><article class="status-publish">
      <header class="entry-header">
        <h1>Najava predstave</h1>
        <p class="entry-datetime"><b>Utorak, 15. decembar 2026. u 19.00</b> {room}</p>
        <div class="entry-excerpt">Pozorišna predstava u organizaciji scenske trupe.</div>
      </header>
      <div class="entry-content">{"Celokupna najava pozorišne predstave. " * 6}</div>
    </article></main>
    """
    item = _article(article, "https://domomladine.org/najava/", source, now)
    assert event_content_reason(item.title, item.body, now=now) == expected
    assert item.published_at == now


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("article", "expected"),
    [
        (
            "<article>" + "Complete verified announcement. " * 10 + "</article>",
            "venue article title missing",
        ),
        (
            "<h1>Full title</h1><article>Short</article>",
            "venue article body shorter than 120 characters",
        ),
    ],
)
async def test_article_validation_reasons_are_specific_with_feed_fallback(
    source: SourceConfig, article: str, expected: str,
) -> None:
    date = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=feed(date) if request.url.path == '/feed/' else article)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match=expected):
            await VenueFeedCollector(source, client).collect_url('https://museum.example/event/')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("date_published", "expected"),
    [
        (None, "venue article publication date missing"),
        (
            (datetime.now(UTC) + timedelta(days=1)).isoformat(),
            "venue article publication date is in the future",
        ),
    ],
)
async def test_article_publication_date_reasons_are_specific_without_feed_fallback(
    source: SourceConfig, date_published: str | None, expected: str,
) -> None:
    date_field = f',"datePublished":"{date_published}"' if date_published else ""
    article = (
        '<script type="application/ld+json">'
        '{"@type":"Article","headline":"Full title","articleBody":"'
        + 'Complete verified announcement. ' * 10
        + '"'
        + date_field
        + '}</script>'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text='<rss><channel/></rss>'
                              if request.url.path == '/feed/' else article)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match=expected):
            await VenueFeedCollector(source, client).collect_url('https://museum.example/event/')

@pytest.mark.asyncio
async def test_kolarac_image_only_lecture_is_not_ingested(source: SourceConfig) -> None:
    source = source.model_copy(update={"id": "venue_kolarac"})
    date = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    index = feed(date).replace("/event/", "/predavanja/69965/")

    def handler(request: httpx.Request) -> httpx.Response:
        content = index if request.url.path == "/feed/" else (
            '<h1>16. 11. 2026. у 19.30 Мала сала</h1>'
            '<div class="entry-content"><img src="/poster.jpg">ДЕТАЉНИЈЕ</div>'
        )
        return httpx.Response(200, text=content)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        collector = VenueFeedCollector(source, client)
        assert await collector.collect() == []
        assert collector.item_failures[0]["error_type"] == "PosterOnlyEvidence"
        with pytest.raises(ValueError, match="poster"):
            await collector.collect_url("https://museum.example/predavanja/69965/")
