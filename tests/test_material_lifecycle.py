import copy
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from facts_check_helpers import reviewed_package_for
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session
from test_bgsaobracaj_notices import ARTICLE, PUBLISHED, SCHEDULE
from test_editorial_package import bind_context

from relocant_media.ai.package import canonical_json
from relocant_media.collectors.beograd_article import parse_beograd_article
from relocant_media.collectors.bgsaobracaj_notices import SOURCE_ID
from relocant_media.domain.audience import local_utility_notice, official_water_notice
from relocant_media.domain.policy import SOURCE_REPLACED_REASON
from relocant_media.ingestion.persistence import capture_collected_batch, sync_source
from relocant_media.ops.candidates_cli import select_candidates
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services.material_lifecycle import (
    MATERIAL_TTL,
    RETRY_DELAY,
    TASK_TYPE,
    LifecycleBlockedError,
    admit_queued_fallback,
    adopt_fallback_request,
    after_error,
    after_result,
    archive_for_retry,
    authorize_refreshed_evidence,
    authorize_retry,
    before_attempt,
    before_delivery_attempt,
    can_retry_snapshot,
    defer_for_quota,
    delivery_failure,
    ensure_not_terminal,
    inherit_lifecycle,
    is_terminal_blocked,
    lifecycle_state,
    rejection_reviewed,
    release_fallback_attempt,
    sweep_materials,
)
from relocant_media.sources.registry import load_source_file
from relocant_media.storage.media_models import RawItemMediaSnapshot
from relocant_media.storage.models import Base, EditorialRun, Post, RawItem, Source, Submission

NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Source(id="city", city="belgrade", name="Город", url="https://example.test",
                           source_type="official", trust=1, ownership="official",
                           auto_publish=True, high_risk=False, enabled=True))
        session.flush()
        session.add(raw(1))
        session.commit()
        yield session
    engine.dispose()


def raw(raw_id):
    return RawItem(id=raw_id, source_id="city", external_id=str(raw_id),
                   url=f"https://example.test/{raw_id}", title="Изменение маршрута автобуса",
                   body="Город сообщил об изменении автобусного маршрута.",
                   published_at=NOW, published_at_precision="instant", ingested_at=NOW)


def editorial(session, *, status="skipped", category="transport", post=False, **fields):
    record = EditorialRun(raw_item_id=1, delivery_status="pending", created_at=NOW,
                          outcome={"status": status, "reason": "test_decision",
                                   "ranking": {"category": category}, **fields},
                          evidence={"documents": [{"source_id": "city", "url": "synthetic"}]})
    if post:
        item = Post(city="belgrade", category=category, status=status,
                    title="Городская новость", body="Проверенный текст", confidence=1)
        session.add(item)
        session.flush()
        record.post_id = item.id
    session.add(record)
    session.flush()
    return record


@pytest.mark.parametrize(("title", "hours"), [
    ("Нове аутобуске линије у Београду", 8),
    ("Dom zdravlja na Umci zatvoren, pacijenti idu u Sremčicu", 10),
    ("RFZO dodao nove terapije", 10), ("Исплата пензија", 12),
    ("Koncert sutra u Beogradu", 18), ("Koncert bez datuma", 6),
    ("Udes autobusa", 6), ("Обустава превоза", 6), ("Otkazan koncert sutra", 6),
])
def test_media_budget_fixed_at_first_registration(session, title, hours):
    source = session.get(Source, "city")
    source.ownership = "media"
    source.source_type = "news_media"
    story = session.get(RawItem, 1)
    story.title, story.body = title, "Vest."
    story.published_at = NOW
    session.flush()
    deadline = lifecycle_state(session, 1, now=NOW)["deadline_at"]
    assert datetime.fromisoformat(deadline) == NOW + timedelta(hours=hours)
    assert lifecycle_state(session, 1, now=NOW + timedelta(minutes=10))["deadline_at"] == deadline


def test_new_material_has_finite_window_not_based_on_old_ingestion(session):
    session.get(RawItem, 1).ingested_at = NOW-timedelta(days=30)
    result = sweep_materials(session, city="belgrade", now=NOW)
    state = lifecycle_state(session, 1, now=NOW)
    assert result.due_ids == (1,)
    assert datetime.fromisoformat(state["deadline_at"]) == NOW+MATERIAL_TTL
    session.commit()
    session.expire_all()
    assert lifecycle_state(session, 1, now=NOW+MATERIAL_TTL)["state"] == "blocked"
    assert not before_attempt(session, 1, now=NOW+MATERIAL_TTL)


def test_bounded_primary_then_fallback_survives_session_reload(session):
    assert before_attempt(session, 1, now=NOW)
    after_error(session, 1, "ProviderTimeout", now=NOW)
    session.commit()
    session.expire_all()
    assert not before_attempt(session, 1, now=NOW+timedelta(minutes=4))
    retry = NOW+timedelta(minutes=5)
    assert before_attempt(session, 1, now=retry)
    state = after_error(session, 1, "ProviderTimeout", now=retry).details
    assert state["attempts"] == 2 and state["next_action"] == "fallback"
    assert before_attempt(session, 1, now=retry, channel="fallback")
    state = after_error(session, 1, "FallbackTimeout", now=retry).details
    assert state["state"] == "blocked" and state["fallback_attempts"] == 1
    assert not before_attempt(session, 1, now=retry+timedelta(minutes=5))


def test_early_existing_fallback_cannot_gain_new_budget(session):
    assert not before_attempt(session, 1, now=NOW, channel="fallback")
    assert before_attempt(session, 1, now=NOW)
    after_error(session, 1, "ProviderTimeout", now=NOW)
    deadline = lifecycle_state(session, 1, now=NOW)["deadline_at"]
    assert before_attempt(session, 1, now=NOW, channel="fallback")
    state = after_error(session, 1, "FallbackTimeout", now=NOW).details
    assert state["deadline_at"] == deadline and state["state"] == "blocked"
    assert not adopt_fallback_request(session, 1, now=NOW)


def test_trusted_legacy_fallback_adoption_keeps_original_deadline(session):
    deadline = lifecycle_state(session, 1, now=NOW)["deadline_at"]
    later = NOW+timedelta(minutes=20)
    assert adopt_fallback_request(session, 1, now=later)
    assert before_attempt(session, 1, now=later, channel="fallback")
    state = lifecycle_state(session, 1, now=later)
    assert state["attempts"] == 1 and state["fallback_attempts"] == 1
    assert state["deadline_at"] == deadline


def test_repeated_fallback_request_cannot_extend_its_shorter_deadline(session):
    assert adopt_fallback_request(session, 1, now=NOW)
    deadline = lifecycle_state(session, 1, now=NOW)["fallback_deadline_at"]
    assert adopt_fallback_request(session, 1, now=NOW+timedelta(minutes=20))
    assert lifecycle_state(session, 1, now=NOW)["fallback_deadline_at"] == deadline
    assert not before_attempt(session, 1, now=NOW+timedelta(minutes=30), channel="fallback")


_WATER_NEWS_URL = "https://www.beograd.rs/lat/beoinfo-vesti/a123456/Radovi-na-mrezi.html"
_WATER_NEWS_TITLE = "Radovi na vodovodnoj mreži u petak"
_WATER_NEWS_BODY = "U petak, 20. novembra, od 7.00 do 15.00, bez vode će ostati naselje."


