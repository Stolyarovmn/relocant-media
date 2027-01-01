"""Пауза провайдера не является попыткой подготовки очередной карточки."""

import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session
from test_gpt_fallback_service import NOW, package_for_request, seed_fallback

from relocant_media.ai import gemini_process as worker
from relocant_media.ai.model_roles import RoleRoutedProvider
from relocant_media.ai.openai_responses import OpenAIQuotaUnavailable, OpenAIResponsesProvider
from relocant_media.ingestion.persistence import sync_source
from relocant_media.ops import hosted_gpt_fallback, primary_cycle, server_cycle
from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services.gpt_fallback import (
    HostedSelection,
    build_hosted_requests,
    build_request,
    pending_gpt_ids,
    prior_quota_media,
)
from relocant_media.services.material_lifecycle import MATERIAL_TTL, lifecycle_state
from relocant_media.services.material_lifecycle_runtime import MaterialLifecycleRuntime
from relocant_media.services.package_import import import_package
from relocant_media.sources.registry import load_source_file
from relocant_media.storage.models import EditorialRun, RawItem
from relocant_media.storage.sqlite_schema import initialize_sqlite


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "local.sqlite3"
    initialize_sqlite(path)
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as session:
        raw, _ = seed_fallback(session)
        assert raw.id == 1
        session.execute(delete(SchedulerRun))
        session.commit()
    yield engine
    engine.dispose()


@pytest.mark.parametrize("case", [
    "late", "recovered", "invalid", "not_urgent", "too_late", "closed", "earlier", "unconfirmed",
    "crowded",
])
def test_late_quota_in_extra_pass_uses_only_free_places_in_first_packet(
        database, tmp_path, monkeypatch, case):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(primary_cycle, "datetime", Clock)
    with Session(database) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        stop = 57 if case == "crowded" else 22
        for i in range(2, stop):
            at = NOW - timedelta(minutes=stop + 23 - i)
            session.add(RawItem(id=i, source_id=media.id, external_id=f"late-{i}",
                title=f"Vest broj {i}", url=f"https://nova.rs/test/{i}/",
                body=f"Detalji sektora {i}", published_at=at, published_at_precision="instant",
                ingested_at=at))
            session.flush()
            lifecycle_state(session, i, now=at)
        session.commit()
    calls = []
    runtime = MaterialLifecycleRuntime(database, "belgrade", None, NOW, fallback_enabled=True,
        cooldown_remaining=lambda task: 60 if len(calls) == 10 and case != "recovered" else 0)
    left = {"not_urgent": 31, "too_late": 3}.get(case, 9)
    deadlines = {i: NOW + timedelta(minutes=left if i < 22 else 250) for i in range(2, stop)}

    def prepare(key):
        calls.append(key)
        if len(calls) not in (4, 9 if case == "earlier" else 10):
            return {"status": "skipped"}
        error = worker.GeminiWorkerError()
        if case != "unconfirmed":
            error.call_started_at = NOW.isoformat()
        error.phase = "http_error_5xx" if len(calls) == 4 else "http_error_429"
        raise error

    def choose(pool, n):
        if case == "crowded":
            pool = sorted(pool, key=lambda row: deadlines[row["raw_item_id"]])
        return pool[:n], {"status": "ranked", "submitted_count": len(pool) + int(case == "invalid"),
                          "selected_ids": [row["raw_item_id"] for row in pool[:n]],
                          "deferred_ids": [row["raw_item_id"] for row in pool[n:]]}

    report = primary_cycle.run_cycle(
        database, city="belgrade", output=tmp_path / "late", now=NOW,
        ingest=lambda: {"failures": 0, "queue_only": True, "queue_first": True},
        process=lambda key: runtime.process(key, prepare), limit=10, continue_on_error=True,
        newest_first=case == "crowded",
        preselect=choose, freshness_timezone="Europe/Belgrade", close_window=False,
        lifecycle_due=lambda: ([], set(deadlines) if case == "closed" and calls else {1}),
        first_attempt_deadlines=lambda: deadlines,
        offer_waiting_media=runtime.offer_waiting_media,
    )
    assert report["status"] == "PRIMARY_PARTIAL", report
    assert len(calls) == report["first_attempts"]["started"] == 10
    if case not in ("late", "crowded"):
        assert "quota_fallback_ids" not in report
        return
    offered = report["quota_fallback_ids"]
    assert len(offered) == 3 and set(offered).isdisjoint(calls)
    if case == "crowded":
        batch = report["batch_preselection"]
        assert len(batch["protected_ids"]) + batch["submitted_count"] == 30
        assert len(set(batch["deferred_ids"]) & set(range(2, 22))) == 5
        assert set(offered) <= set(range(2, 22))
    assert set(offered) <= set(report["batch_preselection"]["deferred_ids"])
    with Session(database) as session:
        packets = build_hosted_requests(
            session, now=NOW, cycle_id=report["run_id"], current_only=True,
            minimum_response_time=timedelta(minutes=5), selection=HostedSelection())
        assert len(packets) == 1
        assert {row["raw_item_id"] for row in packets[0]["candidates"]} == {
            calls[3], calls[9], *offered}
        for key in offered:
            state = lifecycle_state(session, key, now=NOW)
            assert state["attempts"] == state["fallback_attempts"] == 0


@pytest.mark.parametrize("problem", [
    "none", "mixed", "order", "busy", "disabled", "unconfirmed",
    "comparison", "bad_ids", "quota",
])
def test_error_stop_keeps_first_attempt_open_until_reserve_claim(
        database, tmp_path, monkeypatch, problem):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(primary_cycle, "datetime", Clock)
    with Session(database) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        for i in range(2, 14):
            at = NOW - timedelta(minutes=45 - i)
            session.add(RawItem(id=i, source_id=media.id, external_id=f"stop-{i}",
                title=f"Vest broj {i}", url=f"https://nova.rs/test/{i}/",
                body=f"Detalji sektora {i}", published_at=at, published_at_precision="instant",
                ingested_at=at))
            session.flush()
            lifecycle_state(session, i, now=at)
        session.commit()
    runtime = MaterialLifecycleRuntime(database, "belgrade", None, NOW,
        fallback_enabled=problem != "disabled", cooldown_remaining=lambda task: 0)
    deadlines = {i: NOW + timedelta(minutes=315+i) for i in range(2, 14)}
    calls = []

    def prepare(key):
        calls.append(key)
        if len(calls) <= 2:
            return {"status": "skipped"}
        error = worker.GeminiWorkerError()
        if problem != "unconfirmed":
            error.call_started_at = NOW.isoformat()
        error.phase = "http_error_429" if problem == "mixed" and len(calls) == 7 else (
            "http_error_5xx")
        raise error

    def choose(pool, n):
        if problem in ("comparison", "bad_ids", "quota"):
            return pool[:n], {
                "status": "fallback", "error_stage": "provider", "error_type": "GeminiWorkerError",
                "error_phase": "http_error_429" if problem == "quota" else "http_error_5xx",
                "selected_ids": [item["raw_item_id"] for item in pool[:n]],
                "deferred_ids": [item["raw_item_id"] for item in pool[n:]],
                "submitted_count": len(pool) + int(problem == "bad_ids"),
            }
        return pool[:n], {"status": "fallback" if problem == "order" else "ranked",
                          "deferred_ids": [row["raw_item_id"] for row in pool[n:]]}

    report = primary_cycle.run_cycle(
        database, city="belgrade", output=tmp_path / "tail", now=NOW,
        ingest=lambda: {"failures": 0}, process=lambda key: runtime.process(key, prepare),
        limit=10, continue_on_error=True, preselect=choose, freshness_timezone="Europe/Belgrade",
        lifecycle_due=lambda: ([], {1}), first_attempt_deadlines=lambda: deadlines,
        lifecycle_fallback_items=lambda: set(range(101, 106)) if problem == "busy" else set(),
        offer_error_media=lambda key: runtime.offer_waiting_media(key, primary_failed=True),
    )
    assert report["status"] == "PRIMARY_PARTIAL", report
    assert report["extension_stop"] == "errors" and report["extension_deferred_count"] == 3
    assert len(calls) == report["first_attempts"]["started"] == 7
    assert "quota_fallback_ids" not in report
    if problem not in ("none", "comparison"):
        assert "error_media_tail_count" not in report and "error_media_tail_ids" not in report
        return
    assert report.get("error_media_tail_count") == 3, report
    offered = report["error_media_tail_ids"]
    assert report["error_media_tail_count"] == len(offered) == 3
    assert offered == sorted(set(report["batch_preselection"]["full_review_ids"]) - set(calls))
    assert offered == report["lifecycle_fallback_ids"]
    fresh = report["outage_media_ids"]
    assert len(fresh) == 2
    assert fresh == sorted(report["batch_preselection"]["deferred_ids"], key=deadlines.get)
    assert set(fresh).isdisjoint(calls + offered)
    with Session(database) as session:
        packets = build_hosted_requests(
            session, now=NOW, cycle_id=report["run_id"], current_only=True,
            minimum_response_time=timedelta(minutes=5), selection=HostedSelection())
        assert [len(p["candidates"]) for p in packets] == [5, 3]
        assert [r["raw_item_id"] for p in packets for r in p["candidates"]] == calls[2:] + offered
        for key in offered:
            state = lifecycle_state(session, key, now=NOW)
            assert state["attempts"] == state["fallback_attempts"] == 0
            assert state["reason"] == "primary_5xx_pause"
            assert state["deadline_at"] == deadlines[key].isoformat()
    sweep = runtime.reconcile()
    assert set(offered) <= sweep.resumed_media_ids
    assert not set(offered).intersection(sweep.due_ids)
    assert all(sweep.first_attempt_deadlines[i] == deadlines[i] for i in offered)
    _check_primary_retry_release(database, report["run_id"], calls[2])


def _check_primary_retry_release(database, cycle_id, key):
    from relocant_media.ai.openai_responses import OpenAICycleBudgetExceeded

    used = [18]

    def exhausted(raw_id):
        assert raw_id == key
        used[0] = 24
        raise OpenAICycleBudgetExceeded("call_budget")

    result = run_hosted_fallback(database, cycle_id, prepare=exhausted, clock=lambda: NOW,
        check_access=lambda: None, can_start=lambda: True, model_calls=lambda: used[0])
    row, = result["materials"]
    assert row["retry_released"] and row["lifecycle_reason"] == "processing_error"
    assert row["call_offset"] == 18 and row["call_count"] == 6
    with Session(database) as session:
        state = lifecycle_state(session, key, now=NOW)
        assert state["next_action"] == "retry_prepare" and state["fallback_attempts"] == 0
        assert state["attempts"] == 1 and state.get("fallback_reply_lease") is None


def test_reserve_requires_complete_first_packet_and_exact_unstarted_tail():
    # №22723. После пяти проверенных ответов осталось три карточки без попытки.
    errors = [{"raw_item_id": i, "scope": "gemini_5xx"} for i in range(1, 6)]
    report = {"queue_only": True, "queue_first": True, "extension_stop": "errors",
              "error_media_tail_ids": [8, 9, 10], "processing_errors": errors}
    rows = [{"raw_item_id": i, "status": "human_review", "lifecycle_state": "waiting",
             "lifecycle_reason": "waiting_for_owner_review_preparation",
             "call_count": 4, "call_offset": 4 * (i - 1)} for i in range(1, 6)]
    check = hosted_gpt_fallback._confirmed_tail
    assert check(report, rows, [8, 9, 10], 20)
    for remaining in ([], [8, 9], [8, 9, 5], [8, 8, 10], [8, 9, 11]):
        assert not check(report, rows, remaining, 20)
    for change in ({"queue_first": False}, {"queue_only": False}, {"extension_stop": "quota"},
                   {"error_media_tail_ids": [8, 9]}, {"processing_errors": errors[:4]}):
        assert not check({**report, **change}, rows, [8, 9, 10], 20)
    for change in ({"call_offset": 6}, {"status": "failed"}, {"lifecycle_state": "processing"},
                   {"raw_item_id": 4}, {"call_count": 0}):
        assert not check(report, [{**rows[0], **change}, *rows[1:]], [8, 9, 10], 20)
    assert not check(report, rows, [8, 9, 10], 21)


def _seed_recheck(database, monkeypatch, *, comparison_failure=False):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(primary_cycle, "datetime", Clock)
    full = NOW - timedelta(minutes=15)
    with Session(database) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        for key in range(2, 26):
            at = full - timedelta(minutes=40-key)
            session.add(RawItem(id=key, source_id=media.id, external_id=f"item-{key}",
                title=f"Vest broj {key}", url=f"https://nova.rs/test/{key}/",
                body=f"Detalji sektora {key}", published_at=at, published_at_precision="instant",
                ingested_at=at))
            session.flush()
            lifecycle_state(session, key, now=at)
        first = primary_cycle.begin_window(session, city="belgrade", now=full)
        first.status = "partial"
        first.details = {**first.details, "run_id": first.id, "status": "PRIMARY_PARTIAL",
            "batch_preselection": {"status": "ranked", "submitted_count": 24,
                "selected_ids": [101, 102], "full_review_ids": [100, 101, 102],
                "deferred_ids": list(range(2, 24))}}
        if comparison_failure:
            first.details = {**first.details, "batch_preselection": {
                **first.details["batch_preselection"], "status": "fallback",
                "error_stage": "provider", "error_type": "GeminiWorkerError",
                "error_phase": "http_error_5xx"}}
        session.commit()
        return first.id, full


def test_five_interrupted_ranks_leave_a_single_reserve_for_other_media(
        database, tmp_path, monkeypatch):
    """№23112. Обычный сбор сравнил больше тем, чем проверочный проход."""
    from relocant_media.ops.actions_runtime import _schedule_queue, queue_pass_due

    origin, full = _seed_recheck(database, monkeypatch)
    runtime = MaterialLifecycleRuntime(database, "belgrade", None, NOW,
        fallback_enabled=True, cooldown_remaining=lambda task: 0)
    attempts = []
    failed = []

    def prepare(key):
        attempts.append(key)
        if 2 <= len(attempts) <= 6:
            return {"status": "skipped"}
        failed.append(key)
        error = worker.GeminiWorkerError()
        error.call_started_at = NOW.isoformat()
        error.phase = "http_error_5xx"
        raise error

    def choose(pool, n):
        ids = [row["raw_item_id"] for row in pool]
        assert len(ids) == 10
        return pool[:n], {"status": "ranked", "submitted_count": len(ids),
                          "selected_ids": ids[:n], "deferred_ids": ids[n:]}

    report = primary_cycle.run_cycle(
        database, city="belgrade", output=tmp_path / "recheck", now=NOW,
        ingest=lambda: {"failures": 0, "queue_only": True, "queue_first": True,
                        "queue_check": True},
        process=lambda key: runtime.process(key, prepare), limit=8, continue_on_error=True,
        close_window=False, refresh_until=True, extend_media=True, preselect=choose,
        freshness_timezone="Europe/Belgrade", lifecycle_due=lambda: ([], {1}),
        first_attempt_deadlines=lambda: {i: NOW + timedelta(minutes=300+i) for i in range(2, 26)},
        offer_error_media=lambda key: pytest.fail("Рано предлагать материал"),
    )
    assert report["status"] == "PRIMARY_PARTIAL", report
    assert len(attempts) == 10 and len(failed) == 5
    assert report["first_attempts"]["started"] == 10
    assert report["recheck_source_id"] == origin
    group = sorted(set(range(2, 24)).difference(attempts))[:10]
    assert report["recheck_spare_ids"] == group
    gemini = {"provider": "gemini", "task": "rank", "status": "completed"}
    calls = [{**gemini, "task": "batch_preselect"}, gemini, gemini]
    calls.extend({**gemini, "status": "failed", "error_phase": "http_error_5xx"}
                 if i in failed else gemini for i in attempts)
    calls.extend({**gemini, "provider": "openai"} for _ in range(6))
    rows = [{"raw_item_id": key, "call_offset": i, "call_count": 2 if i == 4 else 1,
             "status": "skipped", "reason": "ranking_rejected", "lifecycle_state": "blocked",
             "lifecycle_reason": "fallback_editorial_rejection"} for i, key in enumerate(failed)]
    hosted = {"materials": rows, "model_calls": 6, "status": "processed", "packet_sizes": [5]}
    report["hosted_gpt_fallback"] = hosted

    def schedule(data, trace, *, minutes=15, quota=None):
        state = {"last_editorial_at": full.isoformat(),
                 "finished_at": (full + timedelta(minutes=minutes)).isoformat(),
                 "queue_series": {"kind": "recheck", "done": 0, "full": full.isoformat()}}
        (tmp_path / "server-report.json").write_text(json.dumps(data))
        result = _schedule_queue(state, tmp_path, queue_only=True, calls=trace, quota=quota)
        return result, state

    for change in ({"recheck_spare_ids": [attempts[0]]}, {"recheck_spare_ids": [1, 1]},
                   {"queue_first": False}, {"remaining_eligible_count": 9},
                   {"extension_stop": "time"},
                   {"processing_errors": report["processing_errors"][:-1]},
                   {"hosted_gpt_fallback": {**hosted, "omitted": {"10": "reserve_stopped"}}},
                   {"hosted_gpt_fallback": {**hosted, "materials": rows[:-1]}}):
        assert not schedule({**report, **change}, calls)[0][0]
    assert not schedule(report, calls, quota={"reports": []})[0][0]
    assert not schedule(report, calls, minutes=18)[0][0]
    assert not schedule(report, calls[:-1])[0][0]
    assert not schedule(report, [*calls[:-1], {**calls[-1], "status": "failed"}])[0][0]
    assert not schedule(report, [*calls[:-1], {**calls[-1], "task": "draft"}])[0][0]
    held = {**rows[-1], "status": "human_review", "reason": "policy_requires_human_review",
            "lifecycle_state": "waiting", "call_count": 4,
            "lifecycle_reason": "waiting_for_owner_review_preparation"}
    mixed = {**hosted, "materials": [*rows[:-1], held], "model_calls": 8}
    trace = [*calls[:-1], *({**calls[-1], "task": t} for t in ("claims", "verify", "draft"))]
    assert schedule({**report, "hosted_gpt_fallback": mixed}, trace)[0][0]
    assert not schedule({**report, "hosted_gpt_fallback": mixed},
                        [*trace[:-2], {**trace[-2], "task": "claims"}, trace[-1]])[0][0]
    result, state = schedule(report, calls)
    assert result == (True, "reserve_after_recheck")
    target = state["queue_series"]["target"]
    assert target == [report["run_id"], *group]
    state.update(queue_pass_pending=True, last_intake_ok_at=NOW.isoformat())
    assert not queue_pass_due(state, full + timedelta(minutes=21))
    state["last_intake_ok_at"] = (NOW + timedelta(minutes=2)).isoformat()
    assert not queue_pass_due(state, NOW + timedelta(minutes=3))
    assert queue_pass_due(state, full + timedelta(minutes=24))
    assert not queue_pass_due(state, full + timedelta(minutes=25))
    assert not _schedule_queue(state, tmp_path, queue_only=True, calls=calls, quota=None)[0]
    claimed = []
    with pytest.raises(ValueError):
        server_cycle._reserve_window(database, tmp_path, target[0],
            target=[target[0], 24], offer_outage=claimed.append)
    assert claimed == []
    result = server_cycle._reserve_window(
        database, tmp_path / "reserve", target[0], target=target,
        offer_outage=lambda key: runtime.offer_waiting_media(key, primary_failed=True))
    assert result["reserve_from_outage"] and result["lifecycle_fallback_ids"] == group
    assert result["processed_raw_item_ids"] == []


