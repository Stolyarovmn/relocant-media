from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from relocant_media.ai.models import EvidenceDocument
from relocant_media.collectors.kolarac_gallery import (
    check_gallery_calendar,
    parse_gallery_announcement,
)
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


AWARD_TITLE = "Izložba za nagradu „Nova linija“"


def award_page():
    return page(title=AWARD_TITLE).replace(
        '<div class="kolarac-department-description">',
        '<div class="kolarac-department-date">21. DECEMBAR</div>'
        '<div class="kolarac-department-time">13.30</div>'
        '<div class="kolarac-department-description">',
    ).replace(
        "Razgovor sa autorkom 14. 12. 2026. u 18.00", "Izložba radova finalista.",
    ).replace(
        "Otvaranje izložbe 14. 12. 2026. u 19.00",
        "Nakon svečane dodele nagrade u sali 21. decembra 2026. u 12.00 "
        "biće otvorena i izložba u Galeriji.",
    ).replace("19. DECEMBAR 2026.", "9. JANUAR 2027.")


def award_calendar():
    row = calendar_row(GALLERY, datetime(2027, 1, 9, 22, 59, 59, tzinfo=UTC))
    row = row.replace("</article>", f"""
       <h3 class="kcl-title">{AWARD_TITLE}</h3>
       <span class="kcl-period-label">OTVARANJE</span>
       <span class="kcl-period-opening-day">21.</span>
       <span class="kcl-period-opening-month">DECEMBAR</span>
       <span class="kcl-period-clock">13.30</span>
       <span class="kcl-period-label">TRAJE DO</span>
       <span class="kcl-period-date-secondary">9. JANUAR</span>
       </article>""")
    return f"<div data-kolarac-calendar-upcoming-items>{row}</div>"


@pytest.mark.asyncio
async def test_opening_after_award_needs_matching_calendar_at_collection_and_live(monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr("relocant_media.collectors.venue_feed.datetime", FixedDatetime)
    source = load_source_file(Path("cities/belgrade/sources/venue_kolarac.yaml"))
    pages = {
        "/feed/": "<rss version='2.0'><channel><title>Kolarac</title></channel></rss>",
        "/kalendar/": award_calendar(),
        "/galerija/grafika/": award_page(),
    }
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, text=pages[request.url.path])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        collector = VenueFeedCollector(source, client)
        exhibit, = await collector.collect()
        assert calls.count("/kalendar/") == 1
        assert "Otvaranje: 21. DECEMBAR 13.30" in exhibit.body
        assert "u 12.00" in exhibit.body
        assert exhibit.published_at == datetime(2026, 12, 11, 12, tzinfo=UTC)
        assert exhibit == await collector.collect_url(GALLERY, require_page=True)
        assert calls.count("/kalendar/") == 2
        document = EvidenceDocument(
            source_id=source.id, url=GALLERY, title=exhibit.title, body=exhibit.body,
            published_at=exhibit.published_at,
            published_at_precision=exhibit.published_at_precision,
        )
        place = resolve_event_place(document, exhibit.source_html,
                                    profile=load_city_profile("belgrade"))
        assert place["event_name"] == AWARD_TITLE
        assert place["starts_at"] == "2026-12-21T13:30:00+01:00"
        assert place["ends_on"] == "2027-01-09"
        pages["/kalendar/"] = award_calendar().replace("13.30", "15.00")
        with pytest.raises(ValueError):
            await collector.collect_url(GALLERY, require_page=True)


@pytest.mark.parametrize(("old", "new"), [
    ("13.30", "12.00"), ("13.30", "11.30"), ("21. DECEMBAR", "20. DECEMBAR"),
    ("Nakon svečane dodele", "Prilikom dodele"), ("biće otvorena", "nije otvorena"),
    ("u Galeriji.", "u Galeriji u 16.00."), ("2026. u", "2027. u"),
    ("u Galeriji.", "u Galeriji u 16 časova."),
    ("u Galeriji.", "u Galeriji. Izložba je odložena."),
])
def test_uncertain_ceremony_is_not_an_opening(old, new):
    with pytest.raises(ValueError):
        parse_gallery_announcement(award_page().replace(old, new), GALLERY)


@pytest.mark.parametrize(("old", "new"), [
    ("13.30", "12.00"), ("21.", "22."), ("9. JANUAR", "10. JANUAR"),
    ("OTVARANJE", "DODELA"), (AWARD_TITLE, "Druga izložba"),
    (GALLERY, ANOTHER), ("1799535599", "1799535600"),
])
def test_inconsistent_calendar_cannot_confirm_opening(old, new):
    gallery = parse_gallery_announcement(award_page(), GALLERY)
    with pytest.raises(ValueError):
        check_gallery_calendar(award_calendar().replace(old, new), GALLERY, gallery)
