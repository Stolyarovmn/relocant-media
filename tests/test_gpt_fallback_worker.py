import copy
import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta

import pytest
from facts_check_helpers import bind_facts_check
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_gpt_fallback_service import NOW, package_for_request
from test_gpt_fallback_service import fallback_session as service_session
from test_server_cycle import seeded as server_seeded

from relocant_media.ai.channel_style import CHANNEL_STYLE_VERSION
from relocant_media.ai.models import EditorialOutcome, EvidenceDocument, RussianDraft
from relocant_media.ai.package import EditorialPackage, canonical_json, context_sha256, draft_sha256
from relocant_media.domain.city_profile import load_city_profile
from relocant_media.domain.dedup import event_key
from relocant_media.domain.presentation import presentation_title
from relocant_media.ops import actions_runtime
from relocant_media.ops import gpt_fallback_worker as worker
from relocant_media.ops.gpt_submission import GPTSubmission
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services import gpt_fallback
from relocant_media.services.editorial import _candidate, _snapshot_member
from relocant_media.services.editorial_products import build_presentation, present_draft
from relocant_media.services.gpt_batch_fallback import build_batch_request, build_ranked_request
from relocant_media.services.material_lifecycle import (
    _block,
    after_error,
    before_attempt,
    can_retry_snapshot,
    lifecycle_state,
    response_deadline,
)
from relocant_media.services.native_map import bind_native_map_draft
from relocant_media.storage.models import EditorialRun, Post, RawItem, Source

seeded = server_seeded
fallback_session = service_session


def test_primary_error_snapshot_is_archived_before_fallback_claim_without_resetting_budget(
    fallback_session, monkeypatch,
):
    session, raw, _ = fallback_session

    def forbidden(*args, **kwargs):
        pytest.fail("Фиксация резерва не должна обращаться к сети, модели или публикации")

    monkeypatch.setattr(worker.server_runtime, "fetch_documents", forbidden)
    monkeypatch.setattr(worker.server_cycle, "IsolatedGeminiProvider", forbidden)
    monkeypatch.setattr(worker.server_cycle, "publish_pending", forbidden)
    lifecycle_state(session, raw.id, now=NOW)
    ledger = session.scalar(select(SchedulerRun).where(
        SchedulerRun.task_type == "material_lifecycle"))
    ledger.details = {**ledger.details, "state": "waiting", "next_action": "retry_prepare",
                      "attempts": 1, "last_error_type": "TimeoutError"}
    source = session.get(Source, raw.source_id)
    evidence = _snapshot_member(raw, source)
    previous = EditorialRun(raw_item_id=raw.id, delivery_status="pending", created_at=NOW,
        evidence={**evidence, "documents": [evidence]},
        outcome={"status": "human_review", "reason": "selection_ungrounded_evidence",
                 "ranking": {"category": "transport"}})
    session.add(previous)
    session.commit()
    before = copy.deepcopy(ledger.details)
    old_outcome, old_evidence = copy.deepcopy(previous.outcome), copy.deepcopy(previous.evidence)
    assert "rejection_justified" not in before
    assert can_retry_snapshot(session, raw.id, now=NOW)
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    gpt_fallback.validate_fallback_candidate(session, request, raw.id, now=NOW)

    assert worker._claim_fallback(session, raw.id, now=NOW)

    # Отдельная сессия видит committed budget до первого внешнего действия.
    with Session(session.get_bind()) as durable:
        saved = durable.get(SchedulerRun, ledger.id).details
        assert saved["state"] == "processing" and saved["attempt_kind"] == "fallback"
        assert saved["attempts"] == before["attempts"] == 1
        assert saved["fallback_attempts"] == before["fallback_attempts"] + 1 == 1
        for key in ("first_seen_at", "deadline_at", "fingerprint", "fingerprints",
                    "rejection_audits", "audit_attempts"):
            assert saved[key] == before[key]
        assert len(saved["attempt_records"]) == 1
        archived = saved["attempt_records"][0]
        assert archived["outcome"] == old_outcome and archived["evidence"] == old_evidence
        assert archived["created_at"] == NOW.isoformat()
        assert archived["archived_at"] == NOW.isoformat()
        assert durable.get(EditorialRun, raw.id) is None
        assert durable.get(RawItem, raw.id).body == raw.body
        assert durable.get(Source, raw.source_id).auto_publish == source.auto_publish

    # Повторная проверка исходного запроса остаётся действующей после архивирования.
    gpt_fallback.validate_fallback_candidate(session, request, raw.id, now=NOW)


def _input(package, request=None):
    request = request or {"version": 1, "private": "PRIVATE-REQUEST-SENTINEL"}
    return {
        "request": request,
        "result": {"version": 1,
                   "request_sha256": hashlib.sha256(canonical_json(request).encode()).hexdigest(),
                   "packages": [package.model_dump(mode="json")]},
    }


def _parse(value):
    return worker.FallbackInput.model_validate_json(json.dumps(value))


@pytest.fixture
def ready_package(seeded):
    engine, raw_id, provider = seeded
    profile = load_city_profile("belgrade")
    with Session(engine) as session:
        raw = session.get(RawItem, raw_id)
        source = session.get(Source, raw.source_id)
        source.auto_publish = True
        session.commit()
        evidence = _snapshot_member(raw, source)
        document = EvidenceDocument.model_validate(evidence)
        presentation = build_presentation(
            session, raw_id, (document,), document_ids=[raw_id],
            profile=profile, rubric_id="city_changes",
        )
        draft = provider._responses["draft"].model_copy(update={
            "title": presentation_title(provider._responses["draft"].title),
        })
        draft = present_draft(draft, presentation, category=provider._responses["rank"].category)
        outcome = EditorialOutcome(
            status="ready", reason="verified", confidence=.99,
            ranking=provider._responses["rank"], claims=provider._responses["claims"],
            verification=provider._responses["verify"], draft=draft,
        )
        values = {
            "version": 2, "policy_version": "subscription-editorial-v2", "city": source.city,
            "raw_item_id": raw_id, "source_id": raw.source_id, "article_id": raw.external_id,
            "evidence": document.model_dump(mode="json"),
            "event": {"event_key": event_key(_candidate(raw)),
                      "editorial_rule_version": "belgrade-editorial-v2", "documents": [evidence]},
            "presentation": presentation.model_dump(mode="json"),
            "outcome": outcome.model_dump(mode="json"),
            "reviews": [{"reviewer_id": f"subscription-gpt-{role}", "role": role,
                         "source_id": raw.source_id, "article_id": raw.external_id,
                         "reviewed_at": datetime.now(UTC).isoformat(), "verdict": "approve",
                         "score": 94, "flags": [], "live_source_checked": True,
                         "draft_sha256": draft_sha256(draft), "context_sha256": "0" * 64}
                        for role in ("facts", "utility")],
        }
    bind_facts_check(values)
    package = EditorialPackage.model_validate_json(json.dumps(values))
    digest = context_sha256(package)
    package = package.model_copy(update={"reviews": tuple(
        review.model_copy(update={"context_sha256": digest}) for review in package.reviews
    )})
    return engine, package