@pytest.mark.parametrize("phase", ["http_error_5xx", "http_error_429"])
def test_failed_comparison_keeps_gemini_paused_and_hands_other_media_to_gpt(
        database, tmp_path, monkeypatch, phase):
    """№23158 и №23177. Полный и проверочный отбор прерваны до оценки тем."""
    from relocant_media.ops.actions_runtime import _schedule_queue

    origin, full = _seed_recheck(database, monkeypatch, comparison_failure=True)
    runtime = MaterialLifecycleRuntime(database, "belgrade", None, NOW,
        fallback_enabled=True, cooldown_remaining=lambda task: 0)

    def choose(pool, n):
        keys = [row["raw_item_id"] for row in pool]
        assert len(keys) == 10
        return pool[:n], {"status": "fallback", "error_stage": "provider",
                          "error_type": "GeminiWorkerError", "error_phase": phase,
                          "submitted_count": 10, "selected_ids": keys[:n], "deferred_ids": keys[n:],
                          **({"retry_block": "server_delay"} if phase == "http_error_5xx" else {})}

    report = primary_cycle.run_cycle(
        database, city="belgrade", output=tmp_path / "recheck", now=NOW,
        ingest=lambda: {"failures": 0, "queue_only": True, "queue_first": True,
                        "queue_check": True},
        process=lambda _: pytest.fail("Gemini остаётся на паузе"), limit=8, continue_on_error=True,
        close_window=False, refresh_until=True, extend_media=True, preselect=choose,
        freshness_timezone="Europe/Belgrade", lifecycle_due=lambda: ([], {1}),
        first_attempt_deadlines=lambda: {i: NOW + timedelta(minutes=300+i) for i in range(2, 26)},
        offer_error_media=lambda _: pytest.fail("До получения решений GPT захват запрещён"),
        offer_comparison_media=lambda i: runtime.offer_waiting_media(i, comparison_failed=True),
    )
    assert report["status"] == "PRIMARY_PARTIAL" and report["queue_recovery_paused"]
    offered = report["lifecycle_fallback_ids"]
    assert len(offered) == 10 and report["first_attempts"]["started"] == 0
    if phase == "http_error_429":
        assert "recheck_spare_ids" not in report and "quota_spare_ids" not in report
        return
    group = sorted(set(range(2, 24)).difference(offered))[:10]
    assert report["recheck_source_id"] == origin and report["recheck_spare_ids"] == group
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "failed",
              "error_phase": "http_error_5xx"}]
    rows = []
    policy = "separate_publication_approval_required"
    held = "selection_ungrounded_evidence"
    for key, (status, reason, state, code, sequence) in zip(offered, [
        ("human_review", held, "waiting", held, "rank rank"),
        *(("skipped", "ranking_rejected", "blocked", policy, "rank") for _ in range(3)),
        ("human_review", "policy_requires_human_review", "waiting",
         "waiting_for_owner_review_preparation", "rank rank claims verify draft"),
        ("skipped", "ranking_rejected", "blocked", policy, "rank rank"),
        ("human_review", held, "blocked", policy, "rank rank"),
        ("human_review", held, "waiting", held, "rank rank"),
        ("human_review", "selection_brief_missing", "blocked", policy, "rank rank"),
        ("blocked", "ungrounded_citation", "blocked", policy, "rank claims claims"),
    ], strict=True):
        tasks = sequence.split()
        rows.append({"raw_item_id": key, "call_offset": len(calls) - 1, "call_count": len(tasks),
                     "status": status, "reason": reason, "lifecycle_state": state,
                     "lifecycle_reason": code})
        calls.extend({"provider": "openai", "task": t, "status": "completed"} for t in tasks)
    assert len(calls) == 22
    hosted = {"status": "processed", "packet_sizes": [5, 5], "model_calls": 21, "materials": rows}
    report["hosted_gpt_fallback"] = hosted

    def schedule(data, trace, *, quota=None, minutes=15):
        state = {"last_editorial_at": full.isoformat(),
                 "finished_at": (full + timedelta(minutes=minutes)).isoformat(),
                 "queue_series": {"kind": "recheck", "done": 0, "full": full.isoformat()}}
        (tmp_path / "server-report.json").write_text(json.dumps(data))
        result = _schedule_queue(state, tmp_path, queue_only=True, calls=trace, quota=quota)
        return result, state

    for change in ({"comparison_fallback_count": 9}, {"lifecycle_fallback_ids": offered[:-1]},
                   {"recheck_spare_ids": offered[:1]}, {"processed_raw_item_ids": [1]},
                   {"first_attempts": {"started": 1}}, {"remaining_eligible_count": 19},
                   {"hosted_gpt_fallback": {**hosted, "stop_reason": "call_budget"}},
                   {"hosted_gpt_fallback": {**hosted, "omitted": {"5": "not_pending"}}}):
        assert not schedule({**report, **change}, calls)[0][0]
    assert not schedule(report, calls, quota={"reports": []})[0][0]
    assert not schedule(report, calls, minutes=18)[0][0]
    assert not schedule(report, calls[:-1])[0][0]
    for obj, key, wrong in (
        (calls[0], "error_phase", "http_error_429"), (calls[0], "task", "rank"),
        (calls[-1], "task", "verify"), (rows[0], "lifecycle_state", "processing"),
        (rows[1], "call_offset", 1), (rows[2], "raw_item_id", group[0]),
        (report["batch_preselection"], "error_phase", "http_error_429"),
    ):
        value = obj[key]
        obj[key] = wrong
        assert not schedule(report, calls)[0][0]
        obj[key] = value
    decision, state = schedule(report, calls)
    assert decision == (True, "reserve_after_recheck")
    target = state["queue_series"]["target"]
    assert target == [report["run_id"], *group]
    assert not set(group).intersection(offered)
    assert not _schedule_queue(state, tmp_path, queue_only=True, calls=calls, quota=None)[0]
    with Session(database) as session:
        prior = session.get(SchedulerRun, origin)
        original = prior.details
        prior.details = {**original, "batch_preselection": {
            **original["batch_preselection"], "error_phase": "http_error_429"}}
        session.commit()
        with pytest.raises(ValueError, match="отложенные темы"):
            server_cycle._reserve_window(database, tmp_path / "invalid", target[0], target=target,
                offer_outage=lambda _: pytest.fail("Запрещено менять список после проверки"))
        prior.details = original
        session.commit()
    result = server_cycle._reserve_window(
        database, tmp_path / "reserve", target[0], target=target,
        offer_outage=lambda key: runtime.offer_waiting_media(key, primary_failed=True))
    assert result["lifecycle_fallback_ids"] == group and result["processed_raw_item_ids"] == []


def test_large_queue_fills_only_free_slots_with_older_media():
    source = {"ownership": "media", "type": "news_media",
              "auto_publish": True, "high_risk": False}
    pool = [{"raw_item_id": i, "source": source} for i in range(1, 21)]
    deadlines = {i: NOW + timedelta(minutes=200 - i) for i in range(1, 21)}
    pool[19]["source"] = {**source, "auto_publish": False}
    pool[18]["source"] = {**source, "high_risk": True}
    pool[17]["source"] = {**source, "ownership": "official"}
    pool[16]["urgent_media"] = True
    deadlines[17] = NOW + timedelta(minutes=25)
    assert not primary_cycle._older_media(pool[:15], deadlines, NOW)
    keys = primary_cycle._older_media(pool, deadlines, NOW)
    assert keys[:2] == [16, 15]
    selected = primary_cycle._recovery_pool(pool, keys)
    assert len(selected) == 10
    assert {16, 15, 17, 18} <= {r["raw_item_id"] for r in selected}
    args = dict(occupied=set(range(1, 9)), review_at=NOW,
                review_budget=timedelta(minutes=5), early_count=0, older_media=keys)
    audit = {"status": "ranked", "deferred_ids": [*range(9, 21)]}
    extra = primary_cycle._media_extension(pool, audit, deadlines, **args)
    assert [r["raw_item_id"] for r in extra] == [17, 16]
    audit["deferred_ids"] = [19, 20, 9, 13, 14]
    extra = primary_cycle._media_extension(pool, audit, deadlines, **args)
    assert [r["raw_item_id"] for r in extra] == [14, 13]
    audit.update(status="fallback", error_stage="provider", error_type="GeminiWorkerError",
                 error_phase="http_error_429")
    assert not primary_cycle._media_extension(pool, audit, deadlines, **args)


def test_open_media_fill_last_slots_after_failed_comparison():
    # №23158. Восемь позиций уже заняты, включая два повтора и одну
    # защищённую тему. Сравнение остальных 29 завершилось ошибкой 5xx.
    source = {"ownership": "media", "type": "news_media",
              "auto_publish": True, "high_risk": False}
    pool = [{"raw_item_id": i, "source": source} for i in range(1, 30)]
    deadlines = {i: NOW + timedelta(minutes=220 - i) for i in range(1, 30)}
    pool[-1]["source"] = {**source, "high_risk": True}
    pool[-2]["source"] = {**source, "auto_publish": False}
    pool[-3]["source"] = {**source, "ownership": "official"}
    args = dict(occupied={101, 102, 103, 1, 2, 3, 4, 5}, review_at=NOW,
                review_budget=timedelta(minutes=5), early_count=0,
                older_media=primary_cycle._older_media(pool, deadlines, NOW))
    audit = {"status": "fallback", "error_stage": "provider", "error_type": "GeminiWorkerError",
             "error_phase": "http_error_5xx", "submitted_count": 29,
             "selected_ids": [1, 2, 3, 4, 5], "deferred_ids": list(range(6, 30))}
    extra = primary_cycle._media_extension(pool, audit, deadlines, **args)
    assert [r["raw_item_id"] for r in extra] == [26, 25]
    for change in ({"occupied": {101, 102, 103, 1, 2, 3, 4, 6}},
                   {"occupied": {101, 102, 1, 2, 3, 4, 5}}, {"older_media": []}):
        assert not primary_cycle._media_extension(pool, audit, deadlines, **{**args, **change})
    for change in ({"error_phase": "http_error_429"}, {"error_phase": "quota_cooldown"},
                   {"error_type": "ValueError"}, {"retry_reason": "http_error_5xx"},
                   {"submitted_count": 28}, {"selected_ids": [1, 2, 3, 4, 6]},
                   {"deferred_ids": [31, *range(7, 30)]}, {"error_stage": "validation"}):
        assert not primary_cycle._media_extension(pool, {**audit, **change}, deadlines, **args)
    deadlines[8] = NOW + timedelta(minutes=25)
    pool[7]["urgent_media"] = True
    extra = primary_cycle._media_extension(pool, audit, deadlines, **args)
    assert [r["raw_item_id"] for r in extra] == [8, 26]


