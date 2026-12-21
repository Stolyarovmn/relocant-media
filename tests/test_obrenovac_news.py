from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from relocant_media.collectors.obrenovac_news import ObrenovacNewsCollector, parse_notice
from relocant_media.sources.registry import SourceConfig

BASE = "https://obrenovac.rs/"
URL = BASE + "obavestenje-gradjanima/"
FEED = BASE + "feed/"
PUBLISHED = datetime(2026, 12, 20, 12, 30, tzinfo=UTC)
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


@pytest.mark.asyncio
async def test_municipality_collection_and_recheck_use_the_same_language_and_page():
    source = SourceConfig.model_validate({
        "id": "obrenovac_news", "url": BASE, "publisher": "Обреновац", "ownership": "official",
        "name": "Обреновац", "language": "sr-Cyrl", "source_type": "official_municipal_news",
        "categories": ["city"], "trust": 1.0, "check_every": "1h",
        "extraction": {"strategy": "obrenovac_news", "feed_url": FEED, "page_text": True},
    })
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
        assert notices == [await collector.collect_url(URL)]
        assert notices[0].body == TEXT.strip()
        for bad in (BASE, URL + "?preview=1", URL + "#more", URL.replace(".rs/", ".rs.evil/")):
            with pytest.raises(ValueError):
                await collector.collect_url(bad)
    assert calls == [FEED, URL + "?rstr=cyr", URL, URL + "?rstr=cyr", URL]
