import json
from datetime import datetime, timedelta

import pytest
from facts_check_helpers import facts_check_for
from pydantic import ValidationError
from test_bgsaobracaj_notices import PUBLISHED, SCHEDULE, ZONE
from test_editorial_package import NOW, event_payload, parse

from relocant_media.ai.draft_coverage import DraftFactsCheck
from relocant_media.ai.independent_reviews import reviewed_package
from relocant_media.ai.models import EvidenceDocument
from relocant_media.ai.package import context_sha256
from relocant_media.ai.provider import StructuredOutputError
from relocant_media.ops.material_errors import material_failure


class Provider:
    def __init__(self):
        self.calls = []
        self.responses = [
            {"verdict": "approve", "score": 90, "flags": [], "reason": "Подтверждено"},
            {"verdict": "approve", "score": 99, "flags": [], "reason": "Полезно",
             "rubric": {"local_relevance": 4, "practical_value": 3,
                        "timeliness": 3, "clarity": 4}},
        ]

    def generate_json(self, **kwargs):
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        if (kwargs["task"] == "independent_facts" and isinstance(response, dict)
                and "facts_check" not in response):
            response = {**response,
                        "facts_check": facts_check_for(json.loads(kwargs["prompt"])["package"])}
        return response if isinstance(response, str) else json.dumps(response)


def package():
    payload = event_payload()
    for review in payload["reviews"]:
        review["verdict"] = "hold"
    return parse(payload)


def documents(value):
    return tuple(EvidenceDocument.model_validate(
        d.model_dump(include=set(EvidenceDocument.model_fields))) for d in value.event.documents)


def media_package():
    payload = package().model_dump(mode="json")
    article = {"source_id": "media_rts", "url": "https://www.rts.rs/vesti/test.html"}
    payload["source_id"] = article["source_id"]
    payload["evidence"].update(article)
    payload["event"]["documents"][0].update(article, ownership="media")
    payload["outcome"]["claims"]["claims"][0]["citations"][0].update(article)
    for review in payload["reviews"]:
        review["source_id"] = article["source_id"]
    return parse(payload)


@pytest.mark.parametrize("kind", ["media", "official", "update", "no_match", "repeat"])
def test_only_public_media_utility_review_compares_similar_published_texts(kind):
    from relocant_media.ai.review_repair import review_with_repairs

    original = package() if kind == "official" else media_package()
    title = "На Звездаре временно отключат воду в нескольких кварталах"
    earlier = "Часть Звездары останется без воды из-за ремонта магистральной трубы на улице Мира."
    body = earlier + (" Подачу уже восстановили." if kind == "update" else "")
    draft = original.outcome.draft.model_copy(
        update={"title": "[тестовый запуск] " + title, "body": body},
    )
    original = original.model_copy(update={
        "outcome": original.outcome.model_copy(update={"draft": draft}),
    })
    provider = Provider()
    if kind == "repeat":
        provider.responses[1]["rubric"]["practical_value"] = 0
    history = ((NOW.isoformat(), "В другом городе" if kind == "no_match" else title, earlier),)
    result = review_with_repairs(
        original, provider, lambda: documents(original), published_history=history,
    )
    facts, utility = provider.calls
    assert "published_comparisons" not in json.loads(facts["prompt"])
    prompt = json.loads(utility["prompt"])
    if kind in ("official", "no_match"):
        assert "published_comparisons" not in prompt
    else:
        assert prompt["published_comparisons"] == [
            {"published_at": NOW.isoformat(), "title": title, "body": earlier}]
    assert result.reviews[1].verdict == ("hold" if kind == "repeat" else "approve")
    assert result.outcome.draft == draft


@pytest.mark.parametrize("category", ["economy", "utilities", "schools"])
def test_media_review_separates_language_from_financial_and_legal_risk(category):
    original = media_package()
    ranking = original.outcome.ranking.model_copy(update={"category": category})
    value = original.model_copy(update={
        "outcome": original.outcome.model_copy(update={"ranking": ranking})})
    provider = Provider()
    reviewed_package(value, provider, lambda: documents(value))
    facts, utility = (c["system_instruction"] for c in provider.calls)
    for prompt in (facts, utility):
        assert "русский рубричный хештег" in prompt and "source_local_dates" in prompt
    assert "Правовые условия получения выплат" in facts
    assert "Правовые условия получения выплат" not in utility


