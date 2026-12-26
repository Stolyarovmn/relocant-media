import copy

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from test_editorial_package import NOW, bind_context, event_payload, parse

from relocant_media.ai.models import EditorialOutcome
from relocant_media.domain.dedup import event_key
from relocant_media.services.editorial import _candidate, _document, _snapshot_member
from relocant_media.services.package_import import PackageConflictError, import_package
from relocant_media.services.policy_reassessment import (
    eligible_empty_policy_hold,
    persist_policy_reassessment,
)
from relocant_media.storage.models import Base, EditorialRun, Post, RawItem, Source


@pytest.fixture
def state():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        payload = event_payload()
        evidence = payload["evidence"]
        source = Source(id=payload["source_id"], city="belgrade", name="Город",
            url="https://example.test", source_type="official", trust=1,
            ownership="official", auto_publish=False, high_risk=False, enabled=True)
        session.add(source)
        session.flush()
        item = RawItem(id=1, source_id=source.id, external_id=payload["article_id"],
            **{k: evidence[k] for k in ("url", "title", "body")}, published_at=NOW)
        session.add(item)
        session.flush()
        doc = _document(item)
        snapshot = _snapshot_member(item, source)
        run = EditorialRun(raw_item_id=1, created_at=NOW,
            outcome={"status": "human_review", "reason": "source_auto_publish_disabled",
                     "claims": None, "draft": None, "verification": None},
            evidence={**doc.model_dump(mode="json"), "city": "belgrade",
                      "event_key": event_key(_candidate(item)), "documents": [snapshot]},
            delivery_status="pending")
        session.add(run)
        session.commit()
        payload["evidence"] = doc.model_dump(mode="json")
        payload["event"].update(event_key=event_key(_candidate(item)), documents=[snapshot])
        bind_context(payload)
        yield session, parse(payload), run, (doc,)
    engine.dispose()


def test_replace_is_explicit_audited_and_preserves_source_gate_and_creation(state):
    session, package, run, _ = state
    previous = copy.deepcopy(run.outcome)
    assert eligible_empty_policy_hold(session, 1, now=NOW)
    with pytest.raises(PackageConflictError):
        import_package(session, package, now=NOW)
    result = import_package(session, package, now=NOW, replace_empty_hold=True)
    assert result.created_at == NOW
    assert result.outcome["reason"] == "source_auto_publish_disabled"
    assert result.outcome["status"] == "human_review"
    assert result.outcome["_previous_policy_hold"]["outcome"] == previous
    assert session.scalar(select(func.count()).select_from(EditorialRun)) == 1
    assert session.scalar(select(func.count()).select_from(Post)) == 1
    assert not eligible_empty_policy_hold(session, 1, now=NOW)


@pytest.mark.parametrize("case", [
    "ok", "draft", "category", "risk", "staging", "changed", "foreign", "rejected",
    "archived", "delivered", "disabled",
])
def test_missing_brief_allows_one_fresh_complete_public_media_retry_only(state, case):
    from relocant_media.ai.models import PublicationStatus, RankingResult
    from relocant_media.services.material_lifecycle import RETRY_DELAY, sweep_materials

    session, _, run, _ = state
    item = session.get(RawItem, 1)
    source = Source(id="media_nova", city="belgrade", name="Газета", url="https://nova.rs",
                    source_type="news_media", ownership="media", high_risk=case == "risk",
                    enabled=case != "disabled", trust=1, auto_publish=True)
    session.add(source)
    session.flush()
    item.source_id = source.id
    item.url = "https://nova.rs/sport/test" if case != "foreign" else "https://example.test/foo"
    item.title = "Partizan u Evroligi"
    item.body = "Partizan je posle devetnaestog kola ostao u zoni plej-ina Evrolige."
    item.published_at_precision = "instant"
    doc = _document(item)
    run.evidence = {**doc.model_dump(mode="json"), "city": source.city,
                    "event_key": event_key(_candidate(item)),
                    "documents": [_snapshot_member(item, source)]}
    incomplete = EditorialOutcome(status=PublicationStatus.HUMAN_REVIEW,
        reason="selection_brief_missing", confidence=.9,
        ranking=RankingResult(should_process=case != "rejected", relevance=.8,
                              category="politics" if case == "category" else "sport",
                              confidence=.9, rationale="Важная местная новость"))
    run.outcome = incomplete.model_dump(mode="json")
    if case == "draft":
        run.outcome = {**run.outcome, "draft": {"title": "Уже есть текст"}}
    elif case == "archived":
        run.outcome = {**run.outcome, "_previous_policy_hold": {}}
    elif case == "changed":
        item.body += " Novo."
    elif case == "staging":
        run.staging_message_id = 12
    elif case == "delivered":
        run.delivery_status = "sent"
    session.commit()
    assert eligible_empty_policy_hold(session, 1, now=NOW) == (case == "ok")
    if case == "ok":
        sweep_materials(session, city="belgrade", now=NOW)
        sweep = sweep_materials(session, city="belgrade", now=NOW + RETRY_DELAY)
        assert 1 in sweep.due_ids and 1 not in sweep.blocked_ids
        persist_policy_reassessment(session, 1, incomplete, (doc,), now=NOW + RETRY_DELAY)
        assert not eligible_empty_policy_hold(session, 1, now=NOW + RETRY_DELAY)
        previous = run.outcome["_previous_policy_hold"]["outcome"]
        assert previous["reason"] == "selection_brief_missing"


