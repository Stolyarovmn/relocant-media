"""Открытая статья с одной ссылкой. Все ответы моделей синтетические."""

import json

import pytest
from test_editorial_pipeline import _claims, _document, _draft, _ranking, _verification
from test_selection_quality import CapturingProvider, CorrectedRankingProvider, brief

from relocant_media.ai.citation_guidance import (
    bind_citation_source,
    preserve_source_spacing,
    public_article,
    retry_passages,
)
from relocant_media.ai.independent_reviews import _FactsResponse
from relocant_media.ai.models import ClaimSet, EvidenceCitation, RankingResult
from relocant_media.ai.pipeline import EditorialPipeline
from relocant_media.ai.provider import StructuredOutputError
from relocant_media.domain.city_profile import load_city_profile

ARTICLE = _document().model_copy(update={
    "source_id": "media_rts", "url": "https://www.rts.rs/vesti/vest.html",
    "body": "Bez vode će biti deo\u00a0Zvezdare\nod 08 do 18 časova.",
})


def claims(quote, *, url=ARTICLE.url, source=ARTICLE.source_id):
    data = _claims().model_dump(mode="json")
    data["claims"][0]["citations"][0].update(quote=quote, url=url, source_id=source)
    return ClaimSet.model_validate(data)


@pytest.mark.parametrize("url", [
    "https://rts.rs.evil.test/x", "https://rts.rs@site.test/x",
    "https://user@www.rts.rs/x", "http://rts.rs/a", "https://rts.rs/x?key=1",
    "https://rts.rs/x#part", "https://rts.rs/x\ny", "https://nova.rs/a",
    "https://[invalid", "https://rts.rs/" + "a" * 800,
])
def test_only_one_matching_public_document(url):
    assert public_article((ARTICLE.model_copy(update={"url": url}),)) is None


def test_multiple_sources_and_reader_submissions_have_no_fixed_link():
    assert public_article((ARTICLE, _document())) is None
    reader = ARTICLE.model_copy(update={"source_id": "reader_reports_test"})
    assert public_article((reader,)) is None


@pytest.mark.parametrize(("model", "key"), [
    (ClaimSet, "EvidenceCitation"), (RankingResult, "SelectionCitation"),
    (_FactsResponse, "CoverageCitation"),
])
def test_schema_only_restricts_identity_and_is_not_shared(model, key):
    schema = model.model_json_schema()
    props = schema["$defs"][key]["properties"]
    original = props["quote"].copy()
    bind_citation_source(schema, ARTICLE)
    assert props["url"]["enum"] == [ARTICLE.url]
    assert props["source_id"]["enum"] == [ARTICLE.source_id]
    assert props["quote"] == original
    assert "enum" not in model.model_json_schema()["$defs"][key]["properties"]["url"]


class MalformedClaimsProvider(CapturingProvider):
    def __init__(self, *answers):
        super().__init__({"rank": _ranking(), "verify": _verification(), "draft": _draft()})
        self.answers = iter(answers)

    def generate_json(self, **kwargs):
        if kwargs["task"] != "claims":
            return super().generate_json(**kwargs)
        self.requests.append(kwargs)
        self.calls.append("claims")
        answer = next(self.answers)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.mark.parametrize("invalid", [
    "malformed PRIVATE-TEXT", '{"claims":[]}', '{"claims":[{"claim_id":"c1"}]}',
])
def test_first_invalid_public_claims_get_one_correction_before_verification(invalid):
    provider = MalformedClaimsProvider(invalid, claims(ARTICLE.body).model_dump_json())
    result = EditorialPipeline(provider).run(city="belgrade", documents=(ARTICLE,))
    assert result.draft and result.verification
    assert provider.calls == ["rank", "claims", "claims", "verify", "draft"]
    first, second = provider.requests[1:3]
    assert first["response_schema"] == second["response_schema"]
    correction = json.loads(second["prompt"])
    assert "claim_id" in correction.pop("correction")
    assert correction == json.loads(first["prompt"])
    assert "PRIVATE-TEXT" not in second["prompt"]


@pytest.mark.parametrize("first_bad", [True, False])
def test_public_claims_format_and_quote_share_one_retry(first_bad):
    invalid = '{"claims":[]}'
    wrong = claims("unsupported quote").model_dump_json()
    provider = MalformedClaimsProvider(*([invalid, wrong] if first_bad else [wrong, invalid]))
    if first_bad:
        result = EditorialPipeline(provider).run(city="belgrade", documents=(ARTICLE,))
        assert result.reason == "ungrounded_citation" and not result.draft
    else:
        with pytest.raises(StructuredOutputError):
            EditorialPipeline(provider).run(city="belgrade", documents=(ARTICLE,))
    assert provider.calls == ["rank", "claims", "claims"]


@pytest.mark.parametrize("error", [
    StructuredOutputError("Недоступно", stage="claims"), TimeoutError(),
])
def test_claims_transport_or_provider_error_is_not_a_format_retry(error):
    provider = MalformedClaimsProvider(error)
    with pytest.raises(type(error)):
        EditorialPipeline(provider).run(city="belgrade", documents=(ARTICLE,))
    assert provider.calls == ["rank", "claims"]


