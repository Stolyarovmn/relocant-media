from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from relocant_media.collectors.obrenovac_news import (
    ObrenovacNewsCollector,
    _publication_date,
    parse_notice,
)
from relocant_media.ops.server_cycle import fetch_public_article, municipal_feeds

BASE = "https://obrenovac.rs/"
URL = BASE + "obavestenje-gradjanima/"
FEED = BASE + "feed/"
PUBLISHED = datetime(2025, 12, 20, 12, 30, tzinfo=UTC)
TITLE = "Обавештење за грађане"
TEXT = "Радови на мрежи 10kV. " + "Тестни опис услуге за грађане. " * 5


def page(at=PUBLISHED):
    visible = at.astimezone(UTC).isoformat().replace("T", "Т")
    return f"""
        <link rel="canonical" href="{URL}"><link rel="canonical" href="{URL[:-1]}">
        <meta property="og:url" content="{URL}">
        <meta property="article:published_time" content="{at.isoformat()}">
        <main>
        <p>Панель навигации</p>
        <h2 class="w-post-elm post_title entry-title">{TITLE}</h2>
        <time class="entry-date published" datetime="{visible}"></time>
        <div class="w-post-elm post_content"><div>{TEXT}</div><form>Поле</form></div>
        </main>"""


@pytest.mark.parametrize("old,new", [
    ("post_title", "other"), ("post_content", "other"), (TEXT, "Только анонс"),
    ("Т12:30:00", "Т12:31:00"), ("article:published_time", "article:modified_time"),
    (f'href="{URL[:-1]}"', 'href="https://other.example/"'),
    ("</main>", '<div class="post_content">Другая новость</div></main>'),
    ("Т12:30:00+00:00", "Т12:30:00"),
])
def test_ambiguous_announcement_or_time_is_not_evidence(old, new):
    with pytest.raises(ValueError):
        parse_notice(page().replace(old, new), URL)


def test_article_date_must_match_feed_and_full_text_excludes_navigation():
    notice = parse_notice(page(), URL, feed_time=PUBLISHED)
    assert (notice.title, notice.body, notice.url) == (TITLE, TEXT.strip(), URL)
    assert (notice.published_at, notice.published_at_precision) == (PUBLISHED, "instant")
    with pytest.raises(ValueError):
        parse_notice(page(), URL, feed_time=PUBLISHED + timedelta(seconds=1))
    with pytest.raises(ValueError):
        parse_notice(page(datetime.now(UTC) + timedelta(days=1)), URL)


@pytest.mark.parametrize("value,day", [
    ("Сун, 20 Дец 2026 20:32:49 +0000", 20),
    ("Сат, 19 Дец 2026 21:32:49 +0100", 19),
    ("Фри, 18 Дец 2026 20:32:49 +0000", 18),
    ("Sun, 20 Dec 2026 20:32:49 +0000", 20),
])
def test_transliterated_rss_dates_keep_the_exact_instant(value, day):
    assert _publication_date(value) == datetime(2026, 12, day, 20, 32, 49, tzinfo=UTC)


@pytest.mark.parametrize("value", [
    "Сат, 20 Дец 2026 20:32:49 +0000", "Сун, 20 Дец 2026 20:32:49",
    "Сун, 20 ХХХ 2026 20:32:49 +0000", "Sun, 32 Dec 2026 20:32:49 +0000",
])
def test_inconsistent_or_unzoned_rss_date_is_not_guessed(value):
    assert _publication_date(value) is None


@pytest.mark.asyncio
async def test_municipality_collection_and_recheck_use_the_same_language_and_page():
    source = municipal_feeds()["obrenovac_news"]
    assert source.policy.auto_publish and not source.policy.high_risk
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=20)
    calls = []

    def respond(request):
        calls.append(str(request.url))
        if calls[-1] == FEED:
            return httpx.Response(200, text=f"""
                <rss version="2.0"><channel><item><title>{TITLE}</title>
                <pubDate>{format_datetime(now)}</pubDate><link>{URL}</link>
                <description>Короткая аннотация</description></item></channel></rss>""")
        if calls[-1] == URL + "?rstr=cyr":
            return httpx.Response(302, headers={"location": URL})
        assert calls[-1] == URL
        return httpx.Response(200, text=page(now))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        collector = ObrenovacNewsCollector(source, client)
        notices = await collector.collect()
        assert notices == [await fetch_public_article(source, URL, client)]
        assert notices[0].body == TEXT.strip()
        for bad in (BASE, URL + "?preview=1", URL + "#more", URL.replace(".rs/", ".rs.evil/")):
            with pytest.raises(ValueError):
                await collector.collect_url(bad)
    assert calls == [FEED, URL + "?rstr=cyr", URL, URL + "?rstr=cyr", URL]


@pytest.mark.asyncio
async def test_unavailable_announcement_cannot_be_replaced_with_feed_text():
    source = municipal_feeds()["obrenovac_news"]
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=20)

    def respond(request):
        if str(request.url) == FEED:
            return httpx.Response(200, text=f"""
                <rss version="2.0"><channel><item><title>{TITLE}</title>
                <pubDate>{format_datetime(now)}</pubDate><link>{URL}</link>
                <description>{TEXT}</description></item></channel></rss>""")
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        collector = ObrenovacNewsCollector(source, client)
        with pytest.raises(ValueError):
            await collector.collect()
        assert len(collector.item_failures) == 1
        with pytest.raises(httpx.HTTPStatusError):
            await fetch_public_article(source, URL, client)


@pytest.mark.asyncio
async def test_timed_out_page_keeps_prior_article_and_recheck_has_its_own_deadline():
    source = municipal_feeds()["obrenovac_news"]
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=20)
    other = BASE + "izmena-saobracaja/"

    def respond(request):
        if str(request.url) == FEED:
            items = "".join(
                f"<item><title>{TITLE}</title><pubDate>{format_datetime(now)}</pubDate>"
                f"<link>{link}</link><description>{TEXT}</description></item>"
                for link in (URL, other)
            )
            return httpx.Response(200, text=f"<rss><channel>{items}</channel></rss>")
        if str(request.url) == other + "?rstr=cyr":
            raise TimeoutError
        return httpx.Response(200, text=page(now))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        collector = ObrenovacNewsCollector(source, client)
        notices = await collector.collect()
        assert [n.url for n in notices] == [URL]
        assert [f["url"] for f in collector.item_failures] == [other]
        assert collector._deadline is None
        assert await collector.collect_url(URL) == notices[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["", "<html>Недоступно</html>", "<rss><channel/></rss>"])
async def test_no_usable_feed_is_a_source_failure(body):
    source = municipal_feeds()["obrenovac_news"]
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=body))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError):
            await ObrenovacNewsCollector(source, client).collect()


@pytest.mark.asyncio
async def test_past_announcements_confirm_access_without_queuing_stale_news():
    source = municipal_feeds()["obrenovac_news"]
    stamp = format_datetime(datetime.now(UTC) - timedelta(days=10))
    xml = (f"<rss><channel><item><title>{TITLE}</title><pubDate>{stamp}</pubDate>"
           f"<link>{URL}</link></item></channel></rss>")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=xml))
    async with httpx.AsyncClient(transport=transport) as client:
        assert await ObrenovacNewsCollector(source, client).collect() == []