@pytest.fixture
def offline(monkeypatch):
    calls = []

    def validate(session, request, package, *, now):
        calls.append("validate")
        assert now.tzinfo is not None
        return package

    def live(package):
        calls.append("live")
        return tuple(EvidenceDocument.model_validate(
            document.model_dump(include=set(EvidenceDocument.model_fields)))
            for document in package.event.documents)

    def forbidden(*args, **kwargs):
        raise AssertionError("ИИ, intake и обратная связь не входят в GPT fallback")

    monkeypatch.setattr(worker, "validate_fallback_package", validate)
    monkeypatch.setattr(worker.server_runtime, "fetch_documents", live)
    monkeypatch.setattr(worker.server_cycle, "IsolatedGeminiProvider", forbidden)
    monkeypatch.setattr(worker.server_cycle, "receive_private_tips", forbidden)
    monkeypatch.setattr(worker.server_cycle, "reply_to_submissions", forbidden)
    return calls


@pytest.mark.parametrize("mutation", ["hash", "duplicate", "empty", "version", "unknown"])
def test_input_contract_is_strict_and_binds_the_request(ready_package, mutation):
    _, package = ready_package
    payload = _input(package)
    if mutation == "hash":
        payload["result"]["request_sha256"] = "0" * 64
    elif mutation == "duplicate":
        payload["result"]["packages"] *= 2
    elif mutation == "empty":
        payload["result"]["packages"] = []
    elif mutation == "version":
        payload["result"]["version"] = True
    else:
        payload["result"]["skip_validation"] = True
    with pytest.raises(ValidationError):
        _parse(payload)


def test_worker_revalidates_live_evidence_then_uses_normal_import(ready_package, offline):
    engine, package = ready_package
    result = worker.run_worker(engine, _parse(_input(package)))
    assert offline == ["validate", "live", "validate"]
    assert result["status"] == "PRIMARY_OK"
    assert result["imported"] == result["ready"] == 1
    assert result["sent_count"] == result["model_calls"] == 0
    with Session(engine) as session:
        run = session.get(EditorialRun, package.raw_item_id)
        assert run.outcome["_package"] == package.model_dump(mode="json")
        assert run.delivery_status == "pending"
        assert session.get(Post, run.post_id).body == package.outcome.draft.body
    assert "PRIVATE" not in json.dumps(result)


def test_fallback_can_handoff_verified_utility_to_owner_without_delivery(
    fallback_session, monkeypatch,
):
    session, raw, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    package = package_for_request(request, manual_category="utilities")
    engine = session.get_bind()

    def live(package):
        return tuple(EvidenceDocument.model_validate(
            document.model_dump(include=set(EvidenceDocument.model_fields)))
            for document in package.event.documents)

    def no_send(*args, **kwargs):
        pytest.fail("Ручной пакет не должен запускать автодоставку")

    monkeypatch.setattr(worker.server_runtime, "fetch_documents", live)
    monkeypatch.setattr(worker, "_publish_imported", no_send)
    payload = _parse(_input(package, request))
    result = worker.run_worker(engine, payload, now=NOW, send_enabled=True)
    assert result["status"] == "PRIMARY_OK"
    assert result["imported"] == result["awaiting_owner"] == 1
    assert result["ready"] == result["sent_count"] == 0
    replay = worker.run_worker(engine, payload, now=NOW, send_enabled=True)
    assert replay["obsolete_responses"] == {"already_resolved": 1}
    assert replay["awaiting_owner"] == replay["sent_count"] == 0
    with Session(engine) as check:
        saved = check.get(EditorialRun, raw.id)
        assert saved.outcome["status"] == "human_review"
        assert saved.delivery_status == "pending"
        assert check.get(Post, saved.post_id).telegram_message_id is None
        assert lifecycle_state(check, raw.id, now=NOW)["next_action"] == "owner_approval"
        assert raw.id not in gpt_fallback.pending_gpt_ids(check, now=NOW)


def test_manual_fallback_does_not_open_additional_categories(fallback_session):
    session, raw, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    package = package_for_request(request, manual_category="transport")
    with pytest.raises(gpt_fallback.FallbackValidationError, match="редакционные проверки"):
        gpt_fallback.validate_fallback_package(session, request, package, now=NOW)
    assert session.get(EditorialRun, raw.id) is None


@pytest.mark.parametrize("mutation", ["changed", "missing", "map_error"])
def test_changed_live_evidence_or_map_never_reaches_import(
    ready_package, offline, monkeypatch, mutation,
):
    engine, package = ready_package

    def live(package):
        if mutation == "map_error":
            raise ValueError("PRIVATE-MAP-URL")
        if mutation == "missing":
            return ()
        return (package.evidence.model_copy(update={"body": "Изменённый текст"}),)

    monkeypatch.setattr(worker.server_runtime, "fetch_documents", live)
    result = worker.run_worker(engine, _parse(_input(package)), send_enabled=True)
    assert offline == ["validate"]
    assert result["status"] == "PRIMARY_FAILED"
    assert result["processing_errors"] == [{"stage": "live", "error_type": "ValueError"}]
    assert "PRIVATE" not in json.dumps(result)
    with Session(engine) as session:
        assert session.get(EditorialRun, package.raw_item_id) is None
        assert session.scalar(select(Post)) is None


def test_revalidation_failure_prevents_import_after_successful_live_fetch(
    ready_package, offline, monkeypatch,
):
    engine, package = ready_package
    validated = []

    def validate(session, request, package, *, now):
        validated.append(True)
        if len(validated) == 2:
            raise ValueError("PRIVATE-CHANGED-SCHEDULER")
        return package

    monkeypatch.setattr(worker, "validate_fallback_package", validate)
    result = worker.run_worker(engine, _parse(_input(package)))
    assert validated == [True, True]
    assert result["processing_errors"] == [{"stage": "revalidate", "error_type": "ValueError"}]
    with Session(engine) as session:
        assert session.get(EditorialRun, package.raw_item_id) is None


