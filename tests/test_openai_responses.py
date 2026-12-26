import json
from types import SimpleNamespace

import httpx
import pytest

from relocant_media.ai import openai_responses
from relocant_media.ai.models import RankingResult
from relocant_media.ai.openai_responses import MODEL, OpenAIReserveError, OpenAIResponsesProvider
from relocant_media.ai.package import PackageDraft


@pytest.mark.parametrize("objection", ["action_only", "other", "unspecified", None])
def test_rank_correction_preserves_only_requested_dispute_fields(objection):
    from test_citation_guidance import ARTICLE

    from relocant_media.ai.citation_guidance import bind_citation_source
    from relocant_media.ai.provider import StructuredOutputError
    from relocant_media.ai.reconsider import ReconsideredRank

    def handle(request):
        fmt = json.loads(request.content)["text"]["format"]
        assert fmt["strict"] and "objection" in fmt["schema"]["required"]
        answer = dict(relevance=.4, confidence=.8, category="sport", rationale="Отказ",
                      decision="reject")
        if objection:
            answer["objection"] = objection
        return httpx.Response(200, json={"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(answer)}]},
        ]})

    schema = ReconsideredRank.model_json_schema()
    bind_citation_source(schema, ARTICLE)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAIResponsesProvider(client, "test")
        kwargs = dict(task="rank", system_instruction="Оцени ещё раз",
                      prompt='{"city_profile":{"city_id":"belgrade"},"correction":"повтор"}',
                      response_schema=schema)
        if objection in {"action_only", "other"}:
            result = ReconsideredRank.model_validate_json(provider.generate_json(**kwargs))
            assert result.objection == objection and result.should_process is False
        else:
            with pytest.raises(StructuredOutputError):
                provider.generate_json(**kwargs)


@pytest.mark.parametrize("changed", ["url", "source_id", "quote"])
def test_claims_request_pins_public_article_through_retry_and_checks_result(changed):
    from test_citation_guidance import ARTICLE, claims
    from test_editorial_pipeline import _ranking

    from relocant_media.ai.models import ClaimSet
    from relocant_media.ai.pipeline import EditorialPipeline

    tasks = []
    wrong = claims(ARTICLE.body).model_dump(mode="json")
    wrong["claims"][0]["citations"][0][changed] = "changed"

    def handle(request):
        contract = json.loads(request.content)["text"]["format"]
        tasks.append(contract["name"])
        if contract["name"] == "rank":
            text = _ranking().model_dump_json()
        else:
            assert contract["name"] == "claims" and contract["strict"] is True
            schema = contract["schema"]
            for obj in (schema, *schema["$defs"].values()):
                assert obj["additionalProperties"] is False
                assert set(obj["required"]) == set(obj["properties"])
            fields = schema["$defs"]["ExtractedClaim"]["properties"]
            assert "default" not in fields["material"]
            refs = schema["$defs"]["EvidenceCitation"]["properties"]
            assert refs["url"]["enum"] == [ARTICLE.url]
            assert refs["source_id"]["enum"] == [ARTICLE.source_id]
            assert "enum" not in refs["quote"]
            # Даже если поставщик нарушил схему, подмена источника не разрешена.
            text = json.dumps(wrong)
        return httpx.Response(200, json={"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": text}]},
        ]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAIResponsesProvider(client, "test-key")
        result = EditorialPipeline(provider).run(city="belgrade", documents=(ARTICLE,))
    assert tasks == ["rank", "claims", "claims"]
    assert result.reason == "ungrounded_citation" and result.draft is None
    original = ClaimSet.model_json_schema()["$defs"]
    assert original["ExtractedClaim"]["properties"]["material"]["default"] is True
    assert "enum" not in original["EvidenceCitation"]["properties"]["url"]


@pytest.mark.parametrize("used,remaining,limit", [
    (7, 3, 41), (7, 1, 30), (23, 3, 25), (24, 3, 24), (True, 3, 24),
    (0, 3, 24), (-1, 5, 24), (7, 6, 24), (1, 5, 47),
])
def test_share_only_unused_calls_without_restarting_clock(monkeypatch, used, remaining, limit):
    now = 0
    monkeypatch.setattr(openai_responses, "time", SimpleNamespace(monotonic=lambda: now))
    transport = httpx.MockTransport(lambda _: pytest.fail("Лишний запрос"))
    with httpx.Client(transport=transport) as client:
        reserve = OpenAIResponsesProvider(client, "test-key")
        reserve.calls = 20
        now = 240
        reserve.share_unused_calls(used, remaining)
        reserve.share_unused_calls(used, remaining)
        assert reserve.call_limit == limit
        assert reserve.can_start() == (limit >= 26)
        assert reserve.calls == 20
        reserve.calls = limit - 6
        now = 380
        assert not reserve.can_start() and reserve.stop_reason == "time_budget"
        reserve.calls = limit
        with pytest.raises(openai_responses.OpenAICycleBudgetExceeded, match="call_budget"):
            reserve.generate_json(task="rank", system_instruction="", prompt="", response_schema={})


