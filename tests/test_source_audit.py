import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from relocant_media.collectors.rhmz_forecast import FORECAST_URL, WARNING_URL
from relocant_media.ops import source_audit
from relocant_media.ops.source_audit import (
    render_source_health_markdown,
    source_health_exit_code,
)
from relocant_media.sources.registry import load_source_registry


def _result(
    *,
    active: int = 1,
    errors: int = 0,
    partial: int = 0,
    transport_errors: int = 0,
) -> dict[str, Any]:
    return {
        "checked_at": "2026-10-21T22:06:15+00:00",
        "active_count": active,
        "working_count": max(active - errors - transport_errors, 0),
        "error_count": errors,
        "partial_count": partial,
        "transport_error_count": transport_errors,
        "sources": [],
    }


def test_source_health_exit_code_accepts_healthy_registry() -> None:
    assert (
        source_health_exit_code(
            _result(),
            fail_on_error=True,
            fail_on_partial=True,
            fail_on_transport=True,
            require_active=True,
        )
        == 0
    )


def test_source_health_exit_code_rejects_live_errors() -> None:
    assert source_health_exit_code(_result(errors=1), fail_on_error=True) == 1


def test_source_health_exit_code_can_reject_partial_extraction() -> None:
    assert source_health_exit_code(_result(partial=1), fail_on_partial=True) == 1


def test_source_health_exit_code_separates_transport_policy() -> None:
    result = _result(transport_errors=1)

    assert source_health_exit_code(result, fail_on_error=True) == 0
    assert source_health_exit_code(result, fail_on_transport=True) == 1


def test_source_health_exit_code_rejects_empty_active_registry_when_required() -> None:
    assert source_health_exit_code(_result(active=0), require_active=True) == 1


def test_source_health_exit_code_keeps_non_strict_cli_compatible() -> None:
    assert (
        source_health_exit_code(
            _result(active=0, errors=2, partial=3, transport_errors=1)
        )
        == 0
    )


def test_render_source_health_markdown_exposes_degraded_sources() -> None:
    result = _result(active=4, errors=1, partial=1, transport_errors=1)
    result["sources"] = [
        {"id": "good", "status": "ok", "fresh_items": 2, "attempts": 1},
        {
            "id": "partial",
            "status": "partial",
            "fresh_items": 1,
            "item_failures": [{"url": "https://example.test/a", "error_type": "ValueError"}],
        },
        {
            "id": "network",
            "status": "transport_error",
            "error_type": "ConnectError",
            "attempts": 3,
        },
        {"id": "broken", "status": "error", "error_type": "ValueError"},
        {"id": "future", "status": "planned", "inactive_reason": "Ждём официальный RSS."},
    ]

    rendered = render_source_health_markdown(result)

    assert "partial: **1**" in rendered
    assert "transport errors: **1**" in rendered
    assert "extraction/protocol errors: **1**" in rendered
    assert "| partial | partial | 1 | item_failures=1 |" in rendered
    assert "| network | transport_error | - | ConnectError after 3 attempts |" in rendered
    assert "| broken | error | - | ValueError |" in rendered
    assert "| future |" not in rendered
    assert "- planned `future` — Ждём официальный RSS." in rendered


def _audit_with_response(monkeypatch, source_id, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(source_audit.httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    report = asyncio.run(source_audit.audit_sources(
        Path("cities/belgrade/sources"), online=True, source_ids=(source_id,),
    ))
    return report["sources"][0]


@pytest.mark.asyncio
async def test_euprava_portal_notice_retains_error_and_adds_separate_diagnostic(monkeypatch):
    page = "<h1>Страница коју сте тражили не може бити приказана.</h1>"
    client = httpx.AsyncClient
    monkeypatch.setattr(source_audit.httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=page)), **kwargs,
    ))
    result = await source_audit.audit_sources(
        Path("cities/belgrade/sources"), online=True,
        source_ids=("euprava_foreigner_registration",),
    )
    [row] = result["sources"]
    assert row["status"] == "error" and row["error_type"] == "ValueError"
    assert row["error_message"] == "eUprava service title missing"
    assert row["provider_reason"] == "service_unavailable_page"
    assert "страницу недоступности" in render_source_health_markdown(result)
    assert source_health_exit_code(result, fail_on_error=True) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 503])