def test_batch_quota_keeps_independent_selection_and_resumes_only_new_media(
        database, tmp_path, monkeypatch):
    from relocant_media.ops.actions_runtime import _schedule_queue
    from relocant_media.ops.queue_cadence import verified_quota_spares

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(primary_cycle, "datetime", Clock)
    monkeypatch.setattr(server_cycle, "datetime", Clock)
    with Session(database) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        for i in range(2, 32):
            at = NOW - timedelta(minutes=60-i)
            session.add(RawItem(id=i, source_id=media.id, external_id=f"mass-{i}",
                title=f"Vest broj {i}", url=f"https://nova.rs/test/{i}/",
                body=f"Detalji sektora {i}", published_at=at, published_at_precision="instant",
                ingested_at=at))
            session.flush()
            lifecycle_state(session, i, now=at)
        session.commit()
    runtime = MaterialLifecycleRuntime(database, "belgrade", None, NOW,
        fallback_enabled=True, cooldown_remaining=lambda task: 60)
    deadlines = {i: NOW + timedelta(minutes=300+i) for i in range(2, 32)}

    def choose(pool, n):
        keys = [r["raw_item_id"] for r in pool]
        return pool[:n], dict(status="fallback", error_stage="provider",
            error_phase="http_error_429", error_type="GeminiWorkerError",
            submitted_count=len(keys), selected_ids=keys[:n], deferred_ids=keys[n:])

    report = primary_cycle.run_cycle(
        database, city="belgrade", output=tmp_path / "main", now=NOW,
        ingest=lambda: {"failures": 0}, limit=8, extend_media=True,
        process=lambda i: runtime.process(i, lambda _: pytest.fail("Запрос на паузе")),
        lifecycle_due=lambda: ([], {1}), first_attempt_deadlines=lambda: deadlines,
        preselect=choose, offer_waiting_media=runtime.offer_waiting_media,
        freshness_timezone="Europe/Belgrade")
    assert report["status"] == "PRIMARY_PARTIAL", report
    ids = report["quota_fallback_ids"]
    assert len(ids) == 10
    assert report["batch_preselection"]["quota_screened"] >= 20
    assert len(report["quota_spare_ids"]) == 10
    assert set(ids).isdisjoint(report["quota_spare_ids"])
    # Как в №23998, четыре темы отсечены по сроку, перевод оставлен на проверке.
    calls = [dict(provider="gemini", task="batch_preselect", status="failed",
                  error_phase="http_error_429")]
    rows = []
    for i in ids[4:]:
        held = i == ids[4]
        tasks = (["rank", "claims", "verify", "draft", "independent_facts",
                  "independent_utility"] if held else ["rank"])
        rows.append(dict(raw_item_id=i, status="human_review" if held else "skipped",
            reason="draft_requires_russian_translation" if held else "ranking_rejected",
            lifecycle_state="waiting" if held else "blocked",
            lifecycle_reason="draft_requires_russian_translation" if held
            else "fallback_editorial_rejection", call_count=len(tasks), call_offset=len(calls)-1))
        calls.extend(dict(provider="openai", task=task, status="completed") for task in tasks)
    hosted = dict(status="processed", materials=rows, model_calls=len(calls)-1,
                  packet_sizes=[5, 1], omitted={str(i): "deadline" for i in ids[:4]})
    report["hosted_gpt_fallback"] = hosted
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": NOW.isoformat()}
    diag = {}
    assert _schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                           quota={"reports": []}, diagnostics=diag) == (
                               True, "reserve_after_batch_quota")
    target = [report["run_id"], *report["quota_spare_ids"]]
    assert ready["queue_series"]["target"] == target
    assert "settled_reserve" not in ready["queue_series"]
    assert diag["reserve_pending_count"] == 10
    for owner, field, value in (
        (report, "quota_spare_ids", [ids[0]]), (report, "queue_only", True),
        (report, "quota_fallback_count", 5), (hosted, "omitted", {}),
        (hosted, "status", "provider_quota_exceeded"), (hosted, "packet_sizes", [6]),
        (calls[0], "error_phase", "http_error_5xx"), (calls[0], "task", "rank"),
        (calls[-1], "status", "failed"), (rows[0], "call_offset", 1),
        (rows[0], "lifecycle_state", "processing"),
    ):
        old = owner.get(field)
        owner[field] = value
        assert verified_quota_spares(report, calls) is None
        owner[field] = old
    assert verified_quota_spares(report, calls) == target

    # №24048. После подтверждённых решений и остановки по бюджету
    # предпочтение получают оставшиеся четыре, а не новый набор из десяти.
    from relocant_media.ops.queue_cadence import reserve_target

    calls = calls[:1]
    rows = []
    for i, key in enumerate(ids[:6]):
        seq = (["rank", "claims", "verify", "draft", "independent_facts", "independent_utility"]
               if i < 3 else ["rank"])
        rows.append(dict(raw_item_id=key, status="human_review" if i < 3 else "skipped",
                         reason="draft_coverage_ungrounded" if i < 3 else "ranking_rejected",
                         lifecycle_state="blocked", settled_for_queue=True,
                         lifecycle_reason="draft_coverage_ungrounded" if i < 3
                         else "fallback_editorial_rejection",
                         call_count=len(seq), call_offset=len(calls)-1))
        calls.extend(dict(provider="openai", task=task, status="completed") for task in seq)
    rows[1].update(lifecycle_state="waiting", reason="selection_ungrounded_evidence",
                   lifecycle_reason="selection_ungrounded_evidence", settled_for_queue=False)
    rows[2].update(lifecycle_state="waiting", reason="draft_requires_russian_translation",
                   lifecycle_reason="draft_requires_russian_translation", settled_for_queue=False)
    hosted = dict(status="budget_or_provider_unavailable", stop_reason="call_budget",
                  model_calls=21, materials=rows, packet_sizes=[5, 5], not_started_count=4,
                  omitted={str(k): "reserve_stopped" for k in ids[6:]})
    stopped = {**report, "hosted_gpt_fallback": hosted}
    assert reserve_target(stopped, calls) == [report["run_id"], *ids[6:]]
    for field, value in (("omitted", {}), ("not_started_count", 3), ("packet_sizes", [5, 4]),
                         ("stop_reason", "time_budget"), ("model_calls", 22)):
        assert not reserve_target({**stopped, "hosted_gpt_fallback": {**hosted, field: value}},
                                  calls)
    assert not reserve_target(stopped, [*calls[:-1], {**calls[-1], "status": "failed"}])
    rows[0]["settled_for_queue"] = False
    assert not reserve_target(stopped, calls)

    def offer(key):
        return runtime.offer_waiting_media(key, ranked_quota=True)

    with pytest.raises(ValueError):
        server_cycle._reserve_window(database, tmp_path / "wrong", target[0],
                                     target=target[:-1], offer=offer)
    resumed = server_cycle._reserve_window(database, tmp_path / "extra", target[0],
                                          target=target, offer=offer)
    assert resumed["reserve_from_ranked"] and resumed["processed_raw_item_ids"] == []
    assert sorted(resumed["lifecycle_fallback_ids"]) == sorted(target[1:])
    with Session(database) as session:
        for key in target[1:]:
            state = lifecycle_state(session, key, now=NOW)
            assert state["attempts"] == state["fallback_attempts"] == 0


def test_quota_order_keeps_official_and_defers_too_late():
    source = dict(ownership="media", type="news_media", auto_publish=True, high_risk=False)
    pool = [dict(raw_item_id=i, source=source) for i in range(1, 7)]
    pool[1]["source"] = {**source, "ownership": "official"}
    audit = dict(status="fallback", error_stage="provider", error_phase="http_error_429",
                 error_type="GeminiWorkerError", submitted_count=6,
                 selected_ids=[1, 2, 3], deferred_ids=[4, 5, 6])
    deadlines = {i: NOW + timedelta(minutes=m) for i, m in enumerate((1, 25, 22, 15, 15, 30), 1)}
    result = primary_cycle._quota_order(pool, pool[:3], audit, deadlines, NOW, {5})
    assert result == [pool[4], pool[1], pool[3]]
    assert audit["deferred_ids"] == [3, 6, 1]
    assert audit["status"] == "fallback"


def test_quota_tail_order_and_budget():
    order = []
    media = {"type": "news_media", "ownership": "media"}
    rows = [{"raw_item_id": i, "source": media} for i in [1, 2, 3, 4, 2, 5, 7]]
    rows.append({"raw_item_id": 6, "source": {"ownership": "official"}})
    deadlines = {i: NOW + timedelta(minutes=m)
                 for i, m in [(1, 3), (2, 15), (3, 10), (4, 25), (6, 8), (7, 38)]}
    args = dict(review_end=NOW+timedelta(minutes=4), clock=lambda: NOW,
                offer=lambda i: order.append(i) or i != 3)
    assert primary_cycle._offer_quota_tail(rows, deadlines, slots=2, **args) == [2, 4]
    assert order == [3, 2, 4]
    order.clear()
    assert primary_cycle._offer_quota_tail(rows, deadlines, slots=0, **args) == []
    args["clock"] = lambda: NOW + timedelta(minutes=4)
    assert primary_cycle._offer_quota_tail(rows, deadlines, slots=3, **args) == []
    assert not order


@pytest.mark.parametrize("status,phase,count", [
    ("ranked", None, 2), ("fallback", "http_error_429", 2),
    ("fallback", "http_error_5xx", 0), ("not_needed", None, 0),
])
def test_reserve_candidates_are_fresh_unique_and_do_not_displace_selected(status, phase, count):
    media = {"type": "news_media", "ownership": "media"}
    pool = [{"raw_item_id": i, "source": media} for i in range(1, 15)]
    pool[8]["source"] = {"type": "news_media", "ownership": "official"}
    batch = {"status": status, "error_stage": "provider", "error_phase": phase,
             "deferred_ids": [99, 2, 9, 10, 11, 11, 13, 12]}
    deadlines = {i: NOW + timedelta(hours=5) for i in [2, 9, 11, 12, 13]}
    pick = primary_cycle._reserve_candidates
    assert pick(pool, batch, pool[:8], deadlines) == [pool[10], pool[12]][:count]
    assert pick(pool, batch, pool[:9], deadlines) == [pool[10]][:count]
    assert not pick(pool, batch, pool[:10], deadlines)
    deadlines[12] = NOW + timedelta(hours=2)
    assert pick(pool, batch, pool[:9], deadlines) == [pool[11]][:count]
    assert not pick(pool, {**batch, "deferred_ids": [True]}, pool[:8], deadlines)