def wrong_quote(original, facts):
    check = facts_check_for(original.model_dump(mode="json"))
    check["segments"][0]["citations"][0]["quote"] = "Не из статьи"
    return {**facts, "facts_check": check}


def referenced_facts(original, facts):
    check = facts_check_for(original.model_dump(mode="json"))
    del check["policy_version"]
    for segment in check["segments"]:
        assert len(segment.pop("citations")) == 1
        segment["quote_ids"] = ["Q1"]
    return {**facts, "facts_check": check}


@pytest.mark.parametrize("source", [package, media_package])
@pytest.mark.parametrize("verdict", ["approve", "hold"])
def test_facts_version_bound_to_request_but_still_required_in_storage(source, verdict):
    original = source()
    provider = Provider()
    expected = facts_check_for(original.model_dump(mode="json"))
    check = expected.copy()
    del check["policy_version"]
    provider.responses[0].update(facts_check=check, verdict=verdict)
    result = reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert len(provider.calls) == 2
    request = provider.calls[0]
    contract = request["response_schema"]["$defs"]["_RequestedFactsCheck"]
    assert "policy_version" not in contract["properties"]
    assert "policy_version" not in contract["required"]
    assert "Не включай policy_version" in request["system_instruction"]
    assert "policy_version" in DraftFactsCheck.model_json_schema()["required"]
    with pytest.raises(ValidationError):
        DraftFactsCheck.model_validate_json(json.dumps(check))
    assert result.reviews[0].verdict == verdict
    assert result.reviews[0].facts_check.model_dump(mode="json") == expected
    assert context_sha256(result) == context_sha256(original)


@pytest.mark.parametrize("version", ["other", "", None, 1])
def test_explicit_invalid_review_version_is_never_replaced(version):
    original = package()
    provider = Provider()
    bad = dict(facts_check_for(event_payload()), policy_version=version)
    provider.responses = [{**provider.responses[0], "facts_check": bad}] * 2
    with pytest.raises(StructuredOutputError) as raised:
        reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert raised.value.stage == "independent_facts" and len(provider.calls) == 2


def owner_media_package():
    original = media_package()
    return original.model_copy(update={
        "outcome": original.outcome.model_copy(update={"reason": "owner_review_candidate"}),
    })


@pytest.mark.parametrize("verdict", ["approve", "hold", "reject"])
def test_owner_preparation_expands_only_chosen_quotes_before_coverage(verdict):
    original = owner_media_package()
    provider = Provider()
    facts = referenced_facts(original, provider.responses[0])
    facts.update(verdict=verdict, score=90 if verdict == "approve" else 20)
    provider.responses[0] = facts
    result = reviewed_package(original, provider, lambda: documents(original), now=NOW)
    first, utility = provider.calls
    assert json.loads(first["prompt"])["quote_catalog"] == {"Q1": original.evidence.body}
    assert "quote_catalog" not in utility["prompt"]
    assert result.reviews[0].verdict == verdict
    assert result.reviews[0].facts_check.model_dump(mode="json") == facts_check_for(
        original.model_dump(mode="json"))
    assert context_sha256(result) == context_sha256(original)


def test_owner_official_source_stays_on_full_coverage():
    original = package()
    original = original.model_copy(update={
        "outcome": original.outcome.model_copy(update={"reason": "owner_review_candidate"}),
    })
    provider = Provider()
    reviewed_package(original, provider, lambda: documents(original), now=NOW)
    facts, utility = provider.calls
    assert "CoverageCitation" in facts["response_schema"]["$defs"]
    assert all("quote_catalog" not in request["prompt"] for request in (facts, utility))


def test_owner_coverage_correction_checks_against_full_citations():
    original = owner_media_package()
    provider = Provider()
    bad = referenced_facts(original, provider.responses[0])
    bad["facts_check"]["segments"][0]["claim_ids"] = ["not_verified"]
    provider.responses.insert(0, bad)
    result = reviewed_package(original, provider, lambda: documents(original), now=NOW)
    first, retry, utility = provider.calls
    assert "quote_catalog" in first["prompt"]
    assert "quote_catalog" not in retry["prompt"]
    assert "coverage_correction" in retry["prompt"]
    assert "CoverageCitation" in retry["response_schema"]["$defs"]
    assert result.reviews[0].facts_check.model_dump(mode="json") == facts_check_for(
        original.model_dump(mode="json"))