async def test_guidance_http_failures_remain_fatal(monkeypatch, status):
    client = httpx.AsyncClient
    monkeypatch.setattr(source_audit.httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(lambda request: httpx.Response(status)),
        **kwargs,
    ))
    result = await source_audit.audit_sources(
        Path("cities/belgrade/sources"), online=True,
        source_ids=("welcome_serbia_temporary_residence",),
    )
    [row] = result["sources"]
    assert row["status"] == "error" and row["http_status"] == status
    assert row["error_type"] == "HTTPStatusError"
    assert source_health_exit_code(result, fail_on_error=True) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("with_article", [False, True])
async def test_children_video_gallery_is_counted_but_never_used_as_evidence(
    monkeypatch, with_article,
):
    stamp = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    entries = ["video", "event"] if with_article else ["video"]
    feed = "<rss><channel>" + "".join(
        f"<item><title>{name}</title><link>https://www.dkcb.rs/{name}/</link>"
        f"<pubDate>{stamp}</pubDate></item>" for name in entries
    ) + "</channel></rss>"
    pages = {
        "/feed/": feed,
        "/video/": (
            '<h1>АНИМАПОЛИС 2026 – ВИДЕО</h1><div class="entry-content">'
            '<iframe src="https://www.youtube.com/embed/AhrVYw4h0OE"></iframe></div>'
            '<a rel="category tag">Видеогалерија</a>'
        ),
        "/event/": (
            '<h1>Представа</h1><div class="entry-content">' + "Програм представе. " * 12 + "</div>"
        ),
    }

    def handler(request):
        assert request.url.host == "www.dkcb.rs"
        return httpx.Response(200, text=pages[request.url.path])

    client = httpx.AsyncClient
    monkeypatch.setattr(source_audit.httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    result = await source_audit.audit_sources(
        Path("cities/belgrade/sources"), online=True, source_ids=("venue_children_centre",),
    )
    [row] = result["sources"]
    assert row["skipped_video_only"] == 1
    assert not row["item_failures"]
    assert row["fetched_items"] == int(with_article)
    if not with_article:
        assert row["status"] == "empty" and row["fresh_items"] == 0
    assert "пропущено видео без анонса: 1" in render_source_health_markdown(result)


def test_weather_sources_are_visible_in_audit_without_changing_news_counts(monkeypatch):
    client = httpx.AsyncClient

    def respond(request):
        if str(request.url) == FORECAST_URL:
            return httpx.Response(503)
        if str(request.url) == WARNING_URL:
            return httpx.Response(200, text="<html>Changed response</html>")
        assert "wp-json/wp/v2/posts" in request.url.path
        return httpx.Response(200, json=[])

    monkeypatch.setattr(source_audit.httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(respond), **kwargs,
    ))
    report = asyncio.run(source_audit.audit_sources(
        Path("cities/belgrade/sources"), online=True, source_ids=("bvk_outage_news",),
        check_belgrade_weather=True,
    ))
    assert report["active_count"] == 1 and report["error_count"] == 0
    assert report["weather_sources"] == {
        "rhmz_forecast": "http_error", "meteoalarm": "invalid_payload",
    }
    summary = render_source_health_markdown(report)
    assert "РХМЗ: `http_error`" in summary
    assert "MeteoAlarm: `invalid_payload`" in summary