@pytest.mark.parametrize("invalidate,declares_version", [
    (False, False), (False, True), (True, False),
])
def test_real_fallback_validation_requires_the_recorded_gemini_failure(
    fallback_session, monkeypatch, invalidate, declares_version,
):
    session, raw, scheduler = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    package = package_for_request(request)
    if declares_version:
        package = package.model_copy(update={"outcome": package.outcome.model_copy(update={
            "writing_matrix_version": CHANNEL_STYLE_VERSION,
        })})
        digest = context_sha256(package)
        package = package.model_copy(update={"reviews": tuple(
            review.model_copy(update={"context_sha256": digest}) for review in package.reviews
        )})
    fetched = []
    if invalidate:
        scheduler.details = {"processing_errors": [
            {"raw_item_id": raw.id, "error_type": "ValueError"},
        ]}
        session.commit()

    def live(value):
        fetched.append(True)
        return tuple(EvidenceDocument.model_validate(document.model_dump())
                     for document in value.event.documents)

    monkeypatch.setattr(worker.server_runtime, "fetch_documents", live)
    result = worker.run_worker(session.get_bind(), _parse(_input(package, request)), now=NOW)
    assert result["imported"] == (0 if invalidate else 1)
    assert result["fallback_required"] is invalidate
    assert fetched == ([] if invalidate else [True])
    stored = session.get(EditorialRun, raw.id)
    assert (stored is None) is invalidate
    if stored is not None:
        assert stored.outcome["writing_matrix_version"] == CHANNEL_STYLE_VERSION
        package_outcome = stored.outcome["_package"]["outcome"]
        assert ("writing_matrix_version" in package_outcome) is declares_version


def test_fallback_cannot_attest_a_different_writing_matrix(fallback_session):
    session, raw, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    package = package_for_request(request)
    package = package.model_copy(update={"outcome": package.outcome.model_copy(update={
        "writing_matrix_version": "ru-local-news-v999",
    })})
    with pytest.raises(gpt_fallback.FallbackValidationError, match="Версия матрицы"):
        gpt_fallback.validate_fallback_package(session, request, package, now=NOW)
    assert session.get(EditorialRun, raw.id) is None


@pytest.mark.parametrize("different_reply", [False, True])
def test_replaying_a_saved_ready_decision_does_not_send_or_spend_attempts(
    fallback_session, monkeypatch, different_reply,
):
    session, raw, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    package = package_for_request(request)
    monkeypatch.setattr(worker, "_check_live_evidence", lambda package: None)
    first = worker.run_worker(session.get_bind(), _parse(_input(package, request)), now=NOW)
    assert first["imported"] == 1
    previous = copy.deepcopy(session.get(EditorialRun, raw.id).outcome)
    if different_reply:
        reviews = tuple(review.model_copy(update={"reviewer_id": f"new-{review.role}"})
                        for review in package.reviews)
        package = package.model_copy(update={"reviews": reviews})
    monkeypatch.setattr(worker, "_check_live_evidence",
                        lambda package: pytest.fail("Сохранённый результат не проверяется снова"))

    result = worker.run_worker(
        session.get_bind(), _parse(_input(package, request)), send_enabled=True, now=NOW,
    )
    assert result["status"] == "PRIMARY_OK"
    assert result["obsolete_responses"] == {"already_resolved": 1}
    assert result["imported"] == result["sent_count"] == result["unresolved"] == 0
    assert not result["fallback_required"]
    session.expire_all()
    assert session.get(EditorialRun, raw.id).outcome == previous
    assert lifecycle_state(session, raw.id, now=NOW)["fallback_attempts"] == 1


def test_replaying_an_editorial_rejection_uses_the_saved_decision(fallback_session):
    session, raw, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    result = {
        "version": 1,
        "request_sha256": hashlib.sha256(canonical_json(request).encode()).hexdigest(),
        "packages": [], "rejected": [{"raw_item_id": raw.id, "category": "transport",
                                     "rationale": "Детали не изменили ситуацию для пассажиров."}],
    }
    payload = _parse({"request": request, "result": result})
    first = worker.run_worker(session.get_bind(), payload, now=NOW)
    second = worker.run_worker(session.get_bind(), payload, now=NOW)
    assert first["declined"] == 1
    assert second["status"] == "PRIMARY_OK", (
        second, lifecycle_state(session, raw.id, now=NOW).get("reason"),
    )
    assert second["obsolete_responses"] == {"already_resolved": 1}
    assert second["declined"] == second["rejected"] == 0
    assert lifecycle_state(session, raw.id, now=NOW)["fallback_attempts"] == 1


@pytest.mark.parametrize("state", [
    "waiting", "swept", "late", "hard_limit", "tampered", "event_started",
])
def test_timely_reply_survives_queue_and_keeps_the_original_deadlines(
    fallback_session, monkeypatch, state,
):
    session, raw, _ = fallback_session
    raw_id = raw.id
    assert before_attempt(session, raw_id, now=NOW)
    after_error(session, raw_id, "GeminiWorkerError", now=NOW)
    second = NOW + timedelta(minutes=5)
    assert before_attempt(session, raw_id, now=second)
    after_error(session, raw_id, "GeminiWorkerError", now=second)
    request = gpt_fallback.build_request(session, now=second)
    short = response_deadline(session, raw_id)
    assert short is not None and request is not None
    hard = lifecycle_state(session, raw_id, now=second)["deadline_at"]
    package = package_for_request(request)
    late = short + timedelta(seconds=3)
    received = short - timedelta(minutes=4)
    if state == "swept":
        assert lifecycle_state(session, raw_id, now=late)["reason"] == "fallback_deadline_exceeded"
    if state == "late":
        received = short
    if state == "hard_limit":
        late = datetime.fromisoformat(hard)
    if state == "tampered":
        raw.body += "\nНовая редакция источника."
    if state == "event_started":
        ledger = session.scalar(select(SchedulerRun).where(
            SchedulerRun.task_type == "material_lifecycle"))
        ledger.details = {**ledger.details, "fallback_event_starts_at": short.isoformat()}
    session.commit()
    reads = []
    monkeypatch.setattr(worker, "_check_live_evidence",
                        lambda value: reads.append(value.raw_item_id))
    value = _input(package, request)
    digest = hashlib.sha256(canonical_json(value["result"]).encode()).hexdigest()
    receipt = GPTSubmission(42, digest, received)
    result = worker.run_worker(session.get_bind(), _parse(value), now=late, submission=receipt)
    session.expire_all()
    if state in {"waiting", "swept"}:
        assert reads == [raw_id]
        assert result["imported"] == 1
        saved = lifecycle_state(session, raw_id, now=late)
        assert saved["queued_fallback_reply"] == receipt.audit()
        assert saved["fallback_attempts"] == 1
        assert saved["fallback_deadline_at"] == short.isoformat()
        assert saved["deadline_at"] == hard
        replay = worker.run_worker(session.get_bind(), _parse(value), now=late, submission=receipt)
        assert replay["imported"] == replay["sent_count"] == 0
        assert reads == [raw_id]
    else:
        assert reads == []
        assert result["imported"] == result["sent_count"] == 0
        assert lifecycle_state(session, raw_id, now=late)["fallback_attempts"] == 0