def test_planned_water_in_city_news_has_editorial_priority_but_retains_existing_delivery_policy():
    assert local_utility_notice(
        "city_beograd_news", _WATER_NEWS_URL, _WATER_NEWS_TITLE, _WATER_NEWS_BODY,
    )
    assert not local_utility_notice(
        "city_beograd_news", _WATER_NEWS_URL, _WATER_NEWS_TITLE,
        "Plan popravke se razmatra 20. novembra.",
    )
    assert not official_water_notice(
        "city_beograd_news", _WATER_NEWS_URL, _WATER_NEWS_TITLE, _WATER_NEWS_BODY,
    )


@pytest.mark.parametrize("kind", ["water", "road"])
@pytest.mark.parametrize("obstacle", [
    None, "changed", "hard_deadline", "with_post", "owner", "different_error", "queued_reply",
    "old_snapshot",
])
def test_only_fresh_unpublished_official_notice_can_repeat_after_bad_review_format(
    session, kind, obstacle,
):
    source_id, url, title, body = (
        ("city_beograd_news", _WATER_NEWS_URL, _WATER_NEWS_TITLE, _WATER_NEWS_BODY)
        if kind == "water" else (
            SOURCE_ID, ARTICLE, "Izmena režima saobraćaja",
            "Radovi i izmena režima saobraćaja 20. novembra od 7:00 do 15:00.",
        )
    )
    source = Source(id=source_id, city="belgrade", name="Город", url=url, source_type="official",
                    trust=1, ownership="official", auto_publish=True, high_risk=False, enabled=True)
    session.add(source)
    session.flush()
    item = session.get(RawItem, 1)
    item.source_id, item.url, item.title, item.body = source_id, url, title, body
    error = "GeminiWorkerError" if obstacle == "different_error" else "StructuredOutputError"
    for now in (NOW, NOW + timedelta(minutes=5)):
        assert before_attempt(session, 1, now=now)
        after_error(session, 1, error, now=now)
    deadline = NOW + timedelta(minutes=35)
    assert lifecycle_state(session, 1, now=deadline)["reason"] == "fallback_deadline_exceeded"
    if obstacle == "changed":
        item.body += " Расписание изменилось."
    elif obstacle == "with_post":
        editorial(session, status="ready", post=True)
    elif obstacle == "owner":
        session.add(Submission(kind="owner_editorial_review", status="rejected",
                               payload={"raw_item_id": 1}))
    elif obstacle == "hard_deadline":
        deadline = NOW + MATERIAL_TTL
    session.commit()
    sweep = sweep_materials(session, city="belgrade", now=deadline, reissue_event_fallback=True)
    state = lifecycle_state(session, 1, now=deadline)
    assert state["deadline_at"] == (NOW + MATERIAL_TTL).isoformat()
    if obstacle not in {None, "queued_reply", "old_snapshot"}:
        assert state["state"] == "blocked" and sweep.due_ids == ()
        return
    assert sweep.due_ids == (1,) and state["attempts"] == 2 and state["fallback_attempts"] == 0
    assert not before_delivery_attempt(session, 1, now=deadline)
    if obstacle == "queued_reply":
        with admit_queued_fallback(session, 1, issued=NOW.isoformat(),
                                   received=deadline - timedelta(minutes=1), now=deadline) as ok:
            assert ok and before_attempt(session, 1, now=deadline, channel="fallback")
        return
    assert before_attempt(session, 1, now=deadline)
    assert lifecycle_state(session, 1, now=deadline)["attempts"] == 3
    if obstacle == "old_snapshot":
        # Состояние, сохранённое прежним выпуском после третьей попытки.
        record = session.scalar(select(SchedulerRun).where(SchedulerRun.task_type == TASK_TYPE))
        assert record is not None
        record.status = "blocked"
        record.finished_at = deadline
        record.details = {
            **record.details, "state": "blocked", "next_action": None,
            "reason": "fallback_deadline_exceeded", "last_error_type": "GeminiWorkerError",
        }
    else:
        after_error(session, 1, "GeminiWorkerError", now=deadline)
    sweep = sweep_materials(session, city="belgrade", now=deadline, reissue_event_fallback=True)
    assert sweep.due_ids == () and sweep.fallback_ids == (1,)
    state = lifecycle_state(session, 1, now=deadline)
    assert state["fallback_reissued_at"] == deadline.isoformat()
    assert state["previous_fallback_deadline_at"] == deadline.isoformat()
    assert state["fallback_deadline_at"] == (deadline + timedelta(minutes=30)).isoformat()
    assert state["deadline_at"] == (NOW + MATERIAL_TTL).isoformat()
    assert state["fallback_attempts"] == 0 and state["attempts"] == 3
    expired = deadline + timedelta(minutes=31)
    assert lifecycle_state(session, 1, now=expired)["reason"] == "fallback_deadline_exceeded"
    assert sweep_materials(session, city="belgrade", now=expired,
                           reissue_event_fallback=True).fallback_ids == ()


def test_crashed_attempt_has_lease_and_does_not_reset_count(session):
    assert before_attempt(session, 1, now=NOW)
    state = lifecycle_state(session, 1, now=NOW+timedelta(minutes=15))
    assert state["attempts"] == 1 and state["next_action"] == "retry_prepare"
    assert not before_attempt(session, 1, now=NOW+timedelta(minutes=19))
    assert before_attempt(session, 1, now=NOW+timedelta(minutes=20))


@pytest.mark.parametrize("status", ["skipped", "blocked"])
def test_rejected_material_is_audited_and_safe_retry_archives_exact_decision(session, status):
    assert before_attempt(session, 1, now=NOW)
    run = editorial(session, status=status)
    old_outcome, old_evidence = copy.deepcopy(run.outcome), copy.deepcopy(run.evidence)
    assert after_result(session, 1, now=NOW)["next_action"] == "audit_rejection"
    assert not authorize_retry(session, 1, now=NOW)
    assert before_attempt(session, 1, now=NOW, channel="rejection_audit")
    state = rejection_reviewed(session, 1, justified=False, now=NOW)
    assert state["next_action"] == "retry_prepare"
    assert before_attempt(session, 1, now=NOW)
    assert archive_for_retry(session, 1, now=NOW)
    assert not archive_for_retry(session, 1, now=NOW)
    state = lifecycle_state(session, 1, now=NOW)
    assert state["attempt_records"][0]["outcome"] == old_outcome
    assert state["attempt_records"][0]["evidence"] == old_evidence
    assert session.get(EditorialRun, 1) is None
    assert state["attempts"] == 2
    editorial(session)
    assert after_result(session, 1, now=NOW)["next_action"] == "audit_rejection"
    assert before_attempt(session, 1, now=NOW, channel="rejection_audit")
    state = rejection_reviewed(session, 1, justified=False, now=NOW)
    assert state["next_action"] == "fallback"
    assert state["attempts"] == state["audit_attempts"] == state["rejection_audits"] == 2
    assert not before_attempt(session, 1, now=NOW, channel="primary")
    assert can_retry_snapshot(session, 1, now=NOW)
    assert archive_for_retry(session, 1, now=NOW)
    assert before_attempt(session, 1, now=NOW, channel="fallback")
    editorial(session, reason="gpt_ranking_rejected")
    state = after_result(session, 1, now=NOW)
    assert state["state"] == "blocked" and state["reason"] == "fallback_editorial_rejection"
    assert state["fallback_attempts"] == 1
    assert not before_attempt(session, 1, now=NOW, channel="rejection_audit")


