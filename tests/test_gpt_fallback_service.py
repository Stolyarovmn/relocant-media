import copy
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from facts_check_helpers import bind_facts_check
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from test_editorial_package import bind_context, package_payload, parse
from test_editorial_pipeline import _document
from test_linked_tour_map import ARTICLE as TOUR_ARTICLE
from test_linked_tour_map import HTML as TOUR_HTML
from test_linked_tour_map import INDEX as TOUR_INDEX
from test_linked_tour_map import LINK as TOUR_LINK
from test_linked_tour_map import ORGANIZER as TOUR_ORGANIZER

from relocant_media.ai.package import (
    EditorialPackage,
    PackageEvidence,
    canonical_json,
    draft_sha256,
)
from relocant_media.collectors.base import RawItem as CollectedRawItem
from relocant_media.collectors.linked_tour_map import ORGANIZER_INDEX, parse_tour_place
from relocant_media.collectors.linked_tour_map import SOURCE_ID as TOUR_MAP_SOURCE
from relocant_media.collectors.ticket_vision_events import TicketCardUnavailable, parse_ticket_event
from relocant_media.domain.city_profile import load_city_profile
from relocant_media.domain.editorial_products import EditorialPresentation
from relocant_media.domain.policy import SOURCE_REPLACED_REASON
from relocant_media.ingestion.persistence import capture_collected_batch, sync_source
from relocant_media.ops import server_cycle
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services import gpt_fallback, gpt_refresh
from relocant_media.services.editorial_products import present_draft
from relocant_media.services.material_lifecycle import (
    after_error,
    before_attempt,
    lifecycle_state,
    sweep_materials,
)
from relocant_media.services.native_map import bind_native_map_draft
from relocant_media.services.package_import import import_package
from relocant_media.sources.registry import load_source_registry
from relocant_media.storage.models import Base, EditorialRun, Post, RawItem, Source, Submission

NOW = datetime(2026, 11, 12, 12, tzinfo=UTC)


def seed_fallback(session: Session) -> tuple[RawItem, SchedulerRun]:
    from pathlib import Path

    config = next(
        source
        for source in load_source_registry(Path("cities/belgrade/sources"))
        if source.id == "city_beograd_news"
    )
    source = Source(
        id=config.id,
        city="belgrade",
        name=config.name,
        url=str(config.url),
        source_type=config.source_type,
        trust=Decimal(str(config.trust)),
        ownership=config.ownership,
        high_risk=config.policy.high_risk,
        auto_publish=config.policy.auto_publish,
        enabled=True,
    )
    session.add(source)
    session.flush()
    doc = _document()
    raw = RawItem(
        source_id=source.id,
        external_id="fallback-1",
        url=doc.url,
        title=doc.title,
        body=doc.body,
        published_at=NOW - timedelta(minutes=30),
        published_at_precision="instant",
        ingested_at=NOW - timedelta(minutes=30),
    )
    session.add(raw)
    session.flush()
    run = SchedulerRun(
        task_key="editorial-primary:belgrade",
        task_type="editorial_primary",
        city="belgrade",
        status="partial",
        scheduled_for=NOW - timedelta(minutes=20),
        started_at=NOW - timedelta(minutes=20),
        finished_at=NOW - timedelta(minutes=5),
        details={
            "processing_errors": [
                {
                    "raw_item_id": raw.id,
                    "error_type": "GeminiWorkerError",
                    "private_diagnostic": "НЕ ЭКСПОРТИРОВАТЬ",
                }
            ]
        },
    )
    session.add(run)
    session.commit()
    return raw, run


def package_for_request(
    request: dict, *, manual_category: str | None = None,
) -> EditorialPackage:
    candidate = request["candidates"][0]
    primary = candidate["documents"][0]
    profile = load_city_profile("belgrade")
    payload = package_payload()
    payload.update(
        version=2,
        policy_version="subscription-editorial-v2",
        raw_item_id=candidate["raw_item_id"],
        source_id=candidate["source_id"],
        article_id=candidate["article_id"],
        evidence={key: primary[key] for key in PackageEvidence.model_fields},
        event={
            "event_key": candidate["event_key"],
            "editorial_rule_version": "belgrade-editorial-v2",
            "documents": candidate["documents"],
        },
    )
    payload["outcome"]["ranking"]["selection"] = {
        "policy_version": profile.policy_version,
        "profile_sha256": profile.sha256,
        "audience": "Жители района Звездара",
        "benefit": "Заранее подготовить запас воды",
        "novelty": "Опубликованы часы отключения воды",
        "why_now": "Жителям предстоит отключение",
        "rubric_id": "city_changes",
        "locality": "city",
        "value_kind": "action",
        "evidence_refs": [
            {"source_id": primary["source_id"], "url": primary["url"], "quote": primary["body"]}
        ],
    }
    if manual_category is not None:
        payload["outcome"]["ranking"]["category"] = manual_category
        payload["outcome"]["status"] = "human_review"
        payload["outcome"]["reason"] = "package_requires_review"
    for claim in payload["outcome"]["claims"]["claims"]:
        for citation in claim["citations"]:
            citation.update(source_id=primary["source_id"], url=primary["url"])
    presentation = EditorialPresentation.model_validate_json(
        json.dumps(candidate["presentation_by_rubric"]["city_changes"])
    )
    original = parse(payload)
    draft = present_draft(
        original.outcome.draft, presentation, category=original.outcome.ranking.category,
    )
    payload["outcome"]["draft"] = draft.model_dump(mode="json")
    payload["presentation"] = bind_native_map_draft(presentation, draft).model_dump(mode="json")
    for review in payload["reviews"]:
        review.update(
            article_id=candidate["article_id"],
            source_id=candidate["source_id"],
            reviewed_at=request["created_at"],
            draft_sha256=draft_sha256(draft),
        )
    bind_facts_check(payload)
    bind_context(payload)
    return parse(payload)


@pytest.fixture
def fallback_session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        raw, run = seed_fallback(session)
        yield session, raw, run
    engine.dispose()


def test_fresh_queue_leaves_previous_gpt_work_for_regular_pass(fallback_session):
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback

    session, raw, run = fallback_session
    result = run_hosted_fallback(session.get_bind(), run.id + 100, current_only=True,
        prepare=lambda _: pytest.fail("Старое задание"), clock=lambda: NOW,
        check_access=lambda: pytest.fail("Обращение к провайдеру"), can_start=lambda: True)
    assert result == {"status": "no_pending_candidates", "materials": []}
    assert raw.id in gpt_fallback.pending_gpt_ids(session, now=NOW)


def test_changed_source_keeps_failed_state_and_exact_usage(fallback_session):
    from relocant_media.ai.diagnostics import ReviewEvidenceChanged
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback

    session, raw, run = fallback_session
    spent = []

    def prepare(key):
        spent.extend([key] * 5)
        raise ReviewEvidenceChanged("Новая версия")

    result = run_hosted_fallback(
        session.get_bind(), run.id, prepare=prepare, model_calls=lambda: len(spent),
        clock=lambda: NOW, check_access=lambda: None, can_start=lambda: True)
    row, = result["materials"]
    assert row["status"] == "failed" and row["lifecycle_state"] == "blocked"
    assert row["error_type"] == "ReviewEvidenceChanged" and row["raw_item_id"] == raw.id
    assert row["call_count"] == 5 and row["call_offset"] == 0


def test_hosted_fallback_uses_reserved_attempt_and_keeps_saved_decision(fallback_session):
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback

    session, raw, run = fallback_session
    raw_id = raw.id
    request = gpt_fallback.build_request(session, now=NOW, scheduler_run_id=run.id)
    assert request is not None
    package = package_for_request(request)
    calls = []

    def prepare(selected_id):
        assert selected_id == raw_id
        calls.append(selected_id)
        with Session(session.get_bind()) as worker:
            assert lifecycle_state(worker, selected_id, now=NOW)["attempt_kind"] == "fallback"
            saved = import_package(worker, package, now=NOW)
            return {"raw_item_id": selected_id, "status": saved.outcome["status"],
                    "reason": saved.outcome["reason"]}

    report = run_hosted_fallback(
        session.get_bind(), run.id, prepare=prepare,
        check_access=lambda: None, can_start=lambda: True, clock=lambda: NOW,
    )
    assert report["status"] == "processed"
    assert report["materials"][0]["status"] == "ready"
    assert report["materials"][0]["lifecycle_state"] == "ready"
    session.expire_all()
    assert lifecycle_state(session, raw_id, now=NOW)["fallback_attempts"] == 1
    assert session.get(EditorialRun, raw_id).delivery_status == "pending"
    assert run_hosted_fallback(
        session.get_bind(), run.id, prepare=prepare, check_access=lambda: None,
        can_start=lambda: True, clock=lambda: NOW,
    )["status"] == "no_pending_candidates"
    assert calls == [raw_id]


