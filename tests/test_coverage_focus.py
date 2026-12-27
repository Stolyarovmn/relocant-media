"""После исправления сохраняется тема, а любое одобрение выдаёт проверяющий."""
import json

import pytest
from facts_check_helpers import facts_check_for
from test_independent_reviews import Provider, documents, media_package
from test_media_reader_value import PROFILE
from test_review_repair import reviews
from test_selection_quality import brief

from relocant_media.ai.independent_reviews import reviewed_package
from relocant_media.ai.review_repair import review_with_repairs
from relocant_media.domain.editorial_products import EditorialPresentation


def with_tag(tag):
    p = media_package()
    layout = EditorialPresentation(version=6, profile_sha256=PROFILE.sha256,
        rubric_id="city_changes", rubric_name="Транспорт", illustration={})
    draft = p.outcome.draft.model_copy(update={"body": p.outcome.draft.body + "\n\n" + tag})
    return p.model_copy(update={"presentation": layout,
        "outcome": p.outcome.model_copy(update={"draft": draft})})


@pytest.mark.parametrize("tag,verdict,recheck", [
    ("#Транспорт", "approve", True), ("#Спорт", "approve", False),
    ("#Транспорт завтра", "approve", False), ("#Транспорт", "hold", False),
    ("Новая дата\n\n#Транспорт", "approve", False),
])
def test_only_exact_tag_allows_rechecking_inconsistent_approval(tag, verdict, recheck):
    p = with_tag(tag)
    provider = Provider()
    facts, utility = provider.responses
    check = facts_check_for(p.model_dump(mode="json"))
    check["segments"][1]["text"] = check["segments"][1]["text"][:-len(tag)]
    check["segments"].append(dict(field="body", text=tag, assessment="unsupported",
                                  claim_ids=[], citations=[]))
    first = dict(facts, verdict=verdict, facts_check=check)
    provider.responses = [first] + ([facts] if recheck else []) + [utility]
    result = reviewed_package(p, provider, lambda: documents(p))
    assert result.outcome == p.outcome
    assert result.reviews[0].verdict == ("approve" if recheck else "hold")
    assert len(provider.calls) == 2 + int(recheck)
    if recheck:
        assert "Последняя строка #Транспорт" in provider.calls[0]["system_instruction"]
        assert "coverage_correction" in json.loads(provider.calls[1]["prompt"])
        assert result.reviews[0].facts_check.segments[-1].text == p.outcome.draft.body
        again = Provider()
        again.responses = [first, first, utility]
        repeated = reviewed_package(p, again, lambda: documents(p))
        assert repeated.reviews[0].verdict == "hold" and len(again.calls) == 3


@pytest.mark.parametrize("verdict", ["approve", "hold"])
def test_supported_detached_footer_needs_fresh_approval(verdict):
    p = with_tag("#Транспорт")
    provider = Provider()
    facts, utility = provider.responses
    check = facts_check_for(p.model_dump(mode="json"))
    check["segments"][1]["text"] = check["segments"][1]["text"].removesuffix("#Транспорт")
    check["segments"].append(dict(field="body", text="#Транспорт", assessment="supported",
                                  claim_ids=[], citations=[]))
    first = dict(facts, verdict=verdict, facts_check=check)
    provider.responses = [first] + ([first] if verdict == "approve" else []) + [utility]
    result = reviewed_package(p, provider, lambda: documents(p))
    assert result.reviews[0].verdict == "hold" and result.outcome == p.outcome
    if verdict == "approve":
        assert "отдельным фрагментом" in provider.calls[1]["system_instruction"]
    else:
        assert len(provider.calls) == 2


def sports():
    p = media_package()
    main = "Partizan je posle devetnaestog kola ostao u zoni plej-ina Evrolige."
    side = "Sledeći derbi zakazan je za jedanaesti februar."
    changes = {"title": "Poredak posle 19. kola", "body": main + " " + side}
    doc = p.event.documents[0].model_copy(update=changes)
    source = p.evidence.model_copy(update=changes)
    selection = brief(PROFILE, source).model_copy(update={"rubric_id": "city_life",
        "evidence_refs": (brief(PROFILE, source).evidence_refs[0].model_copy(
            update={"quote": main}),)})
    first = p.outcome.claims.claims[0]
    claims = tuple(first.model_copy(update={"claim_id": key, "text": text, "citations": (
        first.citations[0].model_copy(update={"quote": text}),)})
        for key, text in (("c1", main), ("c2", side)))
    verification = p.outcome.verification
    draft = p.outcome.draft.model_copy(update={"title": "Положение белградского клуба",
        "body": "«Партизан» остался в зоне плей-ин. Следующий матч впереди.",
        "claim_ids": ("c1", "c2")})
    outcome = p.outcome.model_copy(update={
        "ranking": p.outcome.ranking.model_copy(
            update={"category": "sport", "selection": selection}),
        "draft": draft, "claims": p.outcome.claims.model_copy(update={"claims": claims}),
        "verification": verification.model_copy(update={"claims": (
            verification.claims[0], verification.claims[0].model_copy(update={"claim_id": "c2"}),
        )}),
    })
    return p.model_copy(update={"outcome": outcome, "evidence": source,
        "event": p.event.model_copy(update={"documents": (doc,)})})


