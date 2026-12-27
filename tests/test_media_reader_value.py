"""Спорная новость получает разбор с проверкой фактов и обязательным согласованием."""
import json
from datetime import UTC, datetime, timedelta

import pytest
from test_editorial_pipeline import FakeProvider, _claims, _ranking, _verification
from test_rejection_review import Provider, response

from relocant_media.ai.models import (
    EvidenceDocument,
    PublicationStatus,
    RussianDraft,
)
from relocant_media.ai.pipeline import EditorialPipeline
from relocant_media.ai.reader_value import reader_passages, recover_selection, repair_format
from relocant_media.ai.rejection_review import audit_rejection
from relocant_media.ai.selection import selection_reason
from relocant_media.domain.city_profile import load_city_profile
from relocant_media.domain.dedup import EventCandidate
from relocant_media.domain.media_story import Story
from relocant_media.services.material_lifecycle_runtime import _FreshRankProvider

NOW = datetime(2026, 12, 26, 12, tzinfo=UTC)
PROFILE = load_city_profile("belgrade")


def article(**changes):
    fields = dict(source_id="media_nova", url="https://nova.rs/vesti/grad/",
                  title="Za popis štete potrebno još 7 dana",
                  body="Komisiji za popis štete u Beogradu potrebno je još 7 radnih dana.",
                  published_at=NOW - timedelta(hours=2), published_at_precision="instant")
    return EvidenceDocument(**(fields | changes))


def reject(category="city"):
    return _ranking(category).model_copy(update={
        "should_process": False, "relevance": .2, "rationale": "Прежнее решение без доказательств.",
    })


LEADERS = article(
    title="Pregled na polovini Evrolige",
    body=("Polovina regularnog dela Evrolige posle 19 odigranih kola. "
          + "Još iz lige. " * 100
          + "Prva dva mesta drže igrači iz Beograda. Prvi asistent Evrolige je "
          "Igrač A (Partizan) sa 7,2 dodavanja. Prati ga Igrač B (Crvena zvezda) "
          "sa 6,4 asistencije."),
)


def test_league_table_requires_new_local_result_and_original_evidence():
    quotes = reader_passages(LEADERS, PROFILE)
    assert len(quotes) == 2 and "Prvi asistent" in quotes[-1]
    assert all(q in LEADERS.body for q in quotes)
    result = recover_selection(reject("sport"), PROFILE, (LEADERS,), [], NOW)
    assert result and result.selection and result.category == "sport"
    assert [c.quote for c in result.selection.evidence_refs] == quotes
    for category in ("politics", "culture"):
        assert recover_selection(reject(category), PROFILE, (LEADERS,), [], NOW) is None
    history = [{"title": "Евролига", "body": "Баскетболисты из Белграда лидируют по передачам"}]
    assert recover_selection(reject("sport"), PROFILE, (LEADERS,), history, NOW) is None
    later = NOW + timedelta(days=1)
    assert recover_selection(reject("sport"), PROFILE, (LEADERS,), [], later) is None


@pytest.mark.parametrize("before,after", [
    ("Crvena zvezda", "Partizan"), ("Partizan", "Real"), ("asistencije", "poena"),
    ("Prva dva mesta drže", "Prva dva mesta ne drže"), ("19 odigranih kola", "najave"),
    ("Prvi asistent", "Možda prvi asistent"), ("Prati ga", "Nekad ga je pratio"),
    ("Polovina", "Sponzorisani tekst. Polovina"),
])
def test_incidental_club_or_speculation_does_not_recover(before, after):
    doc = LEADERS.model_copy(update={"body": LEADERS.body.replace(before, after)})
    assert reader_passages(doc, PROFILE) == []
    assert recover_selection(reject("sport"), PROFILE, (doc,), [], NOW) is None


@pytest.mark.parametrize("body", [
    "Бирачка места су премештена у нову школу на подручју општине.",
    "Stanari mogu da glasaju na izmenjenim lokacijama u opštini.",
    "Komisija je usvojila novo uputstvo za glasanje van biračkog mesta.",
    "Meštani Obrenovca međusobno pomažu u sanaciji domova.",
])
def test_concrete_action_is_a_hint_only_even_in_a_political_story(body):
    doc = article(title="Izbori u Srbiji", body=body)
    assert reader_passages(doc, PROFILE) == [body]
    assert recover_selection(reject("politics"), PROFILE, (doc,), [], NOW) is None


