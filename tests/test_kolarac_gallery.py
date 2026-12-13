from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from relocant_media.ai.models import EvidenceDocument
from relocant_media.collectors.kolarac_gallery import parse_gallery_announcement
from relocant_media.collectors.venue_feed import VenueFeedCollector
from relocant_media.domain.city_profile import load_city_profile
from relocant_media.services.event_place import resolve_event_place
from relocant_media.sources.registry import load_source_file

ORIGIN = "https://www.kolarac.rs"
GALLERY = ORIGIN + "/galerija/grafika/"
ANOTHER = ORIGIN + "/galerija/skulptura/"
NOW = datetime(2026, 12, 12, 12, tzinfo=UTC)


def page(url=GALLERY, title="Mila Petrović „Linije grada“", day=14):
    return f"""
    <script type="application/ld+json">{{"@graph":[{{
      "@type":"WebPage","url":"{url}","datePublished":"2026-12-11T12:00:00+00:00"
    }}]}}</script>
    <article class="kolarac-department-event--galerija">
      <h1 class="kolarac-department-title">{title}</h1>
      <div class="kolarac-department-description">
        <p>Nova izložba umetnice u Kolarčevoj zadužbini.</p>
        <p>Razgovor sa autorkom {day}. 12. 2026. u 18.00</p>
        <p>Otvaranje izložbe {day}. 12. 2026. u 19.00</p>
      </div>
      <div class="kolarac-department-fact">
        <span class="kolarac-department-fact-label">Izložba traje do:</span>
        <span class="kolarac-department-fact-value">19. DECEMBAR 2026.</span>
      </div>
    </article>
    """


@pytest.mark.parametrize("notice", [
    "Program se odlaže zbog dana žalosti.",
    "Отварање се одлаже до даљег.",
    "Odlažu se svi događaji na programu.",
])
def test_postponement_supersedes_unchanged_gallery_time(notice):
    changed = page().replace("</article>", f"<strong>{notice}</strong></article>")
    with pytest.raises(ValueError, match="schedule changed"):
        parse_gallery_announcement(changed, GALLERY)


def test_other_notice_outside_gallery_and_similar_word_are_not_postponements():
    unchanged = page(title="Mila Petrović „Ljudi odlaze“") + "<aside>Koncert se odlaže</aside>"
    assert parse_gallery_announcement(unchanged, GALLERY).event_name == "Ljudi odlaze"


def calendar_row(url, cutoff):
    return f"""
      <article class="kcl-item kcl-item-galerija" data-kolarac-calendar-item="1"
               data-kolarac-event-end="{int(cutoff.timestamp())}">
        <a class="kcl-details" href="{url}">Saznaj više</a>
      </article>
    """


@pytest.mark.asyncio
@pytest.mark.parametrize("rss_available", [True, False])
async def test_calendar_collects_gallery_absent_from_rss(monkeypatch, rss_available):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr("relocant_media.collectors.venue_feed.datetime", FixedDatetime)
    config = load_source_file(Path("cities/belgrade/sources/venue_kolarac.yaml"))
    end = datetime(2026, 12, 19, 23, tzinfo=UTC)
    links = "".join([
        calendar_row(GALLERY, end), calendar_row(GALLERY, end),
        calendar_row(ANOTHER, end), calendar_row(ORIGIN + "/galerija/old/", NOW),
        calendar_row("https://elsewhere.example/galerija/other/", end),
    ])
    pages = {
        "/feed/": "<rss version='2.0'><channel><title>Kolarac</title></channel></rss>",
        "/kalendar/": f'<div data-kolarac-calendar-upcoming-items="1">{links}</div>',
        "/galerija/grafika/": page(),
        "/galerija/skulptura/": page(ANOTHER, "Ana „Kamen“", 15),
    }
    fetched = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched.append(request.url.path)
        assert request.url.host == "www.kolarac.rs"
        if not rss_available and request.url.path == "/feed/":
            return httpx.Response(503)
        return httpx.Response(200, text=pages[request.url.path])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        collector = VenueFeedCollector(config, client)
        items = await collector.collect()
        assert [item.url for item in items] == [GALLERY, ANOTHER]
        assert fetched.count("/galerija/grafika/") == 1
        expected_failures = [] if rss_available else [ORIGIN + "/feed/"]
        assert [failure["url"] for failure in collector.item_failures] == expected_failures
        assert all(item.published_at == datetime(2026, 12, 11, 12, tzinfo=UTC) for item in items)
        assert await collector.collect_url(GALLERY, require_page=True) == items[0]
        first = items[0]
        document = EvidenceDocument(
            source_id=first.source_id, url=first.url, title=first.title, body=first.body,
            published_at=first.published_at, published_at_precision=first.published_at_precision,
        )
        profile = load_city_profile("belgrade")
        assert first.source_html
        place = resolve_event_place(document, first.source_html, profile=profile)
        assert place is not None
        assert place["event_name"] == "Linije grada"
        assert place["starts_at"] == "2026-12-14T19:00:00+01:00"
        assert place["ends_at"] is None
        assert place["ends_on"] == "2026-12-19"
        assert place["expires_at"] == "2026-12-20T00:00:00+01:00"
        assert place["venue"]["address"] == "Studentski trg 5, Beograd"
        assert resolve_event_place(
            document.model_copy(update={"body": "Изменённый текст."}),
            first.source_html, profile=profile,
        ) is None


@pytest.mark.parametrize(("original", "replacement"), [
    ("datePublished", "dateModified"),
    ("Otvaranje izložbe", "Razgovor sa autorkom"),
    ("19. DECEMBAR", "13. DECEMBAR"),
    ("Nova izložba", "Otkazana je izložba"),
])
def test_uncertain_publication_or_schedule_cannot_create_a_gallery_card(original, replacement):
    with pytest.raises(ValueError):
        parse_gallery_announcement(page().replace(original, replacement), GALLERY)


def test_gallery_header_and_opening_paragraph_agree():
    source = page().replace(
        '<div class="kolarac-department-description">',
        '<div class="kolarac-department-date">14. DECEMBAR</div>'
        '<div class="kolarac-department-time">19.00</div>'
        '<div class="kolarac-department-description">',
    ).replace(
        "Otvaranje izložbe 14. 12. 2026. u 19.00",
        "Pozivamo vas na otvaranje izložbe, koje će biti održano 14. decembra, u 19 časova.",
    )
    exhibit = parse_gallery_announcement(source, GALLERY)
    assert exhibit.opening == datetime(2026, 12, 14, 19)
    with pytest.raises(ValueError, match="conflicts with the header"):
        parse_gallery_announcement(
            source.replace('department-time">19.00', 'department-time">18.00'), GALLERY,
        )
