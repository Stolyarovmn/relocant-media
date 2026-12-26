"""Упоминание, свидетельство и оценка команды имеют разный вес при отборе."""
import json

import pytest
from test_media_reader_value import NOW, PROFILE, article, reject
from test_rejection_review import Provider, response

from relocant_media.ai.pipeline import EditorialPipeline
from relocant_media.ai.provider import StructuredOutputError
from relocant_media.ai.reader_value import reader_passages, recover_selection
from relocant_media.ai.rejection_review import audit_rejection
from relocant_media.domain.dedup import EventCandidate
from relocant_media.domain.media_story import Story

LEAD = "Košarkaš reprezentacije Srbije govorio je u intervjuu o sezoni. "
TEAM = ("Rekonstrukcija Partizana ima smisla. Mislim da je povratak kapitena "
        "važan, a i pojačanje na centru je dobro.")
QUOTE = ("Igrao sam srpskog muzičara. Na sceni sam se ugledao na Marka Savića "
         "zbog njegovog osećaja za ritam i posebnog smisla za humor.")


def interview(**changes):
    return article(**({"title": "Kapiten o Partizanu i Evroligi",
                       "body": LEAD + "Druga tema u razgovoru. " * 150 + TEAM} | changes))


def independent(doc, quote, **changes):
    values = dict(criterion="insufficient_reader_interest", rubric_id="city_life",
                  reader_case="В интервью есть мнение о составе местной команды.",
                  reason="Высказывание вскользь о клубе без подробностей.",
                  evidence_refs=[dict(source_id=doc.source_id, url=doc.url, quote=quote)],
                  copied_post_id=None, copied_fact=None)
    provider = Provider(response(doc, "confirm_rejection", "supported_rejection",
                                 **(values | changes)))
    result = audit_rejection(provider, raw_item_id=7, ranking=reject("sport"), documents=(doc,),
                             profile=PROFILE, now=NOW)
    assert len(provider.calls) == 1
    return result, provider.calls[0]


def test_model_sees_late_passage_and_only_verbatim_citations_reach_selection():
    doc = interview()
    passages = reader_passages(doc, PROFILE)
    assert TEAM in passages[-1] and all(part in doc.body for part in passages)
    result = recover_selection(reject("sport"), PROFILE, (doc,), [], NOW)
    assert result.selection.value_kind == "understanding"
    assert [ref.quote for ref in result.selection.evidence_refs] == passages
    provider = Provider(reject("sport").model_dump())
    EditorialPipeline(provider, city_profile=PROFILE).run(
        city="belgrade", documents=(doc,), now=NOW)
    assert json.loads(provider.calls[0]["prompt"])["reader_passages"] == passages
    assert not recover_selection(reject("politics"), PROFILE, (doc,), [], NOW)
    assert not recover_selection(reject("sport"), PROFILE, (doc,),
                                 [{"title": "Капитан оценил изменения в составе"}], NOW)


@pytest.mark.parametrize("changes", [
    {"title": "Bivši igrač u drugom klubu"},
    {"body": LEAD + "Igrao sam u Partizanu pre deset godina."},
    {"body": "PR tekst " + LEAD + TEAM},
    {"body": LEAD + TEAM.replace("Partizana", "drugog tima")},
    {"body": LEAD + "PROČITAJTE JOŠ: " + "Povratak bivšeg kapitena u Partizan"},
])
def test_inconclusive_interview_is_not_promoted(changes):
    assert not recover_selection(reject("sport"), PROFILE, (interview(**changes),), [], NOW)


def test_interview_requires_first_hand_explanation_not_transfer_rumour():
    doc = interview(title="Otkrio zašto je propao transfer u Partizan", body=LEAD +
                    "Prvi put je opisao pregovore. „Nisam otišao u klub jer smo tokom pregovora "
                    "dobili drugačiji predlog od uprave.“")
    result = recover_selection(reject("sport"), PROFILE, (doc,), [], NOW)
    assert result.selection.value_kind == "connection"
    for word in ("Prvi put", "Nisam otišao", "pregovor"):
        changed = doc.model_copy(update={"body": doc.body.replace(word, "")})
        assert not recover_selection(reject("sport"), PROFILE, (changed,), [], NOW)