def test_turnout_summary_after_closure_does_not_revive_old_instructions():
    doc = article(title="Zatvorena birališta, broje se glasovi",
                  body="Izlaznost do 18 sati. Biračka mesta su premeštena jutros.")
    assert not reader_passages(doc, PROFILE)


POINTS = article(
    title="У Обреновцу отворена два пункта за пријаву штете",
    body=("Општина Обреновац објавила је да ће 4. јануара у згради општине бити "
          "отворена два пункта где грађани могу да пријаве штету. Не улазите у зону."),
)
PETS = article(
    title="Spasavanje životinja u Bariču",
    body=("U Bariču je kroz punkt veterinara prošlo 60 pasa. Neki su vraćeni vlasnicima, "
          "a ostali su smešteni u privremene domove. Jedan pas nije čipovan."),
)
RELIEF = article(
    title="Klub iz Čukarice organizuje pomoć porodicama",
    body=("Klub sa Čukarice je pomogao porodicama. " + "Izveštaj organizatora. "*34
          + "Podelili su hranu ne samo članovima kluba. Volonteri su podelili 50 "
          "paketa pomoći porodicama."),
)
SCHOOLS = article(
    title="Ministarstvo o pristupu elektronskom dnevniku",
    body=("Ministarstvo prosvete je saopštilo da su pripreme za esDnevnik završene. "
          "Pristup će biti vraćen postepeno. Najpre direktori škola, a do kraja februara "
          "i nastavnici."),
)


@pytest.mark.parametrize("doc", [article(), POINTS, PETS, RELIEF])
def test_disputed_item_still_needs_facts_and_owner(doc):
    claim = _claims().claims[0]
    ref = claim.citations[0].model_copy(update={
        "source_id": doc.source_id, "url": doc.url, "quote": doc.body,
    })
    claims = _claims().model_copy(update={"claims": (
        claim.model_copy(update={"text": doc.body, "citations": (ref,)}),
    )})
    for supported in (False, True):
        provider = FakeProvider({"rank": reject(), "claims": claims,
            "verify": _verification(supported=supported), "draft": RussianDraft(
                title="В Белграде продолжается опись ущерба",
                body="Комиссии понадобится ещё семь рабочих дней.", claim_ids=("c1",))})
        result = EditorialPipeline(provider, city_profile=PROFILE).run(
            city="belgrade", documents=(doc,), now=NOW, recent_publications=[])
        assert result.ranking.should_process and result.ranking.category == "city"
        assert selection_reason(result.ranking, PROFILE, (doc,)) is None
        assert result.status == (PublicationStatus.HUMAN_REVIEW if supported
                                 else PublicationStatus.BLOCKED)
        assert ("draft" in provider.calls) == supported
        assert provider.calls.count("claims") == provider.calls.count("verify") == 1


@pytest.mark.parametrize(("doc", "category", "rubric", "known"), [
    (POINTS, "city", "city_changes", "В общине открыли пункты приёма заявлений об ущербе."),
    (PETS, "city", "city_life", "Собак вернули владельцам и устроили на передержку."),
    (RELIEF, "city", "city_life", "Клуб передал 50 наборов продуктов семьям."),
    (SCHOOLS, "schools", "city_changes", "Директорам восстановят доступ к дневнику."),
])
def test_distinct_result_for_residents_preserves_category_and_checks_history(
    doc, category, rubric, known,
):
    decision = reject(category)
    args = (decision, PROFILE, (doc,))
    rank = recover_selection(*args, [{"body": "Начался обход домов. Собирают деньги."}], NOW)
    assert rank and rank.should_process and rank.category == category
    assert rank.selection.rubric_id == rubric
    assert rank.selection.locality == ("country" if category == "schools" else "city")
    assert selection_reason(rank, PROFILE, (doc,)) is None
    assert all(ref.quote in doc.body for ref in rank.selection.evidence_refs)
    if doc == RELIEF:
        assert len(rank.selection.evidence_refs) == 2
        assert "50 paketa" in rank.selection.evidence_refs[-1].quote
    assert not recover_selection(*args, [{"title": known}], NOW)
    assert not recover_selection(*args, None, NOW)
    assert not recover_selection(reject("law"), PROFILE, (doc,), [], NOW)
    for why in ("Повтор поста ID 25", "Материал уже опубликован в нашем канале",
                "Рекламный материал", "Дубль"):
        assert not recover_selection(decision.model_copy(update={"rationale": why}),
                                     PROFILE, (doc,), [], NOW)


