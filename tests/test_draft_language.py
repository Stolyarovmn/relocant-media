import pytest

from relocant_media.domain.draft_language import draft_language_reason, normalize_draft_letters


@pytest.mark.parametrize("case", ["exact", "other", "link", "no_proof", "unverified",
                                  "unused", "spelling", "code"])
def test_dual_script_route_only_uses_quoted_name_in_verified_draft(case):
    from test_editorial_pipeline import _claims

    from relocant_media.ai.claim_scope import route_draft
    from relocant_media.ai.models import RussianDraft

    text = "Автобусы идут через Карађорђево (Karađorđevo)."
    if case == "spelling":
        text = text.replace("Карађорђево", "Карођорђево")
    if case in {"link", "code"}:
        prefix = "https://example.rs/" if case == "link" else "@"
        text = text.replace("Кара", prefix + "Кара")
    claims = _claims()
    claim = claims.claims[0]
    quote = "Kroz Karađorđevo." if case != "no_proof" else "Kroz Karađorđevo2."
    ref = claim.citations[0].model_copy(update={"quote": quote})
    claims = claims.model_copy(update={"claims": (claim.model_copy(update={"citations": (ref,)}),)})
    draft = RussianDraft(title="Изменение маршрута", body=text,
                        claim_ids=("other" if case == "unused" else claim.claim_id,))
    fixed = route_draft(draft, claims, set() if case == "unverified" else {claim.claim_id},
                        "sport" if case == "other" else "transport")
    if case != "exact":
        assert fixed == draft
        return
    assert fixed.body == "Автобусы идут через Караджорджево (Karađorđevo)."
    assert fixed.claim_ids == draft.claim_ids
    assert not draft_language_reason(fixed.title, fixed.body)


def test_letter_cleanup_keeps_links_codes_names_and_ambiguous_spellings():
    keep = ("На Bulevar kralja Aleksandra, у Barič. СУ-27 мурaлы-2 мурaлы.rs "
            "https://primer.rs/мурaлы @мурaлы #мурaлы дoм Мурaлы мурaлx мурaлoм.")
    assert normalize_draft_letters(keep) == keep
    result = normalize_draft_letters("На стене мурaлы, рядом цвeты.")
    assert result == "На стене муралы, рядом цветы."


@pytest.mark.parametrize("body", [
    "Крајњи рок за завршетак изградње Новог српског моста је пролеће 2027. године.",
    "С 23 по 25 октября на теренима SC-a «Kovilovo» пройдёт такмичење у препонском јахању.",
    "Ulaz je besplatan, program počinje u deset časova.",
    "The event takes place in Belgrade and entry is free.",
    "Улаз бесплатан.",
    "На аукцион выставили оригинальный дрес футболиста.",
    "На аукцион передали игровой dres.",
    "Деньги от продажи дреса пойдут на восстановление клуба.",
    "Кошаркаши Партизана победили су екипу Меге резултатом 94:79. Матч прошёл в Белграде.",
    "Изменения уже в силе. Улице су затворене. Радници су се вратили на терен.",
    "Деца су добила поклоне.",
    "«Добиле су награде».",
])
def test_untranslated_body_is_blocked(body):
    assert draft_language_reason("[тестовый запуск] Новость Белграда", body)


@pytest.mark.parametrize("body", [
    "Часть Звездары останется без воды с 08:00 до 18:00.",
    "Адрес клуба указан на игровой футболке. Дресс-кода нет.",
    "В Kovilovo пройдут соревнования «Trofej Beograda». Вход бесплатный.",
    "Работы на Egipatska и Vojvođanska продлены до 25 октября.",
    "Движение по улице Карагеоргиевой (Karađorđeva) изменится с 23 октября.",
    "Ремонт на Воеводинской (Vojvođanska) продлится до 31 декабря.",
    "Баскетболисты «Партизана» победили «Мегу» со счётом 94:79.",
    "На выставке показали Су-27. Подрядчики представили СУ нового типа.",
    "Остались в силе ограничения на улице Су Чжоу. Подробнее на https://primer.rs/су.",
])
def test_russian_prose_preserves_local_names(body):
    assert draft_language_reason("[тестовый запуск] Новости Белграда", body) is None


def test_non_russian_title_is_also_blocked():
    assert draft_language_reason("Гости су победили у Београду", "Матч закончился.")
    assert draft_language_reason("Футболист передал дрес на аукцион", "Это форма клуба.")
    assert draft_language_reason("Saobraćaj u Beogradu", "Вход бесплатный.")


# #316: заглавная буква не делает сербскую кириллицу допустимой в русском тексте.
@pytest.mark.parametrize("body", [
    "На Војвођанской между Хајдук Вељкова и Десанке Максимовић открыто по полосе.",
    "Подтопления затронули Южный бульвар, Војвођанска улица на Новом Белграде.",
    "Земунски пут закрыт у Сајмиште и Зарије Вујошевића.",
    "Движение по улице «Карађорђева» изменится с 23 октября.",
])
def test_serbian_cyrillic_names_are_blocked(body):
    assert draft_language_reason("Новости Белграда", body)


def test_serbian_cyrillic_in_title_is_blocked():
    assert draft_language_reason("Перекрытие на Војвођанской", "Вход бесплатный.")


def test_transport_brief_rejects_serbian_cyrillic():
    from pydantic import ValidationError

    from relocant_media.ops.belgrade_digests import TransportBrief

    with pytest.raises(ValidationError, match="Serbian Cyrillic"):
        TransportBrief(text="Земунски пут закрыт у Сајмиште.", details=())
    assert TransportBrief(text="Земунский путь (Zemunski put) закрыт.", details=()).text