@pytest.mark.parametrize("problem", ["none", "disabled", "unregistered", "resumed"])
@pytest.mark.parametrize("fresh", [True, False])
def test_offer_remaining_media_only_during_real_pause(
    database, tmp_path, monkeypatch, problem, fresh,
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(primary_cycle, "datetime", Clock)
    with Session(database) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        host = "unregistered.example" if problem == "unregistered" else "nova.rs"
        for i in range(2, 12):
            at = NOW - timedelta(minutes=(30 if fresh else 340) - i)
            session.add(RawItem(id=i, source_id=media.id, external_id=f"test-{i}",
                title=f"Vest broj {i}", url=f"https://{host}/test/{i}/",
                body=f"Detalji sektora {i}", published_at=at, published_at_precision="instant",
                ingested_at=at))
            session.flush()
            lifecycle_state(session, i, now=at)
        session.commit()
    processed = []
    runtime = MaterialLifecycleRuntime(database, "belgrade", None, NOW,
        fallback_enabled=problem != "disabled",
        cooldown_remaining=lambda task: 0 if problem == "resumed" else 60)
    minutes = 330 if fresh else 20
    deadlines = {i: NOW + timedelta(minutes=minutes+i) for i in range(2, 12)}

    def process(key):
        processed.append(key)
        assert len(processed) <= 5
        if problem == "none":
            return runtime.process(key, lambda _: pytest.fail("Gemini на паузе"))
        return {"status": "quota_deferred", "offer_fallback": False}

    def choose(pool, n):
        return pool[:n], {"status": "fallback", "error_stage": "provider",
                          "error_phase": "http_error_429",
                          "deferred_ids": [row["raw_item_id"] for row in pool[n:]]}

    limit = 8 if fresh else 10
    report = primary_cycle.run_cycle(
        database, city="belgrade", output=tmp_path / "tail", now=NOW,
        ingest=lambda: {"failures": 0}, process=process, limit=limit, extend_media=fresh,
        lifecycle_due=lambda: ([], {1}), first_attempt_deadlines=lambda: deadlines,
        preselect=choose,
        offer_waiting_media=runtime.offer_waiting_media, freshness_timezone="Europe/Belgrade",
    )
    assert report["status"] == "PRIMARY_PARTIAL", report
    assert report["extension_stop"] == "quota"
    assert report["extension_deferred_count"] == limit - 5
    assert report["first_attempts"]["selected"] == limit
    offered = report.get("quota_media_tail_ids", [])
    assert len(offered) == (5 if problem == "none" else 0)
    assert not set(offered) & set(processed)
    assert report["first_attempts"]["started"] == 0
    with Session(database) as session:
        for i in set(deadlines) - set(processed):
            state = lifecycle_state(session, i, now=NOW)
            assert state["attempts"] == state["fallback_attempts"] == 0
            assert state["deadline_at"] == deadlines[i].isoformat()
            assert (state["reason"] == "primary_quota_cooldown") == (i in offered)
        if offered:
            assert report["quota_fallback_ids"] == [*processed, *offered]
            packets = build_hosted_requests(
                session, now=NOW, cycle_id=report["run_id"], current_only=True,
                minimum_response_time=timedelta(minutes=5), selection=HostedSelection(),
            )
            assert [len(p["candidates"]) for p in packets] == [5, 5]
            ids = {row["raw_item_id"] for p in packets for row in p["candidates"]}
            assert ids == set(deadlines)
            selected = HostedSelection(resume_ids=frozenset(offered[:2]))
            packets = build_hosted_requests(
                session, now=NOW, cycle_id=report["run_id"], current_only=True,
                minimum_response_time=timedelta(minutes=5), selection=selected,
            )
            assert [r["raw_item_id"] for p in packets for r in p["candidates"]] == offered[:2]
            assert not build_hosted_requests(
                session, now=NOW, cycle_id=report["run_id"] + 1, current_only=False,
                minimum_response_time=timedelta(minutes=5), selection=selected,
            )
    if offered and fresh:
        _check_reserve_window(database, tmp_path, monkeypatch, report["run_id"], offered)
    if not offered:
        return
    runtime.now = NOW + timedelta(seconds=59)
    paused = runtime.reconcile()
    assert set(deadlines) <= paused.excluded_ids
    assert not paused.resumed_media_ids
    runtime.now = NOW + timedelta(seconds=61)
    resumed = runtime.reconcile()
    assert resumed.resumed_media_ids == set(deadlines)
    assert not set(deadlines).intersection(resumed.due_ids)
    assert all(resumed.first_attempt_deadlines[i] == deadline for i, deadline in deadlines.items())
    with Session(database) as session:
        assert set(deadlines) <= pending_gpt_ids(session, now=runtime.now)
        assert not set(deadlines) & pending_gpt_ids(
            session, now=runtime.now, resumed_media_ids=resumed.resumed_media_ids,
        )
    _check_primary_return(database, tmp_path, runtime, deadlines, resumed)
    assert runtime.offer_waiting_media(offered[0])
    assert offered[0] in runtime.reconcile().excluded_ids


def _check_primary_return(database, tmp_path, runtime, deadlines, sweep):
    selected = []
    report = primary_cycle.run_cycle(
        database, city="belgrade", output=tmp_path / "second", now=runtime.now,
        ingest=lambda: {"queue_only": True, "queue_first": True, "failures": 0},
        process=lambda i: selected.append(i) or {"status": "skipped"},
        lifecycle_due=lambda: (list(sweep.due_ids), set(sweep.excluded_ids) | {1}),
        first_attempt_deadlines=lambda: sweep.first_attempt_deadlines,
        deferred_items=lambda session: pending_gpt_ids(
            session, now=runtime.now, resumed_media_ids=sweep.resumed_media_ids),
        preselect=lambda pool, n: (pool[:n], {"status": "ranked", "deferred_ids": [
            item["raw_item_id"] for item in pool[n:]]}),
        limit=8, close_window=False, refresh_until=True, freshness_timezone="Europe/Belgrade",
    )
    assert report["status"] == "PRIMARY_PARTIAL", report
    assert len(set(selected)) == 8 and set(selected) <= set(deadlines)
    assert report["first_attempts"]["selected"] == 8
    with Session(database) as session:
        # Имитируем завершившийся позднее полный сбор с одним повторным предложением.
        current = session.get(SchedulerRun, report["run_id"])
        current.finished_at = runtime.now
        current.details = {**current.details, "queue_only": False, "quota_fallback_ids": [2]}
        session.commit()
        prior = prior_quota_media(session, now=runtime.now, before=current.id)
        assert prior and prior[0] < current.id and prior[1] == list(range(3, 12))
        args = dict(now=runtime.now, cycle_id=current.id, current_only=True,
                    minimum_response_time=timedelta(minutes=5))
        packets = build_hosted_requests(
            session, **args, selection=HostedSelection(resume_ids=frozenset(prior[1])))
        assert [len(p["candidates"]) for p in packets] == [5, 4]
        assert all(p["scheduler_run_id"] == prior[0] for p in packets)
        assert {r["raw_item_id"] for p in packets for r in p["candidates"]} == set(prior[1])
        assert not build_hosted_requests(
            session, **args, selection=HostedSelection(resume_ids=frozenset({3, 4})))


def _check_reserve_window(database, tmp_path, monkeypatch, origin, offered):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW + timedelta(minutes=10)

    def forbidden(*args, **kwargs):
        pytest.fail("Запрещены сбор, Gemini и доставка")

    def unavailable(self):
        raise OpenAIQuotaUnavailable()

    output = tmp_path / "reserve"
    monkeypatch.setenv("DATABASE_URL", str(database.url))
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    monkeypatch.setenv("EDITORIAL_ACTIONS_CHECKPOINT", "true")
    monkeypatch.setenv("EDITORIAL_SEND_ENABLED", "true")
    monkeypatch.setenv("GEMINI_MODEL", "fake-model")
    monkeypatch.setattr(hosted_gpt_fallback, "datetime", Clock)
    monkeypatch.setattr(server_cycle, "datetime", Clock)
    monkeypatch.setattr(server_cycle, "collect_sources", forbidden)
    monkeypatch.setattr(server_cycle.IsolatedGeminiProvider, "generate_json", forbidden)
    monkeypatch.setattr(server_cycle, "publish_pending", forbidden)
    monkeypatch.setattr(OpenAIResponsesProvider, "check_access", unavailable)
    monkeypatch.setattr(sys, "argv", ["server-cycle", "--queue-only", "--output", str(output),
                                     "--queue-reserve", str(origin), *map(str, offered[:2])])
    server_cycle.main()
    result = json.loads((output / "server-report.json").read_text(encoding="utf-8"))
    assert result["queue_only"] and not result["window_complete"] and result["run_id"] != origin
    assert result["processed_raw_item_ids"] == result["sent_message_ids"] == []
    hosted = result["hosted_gpt_fallback"]
    assert hosted["status"] == "provider_quota_exceeded" and hosted["packet_sizes"] == [2]
    with pytest.raises(ValueError, match="сменился"):
        server_cycle._reserve_window(database, tmp_path / "again", origin)


def test_rank_quota_after_closed_gemini_retry_only_takes_untouched_topics(tmp_path):
    """№24574. Четыре 5xx и 429, одна из попыток закрыта ещё до сборки пакета."""
    from relocant_media.ops.actions_runtime import _schedule_queue
    from relocant_media.ops.queue_cadence import reserve_target

    snapshot = {"state": "blocked", "reason": "fallback_deadline_exceeded",
                "attempts": 2, "fallback_attempts": 0, "audit_attempts": 0}
    errors = [{"raw_item_id": key, "error_type": "GeminiWorkerError",
               "error_phase": "http_error_5xx", "scope": "gemini_5xx"} for key in range(1, 5)]
    errors[0]["lifecycle_at_error"] = snapshot
    errors.append({"raw_item_id": 5, "error_type": "GeminiWorkerError",
                   "error_phase": "http_error_429"})
    calls = [{"provider": "gemini", "task": name, "status": "completed"}
             for name in ("batch_preselect", "rank", "rank", "rank")]
    calls.extend({"provider": "gemini", "task": "rank", "status": "failed",
                  "error_phase": e["error_phase"]} for e in errors)
    rows = []
    for i, key in enumerate((3, 2, 4, 5)):
        rows.append({"raw_item_id": key, "call_offset": 4*i, "call_count": 4,
                     "status": "human_review", "reason": "policy_requires_human_review",
                     "lifecycle_state": "blocked" if i < 3 else "waiting",
                     "lifecycle_reason": "separate_publication_approval_required" if i < 3
                     else "waiting_for_owner_review_preparation"})
        calls.extend({"provider": "openai", "task": t, "status": "completed"}
                     for t in ("rank", "claims", "verify", "draft"))
    hosted = {"status": "processed", "materials": rows, "omitted": {"1": "not_pending"},
              "packet_sizes": [4], "model_calls": 16}
    report = {"run_id": 24574, "status": "PRIMARY_PARTIAL", "remaining_eligible_count": 124,
              "gpt_deferred_count": 0, "processed_raw_item_ids": [6, 7, 8],
              "processing_errors": errors, "hosted_gpt_fallback": hosted,
              "batch_preselection": {"status": "ranked", "submitted_count": 29,
                  "selected_ids": [2, 7, 3, 4, 8, 5], "media_extension_ids": [9, 10],
                  "full_review_ids": list(range(1, 11)), "deferred_ids": list(range(11, 32))}}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    state = {"last_editorial_at": NOW.isoformat(), "finished_at": NOW.isoformat()}
    assert _schedule_queue(state, tmp_path, queue_only=False, calls=calls,
                           quota={"reports": []}) == (True, "reserve_after_rank_quota")
    assert state["queue_series"]["target"] == [24574, *range(11, 21)]
    # Если лимит достигнут на следующем шаге, проверяем и оценку перед ним,
    # и завершение черновика именно этой темы.
    claims = [*calls[:8], {"provider": "gemini", "task": "rank", "status": "completed"},
              {**calls[8], "task": "claims"}, *calls[9:]]
    assert reserve_target(report, claims) == state["queue_series"]["target"]
    for index, task in ((4, "verify"), (8, "draft"), (-1, "repair_draft")):
        changed = claims.copy()
        changed[index] = {**changed[index], "task": task}
        assert not reserve_target(report, changed)
    for change in ({"state": "waiting"}, {"reason": "processing_error"}, {"attempts": 1},
                   {"fallback_attempts": 1}, {"audit_attempts": False}):
        errors[0]["lifecycle_at_error"] = {**snapshot, **change}
        assert not reserve_target(report, calls)
    errors[0]["lifecycle_at_error"] = snapshot
    for change in ({"omitted": {"2": "not_pending"}}, {"omitted": {"1": "deadline"}},
                   {"packet_sizes": [5]}, {"stop_reason": "call_budget"}, {"model_calls": 15}):
        assert not reserve_target({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls)
    for change in ({"queue_only": True}, {"deferred_audit_ids": [6]},
                   {"lifecycle_fallback_ids": [1]}, {"scheduled_audit_retry_ids": [7]}):
        assert not reserve_target({**report, **change}, calls)
    assert not reserve_target(report, calls[1:])
    assert not reserve_target(report, calls[:-1])


def test_rank_quota_with_expired_positions_preserves_fresh_reserve(tmp_path):
    """№24015. Три позиции не вошли по сроку, три получили решения за шесть вызовов."""
    from relocant_media.ops.actions_runtime import _schedule_queue
    from relocant_media.ops.queue_cadence import reserve_target

    report = {"run_id": 24015, "status": "PRIMARY_PARTIAL", "remaining_eligible_count": 99,
              "gpt_deferred_count": 0, "processed_raw_item_ids": [1, 2],
              "quota_fallback_ids": [4, 5, 6, 7, 8], "quota_deferred_count": 5,
              "quota_fallback_count": 5, "processing_errors": [
                  {"raw_item_id": 3, "error_type": "GeminiWorkerError",
                   "error_phase": "http_error_429"}],
              "batch_preselection": {"status": "ranked", "submitted_count": 25,
                  "selected_ids": [6, 7, 8], "full_review_ids": list(range(1, 11)),
                  "deferred_ids": list(range(11, 33))}}
    calls = [{"provider": "gemini", "task": name, "status": "completed"}
             for name in ("batch_preselect", "rank", "rank")]
    calls.append({"provider": "gemini", "task": "rank", "status": "failed",
                  "error_phase": "http_error_429"})
    rows = []
    for key in (6, 7, 8):
        tasks = ["rank", "claims", "verify", "draft"] if key == 8 else ["rank"]
        rows.append({"raw_item_id": key, "call_count": len(tasks), "call_offset": key-6,
                     "status": "human_review" if key == 8 else "skipped",
                     "reason": "policy_requires_human_review" if key == 8 else "ranking_rejected",
                     "lifecycle_state": "blocked",
                     "lifecycle_reason": "separate_publication_approval_required" if key == 8
                     else "fallback_editorial_rejection"})
        calls.extend({"provider": "openai", "task": t, "status": "completed"} for t in tasks)
    omitted = dict.fromkeys(("3", "4", "5"), "deadline")
    hosted = {"status": "processed", "materials": rows, "omitted": omitted,
              "packet_sizes": [3], "model_calls": 6}
    report["hosted_gpt_fallback"] = hosted
    target = [24015, *range(11, 21)]
    for sizes in ([3], [4], [5, 1]):
        hosted["packet_sizes"] = sizes
        assert reserve_target(report, calls) == target
    hosted["packet_sizes"] = [3]
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    state = {"last_editorial_at": NOW.isoformat(), "finished_at": NOW.isoformat()}
    assert _schedule_queue(state, tmp_path, queue_only=False, calls=calls,
                           quota={"reports": []}) == (True, "reserve_after_rank_quota")
    assert state["queue_series"]["target"] == target
    assert "settled_reserve" not in state["queue_series"]
    for change in ({"packet_sizes": [2]}, {"packet_sizes": [5, 2]}, {"packet_sizes": [1, 2]},
                   {"packet_sizes": [True]}, {"model_calls": 5}, {"stop_reason": "time_budget"},
                   {"not_started_count": 1}, {"omitted": {**omitted, "4": "not_pending"}},
                   {"omitted": {**omitted, "11": "deadline"}}, {"omitted": {"4": "deadline"}}):
        assert not reserve_target({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls)
    for change in ({"deferred_audit_ids": [3]}, {"lifecycle_fallback_ids": [6]},
                   {"processed_raw_item_ids": [1, 11]}, {"queue_only": True}):
        assert not reserve_target({**report, **change}, calls)
    for index in (0, 3, 5):
        assert not reserve_target(report, [*calls[:index], *calls[index+1:]])
    rows[1]["lifecycle_state"] = "processing"
    assert not reserve_target(report, calls)


def test_rank_quota_with_completed_reserve_and_pending_fresh_topics():
    # №22660. Резерв обработал обе ошибки, ранее начатый повтор и позицию на паузе.
    from relocant_media.ops.queue_cadence import reserve_target

    report = {"run_id": 300, "status": "PRIMARY_PARTIAL", "remaining_eligible_count": 83,
              "gpt_deferred_count": 0, "processed_raw_item_ids": list(range(3, 10)),
              "quota_fallback_ids": [10], "quota_deferred_count": 1, "quota_fallback_count": 1,
              "lifecycle_fallback_ids": [3], "processing_errors": [
                  {"raw_item_id": 1, "error_type": "GeminiWorkerError",
                   "error_phase": "http_error_5xx"},
                  {"raw_item_id": 2, "error_type": "GeminiWorkerError",
                   "error_phase": "http_error_429"}],
              "batch_preselection": {"status": "ranked", "submitted_count": 28,
                  "selected_ids": [1, 2, 4, 5, 6, 7], "media_extension_ids": [9, 10],
                  "full_review_ids": list(range(1, 11)), "deferred_ids": list(range(11, 31))}}
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"},
             {"provider": "gemini", "task": "independent_facts", "status": "failed",
              "error_phase": "http_error_5xx"},
             {"provider": "gemini", "task": "rank", "status": "completed"},
             {"provider": "gemini", "task": "rank", "status": "failed",
              "error_phase": "http_error_429"}]
    rows = []
    for key, sequence in (
        (1, ["rank", "claims", "verify", "draft", "repair_draft", "independent_facts",
             "independent_utility"]),
        (2, ["rank", "claims", "claims", "rank"]), (3, ["rank"]), (10, ["rank"]),
    ):
        rows.append({"raw_item_id": key, "call_count": len(sequence), "call_offset": len(calls) - 4,
                     "status": "ready" if key == 1 else "blocked" if key == 2 else "skipped",
                     "lifecycle_state": "ready" if key == 1 else "blocked",
                     "lifecycle_reason": "reviewed_ready" if key == 1
                     else "fallback_editorial_rejection"})
        calls.extend({"provider": "openai", "task": task, "status": "completed"}
                     for task in sequence)
    report["hosted_gpt_fallback"] = {"status": "processed", "materials": rows,
                                     "model_calls": 13, "packet_sizes": [4]}
    assert reserve_target(report, calls) == [300, *range(11, 21)]
    rejected = rows[-1]
    rows[-1] = dict(rejected, status="skipped", reason="ranking_rejected",
                    lifecycle_state="waiting", lifecycle_reason="rejection_requires_audit",
                    settled_for_queue=True)
    assert reserve_target(report, calls) == [300, *range(11, 21)]
    rows[-1]["settled_for_queue"] = False
    assert not reserve_target(report, calls)
    rows[-1] = rejected
    for change in ({"quota_fallback_ids": [11]}, {"quota_deferred_count": 2},
                   {"lifecycle_fallback_ids": [16]}, {"quota_fallback_ids": [1]}):
        assert not reserve_target({**report, **change}, calls)
    rows[0]["lifecycle_state"] = "processing"
    assert not reserve_target(report, calls)


def test_rank_quota_keeps_venue_and_audit_on_hold_while_reviewing_other_media(tmp_path):
    # №22921. Три ошибки ранжирования, отдельный отказ перепроверки и 429.
    from relocant_media.ops.actions_runtime import _schedule_queue
    from relocant_media.ops.queue_cadence import reserve_target

    calls = []
    for task in ("batch_preselect", "-rank", "-rank", "rank", "-audit_rejection",
                 "audit_rejection", "rank", "rank", "rank", "-rank", "rank", "rank", "-rank"):
        calls.append({"provider": "gemini", "task": task.lstrip("-"), "status": "completed"})
        if task.startswith("-"):
            calls[-1].update(status="failed", error_phase="http_error_5xx")
    calls[-1]["error_phase"] = "http_error_429"
    primary_count = len(calls)
    rows = []
    for key, extra in enumerate((
        ["claims", "verify", "draft", "draft"], ["claims", "verify", "draft"],
        ["rank"], ["claims", "verify", "draft", "independent_facts", "independent_utility",
                   "repair_draft", "independent_facts", "independent_facts", "independent_utility"],
    ), 1):
        rows.append({"raw_item_id": key, "call_count": len(extra) + 1,
                     "call_offset": len(calls) - primary_count,
                     "status": "human_review", "reason": "policy_requires_human_review",
                     "lifecycle_state": "waiting",
                     "lifecycle_reason": "waiting_for_owner_review_preparation"})
        calls.extend({"provider": "openai", "task": task, "status": "completed"}
                     for task in ["rank", *extra])
    rows[2].update(status="skipped", reason="ranking_rejected", lifecycle_state="blocked",
                   lifecycle_reason="separate_publication_approval_required")
    rows[3].update(reason="event_place_requires_verification",
                   lifecycle_reason="event_place_requires_verification")
    hosted = {"status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
              "materials": rows, "model_calls": 21, "packet_sizes": [5, 1],
              "not_started_count": 2, "omitted": {"5": "reserve_stopped", "10": "reserve_stopped"}}
    report = {"run_id": 300, "status": "PRIMARY_PARTIAL", "remaining_eligible_count": 157,
              "gpt_deferred_count": 0, "processed_raw_item_ids": list(range(5, 10)),
              "quota_fallback_ids": [10], "quota_deferred_count": 1, "quota_fallback_count": 1,
              "lifecycle_fallback_ids": [5], "deferred_audit_ids": [5],
              "processing_errors": [
                  {"raw_item_id": key, "error_type": "GeminiWorkerError",
                   "error_phase": "http_error_429" if key == 4 else "http_error_5xx"}
                  for key in range(1, 5)],
              "batch_preselection": {"status": "ranked", "submitted_count": 27,
                  "selected_ids": [1, 2, 3, 4, 7, 8], "media_extension_ids": [9, 10],
                  "full_review_ids": list(range(1, 11)), "deferred_ids": list(range(11, 30))},
              "hosted_gpt_fallback": hosted}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": NOW.isoformat()}
    assert _schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                           quota={"reports": []}) == (True, "reserve_after_rank_quota")
    assert ready["queue_series"]["target"] == [300, *range(11, 21)]
    assert rows[3]["lifecycle_state"] == "waiting"
    for change in ({"deferred_audit_ids": []}, {"deferred_audit_ids": [6]},
                   {"deferred_audit_ids": [5, 5]}, {"lifecycle_fallback_ids": [6]},
                   {"processed_raw_item_ids": [6, 7, 8, 9]}):
        assert not reserve_target({**report, **change}, calls)
    for change in ({"stop_reason": "time_budget"}, {"not_started_count": 1},
                   {"omitted": {"6": "reserve_stopped", "10": "reserve_stopped"}}):
        assert not reserve_target({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls)
    for index, change in ((4, {"error_phase": "http_error_429"}), (4, {"task": "rank"}),
                          (1, {"error_phase": "other"}), (-1, {"status": "failed"}),
                          (-1, {"task": "independent_facts"}), (-1, {"task": "repair_draft"}),
                          (-3, {"task": "claims"})):
        modified = calls.copy()
        modified[index] = {**modified[index], **change}
        assert not reserve_target(report, modified)
    assert not reserve_target(report, calls[:4] + calls[5:])
    rows[3]["lifecycle_reason"] = "processing_error"
    assert not reserve_target(report, calls)


def test_rank_quota_continues_other_topics_after_inline_owner_review(tmp_path):
    """№25130. Все 24 вызова учтены, один из трёх текстов оставлен владельцу."""
    from relocant_media.ops.actions_runtime import _schedule_queue
    from relocant_media.ops.queue_cadence import reserve_target

    prefix = ["rank", "claims", "verify", "draft"]
    review = ["independent_facts", "independent_utility"]
    sequences = [
        ["rank", *prefix],
        [*prefix, *review],
        [*prefix, "independent_facts", *review, "repair_draft", *review, "repair_draft", *review],
    ]
    calls = [{"provider": "gemini", "task": task, "status": "completed"}
             for task in ("batch_preselect", "audit_rejection")]
    calls.append({"provider": "gemini", "task": "rank", "status": "failed",
                  "error_phase": "http_error_429"})
    rows = []
    for key, seq in zip((2, 4, 5), sequences, strict=True):
        rows.append({"raw_item_id": key, "status": "human_review", "settled_for_queue": True,
                     "call_offset": len(calls) - 3, "call_count": len(seq),
                     "reason": "policy_requires_human_review", "lifecycle_state": "blocked",
                     "lifecycle_reason": "separate_publication_approval_required"})
        calls.extend({"provider": "openai", "task": t, "status": "completed"} for t in seq)
    rows[1].update(reason="package_requires_review", lifecycle_state="waiting",
                   lifecycle_reason="waiting_for_owner_approval")
    rows[2].update(reason="draft_coverage_unsupported")
    hosted = {"status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
              "model_calls": 24, "packet_sizes": [5, 2], "materials": rows,
              "not_started_count": 4, "omitted": {str(k): "reserve_stopped" for k in (3, 8, 9, 10)}}
    report = {"run_id": 300, "status": "PRIMARY_PARTIAL", "remaining_eligible_count": 10,
              "processed_raw_item_ids": [1], "gpt_deferred_count": 0, "fallback_required": True,
              "quota_deferred_count": 6, "quota_fallback_count": 6, "extension_stop": "quota",
              "quota_fallback_ids": [3, 4, 5, 8, 9, 10], "first_attempts": {"started": 1},
              "processing_errors": [{"raw_item_id": 2, "error_type": "GeminiWorkerError",
                                     "error_phase": "http_error_429"}],
              "batch_preselection": {"status": "ranked", "submitted_count": 16,
                  "selected_ids": list(range(3, 9)), "media_extension_ids": [9, 10],
                  "protected_ids": [2], "full_review_ids": list(range(1, 11)),
                  "deferred_ids": list(range(11, 19))},
              "hosted_gpt_fallback": hosted}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": NOW.isoformat()}
    assert _schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                           quota={"reports": [{"retry_seconds": 4112, "limits": []}]}) == (
        True, "reserve_after_rank_quota")
    assert ready["queue_series"]["target"] == [300, *range(11, 19)]
    assert rows[1]["lifecycle_reason"] == "waiting_for_owner_approval"
    for changed in ({"settled_for_queue": False}, {"owner_review_offset": 24},
                    {"lifecycle_reason": "pending"}, {"reason": "other"},
                    {"failure_step": "prepare"}, {"retry_released": True}, {"call_offset": 6}):
        adjusted = {**hosted, "materials": [rows[0], {**rows[1], **changed}, rows[2]]}
        assert not reserve_target({**report, "hosted_gpt_fallback": adjusted}, calls)
    for index, change in ((10, {"task": "rank"}), (12, {"task": "repair_draft"}),
                          (13, {"task": "independent_facts"}), (13, {"status": "failed"})):
        modified = [*calls[:index], {**calls[index], **change}, *calls[index + 1:]]
        assert not reserve_target(report, modified)
    assert not reserve_target({**report, "hosted_gpt_fallback": {**hosted, "omitted": {}}}, calls)


@pytest.mark.parametrize("phase", ["http_error_429", "http_error_5xx", None])
def test_owner_retry_in_spare_packet_requires_no_urgent_backlog(phase):
    from relocant_media.ops.server_cycle import _owner_retry_after_packet

    error = {"error_type": "GeminiWorkerError", "error_phase": phase}
    report = dict(status="PRIMARY_PARTIAL", processing_errors=[error] if phase else [],
                  remaining_media_30m_count=0, remaining_local_deadline_count=0,
                  remaining_city_source_deadline_count=0, remaining_due_count=7,
                  remaining_count=12, quota_deferred_count=3)
    assert _owner_retry_after_packet(report)
    for change in ({"queue_only": True}, {"scope_limited": True}, {"submissions_only": True},
                   {"status": "PRIMARY_FAILED"}, {"remaining_media_30m_count": True},
                   {"remaining_media_30m_count": 1}, {"remaining_local_deadline_count": 1},
                   {"remaining_city_source_deadline_count": 1}, {"queue_recovery_paused": True},
                   {"processing_errors": None}, {"processing_errors": [error, {}]},
                   {"processing_errors": [{**error, "error_phase": "http_error_4xx"}]},
                   {"processing_errors": [{**error, "error_type": "DeliveryBlockedError"}]}):
        assert not _owner_retry_after_packet({**report, **change})


def test_separate_owner_review_keeps_spare_balance_and_does_not_invent_a_decision():
    from relocant_media.ops.queue_cadence import _reserve_tasks, settled_reserve

    row = dict(raw_item_id=21, call_offset=0, call_count=1, settled_for_queue=True,
               status="skipped", reason="ranking_rejected", lifecycle_state="blocked",
               lifecycle_reason="fallback_editorial_rejection")
    hosted = dict(status="processed", model_calls=3, materials=[row], owner_retry_calls=2,
                  owner_retry_offset=1, owner_retry_prepared=1, owner_retry_blocked=0)
    calls = [dict(provider="openai", task=t, status="completed")
             for t in ("rank", "independent_facts", "independent_utility")]
    assert _reserve_tasks(hosted, calls) == {21: ["rank"]}
    assert settled_reserve({"run_id": 500, "hosted_gpt_fallback": hosted}, calls) == [500, 3]
    for change in ({"owner_retry_calls": True}, {"owner_retry_calls": 1},
                   {"owner_retry_offset": 0}, {"owner_retry_error": 1},
                   {"owner_retry_prepared": 0}, {"owner_retry_blocked": 1},
                   {"owner_review_calls": 1}, {"omitted": {"42": "reserve_stopped"}},
                   {"materials": [{**row, "settled_for_queue": False}]},
                   {"status": "budget_or_provider_unavailable"}):
        assert not _reserve_tasks({**hosted, **change}, calls)
    for index, delta in ((1, {"task": "repair_draft"}), (2, {"task": "rank"}),
                         (2, {"status": "failed"}), (2, {"task": "independent_facts"})):
        adjusted = calls.copy()
        adjusted[index] = {**calls[index], **delta}
        assert not _reserve_tasks(hosted, adjusted)


def test_spare_audit_excludes_primary_packet_and_requires_outage():
    from relocant_media.ops.server_cycle import _spare_audit_ids

    report = dict(status="PRIMARY_PARTIAL", processing_errors=[], remaining_media_30m_count=0,
                  remaining_local_deadline_count=0, remaining_city_source_deadline_count=0,
                  batch_preselection={"full_review_ids": [1, 2]}, quota_deferred_count=2)
    assert _spare_audit_ids(report, {2, 3}) == {3}
    assert not _spare_audit_ids({**report, "quota_deferred_count": 0}, {3})
    error = dict(error_type="GeminiWorkerError", error_phase="http_error_5xx")
    assert _spare_audit_ids({**report, "quota_deferred_count": 0,
                             "processing_errors": [error]}, {2, 3}) == {3}
    for change in ({"queue_only": True}, {"remaining_media_30m_count": 1},
                   {"scope_limited": True}, {"batch_preselection": {}},
                   {"processing_errors": [{}]}):
        assert not _spare_audit_ids({**report, **change}, {3})


@pytest.mark.parametrize("case", ["complete", "calls", "draft", "unfinished", "additional",
                                  "omission", "paused_draft", "expired_time", "exception"])
def test_spare_audit_yields_to_owner_and_to_incomplete_packet(tmp_path, monkeypatch, case):
    from relocant_media.ops import hosted_gpt_fallback, server_cycle
    from relocant_media.services.material_lifecycle_runtime import MaterialLifecycleRuntime

    count = 18 if case == "calls" else 17
    reached = []
    clients = []

    def run(*args, **kwargs):
        reserve = kwargs["can_start"].__self__
        clients.append(reserve)
        reserve.calls = count
        if case == "omission":
            kwargs["selection"].decisions[11] = "capacity"
        row = dict(raw_item_id=1, call_offset=0, call_count=count,
                   status="skipped", settled_for_queue=case != "unfinished")
        if case == "draft":
            row.update(status="human_review", reason="policy_requires_human_review",
                       lifecycle_state="waiting",
                       lifecycle_reason="waiting_for_owner_review_preparation")
        return {"status": "processed", "materials": [row]}

    def retry(engine, provider, reserve, result, *, primary_paused):
        assert not primary_paused
        if case == "paused_draft":
            reserve.calls += 2
            result["owner_retry_calls"] = 2

    def audit(runtime, ids):
        reached.append(ids)
        clients[0].calls += 1
        if case == "exception":
            raise ValueError("Конфиденциально")
        return "retry"

    monkeypatch.setattr(hosted_gpt_fallback, "run_hosted_fallback", run)
    monkeypatch.setattr(server_cycle, "_retry_paused_owner_draft", retry)
    monkeypatch.setattr(MaterialLifecycleRuntime, "audit_waiting_media", audit)
    monkeypatch.setattr(OpenAIResponsesProvider, "can_start", lambda s: case != "expired_time")
    report = server_cycle._process_hosted_gpt(
        None, 1, tmp_path, "test", owner_cooldown=lambda: 0, owner_retry_after_packet=True,
        audit_ids=frozenset({1, 2}), current_only=case == "additional",
    )
    assert report["status"] == "processed" and len(report["materials"]) == 1
    assert "Конфиденциально" not in str(report)
    if case in ("complete", "exception"):
        assert reached == [{2}]
        assert report["reserve_audit_calls"] == 1 and report["reserve_audit_offset"] == 17
        assert report["reserve_audit_retry" if case == "complete" else "reserve_audit_error"] == 1
        assert report["model_calls"] == 18
    else:
        assert not reached and "reserve_audit_calls" not in report
        assert report["model_calls"] == count + report.get("owner_retry_calls", 0)


def test_spare_audit_uses_one_separate_call_without_adding_a_fake_material():
    from relocant_media.ops.queue_cadence import _reserve_tasks, settled_reserve

    row = dict(raw_item_id=21, call_offset=0, call_count=1, settled_for_queue=True,
               status="skipped", reason="ranking_rejected", lifecycle_state="blocked",
               lifecycle_reason="fallback_editorial_rejection")
    hosted = dict(status="processed", model_calls=2, materials=[row], reserve_audit_calls=1,
                  reserve_audit_offset=1, reserve_audit_confirmed=1)
    calls = [dict(provider="openai", task=t, status="completed")
             for t in ("rank", "audit_rejection")]
    assert _reserve_tasks(hosted, calls) == {21: ["rank"]}
    assert settled_reserve({"run_id": 500, "hosted_gpt_fallback": hosted}, calls) == [500, 2]
    for change in ({"reserve_audit_calls": True}, {"reserve_audit_calls": 2},
                   {"reserve_audit_offset": 0}, {"owner_retry_offset": 1},
                   {"reserve_audit_retry": 1}, {"reserve_audit_confirmed": True},
                   {"owner_review_calls": 1}, {"omitted": {"2": "ignored"}},
                   {"materials": [{**row, "settled_for_queue": False}]}):
        assert not _reserve_tasks({**hosted, **change}, calls)
    for delta in ({"task": "rank"}, {"status": "failed"}):
        assert not _reserve_tasks(hosted, [calls[0], {**calls[1], **delta}])


def _rank_quota_calls(report):
    calls = [{"provider": "gemini", "task": task, "status": "completed"}
             for task in ("batch_preselect", "rank")]
    calls.extend({"provider": "gemini", "status": "failed", "error_phase": e["error_phase"],
                  "task": task} for task, e in zip(("rank", "claims", "verify", "rank", "rank"),
                                                  report["processing_errors"], strict=True))
    rows = []
    for key, size in enumerate([8, 5, 3, 5], 1):
        rows.append({"raw_item_id": key, "call_count": size, "call_offset": len(calls) - 7,
                     "status": "human_review", "reason": "policy_requires_human_review",
                     "lifecycle_state": "blocked",
                     "lifecycle_reason": "separate_publication_approval_required"})
        calls.extend({"provider": "openai", "task": task, "status": "completed"}
                     for task in ["rank", "claims", "verify"] + ["draft"] * (size - 3))
    hosted = {"status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
              "materials": rows, "model_calls": 21, "omitted": {"5": "reserve_stopped"},
              "not_started_count": 1, "packet_sizes": [5]}
    return calls, hosted


def _outage_example(report):
    # №22868. Пять сбоев, одна исчерпанная карточка и три неначатые темы.
    report.update(extension_stop="errors", extension_deferred_count=2,
                  processed_raw_item_ids=[6, 7, 8], lifecycle_fallback_ids=[9, 10],
                  error_media_tail_ids=[9, 10], error_media_tail_count=2,
                  outage_media_ids=list(range(20, 10, -1)), first_attempts={"started": 6})
    for error in report["processing_errors"]:
        error.update(error_phase="http_error_5xx", scope="gemini_5xx")
    report["processing_errors"][1]["lifecycle_at_error"] = {
        "attempts": 2, "fallback_attempts": 1, "state": "blocked",
        "reason": "attempt_budget_exhausted"}
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"}]
    calls.extend({"provider": "gemini", "task": "rank", "status": "completed"} for _ in range(3))
    calls.extend({"provider": "gemini", "task": "rank", "status": "failed",
                  "error_phase": "http_error_5xx"} for _ in range(5))
    rows = []
    for key, size in ((3, 8), (1, 6), (4, 6)):
        rows.append({"raw_item_id": key, "call_count": size, "call_offset": len(calls) - 9,
                     "status": "human_review", "lifecycle_state": "blocked" if key == 3
                     else "waiting", "lifecycle_reason": "draft_coverage_ungrounded" if key == 3
                     else "waiting_for_owner_review_preparation"})
        calls.extend({"provider": "openai", "task": task, "status": "completed"}
                     for task in ["rank", "claims", "verify"] + ["draft"] * (size - 3))
    hosted = {"status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
              "materials": rows, "model_calls": 20, "omitted": {"2": "not_pending",
              "5": "reserve_stopped", "9": "reserve_stopped", "10": "reserve_stopped"},
              "not_started_count": 3, "packet_sizes": [5, 1]}
    return calls, hosted


def _check_outage_plan(tmp_path, report, calls):
    from relocant_media.ops.actions_runtime import _schedule_queue
    from relocant_media.ops.queue_cadence import verified_outage_target

    hosted, batch = report["hosted_gpt_fallback"], report["batch_preselection"]
    assert not _schedule_queue({}, tmp_path, queue_only=False, calls=calls,
                               quota={"reports": []})[0]
    assert not _schedule_queue({}, tmp_path, queue_only=True, calls=calls, quota=None)[0]
    for change in ({"queue_only": True}, {"scope_limited": True}, {"submissions_only": True},
                   {"quota_deferred_count": 1}, {"remaining_eligible_count": 9},
                   {"lifecycle_fallback_ids": [13]}, {"outage_media_ids": [9]},
                   {"outage_media_ids": [11, 11]}, {"outage_media_ids": [23]},
                   {"batch_preselection": {**batch, "submitted_count": 21}}):
        assert not verified_outage_target({**report, **change}, calls)
    busy = [{**hosted["materials"][0], "lifecycle_state": "processing"}, *hosted["materials"][1:]]
    for change in ({"stop_reason": "time_budget"}, {"status": "provider_unavailable"},
                   {"not_started_count": 2}, {"packet_sizes": [5]}, {"materials": busy},
                   {"omitted": {**hosted["omitted"], "14": "not_pending"}}):
        assert not verified_outage_target({**report, "hosted_gpt_fallback": {**hosted, **change}},
                                          calls)
    assert not verified_outage_target(report, calls[:-1])
    for index in (0, 4, -1):
        broken = list(calls)
        broken[index] = {**calls[index], "status": "failed", "error_phase": "http_error_429"}
        assert not verified_outage_target(report, broken)
    failed_batch = {**batch, "status": "fallback", "error_stage": "provider",
                    "error_type": "GeminiWorkerError", "error_phase": "http_error_5xx"}
    failed_call = {**calls[0], "status": "failed", "error_phase": "http_error_5xx"}
    alternate = {**report, "batch_preselection": failed_batch}
    assert not verified_outage_target(alternate, calls)
    assert verified_outage_target(alternate, [failed_call, *calls[1:]])


def test_fresh_reserve_after_multiple_failures_keeps_translation_on_hold(tmp_path):
    # №23698. Четыре 5xx и 429. Удержание перевода и готовое решение
    # подтверждаются по разным интервалам вызовов. Ни один повтор не разрешён.
    from relocant_media.ops.actions_runtime import _schedule_queue
    from relocant_media.ops.queue_cadence import reserve_target

    report = {"run_id": 300, "status": "PRIMARY_PARTIAL", "remaining_eligible_count": 79,
              "gpt_deferred_count": 0, "first_attempts": {"started": 7},
              "extension_stop": "errors", "extension_deferred_count": 1,
              "processed_raw_item_ids": [1, 2, 3, 4], "lifecycle_fallback_ids": [1],
              "processing_errors": [
                  {"raw_item_id": key, "error_type": "GeminiWorkerError",
                   "error_phase": "http_error_429" if key == 9 else "http_error_5xx"}
                  for key in range(5, 10)],
              "batch_preselection": {"status": "ranked", "submitted_count": 28,
                  "selected_ids": list(range(4, 9)), "media_extension_ids": [9, 10],
                  "full_review_ids": list(range(1, 11)), "deferred_ids": list(range(11, 32))}}
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"}]
    calls.extend({"provider": "gemini", "task": "rank", "status": "completed"} for _ in range(4))
    calls.extend({"provider": "gemini", "task": "rank", "status": "failed",
                  "error_phase": row["error_phase"]} for row in report["processing_errors"])
    translation = "draft_requires_russian_translation"
    reviews = ["independent_facts", "independent_utility"]
    package = ["rank", "claims", "verify", "draft", *reviews, "repair_draft", *reviews]
    rows = []
    for key, status, reason, state, why, tasks in (
        (5, "human_review", translation, "waiting", translation,
         [*package, "repair_draft", *reviews]),
        (1, "skipped", "ranking_rejected", "blocked", "separate_publication_approval_required",
         ["rank"]),
        (6, "ready", "package_independently_reviewed", "ready", "reviewed_ready", package),
    ):
        rows.append({"raw_item_id": key, "status": status, "reason": reason,
                     "lifecycle_state": state, "lifecycle_reason": why,
                     "call_offset": len(calls) - 10, "call_count": len(tasks)})
        calls.extend({"provider": "openai", "task": task, "status": "completed"} for task in tasks)
    hosted = {"status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
              "model_calls": 22, "materials": rows, "not_started_count": 3,
              "packet_sizes": [5, 1], "omitted": {str(i): "reserve_stopped" for i in (7, 8, 9)}}
    report["hosted_gpt_fallback"] = hosted
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": NOW.isoformat()}
    assert _schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                           quota={"reports": []}) == (True, "reserve_after_rank_quota")
    assert ready["queue_series"]["target"] == [300, *range(11, 21)]
    assert "settled_reserve" not in ready["queue_series"]
    assert rows[0]["lifecycle_state"] == "waiting"
    for target, key, wrong in (
        (rows[0], "lifecycle_reason", "other"), (rows[0], "call_count", 11),
        (rows[1], "call_offset", 11), (rows[2], "lifecycle_state", "processing"),
        (calls[12], "task", "rank"), (calls[-1], "status", "failed"),
    ):
        saved = target[key]
        target[key] = wrong
        assert not reserve_target(report, calls)
        target[key] = saved


