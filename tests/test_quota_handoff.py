"""Пауза провайдера не является попыткой подготовки очередной карточки."""

import json
import subprocess
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session
from test_gpt_fallback_service import NOW, package_for_request, seed_fallback

from relocant_media.ai import gemini_process as worker
from relocant_media.ai.model_roles import RoleRoutedProvider
from relocant_media.ai.openai_responses import OpenAIQuotaUnavailable
from relocant_media.ops import primary_cycle
from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services.gpt_fallback import build_request
from relocant_media.services.material_lifecycle import MATERIAL_TTL, lifecycle_state
from relocant_media.services.material_lifecycle_runtime import MaterialLifecycleRuntime
from relocant_media.services.package_import import import_package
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