@pytest.mark.parametrize("fixed", [True, False])
def test_retry_points_to_exact_draft_without_replaying_the_previous_answer(fixed):
    original = media_package()
    draft = original.outcome.draft.model_copy(update={
        "title": "🎭 Премьера 15 мая", "body": "Показ начнётся в 18:00.\n\nВход свободный.",
    })
    original = original.model_copy(update={
        "outcome": original.outcome.model_copy(update={"draft": draft}),
    })
    provider = Provider()
    facts, utility = provider.responses
    check = facts_check_for(original.model_dump(mode="json"))
    title, body = check["segments"]
    title["text"] = "🎭 Премьера 19 мая. Чужое дополнение"
    first, second = draft.body.split("\n\n")
    check["segments"] = [title, dict(body, text=first), dict(body, text=second)]
    bad = dict(facts, facts_check=check)
    provider.responses = [bad, facts if fixed else bad, utility]
    result = reviewed_package(original, provider, lambda: documents(original), now=NOW)
    initial, retry, value = provider.calls
    assert "draft_mismatches" not in initial["prompt"] + value["prompt"]
    assert "Чужое дополнение" not in retry["prompt"]
    data = json.loads(retry["prompt"])
    assert data["package"] == json.loads(initial["prompt"])["package"]
    differences = data["coverage_correction"]["draft_mismatches"]
    assert differences["title"]["offset"] == draft.title.index("5")
    assert differences["title"]["from_offset"] == "5 мая"
    assert differences["body"] == {
        "offset": len(first), "before": first, "from_offset": "\n\n" + second,
        "expected_length": len(draft.body), "received_length": len(draft.body) - 2,
    }
    assert "draft_mismatches" in retry["system_instruction"]
    assert result.outcome.draft == draft
    assert result.reviews[0].verdict == ("approve" if fixed else "hold")
    if not fixed:
        assert result.reviews[0].flags == ("draft_coverage_incomplete",)


def test_bad_owner_reference_requires_fresh_full_answer_and_has_one_retry():
    original = owner_media_package()
    provider = Provider()
    bad = referenced_facts(original, provider.responses[0])
    bad["facts_check"]["segments"][0]["quote_ids"] = ["PRIVATE"]
    provider.responses.insert(0, bad)
    audit = []
    result = reviewed_package(original, provider, lambda: documents(original), now=NOW,
                              audit=audit.append)
    first, retry, utility = provider.calls
    assert "quote_catalog" in first["prompt"] and "quote_catalog" not in retry["prompt"]
    assert "PRIVATE" not in retry["prompt"]
    assert "CoverageCitation" in retry["response_schema"]["$defs"]
    assert [r["role"] for r in audit] == ["facts_format_retry", "facts", "utility"]
    assert utility["task"] == "independent_utility"
    assert result.reviews[0].facts_check.model_dump(mode="json") == facts_check_for(
        original.model_dump(mode="json"))
    provider = Provider()
    provider.responses = [bad, bad]
    with pytest.raises(StructuredOutputError):
        reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert len(provider.calls) == 2


def test_owner_references_fail_coverage_on_missing_evidence():
    original = owner_media_package()
    provider = Provider()
    bad = referenced_facts(original, provider.responses[0])
    bad["facts_check"]["segments"][0]["quote_ids"] = []
    bad["facts_check"]["segments"][0]["assessment"] = "unsupported"
    provider.responses[0] = bad
    result = reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert result.reviews[0].verdict == "hold"
    assert "draft_coverage_unsupported" in result.reviews[0].flags