def test_rejection_audit_errors_are_bounded_without_fake_confirmation(session):
    editorial(session)
    assert before_attempt(session, 1, now=NOW, channel="rejection_audit")
    state = after_error(session, 1, "AuditTimeout", now=NOW,
                        channel="rejection_audit").details
    assert state["next_action"] == "audit_rejection" and state["rejection_audits"] == 0
    assert not before_attempt(session, 1, now=NOW, channel="rejection_audit")
    retry = NOW+timedelta(minutes=5)
    assert before_attempt(session, 1, now=retry, channel="rejection_audit")
    state = after_error(session, 1, "AuditTimeout", now=retry,
                        channel="rejection_audit").details
    assert state["state"] == "waiting_fallback"
    assert state["rejection_audits"] == 0 and state["audit_attempts"] == 2
    assert state["attempts"] == 0 and state["reason"] == "rejection_audit_budget_exhausted"
    assert state["rejection_justified"] is None
    assert can_retry_snapshot(session, 1, now=retry)
    assert [item["error_type"] for item in state["rejection_review_history"]] == [
        "AuditTimeout", "AuditTimeout"]
    deadline = state["fallback_deadline_at"]
    assert adopt_fallback_request(session, 1, now=retry+timedelta(minutes=1))
    assert lifecycle_state(session, 1, now=retry)["fallback_deadline_at"] == deadline
    assert not can_retry_snapshot(session, 1, now=retry+timedelta(minutes=30))


def test_refuted_rejection_can_use_fallback_but_never_reopen_terminal(session):
    assert before_attempt(session, 1, now=NOW)
    after_error(session, 1, "Timeout", now=NOW)
    now = NOW+timedelta(minutes=5)
    assert before_attempt(session, 1, now=now)
    editorial(session)
    after_result(session, 1, now=now)
    assert before_attempt(session, 1, now=now, channel="rejection_audit")
    rejection_reviewed(session, 1, justified=False, now=now)
    session.commit()
    record = session.scalar(select(SchedulerRun))
    assert record.details["reason"] == "rejection_not_justified"
    snapshot = copy.deepcopy(record.details)
    assert can_retry_snapshot(session, 1, now=now)
    assert record.details == snapshot and not session.dirty
    assert before_attempt(session, 1, now=now, channel="fallback")
    assert archive_for_retry(session, 1, now=now)
    after_error(session, 1, "Timeout", now=now, channel="fallback")
    assert not can_retry_snapshot(session, 1, now=now)


def test_confirmed_rejection_is_terminal_and_preserves_evidence(session):
    run = editorial(session)
    evidence = copy.deepcopy(run.evidence)
    assert before_attempt(session, 1, now=NOW, channel="rejection_audit")
    state = rejection_reviewed(session, 1, justified=True, now=NOW)
    assert state["reason"] == "rejection_confirmed"
    assert run.evidence == evidence
    assert run.outcome["_lifecycle_block"]["previous_status"] == "skipped"
    assert not archive_for_retry(session, 1, now=NOW)


def test_second_rejection_is_confirmed_independently_without_fallback(session):
    assert before_attempt(session, 1, now=NOW)
    editorial(session)
    after_result(session, 1, now=NOW)
    assert before_attempt(session, 1, now=NOW, channel="rejection_audit")
    rejection_reviewed(session, 1, justified=False, now=NOW)
    assert before_attempt(session, 1, now=NOW)
    assert archive_for_retry(session, 1, now=NOW)
    editorial(session, reason="different_new_rejection")
    assert after_result(session, 1, now=NOW)["next_action"] == "audit_rejection"
    assert before_attempt(session, 1, now=NOW, channel="rejection_audit")
    state = rejection_reviewed(session, 1, justified=True, now=NOW)
    assert state["reason"] == "rejection_confirmed" and state["state"] == "blocked"
    assert state["audit_attempts"] == 2 and state["fallback_attempts"] == 0
    assert not can_retry_snapshot(session, 1, now=NOW)


@pytest.mark.parametrize("reason", ["repeated_editorial_rejection", "owner_closed_backlog"])
def test_historical_terminal_rejections_are_never_reopened(session, reason):
    editorial(session)
    lifecycle_state(session, 1, now=NOW)
    record = session.scalar(select(SchedulerRun))
    record.details = {**record.details, "state": "blocked", "next_action": None,
                      "next_attempt_at": None, "reason": reason, "rejection_audits": 1}
    snapshot = copy.deepcopy(record.details)
    assert lifecycle_state(session, 1, now=NOW) == snapshot
    assert not before_attempt(session, 1, now=NOW, channel="rejection_audit")
    assert not adopt_fallback_request(session, 1, now=NOW)
    assert not can_retry_snapshot(session, 1, now=NOW)


@pytest.mark.parametrize("guard", ["source", "category", "disabled"])
def test_risk_never_enters_automatic_processing(session, guard):
    if guard == "source":
        session.get(Source, "city").high_risk = True
    elif guard == "disabled":
        session.get(Source, "city").auto_publish = False
    else:
        editorial(session, status="human_review", category="law")
    assert not before_attempt(session, 1, now=NOW)
    assert is_terminal_blocked(session, 1)
    with pytest.raises(LifecycleBlockedError):
        ensure_not_terminal(session, 1, now=NOW)


def test_owner_approved_risky_packet_keeps_manual_path_and_evidence(session):
    run = editorial(session, status="ready", category="law", post=True,
                    _package_sha256="a"*64)
    original = copy.deepcopy(run.outcome)
    session.add(Submission(kind="owner_editorial_review", status="approved",
                           payload={"raw_item_id": 1, "package_sha256": "a"*64}))
    session.flush()
    assert lifecycle_state(session, 1, now=NOW)["next_action"] == "owner_delivery"
    assert not before_delivery_attempt(session, 1, now=NOW)
    assert lifecycle_state(session, 1, now=NOW+MATERIAL_TTL)["state"] == "blocked"
    assert run.outcome == original
    assert session.get(Post, run.post_id).status == "ready"


@pytest.mark.parametrize("path", ["primary", "legacy_repair", "fallback"])
def test_manual_decision_never_uses_a_repair_slot(session, path):
    assert before_attempt(session, 1, now=NOW)
    if path == "fallback":
        after_error(session, 1, "StructuredOutputError", now=NOW)
        assert before_attempt(session, 1, now=NOW, channel="fallback")
    run = editorial(session, status="human_review", reason="policy_requires_human_review",
                    post=True, draft={"title": "Городская новость", "body": "Проверенный текст"})
    original = copy.deepcopy(run.outcome)
    if path == "legacy_repair":
        row = session.scalar(select(SchedulerRun))
        row.status = "waiting"
        row.details = {**row.details, "state": "waiting", "next_action": "repair",
                       "next_attempt_at": (NOW+timedelta(minutes=5)).isoformat()}
    else:
        assert after_result(session, 1, now=NOW)["next_action"] == "owner_prepare"
    session.commit()
    later = NOW+timedelta(minutes=8)
    sweep = sweep_materials(session, city="belgrade", now=later)
    assert 1 in sweep.excluded_ids
    assert not (sweep.due_ids or sweep.rejection_audit_ids or sweep.fallback_ids)
    state = lifecycle_state(session, 1, now=later)
    assert state["next_action"] == "owner_prepare"
    assert state["attempts"] == 1
    assert state["fallback_attempts"] == int(path == "fallback")
    assert not before_attempt(session, 1, now=later, channel="fallback")
    assert not before_delivery_attempt(session, 1, now=later)
    assert run.outcome == original
    expired = lifecycle_state(session, 1, now=NOW+MATERIAL_TTL)
    assert expired["reason"] == "material_deadline_exceeded"
    assert run.outcome["_lifecycle_block"]["previous_reason"] == original["reason"]