@pytest.mark.parametrize("change", ["receipt", "sending", "draft", "package", "evidence", "old"])
def test_protected_holds_cannot_be_replaced(state, change):
    from datetime import timedelta
    session, package, run, _ = state
    now = NOW
    if change == "receipt":
        run.staging_message_id = 17
    elif change == "sending":
        run.delivery_status = "sending"
    elif change == "draft":
        run.outcome = {**run.outcome, "draft": {"title": "Защищённый"}}
    elif change == "package":
        run.outcome = {**run.outcome, "_package": {}}
    elif change == "evidence":
        run.evidence = {**run.evidence, "event_key": "b" * 64}
    else:
        now += timedelta(days=8)
    session.commit()
    assert not eligible_empty_policy_hold(session, 1, now=now)
    # Time-expired reviews also fail closed before any replacement.
    with pytest.raises(ValueError):
        import_package(session, package, now=now, replace_empty_hold=True)
    assert session.scalar(select(func.count()).select_from(Post)) == 0


@pytest.mark.parametrize("status", ["human_review", "skipped", "blocked"])
def test_nonready_assessment_closes_hold_without_post_or_repeat(state, status):
    session, package, run, documents = state
    outcome = EditorialOutcome.model_validate({**package.outcome.model_dump(),
        "status": status, "reason": "Автономная оценка"})
    result = persist_policy_reassessment(session, 1, outcome, documents, now=NOW)
    assert result.outcome["status"] == status
    assert result.outcome["_previous_policy_hold"]["outcome"]["draft"] is None
    assert not eligible_empty_policy_hold(session, 1, now=NOW)
    assert session.scalar(select(func.count()).select_from(Post)) == 0
    assert run.created_at == NOW


def test_ready_or_changed_evidence_cannot_bypass_reviewed_import(state):
    session, package, run, documents = state
    outcome = EditorialOutcome.model_validate(package.outcome.model_dump())
    with pytest.raises(ValueError, match="requires independently"):
        persist_policy_reassessment(session, 1, outcome, documents, now=NOW)
    outcome.status = "skipped"
    with pytest.raises(ValueError, match="evidence changed"):
        persist_policy_reassessment(session, 1, outcome,
            (documents[0].model_copy(update={"body": "Изменено"}),), now=NOW)
    assert run.outcome["reason"] == "source_auto_publish_disabled"


@pytest.mark.parametrize(("status", "reason", "flight", "eligible"), [
    ("human_review", "selection_ungrounded_evidence", False, True),
    ("skipped", "ranking_rejected", True, True),
    ("skipped", "ranking_rejected", False, False),
    ("human_review", "source_changed_requires_review", True, False),
])
def test_only_targeted_saved_decisions_are_reopened(state, status, reason, flight, eligible):
    session, _, run, _ = state
    item = session.get(RawItem, run.raw_item_id)
    source = session.get(Source, item.source_id)
    if flight:
        item.title = "Air Serbia obustavlja letove za Guangdžou"
        item.body = "Er Srbija povukla je iz prodaje letove između Beograda i Guangdžoua."
    run.evidence = {**_document(item).model_dump(mode="json"), "city": source.city,
                    "event_key": event_key(_candidate(item)),
                    "documents": [_snapshot_member(item, source)]}
    run.outcome = {**run.outcome, "status": status, "reason": reason}
    session.commit()
    assert eligible_empty_policy_hold(session, item.id, now=NOW) is eligible