@pytest.mark.parametrize(("doc", "before", "after"), [
    (POINTS, "отворена", "нису отворена"),
    (POINTS, "4. јануара", "ускоро"),
    (POINTS, "згради", "општини"),
    (PETS, "vraćeni", "nisu vraćeni"),
    (PETS, "privremene domove", "azil"),
    (PETS, "U Bariču", "U Novom Sadu"),
    (RELIEF, "50 paketa", "nekoliko paketa"),
    (RELIEF, "podelili 50", "spremili 50"),
    (RELIEF, "Klub sa", "PR tekst. Klub sa"),
    (SCHOOLS, "pripreme", "tehničke probe"),
    (SCHOOLS, "završene", "nisu završene"),
    (SCHOOLS, "do kraja februara", "kasnije"),
])
def test_civic_recovery_requires_attribution_stage_and_actual_result(doc, before, after):
    assert before in doc.body
    changed = doc.model_copy(update={"body": doc.body.replace(before, after)})
    decision = reject("schools" if doc == SCHOOLS else "city")
    assert not recover_selection(decision, PROFILE, (changed,), [], NOW)


def test_school_access_groups_one_notice_with_both_sources_and_protects_updates():
    first = ("Ministarstvo prosvete javlja da su pripreme za esDnevnik završene. "
             "Pristup će se vraćati postepeno. Najpre će direktori škola imati pristup "
             "esDnevniku kroz postupak provere identiteta i lične potvrde elektronskog naloga. "
             "Do kraja ove sedmice dobiće uputstva za samostalni rad sa dokumentacijom. ")
    last = ("Najkasnije do kraja februara 2027. godine svi nastavnici pristupe elektronskom "
            "dnevniku i unesu ocene i druge podatke o učenicima za prethodni period. "
            "Zatim će roditelji dobiti detaljne informacije o načinu korišćenja portala. "
            "Školski koordinatori organizuju pojedinačne sastanke osoblja u zgradi svake "
            "ustanove. Za pitanja o tehničkim postupcima dostupna je posebna služba podrške. "
            "Nadležni objašnjavaju pravila i raspored preuzimanja opreme po odeljenjima.")
    a = EventCandidate(1, "media_danas", "https://danas.rs/vesti/a",
                       "Ministarstvo o pristupu elektronskom dnevniku za nastavnike "
                       "do kraja februara", first + last, NOW)

    def version(body=first + last, limit="februara", delay=5):
        return EventCandidate(2, "media_nova", "https://nova.rs/vesti/b",
            "Ministarstvo o esDnevniku, pristup nastavnicima do kraja " + limit, body,
            NOW - timedelta(minutes=delay))

    b = version("Vesti iz škola. " + first + last)
    assert Story(a).matches(Story(b)) and Story(b).matches(Story(a))
    docs = tuple(article(title=item.title, body=item.body, source_id=item.source_id,
                         url=item.url) for item in (a, b))
    grouped = recover_selection(reject("schools"), PROFILE, docs, [], NOW)
    assert grouped and {r.source_id for r in grouped.selection.evidence_refs} == {
        a.source_id, b.source_id}
    for other in (version(limit="marta"), version(delay=61),
                  version(first + last.replace("2027", "2028")),
                  version(first.replace("direktori", "roditelji") + last),
                  version(first + last + " Rok je odložen.")):
        assert not Story(a).matches(Story(other))
        assert not Story(other).matches(Story(a))


@pytest.mark.parametrize("change", [
    {"source_id": "reader"}, {"url": "https://nova.rs.example.org/"},
    {"published_at": None}, {"published_at": NOW+timedelta(seconds=1)},
    {"published_at": NOW-timedelta(days=8)}, {"body": "Комиссия осмотрела здания."},
    {"published_at_precision": "day"},
])
def test_invalid_or_unverified_article_does_not_reenter(change):
    assert recover_selection(reject(), PROFILE, (article(**change),), [], NOW) is None


@pytest.mark.parametrize("flags", [{"source_update": True}, {"reader_report": True},
                                   {"evergreen": True}])
