import json
from datetime import datetime
from typing import Any

import pytest
from pydantic import BaseModel
from test_bgsaobracaj_notices import PUBLISHED, SCHEDULE, ZONE

from relocant_media.ai.models import (
    ClaimSet,
    ClaimVerification,
    EditorialOutcome,
    EvidenceCitation,
    EvidenceDocument,
    ExtractedClaim,
    PublicationStatus,
    RankingResult,
    RussianDraft,
    VerificationResult,
)
from relocant_media.ai.pipeline import EditorialPipeline


class FakeProvider:
    def __init__(self, responses: dict[str, BaseModel]) -> None:
        self._responses = responses
        self.calls: list[str] = []

    def generate_json(
        self,
        *,
        task: str,
        system_instruction: str,
        prompt: str,
        response_schema: dict[str, Any],
    ) -> str:
        del system_instruction, prompt, response_schema
        self.calls.append(task)
        return self._responses[task].model_dump_json()


def _document() -> EvidenceDocument:
    return EvidenceDocument(
        source_id="city_beograd_news",
        url="https://www.beograd.rs/example.html",
        title="Servisna informacija",
        body="Bez vode će biti deo Zvezdare od 08 do 18 časova.",
    )


def _ranking(category: str = "utilities") -> RankingResult:
    return RankingResult(
        should_process=True,
        relevance=0.98,
        category=category,
        confidence=0.99,
        rationale="Useful city service information.",
    )


def _claims(quote: str | None = None) -> ClaimSet:
    return ClaimSet(
        claims=(
            ExtractedClaim(
                claim_id="c1",
                text="Deo Zvezdare biće bez vode od 08 do 18 časova.",
                material=True,
                citations=(
                    EvidenceCitation(
                        source_id="city_beograd_news",
                        url="https://www.beograd.rs/example.html",
                        quote=quote or "Bez vode će biti deo Zvezdare od 08 do 18 časova.",
                    ),
                ),
            ),
        )
    )


def _verification(supported: bool = True, confidence: float = 0.99) -> VerificationResult:
    return VerificationResult(
        claims=(
            ClaimVerification(
                claim_id="c1",
                supported=supported,
                confidence=confidence,
                reason="Directly stated by the source." if supported else "Not supported.",
            ),
        )
    )


def _draft() -> RussianDraft:
    return RussianDraft(
        title="На Звездаре временно отключат воду",
        body="Часть Звездары останется без воды с 08:00 до 18:00.",
        claim_ids=("c1",),
    )


def _run(provider: FakeProvider) -> EditorialOutcome:
    return EditorialPipeline(provider).run(city="belgrade", documents=(_document(),))


def test_verified_medium_risk_item_is_ready_at_high_confidence() -> None:
    provider = FakeProvider(
        {
            "rank": _ranking(),
            "claims": _claims(),
            "verify": _verification(),
            "draft": _draft(),
        }
    )

    result = _run(provider)

    assert result.status is PublicationStatus.READY
    assert result.draft is not None
    assert provider.calls == ["rank", "claims", "verify", "draft"]


def test_mixed_letters_fixed_before_review_without_another_model_call() -> None:
    draft = _draft().model_copy(update={"title": "В Белграде появились мурaлы",
                                        "body": "На шести стенах появились мурaлы."})
    provider = FakeProvider({"rank": _ranking(), "claims": _claims(),
                             "verify": _verification(), "draft": draft})
    result = _run(provider)
    assert result.draft == draft.model_copy(update={"title": "В Белграде появились муралы",
                                                     "body": "На шести стенах появились муралы."})
    assert provider.calls == ["rank", "claims", "verify", "draft"]


def test_only_empty_final_label_is_removed_before_review() -> None:
    for tail in ("\n\nОбъезд: 🚧", "\r\nГде: 📍\r\n", "\nКогда:   ",
                 "\nОбъезд: 🚧 через мост", "\nГде:\nУлица у моста", "\nЦена: 0",
                 "\nОбъезд: 🚧\nПодробности будут позже.", "\nОбъезд: —"):
        draft = _draft().model_copy(update={"body": _draft().body + tail})
        provider = FakeProvider({"rank": _ranking(), "claims": _claims(),
                                 "verify": _verification(), "draft": draft})
        result = _run(provider)
        assert result.draft == (_draft() if tail.strip() in {"Объезд: 🚧", "Где: 📍", "Когда:"}
                                else draft)
        assert provider.calls == ["rank", "claims", "verify", "draft"]