def test_gpt_reserve_uses_fixed_api_endpoint_and_does_not_store_requests():
    def handle(request):
        assert request.url.host == "api.openai.com"
        assert request.headers["Authorization"] == "Bearer test-key"
        if request.method == "GET":
            assert request.url.path == f"/v1/models/{MODEL}"
            return httpx.Response(200, json={"id": MODEL})
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        assert body["model"] == MODEL and body["store"] is False
        assert body["text"]["format"]["type"] == "json_schema"
        assert "tools" not in body
        return httpx.Response(200, json={
            "status": "completed", "output": [
                {"type": "reasoning"},
                {"type": "message", "content": [{"type": "output_text", "text": '{"ok":true}'}]},
            ],
        })

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        reserve = OpenAIResponsesProvider(client, "test-key")
        reserve.check_access()
        answer = reserve.generate_json(task="rank", system_instruction="JSON", prompt="Источник",
                                       response_schema={"type": "object"})
        assert json.loads(answer) == {"ok": True} and reserve.calls == 1


def test_elapsed_cycle_is_not_an_api_error_and_does_not_consume_a_call(monkeypatch):
    elapsed = 0
    monkeypatch.setattr(openai_responses, "time", SimpleNamespace(monotonic=lambda: elapsed))
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("Unexpected HTTP"))) as c:
        reserve = OpenAIResponsesProvider(c, "test-key")
        assert reserve.can_start()
        elapsed = openai_responses.MAX_SECONDS
        with pytest.raises(openai_responses.OpenAICycleBudgetExceeded):
            reserve.generate_json(task="review", prompt="", system_instruction="",
                                  response_schema={})
        assert reserve.stop_reason == "time_budget" and reserve.calls == 0


def test_gpt_draft_repair_requests_strict_output():
    def handle(request):
        body = json.loads(request.content)
        contract = body["text"]["format"]
        assert contract["strict"] is True
        assert contract["schema"]["additionalProperties"] is False
        text = '{"title":"Дата","body":"Текст","claim_ids":["c1"]}'
        return httpx.Response(200, json={
            "status": "completed", "output": [
                {"type": "message", "content": [
                    {"type": "output_text", "text": text},
                ]},
            ],
        })

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        reserve = OpenAIResponsesProvider(client, "test-key")
        raw = reserve.generate_json(
            task="repair_draft", system_instruction="JSON", prompt="Источник",
            response_schema=PackageDraft.model_json_schema(),
        )
    assert PackageDraft.model_validate_json(raw).claim_ids == ("c1",)


def test_gpt_rank_requires_all_fields_but_accepts_null_selection():
    schema = RankingResult.model_json_schema()
    value = {"should_process": False, "relevance": 0.1, "category": "city", "confidence": 0.99,
             "rationale": "В источнике нет новости", "selection": None}

    def handle(request):
        response_format = json.loads(request.content)["text"]["format"]
        assert response_format["strict"] is True
        contract = response_format["schema"]
        assert contract["properties"]["selection"]["anyOf"][-1] == {"type": "null"}
        assert "default" not in contract["properties"]["selection"]
        for obj in (contract, *contract["$defs"].values()):
            assert obj["additionalProperties"] is False
            assert set(obj["required"]) == set(obj["properties"])
        return httpx.Response(200, json={
            "status": "completed", "output": [
                {"type": "message", "content": [
                    {"type": "output_text", "text": json.dumps(value)},
                ]},
            ],
        })

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAIResponsesProvider(client, "test-key")
        raw = provider.generate_json(
            task="rank", system_instruction="JSON", prompt="Источник", response_schema=schema,
        )
    assert RankingResult.model_validate_json(raw).selection is None
    assert "selection" not in schema["required"]


