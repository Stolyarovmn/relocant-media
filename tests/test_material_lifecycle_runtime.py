"""Runtime не обходит штатный пакет и сохраняет границы перед моделью."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from relocant_media.ai.gemini_process import GeminiWorkerError
from relocant_media.ai.models import EvidenceDocument, RankingResult
from relocant_media.ai.public_cache import PublicPreparationCache
from relocant_media.domain.policy import SOURCE_REPLACED_REASON
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services import material_lifecycle as core
from relocant_media.services import material_lifecycle_runtime as lifecycle_runtime
from relocant_media.services.gpt_fallback import _registry
from relocant_media.services.material_lifecycle_runtime import MaterialLifecycleRuntime
from relocant_media.storage.models import Base, EditorialRun, Post, RawItem, Source

NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)
BODY = "Air Serbia upozorava na kašnjenja zbog nepogode u Beogradu."


class Provider:
    def __init__(self, engine, *, decision="retry_processing", error=None, audit_changes=None):
        self.engine, self.decision, self.error = engine, decision, error
        self.audit_changes = audit_changes or {}
        self.calls = []

    def generate_json(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs["task"] == "audit_rejection":
            # Отдельная сессия видит сохранённую попытку до внешнего вызова.
            with Session(self.engine) as session:
                record = session.scalar(select(SchedulerRun))
                assert record.details["state"] == "processing"
                assert record.details["audit_attempts"] >= 1
            if self.error:
                raise self.error
            return json.dumps(dict(raw_item_id=1, decision=self.decision,
                basis=("unsupported_rejection" if self.decision == "retry_processing"
                       else "supported_rejection"),
                rubric_id="city_changes",
                criterion=("unsupported_rejection" if self.decision == "retry_processing"
                           else "insufficient_reader_interest"),
                missing_required_details=[],
                reason="Проверка исходных фактов и обоснованности прежнего отказа.",
                evidence_refs=[dict(source_id="official", url="https://example.test/notice/",
                                    quote=BODY)]) | self.audit_changes)
        return json.dumps(rank())


def rank():
    return dict(should_process=False, relevance=0.2, category="transport", confidence=0.8,
                rationale="Без конкретных номеров рейсов нельзя отбирать предупреждение.")


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'state.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Source(id="official", city="belgrade", name="Официальный источник",
            url="https://example.test", source_type="official_news", trust=1,
            auto_publish=True, enabled=True, high_risk=False))
        session.flush()
        session.add(RawItem(id=1, source_id="official", external_id="1",
            url="https://example.test/notice/", title="Предупреждение авиакомпании", body=BODY,
            published_at=NOW-timedelta(hours=1), published_at_precision="instant",
            ingested_at=NOW))
        session.commit()
    yield engine
    engine.dispose()


def test_first_deadline_is_preserved_until_attempt_then_retry_has_its_own_slot(engine):
    runtime = MaterialLifecycleRuntime(engine, "belgrade", Provider(engine), NOW)
    first = runtime.reconcile()
    assert first.first_attempt_deadlines == {1: NOW + core.MATERIAL_TTL}
    assert first.due_ids == ()
    runtime.now = NOW + timedelta(minutes=1)
    assert runtime.reconcile().first_attempt_deadlines == first.first_attempt_deadlines

    def fail(_):
        raise TimeoutError

    with pytest.raises(TimeoutError):
        runtime.process(1, fail)
    runtime.now += core.RETRY_DELAY
    retry = runtime.reconcile()
    assert retry.due_ids == (1,)
    assert not retry.first_attempt_deadlines


def rejected(engine, **changes):
    with Session(engine) as session:
        raw = session.get(RawItem, 1)
        document = EvidenceDocument(source_id=raw.source_id, url=raw.url, title=raw.title,
            body=raw.body, published_at=raw.published_at,
            published_at_precision=raw.published_at_precision).model_dump(mode="json")
        session.add(EditorialRun(raw_item_id=1,
            outcome=dict(status="skipped", reason="not_selected", ranking=rank()) | changes,
            evidence={**document, "city":"belgrade",
                      "documents":[dict(document, raw_item_id=1)]},
            delivery_status="pending", created_at=NOW))
        session.commit()


def ledger(engine):
    with Session(engine) as session:
        return session.scalar(select(SchedulerRun)).details


def _seed_public_rejection(engine, monkeypatch):
    from relocant_media.services.editorial import _snapshot_member

    profile = _registry()["media_nova"].model_copy(update={"id": "official"})
    monkeypatch.setattr(lifecycle_runtime, "_registry", lambda: {"official": profile})
    with Session(engine) as session:
        source = session.get(Source, "official")
        source.ownership, source.url, source.source_type = "media", str(profile.url), "news_media"
        item = session.get(RawItem, 1)
        item.url = "https://nova.rs/vesti/notice/"
        session.flush()
        assert core.before_attempt(session, 1, now=NOW)
        session.add(EditorialRun(raw_item_id=1, created_at=NOW, delivery_status="pending",
            outcome=dict(status="skipped", reason="ranking_rejected", ranking=rank()),
            evidence={"documents": [_snapshot_member(item, source)]}))
        session.flush()
        state = core.after_result(session, 1, now=NOW)
        assert state["next_action"] == "audit_rejection"
        session.commit()
    return datetime.fromisoformat(state["deadline_at"]) - timedelta(hours=1)


@pytest.mark.parametrize(("decision", "expected"), [
    ("confirm_rejection", "confirmed"), ("retry_processing", "retry"), ("error", "deferred"),
])
def test_audit_waiting_media_preserves_review(engine, monkeypatch, decision, expected):
    now = _seed_public_rejection(engine, monkeypatch)
    provider = Provider(engine, decision=decision, error=TimeoutError() if decision == "error"
        else None, audit_changes={"evidence_refs": [dict(source_id="official",
            url="https://nova.rs/vesti/notice/", quote=BODY)]})
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, now)
    assert runtime.audit_waiting_media(frozenset({1})) == expected
    state = ledger(engine)
    assert state["audit_attempts"] == 1
    assert state["attempts"] == 1 and state["fallback_attempts"] == 0
    assert state["next_action"] == {"confirmed": None, "retry": "retry_prepare",
                                     "deferred": "audit_rejection"}[expected]
    assert runtime.audit_waiting_media(frozenset({1})) is None
    assert [c["task"] for c in provider.calls] == ["audit_rejection"]


def test_completed_packet_rechecks_one_old_rejection_through_server(engine, tmp_path, monkeypatch):
    from relocant_media.ai.openai_responses import OpenAIResponsesProvider
    from relocant_media.ops import hosted_gpt_fallback, server_cycle

    now = _seed_public_rejection(engine, monkeypatch)
    monkeypatch.setattr(MaterialLifecycleRuntime, "_time", lambda self: now)
    provider = Provider(engine, audit_changes={"evidence_refs": [
        dict(source_id="official", url="https://nova.rs/vesti/notice/", quote=BODY)]})

    def packet(*args, **kwargs):
        kwargs["can_start"].__self__.calls = 17
        return {"status": "processed", "materials": [
            dict(raw_item_id=42, status="skipped", settled_for_queue=True,
                 call_offset=0, call_count=17)]}

    def request(self, method, path, *, payload=None):
        assert method == "POST" and self.calls == 17 and self.call_limit == 18
        self.calls += 1
        answer = provider.generate_json(task=payload["text"]["format"]["name"])
        return dict(status="completed", output=[dict(type="message", content=[
            dict(type="output_text", text=answer)])])

    monkeypatch.setattr(hosted_gpt_fallback, "run_hosted_fallback", packet)
    monkeypatch.setattr(OpenAIResponsesProvider, "_request", request)
    report = server_cycle._process_hosted_gpt(
        engine, 1, tmp_path, "test", owner_cooldown=lambda: 0, owner_retry_after_packet=True,
        audit_ids=frozenset({1}),
    )
    assert report["model_calls"] == 18 and report["reserve_audit_retry"] == 1
    assert ledger(engine)["next_action"] == "retry_prepare"
    assert json.loads((tmp_path / "ai-calls.jsonl").read_text("utf-8"))["task"] == "audit_rejection"


@pytest.mark.parametrize("case", ["early", "late", "changed", "reader", "risk", "missing",
                                  "post", "sent", "docs", "unregistered", "sensitive", "pause"])
def test_audit_waiting_media_requires_exact_unexpired_public_snapshot(engine, monkeypatch, case):
    now = _seed_public_rejection(engine, monkeypatch)
    with Session(engine) as session:
        run = session.get(EditorialRun, 1)
        if case == "early":
            now -= timedelta(hours=2)
        if case == "late":
            now += timedelta(minutes=51)
        if case == "changed":
            session.get(RawItem, 1).body += " Дополнение"
        if case == "reader":
            run.outcome = {**run.outcome, "_reader_submission_id": 99}
        if case == "risk":
            session.get(Source, "official").high_risk = True
        if case == "post":
            run.outcome = {**run.outcome, "_owner_review": {}}
        if case == "sent":
            run.delivery_status = "sent"
        if case == "docs":
            run.evidence = {"documents": run.evidence["documents"] * 2}
        if case == "unregistered":
            monkeypatch.setattr(lifecycle_runtime, "_registry", lambda: {})
        if case == "sensitive":
            run.outcome = {**run.outcome, "ranking": {**rank(), "category": "medicine"}}
        if case == "pause":
            assert core.defer_for_quota(session, 1, now=now, seconds=900, offer_fallback=False)
        session.commit()
    provider = Provider(engine)
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, now)
    assert runtime.audit_waiting_media(frozenset({3 if case == "missing" else 1})) is None
    assert not provider.calls and ledger(engine)["audit_attempts"] == 0


def test_paused_audit_preserves_attempt_and_never_offers_rejection_to_fallback(engine):
    rejected(engine)
    provider = Provider(engine)
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW,
        fallback_enabled=True, cooldown_remaining=lambda task: 60)
    result = runtime.process(1, lambda _: pytest.fail("Пропустить при паузе"))
    assert result["status"] == "quota_deferred" and not result["offer_fallback"]
    assert ledger(engine)["audit_attempts"] == 0 and not provider.calls
    runtime.now += timedelta(seconds=60)
    assert runtime.reconcile().rejection_audit_ids == (1,)


def _public_source(session):
    source = Source(id="media_nova", city="belgrade", name="Nova", url="https://nova.rs",
        source_type="news_media", ownership="media", trust=1, auto_publish=True,
        enabled=True, high_risk=False)
    session.add(source)
    session.flush()
    raw = session.get(RawItem, 1)
    raw.source_id, raw.url = source.id, "https://nova.rs/vesti/notice/"
    session.flush()
    return raw, source


@pytest.mark.parametrize("case", [
    "provider", "late_release", "two_errors", "confirmed", "changed", "spent",
    "deadline", "cooldown", "high_risk", "after_claim", "permanent", "budget",
])
def test_unused_reserve_returns_fresh_media_once(engine, case):
    with Session(engine) as session, session.begin():
        raw, source = _public_source(session)
        assert core.before_attempt(session, 1, now=NOW)
        core.after_error(session, 1, "GeminiWorkerError", now=NOW)
        at = NOW + core.RETRY_DELAY
        if case in ("two_errors", "cooldown", "permanent"):
            assert core.before_attempt(session, 1, now=at)
            delay = timedelta(minutes=45) if case == "cooldown" else None
            core.after_error(session, 1, "GeminiWorkerError", now=at, reviewed_delay=delay,
                             primary_5xx=case == "two_errors")
        else:
            assert core.adopt_fallback_request(session, 1, now=at)
            start = at + core.FALLBACK_WAIT - timedelta(seconds=1)
            assert core.before_attempt(session, 1, now=start, channel="fallback")
            core.release_fallback_attempt(session, 1, now=(
                start+timedelta(seconds=2) if case == "late_release" else start),
                cycle_budget=case == "budget")
        row = core._read_record(session, 1)
        deadline = row.details["deadline_at"]
        end = at + core.FALLBACK_WAIT + timedelta(seconds=2)
        if case == "confirmed":
            row.details = dict(row.details, rejection_justified=True)
        if case == "spent":
            row.details = dict(row.details, fallback_attempts=1)
        if case == "deadline":
            row.details = dict(row.details, deadline_at=(end+timedelta(minutes=1)).isoformat())
        if case == "changed":
            raw.body += " Druga vest."
        if case == "high_risk":
            source.high_risk = True
        state = core.lifecycle_state(session, 1, now=end)
        if case in {"confirmed", "changed", "spent", "deadline", "high_risk", "permanent"}:
            assert state["state"] == "blocked"
            return
        if case == "budget":
            assert state["reason"] == "processing_error"
            assert core.before_attempt(session, 1, now=end)
            return
        assert state["reason"] == "media_resumed_after_reserve"
        assert state["deadline_at"] == deadline and state["fallback_attempts"] == 0
        assert not core.can_offer_fallback(session, 1, now=end)
        assert not core.adopt_fallback_request(session, 1, now=end)
        assert not core.before_attempt(session, 1, now=end, channel="fallback")
        if case == "cooldown":
            assert not core.before_attempt(session, 1, now=end)
            end = at + timedelta(minutes=45)
        if case == "after_claim":
            source.high_risk = True
            assert not core.before_attempt(session, 1, now=end)
            return
        assert core.before_attempt(session, 1, now=end)
        assert not core.before_attempt(session, 1, now=end)
        core.after_error(session, 1, "GeminiWorkerError", now=end, primary_5xx=True)
        assert row.details["reason"] == "media_reserve_retry_exhausted"
        assert row.details["attempts"] == (3 if case in ("two_errors", "cooldown") else 2)


@pytest.mark.parametrize("case", ["reviewed", "changed", "audit", "wrong_hash"])
def test_media_refusal_after_unavailable_reserve(engine, case):
    from relocant_media.services.editorial import _snapshot_member

    with Session(engine) as session, session.begin():
        raw, source = _public_source(session)
        assert core.before_attempt(session, 1, now=NOW)
        session.add(EditorialRun(raw_item_id=1, created_at=NOW, delivery_status="pending",
            outcome=dict(status="skipped", reason="ranking_rejected", ranking=rank()),
            evidence={"documents": [_snapshot_member(raw, source)]}))
        session.flush()
        core.after_result(session, 1, now=NOW)
    runtime = MaterialLifecycleRuntime(engine, "belgrade", _media_provider(engine), NOW)
    if case == "audit":
        with Session(engine) as session, session.begin():
            assert core.before_attempt(session, 1, now=NOW, channel="rejection_audit")
            core.after_error(session, 1, "GeminiWorkerError", now=NOW,
                             channel="rejection_audit", fallback_on_audit_error=True)
    else:
        def fail(key):
            error = GeminiWorkerError("unavailable")
            error.phase = "http_error_5xx"
            error.transient_http = True
            raise error

        with pytest.raises(GeminiWorkerError):
            runtime.process(1, fail)
    assert ledger(engine)["state"] == "waiting_fallback"
    runtime.now = NOW + core.FALLBACK_WAIT
    with Session(engine) as session, session.begin():
        row = core._read_record(session, 1)
        if case == "changed":
            session.get(RawItem, 1).body = "Другой текст"
        if case == "wrong_hash":
            review = dict(row.details["rejection_review"], article_sha256="0"*64)
            row.details = dict(row.details, rejection_review=review,
                               rejection_review_history=[review])
        state = core.lifecycle_state(session, 1, now=runtime.now)
        if case in {"changed", "wrong_hash"}:
            assert state["state"] == "blocked"
            return
        assert state["next_action"] == ("audit_rejection" if case == "audit" else "retry_prepare")
        assert state["audit_attempts"] == 1 and not state["fallback_attempts"]
        if case == "reviewed":
            assert core.before_attempt(session, 1, now=runtime.now)
            return
    assert runtime._audit(1)
    with Session(engine) as session, session.begin():
        assert core.before_attempt(session, 1, now=runtime.now)
        assert core.archive_for_retry(session, 1, now=runtime.now)
    assert ledger(engine)["attempts"] == ledger(engine)["audit_attempts"] == 2


def _reserve_rejection(engine, *, change=None, after_error=False, grouped=False):
    from relocant_media.services.editorial import _snapshot_member

    with Session(engine) as session:
        raw, source = _public_source(session)
        if after_error:
            assert core.before_attempt(session, 1, now=NOW)
            core.after_error(session, 1, "GeminiWorkerError", now=NOW)
        else:
            assert core.lifecycle_state(session, 1, now=NOW)["next_action"] == "prepare"
            assert core.defer_for_quota(session, 1, now=NOW, seconds=900, offer_fallback=True)
        assert core.adopt_fallback_request(session, 1, now=NOW)
        assert core.before_attempt(session, 1, now=NOW, channel="fallback")
        record = core._read_record(session, 1)
        documents = [_snapshot_member(raw, source)]
        if grouped:
            other = Source(id="media_rts", city="belgrade", name="RTS", url="https://rts.rs",
                           source_type="news_media", ownership="media", trust=1, auto_publish=True,
                           enabled=True, high_risk=False)
            session.add(other)
            session.flush()
            second = RawItem(id=2, source_id=other.id, external_id="2", title=raw.title,
                             url="https://rts.rs/vesti/test/", body=raw.body,
                             published_at=raw.published_at, published_at_precision="instant",
                             ingested_at=NOW)
            session.add(second)
            session.flush()
            documents.append(_snapshot_member(second, other))
        run = EditorialRun(raw_item_id=1, created_at=NOW, delivery_status="pending",
            outcome=dict(status="skipped", reason="ranking_rejected", ranking=rank()),
            evidence={"documents": documents})
        if change:
            change(run, record)
        session.add(run)
        session.flush()
        state = core.after_result(session, 1, now=NOW)
        session.commit()
        return state


@pytest.mark.parametrize("case", ["transient", "delayed", "quota", "changed", "deadline",
                                  "prior_repair", "different_reason", "wrong_source",
                                  "wrong_url", "already_exact", "missing_selection",
                                  "refuted", "stale_audit"])
def test_one_technical_retry_for_exhausted_public_selection_only(engine, case):
    from sqlalchemy.orm import object_session
    from test_media_reader_value import PROFILE
    from test_selection_quality import brief

    from relocant_media.domain.dedup import event_key
    from relocant_media.services.editorial import _candidate, _document

    def empty(run, row):
        item = object_session(row).get(RawItem, 1)
        run.evidence = {**run.evidence, **_document(item).model_dump(mode="json"),
                        "city": "belgrade", "event_key": event_key(_candidate(item))}
        selection = brief(PROFILE, _document(item)).model_dump(mode="json")
        ref = selection["evidence_refs"][0]
        if case != "already_exact":
            ref["quote"] = "Rečenica koja nije doslovno prepisana."
        if case == "wrong_url":
            ref["url"] += "wrong/"
        run.outcome = dict(
            status="human_review", reason="selection_ungrounded_evidence",
            ranking={**rank(), "should_process": True,
                     "selection": None if case == "missing_selection" else selection},
        )

    if case in {"refuted", "stale_audit"}:
        _reserve_rejection(engine, after_error=True)
        provider = _media_provider(engine, decision="retry_processing")
        runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW)
        assert runtime._audit(1)
        with Session(engine) as session, session.begin():
            assert core.before_attempt(session, 1, now=NOW)
            assert core.archive_for_retry(session, 1, now=NOW)
            row = core._read_record(session, 1)
            if case == "stale_audit":
                row.details = {**row.details, "rejection_review_history": []}
            run = EditorialRun(raw_item_id=1, created_at=NOW, delivery_status="pending",
                               evidence=row.details["attempt_records"][0]["evidence"])
            empty(run, row)
            session.add(run)
            session.flush()
            state = core.after_result(session, 1, now=NOW)
            if case == "stale_audit":
                assert state["reason"] == "attempt_budget_exhausted"
                return
            assert state["reason"] == "reviewed_citation_retry"
            assert core.before_attempt(session, 1, now=NOW+core.RETRY_DELAY)
            final = core.after_result(session, 1, now=NOW+core.RETRY_DELAY)
            assert final["reason"] == "attempt_budget_exhausted"
            assert final["attempts"] == 3 and final["fallback_attempts"] == 1
        return
    state = _reserve_rejection(engine, after_error=True, change=empty)
    assert state["next_action"] == "repair"
    when = NOW + core.RETRY_DELAY
    with Session(engine) as session, session.begin():
        assert core.before_attempt(session, 1, now=when)
        run = session.get(EditorialRun, 1)
        row = core._read_record(session, 1)
        if case == "changed":
            run.evidence = {**run.evidence, "body": "другая версия"}
        if case == "prior_repair":
            run.outcome = {**run.outcome, "_autonomous_assessment": True}
        if case == "wrong_source":
            run.evidence = {**run.evidence, "documents": []}
        if case == "different_reason":
            run.outcome = {**run.outcome, "reason": "selection_brief_missing"}
        if case == "deadline":
            end = (when + timedelta(minutes=8)).isoformat()
            row.details = {**row.details, "deadline_at": end, "next_attempt_at": end}
    error = GeminiWorkerError("unavailable")
    error.phase = "http_error_429" if case == "quota" else "http_error_5xx"
    error.server_delay = case == "delayed"
    error.transient_http = not error.server_delay
    runtime = MaterialLifecycleRuntime(engine, "belgrade", Provider(engine), when)
    result = runtime._error(1, error, channel="primary")
    if case != "transient":
        assert result["reason"] == "attempt_budget_exhausted"
        return
    assert result["reason"] == "selection_retry_after_5xx"
    later = when + core.RETRY_DELAY
    with Session(engine) as session, session.begin():
        assert not core.before_attempt(session, 1, now=when)
        assert not core.before_attempt(session, 1, now=later, channel="fallback")
        assert core.before_attempt(session, 1, now=later)
    runtime.now = later
    assert runtime._error(1, error, channel="primary")["reason"] == "attempt_budget_exhausted"
    assert ledger(engine)["attempts"] == 3
    assert ledger(engine)["fallback_attempts"] == 1


def _media_provider(engine, **kwargs):
    return Provider(engine, audit_changes=dict(
        reader_case="Местный читатель узнает о возможных задержках рейсов.",
        copied_post_id=None, copied_fact=None,
        evidence_refs=[dict(source_id="media_nova", url="https://nova.rs/vesti/notice/",
                            quote=BODY)]), **kwargs)


@pytest.mark.parametrize("case", [
    "transient", "server_delay", "long_delay", "deadline", "source", "audit",
    "second_failure", "permanent", "after_schedule", "prior_verdict", "quota", "beyond",
])
def test_one_empty_attempt_after_refuted_first_gpt_rejection(engine, case):
    first = _reserve_rejection(engine, after_error=True)
    runtime = MaterialLifecycleRuntime(engine, "belgrade",
                                       _media_provider(engine, decision="retry_processing"), NOW)
    error = GeminiWorkerError("unavailable")
    error.phase = "http_error_403" if case == "permanent" else "http_error_5xx"
    if case in {"quota", "beyond"}:
        error.phase = "http_error_429"
        error.quota = {"retry_seconds": 600 if case == "quota" else 86400}
    error.server_delay = case in {"server_delay", "long_delay"}
    error.delay_within_30m = case == "server_delay"

    def fail(key):
        with Session(engine) as session, session.begin():
            assert session.get(EditorialRun, key) is None
            row = core._read_record(session, key)
            if case == "audit":
                row.details = {**row.details, "rejection_review_history": []}
            if case == "deadline":
                end = (NOW + timedelta(minutes=6)).isoformat()
                row.details = {**row.details, "deadline_at": end, "next_attempt_at": end}
            if case == "source":
                session.get(RawItem, key).body = "Другой текст"
            if case == "prior_verdict":
                row.details = {**row.details, "rejection_justified": True}
        raise error

    with pytest.raises(GeminiWorkerError):
        runtime.process(1, fail)
    state = ledger(engine)
    if case not in {"transient", "second_failure", "server_delay", "after_schedule", "quota"}:
        assert state["state"] == "blocked"
        return
    assert state["reason"] == "interrupted_reviewed_retry"
    assert state["deadline_at"] == first["deadline_at"]
    assert state["attempts"] == 2 and state["fallback_attempts"] == 1
    assert len(state["attempt_records"]) == 1 and state["rejection_audits"] == 1
    delay = {"server_delay": timedelta(minutes=30), "quota": timedelta(minutes=10)}.get(
        case, core.RETRY_DELAY)
    with Session(engine) as session, session.begin():
        assert not core.before_attempt(session, 1, now=NOW+delay-timedelta(seconds=1))
        assert not core.before_attempt(session, 1, now=NOW+delay, channel="fallback")
        if case == "after_schedule":
            row = core._read_record(session, 1)
            row.details = {**row.details, "attempt_records": []}
            assert not core.before_attempt(session, 1, now=NOW+delay)
            return
    runtime.now = NOW+delay
    if case == "second_failure":
        with pytest.raises(GeminiWorkerError):
            runtime.process(1, fail)
        assert ledger(engine)["reason"] == "attempt_budget_exhausted"
    else:
        def finish(key):
            rejected(engine)
            return {"raw_item_id": key}
        runtime.process(1, finish)
    assert ledger(engine)["attempts"] == 3
    assert runtime.reconcile().fallback_ids == ()


@pytest.mark.parametrize("case", [
    "extra", "remaining", "confirmed", "wrong_article", "same_context", "late", "changed",
    "pending_draft", "deferred", "changed_before_claim", "error", "late_claim",
])
def test_two_refuted_refusals_share_one_final_preparation(engine, case):
    _reserve_rejection(engine, after_error=case != "remaining")
    provider = _media_provider(engine, decision="retry_processing")
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW)

    def reject(key):
        with Session(engine) as session, session.begin():
            archive = ledger(engine)["attempt_records"]
            assert session.get(EditorialRun, key) is None
            session.add(EditorialRun(raw_item_id=key, created_at=NOW, delivery_status="pending",
                outcome=dict(status="skipped", reason="ranking_rejected", ranking=rank()),
                evidence=archive[0]["evidence"]))
        return {"raw_item_id": key}

    assert runtime.process(1, reject)["lifecycle"]["next_action"] == "audit_rejection"
    runtime.now = NOW + timedelta(minutes=1)
    if case == "confirmed":
        provider.decision = "confirm_rejection"
    with Session(engine) as session, session.begin():
        row = core._read_record(session, 1)
        if case == "late":
            row.details = {**row.details, "deadline_at": (
                runtime.now + core.RESERVE_MIN_REMAINING - timedelta(seconds=1)).isoformat()}
        if case == "changed":
            entry = row.details["attempt_records"][0]
            entry["evidence"]["documents"][0]["body"] = "Изменённый текст"
            row.details = {**row.details, "changed_for_test": True}
        if case == "pending_draft":
            session.get(EditorialRun, 1).staging_message_id = 123
    if case == "wrong_article":
        with Session(engine) as session, session.begin():
            row = core._read_record(session, 1)
            earlier = dict(row.details["rejection_review"], article_sha256="0"*64)
            row.details = {**row.details, "rejection_review_history": [earlier]}
    deferred = case in {"deferred", "changed_before_claim", "same_context", "error", "late_claim"}
    deadline = ledger(engine)["deadline_at"]
    state = runtime.process(1, reject, retry_refuted=not deferred)["lifecycle"]
    assert state["deadline_at"] == deadline
    if case == "pending_draft":
        assert state["state"] == "blocked" and state["audit_attempts"] == 1
        assert "repeated_review_retry_at" not in state
        return
    assert state["audit_attempts"] == state["rejection_audits"] == 2
    assert state["fallback_attempts"] == 1
    if case in {"confirmed", "changed", "wrong_article", "late"}:
        assert state["state"] == "blocked"
        assert "repeated_review_retry_at" not in state
        if case == "confirmed":
            assert state["reason"] == "rejection_confirmed"
        return
    if deferred:
        assert state["reason"] == "repeated_review_retry"
        assert runtime.reconcile().due_ids == (1,)
        if case == "late_claim":
            with Session(engine) as session, session.begin():
                when = datetime.fromisoformat(deadline) - timedelta(minutes=1)
                assert not core.before_attempt(session, 1, now=when)
            assert ledger(engine)["reason"] == "review_retry_insufficient_time"
            return
        if case in {"changed_before_claim", "same_context"}:
            with Session(engine) as session, session.begin():
                row = core._read_record(session, 1)
                if case == "same_context":
                    row.details = {**row.details, "rejection_review_history": [
                        row.details["rejection_review"]]*2}
                else:
                    run = session.get(EditorialRun, 1)
                    run.evidence = {"documents": []}
                assert not core.before_attempt(session, 1, now=runtime.now)
            assert ledger(engine)["state"] == "blocked"
            return
        if case == "error":
            def fail(key):
                raise TimeoutError

            with pytest.raises(TimeoutError):
                runtime.process(1, fail)
            assert ledger(engine)["state"] == "blocked"
            return
        state = runtime.process(1, reject)["lifecycle"]
    assert state["attempts"] == (2 if case == "remaining" else 3)
    assert len(state["attempt_records"]) == 2
    assert state["state"] == "blocked"
    assert len(provider.calls) == 2
    assert runtime.reconcile().fallback_ids == ()


@pytest.mark.parametrize("after_error", [False, True])
@pytest.mark.parametrize("confirm", [False, True])
def test_first_reserve_refusal_gets_independent_review_without_another_gpt(
    engine, after_error, confirm,
):
    first = _reserve_rejection(engine, after_error=after_error)
    assert first["next_action"] == "audit_rejection" and first["audit_attempts"] == 0
    assert first["first_reserve_rejection_at"] == NOW.isoformat()
    provider = _media_provider(engine, decision="confirm_rejection" if confirm
                               else "retry_processing")
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW)
    assert runtime.reconcile().rejection_audit_ids == (1,)
    with Session(engine) as session:
        assert not core.before_attempt(session, 1, now=NOW, channel="fallback")
        assert session.get(EditorialRun, 1).outcome["reason"] == "ranking_rejected"

    def delegate(key):
        assert not confirm
        with Session(engine) as session:
            assert session.get(EditorialRun, key) is None
            assert ledger(engine)["attempt_records"][0]["outcome"]["ranking"] == rank()
        rejected(engine)
        return dict(raw_item_id=key, status="skipped", reason="new_full_pipeline_rejection")

    state = runtime.process(1, delegate)["lifecycle"]
    assert [c["task"] for c in provider.calls] == ["audit_rejection"]
    assert state["fallback_attempts"] == state["audit_attempts"] == 1
    assert state["deadline_at"] == first["deadline_at"]
    assert state["attempts"] == first["attempts"] + int(not confirm)
    if confirm:
        assert state["reason"] == "rejection_confirmed" and state["state"] == "blocked"
    else:
        assert state["next_action"] == "audit_rejection"
    assert runtime.reconcile().fallback_ids == ()


@pytest.mark.parametrize("change", [
    lambda run, record: run.outcome.update(reason="draft_repeats_recent_story:17"),
    lambda run, record: run.outcome.update(reason="gpt_ranking_rejected"),
    lambda run, record: run.outcome.update(claims={"claims": []}),
    lambda run, record: run.outcome.update(ranking={}),
    lambda run, record: run.evidence["documents"][0].update(body="Другой текст"),
    lambda run, record: setattr(run, "staging_message_id", 90),
    lambda run, record: setattr(record, "details", dict(record.details, attempts=2)),
    lambda run, record: setattr(record, "details", dict(record.details, audit_attempts=1)),
    lambda run, record: setattr(record, "details", dict(record.details, attempt_records=[{}])),
])
def test_reserve_does_not_reopen_other_decisions_or_spent_budgets(engine, change):
    state = _reserve_rejection(engine, change=change)
    assert state["state"] == "blocked" and state["next_action"] is None
    assert "first_reserve_rejection_at" not in state


@pytest.mark.parametrize("change", [None, "body", "policy"])
def test_reserve_review_checks_both_sources_as_one_story(engine, change):
    assert _reserve_rejection(engine, grouped=True)["next_action"] == "audit_rejection"
    with Session(engine) as session:
        if change == "body":
            session.get(RawItem, 2).body = "Изменившиеся сведения"
        if change == "policy":
            session.get(Source, "media_rts").high_risk = True
        session.commit()
    provider = _media_provider(engine)
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW)
    runtime.process(1, lambda _: pytest.fail("Нужен отдельный полный разбор"), retry_refuted=False)
    if change:
        assert not provider.calls and ledger(engine)["reason"] == "rejection_audit_error"
    else:
        assert len(provider.calls) == 1
        data = json.loads(provider.calls[0]["prompt"])
        assert len(data["documents"]) == 2 and data["previous_ranking"] == {"category": "transport"}
        assert ledger(engine)["next_action"] == "retry_prepare"
        assert not ledger(engine)["rejection_review"].get("article_sha256")


def test_reserve_review_survives_quota_and_one_technical_failure(engine):
    first = _reserve_rejection(engine, after_error=True)
    provider = _media_provider(engine, error=GeminiWorkerError("Сбой"))
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW,
                                       fallback_enabled=True, cooldown_remaining=lambda _: 60)
    def forbidden(_):
        pytest.fail("Повторный разбор пока не разрешён")

    paused = runtime.process(1, forbidden)
    assert paused["status"] == "quota_deferred" and not paused["offer_fallback"]
    assert ledger(engine)["audit_attempts"] == 0 and not provider.calls
    runtime.now = NOW + timedelta(minutes=1)
    runtime.cooldown_remaining = None
    failed = runtime.process(1, forbidden)
    assert failed["reason"] == "rejection_audit_error"
    runtime.now += core.RETRY_DELAY
    provider.error = None
    retry = runtime.process(1, forbidden, retry_refuted=False)
    assert retry["reason"] == "rejection_not_justified"
    assert retry["lifecycle"]["next_action"] == "retry_prepare"
    assert retry["lifecycle"]["fallback_attempts"] == 1
    assert retry["lifecycle"]["deadline_at"] == first["deadline_at"]
    assert not runtime.reconcile().fallback_ids


def test_reserve_review_cannot_reclaim_stale_evidence(engine):
    _reserve_rejection(engine)
    with Session(engine) as session:
        session.get(RawItem, 1).body = "Источник изменился"
        session.commit()
    provider = _media_provider(engine)
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW)
    assert runtime.reconcile().rejection_audit_ids == ()
    assert ledger(engine)["reason"] == "source_or_evidence_changed"
    assert not provider.calls


def test_refuted_rejection_archives_then_delegates_full_pipeline(engine):
    rejected(engine)
    provider = Provider(engine)
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW)
    called = []

    def delegate(raw_id):
        called.append(raw_id)
        with Session(engine) as session:
            assert session.get(EditorialRun, raw_id) is None
            record = session.scalar(select(SchedulerRun))
            assert record.details["state"] == "processing"
            assert record.details["attempts"] == 1
            assert record.details["attempt_records"][0]["outcome"]["ranking"] == rank()
            assert record.details["rejection_review"]["decision"] == "retry_processing"
        # Настоящий delegate должен заново выполнить claims/facts/draft и оба review.
        rejected(engine)
        return dict(raw_item_id=raw_id, status="skipped", reason="new_full_pipeline_rejection")

    assert runtime.reconcile().rejection_audit_ids == (1,)
    result = runtime.process(1, delegate)
    assert called == [1] and len(provider.calls) == 1
    assert result["lifecycle"]["next_action"] == "audit_rejection"
    final = runtime.process(1, delegate)
    assert final["lifecycle"]["next_action"] == "fallback"
    assert called == [1] and len(provider.calls) == 2
    state = ledger(engine)
    assert state["audit_attempts"] == state["rejection_audits"] == 2
    assert len(state["rejection_review_history"]) == 2
    assert all(review["decision"] == "retry_processing"
               for review in state["rejection_review_history"])


def test_confirmed_rejection_never_calls_delegate(engine):
    rejected(engine)
    provider = Provider(engine, decision="confirm_rejection")
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW)
    result = runtime.process(1, lambda _: pytest.fail("Отказ не разрешает публикацию"))
    assert result["status"] == "blocked"
    assert ledger(engine)["rejection_review"]["decision"] == "confirm_rejection"
    with Session(engine) as session:
        assert session.get(EditorialRun, 1) is not None


@pytest.mark.parametrize(("enabled", "ownership", "registered", "error_type", "handoff"), [
    (True, "official", True, GeminiWorkerError, True),
    (True, "media", True, GeminiWorkerError, True),
    (False, "official", True, GeminiWorkerError, False),
    (True, "reader", True, GeminiWorkerError, False),
    (True, "official", False, GeminiWorkerError, False),
    (True, "official", True, ValueError, False),
])
def test_first_technical_audit_failure_uses_existing_gpt_window(
    engine, monkeypatch, enabled, ownership, registered, error_type, handoff,
):
    from relocant_media.ops.primary_cycle import _scheduled_audit_retry

    profile = _registry()["city_beograd_news"].model_copy(update={
        "id": "official", "ownership": "media" if ownership == "media" else "official",
    })
    sources = {"official": profile} if registered else {}
    monkeypatch.setattr(lifecycle_runtime, "_registry", lambda: sources)
    with Session(engine) as session:
        source = session.get(Source, "official")
        source.ownership = ownership
        source.url = str(profile.url)
        source.source_type = profile.source_type
        session.get(RawItem, 1).url = "https://www.beograd.rs/lat/beoinfo-vesti/a116900/notice.html"
        session.commit()
    rejected(engine)
    provider = Provider(engine, error=error_type("test"))
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW, fallback_enabled=enabled)
    assert runtime.reconcile().rejection_audit_ids == (1,)
    original = ledger(engine)
    result = runtime.process(1, lambda _: pytest.fail("Ошибка аудита не разрешает публикацию"))
    state = result["lifecycle"]
    assert state["deadline_at"] == original["deadline_at"]
    assert state["audit_attempts"] == 1 and state["fallback_attempts"] == 0
    assert [call["task"] for call in provider.calls] == ["audit_rejection"]
    assert state["rejection_review_history"][-1]["error_type"] == error_type.__name__
    assert _scheduled_audit_retry(1, result) == (not handoff and error_type is GeminiWorkerError)
    if handoff:
        assert state["reason"] == "rejection_audit_model_unavailable"
        assert state["rejection_justified"] is None and state["unconfirmed_rejection_fallback"]
        assert runtime.reconcile().fallback_ids == (1,)
        with Session(engine) as session:
            assert core.can_retry_snapshot(session, 1, now=NOW)
    else:
        assert state["next_action"] == "audit_rejection"
        assert runtime.reconcile().fallback_ids == ()
    with Session(engine) as session:
        assert session.get(EditorialRun, 1).outcome["status"] == "skipped"
        assert session.scalar(select(Post)) is None


def test_bounded_drain_can_stop_between_audit_and_full_retry(engine):
    rejected(engine)
    provider = Provider(engine)
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW)
    result = runtime.process(1, lambda _: pytest.fail("Повтор — отдельная попытка"),
                             retry_refuted=False)
    assert result["lifecycle"]["next_action"] == "retry_prepare"
    state = ledger(engine)
    assert state["audit_attempts"] == 1 and state["attempts"] == 0
    assert len(provider.calls) == 1
    with Session(engine) as session:
        assert session.get(EditorialRun, 1) is not None


def unsupported_policy_provider(engine):
    return Provider(engine, decision="confirm_rejection", audit_changes={
        "rubric_id": "city_life", "criterion": "missing_required_details",
        "missing_required_details": ["price"],
    })


def test_inapplicable_confirm_uses_existing_full_retry_without_new_budget_or_ready(engine):
    rejected(engine, ranking=rank() | {"category": "sport"})
    provider = unsupported_policy_provider(engine)
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW)
    runtime.reconcile()
    original = ledger(engine)
    result = runtime.process(1, lambda _: pytest.fail("Повтор требует отдельного запуска"),
                             retry_refuted=False)
    state = ledger(engine)
    assert result["lifecycle"]["next_action"] == "retry_prepare"
    assert state["attempts"] == 0 and state["audit_attempts"] == 1
    assert state["rejection_justified"] is False
    review = state["rejection_review"]
    assert review["decision"] == "retry_processing" and review["basis"] == "unsupported_rejection"
    assert review["policy_issues"] == ["detail_not_required_by_rubric"]
    assert review["original_assessment"]["decision"] == "confirm_rejection"
    assert review["policy_version"] == "rejection-review-v2"
    assert all(state[key] == original[key] for key in
               ("first_seen_at", "deadline_at", "fingerprints", "fallback_attempts"))
    called = []

    def full_pipeline(raw_id):
        called.append(raw_id)
        with Session(engine) as session:
            assert session.get(EditorialRun, raw_id) is None
            assert session.scalar(select(SchedulerRun)).details["attempts"] == 1
        # Модельный аудит не заменяет повторные claims/facts/draft и оба ревью.
        rejected(engine, ranking=rank() | {"category": "sport"})
        return {"status": "skipped", "raw_item_id": raw_id}

    final = runtime.process(1, full_pipeline)
    assert called == [1] and len(provider.calls) == 1
    assert final["lifecycle"]["next_action"] == "audit_rejection"
    state = ledger(engine)
    assert state["attempts"] == 1 and state["audit_attempts"] == 1
    assert all(state[key] == original[key] for key in
               ("first_seen_at", "deadline_at", "fingerprints", "fallback_attempts"))
    with Session(engine) as session:
        assert session.scalar(select(Post)) is None
        assert session.get(EditorialRun, 1).outcome["ranking"]["category"] == "sport"


def test_retry_reads_only_latest_matching_review_without_reopening_history(engine):
    from relocant_media.services.material_lifecycle_runtime import retry_review

    runtime = MaterialLifecycleRuntime(engine, "belgrade", Provider(engine), NOW)
    runtime.reconcile()
    with Session(engine) as session:
        record = session.scalar(select(SchedulerRun))
        review = dict(raw_item_id=1, decision="retry_processing", basis="unsupported_rejection",
            rubric_id="city_life", criterion="unsupported_rejection", missing_required_details=[],
            reason="Найден новый местный сюжет.", context_sha256="a" * 64, profile_sha256="b" * 64,
            reviewed_at=NOW.isoformat(), evidence_refs=[
                dict(source_id="media_nova", url="https://nova.rs/sport/", quote="Новая выставка")])
        core.record_rejection_review(session, 1, review, now=NOW)
        assert retry_review(session, "belgrade", 1).raw_item_id == 1
        record.details = {**record.details, "rejection_review_history": [
            review, {"decision": "audit_error"}]}
        assert retry_review(session, "belgrade", 1) is None
        core.record_rejection_review(session, 1, dict(review, raw_item_id=2), now=NOW)
        assert retry_review(session, "belgrade", 1) is None


def test_legacy_v1_saved_retry_still_invalidates_rank_cache_without_migration(engine):
    runtime = MaterialLifecycleRuntime(engine, "belgrade", Provider(engine), NOW)
    runtime.reconcile()
    legacy = {"policy_version": "rejection-review-v1", "decision": "retry_processing",
              "basis": "unsupported_rejection", "context_sha256": "a" * 64,
              "reason": "Сохранённое прежнее решение требует полного повтора."}
    with Session(engine) as session:
        record = session.scalar(select(SchedulerRun))
        record.details = {**record.details, "rejection_review": legacy}
        session.commit()
    runtime.provider_for(1).generate_json(task="rank", system_instruction="Политика.",
        prompt="Исходный источник.", response_schema=RankingResult.model_json_schema())
    assert "rejection_review_context_sha256=" + "a" * 64 in (
        runtime.provider.calls[0]["system_instruction"])
    assert ledger(engine)["rejection_review"] == legacy


@pytest.mark.parametrize("protection", ["owner_closed", "sent", "sending", "uncertain", "staging"])
def test_inapplicable_confirm_cannot_reopen_closed_or_delivered_material(engine, protection):
    rejected(engine, ranking=rank() | {"category": "sport"})
    provider = unsupported_policy_provider(engine)
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW)
    runtime.reconcile()
    with Session(engine) as session:
        if protection == "owner_closed":
            core.close_by_owner(session, 1, now=NOW)
        else:
            post = Post(city="belgrade", category="sport", status="ready", title="Источник",
                        body=BODY, confidence=1,
                        telegram_message_id=123 if protection == "sent" else None)
            session.add(post)
            session.flush()
            run = session.get(EditorialRun, 1)
            run.post_id = post.id
            run.delivery_status = "pending" if protection == "staging" else protection
            if protection == "staging":
                run.staging_message_id = 456
        session.commit()
    result = runtime.process(1, lambda _: pytest.fail("Защищённый материал не переоткрывается"))
    assert result["status"] in {"blocked", "published"} and provider.calls == []
    assert ledger(engine)["attempts"] == 0 and ledger(engine)["audit_attempts"] == 0
    with Session(engine) as session:
        run = session.get(EditorialRun, 1)
        assert run is not None
        if protection == "owner_closed":
            assert ledger(engine)["reason"] == "owner_closed_backlog"
        elif protection == "staging":
            assert run.staging_message_id == 456
        else:
            assert run.delivery_status == protection
            if protection == "sent":
                assert session.get(Post, run.post_id).telegram_message_id == 123


def test_refuted_rejection_cannot_remove_reviewed_or_private_package(engine):
    rejected(engine, _package={"must_preserve":"Проверенный пакет"})
    provider = Provider(engine)
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW)
    result = runtime.process(1, lambda _: pytest.fail("Нельзя обходить защиту архивирования"))
    assert result["status"] == "blocked" and provider.calls == []
    assert ledger(engine)["reason"] == "invalid_reviewed_package"
    with Session(engine) as session:
        run = session.get(EditorialRun, 1)
        assert run.outcome["_package"] == {"must_preserve":"Проверенный пакет"}
    assert ledger(engine).get("attempt_records", []) == []


def test_changed_stored_evidence_uses_bounded_error_without_model(engine):
    rejected(engine)
    with Session(engine) as session:
        run = session.get(EditorialRun, 1)
        snapshots = run.evidence["documents"]
        run.evidence = {**run.evidence,
                        "documents":[{**snapshots[0], "body":"Подменённое доказательство"}]}
        session.commit()
    provider = Provider(engine)
    result = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW).process(
        1, lambda _: pytest.fail("Подмена доказательства не разрешает повтор"))
    assert provider.calls == []
    assert result["lifecycle"]["next_action"] == "audit_rejection"
    assert result["lifecycle"]["audit_attempts"] == 1


@pytest.mark.parametrize("error_type", [TimeoutError, GeminiWorkerError])
def test_audit_failure_is_bounded_retry_without_confirming_rejection(engine, error_type):
    from relocant_media.ops.primary_cycle import _exhausted_audit_fallback

    rejected(engine)
    provider = Provider(engine, error=error_type("секретная причина"))
    runtime = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW)
    first = runtime.process(1, lambda _: pytest.fail("Ошибка не даёт разрешение"))
    assert first["lifecycle"]["next_action"] == "audit_rejection"
    assert first["lifecycle"]["audit_attempts"] == 1
    assert "rejection_review" not in ledger(engine)
    assert "секретная" not in json.dumps(ledger(engine), ensure_ascii=False)
    runtime.process(1, lambda _: pytest.fail("Повтор до срока запрещён"))
    assert len(provider.calls) == 1
    runtime.now = NOW + timedelta(minutes=6)
    final = runtime.process(1, lambda _: pytest.fail("Ошибка не даёт разрешение"))
    assert final["status"] == "waiting_fallback" and len(provider.calls) == 2
    state = ledger(engine)
    assert state["rejection_justified"] is None and state["fallback_attempts"] == 0
    assert state["audit_attempts"] == 2
    assert not _exhausted_audit_fallback(1, first)
    assert _exhausted_audit_fallback(1, final) == (error_type is GeminiWorkerError)
    assert not _exhausted_audit_fallback(2, final)
    for change in ({"audit_attempts": 1}, {"fallback_attempts": 1}, {"next_action": "repair"},
                   {"unconfirmed_rejection_fallback": False}, {"rejection_justified": True},
                   {"updated_at": NOW.isoformat()}, {"rejection_review_history": []}):
        assert not _exhausted_audit_fallback(1, {**final, "lifecycle": {**state, **change}})


@pytest.mark.parametrize("change", ["expired", "risk", "source_changed"])
def test_deterministic_guards_precede_model(engine, change):
    rejected(engine)
    if change == "source_changed":
        MaterialLifecycleRuntime(engine, "belgrade", Provider(engine), NOW).reconcile()
    with Session(engine) as session:
        if change == "expired":
            session.get(RawItem, 1).published_at = NOW-timedelta(days=15)
        elif change == "risk":
            session.get(Source, "official").high_risk = True
        else:
            session.get(RawItem, 1).body = "Изменённое доказательство после создания ledger."
        session.commit()
    provider = Provider(engine)
    result = MaterialLifecycleRuntime(engine, "belgrade", provider, NOW).process(
        1, lambda _: pytest.fail("Детерминированная блокировка обязательна"))
    assert result["status"] == "blocked" and provider.calls == []


def test_initial_items_still_use_selector_and_failed_attempt_has_due_retry(engine):
    runtime = MaterialLifecycleRuntime(engine, "belgrade", Provider(engine), NOW)
    sweep = runtime.reconcile()
    assert sweep.due_ids == () and 1 not in sweep.excluded_ids
    original_error = TimeoutError("сбой")
    with pytest.raises(TimeoutError) as raised:
        runtime.process(1, lambda _: (_ for _ in ()).throw(original_error))
    assert raised.value is original_error
    assert ledger(engine)["attempts"] == 1
    assert ledger(engine)["next_action"] == "retry_prepare"
    assert runtime.reconcile().excluded_ids == frozenset({1})
    runtime.now = NOW+timedelta(minutes=6)
    assert runtime.reconcile().due_ids == (1,)


def test_refuted_rank_uses_distinct_cache_key_but_other_tasks_are_unchanged(engine, tmp_path):
    rejected(engine)
    underlying = Provider(engine)
    cached = PublicPreparationCache(underlying, tmp_path / "cache", model_id="fixture",
                                    public_news_only=True, now=lambda: NOW)
    runtime = MaterialLifecycleRuntime(engine, "belgrade", cached, NOW)
    args = dict(task="rank", system_instruction="Политика отбора.", prompt="Исходные документы.",
                response_schema=RankingResult.model_json_schema())
    cached.generate_json(**args)
    cached.generate_json(**args)
    assert len(underlying.calls) == 1
    runtime.process(1, lambda raw_id: {"raw_item_id":raw_id, "status":"test_only"})
    wrapper = runtime.provider_for(1)
    wrapper.generate_json(**args)
    wrapper.generate_json(**args)
    assert len(underlying.calls) == 3  # Первый rank, аудит, новый rank.
    assert "rejection_review_context_sha256" in underlying.calls[-1]["system_instruction"]
    assert ledger(engine)["rejection_review"]["decision"] == "retry_processing"


def test_uncertain_delivery_is_blocked_without_mutating_receipt(engine):
    rejected(engine)
    with Session(engine) as session:
        post = Post(city="belgrade", category="transport", status="ready",
                    title="Предупреждение", body=BODY, confidence=1)
        session.add(post)
        session.flush()
        run = session.get(EditorialRun, 1)
        run.post_id, run.delivery_status = post.id, "uncertain"
        session.commit()
    runtime = MaterialLifecycleRuntime(engine, "belgrade", Provider(engine), NOW)
    result = runtime.delivery_failed(1, TimeoutError("результат не известен"))
    assert result["status"] == "blocked"
    with Session(engine) as session:
        assert session.get(EditorialRun, 1).delivery_status == "uncertain"


def test_possible_repair_still_requires_exact_evidence_before_attempt(engine):
    rejected(engine, status="human_review", reason="selection_ungrounded_evidence")
    runtime = MaterialLifecycleRuntime(engine, "belgrade", Provider(engine), NOW)
    runtime.reconcile()
    runtime.now = NOW + core.RETRY_DELAY
    assert runtime.reconcile().due_ids == (1,)
    # The fixture has no event key. A recognized reason alone must never authorize a retry.
    result = runtime.process(1, lambda _: pytest.fail("Missing evidence"))
    assert result["reason"] == "unsupported_repair"
    assert ledger(engine)["attempts"] == 0
    assert not ledger(engine).get("closed_before_selection")


@pytest.mark.parametrize("sweep_first", [False, True])
def test_existing_post_without_supported_repair_blocks_without_fictitious_attempt(
    engine, sweep_first,
):
    rejected(engine, status="human_review", reason="facts_review_failed")
    with Session(engine) as session:
        post = Post(city="belgrade", category="transport", status="human_review",
                    title="Предупреждение", body=BODY, confidence=0.5)
        session.add(post)
        session.flush()
        session.get(EditorialRun, 1).post_id = post.id
        session.commit()
    runtime = MaterialLifecycleRuntime(engine, "belgrade", Provider(engine), NOW)
    runtime.reconcile()
    runtime.now = NOW + timedelta(minutes=6)
    if sweep_first:
        sweep = runtime.reconcile()
        assert sweep.due_ids == () and sweep.excluded_ids == {1} and sweep.blocked_ids == (1,)
    result = runtime.process(1, lambda _: pytest.fail("Подготовка вернёт старый run без ремонта"))
    assert result["status"] == "blocked"
    assert result["reason"] == "unsupported_repair"
    assert ledger(engine)["attempts"] == 0
    with Session(engine) as session:
        run = session.get(EditorialRun, 1)
        post = session.get(Post, run.post_id)
        assert (post.title, post.body) == ("Предупреждение", BODY)


@pytest.mark.parametrize("fails", [False, True])
def test_source_replacement_inherits_budget_and_error_targets_actual_material(engine, fails):
    runtime = MaterialLifecycleRuntime(engine, "belgrade", Provider(engine), NOW)
    runtime.reconcile()
    original_deadline = ledger(engine)["deadline_at"]
    original_error = TimeoutError("Сбой проверки нового первоисточника")

    def delegate(_):
        with Session(engine) as session:
            session.add(RawItem(id=2, source_id="official", external_id="2",
                url="https://example.test/primary/", title="Исходное предупреждение", body=BODY,
                published_at=NOW-timedelta(hours=1), published_at_precision="instant",
                ingested_at=NOW))
            session.flush()
            session.add(EditorialRun(raw_item_id=1, delivery_status="pending", created_at=NOW,
                evidence={}, outcome={"status":"skipped", "reason":SOURCE_REPLACED_REASON,
                                      "replacement_raw_item_id":2}))
            if not fails:
                session.add(EditorialRun(raw_item_id=2, delivery_status="pending", created_at=NOW,
                    evidence={}, outcome={"status":"skipped", "reason":"not_selected",
                                          "ranking":rank()}))
            session.commit()
        if fails:
            raise original_error
        return {"raw_item_id":2, "status":"skipped", "replaced_unavailable_raw_item_id":1}

    if fails:
        with pytest.raises(TimeoutError) as raised:
            runtime.process(1, delegate)
        assert raised.value is original_error
    else:
        runtime.process(1, delegate)
    with Session(engine) as session:
        state = core.lifecycle_state(session, 2, now=NOW)
        assert state["attempts"] == 1 and state["deadline_at"] == original_deadline
        assert state["replacement_raw_item_id"] == 2
        assert state["next_action"] == ("retry_prepare" if fails else "audit_rejection")
        if fails:
            assert state["last_error_type"] == "TimeoutError"
        original = session.get(EditorialRun, 1)
        assert original.outcome["reason"] == SOURCE_REPLACED_REASON
        assert original.delivery_status == "pending"
