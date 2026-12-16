"""Сводка общественного транспорта и самостоятельная новость о перекрытии."""

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from test_bgsaobracaj_notices import ARTICLE, SOURCE
from test_secretariat_scheme import BASE, markup, notice

from relocant_media.collectors.bgsaobracaj_notices import parse_notice_article
from relocant_media.ingestion.persistence import capture_collected_batch, sync_source
from relocant_media.ops.actions_runtime import _map_works
from relocant_media.ops.map_export import encode_map_feed, export_map, read_map_feed
from relocant_media.services.secretariat_scheme import street_scheme
from relocant_media.services.transport_works import INDEX_URL, current_works, matching_work
from relocant_media.sources.registry import load_source_file
from relocant_media.storage.models import Base, Source

NOW = datetime(2026, 12, 16, 13, tzinfo=UTC)
VIEW = BASE + "2270135.2197%2C5595985.483%2C2272428.3306%2C5597114.1235%2C102100"
TEXT = (
    "Током радова на изградњи дистрибутивне топловодне мреже биће обустављен саобраћај "
    "у ул. Теодора Херцла, на територији Градске општине Земун, "
    "у временском периоду од 14. 12. 2026. до 16. 12. 2026. године."
)
DETAIL = (
    "<p>Радови се продужавају до 22.12.2026. године.</p>"
    "<p>Током радова на изградњи дистрибутивне топловодне мреже у улици Теодора Херцла "
    "у периоду од 30.09. до 13.12.2026. године доћи ће до промена.</p>"
    "<p>Радови се изводе на коловозу у улици Теодора Херцла, на делу од улице Новоградска "
    "до улице Тошин бунар, при чему ће предметна деоница бити затворена за саобраћај.</p>"
)
A = [1, 44.841377, 20.397469]
B = [2, 44.841439, 20.404305]
STREETS = {"земун": {
    "теодора херцла": [[10, "Теодора Херцла", [A, [3, 44.8414, 20.4001], B]]],
    "новоградска": [[11, "Новоградска", [A, [4, 44.842, 20.3975]]]],
    "тошин бунар": [[12, "Тошин бунар", [B, [5, 44.842, 20.4043]]]],
}}
PATH = [(44.84146, 20.40419), (44.84129, 20.401), (44.8414, 20.39755)]


def entry(key=11, text=DETAIL, line=PATH, **changes):
    return {
        "id": key, "tip_izmene_id": 1, "mapa_izmene": 1, "tekst": text,
        "naslov_izmene": "Радови у улици Теодора Херцла",
        "pocetak_izmene_display": "2026-09-30 11:00:00", "kraj_izmene": "2026-12-22 11:00:00",
        "lokacija_sirina": "44.8414", "lokacija_duzina": "20.4001",
        "zona_radova": json.dumps({"coordinates": [{"lat": y, "lng": x} for y, x in line]}),
        **changes,
    }


def index(*entries):
    table = "".join(
        f'<tr><td>{item["naslov_izmene"]}</td><td class="hidden md:table-cell">Радови</td>'
        '<td>30/09/2026 - 22/12/2026</td>'
        f'<td><a href="{INDEX_URL}/{item["id"]}">Опширније</a></td></tr>'
        for item in entries
    )
    return (f'<div id="gmap"></div><table>{table}</table>'
            f'<script>let izmene = {json.dumps(entries)};</script>')


def test_linked_line_keeps_two_windows_and_original_source_ids():
    html = markup(TEXT, VIEW, VIEW)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        sync_source(session, "belgrade", SOURCE)
        sync_source(session, "belgrade", load_source_file(
            Path("cities/belgrade/sources/bgprevoz_changes.yaml"),
        ))
        capture_collected_batch(session, [parse_notice_article(html, SOURCE, ARTICLE)])
        session.commit()

        def project(works):
            feed = export_map(session, observed_at=NOW, streets=STREETS, transport_works=works)
            return read_map_feed(encode_map_feed(feed)).incidents

        (before,) = project({})
        assert before.scheme_view and before.points[0].approximate
        works = current_works(index(entry()))
        street, bg = project(works)
        assert street.id == before.id and street.source_url == before.source_url
        assert street.source_map_url == bg.source_url == INDEX_URL + "/11"
        assert street.windows == before.windows and street.ends_on.day == 16
        assert bg.ends_on.day == 22 and bg.starts_on.month == 9
        assert street.lines[0].coordinates == tuple(PATH) == bg.lines[0].coordinates
        assert not street.scheme_view and not street.points
        assert project(current_works(index(entry(), entry(12))))[0] == before
        session.get(Source, "bgprevoz_changes").enabled = False
        session.flush()
        assert project(works) == (before,)


@pytest.mark.parametrize("record", [
    entry(deleted_at="2026-10-10 00:00:00"),
    entry(kraj_izmene="2026-12-18 00:00:00"),
    entry(text="<p>Радови су обустављени.</p>" + DETAIL),
    entry(text="<p>Возила ће саобраћати улицом Теодора Херцла.</p>"),
    entry(tekst=None),
])
def test_skip_bad_row_without_losing_independent_valid_line(record):
    assert set(current_works(index(record, entry(12)))) == {INDEX_URL + "/12"}


@pytest.mark.parametrize("data", [
    index(entry()).replace("30/09/2026", "02/11/2026"),
    index(entry()).replace("<tr>", "<tr hidden>"),
    index(entry()).replace("<td>Радови у", "<td>Пример у"),
    index(entry()).replace("md:table-cell", "invisible"),
    index(entry()).replace("</table>", index(entry()).split("<table>")[1].split("<script>")[0]),
])
def test_skip_inconsistent_table(data):
    assert not current_works(data)


@pytest.mark.parametrize("record", [
    entry(text=DETAIL.replace("топловодне", "водоводне")),
    entry(text=DETAIL.replace("Теодора Херцла", "Друга")),
    entry(text=DETAIL.replace("Радови се продужавају", "Измена је")),
    entry(text=DETAIL.replace("Новоградска", "Друга")),
    entry(text=DETAIL.replace("затворена за саобраћај", "отворена за саобраћај")),
    entry(naslov_izmene="Теодора Херцла – Фаза 2"),
    entry(line=[PATH[0], (44.8414, 20.401)]),
    entry(line=[PATH[0], (44.8, 20.0), PATH[-1]]),
])
def test_never_borrow_another_street_phase_window_or_geometry(record):
    html = markup(TEXT, VIEW, VIEW)
    doc = notice(html)
    scheme = street_scheme(doc, html, STREETS)
    assert scheme
    assert matching_work(doc, scheme, current_works(index(record)), STREETS) is None


def test_live_index_only_on_runner_and_failures_leave_snapshot_available(monkeypatch):
    calls = []
    response = httpx.Response(200, text=index(entry()), request=httpx.Request("GET", INDEX_URL))

    def fetch(method, url, **kw):
        calls.append((method, url))
        assert not kw["follow_redirects"] and not kw["trust_env"]
        return httpx.Client(transport=httpx.MockTransport(lambda _: response)).stream(method, url)

    monkeypatch.setattr(httpx, "stream", fetch)
    env = {"MAP_BG_PREVOZ_INDEX": "true"}
    assert _map_works(env) == {} and not calls
    env["GITHUB_ACTIONS"] = "true"
    assert set(_map_works(env)) == {INDEX_URL + "/11"}
    assert calls == [("GET", INDEX_URL)]
    response = httpx.Response(503)
    assert _map_works(env) == {}