@pytest.mark.parametrize("trusted_scope", [False, True])
def test_expired_request_checks_scope_and_keeps_a_new_authorized_attempt(
    fallback_session, monkeypatch, trusted_scope,
):
    session, raw, prior = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    package = package_for_request(request)
    late = NOW + gpt_fallback.REQUEST_TTL + timedelta(seconds=1)
    session.add(SchedulerRun(
        task_key=prior.task_key, task_type=prior.task_type, city=prior.city, status="partial",
        scheduled_for=late - timedelta(minutes=4), started_at=late - timedelta(minutes=4),
        finished_at=late - timedelta(minutes=1), details=prior.details,
    ))
    session.commit()
    if not trusted_scope:
        request = {**request, "scheduler_run_id": 999_999}
    monkeypatch.setattr(worker, "_check_live_evidence",
                        lambda package: pytest.fail("Просроченный запрос не открывает проверку"))
    result = worker.run_worker(session.get_bind(), _parse(_input(package, request)), now=late)
    assert result["obsolete_responses"] == ({"request_expired": 1} if trusted_scope else {})
    assert result["status"] == ("PRIMARY_OK" if trusted_scope else "PRIMARY_FAILED")
    assert result["fallback_required"]
    assert gpt_fallback.pending_gpt_ids(session, now=late) == {raw.id}
    assert session.get(EditorialRun, raw.id) is None
    assert session.scalar(select(SchedulerRun).where(
        SchedulerRun.task_type == "material_lifecycle",
    )) is None


@pytest.mark.parametrize("trusted_scope", [False, True])
def test_late_refusal_keeps_separate_publication_approval(fallback_session, trusted_scope):
    session, raw, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    raw_id = raw.id
    lifecycle_state(session, raw_id, now=NOW)
    record = session.scalar(select(SchedulerRun).where(
        SchedulerRun.task_type == "material_lifecycle",
    ))
    assert record is not None
    _block(session, record, None, None, now=NOW, reason="separate_publication_approval_required")
    session.commit()
    if not trusted_scope:
        request = {**request, "scheduler_run_id": 999_999}
    payload = _parse({
        "request": request,
        "result": {
            "version": 1,
            "request_sha256": hashlib.sha256(canonical_json(request).encode()).hexdigest(),
            "packages": [],
            "rejected": [{
                "raw_item_id": raw_id, "category": "transport",
                "rationale": "Самостоятельный городской повод не подтверждён.",
            }],
        },
    })

    result = worker.run_worker(session.get_bind(), payload, now=NOW, send_enabled=True)

    assert result["status"] == ("PRIMARY_OK" if trusted_scope else "PRIMARY_FAILED")
    expected = {"publication_approval_required": 1} if trusted_scope else {}
    assert result["obsolete_responses"] == expected
    assert result["sent_count"] == result["declined"] == 0
    session.expire_all()
    assert record.details["reason"] == "separate_publication_approval_required"
    assert record.details["fallback_attempts"] == 0
    assert session.get(EditorialRun, raw_id) is None


def test_competing_reply_does_not_fail_the_active_fallback_lease(fallback_session, monkeypatch):
    session, raw, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    payload = _parse(_input(package_for_request(request), request))
    competing = []

    def live(package):
        assert not competing, "Конкурирующий ответ не должен обращаться к источнику"
        competing.append(worker.run_worker(session.get_bind(), payload, now=NOW))

    monkeypatch.setattr(worker, "_check_live_evidence", live)
    first = worker.run_worker(session.get_bind(), payload, now=NOW)
    assert first["status"] == "PRIMARY_OK" and first["imported"] == 1
    assert competing[0]["status"] == "PRIMARY_OK"
    assert competing[0]["obsolete_responses"] == {"attempt_in_progress": 1}
    assert competing[0]["processing_errors"] == []
    assert lifecycle_state(session, raw.id, now=NOW)["fallback_attempts"] == 1
    assert session.get(EditorialRun, raw.id).outcome["status"] == "ready"


def test_uncertain_delivery_remains_a_real_claim_error(fallback_session, monkeypatch):
    session, raw, _ = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    payload = _parse(_input(package_for_request(request), request))
    monkeypatch.setattr(worker, "_check_live_evidence", lambda package: None)
    assert worker.run_worker(session.get_bind(), payload, now=NOW)["imported"] == 1
    run = session.get(EditorialRun, raw.id)
    run.delivery_status = "uncertain"
    session.commit()

    result = worker.run_worker(session.get_bind(), payload, send_enabled=True, now=NOW)
    assert result["status"] == "PRIMARY_FAILED"
    assert result["obsolete_responses"] == {} and result["sent_count"] == 0
    assert result["processing_errors"] == [{
        "stage": "claim", "error_type": "FallbackClaimError",
        "reason": "delivery_reconciliation_required",
    }]
    session.expire_all()
    assert run.delivery_status == "uncertain"


