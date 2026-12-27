"""Локальная польза в данных, гастролях и ответах клуба вдали от заголовка."""
import json
from datetime import timedelta

import pytest
from test_editorial_pipeline import FakeProvider, _claims, _verification
from test_media_reader_value import NOW, PROFILE, article, reject
from test_rejection_review import Provider, response

from relocant_media.ai.models import PublicationStatus, RussianDraft
from relocant_media.ai.pipeline import EditorialPipeline
from relocant_media.ai.reader_value import club_statement, recover_selection, repair_club_quotes
from relocant_media.ai.rejection_review import audit_rejection
from relocant_media.ai.selection import selection_reason

PAY = article(
    title="Платни јаз између престонице и југа — где су највеће плате?",
    body=("Просечна новембарска нето плата у Србији износи 110.000 динара. "
          "Према подацима Републичког завода за статистику, највиши просек је остварен "
          "у београдској општини Нови Београд – 170.000 динара."),
)
TOUR = article(
    title="Gostovanje u inostranstvu: teatar je izveo predstavu u pet gradova",
    body=("Teatar iz Beograda vratio se sa turneje tokom koje je u pet nemačkih gradova "
          "izveo predstavu. Turneju je organizovao savez srpskih udruženja."),
)
ROSTER = article(
    source_id="basketball_partizan", url="https://www.partizan.basketball/vesti/intervju",
    title="Predsednik KK Partizan o završetku sezone",
    body=("Predsednik KK Partizan razgovarao je za klupski sajt. "
          "Da li se očekuje još neki transfer? Marko Marković i Milan Ilić ostaju u klubu!"),
)


@pytest.mark.parametrize(("doc", "category", "known"), [
    (PAY, "economy", "Средняя зарплата в районах Белграда"),
    (TOUR, "culture", "Завершились гастроли театра в Германии"),
    (ROSTER, "sport", "Партизан подтвердил, что оба игрока остаются в клубе"),
])
def test_only_review_new_supported_local_outcomes(doc, category, known):
    decision = reject(category)
    result = recover_selection(decision, PROFILE, (doc,), [], NOW)
    assert result and result.should_process and result.category == category
    assert not selection_reason(result, PROFILE, (doc,))
    assert result.selection.locality == "city" and result.confidence <= 0.6
    assert all(ref.quote in doc.body for ref in result.selection.evidence_refs)
    assert not recover_selection(decision, PROFILE, (doc,), [{"title": known}], NOW)
    assert not recover_selection(decision, PROFILE, (doc,), None, NOW)
    assert not recover_selection(decision, PROFILE, (doc,), [], NOW+timedelta(days=1))
    assert not recover_selection(reject("politics"), PROFILE, (doc,), [], NOW)
    for why in ("Скрытая реклама", "Дубликат поста №22", "Факты противоречат источнику"):
        assert not recover_selection(decision.model_copy(update={"rationale": why}),
                                     PROFILE, (doc,), [], NOW)
    claim = _claims().claims[0]
    ref = claim.citations[0].model_copy(update={
        "source_id": doc.source_id, "url": doc.url, "quote": doc.body,
    })
    claims = _claims().model_copy(update={"claims": (
        claim.model_copy(update={"text": doc.body, "citations": (ref,)}),
    )})
    for supported in (False, True):
        provider = FakeProvider({"rank": decision, "claims": claims,
            "verify": _verification(supported=supported), "draft": RussianDraft(
                title="Новость из Белграда", body="Уточнили данные.", claim_ids=("c1",))})
        outcome = EditorialPipeline(provider, city_profile=PROFILE).run(
            city="belgrade", documents=(doc,), now=NOW, recent_publications=[])
        assert outcome.status == (PublicationStatus.HUMAN_REVIEW if supported
                                  else PublicationStatus.BLOCKED)
        assert ("draft" in provider.calls) == supported


@pytest.mark.parametrize(("before", "after"), [
    ("Републичког завода за статистику", "портала"),
    ("новембарска", ""), ("нето", "бруто"), ("170.000 динара", "17 одсто"),
    ("београдској", "нишкој"), ("највиши просек", "највећи трошак"),
    ("највиши просек", "у мају највиши просек"),
    ("110.000 динара", "100 евра"), ("Просечна", "Прогноза: просечна"),
])
def test_require_comparable_wages_in_same_period(before, after):
    doc = PAY.model_copy(update={"body": PAY.body.replace(before, after)})
    assert not recover_selection(reject("economy"), PROFILE, (doc,), [], NOW)


@pytest.mark.parametrize(("before", "after"), [
    ("iz Beograda", "iz Rima"), ("vratio se", "se vraća"),
    ("izveo predstavu", "najavio predstavu"), ("srpskih udruženja", "agencija"),
])
def test_no_recovery_for_unconfirmed_tour(before, after):
    doc = TOUR.model_copy(update={"body": TOUR.body.replace(before, after)})
    assert not recover_selection(reject("culture"), PROFILE, (doc,), [], NOW)


def test_the_same_verbatim_late_answer_reaches_both_ranking_and_audit():
    doc = ROSTER.model_copy(update={"body": ROSTER.body.replace(
        "Da li", "Finansiranje kluba. " * 350 + "Da li")})
    quotes = club_statement(doc, PROFILE)
    assert len(quotes) == 2 and "Marko Marković" in quotes[-1]
    assert all(text in doc.body for text in quotes)
    provider = Provider(reject("sport").model_dump())
    EditorialPipeline(provider, city_profile=PROFILE).run(
        city="belgrade", documents=(doc,), now=NOW)
    assert json.loads(provider.calls[0]["prompt"])["reader_passages"] == quotes
    audit = Provider(response(
        doc, rubric_id="city_life", reason="В ответе руководитель называет игроков.",
        evidence_refs=[dict(source_id=doc.source_id, url=doc.url, quote=quotes[-1])]))
    audit_rejection(audit, raw_item_id=7, ranking=reject("sport"), documents=(doc,),
                    profile=PROFILE, now=NOW)
    assert json.loads(audit.calls[0]["prompt"])["reader_passages"] == quotes