@pytest.mark.parametrize(("obstacle", "expected"), [
    ("no_post", "owner_review_draft_unavailable"),
    ("changed_draft", "owner_review_draft_unavailable"),
    ("uncertain", "delivery_reconciliation_required"),
    ("risk", "separate_publication_approval_required"),
    ("invalid_package", "invalid_reviewed_package"),
    ("rejected", "owner_rejected"),
])
def test_manual_route_preserves_other_blocks_and_owner_rejection(session, obstacle, expected):
    run = editorial(session, status="human_review", reason="sensitive_topic_requires_human_review",
                    post=obstacle != "no_post", draft={"title": "Городская новость",
                                                       "body": "Проверенный текст"})
    if obstacle == "risk":
        session.get(Source, "city").high_risk = True
    elif obstacle == "uncertain":
        run.delivery_status = "uncertain"
    elif obstacle == "changed_draft":
        session.get(Post, run.post_id).title = "Другая версия"
    elif obstacle == "invalid_package":
        run.outcome = {**run.outcome, "_package": {}}
    elif obstacle == "rejected":
        run.delivery_status = "cancelled"
        session.get(Post, run.post_id).status = "rejected"
    state = lifecycle_state(session, 1, now=NOW)
    assert state["state"] == "blocked" and state["reason"] == expected
    assert not before_attempt(session, 1, now=NOW)
    if obstacle == "rejected":
        assert session.get(Post, run.post_id).status == "rejected"


def verified_utility_hold(session):
    run = editorial(session, status="human_review", category="utilities", post=True,
                    reason="package_requires_review")
    post = session.get(Post, run.post_id)
    payload = reviewed_package_for(session.get(RawItem, 1), session.get(Source, "city"),
                                   title=post.title, body=post.body, now=NOW)
    run.outcome = {**run.outcome, "draft": payload["outcome"]["draft"], "_package": payload,
                   "_package_sha256": hashlib.sha256(canonical_json(payload).encode()).hexdigest()}
    return run


def test_verified_utility_waits_for_exact_owner_approval(session):
    run = verified_utility_hold(session)
    state = lifecycle_state(session, 1, now=NOW)
    assert state["next_action"] == "owner_approval"
    assert run.outcome["status"] == "human_review"
    assert not before_attempt(session, 1, now=NOW)
    assert not before_delivery_attempt(session, 1, now=NOW)

    session.add(Submission(kind="owner_editorial_review", status="approved",
                           payload={"raw_item_id": 1,
                                    "package_sha256": run.outcome["_package_sha256"]}))
    session.flush()
    assert lifecycle_state(session, 1, now=NOW)["next_action"] == "owner_delivery"


@pytest.mark.parametrize("obstacle", [None, "expired", "owner_decided", "source_changed"])
def test_only_fresh_unqueued_verified_utility_recovers_from_false_block(session, obstacle):
    run = verified_utility_hold(session)
    state = lifecycle_state(session, 1, now=NOW)
    record = session.scalar(select(SchedulerRun))
    record.status = "blocked"
    record.finished_at = NOW
    record.details = {**state, "state": "blocked", "next_action": None, "next_attempt_at": None,
                      "reason": "separate_publication_approval_required"}
    run.outcome = {**run.outcome, "status": "blocked",
                   "reason": "lifecycle_separate_publication_approval_required",
                   "_lifecycle_block": {"policy_version": "material-lifecycle-v1",
                                        "previous_status": "human_review",
                                        "previous_reason": "package_requires_review"}}
    post = session.get(Post, run.post_id)
    post.status = "blocked"
    checked = NOW + (MATERIAL_TTL if obstacle == "expired" else timedelta(minutes=5))
    if obstacle == "owner_decided":
        session.add(Submission(kind="owner_editorial_review", status="rejected",
                               payload={"raw_item_id": 1}))
    if obstacle == "source_changed":
        session.get(RawItem, 1).body += " Дополнение к объявлению."
    session.commit()

    sweep = sweep_materials(session, city="belgrade", now=checked)
    assert sweep.due_ids == sweep.fallback_ids == ()
    assert 1 in sweep.excluded_ids
    assert record.details["deadline_at"] == state["deadline_at"]
    if obstacle:
        assert sweep.blocked_ids == (1,)
        assert post.status == "blocked"
    else:
        assert sweep.blocked_ids == ()
        assert record.details["next_action"] == "owner_approval"
        assert post.status == run.outcome["status"] == "human_review"
        assert "_recovered_owner_hold" in run.outcome
        assert record.finished_at is None


@pytest.fixture
def ready_official_water(session):
    source = Source(id="city_beograd_news", city="belgrade", name="Город",
                    url="https://www.beograd.rs/", source_type="official", trust=1,
                    ownership="official", auto_publish=True, high_risk=False, enabled=True)
    session.add(source)
    session.flush()
    notice = session.get(RawItem, 1)
    notice.source_id = source.id
    notice.url = source.url + "lat/servisne-informacije/vodovod-i-kanalizacija/a1/x.html"
    notice.title = "Deo grada bez vode 20. novembra"
    notice.body = "Na uglu ulica, 20. novembra, potrošači će biti bez vode."
    run = editorial(session, status="ready", category="utilities", post=True,
                    reason="package_independently_reviewed")
    post = session.get(Post, run.post_id)
    post.title = "Отключение воды 20 ноября"
    post.body = "На перекрёстке отключат воду 20 ноября."
    payload = reviewed_package_for(notice, source, title=post.title, body=post.body, now=NOW)
    payload["outcome"]["ranking"].update(category="utilities", confidence=0.99)
    payload["outcome"]["confidence"] = 0.99
    payload["outcome"]["verification"]["claims"][0]["confidence"] = 0.99
    bind_context(payload)
    run.outcome = {**run.outcome, "draft": payload["outcome"]["draft"], "_package": payload,
                   "_package_sha256": hashlib.sha256(canonical_json(payload).encode()).hexdigest()}
    return run, post, notice, source


def test_reviewed_water_notice_can_reach_channel_delivery_without_owner(
    session, ready_official_water,
):
    run, post, _, _ = ready_official_water
    assert lifecycle_state(session, 1, now=NOW)["next_action"] == "deliver"
    assert post.status == run.outcome["status"] == "ready"
    assert before_delivery_attempt(session, 1, now=NOW)