def test_discovery_audit_marks_unreadable_feed_without_counting_it_as_news(monkeypatch):
    client = httpx.AsyncClient

    def respond(request):
        if request.url.host == "www.rts.rs":
            return httpx.Response(200, text="<html>Maintenance</html>")
        assert "wp-json/wp/v2/posts" in request.url.path
        return httpx.Response(200, json=[])

    monkeypatch.setattr(source_audit.httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(respond), **kwargs,
    ))
    report = asyncio.run(source_audit.audit_sources(
        Path("cities/belgrade/sources"), online=True, source_ids=("bvk_outage_news",),
        check_news_discovery=True,
    ))
    assert report["active_count"] == 1 and report["error_count"] == 0
    assert report["news_discovery_feeds"] == [{
        "source_id": "rts_news", "url": "https://www.rts.rs/vesti/rss.html",
        "item_failures": [], "status": "error", "error_type": "ValueError",
    }]
    assert "| rts_news | error | - | 0 |" in render_source_health_markdown(report)


def test_renderer_keeps_prolonged_silence_separate_from_failures(monkeypatch, tmp_path):
    client = httpx.AsyncClient
    monkeypatch.setattr(source_audit.httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[])),
        **kwargs,
    ))
    now = datetime(2026, 11, 1, 12, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(source_audit, "datetime", Clock)
    for _ in range(15):
        report = asyncio.run(source_audit.audit_sources(
            Path("cities/belgrade/sources"), online=True,
            source_ids=("bvk_outage_news",), silence_state=tmp_path / "state.json",
        ))
        now += timedelta(days=1)

    assert report["silence_history_saved"] is True
    assert report["partial_count"] == 1
    assert report["error_count"] == 0
    assert report["sources"][0]["empty_reason"] == "empty_index"
    assert "prolonged_silence, empty_index, тишина 336 ч" in render_source_health_markdown(report)
    assert source_health_exit_code(report, fail_on_error=True) == 0


@pytest.mark.parametrize(("scenario", "status"), [
    ("index_changed", "error"), ("article_changed", "error"), ("old_article", "empty"),
])
def test_aviation_health_distinguishes_broken_and_old_articles(monkeypatch, scenario, status):
    article = "https://aero.telegraf.rs/avio-kompanije/123456-air-serbia"
    date = (datetime.now(UTC) - timedelta(days=4)).isoformat()

    def handler(request):
        if request.url.path == "/avio-kompanije":
            index = ("<main>Promenjena struktura</main>" if scenario == "index_changed"
                     else f'<a href="{article}">Air Serbia</a>')
            return httpx.Response(200, text=index)
        assert str(request.url) == article
        if scenario == "article_changed":
            return httpx.Response(200, text="<article><h2>Air Serbia</h2></article>")
        return httpx.Response(200, text=(
            f'<link rel="canonical" href="{article}">'
            f'<meta property="article:published_time" content="{date}">'
            '<article class="single-article"><h1>Air Serbia</h1><div class="article-content">'
            f'<p>{"Saopštenje o letovima sa beogradskog aerodroma. " * 4}</p></div></article>'
        ))

    row = _audit_with_response(monkeypatch, "media_aero_telegraf", handler)
    assert row["status"] == status
    if scenario == "article_changed":
        assert row["item_failures"][0]["url"] == article
    if scenario == "old_article":
        assert row["empty_reason"] == "empty_fresh"


@pytest.mark.parametrize(("scenario", "status"), [
    ("no_notices", "empty"), ("all_broken", "error"), ("one_broken", "partial"),
])
def test_water_source_keeps_valid_notices_and_reports_errors(monkeypatch, scenario, status):
    stamp = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
    headline = "Планирани радови на водоводној мрежи"
    base = "https://www.bvk.rs/"

    def document(identity, slug):
        return {"id": identity, "slug": slug, "link": f"{base}{slug}/",
                "title": {"rendered": headline}, "date_gmt": stamp}

    broken = document(123456, "broken")
    valid = document(123457, "valid")

    def handler(request):
        if request.url.path == "/wp-json/wp/v2/posts":
            rows = {"no_notices": [], "all_broken": [broken], "one_broken": [broken, valid]}
            return httpx.Response(200, json=rows[scenario])
        if request.url.path == "/broken/":
            return httpx.Response(200, text="<main>Promenjena struktura</main>")
        assert str(request.url) == valid["link"]
        return httpx.Response(200, text=(
            f'<link rel="canonical" href="{valid["link"]}">'
            f'<article class="post-entry-123457"><h1>{headline}</h1><div class="entry-content">'
            f'<p>{"Без воде ће бити потрошачи у овој улици. " * 3}</p></div></article>'
        ))

    row = _audit_with_response(monkeypatch, "bvk_outage_news", handler)
    assert row["status"] == status
    if scenario == "one_broken":
        assert row["fetched_items"] == 1
    if scenario != "no_notices":
        assert [(failure["url"], failure["error_type"]) for failure in row["item_failures"]] == [
            (broken["link"], "ValueError"),
        ]
    else:
        assert row["empty_reason"] == "empty_index"


@pytest.mark.parametrize(("row_html", "status"), [
    ("", "empty"),
    ("<tr><td>Земун</td><td>08:30 - 14:30</td><td>Улица 5</td></tr>", "empty"),
    ("<tr><td>Земун</td><td>08:30 - 14:30</td><td></td></tr>", "error"),
    ("<tr><td>Земун</td><td>08:30 - 14:30</td><td>Улица 5</td></tr>"
     "<tr><td>Врачар</td><td>?</td><td>Улица 3</td></tr>", "partial"),
])
def test_eds_health_distinguishes_empty_table_from_dropped_rows(monkeypatch, row_html, status):
    def handler(request):
        html = (
            "Планирана искључења за датум: 2026-11-24"
            "<table><tr><td>Navigation</td></tr></table>"
            "<table><tr><th>Општина</th><th>Време</th><th>Улице</th></tr>"
            f"{row_html}</table>"
        )
        return httpx.Response(200, text=html, request=request)

    row = _audit_with_response(monkeypatch, "eds_belgrade_outages_today", handler)
    assert row["status"] == status
    if status == "empty":
        assert row["empty_reason"] == ("publication_date_unknown" if row_html else "empty_index")
        assert row["item_failures"] == []
    else:
        assert len(row["item_failures"]) == 1
        assert row["item_failures"][0]["url"] == row["url"]
        assert row["item_failures"][0]["error_message"].startswith("invalid EDS schedule row ")
    if status == "partial":
        assert row["fetched_items"] == 1


@pytest.mark.parametrize(("second_body", "status"), [
    ("", "error"),
    ("Због планираних радова на водоводу потрошачи ће остати без воде.", "partial"),
])
def test_bvk_planned_works_health_reports_missing_notice_body(monkeypatch, second_body, status):
    def handler(request):
        html = (
            "<h1>Планирани радови</h1>"
            "<h2>24.11.2026. Планирани радови у Вождовцу</h2>"
            "<h2>24.11.2026. Планирани радови на Врачару</h2>"
            f"<p>{second_body}</p><h3>Инфо</h3>"
        )
        return httpx.Response(200, text=html, request=request)

    row = _audit_with_response(monkeypatch, "bvk_planned_works", handler)
    assert row["status"] == status
    assert len(row["item_failures"]) == (1 if second_body else 2)
    if status == "partial":
        assert row["fetched_items"] == 1


def test_every_non_active_source_explains_why_it_is_not_collected():
    for source in load_source_registry(Path("cities/belgrade/sources")):
        if source.extraction.status != "active":
            assert source.extraction.inactive_reason, source.id


@pytest.mark.asyncio
async def test_disabled_sources_are_reported_with_reason_and_not_counted_active():
    result = await source_audit.audit_sources(
        Path("cities/belgrade/sources"), online=False,
        source_ids=("city_beograd", "guide_welcome_serbia_residence", "bvk_outage_news"))
    rows = {row["id"]: row for row in result["sources"]}
    assert rows["city_beograd"]["status"] == "disabled"
    assert "city_beograd_news" in rows["city_beograd"]["inactive_reason"]
    assert "welcome_serbia_temporary_residence" in (
        rows["guide_welcome_serbia_residence"]["inactive_reason"])
    assert result["disabled_count"] == 2 and result["active_count"] == 1
    summary = render_source_health_markdown(result)
    assert "- disabled `city_beograd` — Перекрыт city_beograd_news" in summary
    assert "| city_beograd |" not in summary