def _comparison_then_rank_quota(report):
    # №23650. Сравнение недоступно, затем 5xx, 5xx, 429. Две первые попытки
    # остались на паузе, GPT использовал 21 вызов и не приступил к трём темам.
    report.update(extension_stop="quota", first_attempts={"started": 6},
                  remaining_eligible_count=50, processed_raw_item_ids=list(range(1, 6)),
                  lifecycle_fallback_ids=[1], quota_fallback_ids=[9, 10],
                  quota_deferred_count=2, quota_fallback_count=2,
                  processing_errors=[{"raw_item_id": key, "error_type": "GeminiWorkerError",
                                      "error_phase": "http_error_429" if key == 8
                                      else "http_error_5xx"} for key in range(6, 9)])
    report["batch_preselection"].update(
        status="fallback", error_stage="provider", error_type="GeminiWorkerError",
        error_phase="http_error_5xx", submitted_count=29, selected_ids=list(range(4, 9)),
        deferred_ids=list(range(11, 33)))
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "failed",
              "error_phase": "http_error_5xx"}]
    calls.extend({"provider": "gemini", "task": "rank", "status": "completed"} for _ in range(5))
    calls.extend({"provider": "gemini", "task": "rank", "status": "failed",
                  "error_phase": row["error_phase"]} for row in report["processing_errors"])
    rows = []
    for key in (6, 7, 1):
        rows.append({"raw_item_id": key, "call_count": 7, "call_offset": len(rows) * 7,
                     "status": "blocked" if key == 1 else "human_review",
                     "lifecycle_state": "blocked", "lifecycle_reason":
                     "separate_publication_approval_required"})
        calls.extend({"provider": "openai", "task": task, "status": "completed"}
                     for task in ("rank", "claims", "verify", "draft", "repair_draft",
                                  "independent_facts", "independent_utility"))
    return calls, {"status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
                   "materials": rows, "model_calls": 21, "not_started_count": 3,
                   "packet_sizes": [5, 1], "omitted": {
                       str(i): "reserve_stopped" for i in (8, 9, 10)}}


