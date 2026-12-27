from datetime import UTC, datetime, timedelta

import pytest
from test_editorial_pipeline import _claims

from relocant_media.ai.claim_scope import route_draft
from relocant_media.ai.models import RussianDraft
from relocant_media.domain.draft_language import draft_language_reason, normalize_road_terms
from relocant_media.ops import actions_runtime as runtime


@pytest.mark.parametrize("case", [
    "verified", "unsupported", "unrelated", "unused", "category", "quotation", "link",
])
def test_club_spelling_before_review_preserves_original_claim(case):
    quote = "Olimpijakos vodi na tabeli." if case != "unrelated" else "Olimpijakosa nema."
    claims = _claims(quote)
    original = "В Евролиге «Олимпијакос» идёт первым."
    if case == "quotation":
        original = "Он сказал «Олимпијакос идёт первым»."
    elif case == "link":
        original = "Сайт https://example.rs/«Олимпијакос»"
    draft = RussianDraft(title="Итоги тура", body=original,
                         claim_ids=("c9" if case == "unused" else "c1",))
    fixed = route_draft(draft, claims, set() if case == "unsupported" else {"c1"},
                        "city" if case == "category" else "sport")
    assert claims.claims[0].citations[0].quote == quote
    if case == "verified":
        assert fixed.body == "В Евролиге «Олимпиакос» идёт первым."
        assert fixed.claim_ids == draft.claim_ids and draft.body == original
        assert not draft_language_reason(fixed.title, fixed.body)
    else:
        assert fixed == draft


@pytest.mark.parametrize("case", ["valid", "category", "unused", "unverified", "quoted",
                                  "unrelated", "link", "unknown"])
def test_verified_road_terms(case):
    claims = _claims()
    claim = claims.claims[0]
    quote = "Iz Valjeva kroz Mislođin. Mogućnost pojave magle na putevima."
    if case == "unrelated":
        quote = "U centru je otvorena izložba slika magle."
    ref = claim.citations[0].model_copy(update={"quote": quote})
    claims = claims.model_copy(update={"claims": (claim.model_copy(update={"citations": (ref,)}),)})
    body = "Из Ваљево через Мислођин на дорогу «Милош Велики». Предупредили о возможной magle."
    if case == "quoted":
        body = "Сообщение «Водителей предупредили о магле на дороге из Ваљево»."
    elif case == "link":
        body = "На сайте https://example.rs/Ваљево и в канале @Ваљево."
    elif case == "unknown":
        body = "На дороге из Ваљевска."
    draft = RussianDraft(title="Ограничение движения", body=body,
                         claim_ids=("c9" if case == "unused" else claim.claim_id,))
    fixed = route_draft(draft, claims, set() if case == "unverified" else {claim.claim_id},
                        "city" if case == "category" else "transport")
    if case != "valid":
        assert fixed == draft
        return
    assert fixed.body == ("Из Валево через Мислоджин на дорогу «Милош Велики». "
                          "Предупредили о возможном тумане.")
    assert not draft_language_reason(fixed.title, fixed.body)
    assert fixed.claim_ids == draft.claim_ids and claims.claims[0].citations[0].quote == quote


@pytest.mark.parametrize("text,expected", [
    ("На мостах предупреждают о магле.", "На мостах предупреждают о тумане."),
    ("Из-за маглы видимость хуже.", "Из-за тумана видимость хуже."),
    ("О возможной магле на дороге", "О возможном тумане на дороге"),
    ("Водителей предупредили о magli.", "Водителей предупредили о тумане."),
])
def test_road_warning_uses_russian_inflection(text, expected):
    assert draft_language_reason("Вниманию водителей", text)
    assert normalize_road_terms(text, set(), fog=False) == text
    assert normalize_road_terms(text, set(), fog=True) == expected


def between(now):
    return dict(last_editorial_at=(now - timedelta(minutes=9)).isoformat(),
                last_intake_ok_at=(now - timedelta(minutes=4)).isoformat(),
                queue_pass_pending=False, last_exit_code=0, last_cycle={"ai_calls": []})


@pytest.mark.parametrize("case", ["free", "early", "old", "late", "pending", "series",
                                  "missing", "used", "failed", "stale", "unknown",
                                  "cooldown", "short", "daily"])
def test_early_retry_window(case):
    now = datetime.now(UTC)
    state = between(now)
    if case in ("early", "old", "late"):
        delta = {"early": 4, "old": 31, "late": 20}[case]
        state["last_editorial_at"] = (now - timedelta(minutes=delta)).isoformat()
        state["last_intake_ok_at"] = now.isoformat()
    elif case == "pending":
        state["queue_pass_pending"] = True
    elif case == "series":
        state["queue_series"] = {"done": 1}
    elif case == "missing":
        del state["last_intake_ok_at"]
    elif case == "used":
        state["draft_recheck_for"] = state["last_editorial_at"]
    elif case == "failed":
        state["last_exit_code"] = 1
    elif case == "stale":
        state["last_intake_ok_at"] = state["last_editorial_at"]
    elif case in ("unknown", "cooldown", "short", "daily"):
        state["last_cycle"]["ai_calls"] = [{"error_phase": "http_error_429"}]
        if case != "unknown":
            state["last_quota_observation"] = {
                "verified_at": state["last_editorial_at"],
                "reports": [{"retry_seconds": 600 if case == "cooldown" else 12,
                             "limits": [{"period": "day" if case == "daily" else "minute"}]}]}
    assert runtime._draft_window(state, now) is (case in {"free", "short"})
