"""Минимальные официальные формы a116609/BVK и отрицательные примеры без сети."""

from datetime import UTC, datetime
from typing import Any

import pytest

from relocant_media.ai.models import EvidenceDocument
from relocant_media.services import water_outage_scope as scope

CITY_URL = ("https://www.beograd.rs/lat/servisne-informacije/vodovod-i-kanalizacija/"
            "a116609/Planirani-radovi-na-vodovodnoj-mrezi.html")
CITY_BODY = (
    "Zbog planiranih radova na vodovodnoj mreži u opštini Voždovac, u petak, "
    "13. novembra 2026. godine, u periodu od 8.30 do 18.00 sati, bez vode će ostati "
    "potrošači u Ulici kralja Bodina, na delu od Vidske do Kruševačke ulice. "
    "Za najnužnije potrebe za pijaćom vodom obezbeđena je auto-cisterna."
)
NEWS_URL = ("https://www.bvk.rs/prekidi-u-snabdevanju-vodom-i-umanjen-pritisak-u-naselju-"
            "ledine-i-delu-naselja-surcin/")
NEWS_TITLE = "Прекиди у снабдевању водом и умањен притисак у насељу Ледине и делу насеља Сурчин"
NEWS_BODY = (
    "У протеклом периоду ЈКП „Београдски водовод и канализација“ бележи повећан број "
    "пријава грађана који се односе на повремене прекиде у снабдевању водом у насељу "
    "Ледине и делу насеља Сурчин."
)
MAP_URL = "https://www.bvk.rs/wp-content/uploads/2026/06/ledine-mapa-1030x601.webp"


def document(**changes: Any) -> EvidenceDocument:
    return EvidenceDocument.model_validate({
        "source_id": "city_beograd", "url": CITY_URL,
        "title": "Плановые работы 13.11.2026", "body": CITY_BODY, **changes,
    })


def news(**changes: Any) -> EvidenceDocument:
    return document(source_id="bvk_outage_news", url=NEWS_URL,
                    title=NEWS_TITLE, body=NEWS_BODY, **changes)


def map_html(*, href: str = MAP_URL, title: str = "ledine-mapa") -> str:
    # Проверенная структура article post-91008; thumbnail — wp-image-91012.
    return (
        f'<link rel="canonical" href="{NEWS_URL}"><article class="post-entry post-91008">'
        '<div class="blog-meta"><a class="small-preview" '
        f'href="{href}" itemprop="image" itemtype="https://schema.org/ImageObject" '
        f'title="{title}"><img class="wp-image-91012 wp-post-image" '
        'src="https://www.bvk.rs/wp-content/uploads/2026/06/ledine-mapa-180x180.webp">'
        f'</a></div><blockquote class="first-quote">{NEWS_TITLE}</blockquote>'
        f'<div class="entry-content" itemprop="text"><p>{NEWS_BODY}</p></div></article>'
    )


def test_real_city_segment_preserves_source_names_and_case() -> None:
    assert scope.extract_water_segments(document()) == [{
        "municipality": "Voždovac", "street": "kralja Bodina",
        "start": "Vidske", "end": "Kruševačke",
    }]


@pytest.mark.parametrize(("second_day", "expected_day"), [("utorak, 24.", 24), ("sredu, 25.", 25)])
def test_municipal_sections_keep_their_own_dates_and_times(second_day, expected_day) -> None:
    notice = document(
        source_id="city_beograd_news",
        url="https://www.beograd.rs/lat/beoinfo-vesti/a116747/Radovi-na-vodovodnoj-mrezi-u-utorak.html",
        title="Radovi na vodovodnoj mreži",
        published_at=datetime(2026, 11, 20, 23, tzinfo=UTC),
        published_at_precision="day",
        body=(
            "Zbog planiranih radova na vodovodnoj mreži u opštini Savski venac, "
            "u utorak, 24. novembra, u periodu od 8 do 15 sati, "
            "bez vode će ostati potrošači u bloku oivičenom Fabrisovom, Zvečanskom, "
            "Dr Milutina Ivkovića i Oblakovskom ulicom.\n"
            f"U opštini Voždovac, u {second_day} novembra, u periodu od 8 do 16 sati, "
            "bez vode će ostati potrošači u ulicama Brane Ćosića (od broja 16 do broja 42), "
            "Katarine Ivanović i Rastka Petrovića."
        ),
    )
    block, streets = scope.extract_water_outage_scopes(notice)
    assert (block.municipality, block.starts_at.day, block.ends_at.hour) == ("Savski venac", 24, 15)
    assert len(block.boundary) == 4
    assert (streets.municipality, streets.starts_at.day, streets.ends_at.hour) == (
        "Voždovac", expected_day, 16,
    )
    assert streets.whole_streets == ("Katarine Ivanović", "Rastka Petrovića")
    assert len(streets.ranges) == 1