@pytest.mark.parametrize("obstacle", [
    None, "expired", "owner_decided", "source_changed", "source_disabled", "tampered",
    "attempted",
])
def test_only_fresh_verified_unsent_water_recovers_from_old_ready_block(
    session, ready_official_water, obstacle,
):
    run, post, notice, source = ready_official_water
    state = lifecycle_state(session, 1, now=NOW)
    record = session.scalar(select(SchedulerRun))
    record.status = "blocked"
    record.finished_at = NOW
    record.details = {**state, "state": "blocked", "next_action": None, "next_attempt_at": None,
                      "reason": "separate_publication_approval_required"}
    run.outcome = {**run.outcome, "status": "blocked",
                   "reason": "lifecycle_separate_publication_approval_required",
                   "_lifecycle_block": {"policy_version": "material-lifecycle-v1",
                                        "previous_status": "ready",
                                        "previous_reason": "package_independently_reviewed"}}
    post.status = "blocked"
    if obstacle == "owner_decided":
        session.add(Submission(kind="owner_editorial_review", status="rejected",
                               payload={"raw_item_id": 1}))
    elif obstacle == "source_changed":
        notice.body += " Дополнение к объявлению."
    elif obstacle == "source_disabled":
        source.auto_publish = False
    elif obstacle == "tampered":
        run.outcome = {**run.outcome, "_package_sha256": "0" * 64}
    elif obstacle == "attempted":
        record.details = {**record.details, "delivery_attempts": 1}
    checked = NOW + (MATERIAL_TTL if obstacle == "expired" else timedelta(minutes=5))
    session.commit()

    sweep = sweep_materials(session, city="belgrade", now=checked)
    assert record.details["deadline_at"] == state["deadline_at"]
    if obstacle:
        assert sweep.blocked_ids == (1,)
        assert post.status == "blocked"
        assert not before_delivery_attempt(session, 1, now=checked)
    else:
        assert sweep.blocked_ids == ()
        assert record.details["next_action"] == "deliver"
        assert post.status == run.outcome["status"] == "ready"
        assert "_recovered_ready_hold" in run.outcome
        assert record.finished_at is None
        assert before_delivery_attempt(session, 1, now=checked)


@pytest.mark.parametrize("obstacle", [
    None, "staging", "uncertain", "owner", "changed", "tampered", "other_flag", "ended", "timeout",
])
def test_premature_night_road_rejection_gets_one_fresh_attempt(session, obstacle):
    first_attempt = datetime(2026, 11, 23, 4, 19, tzinfo=UTC)
    checked = first_attempt + timedelta(hours=1)
    source = Source(id=SOURCE_ID, city="belgrade", name="Секретариат", url=ARTICLE,
                    source_type="official_transport", trust=1, ownership="official",
                    auto_publish=True, high_risk=False, enabled=True)
    session.add(source)
    session.flush()
    notice = session.get(RawItem, 1)
    notice.source_id, notice.url = source.id, ARTICLE
    notice.published_at = PUBLISHED.astimezone(UTC)
    notice.title = "Ограничение в Теразийском тоннеле"
    notice.body = SCHEDULE if obstacle != "ended" else SCHEDULE.replace(" и 23./24.11.2026", "")
    notice.ingested_at = first_attempt
    assert before_attempt(session, 1, now=first_attempt)
    run = editorial(session, status="human_review", category="transport", post=True,
                    reason="draft_coverage_ungrounded")
    post_id = run.post_id
    post = session.get(Post, post_id)
    payload = reviewed_package_for(notice, source, title=post.title, body=post.body,
                                   now=first_attempt)
    facts = payload["reviews"][0]
    facts.update(verdict="hold", score=0, flags=["expired_event", "draft_coverage_ungrounded"])
    facts["facts_check"]["segments"][0]["citations"] = []
    if obstacle == "other_flag":
        facts["flags"].append("claim_mismatch")
    payload["reviews"][1].update(verdict="reject", flags=["истёкший срок события"])
    run.evidence = {"documents": payload["event"]["documents"]}
    run.outcome = {**run.outcome, "draft": payload["outcome"]["draft"], "_package": payload,
                   "_package_sha256": hashlib.sha256(canonical_json(payload).encode()).hexdigest()}
    state = after_result(session, 1, now=first_attempt)
    assert state["reason"] == "draft_coverage_ungrounded"
    if obstacle == "staging":
        run.staging_message_id = 120
    if obstacle == "uncertain":
        run.delivery_status = "uncertain"
    if obstacle == "owner":
        session.add(Submission(kind="owner_editorial_review", status="rejected",
                               payload={"raw_item_id": 1}))
    if obstacle == "changed":
        notice.body += " Есть новая версия."
    if obstacle == "tampered":
        run.outcome = {**run.outcome, "_package_sha256": "0" * 64}
    if obstacle == "timeout":
        checked = first_attempt + MATERIAL_TTL
    old = copy.deepcopy(run.outcome)
    session.commit()

    sweep = sweep_materials(session, city="belgrade", now=checked)
    state = lifecycle_state(session, 1, now=checked)
    assert state["deadline_at"] == (first_attempt + MATERIAL_TTL).isoformat()
    assert session.get(Post, post_id).status == "blocked"
    if obstacle:
        assert sweep.due_ids == ()
        assert state["state"] == "blocked"
        assert session.get(EditorialRun, 1).outcome == old
        return
    assert sweep.due_ids == (1,)
    assert state["attempt_records"][0]["outcome"] == old
    assert state["attempt_records"][0]["post_id"] == post_id
    assert session.get(EditorialRun, 1) is None
    assert before_attempt(session, 1, now=checked)
    assert not before_attempt(session, 1, now=checked)
    assert not before_delivery_attempt(session, 1, now=checked)
    state = after_error(session, 1, "GeminiWorkerError", now=checked).details
    assert state["next_action"] == "fallback"
    assert state["attempts"] == 2 and state["fallback_attempts"] == 0


def test_pending_owner_request_closes_as_cancelled_without_fake_owner_rejection(session):
    run = editorial(session, status="ready", post=True)
    payload = {"raw_item_id": 1, "reason": "Согласовать формулировку", "decision": None}
    review = Submission(kind="owner_editorial_review", status="postponed", payload=payload)
    session.add(review)
    session.flush()
    lifecycle_state(session, 1, now=NOW)
    lifecycle_state(session, 1, now=NOW+MATERIAL_TTL)
    assert review.status == "cancelled"
    assert {key: review.payload[key] for key in payload} == payload
    assert review.payload["_lifecycle_closure"]["previous_status"] == "postponed"
    assert run.outcome["status"] == "blocked"


@pytest.mark.parametrize("delivery", ["sending", "uncertain", "receipt"])
def test_uncertain_delivery_and_receipts_are_never_retried_or_overwritten(session, delivery):
    run = editorial(session, status="ready", post=True)
    post = session.get(Post, run.post_id)
    if delivery == "receipt":
        post.telegram_message_id = 123
    else:
        run.delivery_status = delivery
    original = copy.deepcopy(run.outcome)
    state = lifecycle_state(session, 1, now=NOW)
    assert state["state"] == "blocked" and state["reason"] == "delivery_reconciliation_required"
    assert not archive_for_retry(session, 1, now=NOW)
    assert not before_delivery_attempt(session, 1, now=NOW)
    assert run.outcome == original and post.status == "ready"


