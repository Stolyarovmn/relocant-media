"""Спор об отборе и исключение отдельного сюжета не разрешают публикацию."""
import json
from datetime import timedelta

import pytest
from test_media_reader_value import NOW, PROFILE, article, reject
from test_rejection_review import Provider, response

from relocant_media.ai.models import EditorialOutcome
from relocant_media.ai.pipeline import EditorialPipeline
from relocant_media.ai.provider import StructuredOutputError
from relocant_media.ai.public_cache import PublicPreparationCache
from relocant_media.ai.rejection_review import audit_rejection

MAIN = "Muzej u Beogradu prvi put je predstavio zbirku starih fotografija grada."
MORE = "Kustos je govorio o istoriji ovih fotografija i njihovim autorima."
OTHER = "U drugom razgovoru glumac je najavio odlazak u pozorište u Parizu."
DOC = article(title="Muzej predstavio zbirku", body=" ".join([MAIN, MORE, OTHER]))


def audit(doc=DOC, **changes):
    answer = response(doc, rubric_id="city_life", copied_post_id=None, copied_fact=None,
        reader_case="Читатели познакомятся с впервые показанным городским фотоархивом.",
        reason="В музее впервые представили коллекцию фотографий Белграда.",
        evidence_refs=[dict(source_id=doc.source_id, url=doc.url, quote=MAIN)])
    return audit_rejection(Provider(answer | changes), raw_item_id=7, ranking=reject("culture"),
        documents=(doc,), profile=PROFILE, now=NOW, recent_publications=[])


class News:
    def __init__(self, *, declined=False, category="culture", aside=("c3",),
                 checked=("c3",), unsupported=("c3",), cited=("c1",), quotes=(MAIN, MORE, OTHER),
                 focus=MAIN, reason="Нет практического действия.", objection="action_only"):
        def ref(text):
            return dict(source_id=DOC.source_id, url=DOC.url, quote=text)

        self.requests = []
        self.data = {
            "rank": dict(category=category, should_process=not declined, confidence=.99,
                relevance=.9, rationale=reason, objection=objection, selection=None if declined else
                dict(profile_sha256=PROFILE.sha256, policy_version=PROFILE.policy_version,
                     rubric_id="city_life", locality="city", value_kind="understanding",
                     audience="Жители Белграда", novelty="Впервые представлены фотографии",
                     why_now="Состоялся первый показ", benefit="Узнать историю Белграда",
                     evidence_refs=[ref(focus)])),
            "claims": dict(other_topic_ids=aside, claims=[
                dict(claim_id=f"c{i}", text=q, material=True, citations=[ref(q)])
                for i, q in enumerate(quotes, 1)]),
            "verify": dict(other_topic_ids=checked, claims=[
                dict(claim_id=f"c{i}", supported=f"c{i}" not in unsupported,
                     confidence=.99, reason="Проверено по тексту") for i in range(1, 4)]),
            "draft": dict(title="Музей показал фотографии Белграда",
                body="В музее Белграда впервые показали коллекцию старых снимков города.",
                claim_ids=cited),
        }

    def generate_json(self, *, task, prompt, response_schema, **kwargs):
        self.requests.append((task, json.loads(prompt), response_schema))
        return json.dumps(self.data[task])

    def run(self, doc=DOC, **params):
        return EditorialPipeline(self, city_profile=PROFILE).run(
            city="belgrade", documents=(doc,), now=NOW, recent_publications=[], **params)


def test_two_independent_topic_lists_allow_only_verified_central_claims():
    news = News()
    result = news.run()
    assert result.status == "human_review" and result.reason == "policy_requires_human_review"
    assert result.excluded_claims == ("c3",)
    assert [c.claim_id for c in result.claims.claims] == ["c1", "c2"]
    assert all(c.material for c in result.claims.claims)
    assert [v.claim_id for v in result.verification.claims] == ["c1", "c2"]
    assert EditorialOutcome.model_validate_json(result.model_dump_json()) == result
    assert [task for task, _, _ in news.requests] == ["rank", "claims", "verify", "draft"]
    verify, draft = news.requests[2][1], news.requests[3][1]
    assert set(verify) == {"claims", "evidence"} and set(verify["claims"]) == {"claims"}
    assert len(verify["claims"]["claims"]) == 3 and verify["evidence"][0]["body"] == DOC.body
    assert draft["central_claim_ids"] == ["c1"]
    assert [c["claim_id"] for c in draft["claims"]] == ["c1", "c2"]


def test_cache_checks_all_extended_contracts_before_saving():
    news = News(declined=True)
    news.run(retry_review=audit())
    for task, _, schema in news.requests:
        if task != "draft":
            with pytest.raises(StructuredOutputError):
                PublicPreparationCache._validate(task, "{}", schema)


def test_absent_scope_keeps_the_previous_block_and_full_verdict_map():
    news = News()
    for task in ("claims", "verify"):
        del news.data[task]["other_topic_ids"]
    assert news.run().reason == "unsupported_material_claim"
    news = News()
    news.data["verify"]["claims"].pop()
    assert news.run().reason == "verification_contract_mismatch"