@pytest.mark.parametrize("case", ["repeat", "changed_dates", "late_repeat"])
def test_fallback_resolves_transport_retellings_without_retry(
    fallback_session, monkeypatch, case,
):
    monkeypatch.setenv("EDITORIAL_CHANNEL_MODE", "public")
    session, raw, scheduler = fallback_session
    now = datetime.now(UTC) - timedelta(seconds=1)
    start = (now + timedelta(days=1)).date()
    end = start + timedelta(days=3)
    raw.published_at = raw.ingested_at = now - timedelta(minutes=30)
    scheduler.scheduled_for = scheduler.started_at = now - timedelta(minutes=20)
    scheduler.finished_at = now - timedelta(minutes=5)
    raw.title = "Izmena trase linije 82"
    raw.body = (
        f"Linija 82 ide izmenjenom trasom od {start:%d.%m.%Y} do {end:%d.%m.%Y} zbog radova."
    )
    session.commit()
    request = gpt_fallback.build_request(session, now=now)
    original = package_for_request(request)
    draft = present_draft(RussianDraft(
        title="Автобус №82 пойдёт в объезд",
        body=f"С {start:%d.%m.%Y} по {end:%d.%m.%Y} автобус №82 идёт в объезд из-за ремонта.",
        claim_ids=("c1",),
    ), original.presentation, category="transport")
    payload = original.model_dump(mode="json")
    payload["urgent"] = True
    payload["outcome"]["draft"] = draft.model_dump(mode="json")
    claim = payload["outcome"]["claims"]["claims"][0]
    claim["text"] = raw.body
    claim["citations"][0]["quote"] = raw.body
    payload["presentation"] = bind_native_map_draft(original.presentation, draft).model_dump(
        mode="json",
    )
    for review in payload["reviews"]:
        review["draft_sha256"] = draft_sha256(draft)
    bind_facts_check(payload)
    digest = context_sha256(EditorialPackage.model_validate_json(json.dumps(payload)))
    for review in payload["reviews"]:
        review["context_sha256"] = digest
    package = EditorialPackage.model_validate_json(json.dumps(payload))

    older = RawItem(
        source_id=raw.source_id, external_id="previous-route-update",
        url="https://www.beograd.rs/previous-route.html",
        title="Архивная статья", body="Снимок предыдущего источника.",
    )
    previous_end = end + timedelta(days=int(case == "changed_dates"))
    sent = Post(
        city="belgrade", category="transport", status="ready", confidence=.99,
        title="На линии 82 изменили схему движения",
        body=f"Маршрут 82 с {start:%d.%m.%Y} до {previous_end:%d.%m.%Y} идёт по временной схеме.",
        published_at=now - timedelta(hours=1) if case != "late_repeat" else None,
        telegram_message_id=124 if case != "late_repeat" else None,
    )
    session.add_all([older, sent])
    session.flush()
    previous_post_id = sent.id
    earlier_run = EditorialRun(raw_item_id=older.id, post_id=sent.id, outcome={"status": "ready"},
                              evidence={}, delivery_status=(
                                  "pending" if case == "late_repeat" else "sent"))
    session.add(earlier_run)
    session.commit()
    monkeypatch.setattr(worker, "_check_live_evidence", lambda package: None)
    result = worker.run_worker(session.get_bind(), _parse(_input(package, request)), now=now)

    assert result["status"] == "PRIMARY_OK"
    assert result["processing_errors"] == []
    assert not result["fallback_required"]
    session.expire_all()
    run = session.get(EditorialRun, raw.id)
    if case == "repeat":
        assert result["declined"] == 1 and result["imported"] == 0
        assert run.post_id is None
        assert run.outcome["reason"] == "lifecycle_published_transport_duplicate"
        state = lifecycle_state(session, raw.id, now=now)
        assert (state["state"], state["next_action"]) == ("blocked", None)
        assert state["duplicate_of_post_id"] == previous_post_id
        assert gpt_fallback.pending_gpt_ids(session, now=now) == set()
    else:
        assert result["imported"] == 1 and result["declined"] == 0
        assert run.outcome["status"] == "ready" and run.post_id is not None
    if case == "late_repeat":
        import asyncio

        def live(value):
            return tuple(EvidenceDocument.model_validate(doc.model_dump())
                         for doc in value.event.documents)

        class Bot:
            def __init__(self, *args):
                pass

            async def send_message(self, *args, **kwargs):
                pytest.fail("Повтор не должен доходить до Telegram")

        prior = session.get(Post, previous_post_id)
        prior.telegram_message_id = 124
        prior.published_at = now
        earlier_run.delivery_status = "sent"
        session.commit()
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-test-value")
        monkeypatch.setattr(worker.server_cycle, "fetch_documents", live)
        monkeypatch.setattr(worker.server_cycle, "TelegramBotAPI", Bot)
        blocked = []
        assert asyncio.run(worker.server_cycle.publish_pending(
            session.get_bind(), enabled=True, only_raw_ids={raw.id}, blocked=blocked,
        )) == []
        assert blocked == []
        session.expire_all()
        assert run.outcome["reason"] == "lifecycle_published_transport_duplicate"
        assert lifecycle_state(session, raw.id, now=datetime.now(UTC))["next_action"] is None
    assert session.get(Post, previous_post_id).telegram_message_id == 124


@pytest.mark.parametrize("approve", [True, False])
def test_batch_reserve_reaches_final_decision_in_same_cycle(fallback_session, monkeypatch, approve):
    session, raw, scheduler = fallback_session
    engine = session.get_bind()
    scheduler.details = {"processing_errors": [], "batch_preselection": {
        "status": "gpt_waiting", "gpt_slots": 5, "gpt_candidate_ids": [raw.id],
        "error_type": "GeminiWorkerError", "error_stage": "provider",
        "full_review_ids": [],
    }}
    session.commit()
    brief = build_batch_request(session, now=NOW)
    rank = {"version": 2, "kind": "batch_preselection", "selected_ids": [raw.id],
            "request_sha256": hashlib.sha256(canonical_json(brief).encode()).hexdigest()}
    assert worker.save_batch_rank(engine, brief, rank, now=NOW)["selected_count"] == 1
    assert worker.save_batch_rank(engine, brief, rank, now=NOW)["selected_count"] == 1
    request = build_ranked_request(session, brief, rank, now=NOW)
    assert request["scheduler_run_id"] == scheduler.id
    assert gpt_fallback.pending_gpt_ids(session, now=NOW) == {raw.id}
    if approve:
        payload = _input(package_for_request(request), request)
        monkeypatch.setattr(worker, "_check_live_evidence", lambda package: None)
    else:
        payload = {"request": request, "result": {
            "version": 1,
            "request_sha256": hashlib.sha256(canonical_json(request).encode()).hexdigest(),
            "packages": [],
            "rejected": [{"raw_item_id": raw.id, "category": "transport",
                          "rationale": "Детали заявки уже не представляют интереса читателю."}],
        }}
    result = worker.run_worker(engine, _parse(payload), now=NOW)
    assert result["status"] == "PRIMARY_OK"
    assert result["imported"] == int(approve)
    assert result["declined"] == int(not approve)
    assert result["sent_count"] == 0
    assert result["fallback_required"] is False
    run = session.get(EditorialRun, raw.id)
    assert run is not None
    if not approve:
        assert run.post_id is None
        assert run.outcome["reason"] == "lifecycle_fallback_editorial_rejection"
        assert run.outcome["_lifecycle_block"]["previous_reason"] == "gpt_ranking_rejected"
    assert build_ranked_request(session, brief, rank, now=NOW) is None
    assert gpt_fallback.pending_gpt_ids(session, now=NOW) == set()