def test_high_risk_category_always_requires_human_review() -> None:
    provider = FakeProvider(
        {
            "rank": _ranking("immigration"),
            "claims": _claims(),
            "verify": _verification(),
            "draft": _draft(),
        }
    )

    result = _run(provider)

    assert result.status is PublicationStatus.HUMAN_REVIEW
    assert result.reason == "policy_requires_human_review"


def test_unsupported_material_claim_blocks_before_drafting() -> None:
    provider = FakeProvider(
        {
            "rank": _ranking("city"),
            "claims": _claims(),
            "verify": _verification(supported=False),
        }
    )

    result = _run(provider)

    assert result.status is PublicationStatus.BLOCKED
    assert result.reason == "unsupported_material_claim"
    assert result.draft is None
    assert provider.calls == ["rank", "claims", "verify"]


def test_fabricated_citation_blocks_before_verification() -> None:
    provider = FakeProvider(
        {
            "rank": _ranking("city"),
            "claims": _claims("Ovaj citat ne postoji u izvornom tekstu."),
        }
    )

    result = _run(provider)

    assert result.status is PublicationStatus.BLOCKED
    assert result.reason == "ungrounded_citation"
    assert provider.calls == ["rank", "claims", "claims"]


def test_misquoted_citation_is_retried_once_with_verbatim_instruction() -> None:
    class Retrying(FakeProvider):
        def generate_json(self, **kwargs: Any) -> str:
            if kwargs["task"] == "claims":
                self.prompts.append(kwargs["prompt"])
                self._responses["claims"] = (
                    _claims("Ovaj citat ne postoji.") if len(self.prompts) == 1 else _claims()
                )
            return super().generate_json(**kwargs)

        prompts: list[str] = []

    provider = Retrying(
        {"rank": _ranking("city"), "verify": _verification(), "draft": _draft()}
    )
    provider.prompts = []

    result = _run(provider)

    assert result.reason != "ungrounded_citation"
    assert provider.calls.count("claims") == 2
    assert "Ovaj citat ne postoji." in provider.prompts[1]


def test_ranking_can_skip_irrelevant_item_without_more_model_calls() -> None:
    ranking = RankingResult(
        should_process=False,
        relevance=0.05,
        category="other",
        confidence=0.99,
        rationale="Not locally useful.",
    )
    provider = FakeProvider({"rank": ranking})

    result = _run(provider)

    assert result.status is PublicationStatus.SKIPPED
    assert provider.calls == ["rank"]


def _rejected(relevance: float, category: str = "events", confidence: float = 0.9) -> RankingResult:
    return RankingResult(
        should_process=False, relevance=relevance, category=category, confidence=confidence,
        rationale="Ranker unsure whether this is a post.",
    )


def _borderline_provider(ranking: RankingResult) -> FakeProvider:
    return FakeProvider({
        "rank": ranking, "claims": _claims(), "verification": _verification(),
        "verify": _verification(), "draft": _draft(),
    })


def test_borderline_item_is_drafted_and_left_for_the_owner_instead_of_skipped() -> None:
    provider = _borderline_provider(_rejected(0.9, confidence=0.99))

    result = _run(provider)

    assert result.status is PublicationStatus.HUMAN_REVIEW
    assert result.reason == "borderline_relevance"
    assert result.draft is not None
    # Nothing is weakened: claims are still extracted and independently verified.
    assert provider.calls == ["rank", "claims", "verify", "draft"]


def test_borderline_item_with_an_unsupported_claim_is_still_blocked() -> None:
    provider = _borderline_provider(_rejected(0.9, confidence=0.99))
    provider._responses["verify"] = _verification(supported=False)

    assert _run(provider).status is PublicationStatus.BLOCKED


def test_clearly_irrelevant_or_unsure_or_high_risk_items_are_still_skipped() -> None:
    for ranking in (_rejected(0.3), _rejected(0.9, confidence=0.4), _rejected(0.95, "politics")):
        provider = _borderline_provider(ranking)
        assert _run(provider).status is PublicationStatus.SKIPPED
        assert provider.calls == ["rank"]