@pytest.mark.parametrize("change", [
    {"source_id": "basketball_virtus_belgrade"},
    {"url": "https://www.partizan.basketball.invalid/vesti/intervju"},
    {"url": "https://www.partizan.basketball/vesti/intervju?x=1"},
    {"title": "Navijači o sastavu"}, {"body": ROSTER.body.replace("ostaju", "ne ostaju")},
    {"body": ROSTER.body.replace("ostaju", "možda ostaju")},
    {"body": ROSTER.body.replace("!", "?")},
    {"body": ROSTER.body.replace("transfer", "sponzor")},
])
def test_roster_confirmation_requires_a_named_answer_from_the_right_club(change):
    doc = ROSTER.model_copy(update=change)
    assert not club_statement(doc, PROFILE)
    assert not recover_selection(reject("sport"), PROFILE, (doc,), [], NOW)
    assert not recover_selection(reject("sport"), PROFILE, (doc, ROSTER), [], NOW)


@pytest.mark.parametrize(("category", "rubric", "allowed"), [
    ("sport", "city_life", True), ("economy", "city_changes", True),
    ("events", "weekend", True), ("politics", "city_changes", False),
    ("economy", "city_life", False),
])
def test_repairing_club_markup_preserves_category_and_checks_rubric(category, rubric, allowed):
    sentences = (
        "Prihod je 12.345 evra.", "Troškovi su 9.300 evra.",
        "Prodato je 1.500 ulaznica.", "Sledeći meč je 12. januara.",
    )
    doc = ROSTER.model_copy(update={"body": " ".join(sentences).replace(".", r"\.")})
    rank = recover_selection(reject("sport"), PROFILE, (ROSTER,), [], NOW)
    refs = tuple(rank.selection.evidence_refs[0].model_copy(update={"quote": q})
                 for q in sentences)
    brief = rank.selection.model_copy(update={"rubric_id": rubric, "evidence_refs": refs})
    old = rank.model_copy(update={"selection": brief, "category": category, "confidence": 0.91})
    fixed = repair_club_quotes(old, PROFILE, (doc,))
    if not allowed:
        assert fixed is old
        return
    assert fixed.category == category and fixed.selection.rubric_id == rubric
    assert fixed.confidence == 0.6 and selection_reason(fixed, PROFILE, (doc,)) is None
    assert [r.quote for r in fixed.selection.evidence_refs] == [
        q.replace(".", r"\.") for q in sentences]
    assert repair_club_quotes(old, PROFILE, (doc, ROSTER)) is old
    altered = doc.model_copy(update={"body": doc.body.replace("345", "350")})
    assert repair_club_quotes(old, PROFILE, (altered,)) is old


@pytest.mark.parametrize("case", ["valid", "number", "punctuation", "foreign", "wrong_id",
                                  "other_url", "duplicate", "unchanged", "long", "different_word"])
def test_club_escaping_is_restored_only_for_verbatim_unique_evidence(case):
    first = "Domaće utakmice privlače publiku."
    second = "Prosečna poseta je 12.345 po meču."
    if case == "long":
        second = "A." * 370
    raw = (first + " " + second).replace(".", r"\.")
    if case == "duplicate":
        raw += raw
    if case == "unchanged":
        raw = first + " " + second
    doc = ROSTER.model_copy(update={"body": raw})
    if case == "foreign":
        doc = doc.model_copy(update={"url": "https://example.com/vesti/intervju"})
    rank = recover_selection(reject("sport"), PROFILE, (ROSTER,), [], NOW)
    ref = rank.selection.evidence_refs[0].model_copy(update={"url": doc.url})
    second = {"number": second.replace("345", "355"),
              "punctuation": second.replace(".", ","),
              "different_word": second.replace("meču", "danu")}.get(case, second)
    refs = (ref.model_copy(update={"quote": first}), ref.model_copy(update={
        "quote": second, "source_id": "media_nova" if case == "wrong_id" else ref.source_id,
        "url": ref.url + "-other" if case == "other_url" else ref.url}))
    previous = rank.model_copy(update={"confidence": 0.99, "selection": rank.selection.model_copy(
        update={"evidence_refs": refs})})
    fixed = repair_club_quotes(previous, PROFILE, (doc,))
    if case != "valid":
        assert fixed is previous
        return
    assert fixed.confidence == 0.6 and not selection_reason(fixed, PROFILE, (doc,))
    assert [r.quote for r in fixed.selection.evidence_refs] == [
        s.replace(".", r"\.") for s in (first, second)]
    assert selection_reason(previous, PROFILE, (doc,)) == "selection_ungrounded_evidence"
    claim = _claims().claims[0]
    proof = claim.citations[0].model_copy(update={
        "source_id": doc.source_id, "url": doc.url, "quote": raw})
    claims = _claims().model_copy(update={"claims": (
        claim.model_copy(update={"text": raw, "citations": (proof,)}),)})
    provider = FakeProvider({"rank": previous, "claims": claims,
                             "verify": _verification(supported=False)})
    outcome = EditorialPipeline(provider, city_profile=PROFILE).run(
        city="belgrade", documents=(doc,), now=NOW, recent_publications=[])
    assert outcome.status == PublicationStatus.BLOCKED
    assert provider.calls == ["rank", "claims", "verify"]