@pytest.mark.parametrize(("outage", "failed_order"), [(False, False), (True, False),
                                                      (False, True)])
def test_rank_quota_reserve_for_other_fresh_media(
        database, tmp_path, monkeypatch, outage, failed_order):
    # Как в №22635. Четыре 5xx, затем 429 при оценке и лимит после 21 вызова GPT.
    from relocant_media.ops.actions_runtime import _schedule_queue
    from relocant_media.ops.queue_cadence import reserve_target

    now = datetime.now(NOW.tzinfo) - timedelta(minutes=8)
    with Session(database) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        for key in range(11, 23):
            host = "unregistered.example" if key == 11 else "nova.rs"
            session.add(RawItem(id=key, source_id=media.id, external_id=f"article-{key}",
                title=f"Vest broj {key}", url=f"https://{host}/vesti/{key}/",
                body=f"Detalji sektora {key}", published_at=now, published_at_precision="instant",
                ingested_at=now))
            session.flush()
            lifecycle_state(session, key, now=now)
        from relocant_media.services.material_lifecycle import before_attempt

        assert before_attempt(session, 12, now=now)
        origin = SchedulerRun(task_key="editorial-primary:belgrade", task_type="editorial_primary",
            city="belgrade", status="partial", scheduled_for=now, started_at=now, finished_at=now,
            details={})
        session.add(origin)
        session.flush()
        run_id = origin.id
        report = {"run_id": run_id, "status": "PRIMARY_PARTIAL", "remaining_eligible_count": 70,
                  "window": {"since": (now - timedelta(hours=24)).isoformat(),
                             "until": now.isoformat()},
                  "gpt_deferred_count": 0, "processed_raw_item_ids": list(range(6, 11)),
                  "first_attempts": {"started": 8}, "processing_errors": [
                      {"raw_item_id": key, "error_type": "GeminiWorkerError",
                       "error_phase": "http_error_429" if key == 5 else "http_error_5xx"}
                      for key in range(1, 6)],
                  "batch_preselection": {"status": "ranked", "submitted_count": 20,
                      "selected_ids": list(range(1, 7)), "media_extension_ids": [9, 10],
                      "full_review_ids": list(range(1, 11)), "deferred_ids": list(range(11, 23))}}
        if failed_order:
            calls, hosted = _comparison_then_rank_quota(report)
        else:
            calls, hosted = _outage_example(report) if outage else _rank_quota_calls(report)
        origin.details = report
        session.commit()
    report = {**report, "hosted_gpt_fallback": hosted}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": now.isoformat()}
    if outage:
        assert _schedule_queue(ready, tmp_path, queue_only=False, calls=calls, quota=None) == (
            True, "reserve_fresh_after_outage")
        assert ready["queue_series"]["large_outage"] is True
        small = {"last_editorial_at": now.isoformat()}
        (tmp_path / "server-report.json").write_text(json.dumps({
            **report, "remaining_eligible_count": 29}))
        _schedule_queue(small, tmp_path, queue_only=False, calls=calls, quota=None)
        assert "large_outage" not in small.get("queue_series", {})
        (tmp_path / "server-report.json").write_text(json.dumps(report))
        target = ready["queue_series"]["target"]
        assert target == [run_id, *range(20, 10, -1)]
        _check_outage_plan(tmp_path, report, calls)
    else:
        reason = "reserve_after_comparison_quota" if failed_order else "reserve_after_rank_quota"
        assert _schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                               quota={"reports": []}) == (True, reason)
        target = ready["queue_series"]["target"]
        assert target == [run_id, *range(11, 21)]
        for change in ({"stop_reason": "time_budget"}, {"omitted": {}}, {"model_calls": 20}):
            changed = {**report, "hosted_gpt_fallback": {**hosted, **change}}
            assert not reserve_target(changed, calls)
        assert not reserve_target(report, calls[:-1])
        assert not reserve_target({**report, "queue_only": True}, calls)
        last = len(calls) - hosted["model_calls"] - 1
        assert not reserve_target(report, [*calls[:last], {**calls[last], "task": "draft"},
                                           *calls[last + 1:]])
        batch = report["batch_preselection"]
        for change in ({"deferred_ids": [1, *range(12, 23)]}, {"submitted_count": 21},
                       {"deferred_ids": [True, *range(12, 23)]},
                       {"status": "fallback", "error_stage": "response"}):
            assert not reserve_target({**report, "batch_preselection": {**batch, **change}}, calls)
        if failed_order:
            assert "settled_reserve" not in ready["queue_series"]
            for change in ({"status": "completed"}, {"error_phase": "http_error_429"}):
                assert not reserve_target(report, [{**calls[0], **change}, *calls[1:]])
            assert not reserve_target({**report, "first_attempts": {"started": 0}}, calls)
            assert not reserve_target(report, calls[1:])
    with pytest.raises(ValueError, match="Состав группы"):
        server_cycle._reserve_window(database, tmp_path / "other", run_id, target=target[:-1],
                                     offer=lambda key: True, offer_outage=lambda key: True)

    def forbidden(*args, **kwargs):
        pytest.fail("Запрещены сбор, Gemini и доставка")

    def unavailable(self):
        raise OpenAIQuotaUnavailable()

    output = tmp_path / "reserve"
    monkeypatch.setenv("DATABASE_URL", str(database.url))
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    monkeypatch.setenv("EDITORIAL_ACTIONS_CHECKPOINT", "true")
    monkeypatch.setenv("EDITORIAL_SEND_ENABLED", "true")
    monkeypatch.setenv("GEMINI_MODEL", "fake-model")
    monkeypatch.setattr(server_cycle, "collect_sources", forbidden)
    monkeypatch.setattr(server_cycle.IsolatedGeminiProvider, "generate_json", forbidden)
    monkeypatch.setattr(server_cycle, "publish_pending", forbidden)
    monkeypatch.setattr(OpenAIResponsesProvider, "check_access", unavailable)
    monkeypatch.setattr(sys, "argv", ["server-cycle", "--queue-only", "--output", str(output),
                                     "--queue-reserve", *map(str, target)])
    server_cycle.main()
    result = json.loads((output / "server-report.json").read_text(encoding="utf-8"))
    assert result["reserve_from_outage" if outage else "reserve_from_ranked"]
    assert result["processed_raw_item_ids"] == []
    assert result["window"]["since"] == report["window"]["since"]
    assert result["sent_message_ids"] == [] and not result["window_complete"]
    expected = list(range(13, 21))
    assert result["lifecycle_fallback_ids"] == (expected[::-1] if outage else expected)
    assert result["hosted_gpt_fallback"]["packet_sizes"] == [5, 3]
    assert result["hosted_gpt_fallback"]["status"] == "provider_quota_exceeded"
    with Session(database) as session:
        for key in range(13, 21):
            state = lifecycle_state(session, key, now=datetime.now(NOW.tzinfo))
            assert state["attempts"] == state["fallback_attempts"] == 0
            assert state["deadline_at"] == (now + MATERIAL_TTL).isoformat()


def test_429_is_counted_once_and_next_material_can_use_verified_reserve(
    database, tmp_path, monkeypatch,
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(primary_cycle, "datetime", Clock)
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: 100.0))
    calls = []

    def reject(*args, **kwargs):
        calls.append(json.loads(kwargs["input"])["model"])
        return subprocess.CompletedProcess(args, 1, json.dumps({
            "error_type": "GeminiHTTPRejected", "quota": {"retry_seconds": 60}}),
            '{"phase":"http_error_429"}')

    monkeypatch.setattr(worker.subprocess, "run", reject)
    routed = RoleRoutedProvider(
        {"default": "primary", "draft": "primary", "review": "other"},
        lambda name: worker.IsolatedGeminiProvider("fake", model=name),
    )
    with Session(database) as session:
        session.add(RawItem(id=2, source_id="city_beograd_news", external_id="older",
            url="https://www.beograd.rs/another.html", title="Raspored koncerata",
            body="Druga vest iz grada.", published_at=NOW - timedelta(minutes=50),
            published_at_precision="instant", ingested_at=NOW - timedelta(minutes=50)))
        session.commit()

    runtime = MaterialLifecycleRuntime(database, "belgrade", routed, NOW,
        fallback_enabled=True, cooldown_remaining=routed.cooldown_remaining)

    def prepare(raw_id):
        assert raw_id == 2
        routed.generate_json(task="rank", system_instruction="", prompt="{}", response_schema={})

    report = primary_cycle.run_cycle(database, city="belgrade", output=tmp_path / "full",
        now=NOW, ingest=lambda: {"failures": 0}, continue_on_error=True,
        process=lambda i: runtime.process(i, prepare))
    assert report["status"] == "PRIMARY_PARTIAL" and not report["window_complete"]
    assert calls == ["primary"] and routed.cooldown_remaining("independent_facts") == 0
    assert len(report["processing_errors"]) == 1
    assert report["processing_errors"][0]["error_type"] == "GeminiWorkerError"
    assert report["processed_raw_item_ids"] == []
    assert report["quota_deferred_count"] == report["quota_fallback_count"] == 1
    assert report["quota_fallback_ids"] == [1] and report["fallback_required"]
    with Session(database) as session:
        assert lifecycle_state(session, 2, now=NOW)["attempts"] == 1
        state = lifecycle_state(session, 1, now=NOW)
        assert state["attempts"] == state["fallback_attempts"] == 0
        assert state["deadline_at"] == (NOW + MATERIAL_TTL).isoformat()
        assert state["next_attempt_at"] == (NOW + timedelta(seconds=60)).isoformat()
        assert session.get(EditorialRun, 1) is None
        request = build_request(session, now=NOW, scheduler_run_id=report["run_id"])
        assert {row["raw_item_id"] for row in request["candidates"]} == {1, 2}
    runtime.now = NOW + timedelta(seconds=61)
    assert 1 in runtime.reconcile().due_ids