def test_confirmed_publication_skipped_without_extra_ledger_during_sweep(session):
    run = editorial(session, status="ready", post=True)
    run.delivery_status = "sent"
    session.get(Post, run.post_id).telegram_message_id = 123
    result = sweep_materials(session, city="belgrade", now=NOW)
    assert result.excluded_ids == {1}
    assert session.scalar(select(func.count()).select_from(SchedulerRun)) == 0
    assert lifecycle_state(session, 1, now=NOW)["state"] == "published"


def test_delivery_retries_keep_ready_package_and_observe_backoff(session):
    run = editorial(session, status="ready", post=True)
    payload = reviewed_package_for(session.get(RawItem, 1), session.get(Source, "city"), now=NOW)
    run.outcome = {**run.outcome, "_package": payload,
                   "_package_sha256": hashlib.sha256(canonical_json(payload).encode()).hexdigest()}
    original = copy.deepcopy(run.outcome)
    assert before_delivery_attempt(session, 1, now=NOW)
    state = delivery_failure(session, 1, "LiveFetchError", now=NOW)
    assert state["next_action"] == "deliver" and state["delivery_attempts"] == 1
    assert run.outcome == original
    assert not before_delivery_attempt(session, 1, now=NOW+timedelta(minutes=4))
    retry = NOW+timedelta(minutes=5)
    assert before_delivery_attempt(session, 1, now=retry)
    assert delivery_failure(session, 1, "LiveFetchError", now=retry)["state"] == "blocked"
    assert session.get(Post, run.post_id).status == "blocked"


def test_post_cannot_be_deleted_by_primary_retry(session):
    run = editorial(session, status="human_review", post=True)
    payload = reviewed_package_for(session.get(RawItem, 1), session.get(Source, "city"), now=NOW)
    run.outcome = {**run.outcome, "_package": payload,
                   "_package_sha256": hashlib.sha256(canonical_json(payload).encode()).hexdigest()}
    now = NOW+timedelta(minutes=5)
    lifecycle_state(session, 1, now=NOW)
    assert before_attempt(session, 1, now=now)
    after_error(session, 1, "RepairTimeout", now=now)
    assert not archive_for_retry(session, 1, now=now+timedelta(minutes=5))
    assert session.get(EditorialRun, 1) is run and session.get(Post, run.post_id)


def test_replacement_shares_deadline_budget_and_preserves_source_marker(session):
    assert before_attempt(session, 1, now=NOW)
    after_error(session, 1, "SourceUnavailableError", now=NOW)
    initial = lifecycle_state(session, 1, now=NOW)
    session.add(raw(2))
    original = editorial(session, reason=SOURCE_REPLACED_REASON, replacement_raw_item_id=2)
    session.flush()
    inherit_lifecycle(session, 1, 2, now=NOW+timedelta(minutes=4))
    state = lifecycle_state(session, 2, now=NOW+timedelta(minutes=4))
    assert state["attempts"] == 1 and state["deadline_at"] == initial["deadline_at"]
    assert before_attempt(session, 2, now=NOW+timedelta(minutes=5))
    after_error(session, 2, "ProviderTimeout", now=NOW+timedelta(minutes=5))
    state = lifecycle_state(session, 1, now=NOW+MATERIAL_TTL)
    assert state["state"] == "blocked"
    assert is_terminal_blocked(session, 2, now=NOW+MATERIAL_TTL)
    assert original.outcome["reason"] == SOURCE_REPLACED_REASON
    assert original.outcome["replacement_raw_item_id"] == 2


def test_read_only_guard_checks_expiry_without_any_write(session):
    lifecycle_state(session, 1, now=NOW)
    session.commit()
    record = session.scalar(select(SchedulerRun))
    original = copy.deepcopy(record.details)
    ensure_not_terminal(session, 1, now=NOW)
    with pytest.raises(LifecycleBlockedError):
        ensure_not_terminal(session, 1, now=NOW+MATERIAL_TTL)
    assert record.details == original and not session.dirty and not session.new


def test_orphan_alias_cannot_bypass_read_only_guard(session):
    lifecycle_state(session, 1, now=NOW)
    record = session.scalar(select(SchedulerRun))
    record.details = {"lifecycle_root_raw_id": 987, "raw_item_id": 1}
    session.commit()
    with pytest.raises(LifecycleBlockedError):
        ensure_not_terminal(session, 1, now=NOW)
    assert not can_retry_snapshot(session, 1, now=NOW)


@pytest.mark.parametrize("change,deferred", [
    ("body", "primary_quota_cooldown"), ("title", "comparison_unavailable"),
    ("reserve", "primary_5xx_pause"),
])
def test_collected_media_text_after_offer(session, change, deferred):
    _collect_changed_media(session, change, deferred)


@pytest.mark.parametrize("deferred", [None, "primary_5xx_pause"])
@pytest.mark.parametrize("change", [
    "body", "title", "url", "published_at", "stale_hash", "after_attempt", "expired",
    "disabled", "foreign", "direct", "reviewed",
])
def test_collected_media_text_can_change_before_first_attempt(session, change, deferred):
    _collect_changed_media(session, change, deferred)


def _collect_changed_media(session, change, deferred):
    from relocant_media.collectors.base import RawItem as Collected
    from relocant_media.services.material_lifecycle_runtime import MaterialLifecycleRuntime
    from relocant_media.storage.models import SourceRevision

    media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
    sync_source(session, "belgrade", media)
    now = datetime.now(UTC) - timedelta(minutes=5)
    # У зарегистрированного материала о транспорте теперь восемь часов.
    start = now - timedelta(hours=8) if change == "expired" else now
    item = Collected(source_id=media.id, external_id="article-1",
                     url="https://nova.rs/vesti/grad/" if change != "foreign"
                     else "https://example.test/vesti/grad/",
                     title="Izmene u gradskom prevozu", body="Autobusi menjaju trasu.",
                     published_at=start, published_at_precision="instant")
    assert capture_collected_batch(session, [item]) == (1, 0)
    row = session.scalar(select(RawItem).where(RawItem.source_id == media.id))
    key = row.id
    old = lifecycle_state(session, key, now=start)
    if change == "expired":
        assert datetime.fromisoformat(old["deadline_at"]) == now
    assert old["next_action"] == "prepare"
    if deferred:
        session.commit()
        runtime = MaterialLifecycleRuntime(session.get_bind(), "belgrade", None, start,
                                           fallback_enabled=True, cooldown_remaining=lambda _: 600)
        if change == "foreign":
            assert not runtime.offer_waiting_media(key, primary_failed=True)
            return
        assert runtime.offer_waiting_media(
            key, primary_failed=deferred == "primary_5xx_pause",
            comparison_failed=deferred == "comparison_unavailable",
        )
        old = lifecycle_state(session, key, now=start)
        assert old["reason"] == deferred
    if change == "reserve":
        assert adopt_fallback_request(session, key, now=now)
        assert before_attempt(session, key, now=now, channel="fallback")
        release_fallback_attempt(session, key, now=now, cycle_budget=True)
        assert lifecycle_state(session, key, now=now)["fallback_attempts"] == 0
    elif change == "after_attempt":
        assert before_attempt(session, key, now=now)
        after_error(session, key, "ProviderTimeout", now=now)
    elif change == "stale_hash":
        row.body = "Непроверенная подмена перед сбором"
    elif change == "disabled":
        session.get(Source, media.id).enabled = False
    elif change == "reviewed":
        session.add(EditorialRun(raw_item_id=key, delivery_status="pending", created_at=now,
                                 outcome={"status": "skipped", "reason": "ranking_rejected"},
                                 evidence={"documents": []}))
    session.commit()
    update = replace(item, body="Autobusi menjaju trasu kod mosta.")
    if change == "title":
        update = replace(item, title="Nove izmene u gradskom prevozu")
    elif change == "url":
        update = replace(update, url="https://nova.rs/vesti/drugi-grad/")
    elif change == "published_at":
        update = replace(update, published_at=now + timedelta(minutes=1))
    if change == "direct":
        row.body = update.body
    elif change == "reviewed":
        assert capture_collected_batch(session, [update]) == (0, 1)
        assert session.scalar(select(func.count()).select_from(SourceRevision)) == 1
        assert session.get(RawItem, key).body == item.body
        return
    else:
        assert capture_collected_batch(session, [update]) == (1, 0)
    session.commit()
    checked = datetime.now(UTC)
    state = lifecycle_state(session, key, now=checked)
    assert state["deadline_at"] == old["deadline_at"]
    assert state["first_seen_at"] == old["first_seen_at"]
    if change not in ("title", "body"):
        assert state["state"] == "blocked" and not state.get("evidence_refreshes")
        return
    assert state["state"] == "waiting" and state["next_action"] == old["next_action"]
    assert state["reason"] == old["reason"]
    assert state["next_attempt_at"] == old["next_attempt_at"]
    assert state["attempts"] == state["fallback_attempts"] == 0
    assert state["evidence_refreshes"][0]["previous_sha256"] == old["fingerprints"][str(key)]
    assert state["fingerprints"][str(key)] != old["fingerprints"][str(key)]
    if deferred == "primary_quota_cooldown":
        assert not before_attempt(session, key, now=checked)
        checked = datetime.fromisoformat(old["next_attempt_at"])
    assert before_attempt(session, key, now=checked)
    assert lifecycle_state(session, key, now=checked)["attempts"] == 1