class _RecordingProvider(FakeProvider):
    def generate_json(self, *, task, system_instruction, prompt, response_schema):
        if task == "rank":
            self.rank_instruction = system_instruction
            self.rank_prompt = prompt
        if task == "draft":
            self.draft_instruction = system_instruction
            self.draft_prompt = json.loads(prompt)
        return super().generate_json(
            task=task, system_instruction=system_instruction, prompt=prompt,
            response_schema=response_schema,
        )


def test_evergreen_guides_are_ranked_by_lasting_value_not_news_timeliness() -> None:
    ranking = _rejected(0.2)
    provider = _RecordingProvider({"rank": ranking})
    EditorialPipeline(provider).run(city="belgrade", documents=(_document(),), evergreen=True)
    assert "official evergreen guide" in provider.rank_instruction
    assert "evergreen_guide" in provider.rank_prompt

    news = _RecordingProvider({"rank": ranking})
    EditorialPipeline(news).run(city="belgrade", documents=(_document(),))
    assert "evergreen" not in news.rank_instruction and "evergreen" not in news.rank_prompt


def test_draft_gets_overnight_schedule_without_changing_verified_claims() -> None:
    document = _document().model_copy(update={"body": SCHEDULE, "published_at": PUBLISHED})
    claims = _claims(SCHEDULE)
    provider = _RecordingProvider({
        "rank": _ranking("transport"), "claims": claims, "verify": _verification(),
        "draft": _draft(),
    })
    EditorialPipeline(provider).run(
        city="belgrade", documents=(document,), now=datetime(2026, 11, 23, 5, 19, tzinfo=ZONE),
    )
    assert provider.draft_prompt["claims"] == [claims.claims[0].model_dump(mode="json")]
    schedule = provider.draft_prompt["source_road_windows"][0]
    assert [entry["status"] for entry in schedule["windows"]] == [
        "ended", "ended", "active", "upcoming",
    ]
    assert "напечатанный интервал" in provider.draft_instruction


@pytest.mark.parametrize("body", [
    "Градоначелник је изјавио да ће радови крену током године.",
    "Кошаркаши Партизана победили су екипу Меге резултатом 94:79. Матч прошёл в Белграде.",
    "«Олимпијакос» встретится с «Партизаном». «Олимпијакос» лидирует в таблице.",
])
def test_serbian_draft_is_regenerated_once_in_russian(body: str) -> None:
    serbian = RussianDraft(
        title="Новости Белграда",
        body=body,
        claim_ids=("c1",),
    )

    class Redrafting(FakeProvider):
        drafts = 0

        def generate_json(self, **kwargs: Any) -> str:
            if kwargs["task"] == "draft":
                self.drafts += 1
                payload = json.loads(kwargs["prompt"])
                if self.drafts == 1 or "победили су" in body:
                    assert "untranslated_words" not in payload
                elif "Олимпијакос" in body:
                    assert payload["untranslated_words"] == ["Олимпијакос"]
                else:
                    assert "је" in payload["untranslated_words"]
                self._responses["draft"] = serbian if self.drafts == 1 else _draft()
            return super().generate_json(**kwargs)

    provider = Redrafting(
        {"rank": _ranking("city"), "claims": _claims(), "verify": _verification()}
    )

    result = _run(provider)

    assert provider.drafts == 2
    assert result.draft is not None
    assert result.draft.title == _draft().title


def test_claim_can_quote_exact_source_title_without_splicing_fields():
    from relocant_media.ai.pipeline import _citations_are_grounded, _ungrounded_quotes

    document = _document().model_copy(update={
        "title": "Planirana iskljucenja za 29. novembar 2026.",
    })
    claims = _claims(quote=document.title)
    assert _citations_are_grounded(claims, (document,))
    assert _ungrounded_quotes(claims, (document,)) == []
    for quote in ("30. novembar 2026.", document.title + " " + document.body):
        invalid = _claims(quote=quote)
        assert not _citations_are_grounded(invalid, (document,))
        assert _ungrounded_quotes(invalid, (document,)) == [quote]
    foreign = document.model_copy(update={"url": "https://www.beograd.rs/other.html"})
    assert not _citations_are_grounded(claims, (foreign,))
    assert _ungrounded_quotes(claims, (foreign,)) == [document.title]
