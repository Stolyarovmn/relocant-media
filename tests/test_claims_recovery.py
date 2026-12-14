"""Один повтор оценки или извлечения фактов без перезапуска материала."""

import json
import subprocess

import pytest
from test_editorial_pipeline import _claims, _document, _draft, _ranking, _verification

from relocant_media.ai.gemini_process import GeminiWorkerError, IsolatedGeminiProvider
from relocant_media.ai.pipeline import EditorialPipeline
from relocant_media.ai.public_cache import PublicPreparationCache
from relocant_media.ops.actions_runtime import _queue_decision, _schedule_queue
from relocant_media.ops.server_cycle import ServerAI


def _server(tmp_path, monkeypatch, results, *, enabled=True, rank=False):
    requests = []

    def worker(argv, **kwargs):
        request = json.loads(kwargs["input"])
        requests.append(request)
        result = next(results)
        if isinstance(result, tuple):
            phase, transient = result
            return subprocess.CompletedProcess(argv, 1, json.dumps({
                "error_type": "GeminiHTTPRejected", "transient_http": transient,
            }), json.dumps({"phase": phase}))
        output = json.dumps({"output": result.model_dump_json()})
        return subprocess.CompletedProcess(argv, 0, output)

    monkeypatch.setattr(subprocess, "run", worker)
    server = ServerAI(
        IsolatedGeminiProvider("offline", model="one"), provider_name="gemini", model_id="one",
        audit_path=tmp_path / "ai-calls.jsonl", allow_claims_recovery=enabled,
        allow_rank_recovery=rank,
    )
    cached = PublicPreparationCache(server, tmp_path / "cache", model_id="one",
                                    public_news_only=True)
    return server, requests, EditorialPipeline(cached)


_TRANSIENT = ("http_error_5xx", True)


def test_first_ranking_reuses_evidence_and_preserves_review(tmp_path, monkeypatch):
    server, requests, pipeline = _server(tmp_path, monkeypatch, iter([
        _TRANSIENT, _ranking(), _claims(), _verification(), _draft(),
    ]), rank=True)
    outcome = pipeline.run(city="belgrade", documents=(_document(),))
    assert outcome.verification == _verification()
    assert [r["task"] for r in requests] == ["rank", "rank", "claims", "verify", "draft"]
    assert requests[0]["prompt"] == requests[1]["prompt"]
    assert server.rank_recovery.validated and not server.claims_recovery
    calls = [json.loads(line) for line in server.audit_path.read_text().splitlines()]
    assert calls[0]["occurred_at"] == server.rank_recovery.failed_at
    report = _report(calls[0]["occurred_at"])
    report["recovered_rank_at"] = report.pop("recovered_claims_at")
    report.update(first_attempts={"started": 1}, remaining_eligible_count=20)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    state = {"last_editorial_at": calls[-1]["occurred_at"]}
    diagnostics = {}
    assert _schedule_queue(state, tmp_path, queue_only=False, calls=calls, quota=None,
                           diagnostics=diagnostics) == (True, "queue_pressure_after_recovery")
    assert state["queue_series"]["isolated"] and diagnostics["rank_recovered"]
    assert calls[0]["status"] == "failed" and len(calls) == 5


@pytest.mark.parametrize("steps,flags", [
    ([_TRANSIENT, _TRANSIENT], {}),
    ([_TRANSIENT, _ranking(), _TRANSIENT], {}),
    ([_TRANSIENT], {"reader_report": True}),
    ([_TRANSIENT], {"evergreen": True}),
    ([("http_error_429", True)], {}),
    ([("http_error_5xx", False)], {}),
])
def test_no_third_call_or_second_recovery(tmp_path, monkeypatch, steps, flags):
    server, requests, pipeline = _server(tmp_path, monkeypatch, iter(steps), rank=True)
    with pytest.raises(GeminiWorkerError):
        pipeline.run(city="belgrade", documents=(_document(),), **flags)
    assert len(requests) == len(steps)
    assert not server.claims_recovery
    assert bool(server.rank_recovery and server.rank_recovery.validated) == (len(steps) == 3)


@pytest.mark.parametrize("problem", [
    "task", "model", "provider", "overlap", "another_error", "truncated", "duplicate",
    "earlier_failure", "other_recovery", "quota", "no_progress", "no_material",
])
def test_rank_recovery_does_not_mask_failures(tmp_path, problem):
    stamp = "2026-12-13T16:32:35+00:00"
    report = _report(stamp)
    report["recovered_rank_at"] = report.pop("recovered_claims_at")
    report.update(first_attempts={"started": 1}, remaining_eligible_count=20)
    failed = dict(provider="gemini", model="one", task="rank", occurred_at=stamp,
                  duration_seconds=1.796, status="failed", error_phase="http_error_5xx")
    ok = dict(provider="gemini", model="one", task="rank", status="completed",
              occurred_at="2026-12-13T16:32:38+00:00")
    calls = [failed, ok]
    if problem in ("task", "model", "provider"):
        ok[problem] = "other"
    elif problem == "overlap":
        ok["occurred_at"] = "2026-12-13T16:32:36+00:00"
    elif problem == "another_error":
        calls.append({**failed, "occurred_at": "2026-12-13T16:32:40+00:00"})
    elif problem == "truncated":
        calls.extend([ok] * 198)
    elif problem == "duplicate":
        calls.append(failed)
    elif problem == "earlier_failure":
        calls.insert(0, {**failed, "occurred_at": "2026-12-13T16:32:33+00:00"})
    elif problem == "other_recovery":
        report["recovered_claims_at"] = stamp
    elif problem == "quota":
        failed["quota"] = {"retry_seconds": 20}
    elif problem == "no_progress":
        report["first_attempts"]["started"] = 0
    elif problem == "no_material":
        report["processed_raw_item_ids"] = []
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    state = {"last_editorial_at": stamp}
    pending, _ = _schedule_queue(state, tmp_path, queue_only=False, calls=calls, quota=None)
    assert not pending and "queue_series" not in state