_VOZDOVAC_STREET_LIST = (
    "U opštini Voždovac, 24. novembra 2026. godine, od 8.00 do 16.00 sati, "
    "bez vode će ostati potrošači u sledećim ulicama:"
)


def test_service_notice_reads_bulleted_streets_within_their_municipal_window() -> None:
    notice = document(body="\n\n".join((
        "U opštini Savski venac, 24. novembra 2026. godine, od 8.00 do 15.00 sati, "
        "bez vode će ostati potrošači u bloku oivičenom Fabrisovom, Zvečanskom, "
        "Dr Milutina Ivkovića i Oblakovskom ulicom.",
        "VOŽDOVAC",
        _VOZDOVAC_STREET_LIST,
        "Brane Ćosića (od broja 16 do broja 42)",
        "Katarine Ivanović",
        "Rastka Petrovića",
        "Medakovićevoj (od Zaplanjske do Katarine Ivanović)",
        "Ignjata Joba (od broja 1 do broja 15)",
        "Raspored auto cisterni:",
        "Treća Ulica",
    )))

    block, streets = scope.extract_water_outage_scopes(notice)
    assert (block.municipality, block.starts_at.hour, block.ends_at.hour) == ("Savski venac", 8, 15)
    assert len(block.boundary) == 4
    assert (streets.municipality, streets.starts_at.hour, streets.ends_at.hour) == (
        "Voždovac", 8, 16,
    )
    assert streets.whole_streets == ("Katarine Ivanović", "Rastka Petrovića")
    assert [(item.street, item.first, item.last) for item in streets.ranges] == [
        ("Brane Ćosića", 16, 42), ("Ignjata Joba", 1, 15),
    ]
    assert streets.segments == ({
        "municipality": "Voždovac", "street": "Medakovićevoj",
        "start": "Zaplanjske", "end": "Katarine Ivanović",
    },)


@pytest.mark.parametrize("following", [
    "Katarine Ivanović\n\nOsim jednog dela.",
    "VRAČAR\n\nTreća Ulica",
    "Medakovićevoj (deo ulice)",
    "Spisak nije objavljen.",
])
def test_incomplete_or_excluded_bulleted_scope_stays_unmapped(following: str) -> None:
    assert scope.extract_water_outage_scopes(document(
        body=f"{_VOZDOVAC_STREET_LIST}\n\n{following}",
    )) == ()


def test_only_explicit_full_settlement_is_eligible() -> None:
    text = CITY_BODY.split("potrošači", 1)[0] + "potrošači u celom naselju Ripanj."
    assert scope.extract_water_settlement(document(body=text)) == ("Voždovac", "Ripanj")
    assert scope.extract_water_settlement(document(body=text.replace("celom ", ""))) is None
    assert scope.extract_water_settlement(document(body=text + " Osim Ulice Broj Jedan.")) is None


def test_simple_water_section_keeps_original_segment() -> None:
    only, = scope.extract_water_outage_scopes(document())
    assert only.segments == tuple(scope.extract_water_segments(document()))
    assert only.starts_at.hour == 8 and only.ends_at.hour == 18


@pytest.mark.parametrize(("streets", "expected"), [
    ("Vinogradskoj (od Surčinske do broja 24), Ritskoj",
     ("Vinogradskoj", "Surčinske", "24", "end")),
    ("Виноградској од кућног броја 24 до Сурчинске и Ритској",
     ("Виноградској", "Сурчинске", "24", "start")),
])
def test_water_part_between_crossing_and_house_keeps_both_endpoints(streets, expected):
    notice = document(body=_VOZDOVAC_STREET_LIST.replace(
        "sledećim ulicama:", f"ulicama {streets}.",
    ))
    only, = scope.extract_water_outage_scopes(notice)
    segment, = only.mixed_segments
    assert (segment.street, segment.crossing, segment.number, segment.house_side) == expected
    assert only.whole_streets in [("Ritskoj",), ("Ритској",)]
    assert only.segments == ()


def test_unparenthesized_street_stretch_is_not_treated_as_whole_street():
    notice = document(body=_VOZDOVAC_STREET_LIST.replace(
        "sledećim ulicama:", "ulicama Vinogradskoj od Surčinske do Ritske, Zvečanskoj.",
    ))
    only, = scope.extract_water_outage_scopes(notice)
    assert only.whole_streets == ("Zvečanskoj",)
    assert only.segments == ({
        "municipality": "Voždovac", "street": "Vinogradskoj", "start": "Surčinske", "end": "Ritske",
    },)