@pytest.mark.parametrize("decision,reason,tasks", [
    ("skipped", "ranking_rejected", ["rank"]),
    ("blocked", "ungrounded_citation", ["rank", "claims", "claims"]),
])
def test_recovered_model_can_continue_after_rejection_with_policy_block(
    fallback_session, tmp_path, decision, reason, tasks,
):
    from relocant_media.ops.actions_runtime import _queue_decision
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback

    session, raw, run = fallback_session
    raw_id = raw.id

    def reject(selected_id):
        assert selected_id == raw_id
        outcome = {"status": decision, "reason": reason,
                   "ranking": {"category": "politics"}}
        with Session(session.get_bind()) as worker:
            worker.add(EditorialRun(raw_item_id=selected_id, outcome=outcome, evidence={},
                                     delivery_status="pending"))
            worker.commit()
        return {"raw_item_id": selected_id, **outcome}

    hosted = run_hosted_fallback(session.get_bind(), run.id, prepare=reject, clock=lambda: NOW,
                                 check_access=lambda: None, can_start=lambda: True)
    assert hosted["materials"] == [{
        "raw_item_id": raw_id, "status": decision, "reason": reason,
        "lifecycle_state": "blocked", "lifecycle_reason": "separate_publication_approval_required",
    }]
    session.expire_all()
    saved = session.get(EditorialRun, raw_id)
    assert saved.post_id is None and saved.outcome["status"] == "blocked"
    assert saved.outcome["_lifecycle_block"]["previous_reason"] == reason
    assert not before_attempt(session, raw_id, now=NOW)
    stamp = (NOW - timedelta(seconds=20)).isoformat()
    report = {"status": "PRIMARY_PARTIAL", "processed_raw_item_ids": [raw_id + 1],
              "processing_errors": [{"raw_item_id": raw_id, "error_type": "GeminiWorkerError",
                                     "scope": "gemini_5xx", "error_phase": "http_error_5xx",
                                     "call_started_at": stamp}],
              "remaining_eligible_count": 105, "gpt_deferred_count": 0,
              "hosted_gpt_fallback": {**hosted, "model_calls": len(tasks)}}
    calls = [
        {"provider": "gemini", "model": "test", "task": "rank", "status": "failed",
         "occurred_at": stamp, "duration_seconds": 1.784, "error_phase": "http_error_5xx"},
        {"provider": "gemini", "model": "test", "task": "rank", "status": "completed",
         "occurred_at": (NOW - timedelta(seconds=13)).isoformat()},
    ]
    calls.extend({"provider": "openai", "model": "reserve", "task": task,
                  "status": "completed", "occurred_at": (NOW + timedelta(seconds=i)).isoformat()}
                 for i, task in enumerate(tasks))
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert _queue_decision(tmp_path, calls=calls) == (True, "recovered_gemini_5xx")
    assert not before_attempt(session, raw_id, now=NOW, channel="fallback")


def test_spent_gpt_attempt_preserves_primary_repair_even_on_stale_claim(fallback_session):
    from relocant_media.domain.dedup import event_key
    from relocant_media.ops.gpt_fallback_worker import FallbackClaimError, _claim_fallback
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback
    from relocant_media.services.editorial import _candidate, _snapshot_member
    from relocant_media.services.editorial import _document as document

    session, raw, run = fallback_session
    engine, raw_id, cycle_id = session.get_bind(), raw.id, run.id
    start = NOW - timedelta(minutes=6)
    assert before_attempt(session, raw_id, now=start)
    after_error(session, raw_id, "GeminiWorkerError", now=start)
    session.commit()

    def prepare(selected_id):
        assert selected_id == raw_id
        with Session(engine) as worker:
            item = worker.get(RawItem, raw_id)
            source = worker.get(Source, item.source_id)
            evidence = {**document(item).model_dump(mode="json"), "city": source.city,
                        "documents": [_snapshot_member(item, source)],
                        "event_key": event_key(_candidate(item))}
            outcome = {"status": "human_review", "reason": "selection_ungrounded_evidence"}
            worker.add(EditorialRun(raw_item_id=raw_id, created_at=NOW, evidence=evidence,
                                    delivery_status="pending", outcome=outcome))
            worker.commit()
        return {"raw_item_id": raw_id, **outcome}

    first = run_hosted_fallback(engine, cycle_id, prepare=prepare, check_access=lambda: None,
                                can_start=lambda: True, clock=lambda: NOW)
    assert first["materials"][0]["lifecycle_state"] == "waiting"
    session.expire_all()
    retry = NOW + timedelta(minutes=6)
    saved = copy.deepcopy(lifecycle_state(session, raw_id, now=NOW))
    assert (saved["next_action"], saved["attempts"], saved["fallback_attempts"]) == ("repair", 1, 1)
    assert raw_id not in gpt_fallback.pending_gpt_ids(session, now=NOW)
    assert gpt_fallback.build_request(session, now=NOW) is None
    session.commit()
    replay = run_hosted_fallback(engine, cycle_id, prepare=prepare, clock=lambda: NOW,
        check_access=lambda: pytest.fail("No new GPT access"), can_start=lambda: True)
    assert replay["status"] == "no_pending_candidates"

    # A request exported before the first reply may still arrive after that reply.
    with pytest.raises(FallbackClaimError):
        _claim_fallback(session, raw_id, now=NOW)
    assert not before_attempt(session, raw_id, now=NOW, channel="fallback")
    assert lifecycle_state(session, raw_id, now=NOW) == saved
    assert sweep_materials(session, city="belgrade", now=retry).due_ids == (raw_id,)
    assert before_attempt(session, raw_id, now=retry)
    closed = after_error(session, raw_id, "GeminiWorkerError", now=retry).details
    assert (closed["attempts"], closed["fallback_attempts"]) == (2, 1)
    assert closed["reason"] == "attempt_budget_exhausted"
    assert gpt_fallback.build_request(session, now=retry) is None


def test_format_failure_keeps_call_range_after_claim_is_closed(fallback_session):
    from relocant_media.ai.provider import StructuredOutputError
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback

    session, raw, run = fallback_session
    counter = 0

    def prepare(key):
        nonlocal counter
        counter += 3
        try:
            json.loads("{")
        except json.JSONDecodeError as exc:
            raise StructuredOutputError("format", stage="verify") from exc

    result = run_hosted_fallback(
        session.get_bind(), run.id, prepare=prepare, check_access=lambda: None,
        can_start=lambda: True, clock=lambda: NOW, model_calls=lambda: counter,
    )
    [row] = result["materials"]
    assert row["raw_item_id"] == raw.id
    assert row["scope"] == "material_format"
    assert (row["call_offset"], row["call_count"]) == (0, 3)
    assert row["lifecycle_reason"] == "fallback_attempt_failed"


@pytest.mark.parametrize("changed", [False, True])
def test_hosted_failure_is_scoped_only_for_live_evidence_changes(fallback_session, changed):
    from relocant_media.ai.independent_reviews import require_unchanged_review_sources
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback

    session, raw, run = fallback_session

    def prepare(raw_id):
        if changed:
            require_unchanged_review_sources((_document(),), ())
        raise ValueError("PRIVATE evidence text")

    result = run_hosted_fallback(
        session.get_bind(), run.id, prepare=prepare, check_access=lambda: None,
        can_start=lambda: True, clock=lambda: NOW,
    )
    [row] = result["materials"]
    assert row["raw_item_id"] == raw.id and row["status"] == "failed"
    assert row["failure_step"] == "prepare"
    assert row["lifecycle_state"] == "blocked"
    assert row["lifecycle_reason"] == "fallback_attempt_failed"
    assert "PRIVATE" not in json.dumps(result)
    if changed:
        assert row["scope"] == "evidence_changed"
        assert row["error_site"].startswith("independent_reviews.py:")
    else:
        assert "scope" not in row and row["error_type"] == "ValueError"
    session.expire_all()
    assert lifecycle_state(session, raw.id, now=NOW)["state"] == "blocked"
    assert session.get(EditorialRun, raw.id) is None


def test_hosted_queue_pass_does_not_reclaim_isolated_item(fallback_session):
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback

    session, raw, run = fallback_session
    result = run_hosted_fallback(
        session.get_bind(), run.id, prepare=lambda _: pytest.fail("unexpected retry"),
        check_access=lambda: pytest.fail("unexpected provider call"),
        can_start=lambda: True, clock=lambda: NOW, skip_raw_id=raw.id,
    )
    assert result == {"status": "no_valid_candidates", "materials": []}
    assert lifecycle_state(session, raw.id, now=NOW)["fallback_attempts"] == 0


def test_hosted_gpt_reports_call_budget_before_claiming(fallback_session, tmp_path, monkeypatch):
    from functools import partial

    from relocant_media.ai.openai_responses import OpenAIResponsesProvider
    from relocant_media.ops import hosted_gpt_fallback, server_cycle

    session, raw, run = fallback_session
    monkeypatch.setattr(
        hosted_gpt_fallback, "run_hosted_fallback",
        partial(hosted_gpt_fallback.run_hosted_fallback, clock=lambda: NOW),
    )
    monkeypatch.setattr(
        OpenAIResponsesProvider, "check_access", lambda reserve: setattr(reserve, "calls", 22),
    )
    monkeypatch.setattr(
        server_cycle, "prepare_reviewed", lambda *a, **kw: pytest.fail("Лишний вызов модели"),
    )
    report = server_cycle._process_hosted_gpt(session.get_bind(), run.id, tmp_path, "test-key")
    first_deadline = datetime.fromisoformat(report.pop("first_respond_by"))
    assert first_deadline >= NOW + timedelta(minutes=5)
    assert report == {
        "status": "budget_or_provider_unavailable", "materials": [], "model_calls": 22,
        "stop_reason": "call_budget", "not_started_count": 1, "packet_sizes": [1],
        "omitted": {str(raw.id): "reserve_stopped"},
    }
    assert session.get(EditorialRun, raw.id) is None
    assert lifecycle_state(session, raw.id, now=NOW)["fallback_attempts"] == 0