@pytest.mark.parametrize("changes", [
    dict(aside=()), dict(checked=()), dict(checked=("c3", "c3")),
    dict(aside=("c3", "x"), checked=("c3", "x")), dict(unsupported=("c1", "c3")),
    dict(aside=("c1",), checked=("c1",), unsupported=("c1",)),
    dict(unsupported=("c1", "c2", "c3")), dict(focus=OTHER),
    dict(quotes=(MAIN, MORE, MORE[-18:] + " " + OTHER)),
    dict(focus=MAIN[:18]), dict(quotes=(MAIN, MORE, MAIN)),
])
def test_cannot_drop_core_or_disputed_or_overlapping_claim(changes):
    news = News(**changes)
    outcome = news.run()
    assert outcome.reason == "unsupported_material_claim"
    assert "excluded_claims" not in outcome.model_dump()
    assert len(outcome.claims.claims) == 3 and not outcome.draft


@pytest.mark.parametrize("cited", [("c2",), ("c1", "c3")])
def test_draft_must_use_anchor_and_must_not_reintroduce_removed_fact(cited):
    assert News(cited=cited).run().reason == "draft_references_unverified_claim"


def test_no_narrowing_for_updates_sensitive_or_other_profiles():
    assert News().run(source_update=True).reason == "unsupported_material_claim"
    doc = DOC.model_copy(update={"body": DOC.body + " В ходе пожара погибли люди."})
    assert News().run(doc).reason == "unsupported_material_claim"
    news = News(category="utilities")
    news.data["rank"]["selection"]["rubric_id"] = "city_changes"
    assert news.run().reason == "unsupported_material_claim"


def test_review_supplies_exact_quotes_and_recovers_only_for_missing_action():
    review = audit()
    news = News(declined=True, unsupported=())
    result = news.run(retry_review=review)
    assert result.status == "human_review" and result.draft
    assert result.ranking.rationale.startswith("Разбор после независимой проверки.")
    assert result.ranking.selection.evidence_refs == review.evidence_refs
    assert all(request["review_quotes"] == [MAIN] for task, request, _ in news.requests
               if task == "rank")
    assert all("review_quotes" not in request for task, request, _ in news.requests
               if task != "rank")
    assert News(declined=True, objection="other").run(retry_review=review).status == "skipped"
    repeated = News(declined=True, reason="Дубль публикации")
    assert repeated.run(retry_review=review).status == "skipped"
    assert News(declined=True).run().status == "skipped"


@pytest.mark.parametrize("intro", [
    "При повторной оценке", "После повторной проверки", "При повторном разборе",
])
def test_review_intro_is_not_evidence_of_a_duplicate(intro):
    reason = intro + " нет практического действия."
    outcome = News(declined=True, reason=reason, unsupported=()).run(retry_review=audit())
    assert outcome.draft and outcome.status == "human_review"
    assert outcome.ranking.rationale.endswith(reason)
    assert News(declined=True, reason=reason, objection="other").run(
        retry_review=audit()).status == "skipped"


@pytest.mark.parametrize("reason", [
    "Уже опубликовано в канале.", "После повторной оценки обнаружен повтор сообщения.",
    "Новость уже опубликована.", "Сюжет уже вышел в нашем канале.",
    "При повторной проверке это дубль.", "Сюжет уже выходил в канале.",
    "При повторном отборе нет новизны.", "Повторная публикация прежней истории.",
    "При повторной оценке факт не подтверждён.", "После повторного разбора это реклама.",
])
def test_review_intro_does_not_erase_a_separate_objection(reason):
    outcome = News(declined=True, reason=reason).run(retry_review=audit())
    assert outcome.status == "skipped" and not outcome.claims


def test_missing_brief_repair_is_fresh_and_does_not_raise_confidence_or_switch_category():
    prior = reject("culture").model_copy(update={"should_process": True, "confidence": .55})
    news = News(unsupported=())
    result = EditorialPipeline(news, city_profile=PROFILE, repair_selection_for=prior).run(
        city="belgrade", documents=(DOC,), now=NOW, recent_publications=[])
    prompt = news.requests[0][1]
    assert prompt["selection_retry_category"] == "culture" and prompt["correction"]
    assert result.draft and result.confidence == .55 and result.status == "human_review"
    changed = News(category="sport")
    different = EditorialPipeline(changed, city_profile=PROFILE, repair_selection_for=prior).run(
        city="belgrade", documents=(DOC,), now=NOW, recent_publications=[])
    assert different.reason == "selection_rubric_mismatch" and not different.claims


@pytest.mark.parametrize("invalid", [
    {"article_sha256": None}, {"reader_case": None}, {"reviewed_category": "sport"},
    {"reviewed_at": NOW + timedelta(minutes=1)}, {"profile_sha256": "a" * 64},
    {"policy_issues": ("rubric_not_identified",)}, {"copied_post_id": "71"},
])
def test_stale_formal_or_wrong_review_cannot_override_a_refusal(invalid):
    result = News(declined=True).run(retry_review=audit().model_copy(update=invalid))
    assert result.status == "skipped"


def test_changed_article_and_outside_city_cannot_borrow_local_connection():
    news = News(declined=True)
    assert news.run(DOC.model_copy(update={"body": DOC.body + " Izmena."}),
                    retry_review=audit()).status == "skipped"
    elsewhere = MAIN.replace("Beogradu", "Novom Sadu")
    doc = DOC.model_copy(update={"body": elsewhere})
    review = audit(doc, evidence_refs=[dict(source_id=doc.source_id, url=doc.url, quote=elsewhere)])
    assert news.run(doc, retry_review=review).status == "skipped"