def test_media_retry_restores_only_references_chosen_by_independent_reviewer():
    original = media_package()
    provider = Provider()
    facts, utility = provider.responses
    invalid = referenced_facts(original, facts)
    invalid["facts_check"]["publication_scope"] = "PRIVATE"
    provider.responses = [invalid, referenced_facts(original, facts), utility]
    result = reviewed_package(original, provider, lambda: documents(original), now=NOW)
    first, retry, last = provider.calls
    assert [c["task"] for c in (first, retry, last)] == [
        "independent_facts", "independent_facts", "independent_utility"]
    normal = first["response_schema"]["$defs"]["_RequestedFactsCheck"]["properties"]
    assert "policy_version" not in normal
    assert "linked_update_check" not in normal
    assert "скопируй целиком" in first["system_instruction"]
    assert "скопируй целиком" not in retry["system_instruction"]
    assert "quote_ids" in retry["system_instruction"]
    schema = retry["response_schema"]["$defs"]["_ReferenceSegment"]["properties"]
    assert "citations" not in schema and schema["quote_ids"]["items"]["enum"] == ["Q1"]
    payload = json.loads(retry["prompt"])
    assert payload.pop("quote_catalog") == {"Q1": original.evidence.body}
    correction = payload.pop("response_format_correction")
    assert {"path": "facts_check.publication_scope", "code": "literal_error"} in (
        correction["problems"])
    assert payload == json.loads(first["prompt"])
    assert "PRIVATE" not in retry["prompt"] and "quote_catalog" not in last["prompt"]
    assert result.reviews[0].facts_check.model_dump(mode="json") == facts_check_for(
        original.model_dump(mode="json"))
    assert context_sha256(result) == context_sha256(original)


@pytest.mark.parametrize("bad", [["Q0"], ["Q2"], [True], ["Q1", "Q1"], "Q1", None])
def test_media_retry_never_guesses_a_quote(bad):
    original = media_package()
    provider = Provider()
    retry = referenced_facts(original, provider.responses[0])
    retry["facts_check"]["segments"][0]["quote_ids"] = bad
    provider.responses = ["{}", retry]
    with pytest.raises(StructuredOutputError) as raised:
        reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert raised.value.stage == "independent_facts" and len(provider.calls) == 2


@pytest.mark.parametrize("change", ["extra", "omitted", "verdict", "held", "unsupported", "full"])
def test_short_review_cannot_skip_checks_or_reverse_an_editorial_decision(change):
    original = media_package()
    provider = Provider()
    retry = referenced_facts(original, provider.responses[0])
    part = retry["facts_check"]["segments"][0]
    if change == "extra":
        part["citations"] = []
    elif change == "omitted":
        del part["claim_ids"]
    elif change == "verdict":
        retry["verdict"] = "одобрено"
    elif change == "full":
        retry = wrong_quote(original, provider.responses[0])
    elif change == "held":
        retry.update(verdict="hold", flags=["risk"], score=18)
    else:
        part.update(assessment="unsupported", quote_ids=[])
    provider.responses[:1] = ["{}", retry]
    if change in ("extra", "omitted", "verdict", "full"):
        with pytest.raises(StructuredOutputError):
            reviewed_package(original, provider, lambda: documents(original), now=NOW)
        assert len(provider.calls) == 2
    else:
        result = reviewed_package(original, provider, lambda: documents(original), now=NOW)
        assert result.reviews[0].verdict == "hold"
        expected = "risk" if change == "held" else "draft_coverage_unsupported"
        assert result.reviews[0].flags == (expected,)


@pytest.mark.parametrize("with_audit", [True, False])
def test_media_fact_recheck_can_use_unspent_format_retry(with_audit):
    original = media_package()
    provider = Provider()
    facts, utility = provider.responses
    provider.responses = [wrong_quote(original, facts), "PRIVATE", facts, utility]
    audit = []
    result = reviewed_package(original, provider, lambda: documents(original), now=NOW,
                              audit=audit.append if with_audit else None)
    assert [c["task"] for c in provider.calls] == ["independent_facts"] * 3 + [
        "independent_utility"]
    for call in provider.calls[:3]:
        props = call["response_schema"]["$defs"]["CoverageCitation"]["properties"]
        assert props["quote"]["enum"] == [original.evidence.body]
        assert "не одобряй текст" in call["system_instruction"]
    _, before, after = [json.loads(c["prompt"]) for c in provider.calls[:3]]
    assert after.pop("response_format_correction")["problems"][0]["code"] == "json_invalid"
    assert before == after and "coverage_correction" in after
    assert "PRIVATE" not in str(provider.calls) + str(audit)
    if with_audit:
        assert [a["role"] for a in audit] == [
            "facts_answer_retry", "facts_format_retry", "facts", "utility"]
    assert [r.verdict for r in result.reviews] == ["approve", "approve"]
    assert context_sha256(result) == context_sha256(original)


