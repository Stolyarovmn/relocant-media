"""Начало ежедневного графика требует совпадения дня и часов в обоих текстах."""
import json
from datetime import UTC, datetime

import pytest
from test_independent_reviews import Provider, documents, media_package

from relocant_media.ai.review_repair import review_with_repairs
from relocant_media.ai.road_work_context import restore_daily_start
from relocant_media.domain.freshness import draft_date_reason

QUOTE = ("Od nedelje, 13. septembra, na snazi je izmenjen režim saobraćaja "
         "u gradu, koji važi svakog dana od 8.00 do 18.00.")
FACT = ("С воскресенья, 13 сентября, в городе действует особый режим движения "
        "ежедневно с 8:00 до 18:00.")
TEXT = "В городе изменили режим движения.\n\nКогда: Ежедневно с 8:00 до 18:00."


def notice(*, body=TEXT, quote=QUOTE, fact=FACT, source=QUOTE):
    p = media_package()
    values = {"title": "Izmena režima", "body": source, "published_at_precision": "instant",
              "published_at": datetime(2026, 9, 12, 23, tzinfo=UTC)}
    doc = p.event.documents[0].model_copy(update=values)
    claim = p.outcome.claims.claims[0]
    ref = claim.citations[0].model_copy(update={"quote": quote})
    claim = claim.model_copy(update={"text": fact, "citations": (ref,), "material": True})
    outcome = p.outcome.model_copy(update={
        "claims": p.outcome.claims.model_copy(update={"claims": (claim,)}),
        "ranking": p.outcome.ranking.model_copy(update={"category": "transport"}),
        "draft": p.outcome.draft.model_copy(update={"title": "[тестовый запуск] Новый режим",
                                                   "body": body, "claim_ids": (claim.claim_id,)}),
    })
    return p.model_copy(update={
        "outcome": outcome, "evidence": p.evidence.model_copy(update=values),
        "event": p.event.model_copy(update={"documents": (doc,)}),
    })


def test_start_precedes_independent_reviews_and_never_grants_approval():
    p = notice()
    provider = Provider()
    provider.responses[0].update(verdict="hold", flags=["Требуется повторная проверка"])
    audit = []
    result = review_with_repairs(p, provider, lambda: documents(p), audit=audit.append,
                                 max_repairs=1)
    assert p.outcome.draft.body == TEXT
    assert draft_date_reason(p.outcome.draft.title, TEXT)
    assert result.outcome.draft.body == TEXT.replace("Ежедневно", "С 13 сентября ежедневно")
    assert not draft_date_reason(result.outcome.draft.title, result.outcome.draft.body)
    assert result.outcome.claims == p.outcome.claims
    assert result.reviews[0].verdict == "hold"
    assert any(r.get("reason") == "verified_daily_start_restored" for r in audit)
    assert [c["task"] for c in provider.calls] == ["independent_facts", "independent_utility"]
    assert all(json.loads(c["prompt"])["package"]["outcome"]["draft"]["body"]
               == result.outcome.draft.body for c in provider.calls)


@pytest.mark.parametrize("change", [
    {"source": QUOTE + QUOTE}, {"source": "Nema podataka."},
    {"fact": FACT.replace("13 сентября", "14 сентября")},
    {"fact": FACT.replace("действует", "не действует")},
    {"fact": FACT.replace("18:00", "19:00")},
    {"body": TEXT.replace("8:00 до", "9:00 до")}, {"body": TEXT + "\nКогда: с 7:00 до 8:00"},
    {"body": "12 сентября. " + TEXT}, {"body": TEXT + " Завтра будут изменения."},
    *[{"quote": variant, "source": variant} for variant in (
        QUOTE.replace("nedelje", "srede"), QUOTE.replace("13.", "12."),
        QUOTE.replace("13. septembra,", ""), QUOTE.replace("8.00", "7.00"),
        QUOTE.replace("u gradu", "u gradu osim nedelje"))],
])
def test_no_inferred_or_ambiguous_schedule(change):
    p = notice(**change)
    assert restore_daily_start(p.outcome.draft, documents(p)[0], p.outcome.claims,
                               set(p.outcome.draft.claim_ids)) is None


def test_start_requires_the_verified_claim_used_by_the_draft():
    p = notice()
    assert restore_daily_start(p.outcome.draft, documents(p)[0], p.outcome.claims, set()) is None