@pytest.mark.parametrize("audit_failure", ["none", "both", "second"])
@pytest.mark.parametrize("approve", [False, True])
def test_unconfirmed_rejection_uses_existing_full_fallback_once(
    fallback_session, monkeypatch, approve, audit_failure,
):
    from relocant_media.services import material_lifecycle as core

    session, raw, scheduler = fallback_session
    source = session.get(Source, raw.source_id)
    snapshot = _snapshot_member(raw, source)
    now = NOW
    original = core.lifecycle_state(session, raw.id, now=now)

    def reject():
        session.add(EditorialRun(raw_item_id=raw.id, delivery_status="pending", created_at=now,
            evidence={**snapshot, "documents": [snapshot]},
            outcome={"status": "skipped", "reason": "not_selected",
                     "ranking": {"category": "transport"}}))
        session.flush()
        core.after_result(session, raw.id, now=now)

    assert core.before_attempt(session, raw.id, now=now)
    reject()
    for attempt in range(2):
        assert core.before_attempt(session, raw.id, now=now, channel="rejection_audit")
        if audit_failure == "both" or audit_failure == "second" and attempt == 1:
            core.after_error(session, raw.id, "TimeoutError", now=now, channel="rejection_audit")
            if attempt == 0:
                now += timedelta(minutes=5)
        else:
            core.record_rejection_review(session, raw.id, {
                "decision": "retry_processing", "basis": "unsupported_rejection",
                "reviewed_at": now.isoformat(), "synthetic_attempt": attempt,
            }, now=now)
            core.rejection_reviewed(session, raw.id, justified=False, now=now)
            if attempt == 0:
                assert core.before_attempt(session, raw.id, now=now)
                assert core.archive_for_retry(session, raw.id, now=now)
                reject()
    before = core.lifecycle_state(session, raw.id, now=now)
    assert before["next_action"] == "fallback" and before["audit_attempts"] == 2
    assert before["fallback_attempts"] == 0
    if audit_failure != "none":
        assert before["rejection_justified"] is None
        assert before["unconfirmed_rejection_fallback"] is True
    if audit_failure == "second":
        assert [review["decision"] for review in before["rejection_review_history"]] == [
            "retry_processing", "audit_error"]
    scheduler.details = {"processing_errors": [], "lifecycle_fallback_ids": [raw.id]}
    session.commit()
    request = gpt_fallback.build_request(session, now=now)
    assert request is not None and request["scheduler_run_id"] == scheduler.id
    gpt_fallback.validate_fallback_candidate(session, request, raw.id, now=now)
    if approve:
        payload = _input(package_for_request(request), request)
        monkeypatch.setattr(worker, "_check_live_evidence", lambda package: None)
    else:
        payload = {"request": request, "result": {"version": 1,
            "request_sha256": hashlib.sha256(canonical_json(request).encode()).hexdigest(),
            "packages": [], "rejected": [{"raw_item_id": raw.id, "category": "transport",
                "rationale": "Исходные сведения не подтверждают значимость события."}]}}
    result = worker.run_worker(session.get_bind(), _parse(payload), now=now)
    assert result["unresolved"] == 0 and result["sent_count"] == 0
    session.expire_all()
    state = core.lifecycle_state(session, raw.id, now=now)
    assert state["fallback_attempts"] == 1 and state["audit_attempts"] == 2
    assert state["attempts"] == before["attempts"]
    assert state["deadline_at"] == original["deadline_at"]
    assert state["fallback_deadline_at"] == before["fallback_deadline_at"]
    assert len(state["rejection_review_history"]) == 2
    if approve:
        assert state["state"] == "ready" and state["next_action"] == "deliver"
        assert session.get(EditorialRun, raw.id).post_id is not None
    else:
        assert state["state"] == "blocked" and state["reason"] == "fallback_editorial_rejection"
        assert session.get(EditorialRun, raw.id).post_id is None
    assert not core.before_attempt(session, raw.id, now=now, channel="fallback")


def test_real_gemini_failure_can_recover_an_existing_selection_hold(
    fallback_session, monkeypatch,
):
    session, raw, _ = fallback_session
    source = session.get(Source, raw.source_id)
    document = EvidenceDocument.model_validate(_snapshot_member(raw, source))
    hold = EditorialRun(
        raw_item_id=raw.id, delivery_status="pending",
        outcome={"status": "human_review", "reason": "selection_ungrounded_evidence"},
        evidence={**document.model_dump(mode="json"), "city": source.city,
                  "event_key": event_key(_candidate(raw)),
                  "documents": [_snapshot_member(raw, source)]},
    )
    session.add(hold)
    session.commit()
    assert gpt_fallback.pending_gpt_ids(session, now=NOW) == {raw.id}
    request = gpt_fallback.build_request(session, now=NOW)
    package = package_for_request(request)
    monkeypatch.setattr(worker, "_check_live_evidence", lambda package: None)
    result = worker.run_worker(session.get_bind(), _parse(_input(package, request)), now=NOW)
    assert result["imported"] == 1
    assert result["unresolved"] == 0
    session.refresh(hold)
    assert hold.outcome["_previous_policy_hold"]["outcome"]["reason"] == (
        "selection_ungrounded_evidence"
    )
    assert hold.outcome["_autonomous_assessment"]["reviewed_package"]
    assert gpt_fallback.pending_gpt_ids(session, now=NOW) == set()


def test_gpt_fallback_does_not_reopen_a_hold_with_a_delivery_receipt(fallback_session):
    session, raw, _ = fallback_session
    hold = EditorialRun(
        raw_item_id=raw.id, delivery_status="pending", staging_message_id=42,
        outcome={"status": "human_review", "reason": "selection_ungrounded_evidence"},
        evidence={},
    )
    session.add(hold)
    session.commit()
    assert gpt_fallback.pending_gpt_ids(session, now=NOW) == set()
    assert gpt_fallback.build_request(session, now=NOW) is None