@pytest.mark.parametrize("first_error", [True, False])
def test_media_fact_recheck_shares_format_budget_and_never_grants_approval(first_error):
    original = media_package()
    provider = Provider()
    wrong = wrong_quote(original, provider.responses[0])
    if first_error:
        retry = referenced_facts(original, provider.responses[0])
        retry["facts_check"]["segments"][0]["claim_ids"] = ["unknown"]
        provider.responses = ["{}", retry, "{}"]
    else:
        provider.responses = [wrong, "{}", "{}"]
    with pytest.raises(StructuredOutputError) as error:
        reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert error.value.stage == "independent_facts"
    assert [c["task"] for c in provider.calls] == ["independent_facts"] * 3
    if first_error:
        assert "quote_catalog" in provider.calls[1]["prompt"]
        assert "coverage_correction" in provider.calls[2]["prompt"]
        assert "quote_catalog" not in provider.calls[2]["prompt"]


@pytest.mark.parametrize("problem", ["wrong_source", "not_verbatim", "large", "not_verified"])
def test_review_never_lists_unverified_or_overlong_passages(problem):
    from relocant_media.ai.independent_reviews import _review_quotes

    original = media_package()
    evidence = original.evidence
    claim = original.outcome.claims.claims[0]
    citation = claim.citations[0]
    ids = {"c1"}
    if problem == "not_verified":
        ids.clear()
    if problem == "large":
        evidence = evidence.model_copy(update={"body": evidence.body + "я" * 513})
        citation = citation.model_copy(update={"quote": evidence.body})
    if problem == "wrong_source":
        citation = citation.model_copy(update={"source_id": "other"})
    if problem == "not_verbatim":
        citation = citation.model_copy(update={"quote": "неверно"})
    claims = original.outcome.claims.model_copy(update={
        "claims": (claim.model_copy(update={"citations": (*claim.citations, citation)}),),
    })
    updated = original.model_copy(update={
        "outcome": original.outcome.model_copy(update={"claims": claims}),
    })
    assert _review_quotes(updated, evidence, ids) == ()


def test_media_schema_cannot_override_failed_quote_or_negative_review():
    original = media_package()
    provider = Provider()
    facts, utility = provider.responses
    wrong = wrong_quote(original, facts)
    provider.responses = [wrong, wrong, utility]
    result = reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert result.reviews[0].verdict == "hold"
    assert result.reviews[0].flags == ("draft_coverage_ungrounded",)
    provider.responses = [{**wrong, "verdict": "reject", "flags": ["нет доказательств"]},
                          utility]
    result = reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert len(provider.calls) == 5 and "нет доказательств" in result.reviews[0].flags


def test_official_recheck_does_not_add_a_call_or_list_source_quotes():
    original = package()
    provider = Provider()
    provider.responses = [wrong_quote(original, provider.responses[0]), "{}"]
    with pytest.raises(StructuredOutputError):
        reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert len(provider.calls) == 2
    for call in provider.calls:
        props = call["response_schema"]["$defs"]["CoverageCitation"]["properties"]
        assert "enum" not in props["quote"]


def test_independent_prompts_fetches_and_computed_rubric():
    original = package()
    provider = Provider()
    fetched = []

    def live():
        fetched.append(True)
        return documents(original)

    result = reviewed_package(original, provider, live, now=NOW)
    assert len(fetched) == len(provider.calls) == 2
    assert [r.reviewer_id for r in result.reviews] == ["server-facts", "server-utility"]
    assert result.reviews[1].score == 88
    assert all(r.live_source_checked and r.reviewed_at == NOW for r in result.reviews)
    assert context_sha256(result) == context_sha256(original)
    assert original.reviews[0].verdict == "hold"
    for call in provider.calls:
        payload = json.loads(call["prompt"])
        assert "reviews" not in payload["package"]
        assert payload["context_sha256"] == context_sha256(original)
        assert "verdict" not in call["prompt"]
        assert "now_utc" in payload
        assert "source_road_windows" not in payload
        assert "[тестовый запуск] — обязательная редакционная пометка владельца" in (
            call["system_instruction"])
        assert "Остальной заголовок проверяй по фактам" in call["system_instruction"]
        assert "полное имя, школа, домашний адрес" in call["system_instruction"]
        assert "действующей публичной ориентировки" in call["system_instruction"]
        assert "статус поиска — по двум независимым источникам" in call["system_instruction"]
    assert "utility" not in provider.calls[0]["system_instruction"]
    assert "Один пост — один повод" in provider.calls[1]["system_instruction"]
    assert "Диапазон слов ориентировочный" in provider.calls[1]["system_instruction"]