def _report(stamp):
    return {"status": "PRIMARY_PARTIAL", "processed_raw_item_ids": [7],
            "processing_errors": [], "recovered_claims_at": stamp,
            "remaining_eligible_count": 5, "gpt_deferred_count": 0}


def test_same_claims_request_is_recovered_audited_and_verified(tmp_path, monkeypatch):
    server, requests, pipeline = _server(tmp_path, monkeypatch, iter([
        _ranking(), _TRANSIENT, _claims(), _verification(), _draft(),
    ]))
    result = pipeline.run(city="belgrade", documents=(_document(),))
    assert result.verification == _verification()
    assert [r["task"] for r in requests] == ["rank", "claims", "claims", "verify", "draft"]
    assert requests[1]["prompt"] == requests[2]["prompt"]
    assert server.claims_recovery.grounded
    calls = [json.loads(line) for line in server.audit_path.read_text().splitlines()]
    assert [c["status"] for c in calls].count("failed") == 1
    assert calls[1]["occurred_at"] == server.claims_recovery.failed_at
    report = _report(server.claims_recovery.failed_at)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert _queue_decision(tmp_path, calls=calls) == (True, "recovered_claims_5xx")


def test_recovered_text_without_real_quotes_stays_blocked(tmp_path, monkeypatch):
    server, requests, pipeline = _server(tmp_path, monkeypatch, iter([
        _ranking(), _TRANSIENT, _claims("Неверная цитата"),
    ]))
    result = pipeline.run(city="belgrade", documents=(_document(),))
    assert result.reason == "ungrounded_citation"
    assert not server.claims_recovery.grounded
    assert [r["task"] for r in requests] == ["rank", "claims", "claims"]


def test_earlier_provider_error_disables_claims_retry(tmp_path, monkeypatch):
    server, requests, pipeline = _server(tmp_path, monkeypatch, iter([
        ("http_error_429", False), _ranking(), _TRANSIENT,
    ]))
    for _ in range(2):
        with pytest.raises(GeminiWorkerError):
            pipeline.run(city="belgrade", documents=(_document(),))
    assert server.claims_recovery is None
    assert [r["task"] for r in requests] == ["rank", "rank", "claims"]


@pytest.mark.parametrize("steps,enabled", [
    ([_TRANSIENT], True),
    ([_ranking(), _TRANSIENT], False),
    ([_ranking(), ("http_error_429", True)], True),
    ([_ranking(), ("http_error_5xx", False)], True),
    ([_ranking(), ("http_error_5xx", 1)], True),
    ([_ranking(), _TRANSIENT, _TRANSIENT], True),
    ([_ranking(), _claims("Ошибка"), _TRANSIENT], True),
])
def test_no_third_request_or_retry_on_other_failure(tmp_path, monkeypatch, steps, enabled):
    server, requests, pipeline = _server(tmp_path, monkeypatch, iter(steps), enabled=enabled)
    with pytest.raises(GeminiWorkerError):
        pipeline.run(city="belgrade", documents=(_document(),))
    assert len(requests) == len(steps)
    assert not server.claims_recovery or not server.claims_recovery.grounded


@pytest.mark.parametrize("problem", [
    "unmarked", "stamp", "intervening", "model", "task", "provider", "overlap", "multiple",
    "missing", "truncated", "no_material", "error", "quota", "small", "slow", "intake", "queue",
    "reserve_failure",
])
def test_recovery_requires_exact_call_pair_and_clean_cycle(tmp_path, problem):
    stamp = "2026-12-13T16:32:35+00:00"
    report = _report(stamp)
    failed = dict(provider="gemini", model="one", task="claims", occurred_at=stamp,
                  duration_seconds=1.796, status="failed", error_phase="http_error_5xx")
    ok = dict(provider="gemini", model="one", task="claims", status="completed",
              occurred_at="2026-12-13T16:32:38+00:00")
    calls = [failed, ok]
    if problem == "unmarked":
        report.pop("recovered_claims_at")
    elif problem == "stamp":
        report["recovered_claims_at"] = ok["occurred_at"]
    elif problem == "intervening":
        calls.insert(1, {**ok, "task": "rank"})
    elif problem in ("model", "task", "provider"):
        ok[problem] = "other"
    elif problem == "overlap":
        ok["occurred_at"] = stamp
    elif problem == "multiple":
        calls.append(failed)
    elif problem == "missing":
        calls = []
    elif problem == "truncated":
        calls.extend([ok] * 198)
    elif problem == "no_material":
        report["processed_raw_item_ids"] = []
    elif problem == "error":
        report["processing_errors"] = [dict(raw_item_id=8, scope="material_format",
                                            error_type="StructuredOutputError")]
    elif problem == "quota":
        report["quota_deferred_count"] = 1
    elif problem == "small":
        report.update(remaining_eligible_count=4, remaining_local_deadline_count=1)
    elif problem == "slow":
        failed["duration_seconds"] = 11
        ok["occurred_at"] = "2026-12-13T16:32:48+00:00"
    elif problem == "intake":
        report["submissions_only"] = True
    elif problem == "queue":
        report["queue_only"] = True
    elif problem == "reserve_failure":
        report["hosted_gpt_fallback"] = {"status": "processed", "materials": [{"status": "failed"}]}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert not _queue_decision(tmp_path, calls=calls)[0]
