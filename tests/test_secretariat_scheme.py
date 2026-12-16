import math
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from test_bgsaobracaj_notices import ARTICLE, SOURCE, article_html

from relocant_media.ai.models import EvidenceDocument, RussianDraft
from relocant_media.collectors.bgsaobracaj_notices import parse_notice_article
from relocant_media.domain.city_profile import load_city_profile
from relocant_media.ingestion.persistence import capture_collected_batch, sync_source
from relocant_media.ops.map_export import (
    Incident,
    SchemeView,
    encode_map_feed,
    export_map,
    read_map_feed,
)
from relocant_media.services.editorial_products import (
    build_presentation,
    present_draft,
    verify_stored_presentation,
)
from relocant_media.services.native_map import bind_native_map_draft, verify_live_native_map
from relocant_media.services.rich_delivery import prepare_native_transport
from relocant_media.services.secretariat_scheme import scheme_bounds, street_scheme
from relocant_media.storage.models import Base

BASE = ("https://szsgis.beograd.gov.rs/portal/apps/webappviewer/index.html"
        "?id=d63574931dc04551b7109cdc1a3359ea&extent=")
VIEW = BASE + "2269326.7666%2C5595521.6833%2C2271619.8774%2C5596650.3238%2C102100"
WRONG = BASE + "2276183.6403%2C5581424.626%2C2278476.7512%2C5582553.2665%2C102100"
TEXT = ("Биће измењен режим саобраћаја у ул. Златиборској , по фазама 1-4, "
        "на територији Градске општине Земун, у временском периоду од 9. 12. 2026. "
        "до 18. 12. 2026. године.")
ROADS = {"земун": {"златиборска": [[1, "Златиборска", [
    [11, 44.837, 20.390], [12, 44.838, 20.397], [13, 44.839, 20.410],
]]]}}


def markup(text=TEXT, icon=VIEW, link=VIEW):
    return article_html(body=(
        f'{text}</p><figure><a href="{icon}"><img src="/uploads/images/GIS%20mapa.png"></a>'
        f'</figure><p><a href="{WRONG}"><a href="{link}">Мапа заузећа</a></a>'
    ))


def notice(html):
    return EvidenceDocument.model_validate(
        parse_notice_article(html, SOURCE, ARTICLE), from_attributes=True,
    )


def test_scheme_view_accepts_projection_roundoff_but_not_a_changed_extent():
    (south, west), (north, east) = scheme_bounds(VIEW)
    other_platform = ((math.nextafter(south, north), west), (north, east))
    view = SchemeView(url=VIEW, bounds=other_platform)
    assert SchemeView.model_validate_json(view.model_dump_json()).bounds == other_platform
    with pytest.raises(ValidationError):
        SchemeView(url=VIEW, bounds=((south, west), (north, east + 1e-9)))
    with pytest.raises(ValidationError):
        SchemeView(url=VIEW + "#other", bounds=other_platform)


def test_figure_and_innermost_caption_override_stale_wrappers():
    html = markup()
    scheme = street_scheme(notice(html), html, ROADS)
    assert scheme.url == VIEW
    assert scheme.bounds[0] == pytest.approx((44.834610, 20.385709), abs=1e-6)
    assert scheme.bounds[1] == pytest.approx((44.841799, 20.406309), abs=1e-6)
    assert scheme.markers == (("Златиборска", 44.838, 20.397),)
    assert not street_scheme(notice(html), html, {})
    assert not street_scheme(notice(html), None, ROADS)
    assert not street_scheme(notice(html), markup(TEXT.replace("9.", "10.")), ROADS)
    assert not street_scheme(notice(html).model_copy(update={"source_id": "other"}), html, ROADS)


@pytest.mark.parametrize("url", [
    VIEW.replace("szsgis.", "other."), VIEW.replace("https:", "http:"),
    VIEW.replace("d6357", "a6357"), VIEW + "&id=2", VIEW + "#test",
    VIEW.replace("102100", "4326"), VIEW.replace("2269326", "2279326"),
    VIEW.replace("2269326", "2169326"), VIEW.replace("5595521", "1595521"),
    VIEW.replace("5595521.6833", "NaN"), VIEW.replace("2271619.8774", "2269326.7666"),
])
def test_reject_unknown_application_projection_or_invalid_extent(url):
    assert scheme_bounds(url) is None
    html = markup(icon=url, link=url)
    assert street_scheme(notice(html), html, ROADS) is None


@pytest.mark.parametrize("html", [
    markup(icon=WRONG), markup(link=WRONG), markup(link=WRONG, icon=WRONG),
    markup().replace("GIS%20mapa.png", "banner.png"),
    markup().replace("<figure>", "<figure hidden>"),
    markup().replace("Мапа заузећа", "Други линк"),
    markup(TEXT.replace("Земун", "Врачар")),
    markup(TEXT.replace("Златиборској", "Златиборској и Непознатој")),
    markup(TEXT.replace("9. 12.", "19. 12.")), markup(TEXT.replace("18. 12.", "32. 12.")),
    markup(TEXT + " Друга фаза од 22. 12. 2026. године."),
    markup(TEXT.replace("до 18.", "од 7 до 12 часова до 18.")),
])
def test_no_marker_for_unconfirmed_frame_street_or_dates(html):
    assert street_scheme(notice(html), html, ROADS) is None