def test_timed_section_accepts_separate_neighborhood_and_street_lists():
    notice = document(body=(
        "U opštini Zemun, 13. novembra 2026. godine, od 8 do 15 sati, "
        "bez vode će ostati potrošači u naseljima Altina i Plavi horizonti.\n\n"
        "RAKOVICA\n\nU opštini Rakovica, 13. novembra 2026. godine, od 9 do 16 sati, "
        "bez vode će ostati potrošači u:\n\n"
        "NASELJIMA:\n\nVidikovac\n\nLabudovo brdo\n\n"
        "ULICAMA:\n\n17. oktobra\n\nPrvoboraca (od 17. oktobra do Susedgradske)\n\n"
        "Raspored auto cisterni:\n\nTreća Ulica"
    ))
    first, second = scope.extract_water_outage_scopes(notice)
    assert first.neighborhoods == ("Altina", "Plavi horizonti")
    assert second.neighborhoods == ("Vidikovac", "Labudovo brdo")
    assert first.settlements == second.settlements == ()
    assert (first.ends_at.hour, second.ends_at.hour) == (15, 16)
    assert second.whole_streets == ("17. oktobra",)
    assert second.segments == ({
        "municipality": "Rakovica", "street": "Prvoboraca",
        "start": "17. oktobra", "end": "Susedgradske",
    },)


def test_water_section_lists_independent_whole_settlements_and_houses() -> None:
    body = "\n\n".join([
        "BARAJEVO",
        "U opštini Barajevo, 13. novembra 2026. godine, od 09:00 do 18:00 sati, "
        "bez vode će ostati potrošači u sledećim naseljima:",
        "Barajevo (centar)", "Vranić", "Baćevac",
        "ČUKARICA",
        "U opštini Čukarica, 13. novembra 2026. godine, od 10:00 do 14:00 sati, "
        "bez vode će ostati potrošači u celom naselju Sremčica i u ulici Lepa, "
        "na brojevima 4, 6 i 8.",
    ])
    evidence = document(body=body)
    places = scope.extract_water_settlements(evidence)
    assert [(item.settlement.name, item.starts_at.hour, item.ends_at.hour) for item in places] == [
        ("Vranić", 9, 18), ("Baćevac", 9, 18), ("Sremčica", 10, 14),
    ]
    first, second = scope.extract_water_outage_scopes(evidence)
    assert not first.addresses
    assert [item["number"] for item in second.addresses] == ["4", "6", "8"]
    assert scope.extract_water_settlement(evidence) is None


def test_water_exception_excludes_whole_scope() -> None:
    text = CITY_BODY.split("potrošači", 1)[0] + (
        "potrošači u sledećim naseljima:\n\nRipanj\n\nOsim ulice Prve."
    )
    assert not scope.extract_water_settlements(document(body=text))


def test_real_cyrillic_bvk_segment() -> None:
    body = (
        "Због планираних радова на водоводној мрежи у општини Вождовац, у петак, "
        "13. новембра 2026. године, у периоду од 8.30 до 18.00 сати, без воде ће остати "
        "потрошачи у Улици краља Бодина, на делу од Видске до Крушевачке улице."
    )
    assert scope.extract_water_segments(document(
        source_id="bvk_planned_works", url="https://www.bvk.rs/planirani-radovi/", body=body,
    )) == [{"municipality": "Вождовац", "street": "краља Бодина",
            "start": "Видске", "end": "Крушевачке"}]


def test_second_word_order_and_dated_bvk_title() -> None:
    body = ("Због радова на општини Врачар, без воде ће остати потрошачи "
            "у Хаџи Мелентијевој улици од Браничевске до Петра Кочића.")
    assert scope.extract_water_segments(document(
        source_id="bvk_planned_works", url="https://bvk.rs/planirani-radovi/",
        title="29.09.2026. Планирани радови у општини Врачар", body=body,
    )) == [{"municipality": "Врачар", "street": "Хаџи Мелентијевој",
            "start": "Браничевске", "end": "Петра Кочића"}]


@pytest.mark.parametrize("body", [
    CITY_BODY.replace("13. novembra 2026.", "31. novembra 2026."),
    CITY_BODY.replace("13. novembra 2026.", "sutra"),
    CITY_BODY.replace("u opštini Voždovac,", "u Beogradu,"),
    CITY_BODY.replace("bez vode će ostati potrošači", "izvode se radovi"),
    CITY_BODY.replace("do Kruševačke ulice", "do kućnog broja 12"),
    CITY_BODY.replace("do Kruševačke ulice", "do okolnih ulica"),
    CITY_BODY.replace("do Kruševačke ulice", "do Vidske ulice"),
    CITY_BODY.replace("na delu od Vidske do Kruševačke ulice", "i okolnim ulicama"),
    CITY_BODY + " U opštini Vračar, 14. novembra 2026. godine takođe su radovi.",
    CITY_BODY + " U opštini Vračar, privremeno se izvode radovi.",
])
def test_ambiguous_or_incomplete_scope_is_not_invented(body: str) -> None:
    assert scope.extract_water_segments(document(body=body)) == []