@pytest.mark.parametrize(("at", "expected"), [
    ((23, 5, 19), ["ended", "ended", "active", "upcoming"]),
    ((23, 6, 0), ["ended", "ended", "ended", "upcoming"]),
    ((24, 6, 0), ["ended", "ended", "ended", "ended"]),
])
def test_explicit_overnight_windows_reach_both_reviewers(at, expected):
    original = package()
    live_document = original.event.documents[0]
    source = live_document.model_copy(update={
        "body": live_document.body + "\n" + SCHEDULE,
        "published_at": PUBLISHED,
    })
    original = original.model_copy(update={
        "event": original.event.model_copy(update={"documents": (source,)}),
    })
    provider = Provider()
    now = datetime(2026, 11, *at, tzinfo=ZONE)
    reviewed_package(original, provider, lambda: documents(original), now=now)
    contexts = [json.loads(call["prompt"])["source_road_windows"] for call in provider.calls]
    assert len(contexts[0]) == 1 and contexts[1] == contexts[0]
    clause = contexts[0][0]
    assert (clause["source_id"], clause["url"], clause["quote"]) == (
        source.source_id, source.url, SCHEDULE,
    )
    assert [window["status"] for window in clause["windows"]] == expected
    assert clause["windows"][-1] == {
        "source_dates": "23./24.11.2026",
        "starts_at": "2026-11-23T22:00:00+01:00",
        "ends_at": "2026-11-24T06:00:00+01:00",
        "status": expected[-1],
    }


def night_notice(body="Когда: в ночь с 23 на 24 ноября 2026 года с 22:00 до 06:00."):
    value = package()
    document = value.event.documents[0].model_copy(update={
        "body": SCHEDULE, "published_at": PUBLISHED,
    })
    claim = value.outcome.claims.claims[0]
    citation = claim.citations[0].model_copy(update={"quote": SCHEDULE})
    claims = value.outcome.claims.model_copy(update={
        "claims": (claim.model_copy(update={
            "text": "Перемежающиеся ночные работы", "citations": (citation,),
        }),),
    })
    draft = value.outcome.draft.model_copy(update={
        "title": "Ночью ограничат движение в Теразийском тоннеле",
        "body": body,
    })
    return value.model_copy(update={
        "evidence": value.evidence.model_copy(update={
            "body": SCHEDULE, "published_at": PUBLISHED,
        }),
        "event": value.event.model_copy(update={"documents": (document,)}),
        "outcome": value.outcome.model_copy(update={"claims": claims, "draft": draft}),
    })


@pytest.mark.parametrize("corrects_coverage", [True, False])
def test_repeat_review_of_same_tunnel_draft_corrects_only_verified_answers(corrects_coverage):
    original = night_notice()
    provider = Provider()
    facts, utility = provider.responses
    broken = facts_check_for(original.model_dump(mode="json"))
    broken["segments"][-1]["citations"][0]["quote"] = SCHEDULE.split(" ")[0]
    invalid = {**facts, "facts_check": broken}
    expired = {**utility, "verdict": "reject", "flags": ["expired_or_passed_shift"]}
    provider.responses = [invalid, facts if corrects_coverage else invalid, expired, utility]
    now = datetime(2026, 11, 23, 7, 17, tzinfo=ZONE)
    audit = []
    result = reviewed_package(original, provider, lambda: documents(original), now=now,
                              audit=audit.append)

    assert [call["task"] for call in provider.calls] == [
        "independent_facts", "independent_facts", "independent_utility", "independent_utility",
    ]
    assert result.outcome == original.outcome and result.event == original.event
    assert result.reviews[0].verdict == ("approve" if corrects_coverage else "hold")
    assert result.reviews[1].verdict == "approve"
    if not corrects_coverage:
        assert result.reviews[0].flags == ("draft_coverage_ungrounded",)
    prompts = [json.loads(call["prompt"]) for call in provider.calls]
    assert prompts[1]["coverage_correction"]["allowed_claims"]["c1"]["citations"][0]["quote"] == (
        SCHEDULE
    )
    assert prompts[3]["timing_correction"]["window"]["status"] == "upcoming"
    assert all(prompt["draft_sha256"] == prompts[0]["draft_sha256"] for prompt in prompts)
    assert [entry["role"] for entry in audit] == [
        "facts_answer_retry", "facts", "utility_answer_retry", "utility",
    ]