@pytest.mark.parametrize("mode", [
    "process", "reject", "no_proof", "mixed", "wrong_quote", "wrong_category", "wrong_url",
])
def test_gpt_public_rank_repair_requires_explicit_choice_and_real_evidence(mode):
    from test_citation_guidance import ARTICLE, claims
    from test_editorial_pipeline import _draft, _ranking, _verification
    from test_selection_quality import brief

    from relocant_media.ai.pipeline import EditorialPipeline
    from relocant_media.domain.city_profile import load_city_profile

    profile = load_city_profile("belgrade")
    tasks = []

    def handle(request):
        body = json.loads(request.content)
        fmt = body["text"]["format"]
        tasks.append(fmt["name"])
        schema = fmt["schema"]
        if len(tasks) == 1:
            assert "selection" in schema["properties"]
            value = {**_ranking().model_dump(mode="json"), "selection": None}
        elif len(tasks) == 2:
            assert fmt["name"] == "rank" and fmt["strict"]
            assert "correction" in json.loads(body["input"])
            assert set(schema["required"]) == set(schema["properties"]) == {
                "relevance", "category", "confidence", "rationale", "decision",
            }
            yes, no = schema["properties"]["decision"]["anyOf"]
            assert yes["required"] == ["process"] and yes["additionalProperties"] is False
            assert yes["properties"]["process"] == {"$ref": "#/$defs/SelectionBrief"}
            assert no == {"type": "string", "enum": ["reject"]}
            refs = schema["$defs"]["SelectionCitation"]["properties"]
            assert refs["url"]["enum"] == [ARTICLE.url]
            assert refs["source_id"]["enum"] == [ARTICLE.source_id]
            proof = brief(profile, ARTICLE).model_dump(mode="json")
            if mode == "wrong_quote":
                proof["evidence_refs"][0]["quote"] = "совсем другая цитата"
            if mode == "wrong_url":
                proof["evidence_refs"][0]["url"] += "changed"
            value = _ranking().model_dump(mode="json")
            value.pop("should_process")
            value["decision"] = {"process": proof}
            if mode == "wrong_category":
                value["category"] = "sport"
            if mode == "reject":
                value["decision"] = "reject"
            if mode == "no_proof":
                value["decision"] = {"process": None}
            if mode == "mixed":
                value["should_process"] = False
        else:
            assert mode == "process"
            value = {"claims": claims(ARTICLE.body), "verify": _verification(),
                     "draft": _draft()}[fmt["name"]].model_dump(mode="json")
        return httpx.Response(200, json={"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(value)}]},
        ]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAIResponsesProvider(client, "test-key")
        result = EditorialPipeline(provider, city_profile=profile).run(
            city="belgrade", documents=(ARTICLE,))
    if mode == "process":
        assert tasks == ["rank", "rank", "claims", "verify", "draft"]
        assert result.draft and result.ranking.selection == brief(profile, ARTICLE)
    else:
        assert tasks == ["rank", "rank"]
        assert result.draft is None and result.ranking.category == "utilities"
        assert result.reason in ("selection_brief_missing", "selection_ungrounded_evidence")


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_provider_failure_stops_extra_calls_and_omits_response_details(status):
    seen = []

    def failure(request):
        seen.append(request)
        return httpx.Response(status, json={"error": "подробности с тестовым секретом"})

    with httpx.Client(transport=httpx.MockTransport(failure)) as client:
        reserve = OpenAIResponsesProvider(client, "test-key")
        with pytest.raises(OpenAIReserveError, match=f"^OpenAI HTTP {status}$"):
            reserve.check_access()
        assert not reserve.can_start()
        assert reserve.stop_reason == "provider_unavailable"
        with pytest.raises(OpenAIReserveError, match="исчерпаны"):
            reserve.check_access()
    assert len(seen) == 1


@pytest.mark.parametrize("calls,elapsed,reason", [
    (18, 379, None), (19, 379, "call_budget"), (22, 0, "call_budget"),
    (18, 380, "time_budget"),
])
def test_reserve_preserves_six_calls_and_forty_seconds(monkeypatch, calls, elapsed, reason):
    now = 0
    monkeypatch.setattr(openai_responses, "time", SimpleNamespace(monotonic=lambda: now))
    transport = httpx.MockTransport(lambda _: pytest.fail("Лишний запрос"))
    with httpx.Client(transport=transport) as client:
        reserve = OpenAIResponsesProvider(client, "test-key")
        reserve.calls = calls
        now = elapsed
        assert reserve.can_start() is (reason is None)
        assert reserve.stop_reason == reason
        assert reserve.calls == calls


@pytest.mark.parametrize("body", [
    {"status": "incomplete", "output": []},
    {"status": "completed", "output": [
        {"type": "message", "content": [{"type": "refusal", "refusal": "Причина"}]},
    ]},
])
def test_incomplete_or_refused_response_cannot_be_used_as_review(body):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    with httpx.Client(transport=transport) as client:
        reserve = OpenAIResponsesProvider(client, "test-key")
        with pytest.raises(OpenAIReserveError):
            reserve.generate_json(task="independent_facts", system_instruction="JSON",
                                  prompt="Источник", response_schema={"type": "object"})