@pytest.mark.parametrize("existing_hold", [False, True])
def test_subset_response_keeps_unresolved_tail_but_accepts_a_known_human_hold(
    ready_package, offline, existing_hold,
):
    engine, package = ready_package
    with Session(engine) as session:
        other = RawItem(
            source_id=package.source_id, external_id="unanswered", url="https://example.com/other",
            title="Самостоятельная тема", body="Другой материал из запроса", published_at=None,
        )
        session.add(other)
        session.flush()
        other_id = other.id
        if existing_hold:
            session.add(EditorialRun(raw_item_id=other_id, evidence={},
                                     outcome={"status": "human_review"}, delivery_status="pending"))
        session.commit()
    request = {"candidates": [{"raw_item_id": package.raw_item_id}, {"raw_item_id": other_id}]}
    result = worker.run_worker(engine, _parse(_input(package, request)))
    assert result["unresolved"] == (0 if existing_hold else 1)
    assert result["fallback_required"] is not existing_hold
    assert result["processing_errors"] == []


def test_deferral_records_a_reason_without_consuming_the_retry_or_creating_a_post(
    fallback_session, monkeypatch,
):
    session, raw, run = fallback_session
    before = copy.deepcopy(lifecycle_state(session, raw.id, now=NOW))
    session.commit()
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    digest = hashlib.sha256(canonical_json(request).encode()).hexdigest()
    value = {"request": request, "result": {"version": 1, "request_sha256": digest,
             "packages": [], "deferred": [{"raw_item_id": raw.id,
                                           "reason": "sensitive_review_required"}]}}
    payload = _parse(value)
    engine = session.get_bind()

    def forbidden(*args, **kwargs):
        pytest.fail("Причина ожидания не должна запускать чтение, импорт или доставку")

    monkeypatch.setattr(worker, "_check_live_evidence", forbidden)
    monkeypatch.setattr(worker, "import_package", forbidden)
    monkeypatch.setattr(worker, "_publish_imported", forbidden)
    for now in (NOW, NOW + timedelta(seconds=1)):
        report = worker.run_worker(engine, payload, now=now, send_enabled=True)
        assert report["status"] == "PRIMARY_PARTIAL" and report["fallback_required"]
        assert report["deferred_reasons"] == {"sensitive_review_required": 1}
        assert report["unresolved"] == 1
        assert report["imported"] == report["awaiting_owner"] == report["sent_count"] == 0
    with Session(engine) as saved:
        note = saved.get(SchedulerRun, run.id).details["gpt_fallback_deferrals"][str(raw.id)]
        assert note == {"reason": "sensitive_review_required", "request_sha256": digest,
                        "requested_at": NOW.isoformat(), "recorded_at": NOW.isoformat()}
        assert lifecycle_state(saved, raw.id, now=NOW) == before
        assert saved.get(EditorialRun, raw.id) is None
        assert not saved.scalars(select(Post)).first()
        assert gpt_fallback.pending_gpt_ids(saved, now=NOW) == {raw.id}

    value["result"]["deferred"][0]["reason"] = "source_confirmation_missing"
    conflict = worker.run_worker(engine, _parse(value), now=NOW)
    assert conflict["status"] == "PRIMARY_FAILED"
    assert conflict["processing_errors"][0]["reason"] == "deferral_conflict"


def test_deferral_requires_an_exact_candidate_and_disallows_multiple_outcomes(fallback_session):
    session, raw, run = fallback_session
    request = gpt_fallback.build_request(session, now=NOW)
    assert request is not None
    digest = hashlib.sha256(canonical_json(request).encode()).hexdigest()
    value = {"request": request, "result": {
        "version": 1, "request_sha256": digest,
        "packages": [], "deferred": [
            {"raw_item_id": raw.id + 10, "reason": "source_confirmation_missing"},
        ],
    }}
    report = worker.run_worker(session.get_bind(), _parse(value), now=NOW)
    assert report["status"] == "PRIMARY_FAILED" and not report["deferred_reasons"]
    session.refresh(run)
    assert "gpt_fallback_deferrals" not in run.details

    value["result"]["deferred"][0]["raw_item_id"] = raw.id
    value["result"]["rejected"] = [{"raw_item_id": raw.id, "category": "transport",
                                    "rationale": "Повтор."}]
    with pytest.raises(ValidationError, match="уникальных решений"):
        _parse(value)


@pytest.mark.parametrize("kind", ["source_map", "native_map"])
def test_government_map_fails_closed_until_its_live_adapter_checks_html(
    ready_package, offline, kind,
):
    _, package = ready_package
    document = package.event.documents[0].model_copy(update={
        "source_id": worker.server_runtime.SOURCE_ID,
    })
    additions = ({"source_map": {"source_page": document.url}}
                 if kind == "source_map" else {"native_map": {"point": {
                     "source_url": document.url}}})
    package = package.model_copy(update={
        "event": package.event.model_copy(update={"documents": (document,)}),
        "presentation": package.presentation.model_copy(update=additions),
    })
    with pytest.raises(ValueError, match="живую проверку карты"):
        worker._check_live_evidence(package)
    assert offline == []


def test_only_successfully_imported_packages_enter_normal_delivery(
    ready_package, offline, monkeypatch,
):
    engine, package = ready_package
    payload = _input(package)
    other = package.model_dump(mode="json")
    other["raw_item_id"] = package.raw_item_id + 100
    other["event"]["documents"][0]["raw_item_id"] = other["raw_item_id"]
    payload["result"]["packages"].append(other)
    sent = []
    original_fetch = worker.server_cycle.fetch_documents

    def validate(session, request, value, *, now):
        if value.raw_item_id != package.raw_item_id:
            raise ValueError("PRIVATE-UNREQUESTED-CANDIDATE")
        return value

    async def publish(engine, *, enabled, only_raw_ids, blocked, scheduler_run_id=None):
        assert enabled is True
        assert worker.server_cycle.fetch_documents is worker.server_runtime.fetch_documents
        sent.append(only_raw_ids)
        return [42]

    monkeypatch.setattr(worker, "validate_fallback_package", validate)
    monkeypatch.setattr(worker.server_cycle, "publish_pending", publish)
    result = worker.run_worker(engine, _parse(payload), send_enabled=True)
    assert result["status"] == "PRIMARY_PARTIAL"
    assert result["imported"] == result["rejected"] == result["sent_count"] == 1
    assert sent == [{package.raw_item_id}]
    assert worker.server_cycle.fetch_documents is original_fetch
    assert "PRIVATE" not in json.dumps(result)