def test_validated_refresh_updates_only_fingerprint_and_keeps_attempt_deadline(session):
    assert before_attempt(session, 1, now=NOW)
    after_error(session, 1, "SourceUnavailable", now=NOW)
    old = lifecycle_state(session, 1, now=NOW)
    session.get(RawItem, 1).body = "Обновлённые сведения официального источника"
    assert authorize_refreshed_evidence(session, 1, now=NOW+timedelta(minutes=1))
    state = lifecycle_state(session, 1, now=NOW+timedelta(minutes=1))
    assert state["attempts"] == old["attempts"]
    assert state["deadline_at"] == old["deadline_at"]
    assert state["next_attempt_at"] == old["next_attempt_at"]
    assert state["fingerprints"]["1"] != old["fingerprints"]["1"]


def test_stale_and_invalid_date_are_terminal_before_model_call(session):
    item = session.get(RawItem, 1)
    item.published_at = NOW-timedelta(days=10)
    assert not before_attempt(session, 1, now=NOW)
    assert lifecycle_state(session, 1, now=NOW)["state"] == "blocked"
    session.add(raw(2))
    session.flush()
    session.get(RawItem, 2).published_at_precision = "invalid"
    assert lifecycle_state(session, 2, now=NOW)["reason"] == "invalid_publication_time"


def test_empty_ranking_refusal_is_finite_and_does_not_crash_sweep(session):
    run = editorial(session)
    run.outcome = {**run.outcome, "ranking": None}
    result = sweep_materials(session, city="belgrade", now=NOW)
    assert result.rejection_audit_ids == (1,)
    assert lifecycle_state(session, 1, now=NOW+MATERIAL_TTL)["state"] == "blocked"


def test_unknown_state_fails_closed(session):
    lifecycle_state(session, 1, now=NOW)
    record = session.scalar(select(SchedulerRun))
    record.details = {**record.details, "next_action": "never_do_anything"}
    assert lifecycle_state(session, 1, now=NOW)["reason"] == "invalid_lifecycle_state"


def test_source_change_and_staleness_do_not_reopen_review(session):
    lifecycle_state(session, 1, now=NOW)
    session.get(RawItem, 1).body = "Изменённые исходные сведения"
    assert not before_attempt(session, 1, now=NOW)
    assert lifecycle_state(session, 1, now=NOW)["reason"] == "source_or_evidence_changed"


@pytest.mark.parametrize(
    "change", ["date", "already_blocked", "different_contents", "expired", "bad_snapshot"],
)
def test_visible_water_date_preserves_retry_only_if_the_other_evidence_matches(session, change):
    source = load_source_file(Path("cities/belgrade/sources/city_beograd_news.yaml"))
    sync_source(session, "belgrade", source)
    url = ("https://www.beograd.rs/lat/servisne-informacije/vodovod-i-kanalizacija/"
           "a116756/Kvarovi-na-vodovodnoj-mrezi-bice-otklonjeni-tokom-dana.html")
    html = (
        "<article><h1>Kvarovi na vodovodnoj mreži biće otklonjeni tokom dana</h1>"
        '<time class="story__time">19.11.2026.</time><p>Do 15.00</p>'
        "<p>Stari grad: Venizelosova 15</p></article>"
    )
    updated = replace(parse_beograd_article(html, source, url), source_html=html)
    old = replace(updated, body=updated.body.split("\n\n", 1)[1], source_html=None)
    assert capture_collected_batch(session, [old]) == (1, 0)
    item = session.scalar(select(RawItem).where(RawItem.url == url))
    assert item is not None
    raw_id = item.id
    assert before_attempt(session, raw_id, now=NOW)
    original = copy.deepcopy(after_error(session, raw_id, "StructuredOutputError", now=NOW).details)
    now = NOW + (MATERIAL_TTL if change == "expired" else timedelta(minutes=6))
    if change == "already_blocked":
        item.body = updated.body
        assert lifecycle_state(session, raw_id, now=now)["reason"] == "source_or_evidence_changed"
    if change == "different_contents":
        html = html.replace("Do 15.00", "Do 17.00")
        updated = replace(parse_beograd_article(html, source, url), source_html=html)
    assert capture_collected_batch(session, [updated]) == (1, 0)
    session.expire(item)
    if change == "bad_snapshot":
        snapshot = session.get(RawItemMediaSnapshot, raw_id)
        assert snapshot is not None
        snapshot.source_html_sha256 = "f" * 64
    sweep = sweep_materials(session, city="belgrade", now=now, raw_ids={raw_id})
    state = lifecycle_state(session, raw_id, now=now)
    assert state["deadline_at"] == original["deadline_at"]
    assert state["attempts"] == original["attempts"] == 1
    assert state["fallback_attempts"] == state["delivery_attempts"] == 0
    if change in {"date", "already_blocked"}:
        assert sweep.due_ids == (raw_id,)
        assert state["reason"] == "visible_publication_date_verified"
        assert state["fingerprints"][str(raw_id)] != original["fingerprints"][str(raw_id)]
    else:
        assert sweep.due_ids == ()
        assert state["state"] == "blocked"
    assert session.get(EditorialRun, raw_id) is None


