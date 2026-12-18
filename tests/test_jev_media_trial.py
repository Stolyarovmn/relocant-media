"""Разовый запуск Jev не читает рабочие данные и не сохраняет новости."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from relocant_media.ai import jev_media
from relocant_media.collectors.base import RawItem
from relocant_media.ops import jev_media_trial as trial


def test_only_manual_action_can_request_media():
    workflow = yaml.load(Path(".github/workflows/jev-smoke.yml").read_text(encoding="utf-8"),
                         Loader=yaml.BaseLoader)
    flag = workflow["on"]["workflow_dispatch"]["inputs"]["media_trial"]
    assert flag["default"] == "false" and flag["type"] == "boolean"
    step = next(s for s in workflow["jobs"]["smoke"]["steps"]
                if "jev_media_trial" in s.get("run", ""))
    assert step["if"] == "github.event_name == 'workflow_dispatch' && inputs.media_trial"
    assert workflow["permissions"] == {"contents": "read"}
    assert [k for k, v in step["env"].items() if "secrets." in v] == ["TYPESAFE_API_KEY"]


@pytest.mark.asyncio
async def test_trial_inactive_without_existing_switch_and_key(monkeypatch):
    monkeypatch.setattr(trial, "load_source_registry", lambda _: pytest.fail("unexpected feed"))
    monkeypatch.setenv("JEV_ENABLED", "false")
    assert (await trial.trial())["status"] == "disabled"
    monkeypatch.setenv("JEV_ENABLED", "true")
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    assert (await trial.trial())["status"] == "missing_api_key"


@pytest.mark.asyncio
async def test_media_whitelist_clipping_pair_coverage_and_safe_logs(monkeypatch):
    monkeypatch.setenv("JEV_ENABLED", "true")
    monkeypatch.setenv("TYPESAFE_API_KEY", "dummy")
    source = next(s for s in trial.load_source_registry(Path("cities/belgrade/sources"))
                  if s.id == "media_danas")
    assert not trial._approved(source.model_copy(update={"ownership": "community"}))
    risky = source.policy.model_copy(update={"high_risk": True})
    assert not trial._approved(source.model_copy(update={"policy": risky}))
    assert not trial._approved(source.model_copy(update={"id": "another_media"}))
    visited = []

    class Collector:
        def __init__(self, source, client):
            visited.append(source.id)
            self.source = source

        async def _entries(self):
            return [RawItem(self.source.id, str(i), "https://example.org/private",
                            "Title " + str(i) * 200, "Body a@b.rs https://a.rs " + "b" * 500,
                            datetime.now(UTC)) for i in range(10)]

        async def _collect_article(self, url, entry, *, require_page):
            assert require_page
            return entry

    def request(state, questions, *, model_id):
        assert model_id == "jev-1.16.0"
        assert len(state["news"]) == 24
        assert len(questions) == 6 * 24 + 2 * 276 + 18
        assert all(set(s) == {"title", "lead"} for s in state["news"])
        assert all(len(s["title"]) <= 160 and len(s["lead"]) <= 280 for s in state["news"])
        assert "https" not in json.dumps(state) and "a@b.rs" not in json.dumps(state)
        assert "news[0] and news[11]" in questions["repeat_10"]["instructions"]
        assert "news[22] and news[23]" in questions["update_275"]["instructions"]
        # Условия проверки продления одинаковы для контроля и реальных пар.
        for field in ("repeat", "update"):
            control = questions[field + "_test2"]["instructions"]
            actual = questions[field + "_1"]["instructions"]
            assert control.replace("controls[", "news[") == actual and "end time" in actual
        yes = {"scope_positive", "change_positive", "detour", "repeat_test1", "update_test2",
               "noise_statement", "politics_statement", "city_concert"}
        return {"status": "ok", "model": model_id, "input_tokens": 8, "output_tokens": 4,
                "duration_ms": 20,
                "probabilities": {k: 0.9 if k in yes else 0.1 for k in questions}}

    monkeypatch.setattr(trial, "VenueFeedCollector", Collector)
    monkeypatch.setattr(jev_media, "_request", request)
    result = await trial.trial()
    assert result["pairs"] == 276 and result["repeats"] == 0
    assert set(visited) == trial._FEEDS and result["sources"] == 4
    assert result["controls_passed"] == 18
    assert "Body" not in json.dumps(result) and "dummy" not in json.dumps(result)


def test_bad_sample_or_provider_does_not_leak_text(monkeypatch):
    monkeypatch.setattr(jev_media, "_request",
                        lambda *a, **kw: {"status": "unavailable", "raw": "secret"})
    assert trial._evaluate([]) == {"status": "insufficient_sample"}
    assert trial._evaluate([{}] * 25) == {"status": "insufficient_sample"}
    result = trial._evaluate([{}] * 2)
    assert result["status"] == "unavailable" and "secret" not in json.dumps(result)