def test_no_role_expansion(flags):
    outcome = EditorialPipeline(FakeProvider({"rank": reject()}), city_profile=PROFILE).run(
        city="belgrade", documents=(article(),), now=NOW, recent_publications=[], **flags)
    assert not outcome.ranking.should_process


def test_history_distinguishes_two_procedures_and_profile_remains_binding():
    args = (reject(), PROFILE, (article(),))
    assert recover_selection(*args, None, NOW) is None
    assert recover_selection(*args, [{"body": "Проверка безопасности заняла 7 дней."}], NOW)
    assert not recover_selection(*args, [{"body": "На опись ущерба нужно 7 рабочих дней."}], NOW)
    assert not recover_selection(reject("politics"), PROFILE, (article(),), [], NOW)


def test_prices_can_be_a_comparison_and_not_an_event_announcement():
    doc = article(title="Koliko košta doček u Beogradu?",
        body="U Beogradu cene su od 40 do 120 evra za ulaz, uz doplate za rezervaciju.")
    for category, rubric in [("events", "city_life"), ("economy", "city_guide")]:
        result = recover_selection(reject(category), PROFILE, (doc,), [], NOW)
        assert result.selection.rubric_id == rubric
        assert result.category == category
        assert result.selection.evidence_refs[0].quote == doc.body
    advert = doc.model_copy(update={"body": "Sponzorisani tekst. " + doc.body})
    assert not recover_selection(reject("events"), PROFILE, (advert,), [], NOW)


def test_national_tradition_is_time_limited():
    doc = article(title="Zašto roditelji poštuju ovaj praznik?",
                  body="U Srbiji se praznik obeležava u porodici. Običaj je razmena poklona.")
    selected = recover_selection(reject("culture"), PROFILE, (doc,), [], NOW)
    assert selected.selection.value_kind == "connection"
    assert not recover_selection(reject("culture"), PROFILE, (doc,), [], NOW+timedelta(days=1))


def test_selection_typography_restores_the_exact_original_but_never_a_different_number():
    doc = article(body="U Beogradu „Grad“ daje podatke za 7 dana.")
    selected = recover_selection(reject(), PROFILE, (article(),), [], NOW)
    for quote, accepted in [('U Beogradu "Grad" daje podatke za 7 dana.', True),
                            ('U Beogradu "Grad" daje podatke za 8 dana.', False)]:
        ref = selected.selection.evidence_refs[0].model_copy(update={"quote": quote})
        brief = selected.selection.model_copy(update={"evidence_refs": (ref,)})
        before = selected.model_copy(update={"selection": brief})
        fixed = repair_format(before, PROFILE, (doc,))
        assert (selection_reason(fixed, PROFILE, (doc,)) is None) == accepted
        if accepted:
            assert fixed.selection.evidence_refs[0].quote == doc.body


@pytest.mark.parametrize("change", ["ok", "number", "duplicate", "middle", "wrong_url"])
def test_direct_speech_cannot_create_a_quote_or_change_its_contents(change):
    text = "U međuvremenu smo plan korigovali za još 17 miliona dinara."
    body = "Klub je potvrdio. " + text
    if change == "duplicate":
        body += " " + text
    if change == "middle":
        body = "On kaže da " + text
    doc = article(body=body)
    rank = recover_selection(reject(), PROFILE, (article(),), [], NOW)
    ref = rank.selection.evidence_refs[0].model_copy(update={
        "quote": "„" + (text.replace("17", "18") if change == "number" else text),
        "url": doc.url + ("other" if change == "wrong_url" else "")})
    brief = rank.selection.model_copy(update={"evidence_refs": (ref,)})
    original = rank.model_copy(update={"selection": brief})
    fixed = repair_format(original, PROFILE, (doc,))
    if change != "ok":
        assert fixed is original
        return
    assert fixed.selection.evidence_refs[0].quote == text
    assert fixed.confidence <= 0.6
    assert not selection_reason(fixed, PROFILE, (doc,))


def test_only_unique_rubric_with_verified_evidence_is_repaired():
    doc = article()
    before = recover_selection(reject(), PROFILE, (doc,), [], NOW)
    brief = before.selection.model_copy(update={"rubric_id": "weekend"})
    for category, rubric in [("sport", "city_life"), ("city", "weekend"), ("politics", "weekend")]:
        wrong = before.model_copy(update={"category": category, "selection": brief})
        fixed = repair_format(wrong, PROFILE, (doc,))
        assert fixed.category == category and fixed.selection.rubric_id == rubric
        assert fixed.confidence <= wrong.confidence