def test_due_unsupported_repairs_free_the_slots_in_one_sweep(session):
    session.add_all([raw(2), raw(3), raw(4)])
    session.flush()
    # Two impossible repairs ahead of a possible reassessment and a technical retry.
    assert before_attempt(session, 4, now=NOW)
    after_error(session, 4, "ProviderTimeout", now=NOW)
    for raw_id, reason in enumerate((
        "source_changed_requires_review", "facts_review_failed", "selection_ungrounded_evidence",
    ), start=1):
        session.add(EditorialRun(raw_item_id=raw_id, delivery_status="pending", created_at=NOW,
            evidence={}, outcome={"status": "human_review", "reason": reason}))
    session.flush()
    initial = sweep_materials(session, city="belgrade", now=NOW)
    assert initial.due_ids == initial.blocked_ids == ()
    session.commit()
    statements = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("SELECT"):
            statements.append(statement)

    event.listen(session.bind, "before_cursor_execute", count)
    try:
        sweep = sweep_materials(session, city="belgrade", now=NOW+RETRY_DELAY)
        assert len(statements) <= 4
    finally:
        event.remove(session.bind, "before_cursor_execute", count)
    assert sweep.due_ids == (3, 4)
    assert sweep.excluded_ids == {1, 2}
    assert sweep.blocked_ids == (1, 2)
    for raw_id in (1, 2):
        state = lifecycle_state(session, raw_id, now=NOW+RETRY_DELAY)
        assert state["reason"] == "unsupported_repair" and state["closed_before_selection"]
        assert state["attempts"] == state["audit_attempts"] == state["fallback_attempts"] == 0
    old = session.get(EditorialRun, 1).outcome["_lifecycle_block"]
    assert old["previous_reason"] == "source_changed_requires_review"
    again = sweep_materials(session, city="belgrade", now=NOW+RETRY_DELAY)
    assert again.due_ids == (3, 4)
    assert set(again.blocked_ids) == {1, 2}


def test_sweep_does_not_cancel_outstanding_owner_request_for_unsupported_repair(session):
    run = editorial(session, status="human_review", reason="facts_review_failed", post=True)
    review = Submission(kind="owner_editorial_review", status="postponed",
                        payload={"raw_item_id": 1})
    session.add(review)
    session.flush()
    sweep_materials(session, city="belgrade", now=NOW)
    sweep = sweep_materials(session, city="belgrade", now=NOW+RETRY_DELAY)
    assert sweep.excluded_ids == {1} and not sweep.blocked_ids and not sweep.due_ids
    assert review.status == "postponed" and "_lifecycle_closure" not in review.payload
    assert run.outcome["status"] == "human_review"


def test_sweep_bulk_loads_5000_synthetic_items_without_n_plus_one(session):
    session.add_all(raw(raw_id) for raw_id in range(2, 5001))
    session.commit()
    statements = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("SELECT"):
            statements.append(statement)

    event.listen(session.bind, "before_cursor_execute", count)
    try:
        first = sweep_materials(session, city="belgrade", now=NOW)
        session.commit()
        assert len(first.due_ids) == 5000
        assert len(statements) <= 4
        statements.clear()
        expired = sweep_materials(session, city="belgrade", now=NOW+MATERIAL_TTL)
        session.commit()
        assert len(expired.blocked_ids) == 5000
        assert len(statements) <= 4
    finally:
        event.remove(session.bind, "before_cursor_execute", count)


@pytest.mark.parametrize(("text", "minutes"), [
    ("Koncert danas u centru.", 60),
    ("Концерт 15 декабря 2026", 60),
    ("Koncert sutra.", 360),
    ("Koncert danas. Koncert sutra.", 360),
    ("Город сообщил о планах на следующий год.", 360),
    ("Radovi u tunelu 15./16.12.2026. od 22:00 do 02:15", 195),
    ("Radovi u tunelu 15./16.12.2026. od 22:00 do 02:15\nKoncert sutra.", 360),
])
def test_media_priority_uses_last_live_event_without_changing_lifetime(session, text, minutes):
    now = datetime(2026, 12, 15, 22, tzinfo=UTC)
    source = session.get(Source, "city")
    source.ownership, source.source_type = "media", "news_media"
    item = session.get(RawItem, 1)
    item.title, item.body = "Вести", text
    item.published_at = item.ingested_at = now
    session.flush()
    sweep = sweep_materials(session, city="belgrade", now=now)
    assert sweep.first_attempt_deadlines == {1: now + timedelta(minutes=minutes)}
    assert lifecycle_state(session, 1, now=now)["deadline_at"] == (now + MATERIAL_TTL).isoformat()
    if minutes < 360:
        end = sweep.first_attempt_deadlines[1]
        assert 1 in sweep_materials(session, city="belgrade", now=end-timedelta(seconds=1)).due_ids
        assert 1 not in sweep_materials(session, city="belgrade", now=end).first_attempt_deadlines
        assert lifecycle_state(session, 1, now=end)["reason"] == "event_expired"


def test_summer_event_priority_only_applies_to_first_media_attempt(session):
    now = datetime(2026, 7, 15, 21, 15, tzinfo=UTC)
    item = session.get(RawItem, 1)
    item.title, item.body = "Концерт", "Koncert danas."
    item.published_at = item.ingested_at = now
    session.flush()
    assert sweep_materials(session, city="belgrade", now=now).first_attempt_deadlines == {
        1: now + MATERIAL_TTL,
    }
    source = session.get(Source, "city")
    source.ownership, source.source_type = "media", "news_media"
    session.flush()
    assert sweep_materials(session, city="belgrade", now=now).first_attempt_deadlines == {
        1: now + timedelta(minutes=45),
    }
    assert before_attempt(session, 1, now=now)
    assert not sweep_materials(session, city="belgrade", now=now).first_attempt_deadlines


def test_media_event_priority_survives_quota_without_advancing_retry(session):
    now = datetime(2026, 12, 15, 21, 45, tzinfo=UTC)
    source = session.get(Source, "city")
    source.ownership, source.source_type = "media", "news_media"
    item = session.get(RawItem, 1)
    item.title, item.body = "Вести", "Koncert danas."
    item.published_at = item.ingested_at = now
    session.flush()
    sweep_materials(session, city="belgrade", now=now)
    assert defer_for_quota(session, 1, now=now, seconds=600, offer_fallback=True)
    assert not sweep_materials(
        session, city="belgrade", now=now+timedelta(minutes=9),
    ).first_attempt_deadlines
    resumed = sweep_materials(session, city="belgrade", now=now+timedelta(minutes=10))
    assert resumed.resumed_media_ids == {1}
    assert resumed.first_attempt_deadlines == {1: now + timedelta(minutes=75)}
    at = now + timedelta(minutes=10)
    assert lifecycle_state(session, 1, now=at)["deadline_at"] == (now + MATERIAL_TTL).isoformat()
    for minutes_left in (65, 60, 30):
        shortlist = select_candidates(
            session, city="belgrade", since=now-timedelta(hours=1),
            until=now+timedelta(minutes=75-minutes_left), limit=30,
            first_attempt_deadlines=resumed.first_attempt_deadlines,
            prioritize_expiring=True, freshness_timezone="Europe/Belgrade",
        )
        assert shortlist["early_media_count"] == int(minutes_left > 30)
        assert shortlist["media_deadline_count"] == int(minutes_left <= 60)
        assert shortlist["media_30m_count"] == int(minutes_left <= 30)
        if minutes_left <= 60:
            assert shortlist["candidates"][0]["first_attempt_rescue"] == "media"