@pytest.mark.parametrize(("body", "now", "flags"), [
    ("Ночь с 22 на 23 ноября с 22:00 до 06:00.",
     datetime(2026, 11, 23, 7, 17, tzinfo=ZONE), ["expired_event"]),
    ("Ночь с 23 на 24 ноября 2025 года с 22:00 до 06:00.",
     datetime(2026, 11, 23, 7, 17, tzinfo=ZONE), ["expired_event"]),
    ("Ночь с 23 на 24 ноября с 22:00 до 06:00.",
     datetime(2026, 11, 24, 6, 0, tzinfo=ZONE), ["expired_event"]),
    ("Ночь с 23 на 24 ноября с 22:00 до 06:00.",
     datetime(2026, 11, 23, 7, 17, tzinfo=ZONE), ["expired_event", "неверное направление"]),
])
def test_expiry_retry_requires_matching_live_window_and_no_other_objection(body, now, flags):
    original = night_notice(body)
    provider = Provider()
    provider.responses[1].update(verdict="reject", flags=flags)
    result = reviewed_package(original, provider, lambda: documents(original), now=now)
    assert len(provider.calls) == 2
    assert result.reviews[1].verdict == "reject"
    assert result.reviews[1].flags == tuple(flags)


@pytest.mark.parametrize("changed_fetch", [1, 2])
def test_live_change_fails_before_approval(changed_fetch):
    original = package()
    provider = Provider()
    count = 0

    def live():
        nonlocal count
        count += 1
        docs = documents(original)
        if count == changed_fetch:
            docs = (docs[0].model_copy(update={"body": "Изменено"}),)
        return docs

    with pytest.raises(ValueError, match="live evidence changed"):
        reviewed_package(original, provider, live, now=NOW)
    assert len(provider.calls) == changed_fetch - 1


@pytest.mark.parametrize("bad", ["not json", {"verdict": "approve", "score": True,
    "flags": [], "reason": "Ошибка"}, {"verdict": "approve", "score": 90,
    "flags": "none", "reason": "Ошибка"}])
def test_invalid_response_fails_closed(bad):
    original = package()
    provider = Provider()
    provider.responses[:1] = [bad, bad]
    with pytest.raises(StructuredOutputError):
        reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert [call["task"] for call in provider.calls] == ["independent_facts"] * 2


@pytest.mark.parametrize("role", ["facts", "utility"])
def test_invalid_review_format_retries_the_same_context_without_synthetic_approval(role):
    original = package()
    provider = Provider()
    index = 0 if role == "facts" else 1
    provider.responses.insert(index, {
        **provider.responses[index], "score": "Некорректная оценка",
    })
    audit = []
    result = reviewed_package(original, provider, lambda: documents(original),
                              now=NOW, audit=audit.append)

    calls = [call for call in provider.calls if call["task"] == f"independent_{role}"]
    assert len(provider.calls) == 3 and len(calls) == 2
    before, after = [json.loads(call["prompt"]) for call in calls]
    correction = after.pop("response_format_correction")
    assert correction["invalid_fields"] == ["score"]
    assert set(correction["required_fields"]) == set(calls[0]["response_schema"]["required"])
    assert before == after
    assert "Некорректная оценка" not in calls[1]["prompt"]
    assert [entry["role"] for entry in audit].count(f"{role}_format_retry") == 1
    assert context_sha256(result) == context_sha256(original)
    assert [review.verdict for review in result.reviews] == ["approve", "approve"]