def test_ambiguous_house_stays_street_level_and_only_on_the_specified_weekday():
    html = markup(
        "Заузет део коловоза у ул. Златиборска бр. 3 (испред КП 1/2 КО Земун), "
        "на територији општине Земун, у временском периоду "
        "од 14. 11. 2026. до 5. 12. 2026. (сваке суботе)."
    )
    scheme = street_scheme(notice(html), html, ROADS)
    assert scheme.recurring and scheme.date_only
    assert [a.day for a, _ in scheme.periods] == [14, 21, 28, 5]
    assert scheme.markers[0][0] == "Златиборска"


def test_every_named_street_must_be_in_same_view_and_district():
    html = markup(TEXT.replace("Златиборској", "Златиборској и Другој"))
    streets = {"земун": {**ROADS["земун"], "друга": [
        [2, "Друга", [[44, 44.836, 20.399], [45, 44.840, 20.397]]],
    ]}}
    scheme = street_scheme(notice(html), html, streets)
    assert {s[0] for s in scheme.markers} == {"Златиборска", "Друга"}
    assert street_scheme(notice(html), html, ROADS) is None
    streets["земун"]["друга"][0][2][0][1] = 44.70
    assert street_scheme(notice(html), html, streets) is None


def test_explicit_hours_and_parcel_do_not_become_a_house():
    text = ("Обуставе саобраћаја и заузећа коловоза у ул. Златиборској у зони КП 12/5 КО Земун, "
            "на територији градске општине Земун, дана 6. 12. 2026. године "
            "у периоду од 07 до 12 часова.")
    html = markup(text)
    scheme = street_scheme(notice(html), html, ROADS)
    assert not scheme.date_only
    assert [(a.hour, b.hour) for a, b in scheme.periods] == [(7, 12)]
    assert scheme.markers[0][0] == "Златиборска"
    inverted = markup(text.replace("07 до", "15 до"))
    assert not street_scheme(notice(inverted), inverted, ROADS)


def test_same_view_in_snapshot_review_button_and_public_feed(monkeypatch):
    html = markup()
    doc = notice(html)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr("relocant_media.services.native_map._secretariat_street_index",
                        lambda _: ROADS)
    with Session(engine) as session:
        sync_source(session, "belgrade", SOURCE)
        capture_collected_batch(session, [parse_notice_article(html, SOURCE, ARTICLE)])
        session.commit()
        feed = export_map(session, observed_at=datetime(2026, 12, 9, tzinfo=UTC), streets=ROADS)
        (event,) = read_map_feed(encode_map_feed(feed)).incidents
        assert not event.lines and not event.areas and not event.addresses
        assert event.starts_on.isoformat() == "2026-12-09"
        assert event.ends_on.isoformat() == "2026-12-18"
        (pin,) = event.points
        assert pin.approximate and pin.address is None
        row = event.model_dump()
        row["points"][0]["approximate"] = False
        with pytest.raises(ValidationError):
            Incident.model_validate(row)
        row = event.model_dump()
        row["scheme_view"]["url"] = WRONG
        with pytest.raises(ValidationError):
            Incident.model_validate(row)
        p = build_presentation(session, 1, (doc,), document_ids=[1],
                               profile=load_city_profile("belgrade"), rubric_id="city_changes")
        draft = present_draft(
            RussianDraft(title="Работы на Златиборской", body="Ограничения движения в Земуне.",
                         claim_ids=("street",)), p, category="transport",
        )
        p = bind_native_map_draft(p, draft)
        verify_stored_presentation(session, 1, (doc,), document_ids=[1], presentation=p)
        scheme = p.native_map["point"]["street_scheme"]
        assert event.scheme_view.url == scheme["url"] == VIEW
        assert scheme["street_references"] == [
            {"street": pin.label, "lat": pin.lat, "lon": pin.lon},
        ]
        verify_live_native_map(p.native_map, doc, html)
        for changed in (None, html.replace(VIEW, WRONG), html.replace(VIEW, VIEW + "&x=9")):
            with pytest.raises(ValueError, match="road map changed"):
                verify_live_native_map(p.native_map, doc, changed)
        monkeypatch.setenv("RELOCANT_MAP_TELEGRAM_APP", "https://t.me/relocant_media_belgrade_bot")
        package = SimpleNamespace(presentation=p, outcome=SimpleNamespace(draft=draft))
        publisher = SimpleNamespace(bot=SimpleNamespace(send_notice_message=lambda *args: None))
        _, prepared = prepare_native_transport(
            package, publisher, None,
            editorial_text=f"{draft.title}\n\n{draft.body}\n\nИсточник: {doc.url}",
        )
        assert prepared.map_url == f"https://t.me/relocant_media_belgrade_bot?startapp={event.id}"
    engine.dispose()