@pytest.mark.parametrize("primary_retry", [True, False])
def test_cycle_call_cap_during_gpt_preparation_preserves_the_remaining_route(
    fallback_session, primary_retry,
):
    from relocant_media.ai.openai_responses import MAX_CALLS, OpenAIResponsesProvider
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback
    from relocant_media.services.material_lifecycle import FALLBACK_WAIT, RETRY_DELAY

    session, raw, run = fallback_session
    raw_id, cycle_id = raw.id, run.id
    assert before_attempt(session, raw_id, now=NOW)
    first = after_error(session, raw_id, "GeminiWorkerError", now=NOW)
    current = NOW
    if not primary_retry:
        current += RETRY_DELAY
        assert before_attempt(session, raw_id, now=current)
        after_error(session, raw_id, "GeminiWorkerError", now=current)
    original_deadline = first.details["deadline_at"]
    session.commit()
    calls = []

    def handle(request):
        calls.append(request.method)
        return httpx.Response(200, json={"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "{}"}]},
        ]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        reserve = OpenAIResponsesProvider(client, "test-key")
        reserve.calls = MAX_CALLS - 6

        def prepare(selected):
            assert selected == raw_id
            for _ in range(7):
                reserve.generate_json(task="review", prompt="PRIVATE", system_instruction="",
                                      response_schema={})
            pytest.fail("Extra HTTP call after reaching the cap")

        report = run_hosted_fallback(session.get_bind(), cycle_id, prepare=prepare,
            check_access=lambda: None, can_start=reserve.can_start, clock=lambda: current)
        assert reserve.stop_reason == "call_budget" and reserve.calls == MAX_CALLS
    assert calls == ["POST"] * 6
    assert report["status"] == "budget_or_provider_unavailable"
    assert report["not_started_count"] == 0 and report["materials"][0]["status"] == "waiting"
    assert report["materials"][0]["reason"] == "cycle_budget_exhausted"
    assert datetime.fromisoformat(report["first_respond_by"]) == current + FALLBACK_WAIT
    assert "PRIVATE" not in json.dumps(report)
    session.expire_all()
    state = lifecycle_state(session, raw_id, now=current)
    assert state["deadline_at"] == original_deadline
    assert state["fallback_attempts"] == 0 and state["fallback_reply_lease"] is None
    assert session.get(EditorialRun, raw_id) is None
    if primary_retry:
        assert state["next_action"] == "retry_prepare" and state["attempts"] == 1
        assert not before_attempt(session, raw_id, now=NOW)
        assert before_attempt(session, raw_id, now=NOW+FALLBACK_WAIT+timedelta(minutes=1))
    else:
        assert state["state"] == "waiting_fallback" and state["attempts"] == 2
        assert state["reason"] == "fallback_cycle_budget_exhausted"
        assert gpt_fallback.build_request(session, now=current) is not None
        closed = lifecycle_state(session, raw_id, now=current+FALLBACK_WAIT)
        assert closed["reason"] == "fallback_deadline_exceeded"


@pytest.mark.parametrize("reason", ["lost", "expired", "http_error"])
def test_local_budget_release_requires_a_live_lease_and_no_provider_failure(
    fallback_session, reason,
):
    from relocant_media.ai.openai_responses import OpenAICycleBudgetExceeded, OpenAIReserveError
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback
    from relocant_media.services.material_lifecycle import ATTEMPT_LEASE, _read_record

    session, raw, run = fallback_session
    engine, raw_id, cycle_id = session.get_bind(), raw.id, run.id
    current = NOW

    def prepare(selected):
        nonlocal current
        if reason == "http_error":
            raise OpenAIReserveError("OpenAI HTTP 503")
        if reason == "lost":
            with Session(engine) as other:
                ledger = _read_record(other, selected)
                ledger.details = {**ledger.details, "fallback_reply_lease": "another"}
                other.commit()
        else:
            current += ATTEMPT_LEASE
        raise OpenAICycleBudgetExceeded("time_budget")

    report = run_hosted_fallback(engine, cycle_id, prepare=prepare, check_access=lambda: None,
                                 can_start=lambda: True, clock=lambda: current)
    session.expire_all()
    state = lifecycle_state(session, raw_id, now=current)
    assert state["fallback_attempts"] == 1
    if reason == "lost":
        assert state["state"] == "processing" and state["fallback_reply_lease"] == "another"
        assert report["materials"][0]["reason"] == "claim_lost"
    else:
        assert state["state"] == "blocked" and state["reason"] == "fallback_attempt_failed"
        assert report["materials"][0]["status"] != "waiting"


def test_hosted_fallback_does_not_claim_candidate_if_provider_access_fails(fallback_session):
    from relocant_media.ai.openai_responses import OpenAIReserveError
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback

    session, raw, run = fallback_session

    def no_access():
        raise OpenAIReserveError("OpenAI HTTP 401")

    report = run_hosted_fallback(
        session.get_bind(), run.id, prepare=lambda _: pytest.fail("Модель недоступна"),
        check_access=no_access, can_start=lambda: True, clock=lambda: NOW,
    )
    assert report["status"] == "provider_unavailable"
    assert session.get(EditorialRun, raw.id) is None
    assert lifecycle_state(session, raw.id, now=NOW)["fallback_attempts"] == 0


def test_hosted_reserve_releases_attempt_when_openai_credits_run_out(fallback_session):
    import httpx

    from relocant_media.ai.openai_responses import OpenAIResponsesProvider
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback
    from relocant_media.services.material_lifecycle import adopt_fallback_request

    session, raw, run = fallback_session
    assert adopt_fallback_request(session, raw.id, now=NOW)
    session.commit()
    request = gpt_fallback.build_request(session, now=NOW, scheduler_run_id=run.id)
    assert request is not None
    seen = []

    def handle(http_request):
        seen.append(http_request.method)
        if http_request.method == "GET":
            return httpx.Response(200, json={"object": "model"})
        return httpx.Response(429, json={"error": {"code": "credit_balance_exhausted"}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        reserve = OpenAIResponsesProvider(client, "test-key")
        report = run_hosted_fallback(
            session.get_bind(), run.id, check_access=reserve.check_access,
            can_start=reserve.can_start, clock=lambda: NOW,
            prepare=lambda _: reserve.generate_json(
                task="rank", system_instruction="JSON", prompt="Источник",
                response_schema={"type": "object"},
            ),
        )
    assert report == {"status": "provider_quota_exceeded", "materials": []}
    assert seen == ["GET", "POST"]
    session.expire_all()
    assert session.get(EditorialRun, raw.id) is None
    state = lifecycle_state(session, raw.id, now=NOW)
    assert state["state"] == "waiting_fallback"
    assert state["fallback_attempts"] == 0
    retried = gpt_fallback.build_request(session, now=NOW, scheduler_run_id=run.id)
    assert retried is not None
    assert retried["candidates"] == request["candidates"]


def test_unattempted_expired_event_fallback_reissues_only_a_fresh_request(fallback_session):
    from pathlib import Path

    from test_kolarac_program import ARTICLE, HALL, PAGE, PROGRAM, START, TITLE, _pdf

    from relocant_media.collectors.kolarac_program import parse_linked_program

    session, _, _ = fallback_session
    config = next(c for c in load_source_registry(Path("cities/belgrade/sources"))
                  if c.id == "venue_kolarac")
    sync_source(session, "belgrade", config)
    now = datetime(2026, 11, 22, 20, tzinfo=UTC)
    retry = now + timedelta(minutes=5)
    later = now + timedelta(minutes=45)
    title, body = parse_linked_program(_pdf(TITLE, f"23. novembra u 18, u {HALL}."), PROGRAM, START)
    item = CollectedRawItem(
        config.id, ARTICLE, ARTICLE, title, body, now - timedelta(minutes=30),
        published_at_precision="instant",
    )
    capture_collected_batch(session, [item])
    raw_id = session.scalar(select(RawItem.id).where(RawItem.source_id == config.id))
    assert raw_id is not None
    assert before_attempt(session, raw_id, now=now)
    after_error(session, raw_id, "GeminiWorkerError", now=now)
    assert before_attempt(session, raw_id, now=retry)
    after_error(session, raw_id, "GeminiWorkerError", now=retry)
    cycle = SchedulerRun(
        task_key="editorial-primary:belgrade", task_type="editorial_primary", city="belgrade",
        status="partial", scheduled_for=retry, started_at=retry, finished_at=retry,
        details={"processing_errors": [{"raw_item_id": raw_id, "error_type": "GeminiWorkerError"}]},
    )
    session.add(cycle)
    session.flush()
    early_request = gpt_fallback.build_request(session, now=retry, scheduler_run_id=cycle.id)
    assert early_request is not None
    first_deadline = retry + timedelta(minutes=30)
    assert early_request["candidates"][0]["respond_by"] == first_deadline.isoformat()
    early_presentation = early_request["candidates"][0]["presentation_by_rubric"]["weekend"]
    assert early_presentation.get("event_place") is None
    blocked = lifecycle_state(session, raw_id, now=later)
    assert blocked["reason"] == "fallback_deadline_exceeded" and blocked["fallback_attempts"] == 0
    assert sweep_materials(session, city="belgrade", now=later, raw_ids={raw_id},
                           reissue_event_fallback=True).fallback_ids == ()

    capture_collected_batch(session, [replace(item, source_html=PAGE)])
    assert gpt_fallback.build_request(session, now=later, scheduler_run_id=cycle.id) is None
    assert sweep_materials(session, city="belgrade", now=later, raw_ids={raw_id}).fallback_ids == ()
    sweep = sweep_materials(session, city="belgrade", now=later, raw_ids={raw_id},
                            reissue_event_fallback=True)
    assert sweep.fallback_ids == (raw_id,)
    reissued = lifecycle_state(session, raw_id, now=later)
    assert reissued["deadline_at"] == blocked["deadline_at"]
    assert reissued["previous_fallback_deadline_at"] == blocked["fallback_deadline_at"]
    assert reissued["attempts"] == 2 and reissued["fallback_attempts"] == 0
    fresh_request = gpt_fallback.build_request(session, now=later, scheduler_run_id=cycle.id)
    assert fresh_request is not None
    assert fresh_request["candidates"][0]["respond_by"] == reissued["fallback_deadline_at"]
    assert "fallback_reissued_at" not in early_request["candidates"][0]
    assert fresh_request["candidates"][0]["fallback_reissued_at"] == "2026-11-22T20:45:00Z"
    place = fresh_request["candidates"][0]["presentation_by_rubric"]["weekend"]["event_place"]
    assert place["starts_at"] == "2026-11-23T18:00:00+01:00"
    with pytest.raises(gpt_fallback.FallbackValidationError, match="раньше нового окна"):
        gpt_fallback.validate_fallback_candidate(session, early_request, raw_id, now=later)
    gpt_fallback.validate_fallback_candidate(session, fresh_request, raw_id, now=later)

    again = later + timedelta(minutes=31)
    assert lifecycle_state(session, raw_id, now=again)["reason"] == "fallback_deadline_exceeded"
    assert sweep_materials(session, city="belgrade", now=again, raw_ids={raw_id},
                           reissue_event_fallback=True).fallback_ids == ()


def _refresh_exchange(request: dict, raw_id: int, urls: list[str]):
    return gpt_refresh.RefreshInput.model_validate({
        "request": request,
        "result": {
            "version": 3, "kind": "evidence_refresh",
            "request_sha256": hashlib.sha256(canonical_json(request).encode()).hexdigest(),
            "raw_item_id": raw_id, "urls": urls,
        },
    })


@pytest.mark.parametrize(
    "protected", [None, "owner", "delivery", "invalid_hash", "changed", "spent", "expired"],
)
def test_new_verified_place_reissues_the_unspent_fallback_after_an_absolute_date_hold(
    fallback_session, protected,
):
    session, raw, cycle = fallback_session
    registry = gpt_fallback._registry()
    sync_source(session, "belgrade", registry[TOUR_ARTICLE.source_id])
    sync_source(session, "belgrade", registry[TOUR_MAP_SOURCE])
    raw.source_id, raw.url = TOUR_ARTICLE.source_id, TOUR_ARTICLE.url
    raw.title, raw.body = TOUR_ARTICLE.title, TOUR_ARTICLE.body
    raw_id = raw.id
    session.flush()
    assert before_attempt(session, raw_id, now=NOW)
    after_error(session, raw_id, "GeminiWorkerError", now=NOW)
    second = NOW + timedelta(minutes=5)
    assert before_attempt(session, raw_id, now=second)
    after_error(session, raw_id, "GeminiWorkerError", now=second)
    early = gpt_fallback.build_request(session, now=second, scheduler_run_id=cycle.id)
    assert early is not None
    value = package_for_request(early, manual_category="events")
    draft = value.outcome.draft.model_copy(update={"title": "Завтра выступят Kreator и Overkill"})
    value = value.model_copy(update={"outcome": value.outcome.model_copy(update={"draft": draft})})
    payload = value.model_dump(mode="json")
    digest = hashlib.sha256(canonical_json(payload).encode()).hexdigest()
    post = Post(city="belgrade", category="events", status="human_review",
                title=draft.title, body=draft.body, confidence=Decimal("0.85"))
    session.add(post)
    session.flush()
    post_id = post.id
    session.add(EditorialRun(
        raw_item_id=raw_id, post_id=post_id, delivery_status="pending",
        outcome={"status": "human_review", "reason": "draft_requires_absolute_event_date",
                 "_package": payload, "_package_sha256": digest},
        evidence={"documents": early["candidates"][0]["documents"]},
    ))
    session.flush()
    late = NOW + timedelta(minutes=45)
    blocked = lifecycle_state(session, raw_id, now=late)
    assert blocked["reason"] == "fallback_deadline_exceeded"
    assert sweep_materials(session, city="belgrade", now=late, raw_ids={raw_id},
                           reissue_event_fallback=True).fallback_ids == ()
    place = parse_tour_place(TOUR_HTML, TOUR_LINK.map_ticket)
    capture_collected_batch(session, [CollectedRawItem(
        TOUR_MAP_SOURCE, "107365", TOUR_LINK.map_ticket, place.title, place.body,
        None, source_html=TOUR_HTML,
    )])
    stored = session.get(EditorialRun, raw_id)
    if protected == "owner":
        session.add(Submission(
            kind="owner_editorial_review", status="cancelled",
            payload={"raw_item_id": raw_id},
        ))
    if protected == "delivery":
        stored.staging_message_id = 17
    if protected == "invalid_hash":
        stored.outcome = {**stored.outcome, "_package_sha256": "0" * 64}
    if protected == "changed":
        raw.body += "\nIzmenjena vest."
    if protected == "spent":
        record = session.scalar(select(SchedulerRun).where(
            SchedulerRun.task_type == "material_lifecycle",
            SchedulerRun.details["raw_item_id"].as_integer() == raw_id,
        ))
        record.details = {**record.details, "fallback_attempts": 1}
    if protected == "expired":
        late = datetime.fromisoformat(blocked["deadline_at"])
    session.flush()
    sweep = sweep_materials(session, city="belgrade", now=late, raw_ids={raw_id},
                            reissue_event_fallback=True)
    if protected:
        assert sweep.fallback_ids == ()
        assert session.get(EditorialRun, raw_id) is not None
        return
    assert sweep.fallback_ids == (raw_id,)
    state = lifecycle_state(session, raw_id, now=late)
    assert state["deadline_at"] == blocked["deadline_at"]
    assert state["attempts"] == 2 and state["fallback_attempts"] == 0
    archived, = state["attempt_records"]
    assert archived["post_id"] == post_id and archived["outcome"]["_package_sha256"] == digest
    assert session.get(Post, post_id).status == "blocked"
    assert session.get(EditorialRun, raw_id) is None
    renewed = gpt_fallback.build_request(session, now=late, scheduler_run_id=cycle.id)
    assert renewed["candidates"][0]["presentation_by_rubric"]["weekend"]["event_place"]
    with pytest.raises(gpt_fallback.FallbackValidationError, match="раньше нового окна"):
        gpt_fallback.validate_fallback_candidate(session, early, raw_id, now=late)
    gpt_fallback.validate_fallback_candidate(session, renewed, raw_id, now=late)


def test_refresh_recollects_live_evidence_and_leaves_the_story_unresolved(
    fallback_session, monkeypatch,
):
    session, raw, run = fallback_session
    raw_id, cycle_id = raw.id, run.id
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    alternative = "https://www.cukarica.rs/vesti/example"
    exchange = _refresh_exchange(request, raw_id, [alternative])
    engine = session.get_bind()
    new_body = f"{raw.body} Radovi su planirani zbog popravke mreže."
    articles = [
        CollectedRawItem(
            raw.source_id, raw.external_id, raw.url, raw.title, new_body, raw.published_at,
            published_at_precision="instant",
        ),
        CollectedRawItem(
            "cukarica_news", "alternative-url", alternative, raw.title, new_body,
            raw.published_at, published_at_precision="instant",
        ),
    ]
    session.rollback()

    async def collect(links):
        assert [(config.id, url) for config, url in links] == [
            (item.source_id, item.url) for item in articles
        ]
        return articles

    monkeypatch.setattr(gpt_refresh, "_collect", collect)
    refreshed_at = NOW + timedelta(minutes=5)
    refreshed = gpt_refresh.refresh_gpt_evidence(engine, exchange, now=refreshed_at)
    assert refreshed["scheduler_run_id"] == cycle_id
    assert refreshed["created_at"] == refreshed_at.isoformat()
    candidate, = refreshed["candidates"]
    assert candidate["raw_item_id"] == raw_id
    assert [doc["url"] for doc in candidate["documents"]] == [articles[0].url, alternative]
    assert all(doc["body"] == new_body for doc in candidate["documents"])
    assert session.get(EditorialRun, raw_id) is None
    assert session.get(SchedulerRun, cycle_id).details["gpt_evidence_refresh"][str(raw_id)][
        "attempts"
    ] == 1
    gpt_fallback.validate_fallback_candidate(session, refreshed, raw_id, now=refreshed_at)
    with pytest.raises(ValueError, match="Снимок события"):
        gpt_fallback.validate_fallback_candidate(session, request, raw_id, now=refreshed_at)


@pytest.mark.parametrize("has_confirmation", [False, True])
def test_refresh_drops_unrelated_proposed_source(fallback_session, monkeypatch, has_confirmation):
    session, raw, run = fallback_session
    raw_id, cycle_id = raw.id, run.id
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    anchor = CollectedRawItem(raw.source_id, raw.external_id, raw.url, raw.title, raw.body,
                              raw.published_at, published_at_precision="instant")
    unrelated = CollectedRawItem(
        "media_n1_srbija", "unrelated", "https://n1info.rs/vesti/unrelated-exhibition/",
        "U Zemunu otvorena izložba", "Muzej najavljuje novu izložbu slikara u Zemunu.",
        raw.published_at, published_at_precision="instant",
    )
    confirming = replace(anchor, source_id="cukarica_news", external_id="alternative",
                         url="https://www.cukarica.rs/vesti/alternative")
    results = [anchor, unrelated]
    if has_confirmation:
        results.append(confirming)
    exchange = _refresh_exchange(request, raw_id, [item.url for item in results[1:]])
    engine = session.get_bind()
    session.rollback()

    async def collect(links):
        assert [url for _, url in links] == [item.url for item in results]
        return results

    monkeypatch.setattr(gpt_refresh, "_collect", collect)
    if has_confirmation:
        refreshed = gpt_refresh.refresh_gpt_evidence(engine, exchange, now=NOW)
        candidate, = refreshed["candidates"]
        assert [doc["url"] for doc in candidate["documents"]] == [anchor.url, confirming.url]
        gpt_fallback.validate_fallback_candidate(session, refreshed, raw_id, now=NOW)
    else:
        with pytest.raises(gpt_fallback.FallbackValidationError) as error:
            gpt_refresh.refresh_gpt_evidence(engine, exchange, now=NOW)
        assert error.value.code == gpt_refresh.NO_MATCHING_REFRESH_SOURCE
        assert "gpt_evidence_refresh" not in session.get(SchedulerRun, cycle_id).details
        gpt_fallback.validate_fallback_candidate(session, request, raw_id, now=NOW)
    assert session.scalar(select(RawItem).where(RawItem.url == unrelated.url)) is None
    assert session.get(EditorialRun, raw_id) is None


@pytest.mark.parametrize(
    "variant", ["confirmed", "unlinked", "other_date", "other_venue", "two_links"],
)
def test_refresh_accepts_only_the_ticket_card_cited_by_the_article(
    fallback_session, monkeypatch, variant,
):
    session, raw, _ = fallback_session
    registry = gpt_fallback._registry()
    sync_source(session, "belgrade", registry["media_danas"])
    raw.source_id = "media_danas"
    raw.title = "Kreator & Overkill u Hangaru Luke Beograd"
    raw.url = "https://www.danas.rs/kultura/kreator-overkill-koncert-sve-spremno/"
    raw.body = (
        "Koncert se održava 25. novembra 2026. godine u Hangaru Luke Beograd. "
        "Nastupaju Kreator i Overkill. Ulaznice su u prodaji."
    )
    ticket_url = "https://tickets.rs/event/kreator_overkill_27517"
    if variant != "unlinked":
        raw.body += f" Ulaznice: {ticket_url}"
    if variant == "two_links":
        raw.body += " Još ulaznica: https://tickets.rs/event/some_other_event_27518"
    anchor = CollectedRawItem(raw.source_id, raw.external_id, raw.url, raw.title, raw.body,
                              raw.published_at, published_at_precision="instant")
    ticket_day = 26 if variant == "other_date" else 25
    venue = "Sava Centar" if variant == "other_venue" else "Luka Beograd"
    ticket = parse_ticket_event(f"""
      <link rel="canonical" href="{ticket_url}">
      <h1>KREATOR + OVERKILL</h1>
      <div class="selected-event">
        <p><strong>KREATOR + OVERKILL</strong></p>
        <p><strong>{venue}, Beograd</strong></p>
        <p><strong>{ticket_day}. novembar 2026, sreda 19:00</strong></p>
      </div>
    """, ticket_url, registry["ticket_vision_events"])
    raw_id = raw.id
    engine = session.get_bind()
    session.commit()
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    exchange = _refresh_exchange(request, raw_id, [ticket_url])
    session.rollback()

    async def collect(links):
        assert [url for _, url in links] == [anchor.url, ticket_url]
        return [anchor, ticket]

    monkeypatch.setattr(gpt_refresh, "_collect", collect)
    if variant != "confirmed":
        with pytest.raises(gpt_fallback.FallbackValidationError) as error:
            gpt_refresh.refresh_gpt_evidence(engine, exchange, now=NOW)
        assert error.value.code == gpt_refresh.NO_MATCHING_REFRESH_SOURCE
        return
    refreshed = gpt_refresh.refresh_gpt_evidence(engine, exchange, now=NOW)
    docs = refreshed["candidates"][0]["documents"]
    assert [doc["url"] for doc in docs] == [anchor.url, ticket_url]
    assert docs[1]["published_at"] is None and not docs[1]["auto_publish"]
    assert "Početak: 19:00." in docs[1]["body"]
    gpt_fallback.validate_fallback_candidate(session, refreshed, raw_id, now=NOW)


@pytest.mark.asyncio
async def test_unavailable_linked_ticket_is_an_unconfirmed_source(monkeypatch):
    async def unavailable(config, url, client):
        raise TicketCardUnavailable("ticket card could not be verified")

    monkeypatch.setattr(server_cycle, "fetch_public_article", unavailable)
    ticket = gpt_fallback._registry()["ticket_vision_events"]
    (result,) = await gpt_refresh._collect([(ticket, "https://tickets.rs/event/some_event_27517")])
    assert isinstance(result, gpt_refresh.SourceUnavailableError)


def test_gpt_refresh_attaches_the_live_tour_map_to_the_new_review(fallback_session, monkeypatch):
    session, raw, _ = fallback_session
    registry = gpt_fallback._registry()
    sync_source(session, "belgrade", registry[TOUR_ARTICLE.source_id])
    raw.source_id, raw.url = TOUR_ARTICLE.source_id, TOUR_ARTICLE.url
    raw.title, raw.body = TOUR_ARTICLE.title, TOUR_ARTICLE.body
    anchor = replace(TOUR_ARTICLE, external_id=raw.external_id, published_at=raw.published_at)
    raw_id = raw.id
    session.commit()
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    exchange = _refresh_exchange(request, raw_id, [TOUR_LINK.map_ticket])
    engine = session.get_bind()
    session.rollback()
    collector = server_cycle.fetch_public_article

    def serve(request):
        pages = {
            ORGANIZER_INDEX: TOUR_INDEX,
            TOUR_LINK.organizer: TOUR_ORGANIZER, TOUR_LINK.map_ticket: TOUR_HTML,
        }
        return httpx.Response(200, text=pages[str(request.url)])

    async def fetch(config, url, client):
        if url == anchor.url:
            return anchor
        assert config.id == TOUR_MAP_SOURCE
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as simulated:
            return await collector(config, url, simulated)

    monkeypatch.setattr(server_cycle, "fetch_public_article", fetch)
    refreshed = gpt_refresh.refresh_gpt_evidence(engine, exchange, now=NOW)
    candidate, = refreshed["candidates"]
    assert [doc["url"] for doc in candidate["documents"]] == [anchor.url, TOUR_LINK.map_ticket]
    place = candidate["presentation_by_rubric"]["weekend"]["event_place"]
    assert place["venue"]["address"] == "Dunavska 22, Beograd, Serbia"
    assert place["starts_at"] == "2026-11-25T19:00:00+01:00"
    gpt_fallback.validate_fallback_candidate(session, refreshed, raw_id, now=NOW)


def test_refresh_substitutes_404_with_same_event_and_imports_only_live_evidence(
    fallback_session, monkeypatch,
):
    session, raw, cycle = fallback_session
    raw_id, cycle_id = raw.id, cycle.id
    original_url, original_body = raw.url, raw.body
    original_request = gpt_fallback.build_request(session, now=NOW)
    assert original_request is not None
    url = "https://www.cukarica.rs/vesti/a123456/"
    replacement = CollectedRawItem(
        "cukarica_news", "a123456", url, raw.title, raw.body, raw.published_at,
        published_at_precision="instant",
    )
    fetches = []

    async def fetch(config, exact_url, _client):
        fetches.append((config.id, exact_url))
        if exact_url == original_url:
            request = httpx.Request("GET", original_url)
            httpx.Response(404, request=request).raise_for_status()
        assert config.id == replacement.source_id and exact_url == replacement.url
        return replacement

    monkeypatch.setattr(server_cycle, "fetch_public_article", fetch)
    engine = session.get_bind()
    session.rollback()
    result = gpt_refresh.refresh_gpt_evidence(
        engine, _refresh_exchange(original_request, raw_id, [url]), now=NOW,
    )
    assert set(fetches) == {("city_beograd_news", original_url), ("cukarica_news", url)}
    candidate, = result["candidates"]
    target = candidate["raw_item_id"]
    assert target != raw_id
    assert [document["url"] for document in candidate["documents"]] == [url]
    assert candidate["presentation_by_rubric"]["city_changes"]["illustration"]["source_url"] == url
    assert session.get(RawItem, raw_id, populate_existing=True).body == original_body
    marker = session.get(EditorialRun, raw_id, populate_existing=True)
    assert marker.post_id is None
    assert marker.outcome["reason"] == SOURCE_REPLACED_REASON
    assert marker.outcome["replacement_raw_item_id"] == target
    receipt = session.get(SchedulerRun, cycle_id, populate_existing=True).details[
        "gpt_evidence_refresh"][str(raw_id)]
    assert receipt["replacement_raw_item_id"] == target
    assert gpt_fallback.pending_gpt_ids(session, now=NOW) == {target}
    assert gpt_fallback.build_request(session, now=NOW) == result
    with pytest.raises(ValueError, match="Исходный сбой"):
        gpt_fallback.validate_fallback_candidate(session, original_request, raw_id, now=NOW)
    package = package_for_request(result)
    gpt_fallback.validate_fallback_package(session, result, package, now=NOW)
    assert import_package(session, package, now=NOW).outcome["status"] == "ready"
    assert gpt_fallback.pending_gpt_ids(session, now=NOW) == set()


@pytest.mark.parametrize(("failure", "wrong_event"), [
    (ValueError("Изменилась разметка страницы"), False),
    (httpx.ReadTimeout("Не получен ответ"), True),
])
def test_refresh_leaves_original_when_absence_or_event_is_unproven(
    fallback_session, monkeypatch, failure, wrong_event,
):
    session, raw, run = fallback_session
    raw_id, cycle_id, original_url = raw.id, run.id, raw.url
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    url = "https://www.cukarica.rs/vesti/a123457/"
    replacement = CollectedRawItem(
        "cukarica_news", "a123457", url,
        "U Zemunu izložba" if wrong_event else raw.title,
        "Muzej najavljuje izložbu dela slikara 20. novembra." if wrong_event else raw.body,
        raw.published_at, published_at_precision="instant",
    )

    async def fetch(_config, exact_url, _client):
        if exact_url == original_url:
            raise failure
        return replacement

    monkeypatch.setattr(server_cycle, "fetch_public_article", fetch)
    engine = session.get_bind()
    session.rollback()
    with pytest.raises(ValueError if wrong_event else ExceptionGroup):
        gpt_refresh.refresh_gpt_evidence(
            engine, _refresh_exchange(request, raw_id, [url]), now=NOW,
        )
    assert session.get(EditorialRun, raw_id) is None
    assert "gpt_evidence_refresh" not in session.get(SchedulerRun, cycle_id).details
    assert session.scalar(select(RawItem).where(RawItem.url == url)) is None


@pytest.mark.parametrize(("url", "error"), [
    ("https://unregistered.example/announcement", "не зарегистрирован"),
    ("https://www.cukarica.rs/vesti/example", "просрочен"),
])
def test_refresh_refuses_unregistered_source_or_expired_request_before_network(
    fallback_session, monkeypatch, url, error,
):
    session, raw, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    exchange = _refresh_exchange(request, raw.id, [url])

    async def collect(_links):
        pytest.fail("Недопустимый запрос не должен обращаться к сборщику")

    monkeypatch.setattr(gpt_refresh, "_collect", collect)
    now = NOW + timedelta(hours=5) if error == "просрочен" else NOW
    with pytest.raises(ValueError, match=error):
        gpt_refresh.refresh_gpt_evidence(session.get_bind(), exchange, now=now)


def test_request_deadline_is_advisory_and_legacy_requests_remain_valid(fallback_session):
    session, raw, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    candidate = request["candidates"][0]
    assert candidate.pop("respond_by") == (NOW + gpt_fallback.REQUEST_TTL).isoformat()
    gpt_fallback.validate_fallback_candidate(session, request, raw.id, now=NOW)

    candidate["respond_by"] = (NOW + timedelta(days=1)).isoformat()
    with pytest.raises(gpt_fallback.FallbackValidationError, match="просрочен"):
        gpt_fallback.validate_fallback_candidate(
            session, request, raw.id, now=NOW + gpt_fallback.REQUEST_TTL + timedelta(seconds=1),
        )


def test_request_and_validation_are_read_only_and_exclude_private_payload(fallback_session):
    session, raw, _ = fallback_session
    session.add(
        Submission(
            kind="news_tip",
            telegram_user_id=1,
            telegram_message_id=2,
            payload={"private": "СЕКРЕТ ПОДПИСЧИКА"},
            status="received",
        )
    )
    session.commit()
    statements = []
    engine = session.get_bind()

    def listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", listener)
    try:
        request = gpt_fallback.build_request(session, now=NOW)
        assert request is not None
        package = package_for_request(request)
        checked = gpt_fallback.validate_fallback_package(session, request, package, now=NOW)
        assert checked == package
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert request["candidates"][0]["raw_item_id"] == raw.id
    assert request["writing_brief"]["version"] == "ru-local-news-v5"
    assert "Не начинай с «Если вы»" in request["writing_brief"]["voice"]
    assert "ближайший подтверждённый шаг" in request["writing_brief"]["common"]
    assert request["writing_brief"]["calendar"]["timezone"] == "Europe/Belgrade"
    assert request["writing_brief"]["formats"]["events"]["words"] == [55, 110]
    from relocant_media.ai.draft_coverage import FACTS_COVERAGE_INSTRUCTION, DraftFactsCheck

    contract = request["writing_brief"]["facts_review_contract"]
    assert contract["instruction"] == FACTS_COVERAGE_INSTRUCTION
    assert contract["schema"] == DraftFactsCheck.model_json_schema()
    assert contract["placement"] == "package.reviews[role=facts].facts_check"
    assert request["version"] == 1
    assert "НЕ ЭКСПОРТИРОВАТЬ" not in json.dumps(request, ensure_ascii=False)
    assert "СЕКРЕТ ПОДПИСЧИКА" not in json.dumps(request, ensure_ascii=False)
    assert all(statement.lstrip().startswith("SELECT") for statement in statements)
    assert all("submission" not in statement.lower() for statement in statements)
    assert session.get(EditorialRun, raw.id) is None


def test_fallback_builds_the_map_for_each_rubric(fallback_session, monkeypatch):
    session, _, _ = fallback_session
    original = gpt_fallback.build_presentation
    rubrics = []

    def build(*args, **kwargs):
        rubrics.append(kwargs["rubric_id"])
        result = original(*args, **kwargs)
        return result.model_copy(update={"event_place": {"verified": True}}) if (
            kwargs["rubric_id"] == "weekend") else result

    monkeypatch.setattr(gpt_fallback, "build_presentation", build)
    request = gpt_fallback.build_request(session, now=NOW)
    plans = request["candidates"][0]["presentation_by_rubric"]
    assert rubrics == [row.id for row in load_city_profile("belgrade").rubrics]
    assert "event_place" not in plans["city_changes"]
    assert plans["weekend"]["event_place"] == {"verified": True}


def test_perfect_reviews_cannot_publish_a_new_physical_event_without_its_map(fallback_session):
    from relocant_media.ai.package import evaluate_package

    session, _, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    payload = package_for_request(request).model_dump(mode="json")
    payload["outcome"]["ranking"]["category"] = "events"
    payload["outcome"]["ranking"]["selection"]["rubric_id"] = "weekend"
    presentation = EditorialPresentation.model_validate_json(json.dumps(
        request["candidates"][0]["presentation_by_rubric"]["weekend"]))
    draft = parse(payload).outcome.draft.model_copy(update={
        "title": "Концерт в Белграде", "body": "Площадка: Zappa Baza."})
    draft = present_draft(draft, presentation, category="events")
    payload["outcome"]["draft"] = draft.model_dump(mode="json")
    payload["presentation"] = presentation.model_dump(mode="json")
    for review in payload["reviews"]:
        review.update(draft_sha256=draft_sha256(draft), score=100)
    bind_facts_check(payload)
    bind_context(payload)
    outcome = evaluate_package(parse(payload), now=NOW)
    assert outcome.status == "human_review"
    assert outcome.reason == "event_place_requires_verification"


@pytest.mark.parametrize(
    "error_type", ["GeminiCallTimeout", "GeminiWorkerError", "GeminiQuotaCooldown"]
)
def test_only_explicit_gemini_failures_enable_fallback(fallback_session, error_type):
    session, raw, run = fallback_session
    run.details = {"processing_errors": [{"raw_item_id": raw.id, "error_type": error_type}]}
    session.commit()
    assert gpt_fallback.build_request(session, now=NOW) is not None


@pytest.mark.parametrize(
    "change", ["other_error", "old_run", "running", "submissions", "future", "resolved"]
)
def test_ineligible_run_does_not_export(fallback_session, change):
    session, raw, run = fallback_session
    if change == "other_error":
        run.details = {"processing_errors": [{"raw_item_id": raw.id, "error_type": "ValueError"}]}
    elif change == "old_run":
        run.finished_at = NOW - timedelta(hours=5)
        run.started_at = NOW - timedelta(hours=6)
    elif change == "running":
        run.status = "running"
    elif change == "submissions":
        run.task_key += ":submissions"
    elif change == "future":
        run.finished_at = NOW + timedelta(minutes=1)
    else:
        session.add(EditorialRun(raw_item_id=raw.id, outcome={"status": "skipped"}, evidence={}))
    session.commit()
    assert gpt_fallback.build_request(session, now=NOW) is None


@pytest.mark.parametrize(
    "change", ["private_host", "wrong_host", "old_article", "oversized", "disabled", "policy"]
)
def test_nonpublic_stale_and_oversized_materials_are_not_exported(fallback_session, change):
    session, raw, _ = fallback_session
    if change == "private_host":
        raw.url = "http://127.0.0.1/private"
    elif change == "wrong_host":
        raw.url = "https://foreign.example/article"
    elif change == "old_article":
        raw.published_at = NOW - timedelta(days=10)
    elif change == "oversized":
        raw.body = "Большой текст. " * 5000
    elif change == "disabled":
        session.get(Source, raw.source_id).enabled = False
    else:
        session.get(Source, raw.source_id).high_risk = True
    session.commit()
    assert gpt_fallback.build_request(session, now=NOW) is None


def test_new_clean_cycle_does_not_invalidate_existing_request(fallback_session):
    session, raw, run = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    package = package_for_request(request)
    session.add(
        SchedulerRun(
            task_key=run.task_key,
            task_type=run.task_type,
            city=run.city,
            status="partial",
            scheduled_for=NOW,
            started_at=NOW,
            finished_at=NOW,
            details={"processing_errors": []},
        )
    )
    session.commit()
    assert gpt_fallback.build_request(session, now=NOW)["scheduler_run_id"] == run.id
    assert gpt_fallback.validate_fallback_package(session, request, package, now=NOW) == package


@pytest.mark.parametrize(
    "change",
    [
        "removed_error",
        "raw_changed",
        "foreign_id",
        "duplicate_id",
        "old_request",
        "profile",
        "writing_brief",
        "presentation",
    ],
)
def test_changed_request_or_current_state_blocks_package(fallback_session, change):
    session, raw, run = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    package = package_for_request(request)
    if change == "removed_error":
        run.details = {"processing_errors": []}
        session.commit()
    elif change == "raw_changed":
        raw.body += " Новые условия."
        session.commit()
    elif change == "foreign_id":
        package = package.model_copy(update={"raw_item_id": raw.id + 100})
    elif change == "duplicate_id":
        request["candidates"].append(copy.deepcopy(request["candidates"][0]))
    elif change == "old_request":
        request["created_at"] = (NOW - timedelta(hours=5)).isoformat()
    elif change == "profile":
        request["profile_sha256"] = "a" * 64
    elif change == "writing_brief":
        request["writing_brief"]["formats"]["events"]["words"] = [1, 2]
    else:
        request["candidates"][0]["presentation_by_rubric"]["city_changes"]["rubric_name"] = "Иная"
    with pytest.raises(ValueError):
        gpt_fallback.validate_fallback_package(session, request, package, now=NOW)
    assert session.get(EditorialRun, raw.id) is None


@pytest.mark.parametrize(
    "change", ["live", "stale", "future", "same_reviewer", "flags", "hold", "score", "selection"]
)
def test_missing_or_noncurrent_reviews_and_selection_fail_closed(fallback_session, change):
    session, _, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    payload = package_for_request(request).model_dump(mode="json")
    review = payload["reviews"][0]
    if change == "live":
        review["live_source_checked"] = False
    elif change == "stale":
        review["reviewed_at"] = (NOW - timedelta(hours=1)).isoformat()
    elif change == "future":
        review["reviewed_at"] = (NOW + timedelta(seconds=1)).isoformat()
    elif change == "same_reviewer":
        review["reviewer_id"] = payload["reviews"][1]["reviewer_id"]
    elif change == "flags":
        review["flags"] = ["не подтверждено"]
    elif change == "hold":
        review["verdict"] = "hold"
    elif change == "score":
        review["score"] = 74
    else:
        payload["outcome"]["ranking"]["selection"] = None
    bind_context(payload)
    with pytest.raises(ValueError):
        gpt_fallback.validate_fallback_package(session, request, parse(payload), now=NOW)


def test_identical_sent_replay_preserves_receipt_and_other_result_is_blocked(fallback_session):
    session, raw, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    package = package_for_request(request)
    gpt_fallback.validate_fallback_package(session, request, package, now=NOW)
    stored = import_package(session, package, now=NOW)
    stored.delivery_status = "sent"
    stored.staging_message_id = 777
    post_id = stored.post_id
    session.commit()
    assert gpt_fallback.build_request(session, now=NOW) is None
    checked = gpt_fallback.validate_fallback_package(session, request, package, now=NOW)
    imported = import_package(session, checked, now=NOW)
    assert (imported.delivery_status, imported.staging_message_id, imported.post_id) == (
        "sent",
        777,
        post_id,
    )
    assert len(session.scalars(select(Post)).all()) == 1
    stored.outcome = {"status": "skipped"}
    session.commit()
    with pytest.raises(ValueError):
        gpt_fallback.validate_fallback_package(session, request, package, now=NOW)


def test_total_request_size_is_fail_closed(fallback_session, monkeypatch):
    session, _, _ = fallback_session
    monkeypatch.setattr(gpt_fallback, "MAX_REQUEST_BYTES", 100)
    assert gpt_fallback.build_request(session, now=NOW) is None


def test_only_recent_unresolved_gemini_failures_are_deferred(fallback_session):
    session, raw, run = fallback_session
    assert gpt_fallback.pending_gpt_ids(session, now=NOW) == {raw.id}
    assert not gpt_fallback.pending_gpt_ids(session, now=NOW + timedelta(hours=4))
    run.details = {"processing_errors": [{"raw_item_id": raw.id, "error_type": "ValueError"}]}
    session.commit()
    assert not gpt_fallback.pending_gpt_ids(session, now=NOW)


def test_request_lives_four_hours_from_export_not_from_worker_failure(fallback_session):
    session, _, run = fallback_session
    run.started_at = NOW - timedelta(hours=4)
    run.finished_at = NOW - timedelta(hours=3)
    session.commit()
    request = gpt_fallback.build_request(session, now=NOW)
    package = package_for_request(request)
    assert (
        gpt_fallback.validate_fallback_package(
            session,
            request,
            package,
            now=NOW + timedelta(hours=2),
        )
        == package
    )
    with pytest.raises(ValueError, match="просрочен"):
        gpt_fallback.validate_fallback_package(
            session,
            request,
            package,
            now=NOW + timedelta(hours=4, seconds=1),
        )


def _fallback_items(fallback_session, count):
    session, first, run = fallback_session
    ids = [first.id]
    for number in range(2, count + 1):
        item = RawItem(
            source_id=first.source_id,
            external_id=f"fallback-{number}",
            url=f"https://www.beograd.rs/event-{number}.html",
            title=f"Samostalna objava {number}",
            body=f"Nova gradska vest {number}.",
            published_at=first.published_at,
            ingested_at=first.ingested_at,
            published_at_precision="instant",
        )
        session.add(item)
        session.flush()
        ids.append(item.id)
    return ids


def test_build_request_caps_five_unique_unresolved_candidates(fallback_session):
    session, _, run = fallback_session
    ids = _fallback_items(fallback_session, 7)
    run.details = {
        "processing_errors": [
            {"raw_item_id": raw_id, "error_type": "GeminiCallTimeout"} for raw_id in [*ids, *ids]
        ]
    }
    session.commit()
    request = gpt_fallback.build_request(session, now=NOW)
    assert [row["raw_item_id"] for row in request["candidates"]] == ids[:5]


@pytest.mark.parametrize("remaining", [4, 5, 24, 30])
def test_hosted_reserve_orders_by_real_deadline_before_next_collection(
        fallback_session, remaining):
    """№23113. Задание с коротким сроком не должно ждать второго пакета."""
    from relocant_media.services.material_lifecycle import adopt_fallback_request

    session, _, run = fallback_session
    keys = _fallback_items(fallback_session, 9)
    run.details = {
        "lifecycle_fallback_ids": keys[:4],
        "processing_errors": [
            {"raw_item_id": key, "error_type": "GeminiWorkerError"} for key in keys[4:]
        ],
    }
    assert adopt_fallback_request(
        session, keys[0], now=NOW - timedelta(minutes=30-remaining))
    assert adopt_fallback_request(session, keys[5], now=NOW - timedelta(minutes=6))
    session.commit()
    selection = gpt_fallback.HostedSelection()
    requests = gpt_fallback.build_hosted_requests(
        session, now=NOW, cycle_id=run.id, selection=selection, current_only=True,
        minimum_response_time=timedelta(minutes=5),
    )
    ordered = [row["raw_item_id"] for request in requests for row in request["candidates"]]
    early = [keys[5]]
    if remaining >= 5:
        early.insert(0 if remaining < 24 else 1, keys[0])
    else:
        assert selection.decisions[keys[0]] == "deadline"
    assert ordered == early + keys[4:5] + keys[6:] + keys[1:4]
    assert selection.sizes == [5, len(ordered)-5]
    assert all(lifecycle_state(session, key, now=NOW)["fallback_attempts"] == 0 for key in keys)
    # Внешний пакет сохраняет порядок без новой сортировки.
    external = gpt_fallback.build_request(session, now=NOW, scheduler_run_id=run.id)
    assert [r["raw_item_id"] for r in external["candidates"]] == keys[:5]


@pytest.mark.parametrize("budget", [5, 10])
def test_hosted_two_packets_share_budget_and_prioritize_primary_errors(fallback_session, budget):
    from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback

    session, _, run = fallback_session
    ids = _fallback_items(fallback_session, 11)
    run.details = {
        "lifecycle_fallback_ids": ids[:6],
        "processing_errors": [
            {"raw_item_id": key, "error_type": "GeminiWorkerError"} for key in ids[6:]
        ],
    }
    session.commit()
    selection = gpt_fallback.HostedSelection()
    seen, access = [], []

    def reject(key):
        seen.append(key)
        outcome = {"status": "skipped", "reason": "ranking_rejected",
                   "ranking": {"category": "politics"}}
        with Session(session.get_bind()) as worker:
            worker.add(EditorialRun(raw_item_id=key, outcome=outcome, evidence={},
                                    delivery_status="pending"))
            worker.commit()
        return {"raw_item_id": key, **outcome}

    report = run_hosted_fallback(
        session.get_bind(), run.id, prepare=reject, clock=lambda: NOW, current_only=True,
        check_access=lambda: access.append(True), can_start=lambda: len(seen) < budget,
        model_calls=lambda: len(seen), selection=selection,
    )
    assert selection.sizes == [5, 5]
    assert selection.decisions[ids[5]] == "capacity"
    assert access == [True]
    assert seen == (ids[6:] + ids[:5])[:budget]
    assert report["status"] == ("processed" if budget == 10 else "budget_or_provider_unavailable")
    assert report.get("not_started_count", 0) == 10 - budget
    assert [(row["call_offset"], row["call_count"]) for row in report["materials"]] == [
        (i, 1) for i in range(budget)
    ]
    session.expire_all()
    for key in ids:
        assert lifecycle_state(session, key, now=NOW)["fallback_attempts"] == int(key in seen)


@pytest.mark.parametrize("repeat_old", [False, True])
def test_fallback_keeps_oldest_distinct_work_and_groups_repeated_failures(
    fallback_session, repeat_old,
):
    session, first, run = fallback_session
    second = RawItem(
        source_id=first.source_id, external_id="fallback-newer",
        url="https://www.beograd.rs/lat/beoinfo-vesti/a116900/Izlozba.html",
        title="Izložba u Beogradu",
        body="Izložba će biti otvorena 18. novembra u 19 časova u Kulturnom centru.",
        published_at=first.published_at, published_at_precision="instant",
        ingested_at=first.ingested_at,
    )
    session.add(second)
    session.flush()
    failed_ids = [first.id, second.id] if repeat_old else [second.id]
    later = SchedulerRun(
        task_key=run.task_key, task_type=run.task_type, city=run.city, status="partial",
        scheduled_for=NOW - timedelta(minutes=4), started_at=NOW - timedelta(minutes=4),
        finished_at=NOW - timedelta(minutes=3),
        details={"processing_errors": [
            {"raw_item_id": raw_id, "error_type": "GeminiWorkerError"} for raw_id in failed_ids
        ]},
    )
    session.add(later)
    session.commit()

    request = gpt_fallback.build_request(session, now=NOW)
    assert request["scheduler_run_id"] == (later.id if repeat_old else run.id)
    assert [candidate["raw_item_id"] for candidate in request["candidates"]] == (
        failed_ids if repeat_old else [first.id]
    )
    explicit = gpt_fallback.build_request(session, now=NOW, scheduler_run_id=later.id)
    assert explicit["scheduler_run_id"] == later.id
    assert [candidate["raw_item_id"] for candidate in explicit["candidates"]] == failed_ids
    old = gpt_fallback.build_request(session, now=NOW, scheduler_run_id=run.id)
    assert old["scheduler_run_id"] == run.id
    assert [candidate["raw_item_id"] for candidate in old["candidates"]] == [first.id]


def test_fresh_utility_notice_precedes_an_older_gemini_failure(fallback_session):
    session, first, run = fallback_session
    water = RawItem(
        source_id=first.source_id, external_id="outage",
        url="https://www.beograd.rs/lat/servisne-informacije/vodovod-i-kanalizacija/a1/x.html",
        title="Kvarovi na vodovodnoj mreži",
        body="Do 15.00\nČukarica: Ljube Rankovića 47 – Ostružnica",
        published_at=first.published_at, published_at_precision="instant",
        ingested_at=first.ingested_at,
    )
    session.add(water)
    session.flush()
    later = SchedulerRun(
        task_key=run.task_key, task_type=run.task_type, city=run.city, status="partial",
        scheduled_for=NOW - timedelta(minutes=4), started_at=NOW - timedelta(minutes=4),
        finished_at=NOW - timedelta(minutes=3),
        details={"processing_errors": [
            {"raw_item_id": water.id, "error_type": "GeminiWorkerError"},
        ]},
    )
    session.add(later)
    session.commit()
    request = gpt_fallback.build_request(session, now=NOW)
    assert request["scheduler_run_id"] == later.id
    assert [candidate["raw_item_id"] for candidate in request["candidates"]] == [water.id]


def test_official_city_event_is_not_blocked_by_an_older_media_failure(fallback_session):
    from pathlib import Path

    session, official, run = fallback_session
    official.title = "Izložba u Beogradu"
    official.body = "Izložba će biti otvorena 18. novembra u 19 časova u Kulturnom centru."
    official.url = "https://www.beograd.rs/lat/beoinfo-vesti/a116900/Izlozba.html"
    config = next(source for source in load_source_registry(Path("cities/belgrade/sources"))
                  if source.id == "media_n1_srbija")
    session.add(Source(
        id=config.id, city="belgrade", name=config.name, url=str(config.url),
        source_type=config.source_type, trust=Decimal(str(config.trust)),
        ownership=config.ownership, high_risk=config.policy.high_risk,
        auto_publish=config.policy.auto_publish, enabled=True,
    ))
    session.flush()
    media = RawItem(
        source_id=config.id, external_id="national-politics",
        url="https://n1info.rs/vesti/politicka-izjava/", title="Politička izjava",
        body="Izjava o radu nacionalne skupštine.", published_at=official.published_at,
        published_at_precision="instant", ingested_at=official.ingested_at,
    )
    session.add(media)
    session.flush()
    older = SchedulerRun(
        task_key=run.task_key, task_type=run.task_type, city=run.city, status="partial",
        scheduled_for=NOW - timedelta(minutes=50), started_at=NOW - timedelta(minutes=50),
        finished_at=NOW - timedelta(minutes=40),
        details={"processing_errors": [
            {"raw_item_id": media.id, "error_type": "GeminiWorkerError"},
        ]},
    )
    session.add(older)
    session.commit()
    request = gpt_fallback.build_request(session, now=NOW)
    assert request["scheduler_run_id"] == run.id
    assert [candidate["raw_item_id"] for candidate in request["candidates"]] == [official.id]
    assert session.get(EditorialRun, official.id) is None
    assert session.get(EditorialRun, media.id) is None


def test_unregistered_secondary_source_blocks_entire_bundle(fallback_session):
    session, first, _ = fallback_session
    source = Source(
        id="private-intake",
        city="belgrade",
        name="Закрытый источник",
        url="https://private.example",
        source_type="private",
        trust=Decimal("1"),
        ownership="unknown",
        high_risk=True,
        auto_publish=False,
        enabled=True,
    )
    session.add(source)
    session.flush()
    session.add(
        RawItem(
            source_id=source.id,
            external_id="private",
            url=source.url,
            title=first.title,
            body=first.body,
            published_at=first.published_at,
            published_at_precision="instant",
        )
    )
    session.commit()
    assert gpt_fallback.build_request(session, now=NOW) is None


def test_recent_publication_guard_is_not_bypassed_by_fallback(fallback_session):
    session, first, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    package = package_for_request(request)
    other = RawItem(
        source_id=first.source_id,
        external_id="earlier-event",
        url="https://www.beograd.rs/earlier.html",
        title="Другая исходная статья",
        body="Другой текст первоисточника",
        published_at=NOW - timedelta(days=3),
    )
    post = Post(
        city="belgrade",
        category="transport",
        status="ready",
        title=package.outcome.draft.title,
        body=package.outcome.draft.body,
        confidence=Decimal("0.99"),
        published_at=NOW - timedelta(hours=1),
    )
    session.add_all([other, post])
    session.flush()
    session.add(
        EditorialRun(
            raw_item_id=other.id,
            post_id=post.id,
            outcome={"status": "ready"},
            evidence={},
            delivery_status="sent",
        )
    )
    session.commit()
    with pytest.raises(ValueError, match="повторяет"):
        gpt_fallback.validate_fallback_package(session, request, package, now=NOW)


@pytest.mark.parametrize(
    "url",
    [
        "http://user@www.beograd.rs/page",
        "http://www.beograd.rs/a\nb",
        "https://www.beograd.rs:8080/page",
        "http://www.beograd.rs\\x",
    ],
)
def test_http_urls_cannot_hide_credentials_controls_or_ports(url):
    assert gpt_fallback._public_host(url) is None


def test_registry_http_endpoint_uses_same_public_checks():
    assert gpt_fallback._public_host("http://www.beograd.rs:80/page") == "beograd.rs"


@pytest.mark.parametrize("field", ["lifecycle_fallback_ids", "quota_fallback_ids"])
def test_extended_primary_preserves_reserve_candidates_without_larger_requests(field):
    run = SchedulerRun(task_key="editorial-primary:belgrade", task_type="editorial_primary",
                       city="belgrade", status="partial", started_at=NOW, finished_at=NOW)
    ids = list(range(1, 11))
    run.details = {field: ids}
    assert gpt_fallback._failed_ids(run, NOW) == ids
    assert gpt_fallback.MAX_CANDIDATES == 5
    for bad in (ids + [11], ids[1:] + [True], ids[1:] + [2]):
        run.details = {field: bad}
        assert gpt_fallback._failed_ids(run, NOW) == []


@pytest.mark.parametrize("failure", [None, "network", "transaction"])
def test_refresh_preserves_unconfirmed_rejection_history_and_original_budget(
    fallback_session, monkeypatch, failure,
):
    from relocant_media.services import material_lifecycle as core
    from relocant_media.services.editorial import _snapshot_member

    session, raw, scheduler = fallback_session
    raw_id = raw.id
    source = session.get(Source, raw.source_id)
    snapshot = _snapshot_member(raw, source)
    assert core.before_attempt(session, raw_id, now=NOW)
    previous = EditorialRun(
        raw_item_id=raw_id, delivery_status="pending", created_at=NOW,
        evidence={**snapshot, "documents": [snapshot]},
        outcome={"status": "skipped", "reason": "ranking_rejected",
                 "ranking": {"category": "transport"}},
    )
    session.add(previous)
    session.flush()
    core.after_result(session, raw_id, now=NOW)
    now = NOW
    for _ in range(2):
        assert core.before_attempt(session, raw_id, now=now, channel="rejection_audit")
        core.after_error(session, raw_id, "TimeoutError", now=now, channel="rejection_audit")
        now += timedelta(minutes=5)
    before = copy.deepcopy(core.lifecycle_state(session, raw_id, now=now))
    assert before["next_action"] == "fallback"
    assert before["unconfirmed_rejection_fallback"] is True
    old_outcome = copy.deepcopy(previous.outcome)
    old_evidence = copy.deepcopy(previous.evidence)
    scheduler.details = {"processing_errors": [], "lifecycle_fallback_ids": [raw_id]}
    session.commit()
    request = gpt_fallback.build_request(session, now=now)
    assert request is not None
    gpt_fallback.validate_fallback_candidate(session, request, raw_id, now=now)
    exchange = _refresh_exchange(request, raw_id, [])
    article = CollectedRawItem(
        raw.source_id, raw.external_id, raw.url, raw.title, raw.body, raw.published_at,
        published_at_precision="instant",
    )
    session.rollback()

    async def collect(_links):
        if failure == "network":
            raise TimeoutError("Не получен ответ источника")
        return [article]

    monkeypatch.setattr(gpt_refresh, "_collect", collect)
    if failure == "transaction":
        def fail_after_capture(*args, **kwargs):
            raise ValueError("Ошибка после сохранения источника")
        monkeypatch.setattr(gpt_refresh, "_candidate_request", fail_after_capture)
    if failure:
        with pytest.raises((TimeoutError, ValueError)):
            gpt_refresh.refresh_gpt_evidence(session.get_bind(), exchange, now=now)
        session.expire_all()
        assert session.get(EditorialRun, raw_id).outcome == old_outcome
        assert session.get(EditorialRun, raw_id).evidence == old_evidence
        assert core.lifecycle_state(session, raw_id, now=now) == before
        assert "gpt_evidence_refresh" not in session.get(SchedulerRun, scheduler.id).details
        return
    refreshed = gpt_refresh.refresh_gpt_evidence(session.get_bind(), exchange, now=now)
    session.expire_all()
    assert session.get(EditorialRun, raw_id) is None
    after = core.lifecycle_state(session, raw_id, now=now)
    for key in ("attempts", "audit_attempts", "rejection_audits", "fallback_attempts",
                "first_seen_at", "deadline_at", "fallback_deadline_at", "next_action"):
        assert after[key] == before[key]
    archived = after["attempt_records"][-1]
    assert archived["outcome"] == old_outcome and archived["evidence"] == old_evidence
    gpt_fallback.validate_fallback_candidate(session, refreshed, raw_id, now=now)


@pytest.mark.parametrize("guard", ["sent", "sending", "uncertain", "package", "owner"])
def test_refresh_does_not_archive_protected_editorial_snapshots(fallback_session, guard):
    from relocant_media.services import material_lifecycle as core

    session, raw, _ = fallback_session
    core.lifecycle_state(session, raw.id, now=NOW)
    outcome = {"status": "human_review", "reason": "review_required"}
    if guard in {"package", "owner"}:
        outcome["_package" if guard == "package" else "_owner_review"] = {}
    previous = EditorialRun(
        raw_item_id=raw.id, delivery_status=guard if guard in {"sent", "sending", "uncertain"}
        else "pending", outcome=outcome, evidence={}, created_at=NOW,
    )
    session.add(previous)
    session.commit()
    before = copy.deepcopy(core.lifecycle_state(session, raw.id, now=NOW))
    with pytest.raises(gpt_fallback.FallbackValidationError):
        gpt_refresh._require_unresolved(session, raw.id, now=NOW)
    assert session.get(EditorialRun, raw.id) is previous
    assert core.lifecycle_state(session, raw.id, now=NOW) == before