@pytest.mark.parametrize("enabled,registered", [(True, True), (True, False), (False, True)])
def test_cooldown_never_spends_primary_attempt_or_exports_unregistered_material(
    database, tmp_path, monkeypatch, enabled, registered,
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(primary_cycle, "datetime", Clock)
    if not registered:
        with Session(database) as session:
            session.get(RawItem, 1).url = "https://unregistered.example/1"
            session.commit()
    runtime = MaterialLifecycleRuntime(database, "belgrade", None, NOW,
        fallback_enabled=enabled, cooldown_remaining=lambda task: 90)
    report = primary_cycle.run_cycle(database, city="belgrade", output=tmp_path / "quota",
        now=NOW, ingest=lambda: {"failures": 0}, process=lambda i: runtime.process(
            i, lambda _: pytest.fail("Не должно быть вызова в период паузы")))
    assert report["quota_deferred_count"] == 1
    assert report["status"] == "PRIMARY_PARTIAL"
    assert report["processing_errors"] == report["processed_raw_item_ids"] == []
    with Session(database) as session:
        assert lifecycle_state(session, 1, now=NOW)["attempts"] == 0
        request = build_request(session, now=NOW, scheduler_run_id=report["run_id"])
        if not enabled or not registered:
            assert request is None and "quota_fallback_ids" not in report
            return
        assert request["candidates"][0]["raw_item_id"] == 1
        package = package_for_request(request)

    def unavailable(i):
        raise OpenAIQuotaUnavailable("quota")

    stopped = run_hosted_fallback(database, report["run_id"], prepare=unavailable,
        check_access=lambda: None, can_start=lambda: True, clock=lambda: NOW)
    assert stopped["status"] == "provider_quota_exceeded"
    with Session(database) as session:
        state = lifecycle_state(session, 1, now=NOW)
        assert state["attempts"] == state["fallback_attempts"] == 0
        assert state["next_action"] == "retry_prepare"
        assert state["next_attempt_at"] == (NOW + timedelta(seconds=90)).isoformat()

    def reserve(i):
        with Session(database) as session:
            saved = import_package(session, package, now=NOW)
            return {"raw_item_id": i, "status": saved.outcome["status"],
                    "reason": saved.outcome["reason"]}

    result = run_hosted_fallback(database, report["run_id"], prepare=reserve,
        check_access=lambda: None, can_start=lambda: True, clock=lambda: NOW)
    assert result["materials"][0]["status"] == "ready"
    with Session(database) as session:
        state = lifecycle_state(session, 1, now=NOW)
        assert state["attempts"] == 0 and state["fallback_attempts"] == 1
        assert session.get(EditorialRun, 1).delivery_status == "pending"


def test_claims_quota_after_selection_keeps_only_untouched_topics(tmp_path):
    # №23031. Номера заменены, сохранены порядок и исходы 22 вызовов резерва.
    from relocant_media.ops.actions_runtime import _schedule_queue
    from relocant_media.ops.queue_cadence import reserve_target

    calls = [{"provider": "gemini", "task": task, "status": "completed"}
             for task in ("batch_preselect", "rank", "rank")]
    calls.append({"provider": "gemini", "task": "claims", "status": "failed",
                  "error_phase": "http_error_429"})
    rows = []
    for key in (2, 3, 4, 5, 9, 10, 7):
        manual = key not in (9, 10)
        tasks = ["rank", "claims", "verify", "draft"] if manual else ["rank"]
        rows.append({"raw_item_id": key, "call_offset": len(calls) - 4,
                     "call_count": len(tasks), "lifecycle_state": "blocked",
                     "status": "human_review" if manual else "skipped",
                     "reason": "policy_requires_human_review" if manual else "ranking_rejected",
                     "lifecycle_reason": "separate_publication_approval_required" if key != 10
                     else "fallback_editorial_rejection"})
        calls.extend({"provider": "openai", "task": task, "status": "completed"}
                     for task in tasks)
    hosted = {"status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
              "materials": rows, "model_calls": 22, "packet_sizes": [5, 4],
              "not_started_count": 2, "omitted": {"6": "reserve_stopped", "8": "reserve_stopped"}}
    error = {"raw_item_id": 2, "error_type": "GeminiWorkerError",
             "error_phase": "http_error_429"}
    report = {"run_id": 23031, "status": "PRIMARY_PARTIAL", "remaining_eligible_count": 10,
              "gpt_deferred_count": 0, "remaining_gpt_event_count": 0,
              "processed_raw_item_ids": [1], "processing_errors": [error],
              "quota_fallback_ids": [3, 4, 5, 9, 10, 7, 8, 6], "quota_deferred_count": 8,
              "quota_fallback_count": 8, "hosted_gpt_fallback": hosted,
              "batch_preselection": {"status": "ranked", "submitted_count": 18,
                  "selected_ids": [3, 4, 5, 6, 7, 8], "media_extension_ids": [9, 10],
                  "full_review_ids": list(range(1, 11)), "deferred_ids": list(range(11, 21))}}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    state = {"last_editorial_at": NOW.isoformat()}
    assert _schedule_queue(state, tmp_path, queue_only=False, calls=calls,
                           quota={"reports": []}) == (True, "reserve_after_rank_quota")
    assert state["queue_series"]["target"] == [23031, *range(11, 21)]
    assert "settled_reserve" not in state["queue_series"]
    assert not _schedule_queue({}, tmp_path, queue_only=True, calls=calls, quota=None)[0]
    for index, change in ((2, {"task": "verify"}), (3, {"error_phase": "http_error_5xx"}),
                          (3, {"task": "draft"}), (5, {"task": "rank"}),
                          (6, {"status": "failed"}), (7, {"task": "repair_draft"})):
        changed = calls.copy()
        changed[index] = {**calls[index], **change}
        assert not reserve_target(report, changed)
    for change in ({"stop_reason": "time_budget"}, {"not_started_count": 1},
                   {"omitted": {"2": "reserve_stopped", "8": "reserve_stopped"}},
                   {"model_calls": 23}, {"materials": rows[1:]}):
        assert not reserve_target({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls)
    for change in ({"deferred_audit_ids": [1]}, {"remaining_eligible_count": 9},
                   {"processing_errors": [{**error, "raw_item_id": 21}]},
                   {"processing_errors": [{**error, "error_phase": "http_error_5xx"}, error]}):
        assert not reserve_target({**report, **change}, calls)
    rows[0]["reason"] = "selection_brief_missing"
    assert not reserve_target(report, calls)


def test_ranked_quota_balance_bound_to_full_cycle_and_complete_records(tmp_path):
    # №22985. Один 429, 13 вызовов на семь решений. В запасе 11 из 24.
    from relocant_media.ops.actions_runtime import _schedule_queue
    from relocant_media.ops.queue_cadence import previous_reserve_calls, ranked_reserve_balance

    calls = [{"provider": "gemini", "task": task, "status": "completed"}
             for task in ("batch_preselect", "rank")]
    calls.append({"provider": "gemini", "task": "rank", "status": "failed",
                  "error_phase": "http_error_429"})
    rows = []
    for key in range(2, 9):
        tasks = ["rank"] if key < 7 else ["rank", "claims", "verify", "draft"]
        rows.append({"raw_item_id": key, "call_offset": len(calls)-3, "call_count": len(tasks),
                     "status": "skipped" if key < 7 else "human_review",
                     "reason": "ranking_rejected" if key < 7 else "policy_requires_human_review",
                     "lifecycle_state": "blocked" if key < 7 else "waiting",
                     "lifecycle_reason": "fallback_editorial_rejection" if key < 7
                     else "waiting_for_owner_review_preparation"})
        calls.extend({"provider": "openai", "task": task, "status": "completed"}
                     for task in tasks)
    hosted = {"status": "processed", "materials": rows, "model_calls": 13,
              "packet_sizes": [5, 2]}
    report = {"run_id": 85, "status": "PRIMARY_PARTIAL", "remaining_eligible_count": 80,
              "gpt_deferred_count": 0, "processed_raw_item_ids": [1],
              "quota_fallback_ids": list(range(3, 9)), "quota_deferred_count": 6,
              "quota_fallback_count": 6, "hosted_gpt_fallback": hosted,
              "processing_errors": [{"raw_item_id": 2, "error_type": "GeminiWorkerError",
                                     "error_phase": "http_error_429"}],
              "batch_preselection": {"status": "ranked", "submitted_count": 25,
                  "selected_ids": list(range(1, 9)), "full_review_ids": list(range(1, 9)),
                  "deferred_ids": list(range(9, 26))}}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    state = {"last_editorial_at": NOW.isoformat(),
             "last_cycle": {"run_id": 85, "hosted_gpt_fallback": hosted}}
    assert _schedule_queue(state, tmp_path, queue_only=False, calls=calls,
                           quota={"reports": []}) == (True, "reserve_after_rank_quota")
    series = state["queue_series"]
    target = [85, *range(9, 19)]
    assert series["target"] == target and series["settled_reserve"] == [85, 13]
    assert previous_reserve_calls(state) == 13
    for change in ({"target": [86, *target[1:]]}, {"done": 1}, {"target": target[:6]},
                   {"target": [85, *([9]*10)]}, {"last": "mismatch"}, {"settled_reserve": [85, 6]}):
        assert previous_reserve_calls({**state, "queue_series": {**series, **change}}) is None
    for change in ({"model_calls": 12}, {"status": "failed"}, {"not_started_count": 1},
                   {"materials": rows[:-1]}, {"stop_reason": "call_budget"}):
        damaged = {**report, "hosted_gpt_fallback": {**hosted, **change}}
        assert ranked_reserve_balance(damaged, calls, target) is None
    assert ranked_reserve_balance(report, calls[:-1], target) is None
    assert ranked_reserve_balance(report, calls, target[:-1]) is None


def test_ranked_extra_only_after_five_decisions_with_same_unstarted_group():
    # №22991. После 19 вызовов в первом пакете осталось пять вызовов и пять тем.
    ids = tuple(range(9, 19))
    report = {"queue_only": True, "processed_raw_item_ids": [], "processing_errors": [],
              "lifecycle_fallback_ids": list(ids)}
    rows = []
    offset = 0
    for key, size in zip(ids[:5], (6, 4, 1, 4, 4), strict=True):
        rows.append({"raw_item_id": key, "status": "human_review" if size > 1 else "skipped",
                     "lifecycle_state": "blocked", "call_count": size, "call_offset": offset})
        offset += size
    tail = list(ids[5:])
    check = hosted_gpt_fallback._confirmed_tail
    assert check(report, rows, tail, 19, ids)
    scheduled = dict(rows[2], settled_for_queue=True, lifecycle_state="waiting",
                     lifecycle_reason="rejection_requires_audit", reason="ranking_rejected")
    assert check(report, [*rows[:2], scheduled, *rows[3:]], tail, 19, ids)
    scheduled["settled_for_queue"] = False
    assert not check(report, [*rows[:2], scheduled, *rows[3:]], tail, 19, ids)
    assert not check(report, rows, tail, 19)
    for change in ({"queue_only": False}, {"queue_first": True}, {"processing_errors": [{}]},
                   {"lifecycle_fallback_ids": list(ids[:-1])}, {"processed_raw_item_ids": [1]}):
        assert not check({**report, **change}, rows, tail, 19, ids)
    for damaged in (tail[:-1], [*tail[1:], 9], [*tail[1:], 44], [*tail[1:], tail[1]]):
        assert not check(report, rows, damaged, 19, ids)
    for change in ({"call_offset": 1}, {"status": "failed"}, {"lifecycle_state": "processing"}):
        assert not check(report, [{**rows[0], **change}, *rows[1:]], tail, 19, ids)
    assert not check(report, rows, tail, 18, ids)


@pytest.mark.parametrize(("previous", "expected"), [(0, 5), (13, 8)])
def test_ranked_media_uses_only_balance_before_claiming_second_batch(
    database, tmp_path, monkeypatch, previous, expected,
):
    now = datetime.now(NOW.tzinfo) - timedelta(minutes=8)
    with Session(database) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        for key in range(11, 21):
            session.add(RawItem(id=key, source_id=media.id, external_id=f"article-{key}",
                title=f"Vest broj {key}", url=f"https://nova.rs/vesti/{key}/",
                body=f"Detalji sektora {key}", published_at=now, published_at_precision="instant",
                ingested_at=now))
            session.flush()
            lifecycle_state(session, key, now=now)
        origin = SchedulerRun(task_key="editorial-primary:belgrade", task_type="editorial_primary",
            city="belgrade", status="partial", scheduled_for=now, started_at=now, finished_at=now,
            details={})
        session.add(origin)
        session.flush()
        run_id = origin.id
        origin.details = {
            "run_id": run_id, "status": "PRIMARY_PARTIAL", "remaining_eligible_count": 80,
            "window": {"since": (now-timedelta(hours=24)).isoformat(), "until": now.isoformat()},
            "gpt_deferred_count": 0, "processed_raw_item_ids": [1],
            "processing_errors": [{"raw_item_id": 2, "error_type": "GeminiWorkerError",
                                   "error_phase": "http_error_429"}],
            "batch_preselection": {"status": "ranked", "submitted_count": 12,
                "selected_ids": [1, 2], "full_review_ids": [1, 2],
                "deferred_ids": list(range(11, 21))},
        }
        session.commit()

    clients = []
    started = []

    def reject(engine, key, *args, **kwargs):
        costs = (6, 4, 1, 4, 4, 5, 5, 5, 5, 5)
        clients[0].calls += costs[len(started)]
        started.append(key)
        outcome = {"status": "skipped", "reason": "ranking_rejected",
                   "ranking": {"category": "politics"}}
        with Session(engine) as session:
            session.add(EditorialRun(raw_item_id=key, outcome=outcome,
                                     evidence={}, delivery_status="pending"))
            session.commit()
        return {"raw_item_id": key, **outcome}

    def forbidden(*args, **kwargs):
        pytest.fail("Запрещены сбор, вызовы внешних моделей и доставка")

    output = tmp_path / "reserve"
    monkeypatch.setenv("DATABASE_URL", str(database.url))
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    monkeypatch.setenv("EDITORIAL_ACTIONS_CHECKPOINT", "true")
    monkeypatch.setenv("EDITORIAL_SEND_ENABLED", "true")
    monkeypatch.setenv("GEMINI_MODEL", "fake-model")
    monkeypatch.setattr(server_cycle, "collect_sources", forbidden)
    monkeypatch.setattr(server_cycle.IsolatedGeminiProvider, "generate_json", forbidden)
    monkeypatch.setattr(server_cycle, "publish_pending", forbidden)
    monkeypatch.setattr(OpenAIResponsesProvider, "generate_json", forbidden)
    monkeypatch.setattr(OpenAIResponsesProvider, "check_access", lambda s: clients.append(s))
    monkeypatch.setattr(server_cycle, "prepare_reviewed", reject)
    monkeypatch.setattr(sys, "argv", ["server-cycle", "--queue-only", "--output", str(output),
        "--queue-prior-calls", str(previous), "--queue-reserve", str(run_id),
        *map(str, range(11, 21))])
    server_cycle.main()
    result = json.loads((output / "server-report.json").read_text(encoding="utf-8"))
    assert result["reserve_from_ranked"] and not result["sent_message_ids"]
    hosted = result["hosted_gpt_fallback"]
    assert hosted["packet_sizes"] == [5, 5]
    assert hosted["stop_reason"] == "call_budget"
    assert len(set(started)) == len(started) == expected
    assert hosted["not_started_count"] == 10 - expected
    assert hosted.get("call_limit", 24) == (35 if previous else 24)
    assert hosted["model_calls"] == (34 if previous else 19)
    assert previous + hosted["model_calls"] <= 48
    with Session(database) as session:
        for key in set(range(11, 21)) - set(started):
            state = lifecycle_state(session, key, now=datetime.now(NOW.tzinfo))
            assert state["attempts"] == state["fallback_attempts"] == 0
            assert state["deadline_at"] == (now + MATERIAL_TTL).isoformat()


def _seed_paused_audits(database, *, count=1, delay=86400):
    from relocant_media.services.material_lifecycle import (
        after_result,
        before_attempt,
        defer_for_quota,
    )

    with Session(database) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        for i in range(2, 2 + count):
            at = NOW - timedelta(minutes=20+i)
            session.add(RawItem(id=i, source_id=media.id, external_id=f"audit-{i}",
                title=f"Vest broj {i}", url=f"https://nova.rs/test/{i}/",
                body=f"Detalji sektora {i}", published_at=at, published_at_precision="instant",
                ingested_at=at))
            session.flush()
            assert before_attempt(session, i, now=at)
            session.add(EditorialRun(raw_item_id=i, created_at=at, delivery_status="pending",
                evidence={}, outcome={"status": "skipped", "reason": "ranking_rejected",
                    "ranking": {"should_process": False, "category": "sport"}}))
            session.flush()
            assert after_result(session, i, now=at)["next_action"] == "audit_rejection"
            assert defer_for_quota(session, i, now=NOW, seconds=delay, offer_fallback=False)
        session.commit()


def test_full_cycle_can_export_paused_audits_without_consuming_an_attempt(
    database, tmp_path, monkeypatch,
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(primary_cycle, "datetime", Clock)
    _seed_paused_audits(database, count=3)
    runtime = MaterialLifecycleRuntime(database, "belgrade", None, NOW, fallback_enabled=True)

    def sweep():
        current = runtime.reconcile()
        return list(current.due_ids), set(current.excluded_ids) | {1}

    def run(name, enabled=True, extra=False):
        return primary_cycle.run_cycle(
            database, city="belgrade", output=tmp_path / name, now=NOW,
            ingest=lambda: {"failures": 0, "queue_only": extra}, close_window=not extra,
            process=lambda _: pytest.fail("Пауза Gemini ещё действует"),
            lifecycle_due=sweep, refresh_until=True, renew_unstarted=enabled,
        )

    with Session(database) as session:
        before = lifecycle_state(session, 4, now=NOW)
    for report in (run("off", enabled=False), run("extra", extra=True)):
        assert "quota_audit_fallback_count" not in report
    report = run("full")
    assert report["status"] == "PRIMARY_PARTIAL"
    assert report["quota_audit_fallback_count"] == 2
    assert report["lifecycle_fallback_ids"] == [4, 3]
    with Session(database) as session:
        assert pending_gpt_ids(session, now=NOW) == {3, 4}
        assert lifecycle_state(session, 2, now=NOW)["next_action"] == "audit_rejection"
        state = lifecycle_state(session, 4, now=NOW)
        assert state["next_action"] == "fallback"
        assert state["deadline_at"] == before["deadline_at"]
        assert state["audit_attempts"] == state["fallback_attempts"] == 0
        assert state["unconfirmed_rejection_fallback"] and state["rejection_justified"] is None
        requests = build_hosted_requests(session, now=NOW, cycle_id=report["run_id"],
            current_only=True, selection=HostedSelection(),
            minimum_response_time=timedelta(minutes=5))
        assert requests


@pytest.mark.parametrize(("minutes", "slots", "expected"), [
    ((55, 55, 55, 55), 5, [2, 3, 4]),
    ((60, 40, 10), 3, [4, 3, 2]),
    ((61, 40, 10), 5, [4, 3]),
    ((30, 30, 30), 2, [2, 3]),
    ((4, 25, 25, 25), 3, [3, 4, 5]),
])
def test_reserve_third_paused_audit_only_when_all_three_due_within_an_hour(
    database, minutes, slots, expected,
):
    from relocant_media.services.material_lifecycle import _read_record, reserve_quota_audits

    _seed_paused_audits(database, count=len(minutes))
    with Session(database) as session, session.begin():
        ids = set(range(2, len(minutes) + 2))
        for key, remaining in enumerate(minutes, 2):
            row = _read_record(session, key)
            deadline = (NOW + timedelta(minutes=remaining)).isoformat()
            row.details = {**row.details, "deadline_at": deadline, "next_attempt_at": deadline}
        session.flush()
        assert reserve_quota_audits(session, now=NOW, slots=slots, eligible=ids) == expected
        for key in ids:
            state = _read_record(session, key).details
            assert state["next_action"] == ("fallback" if key in expected else "audit_rejection")
            assert state["fallback_attempts"] == state["audit_attempts"] == 0
            assert state["deadline_at"] == (NOW + timedelta(minutes=minutes[key-2])).isoformat()


@pytest.mark.parametrize("case", [
    "short", "changed", "host", "spent", "late", "outside", "none", "duplicate", "risk",
])
def test_reserve_paused_audits_only_for_eligible_unconfirmed_media(database, case):
    from relocant_media.services.material_lifecycle import _read_record, reserve_quota_audits

    _seed_paused_audits(database, delay=60 if case == "short" else 86400)
    with Session(database) as session:
        record = _read_record(session, 2)
        run = session.get(EditorialRun, 2)
        if case == "changed":
            session.get(RawItem, 2).title = "Changed"
        if case == "host":
            session.get(RawItem, 2).url = "https://example.org/news/"
        if case == "spent":
            record.details = {**record.details, "fallback_attempts": 1}
        if case == "duplicate":
            run.outcome = {**run.outcome, "reason": "event_already_reviewed"}
        if case == "risk":
            run.outcome = {**run.outcome, "ranking": {"should_process": False, "category": "law"}}
        session.flush()
        deadline = datetime.fromisoformat(record.details["deadline_at"])
        now = deadline - timedelta(minutes=4) if case == "late" else NOW
        assert not reserve_quota_audits(session, now=now, slots=0 if case == "none" else 1,
                                        eligible={1} if case == "outside" else {2})
        assert record.details["next_action"] == "audit_rejection"


def _seed_unstarted_quota(database, count=1):
    from relocant_media.services.material_lifecycle import defer_for_quota

    keys = list(range(2, 2 + count))
    with Session(database) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        for i in keys:
            at = NOW - timedelta(minutes=22+i)
            session.add(RawItem(id=i, source_id=media.id, external_id=f"quota-{i}",
                title=f"Vest broj {i}", url=f"https://nova.rs/test/{i}/",
                body=f"Detalji sektora {i}", published_at=at, published_at_precision="instant",
                ingested_at=at))
            session.flush()
            lifecycle_state(session, i, now=at)
            assert defer_for_quota(session, i, now=NOW, seconds=86400, offer_fallback=True)
        run = SchedulerRun(
            task_key="editorial-primary:belgrade", task_type="editorial_primary",
            city="belgrade", status="partial", scheduled_for=NOW,
            started_at=NOW-timedelta(seconds=35), finished_at=NOW,
            details={"quota_fallback_ids": keys, "quota_fallback_count": len(keys),
                     "queue_only": True, "processing_errors": [],
                     "window": {"since": (NOW-timedelta(hours=6)).isoformat(),
                                "until": NOW.isoformat()}},
        )
        session.add(run)
        session.commit()
        return run.id


def _two_quota_cycles(database, *, count=3, previous=3, age=40, **flags):
    origin = _seed_unstarted_quota(database, count=previous+count)
    now = NOW + timedelta(minutes=age)
    with Session(database) as session:
        first = session.get(SchedulerRun, origin)
        ids = first.details["quota_fallback_ids"]
        first.details = {**first.details, "quota_fallback_ids": ids[:previous],
                         "quota_fallback_count": previous}
        current = SchedulerRun(
            task_key=first.task_key, task_type=first.task_type, city="belgrade", status="partial",
            scheduled_for=now, started_at=now-timedelta(seconds=35), finished_at=now,
            details={**first.details, "queue_only": False, "quota_fallback_ids": ids[previous:],
                     "quota_fallback_count": count, "remaining_eligible_count": 0, **flags},
        )
        session.add(current)
        session.commit()
        return origin, current.id, now


def test_small_full_cycle_carries_previous_quota_in_its_own_packet(database):
    from relocant_media.services.gpt_fallback import validate_fallback_candidate

    first, second, now = _two_quota_cycles(database, previous=7)
    with Session(database) as session:
        selection = HostedSelection()
        packets = build_hosted_requests(session, now=now, cycle_id=second, current_only=False,
            selection=selection, minimum_response_time=timedelta(minutes=5))
        assert [p["scheduler_run_id"] for p in packets] == [second, first]
        assert selection.sizes == [3, 5] and selection.prior_quota_count == 5
        groups = [{r["raw_item_id"] for r in p["candidates"]} for p in packets]
        assert groups == [{9, 10, 11}, {4, 5, 6, 7, 8}]
        for packet in packets:
            for row in packet["candidates"]:
                validate_fallback_candidate(session, packet, row["raw_item_id"], now=now)


@pytest.mark.parametrize("flags", [
    {"queue_only": True}, {"scope_limited": True}, {"submissions_only": True},
    {"remaining_eligible_count": 1}, {"flight_review_ids": [5]}, {"age": 241},
    {"count": 6}, {"current_only": True},
])
def test_no_mixed_reserve_for_restricted_or_busy_pass(database, flags):
    current_only = flags.get("current_only", False)
    _, second, now = _two_quota_cycles(database, **flags)
    with Session(database) as session:
        selection = HostedSelection()
        packets = build_hosted_requests(
            session, now=now, cycle_id=second, current_only=current_only,
            selection=selection, minimum_response_time=timedelta(minutes=5))
        assert packets and all(p["scheduler_run_id"] == second for p in packets)
        assert selection.prior_quota_count == 0


def test_supplement_does_not_claim_or_charge_on_provider_outage(database):
    _, second, now = _two_quota_cycles(database)
    selection = HostedSelection()

    def unavailable():
        raise OpenAIQuotaUnavailable()

    result = run_hosted_fallback(database, second, check_access=unavailable, selection=selection,
        prepare=lambda _: pytest.fail("Провайдер недоступен"), clock=lambda: now,
        can_start=lambda: True)
    assert result["status"] == "provider_quota_exceeded"
    assert selection.sizes == [3, 3]
    with Session(database) as session:
        for key in range(2, 8):
            state = lifecycle_state(session, key, now=now)
            assert state["reason"] == "primary_quota_cooldown"
            assert state["attempts"] == state["fallback_attempts"] == 0


def test_hosted_gpt_refusal_schedules_audit_and_continues_next_article(database):
    from relocant_media.ops.material_errors import resolved_by_reserve
    from relocant_media.ops.queue_cadence import _assigned_decision
    from relocant_media.services.editorial import _snapshot_member
    from relocant_media.storage.models import Source

    cycle = _seed_unstarted_quota(database, count=2)
    started = []

    def reject(key):
        started.append(key)
        with Session(database) as session:
            item = session.get(RawItem, key)
            source = session.get(Source, item.source_id)
            outcome = dict(status="skipped", reason="ranking_rejected",
                           ranking=dict(should_process=False, category="city", relevance=0.1,
                                        confidence=0.8, rationale="Нет читательской ценности."))
            session.add(EditorialRun(raw_item_id=key, created_at=NOW, delivery_status="pending",
                outcome=outcome, evidence={"documents": [_snapshot_member(item, source)]}))
            session.commit()
        return {"raw_item_id": key, **outcome}

    result = hosted_gpt_fallback.run_hosted_fallback(
        database, cycle, prepare=reject, check_access=lambda: None,
        can_start=lambda: True, clock=lambda: NOW, model_calls=lambda: len(started),
        current_only=True,
    )
    assert sorted(started) == [2, 3]
    result["model_calls"] = len(started)
    calls = [dict(provider="openai", status="completed", task="rank") for _ in started]
    for row in result["materials"]:
        key = row["raw_item_id"]
        assert row["lifecycle_reason"] == "rejection_requires_audit"
        assert row["settled_for_queue"] and resolved_by_reserve(result, key, calls)
        assert _assigned_decision(row, {key: ["rank"]})
        assert not _assigned_decision(row, {key: ["claims"]})
        with Session(database) as session:
            assert lifecycle_state(session, key, now=NOW)["next_action"] == "audit_rejection"
        row.pop("settled_for_queue")
        assert not resolved_by_reserve(result, key, calls)
        assert not _assigned_decision(row, {key: ["rank"]})


@pytest.mark.parametrize("reason", ["time_budget", "call_budget"])
def test_local_limit_restores_quota_wait_and_verifies_release(database, reason):
    from relocant_media.ai.openai_responses import OpenAICycleBudgetExceeded

    cycle = _seed_unstarted_quota(database, count=2)
    used = [17]

    def prepare(key):
        used[0] = 24
        raise OpenAICycleBudgetExceeded(reason)

    result = run_hosted_fallback(database, cycle, prepare=prepare, clock=lambda: NOW,
                                 check_access=lambda: None, can_start=lambda: True,
                                 model_calls=lambda: used[0])
    row, = result["materials"]
    assert row["lifecycle_reason"] == "primary_quota_cooldown"
    assert result["not_started_count"] == 1
    assert bool(row.get("retry_released")) == (reason == "call_budget")
    if reason == "call_budget":
        assert row["call_count"] == 7 and row["call_offset"] == 17
    with Session(database) as session:
        for key in (2, 3):
            state = lifecycle_state(session, key, now=NOW)
            assert state["attempts"] == state["fallback_attempts"] == 0
            assert state.get("fallback_reply_lease") is None
            assert state["next_action"] == "retry_prepare"


def test_fresh_request_for_unstarted_quota_after_four_hours(database, tmp_path, monkeypatch):
    # №22984. Пауза до конца срока, первое предложение осталось без вызова.
    from relocant_media.services.gpt_fallback import (
        FallbackValidationError,
        renew_quota_media,
        validate_fallback_candidate,
    )

    origin = _seed_unstarted_quota(database)
    later = NOW + timedelta(hours=4, minutes=22)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return later

    monkeypatch.setattr(primary_cycle, "datetime", Clock)
    runtime = MaterialLifecycleRuntime(database, "belgrade", None, later, fallback_enabled=True)
    args = dict(current_only=True, minimum_response_time=timedelta(minutes=5))
    with Session(database) as session:
        old = build_hosted_requests(session, now=NOW, cycle_id=origin,
                                    selection=HostedSelection(), **args)[0]
        assert not pending_gpt_ids(session, now=later)
        assert not renew_quota_media(session, now=NOW+timedelta(hours=4), slots=1)
        assert renew_quota_media(session, now=later, slots=1) == [2]
        before = lifecycle_state(session, 2, now=later)
        assert before["next_attempt_at"] == before["deadline_at"]

    def sweep():
        current = runtime.reconcile()
        return list(current.due_ids), set(current.excluded_ids) | {1}

    def run(name, enabled=True, extra=False):
        return primary_cycle.run_cycle(
            database, city="belgrade", output=tmp_path / name, now=later,
            ingest=lambda: {"failures": 0, "queue_only": extra}, close_window=not extra,
            process=lambda _: pytest.fail("Пауза Gemini ещё действует"),
            lifecycle_due=sweep, refresh_until=True, renew_unstarted=enabled,
        )

    for report in (run("off", enabled=False), run("extra", extra=True)):
        assert "renewed_quota_media_count" not in report
    report = run("full")
    assert report["status"] == "PRIMARY_PARTIAL", report
    assert report["renewed_quota_media_count"] == 1 and report["lifecycle_fallback_ids"] == [2]
    assert "renewed_quota_media_count" not in run("next")
    with Session(database) as session:
        assert lifecycle_state(session, 2, now=later) == before
        with pytest.raises(FallbackValidationError):
            validate_fallback_candidate(session, old, 2, now=later)
        packets = build_hosted_requests(session, now=later, cycle_id=report["run_id"],
                                        selection=HostedSelection(), **args)
        assert len(packets) == 1
        packet = packets[0]
        assert [item["raw_item_id"] for item in packet["candidates"]] == [2]
        assert packet["candidates"][0]["respond_by"] == before["deadline_at"]
        validate_fallback_candidate(session, packet, 2, now=later)
        assert hosted_gpt_fallback._claim_fallback(session, 2, now=later)
        assert lifecycle_state(session, 2, now=later)["fallback_attempts"] == 1


def test_quota_renewal_keeps_deadlines_source_and_limits(database):
    from relocant_media.services.gpt_fallback import renew_quota_media
    from relocant_media.services.material_lifecycle import _read_record
    from relocant_media.storage.models import Source

    origin = _seed_unstarted_quota(database, count=3)
    later = NOW + timedelta(hours=5)
    with Session(database) as session:
        def check():
            return renew_quota_media(session, now=later, slots=3)
        assert check() == [4, 3, 2]
        assert renew_quota_media(session, now=later, slots=1) == [4]
        assert not renew_quota_media(session, now=later, slots=0)
        assert not renew_quota_media(session, now=later+timedelta(minutes=32), slots=3)
        record = _read_record(session, 4)
        previous = record.details
        for change in ({"next_attempt_at": later.isoformat()}, {"attempts": 1},
                       {"fallback_attempts": 1}, {"audit_attempts": 1}, {"delivery_attempts": 1},
                       {"updated_at": later.isoformat()}, {"reason": "comparison_unavailable"},
                       {"fallback_reply_lease": "busy"}, {"replacement_raw_item_id": 2}):
            record.details = {**previous, **change}
            session.flush()
            assert check() == [3, 2], change
        record.details = previous
        raw = session.get(RawItem, 4)
        raw.url = "https://unregistered.example/article/"
        session.flush()
        assert check() == [3, 2]
        source = session.get(Source, raw.source_id)
        source.high_risk = True
        session.flush()
        assert not check()
        source.high_risk = False
        run = session.get(SchedulerRun, origin)
        run.details = {**run.details, "quota_fallback_ids": [3, 2, 2]}
        session.flush()
        assert not check()


def test_quota_renewal_yields_to_current_group_and_preserves_packet_cap(
    database, tmp_path, monkeypatch,
):
    from relocant_media.services.gpt_fallback import _failed_ids

    _seed_unstarted_quota(database, count=10)
    later = NOW + timedelta(hours=4, minutes=22)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return later

    monkeypatch.setattr(primary_cycle, "datetime", Clock)
    runtime = MaterialLifecycleRuntime(database, "belgrade", None, later,
        fallback_enabled=True, cooldown_remaining=lambda task: 300)
    selected = []

    def process(raw_id):
        selected.append(raw_id)
        return runtime.process(raw_id, lambda _: pytest.fail("Нет обращения к Gemini на паузе"))

    report = primary_cycle.run_cycle(
        database, city="belgrade", output=tmp_path / "shared", now=later,
        ingest=lambda: {"failures": 0}, refresh_until=True,
        process=process, renew_unstarted=True,
        lifecycle_due=lambda: ([], set(runtime.reconcile().excluded_ids)),
    )
    assert selected == [1] and report["quota_fallback_ids"] == [1], report
    assert report["renewed_quota_media_count"] == 9
    with Session(database) as session:
        run = session.get(SchedulerRun, report["run_id"])
        assert _failed_ids(run, later) == [1, *range(11, 2, -1)]
        packets = build_hosted_requests(
            session, now=later, cycle_id=run.id, current_only=True,
            selection=HostedSelection(), minimum_response_time=timedelta(minutes=5),
        )
        assert [len(p["candidates"]) for p in packets] == [5, 5]
        keys = [r["raw_item_id"] for p in packets for r in p["candidates"]]
        assert keys == [1, *range(11, 2, -1)]