def test_disputed_detail_repeated_once_is_rewritten_without_losing_the_main_story():
    p = sports()
    provider = Provider()
    facts, utility = reviews(hold=True)
    check = facts_check_for(p.model_dump(mode="json"))
    body = check["segments"][1]
    body["text"], side = body["text"].split(". ")
    body["text"] += ". "
    check["segments"].append(dict(field="body", text=side, assessment="unsupported",
                                  claim_ids=["c2"], citations=[]))
    facts.update(facts_check=check)
    main = dict(title="«Партизан» остался в зоне плей-ин",
                body="После 19-го тура «Партизан» остался в зоне плей-ин.", claim_ids=["c1"])
    provider.responses = [facts, utility, p.outcome.draft.model_dump(mode="json"), main, *reviews()]
    result = review_with_repairs(p, provider, lambda: documents(p))
    assert [c["task"] for c in provider.calls] == [
        "independent_facts", "independent_utility", "repair_draft", "repair_draft",
        "independent_facts", "independent_utility"]
    payload = json.loads(provider.calls[3]["prompt"])
    assert payload["disputed_parts"] == [{"field": "body", "text": side, "claim_ids": ["c2"]}]
    assert payload["review_comments"][-1]["reason"] == "disputed_text_repeated"
    assert result.outcome.draft.claim_ids == ("c1",)
    assert all(r.verdict == "approve" for r in result.reviews)


def test_running_event_name_is_translated_before_both_reviews():
    from relocant_media.domain.draft_language import draft_language_reason

    p = sports()
    draft = p.outcome.draft.model_copy(update={"title": "В Белграде завершили новогоднюю трку"})
    p = p.model_copy(update={"outcome": p.outcome.model_copy(update={"draft": draft})})
    assert draft_language_reason(draft.title, draft.body)
    provider = Provider()
    corrected = {**draft.model_dump(mode="json"), "title": "В Белграде прошёл новогодний забег"}
    provider.responses = [corrected, *reviews()]
    result = review_with_repairs(p, provider, lambda: documents(p))
    assert [c["task"] for c in provider.calls] == [
        "repair_draft", "independent_facts", "independent_utility"]
    assert result.outcome.draft.title.endswith(corrected["title"])


@pytest.mark.parametrize("limit", [1, 2])
def test_repair_cannot_replace_round_analysis_with_derby_announcement(limit):
    p = sports()
    provider = Provider()
    side = dict(title="Дерби пройдёт в феврале", body="Матч назначен на 11 февраля.",
                claim_ids=["c2"])
    main = dict(title="«Партизан» остался в зоне плей-ин",
                body="После 19-го тура «Партизан» остался в зоне плей-ин.", claim_ids=["c1"])
    provider.responses = [*reviews(hold=True), side, main, *reviews()]
    result = review_with_repairs(p, provider, lambda: documents(p), max_repairs=limit)
    fixes = [json.loads(c["prompt"]) for c in provider.calls if c["task"] == "repair_draft"]
    assert len(fixes) == limit and fixes[0]["central_claim_ids"] == ["c1"]
    assert "Црвена звезда" in provider.calls[0]["system_instruction"]
    if limit == 1:
        assert result.outcome == p.outcome and result.reviews[0].verdict == "hold"
    else:
        assert fixes[1]["review_comments"][-1]["reason"] == "central_claim_missing"
        assert result.outcome.draft.claim_ids == ("c1",)
        assert all(v.verdict == "approve" for v in result.reviews)
        assert [c["task"] for c in provider.calls][-2:] == [
            "independent_facts", "independent_utility"]
        assert all(json.loads(c["prompt"])["package"]["outcome"]["draft"]["claim_ids"] == ["c1"]
                   for c in provider.calls[-2:])