def test_format_retry_locates_nested_citation_without_copying_untrusted_fields():
    original = package()
    provider = Provider()
    check = facts_check_for(event_payload())
    citation = check["segments"][0]["citations"][0]
    del citation["quote"]
    citation["PRIVATE_KEY"] = "PRIVATE_VALUE"
    provider.responses.insert(0, {**provider.responses[0], "facts_check": check})
    result = reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert len(provider.calls) == 3
    before, after = [json.loads(c["prompt"]) for c in provider.calls[:2]]
    correction = after.pop("response_format_correction")
    assert before == after
    assert correction["invalid_fields"] == ["facts_check"]
    assert correction["problems"] == [
        {"path": "facts_check.segments[0].citations[0].quote", "code": "missing"},
        {"path": "facts_check.segments[0].citations[0]", "code": "extra_forbidden"},
    ]
    assert "PRIVATE" not in provider.calls[1]["prompt"]
    assert context_sha256(result) == context_sha256(original)


def test_genuinely_short_segment_list_keeps_length_hint():
    original = package()
    provider = Provider()
    check = facts_check_for(event_payload())
    check["segments"] = check["segments"][:1]
    provider.responses.insert(0, {**provider.responses[0], "facts_check": check})
    reviewed_package(original, provider, lambda: documents(original), now=NOW)
    prompt = json.loads(provider.calls[1]["prompt"])
    assert prompt["response_format_correction"]["problems"] == [
        {"path": "facts_check.segments", "code": "too_short"},
    ]


@pytest.mark.parametrize("bad", ["PRIVATE_INVALID_JSON", {"score": False}])
def test_format_retry_does_not_turn_invalid_facts_into_a_decision(bad):
    original = package()
    provider = Provider()
    provider.responses = [bad, bad]
    with pytest.raises(StructuredOutputError) as captured:
        reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert len(provider.calls) == 2
    prompt = json.loads(provider.calls[1]["prompt"])
    problems = prompt["response_format_correction"]["problems"]
    assert 1 <= len(problems) <= 6
    assert problems[0] == ({"path": "$", "code": "json_invalid"} if isinstance(bad, str)
                           else {"path": "verdict", "code": "missing"})
    failure = material_failure(captured.value)
    assert failure["review_format"] == {"stage": "independent_facts", "code": problems[0]["code"]}
    assert failure["scope"] == "material_format"
    assert "PRIVATE" not in json.dumps([prompt, failure])


def test_format_retry_bounds_issues_and_keeps_the_correct_review_role():
    original = package()
    provider = Provider()
    bad = {**provider.responses[1], "rubric": {"timeliness": 5, "local_relevance": True,
           "clarity": -1, "practical_value": "PRIVATE_VALUE"},
           **{f"PRIVATE_KEY_{i}": True for i in range(20)}}
    provider.responses[1:] = [bad, bad]
    with pytest.raises(StructuredOutputError) as captured:
        reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert [r["task"] for r in provider.calls] == [
        "independent_facts", "independent_utility", "independent_utility"]
    prompt = json.loads(provider.calls[2]["prompt"])
    problems = prompt["response_format_correction"]["problems"]
    assert {"path": "rubric.timeliness", "code": "less_than_equal"} in problems
    assert 1 <= len(problems) <= 6
    assert material_failure(captured.value)["review_format"]["stage"] == "independent_utility"
    assert "PRIVATE" not in json.dumps(prompt)


def test_flags_are_preserved_and_missing_rubric_fails():
    original = package()
    provider = Provider()
    provider.responses[0]["flags"] = ["Неясная дата"]
    result = reviewed_package(original, provider, lambda: documents(original), now=NOW)
    assert result.reviews[0].flags == ("Неясная дата",)
    provider = Provider()
    del provider.responses[1]["rubric"]
    provider.responses.append(provider.responses[1].copy())
    with pytest.raises(StructuredOutputError):
        reviewed_package(original, provider, lambda: documents(original), now=NOW)


def test_utc_normalization_and_naive_clock():
    original = package()
    docs = documents(original)
    if docs[0].published_at is not None:
        from datetime import timezone
        docs = (docs[0].model_copy(update={"published_at": docs[0].published_at.astimezone(
            timezone(timedelta(hours=3)))}),)
    reviewed_package(original, Provider(), lambda: docs, now=NOW)
    with pytest.raises(ValueError, match="timezone-aware"):
        reviewed_package(original, Provider(), lambda: docs, now=NOW.replace(tzinfo=None))