def test_second_opinion_requires_local_evidence_without_exposing_first_decision():
    doc = interview()
    review, call = independent(doc, LEAD.strip())
    assert review.decision == "retry_processing"
    assert review.policy_issues == ("reader_passage_not_examined",)
    assert json.loads(call["prompt"])["previous_ranking"] == {"category": "sport"}
    assert TEAM in json.loads(call["prompt"])["reader_passages"][-1]
    schema = call["response_schema"]
    assert schema["properties"]["raw_item_id"]["enum"] == [7]
    assert schema["$defs"]["SelectionCitation"]["properties"]["url"]["enum"] == [doc.url]
    assert independent(doc, TEAM)[0].decision == "confirm_rejection"
    result, _ = independent(doc, TEAM, reason="Нет прямой практической пользы для жителей.")
    assert "practical_action_not_required" in result.policy_issues


def test_review_recovers_format_only_for_single_exact_public_span():
    doc = interview(body="Rekao je „toliko  ljudi“ na tribini.")
    ref = independent(doc, 'Rekao je "toliko ljudi"')[0].evidence_refs[0]
    assert ref.quote == "Rekao je „toliko  ljudi“"
    with pytest.raises(StructuredOutputError):
        independent(doc, 'Rekao je "toliko novih ljudi"')
    with pytest.raises(StructuredOutputError):
        independent(interview(body=doc.body * 2), 'Rekao je "toliko ljudi"')


def test_two_portraits_require_same_prototype_and_actual_long_quote():
    lead = "Srpski muzičar je inspiracija za lik u filmu koji stiže u bioskope. "
    doc = article(title="Marka Savića inspirisao glumca za ulogu u filmu", body=lead + f"„{QUOTE}“")
    other = article(title="Marka Savića je inspiracija glumcu za ulogu", body=lead + "– " + QUOTE,
                    source_id="media_danas", url="https://danas.rs/film/")

    def story(key, item):
        return Story(EventCandidate(key, item.source_id, item.url, item.title, item.body, NOW))

    a, b = story(1, doc), story(2, other)
    assert a.matches(b) and b.matches(a)
    result = recover_selection(reject("culture"), PROFILE, (doc, other), [], NOW)
    assert {ref.url for ref in result.selection.evidence_refs} == {doc.url, other.url}
    for body in (other.body.replace("ritam", "muziku"), "Ispravka teksta. " + other.body):
        assert not a.matches(story(2, other.model_copy(update={"body": body})))


@pytest.mark.parametrize("category,title,body,required", [
    ("economy", "Prosečna plata u maju",
     "Republički zavod za statistiku je izneo podatke za maj 2026. Prosečna neto plata iznosi "
     "110.000 dinara. Medijalna neto plata je 90.000 dinara, toliko prima do 50 odsto zaposlenih.",
     "Medijalna"),
    ("jobs", "Produženi ugovori zaposlenih",
     "Komisija Vlade Srbije donela je odluku o saglasnosti za nastavak radnog angažovanja "
     "u javnom sektoru. Ugovori koji ističu 31. decembra 2026. obuhvaćeni su odlukom.",
     "31. decembra 2026."),
    ("city", "U Srbiji pronađen mozaik",
     "Na arheološkom lokalitetu pronađeni su predmeti iz rimskog doba, stari oko 1800 godina.",
     "pronađeni"),
])
def test_national_result_requires_primary_details_and_review(category, title, body, required):
    doc = article(title=title, body=body)
    ranking = reject(category)
    result = recover_selection(ranking, PROFILE, (doc,), [], NOW)
    assert result.category == category and result.confidence <= .6
    assert result.selection.locality == "country"
    incomplete = doc.model_copy(update={"body": body.replace(required, "")})
    assert not recover_selection(ranking, PROFILE, (incomplete,), [], NOW)
    assert not recover_selection(reject("law"), PROFILE, (doc,), [], NOW)