def test_exact_sent_replay_preserves_receipt_without_entering_delivery(
    ready_package, offline, monkeypatch,
):
    engine, package = ready_package
    payload = _parse(_input(package))
    assert worker.run_worker(engine, payload)["imported"] == 1
    with Session(engine) as session:
        run = session.get(EditorialRun, package.raw_item_id)
        run.delivery_status = "sent"
        post = session.get(Post, run.post_id)
        post.telegram_message_id = 42
        post.published_at = datetime.now(UTC)
        session.commit()

    async def forbidden(*args, **kwargs):
        raise AssertionError("Подтверждённая квитанция не должна запускать повторную отправку")

    monkeypatch.setattr(worker.server_cycle, "publish_pending", forbidden)
    result = worker.run_worker(engine, payload, send_enabled=True)
    assert result["status"] == "PRIMARY_OK" and result["sent_count"] == 0
    with Session(engine) as session:
        run = session.get(EditorialRun, package.raw_item_id)
        assert run.delivery_status == "sent"
        assert session.get(Post, run.post_id).telegram_message_id == 42


def test_delivery_failure_restores_fetch_adapter_and_does_not_retry(
    ready_package, offline, monkeypatch,
):
    engine, package = ready_package
    previous = worker.server_cycle.fetch_documents
    attempts = []

    async def failed(*args, **kwargs):
        attempts.append(True)
        raise TimeoutError("PRIVATE-SEND-DETAILS")

    monkeypatch.setattr(worker.server_cycle, "publish_pending", failed)
    result = worker.run_worker(engine, _parse(_input(package)), send_enabled=True)
    assert attempts == [True]
    assert result["status"] == "PRIMARY_PARTIAL"
    assert result["processing_errors"] == [{"stage": "publish", "error_type": "TimeoutError"}]
    assert worker.server_cycle.fetch_documents is previous
    assert "PRIVATE" not in json.dumps(result)


def test_cli_uses_existing_database_and_writes_only_structural_report(
    ready_package, offline, tmp_path, monkeypatch, capsys,
):
    engine, package = ready_package
    private = tmp_path / "private.json"
    private.write_text(json.dumps(_input(package)), encoding="utf-8")
    output = tmp_path / "new-cycle"
    monkeypatch.setenv("DATABASE_URL", str(engine.url))
    monkeypatch.delenv("EDITORIAL_SEND_ENABLED", raising=False)
    monkeypatch.setattr(sys, "argv", ["worker", "--input", str(private), "--output", str(output)])

    worker.main()

    printed = capsys.readouterr().out
    report = json.loads((output / "server-report.json").read_text(encoding="utf-8"))
    assert json.loads(printed) == report
    assert report["status"] == "PRIMARY_OK" and report["delivery_enabled"] is False
    assert "PRIVATE" not in printed and package.evidence.url not in printed
    assert package.outcome.draft.body not in printed
    assert [item.name for item in output.iterdir()] == ["server-report.json"]
    before = (output / "server-report.json").read_bytes()
    with pytest.raises(SystemExit):
        worker.main()
    assert (output / "server-report.json").read_bytes() == before


def test_cli_reports_batch_failure_reason_without_request_text(
    ready_package, tmp_path, monkeypatch, capsys,
):
    engine, _ = ready_package
    private = tmp_path / "private.json"
    private.write_text(json.dumps({
        "request": {"text": "PRIVATE_REQUEST"},
        "result": {"kind": "batch_preselection"},
    }), encoding="utf-8")
    output = tmp_path / "failed-cycle"
    monkeypatch.setenv("DATABASE_URL", str(engine.url))
    monkeypatch.setattr(sys, "argv", ["worker", "--input", str(private), "--output", str(output)])

    def rejected(*args, **kwargs):
        raise gpt_fallback.FallbackValidationError("PRIVATE_ERROR", code="request_expired")

    monkeypatch.setattr(worker, "save_batch_rank", rejected)
    with pytest.raises(SystemExit) as stopped:
        worker.main()
    assert stopped.value.code == 1

    report = json.loads((output / "server-report.json").read_text(encoding="utf-8"))
    actions_runtime.report_failure(output, 1)
    emitted = capsys.readouterr()
    assert json.loads(emitted.out) == report
    assert json.loads(emitted.err)["runtime_failure"]["processing_errors"] == [{
        "stage": "batch_preselection", "error_type": "FallbackValidationError",
        "reason": "request_expired",
    }]
    assert "PRIVATE" not in emitted.out + emitted.err


def test_cli_defers_refresh_without_matching_new_source(
    ready_package, tmp_path, monkeypatch, capsys,
):
    engine, _ = ready_package
    private = tmp_path / "private.json"
    request = {"text": "PRIVATE-REQUEST"}
    private.write_text(json.dumps({
        "request": request,
        "result": {"version": 3, "kind": "evidence_refresh", "raw_item_id": 23,
                   "request_sha256": hashlib.sha256(canonical_json(request).encode()).hexdigest(),
                   "urls": ["https://n1info.rs/vesti/unrelated-exhibition/"]},
    }), encoding="utf-8")
    output = tmp_path / "deferred-cycle"
    monkeypatch.setenv("DATABASE_URL", str(engine.url))
    monkeypatch.setattr(sys, "argv", ["worker", "--input", str(private), "--output", str(output)])

    def unconfirmed(*args, **kwargs):
        raise gpt_fallback.FallbackValidationError(
            "PRIVATE-ERROR", code=worker.NO_MATCHING_REFRESH_SOURCE,
        )

    monkeypatch.setattr(worker, "refresh_gpt_evidence", unconfirmed)
    worker.main()
    actions_runtime._report_fallback_result(output)
    emitted = capsys.readouterr().out
    report, observation = (json.loads(line) for line in emitted.splitlines())
    assert report["status"] == "PRIMARY_PARTIAL" and report["unresolved"] == 1
    assert observation["gpt_fallback_result"]["deferred_reasons"] == {
        "source_confirmation_missing": 1,
    }
    assert "PRIVATE" not in emitted
    assert [item.name for item in output.iterdir()] == ["server-report.json"]


def test_invalid_input_does_not_open_database_or_echo_private_data(tmp_path, monkeypatch, capsys):
    private = tmp_path / "private.json"
    private.write_text('{"PRIVATE-INVALID": "private-input"}', encoding="utf-8")
    output = tmp_path / "new-cycle"
    monkeypatch.setattr(sys, "argv", ["worker", "--input", str(private), "--output", str(output)])
    monkeypatch.setattr(worker, "create_engine", lambda *args: pytest.fail("no database needed"))
    with pytest.raises(SystemExit):
        worker.main()
    printed = capsys.readouterr().out
    assert json.loads(printed)["error_type"] == "ValidationError"
    assert "PRIVATE" not in printed and "private-input" not in printed