def test_format_retry_is_limited_to_one_public_news_document():
    for documents in [(_document(),), (ARTICLE, _document())]:
        provider = MalformedClaimsProvider("{}")
        with pytest.raises(StructuredOutputError):
            EditorialPipeline(provider).run(city="belgrade", documents=documents)
        assert provider.calls == ["rank", "claims"]
    provider = MalformedClaimsProvider("{}", "{}")
    with pytest.raises(StructuredOutputError):
        EditorialPipeline(provider).run(city="belgrade", documents=(ARTICLE,))
    assert provider.calls == ["rank", "claims", "claims"]


def test_review_receives_original_spacing_before_drafting():
    original = claims(_document().body)
    provider = CapturingProvider({
        "rank": _ranking(), "claims": original, "verify": _verification(), "draft": _draft(),
    })
    result = EditorialPipeline(provider).run(city="belgrade", documents=(ARTICLE,))
    assert provider.calls == ["rank", "claims", "verify", "draft"]
    assert result.claims.claims[0].citations[0].quote == ARTICLE.body
    assert original.claims[0].citations[0].quote == _document().body
    data = json.loads(provider.requests[2]["prompt"])["claims"]
    assert data["claims"][0]["citations"][0]["quote"] == ARTICLE.body
    for i, key in enumerate(("SelectionCitation", "EvidenceCitation")):
        schema = provider.requests[i]["response_schema"]
        assert schema["$defs"][key]["properties"]["url"]["enum"] == [ARTICLE.url]


@pytest.mark.parametrize(("quote", "url", "source"), [
    (_document().body.replace("18", "19"), ARTICLE.url, "media_rts"),
    (_document().body.replace("Bez", "bez"), ARTICLE.url, "media_rts"),
    (_document().body, ARTICLE.url + "x", "media_rts"),
    (_document().body, ARTICLE.url, "media_nova"),
    (ARTICLE.title + " Bez vode će biti", ARTICLE.url, "media_rts"),
    ("Bez vode će biti ... od 08 do 18 časova.", ARTICLE.url, "media_rts"),
    ("   ", ARTICLE.url, "media_rts"),
])
def test_wrong_source_or_text_is_never_corrected_by_code(quote, url, source):
    original = claims(quote, url=url, source=source)
    assert preserve_source_spacing(original, ARTICLE) == original
    provider = CapturingProvider({"rank": _ranking(), "claims": original})
    result = EditorialPipeline(provider).run(city="belgrade", documents=(ARTICLE,))
    assert provider.calls == ["rank", "claims", "claims"]
    assert result.reason == "ungrounded_citation"
    assert "source_passages" not in json.loads(provider.requests[1]["prompt"])
    data = json.loads(provider.requests[2]["prompt"])
    if "19" in quote:
        assert data["source_passages"] == [ARTICLE.body]
    if source != ARTICLE.source_id:
        assert "source_passages" not in data


@pytest.mark.parametrize("correct", [True, False])
def test_selection_retry_sees_passage_but_still_needs_own_proof(correct):
    profile = load_city_profile("belgrade")
    right = brief(profile, ARTICLE)
    invalid = right.evidence_refs[0].model_copy(update={"quote": ARTICLE.body.replace("18", "20")})
    wrong = right.model_copy(update={"evidence_refs": (invalid,)})
    provider = CorrectedRankingProvider({
        "rank": _ranking().model_copy(update={"selection": wrong}),
        "claims": claims(ARTICLE.body), "verify": _verification(), "draft": _draft(),
    }, _ranking().model_copy(update={"selection": right if correct else wrong}))
    result = EditorialPipeline(provider, city_profile=profile).run(
        city="belgrade", documents=(ARTICLE,))
    assert "source_passages" not in json.loads(provider.requests[0]["prompt"])
    retry = json.loads(provider.requests[1]["prompt"])
    assert retry["source_passages"] == [ARTICLE.body]
    assert retry["evidence"] == json.loads(provider.requests[0]["prompt"])["evidence"]
    assert (provider.calls == ["rank", "rank", "claims", "verify", "draft"]) == correct
    if not correct:
        assert provider.calls == ["rank", "rank"]
        assert result.reason == "selection_ungrounded_evidence"


def test_hints_are_bounded_deduplicated_substrings_and_respect_the_field():
    phrases = [f"Novost broj {i} od jutros " + "x" * 570 for i in range(5)]
    doc = ARTICLE.model_copy(update={"title": "Novost broj 0 od jutros", "body": " ".join(phrases)})
    refs = [EvidenceCitation(source_id=doc.source_id, url=doc.url,
                             quote=f"Novost broj {i} od jutros nedostaje") for i in range(5)]
    found = retry_passages(doc, [refs[0], *refs], body_only=True)
    assert len(found) == len(set(found)) == 3
    assert all(len(p) <= 520 and p in doc.body for p in found)
    head = refs[0].model_copy(update={"quote": "Novost broj 0 iz naslova"})
    titled = doc.model_copy(update={"title": head.quote})
    assert retry_passages(titled, [head], body_only=False) == []
    assert retry_passages(titled, [head], body_only=True)