@pytest.mark.parametrize("changes", [
    {"source_id": "rss_repost"},
    {"url": CITY_URL.replace("https:", "http:")},
    {"url": CITY_URL.replace("www.beograd.rs", "www.beograd.rs.evil.test")},
    {"url": CITY_URL.replace("www.beograd.rs", "evil@www.beograd.rs")},
    {"url": CITY_URL.replace("vodovod-i-kanalizacija", "saobracaj-i-prevoz")},
    {"url": CITY_URL + "?"},
    {"url": CITY_URL + "#map"},
])
def test_source_provenance_required(changes: dict[str, Any]) -> None:
    assert scope.extract_water_segments(document(**changes)) == []


def test_real_bvk_map_href_only_no_download_or_original_url_invention() -> None:
    assert scope.extract_official_water_map(news(), map_html()) == MAP_URL


def test_explicit_map_link_in_matching_article_body() -> None:
    html = map_html().replace('class="blog-meta"', 'class="entry-content"')
    html = html.replace(' itemprop="image" itemtype="https://schema.org/ImageObject"', "")
    assert scope.extract_official_water_map(news(), html) == MAP_URL


@pytest.mark.parametrize("href", [
    MAP_URL.replace("https:", "http:"),
    MAP_URL.replace("www.bvk.rs", "www.bvk.rs.evil.test"),
    MAP_URL.replace("www.bvk.rs", "attacker@www.bvk.rs"),
    MAP_URL.replace("www.bvk.rs", "127.0.0.1"),
    MAP_URL + "?token=x", MAP_URL + "#map", MAP_URL.replace(".webp", ".svg"),
    "https://www.bvk.rs/wp-content/uploads/2020/01/zatvarac-662.jpg",
    "https://www.beogradsad.rs/lat/mape",
    "https://www.bvk.rs/kvarovi-na-mrezi/#cisterne",
])
def test_unsafe_or_unrelated_assets_rejected(href: str) -> None:
    assert scope.extract_official_water_map(news(), map_html(href=href)) is None


@pytest.mark.parametrize("transform", [
    lambda html: html.replace('class="blog-meta"', 'class="banner"'),
    lambda html: html.replace('class="blog-meta"', 'class="blog-meta" hidden'),
    lambda html: html.replace('<article ', '<article hidden '),
    lambda html: '<nav>' + html + '</nav>',
    lambda html: html.replace('<div class="blog-meta">', '<aside class="blog-meta">'),
    lambda html: html.replace('itemtype="https://schema.org/ImageObject"', 'itemtype="unknown"'),
    lambda html: html.replace(NEWS_TITLE, "Другое объявление"),
    lambda html: html.replace(NEWS_BODY, "Другой текст объявления"),
    lambda html: html.replace('rel="canonical"', 'rel="alternate"'),
    lambda html: html.replace(NEWS_URL, "https://www.bvk.rs/another-news/"),
    lambda html: html + html,
])
def test_map_must_belong_to_exact_visible_article(transform: Any) -> None:
    assert scope.extract_official_water_map(news(), transform(map_html())) is None


def test_two_maps_are_ambiguous() -> None:
    extra = ('<a title="other-mapa" '
             'href="https://www.bvk.rs/wp-content/uploads/2026/06/other-mapa.webp">Карта</a>')
    html = map_html().replace(f"<p>{NEWS_BODY}</p>", f"<p>{NEWS_BODY}</p>{extra}")
    assert scope.extract_official_water_map(news(), html) is None


def test_cistern_map_is_not_an_outage_map() -> None:
    html = map_html(href=MAP_URL.replace("ledine-mapa", "cisterne-mapa"), title="cisterne-mapa")
    assert scope.extract_official_water_map(news(), html) is None


def test_water_news_identity_required_and_city_banner_is_not_map() -> None:
    assert scope.extract_official_water_map(document(), map_html()) is None
    wrong = news().model_copy(update={"body": "Другая новость без сведений о водоснабжении." * 3})
    assert scope.extract_official_water_map(wrong, map_html()) is None
    assert scope.extract_official_water_map(news(), map_html(title="Фото")) is None


def test_size_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scope, "MAX_DOCUMENT_BYTES", 10)
    assert scope.extract_water_segments(document()) == []
    assert scope.extract_official_water_map(news(), map_html()) is None
    monkeypatch.setattr(scope, "MAX_DOCUMENT_BYTES", 100_000)
    monkeypatch.setattr(scope, "MAX_HTML_BYTES", 10)
    assert scope.extract_official_water_map(news(), map_html()) is None