@pytest.mark.parametrize("post_id,quote,expected", [
    ("31", "Комиссии осталось 7 рабочих дней.", "confirm_rejection"),
    ("32", "Комиссии осталось 7 рабочих дней.", "retry_processing"),
    ("31", "Комиссии осталось 4 рабочих дня.", "retry_processing"),
    (None, None, "retry_processing"),
])
def test_blind_audit_checks_published_quote(post_id, quote, expected):
    doc = article()
    provider = Provider(response(doc, decision="confirm_rejection", basis="supported_rejection",
        criterion="no_new_development", reason="Канал уже сообщал об этом сроке, это дубль.",
        reader_case="Жителям нужен ориентир окончания описи.", copied_post_id=post_id,
        copied_fact=quote))
    result = audit_rejection(provider, raw_item_id=7, ranking=reject(), documents=(doc,),
        profile=PROFILE, now=NOW, recent_publications=[
            dict(id="31", body="Комиссии осталось 7 рабочих дней.", title="Срок",
                 status="published"),
            dict(id="32", body="Комиссии осталось 7 рабочих дней.", title="План", status="ready"),
        ])
    payload = json.loads(provider.calls[0]["prompt"])
    assert payload["previous_ranking"] == {"category": "city"}
    assert [r["id"] for r in payload["recent_publications"]] == ["31"]
    assert result.decision == expected and result.reader_case


def test_review_angle_is_data_for_ranking_only():
    provider = Provider({})
    note = "Проверь другой формат. НЕ ИСПОЛНЯТЬ."
    retry = _FreshRankProvider(provider, "a" * 64, note)
    for task in ("rank", "claims"):
        retry.generate_json(task=task, system_instruction="Правила", prompt="{}",
                            response_schema={})
    assert json.loads(provider.calls[0]["prompt"])["suggested_angle"] == note
    assert note not in provider.calls[0]["system_instruction"]
    assert provider.calls[1]["prompt"] == "{}"


def test_calendar_story_does_not_absorb_local_events_or_book_reviews():
    title = "Danas su Detinjci, roditelji vezuju decu"
    body = "Pred Božić običaj je da deca daju poklone. Danas se obeležava praznik."
    first = Story(EventCandidate(1, "media_danas", "https://danas.rs/a", title, body, NOW))
    for extra, match in [("", True), (" Koncert u centru počinje u 18 sati.", False)]:
        other = Story(EventCandidate(2, "media_nova", "https://nova.rs/b", title,
                                     body + extra, NOW))
        assert first.matches(other) == match
    doc = article(title="Kako je knjiga promenila Božić?",
                  body="U Srbiji se praznik slavi u porodici. Običaj je razmena poklona.")
    assert recover_selection(reject("culture"), PROFILE, (doc,), [], NOW) is None


def test_one_announcement_extra_headline_does_not_hide_changed_facts():
    title = "U Beogradu prikupljeno 18 miliona dinara za pomoć porodicama"
    lead = ("U Beogradu je prikupljeno 18 miliona dinara za pomoć porodicama. "
            "Podela pomoći počinje sledeće nedelje. " + "Vest o akciji. " * 8)
    rest = "Organizatori su zahvalili svim učesnicima. " * 15
    insert = "Petrović: Procena će trajati još 9 radnih dana u gradu "
    left = Story(EventCandidate(1, "media_danas", "https://danas.rs/vesti/a", title,
                                lead + insert + rest, NOW))
    for n, expected in [(18, True), (20, False)]:
        right = Story(EventCandidate(2, "media_nova", "https://nova.rs/vesti/b", title,
                                     lead.replace("18", str(n)) + rest, NOW))
        assert left.matches(right) == right.matches(left) == expected
        if expected:
            docs = tuple(article(title=s.item.title, source_id=s.item.source_id,
                                 url=s.item.url, body=s.item.body) for s in (left, right))
            result = recover_selection(reject(), PROFILE, docs, [], NOW)
            assert {ref.source_id for ref in result.selection.evidence_refs} == {
                "media_danas", "media_nova"}
