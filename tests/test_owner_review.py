import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from facts_check_helpers import facts_check_for
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from test_editorial_integration import prepare_service
from test_editorial_package import bind_context, package_payload, parse
from test_editorial_pipeline import FakeProvider, _claims, _ranking, _verification
from test_water_outage_scope import CITY_BODY, CITY_URL

from relocant_media.ai.channel_style import CHANNEL_STYLE_VERSION
from relocant_media.ai.gemini_process import GeminiWorkerError
from relocant_media.ai.models import EvidenceDocument, RussianDraft, SelectionBrief
from relocant_media.ai.package import EditorialPackage, canonical_json, draft_sha256
from relocant_media.ai.pipeline import EditorialPipeline
from relocant_media.collectors.base import RawItem as CollectedItem
from relocant_media.domain.city_profile import load_city_profile
from relocant_media.domain.dedup import event_key
from relocant_media.ingestion.persistence import capture_collected_batch, sync_source
from relocant_media.services.channel_delivery import APPROVED_CHANNEL_ID, deliver_reviewed
from relocant_media.services.editorial import (
    DeliveryBlockedError,
    EditorialService,
    _candidate,
    _snapshot_member,
)
from relocant_media.services.material_lifecycle import (
    MATERIAL_TTL,
    adopt_fallback_request,
    before_attempt,
    before_delivery_attempt,
    lifecycle_state,
    sweep_materials,
)
from relocant_media.services.owner_review import (
    OWNER_REVIEW_KIND,
    deliver_owner_approved,
    process_owner_actions,
    queue_owner_reviews,
    record_owner_callback,
    record_owner_reply,
    replace_pending_package,
    revise_package,
)
from relocant_media.services.owner_review_prepare import (
    pending_owner_decision_holds,
    prepare_owner_decision_holds,
)
from relocant_media.services.package_import import import_package
from relocant_media.services.policy_reassessment import eligible_policy_reassessment
from relocant_media.sources.registry import load_source_file
from relocant_media.storage.models import EditorialRun, Post, RawItem, Source, Submission
from relocant_media.storage.sqlite_schema import initialize_sqlite

NOW = datetime(2026, 10, 23, 8, tzinfo=UTC)
OWNER = 9001
OWNER_CHAT = 9001


def _package_hash(package: EditorialPackage) -> str:
    return hashlib.sha256(canonical_json(package.model_dump(mode="json")).encode()).hexdigest()


def _stored_package(run: EditorialRun) -> EditorialPackage:
    return EditorialPackage.model_validate_json(json.dumps(run.outcome["_package"]))


def _live(package: EditorialPackage) -> tuple[EvidenceDocument, ...]:
    assert package.event is not None
    return tuple(
        EvidenceDocument.model_validate(
            document.model_dump(include=set(EvidenceDocument.model_fields))
        )
        for document in package.event.documents
    )


class ReviewProvider:
    def __init__(self, revision: RussianDraft | None = None) -> None:
        self.revision = revision
        self.calls: list[str] = []

    def generate_json(self, *, task, system_instruction, prompt, response_schema):
        del system_instruction, response_schema
        self.calls.append(task)
        if task == "owner_revision":
            assert self.revision is not None
            return self.revision.model_dump_json()
        if task == "independent_facts":
            return json.dumps({
                "verdict": "approve",
                "score": 95,
                "flags": [],
                "reason": "Факты подтверждены точным источником.",
                "facts_check": facts_check_for(json.loads(prompt)["package"]),
            })
        if task == "independent_utility":
            return json.dumps({
                "verdict": "approve",
                "score": 100,
                "flags": [],
                "reason": "Материал полезен жителям Белграда.",
                "rubric": {
                    "local_relevance": 4,
                    "practical_value": 4,
                    "timeliness": 4,
                    "clarity": 4,
                },
            })
        raise AssertionError(f"unexpected AI task: {task}")


class ReviewBot:
    def __init__(self, message_id: int = 501) -> None:
        self.message_id = message_id
        self.calls: list[tuple[str, dict]] = []

    async def _call(self, method: str, payload: dict):
        self.calls.append((method, payload))
        if method == "sendMessage":
            return {"message_id": self.message_id}
        raise AssertionError(method)


class Publisher:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def publish(self, text: str) -> int:
        self.calls.append(text)
        return 777


@pytest.fixture
def engine(tmp_path, monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(tzinfo=None) if tz is None else NOW.astimezone(tz)

    # Keep review creation and validation on the same clock as the fixed source dates.
    for module in (
        "relocant_media.ai.package",
        "relocant_media.ai.independent_reviews",
        "relocant_media.services.owner_review",
        "relocant_media.services.owner_review_prepare",
    ):
        monkeypatch.setattr(f"{module}.datetime", FixedDateTime)
    monkeypatch.setenv("EDITORIAL_CHANNEL_MODE", "public")
    path = tmp_path / "owner-review.sqlite3"
    initialize_sqlite(path)
    engine = create_engine(f"sqlite:///{path}")
    yield engine
    engine.dispose()


def _store_reviewed_politics(engine, *, precision: str = "unknown") -> int:
    with Session(engine) as session:
        _, _, raw_id = prepare_service(session)
        item = session.get(RawItem, raw_id)
        source = session.get(Source, item.source_id)
        assert item is not None and source is not None
        item.published_at = NOW
        item.published_at_precision = precision
        session.commit()
        payload = package_payload()
        payload.update(
            version=2,
            policy_version="subscription-editorial-v2",
            raw_item_id=raw_id,
        )
        payload["outcome"]["ranking"]["category"] = "politics"
        payload["evidence"]["published_at"] = NOW.isoformat()
        payload["evidence"]["published_at_precision"] = precision
        payload["event"] = {
            "event_key": event_key(_candidate(item)),
            "editorial_rule_version": "belgrade-editorial-v2",
            "documents": [_snapshot_member(item, source)],
        }
        draft = parse({**payload, "reviews": payload["reviews"]}).outcome.draft
        for review in payload["reviews"]:
            review["reviewed_at"] = NOW.isoformat()
            review["draft_sha256"] = draft_sha256(draft)
        bind_context(payload)
        run = import_package(session, parse(payload), now=NOW)
        post = session.get(Post, run.post_id)
        assert post is not None and post.status == "human_review"
        return raw_id


def _owner_review_row(session: Session, raw_id: int, *, message_id: int = 501) -> Submission:
    run = session.get(EditorialRun, raw_id)
    assert run is not None
    package = _stored_package(run)
    row = Submission(
        kind=OWNER_REVIEW_KIND,
        telegram_user_id=OWNER,
        telegram_message_id=message_id,
        status="pending",
        payload={
            "city": "belgrade",
            "raw_item_id": raw_id,
            "post_id": run.post_id,
            "owner_chat_id": OWNER_CHAT,
            "package_sha256": _package_hash(package),
            "draft_sha256": draft_sha256(package.outcome.draft),
            "category": "politics",
            "version": 1,
        },
    )
    session.add(row)
    session.commit()
    return row


def test_high_risk_policy_hold_gets_two_reviews_but_stays_human_review(engine):
    with Session(engine) as session:
        service, _, raw_id = prepare_service(session, category="politics")
        item = session.get(RawItem, raw_id)
        item.published_at = NOW
        session.commit()
        run = service.prepare(raw_id)
        assert run.outcome["status"] == "human_review"
        assert run.outcome["reason"] == "policy_requires_human_review"
        assert "_package" not in run.outcome

    provider = ReviewProvider()
    result = prepare_owner_decision_holds(engine, provider, _live, now=NOW)

    assert result == {"prepared": 1, "blocked": 0}
    assert provider.calls == ["independent_facts", "independent_utility"]
    with Session(engine) as session:
        run = session.get(EditorialRun, raw_id)
        post = session.get(Post, run.post_id)
        package = _stored_package(run)
        assert run.outcome["status"] == "human_review"
        assert run.outcome["reason"] == "package_requires_review"
        assert post.status == "human_review"
        assert {review.role for review in package.reviews} == {"facts", "utility"}
        assert all(review.verdict == "approve" for review in package.reviews)


def test_selected_utility_hold_gets_map_and_two_reviews_before_owner_decision(engine):
    source = load_source_file(Path("cities/belgrade/sources/city_beograd_news.yaml"))
    source = source.model_copy(update={"policy": source.policy.model_copy(
        update={"auto_publish": False},
    )})
    body = CITY_BODY.replace("13. novembra 2026.", "23. oktobra 2026.")
    document = EvidenceDocument(source_id=source.id, url=CITY_URL, title="Planirani radovi",
                                body=body, published_at=NOW)
    profile = load_city_profile("belgrade")
    citation = {"source_id": source.id, "url": document.url, "quote": body}
    selection = SelectionBrief(
        policy_version=profile.policy_version, profile_sha256=profile.sha256,
        audience="Жители Вождоваца", benefit="Успеть запастись водой",
        novelty="Вода пропадёт на конкретной улице", why_now="Работы пройдут 23 октября",
        rubric_id="city_changes", locality="city", value_kind="action",
        evidence_refs=[citation],
    )
    claims = _claims().model_dump()
    claims["claims"][0]["citations"] = [citation]
    claims["claims"][0]["text"] = "Voda će nestati u Ulici kralja Bodina."
    provider = FakeProvider({
        "rank": _ranking().model_copy(update={"selection": selection}),
        "claims": type(_claims()).model_validate(claims),
        "verify": _verification(),
        "draft": RussianDraft(
            title="На улице Краля Бодина отключат воду",
            body="23 октября воду отключат с 8:30 до 18:00 между Видской и Крушевацкой.",
            claim_ids=("c1",),
        ),
    })
    with Session(engine) as session:
        sync_source(session, "belgrade", source)
        capture_collected_batch(session, [
            CollectedItem(**document.model_dump(), external_id="water-outage",
                          source_html=f"<article><p>{body}</p></article>"),
        ])
        session.commit()
        raw_id = session.scalar(select(RawItem.id))
        service = EditorialService(session, EditorialPipeline(provider, city_profile=profile))
        assert service.prepare(raw_id).outcome["status"] == "human_review"

    reviewer = ReviewProvider()
    assert prepare_owner_decision_holds(engine, reviewer, _live, now=NOW) == {
        "prepared": 1, "blocked": 0,
    }
    assert reviewer.calls == ["independent_facts", "independent_utility"]
    with Session(engine) as session:
        run = session.get(EditorialRun, raw_id)
        package = _stored_package(run)
        assert run.outcome["status"] == "human_review"
        assert package.presentation.native_map["point"]["mode"] == "utility_map_review"
        assert "Kruševačke" in package.presentation.native_map["message_html"]
        assert "#Коммуналка" in session.get(Post, run.post_id).body
        from relocant_media.ai.package import context_sha256
        from relocant_media.domain.map_links import map_event_id
        from relocant_media.ops.map_republication import Request, prepare, validate_gpt_scope

        post = session.get(Post, run.post_id)
        post.telegram_message_id = 97
        post.published_at = NOW
        run.delivery_status = "sent"
        run.outcome = {**run.outcome, "_rich_delivery": {
            "state": "sent", "message_ids": [97],
            "message_html_sha256": package.presentation.native_map["message_html_sha256"],
        }}
        session.flush()
        request = Request(message_id=97, event_id=map_event_id(document.url))
        candidate = prepare(session, request)
        assert candidate.outcome.draft == package.outcome.draft
        assert all(review.verdict == "hold" for review in candidate.reviews)
        scope = {"version": 1, "created_at": NOW.isoformat(),
                 "request": request.model_dump(mode="json"),
                 "context_sha256": context_sha256(candidate),
                 "package": candidate.model_dump(mode="json", exclude={"reviews"})}
        validate_gpt_scope(scope, request, candidate, now=NOW)
        with pytest.raises(ValueError, match="current republication"):
            validate_gpt_scope(scope, request, candidate, now=NOW + timedelta(hours=5))
        with pytest.raises(ValueError, match="current republication"):
            validate_gpt_scope({**scope, "package": {}}, request, candidate, now=NOW)


def _undecided_event_hold(
    engine, *, reason="source_auto_publish_disabled", age=timedelta(0),
    ownership="official", category="events", guide=False,
):
    """A fresh, drafted item the editorial could not decide on its own."""
    with Session(engine) as session:
        service, _, raw_id = prepare_service(session, category=category)
        item = session.get(RawItem, raw_id)
        source = session.get(Source, item.source_id)
        item.published_at = None if guide else NOW - age
        if guide:
            # Evergreen guide: no publication date, valid from the day its text was first seen.
            source.source_type = "official_guide"
            item.ingested_at = NOW - age
        source.auto_publish = False
        source.ownership = ownership
        session.commit()
        run = service.prepare(raw_id)
        assert run.outcome["status"] == "human_review"
        assert run.outcome["reason"] in {
            "source_auto_publish_disabled", "policy_requires_human_review",
        }
        if reason != "source_auto_publish_disabled":
            run.outcome = {**run.outcome, "reason": reason}
            session.commit()
        return raw_id


def _manual_draft(engine, reason, ownership="official"):
    with Session(engine) as session:
        service, _, raw_id = prepare_service(session, category="city")
        item = session.get(RawItem, raw_id)
        item.published_at = NOW
        source = session.get(Source, item.source_id)
        source.auto_publish = True
        source.ownership = ownership
        sensitive = reason == "sensitive_topic_requires_human_review"
        if sensitive:
            item.title = "Servisna informacija za školu: dečak iz Zemuna"
        session.commit()
        run = service.prepare(raw_id)
        if sensitive:
            assert run.outcome["status"] == "human_review" and run.outcome["reason"] == reason
        run.outcome = {**run.outcome, "status": "human_review", "reason": reason}
        session.get(Post, run.post_id).status = "human_review"
        session.commit()
    return raw_id


def _reserve_draft(engine):
    from relocant_media.services.material_lifecycle import _read_record

    with Session(engine) as session:
        service, provider, raw_id = prepare_service(session, category="city")
        sync_source(session, "belgrade", load_source_file(
            Path("cities/belgrade/sources/media_nova.yaml")))
        item = session.get(RawItem, raw_id)
        item.source_id, item.url = "media_nova", "https://nova.rs/vesti/grad/primer/"
        item.published_at, item.published_at_precision = NOW, "instant"
        claims = _claims().model_dump()
        claims["claims"][0]["citations"][0].update(source_id=item.source_id, url=item.url)
        provider._responses["claims"] = type(_claims()).model_validate(claims)
        session.commit()
        run = service.prepare(raw_id)
        run.outcome = {**run.outcome, "status": "human_review",
                       "reason": "policy_requires_human_review"}
        session.get(Post, run.post_id).status = "human_review"
        session.commit()
        assert lifecycle_state(session, raw_id, now=NOW)["next_action"] == "owner_prepare"
        record = _read_record(session, raw_id)
        record.details = {**record.details, "fallback_attempts": 1, "attempt_kind": "fallback"}
        session.commit()
    return raw_id


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["edit", "timeout", "decision", "mismatch"])
async def test_checked_late_source_updates_one_owner_message(engine, mode):
    from relocant_media.services.material_lifecycle import _read_record

    class StoryBot(ReviewBot):
        async def _call(self, method, payload):
            self.calls.append((method, payload))
            if method == "editMessageText":
                if mode == "timeout":
                    raise TimeoutError
                if mode == "mismatch":
                    return {"message_id": 502}
            return {"message_id": 501}

    bot = StoryBot()
    args = dict(owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True)
    previous = None
    for order, (source_id, host, title, body) in enumerate((
        ("media_nova", "nova.rs", "Nove cene goriva",
         "Evrodizel košta 221 dinar, benzin 181 dinar. Cene važe od petka."),
        ("media_danas", "danas.rs", "Pojeftinilo gorivo na pumpama",
         "Litar evrodizela je 221 dinar, a benzina 181 dinar. Akcize su niže."),
    )):
        with Session(engine) as session:
            service, provider, first_id = prepare_service(session, category="city")
            sync_source(session, "belgrade", load_source_file(
                Path(f"cities/belgrade/sources/{source_id}.yaml")))
            if not order:
                item = session.get(RawItem, first_id)
            else:
                item = RawItem(external_id="another", title=title, body=body, ingested_at=NOW)
                session.add(item)
            item.title, item.body = title, body
            item.source_id, item.url = source_id, f"https://{host}/vesti/proba/"
            item.published_at, item.published_at_precision = NOW, "instant"
            session.commit()
            raw_id = item.id
            sweep_materials(session, city="belgrade", now=NOW)
            if order:
                assert _read_record(session, raw_id).details["media_prior_review"] == previous
            session.commit()
            claims = _claims(body).model_dump()
            claims["claims"][0]["text"] = body
            claims["claims"][0]["citations"][0].update(source_id=source_id, url=item.url)
            provider._responses["claims"] = type(_claims()).model_validate(claims)
            provider._responses["draft"] = RussianDraft(
                title="Новые цены на топливо", claim_ids=("c1",),
                body="Литр дизеля стоит 221 динар, бензина — 181 динар."
                     + (" Акцизы снизили." if order else " Цены действуют с пятницы."))
            run = service.prepare(raw_id)
            assert len(run.evidence["documents"]) == order + 1
            if order:
                assert run.outcome["status"] == "human_review"
                assert run.outcome["reason"] == "policy_requires_human_review"
            else:
                run.outcome = {**run.outcome, "status": "human_review",
                               "reason": "policy_requires_human_review"}
                session.get(Post, run.post_id).status = "human_review"
            session.commit()
            assert lifecycle_state(session, raw_id, now=NOW)["next_action"] == "owner_prepare"
            session.commit()
        result = prepare_owner_decision_holds(engine, ReviewProvider(), _live, now=NOW)
        assert result["prepared"] == 1
        with Session(engine) as session:
            sweep_materials(session, city="belgrade", now=NOW)
            if order and mode == "decision":
                session.get(Submission, previous).status = "approved"
            session.commit()
        await queue_owner_reviews(engine, bot, **args)
        if not order:
            with Session(engine) as session:
                previous = session.scalar(select(Submission.id))
                assert previous
    await queue_owner_reviews(engine, bot, **args)
    with Session(engine) as session:
        rows = list(session.scalars(select(Submission).order_by(Submission.id)))
        if mode == "decision":
            assert [r.status for r in rows] == ["approved"]
            assert len(bot.calls) == 1
            return
        assert [call[0] for call in bot.calls] == ["sendMessage", "editMessageText"]
        assert bot.calls[1][1]["message_id"] == 501
        edited = bot.calls[1][1]
        assert len(edited["entities"]) == 2 and "Акцизы" in edited["text"]
        for entity in edited["entities"]:
            offset, length = entity["offset"] * 2, entity["length"] * 2
            label = edited["text"].encode("utf-16-le")[offset:offset + length].decode("utf-16-le")
            assert label.lower() + ".rs" in entity["url"]
        if mode != "edit":
            assert [r.status for r in rows] == ["send_uncertain", "send_uncertain"]
            return
        assert [r.status for r in rows] == ["story_replaced", "pending"]
        assert rows[0].telegram_message_id == rows[1].telegram_message_id == 501
        def decide(row):
            return record_owner_callback(session, {
                "from": {"id": OWNER}, "data": f"or:publish:{row.id}",
                "message": {"chat": {"id": OWNER_CHAT}, "message_id": 501}},
                owner_user_id=OWNER, owner_chat_id=OWNER_CHAT)
        stale = decide(rows[0])
        assert not stale.accepted and stale.clear_message_id is None
        assert decide(rows[1]).accepted


def test_reserve_reviews_only_its_own_public_draft_and_never_grants_approval(engine):
    raw_id = _reserve_draft(engine)
    provider = ReviewProvider()
    assert prepare_owner_decision_holds(
        engine, provider, _live, now=NOW, reserve_raw_id=raw_id + 1,
    ) == {"prepared": 0, "blocked": 0}
    assert not provider.calls
    events = []
    result = prepare_owner_decision_holds(
        engine, provider, _live, now=NOW, reserve_raw_id=raw_id, audit=events.append,
    )
    assert result == {"prepared": 1, "blocked": 0}, (provider.calls, events[-1])
    assert provider.calls[-2:] == ["independent_facts", "independent_utility"]
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=NOW)
        assert state["next_action"] == "owner_approval" and state["owner_prepare_attempts"] == 1
        run = session.get(EditorialRun, raw_id)
        assert run.outcome["status"] == session.get(Post, run.post_id).status == "human_review"
        assert not session.scalar(select(func.count()).select_from(Submission))
        assert not before_delivery_attempt(session, raw_id, now=NOW, channel="owner")


@pytest.mark.parametrize("case", [
    "reader", "other_doc", "unregistered", "changed", "attempted", "primary", "deadline",
])
def test_ineligible_draft_does_not_consume_an_owner_attempt_or_reserve(engine, case):
    from relocant_media.services.material_lifecycle import _read_record

    raw_id = _reserve_draft(engine)
    with Session(engine) as session, session.begin():
        record = _read_record(session, raw_id)
        run = session.get(EditorialRun, raw_id)
        if case == "reader":
            run.outcome = {**run.outcome, "_reader_submission_id": 502}
        elif case == "other_doc":
            run.evidence = {**run.evidence, "documents": run.evidence["documents"] * 2}
        elif case == "unregistered":
            session.get(Source, "media_nova").url = "https://unknown.example/"
        elif case == "changed":
            run.evidence = {**run.evidence, "body": "Другая версия"}
        elif case == "deadline":
            deadline = (NOW + timedelta(minutes=4)).isoformat()
            record.details = {**record.details, "deadline_at": deadline,
                              "next_attempt_at": deadline}
        elif case == "attempted":
            record.details = {**record.details, "owner_prepare_attempts": 1,
                              "owner_prepare_after": NOW.isoformat()}
        else:
            record.details = {**record.details, "attempt_kind": "primary"}
    provider = ReviewProvider()
    assert prepare_owner_decision_holds(
        engine, provider, _live, now=NOW, reserve_raw_id=raw_id,
    ) == {"prepared": 0, "blocked": 0}
    assert not provider.calls
    with Session(engine) as session:
        state = _read_record(session, raw_id).details
        assert state.get("owner_prepare_attempts", 0) == int(case == "attempted")


@pytest.mark.parametrize("case", [
    "available", "short_pause", "spent", "queue", "resumed", "unfinished", "missing", "error",
    "middle", "overlap", "gap", "duplicate", "unfinished_tail",
])
def test_only_full_completed_reserve_with_spare_calls_can_prepare_a_draft(
    engine, tmp_path, monkeypatch, case,
):
    from relocant_media.ai.openai_responses import OpenAIResponsesProvider
    from relocant_media.ops import hosted_gpt_fallback, server_cycle
    from relocant_media.services import owner_review_prepare

    raw_id = _reserve_draft(engine)
    initial = 19 if case == "spent" else 9
    reviewer = ReviewProvider()

    def run(*args, **kwargs):
        reserve = kwargs["can_start"].__self__
        reserve.calls = initial
        if case == "missing":
            kwargs["selection"].decisions[raw_id + 1] = "deadline"
        candidate = {
            "raw_item_id": raw_id, "status": "human_review",
            "reason": "policy_requires_human_review", "call_offset": 0, "call_count": initial,
            "lifecycle_state": "waiting",
            "lifecycle_reason": "waiting_for_owner_review_preparation",
            "settled_for_queue": case != "unfinished",
        }
        if case not in ("middle", "overlap", "gap", "duplicate", "unfinished_tail"):
            return {"status": "processed", "materials": [candidate]}
        # №25113. После черновика остаётся решение о четвёртой теме.
        done = {"status": "skipped", "reason": "ranking_rejected", "lifecycle_state": "blocked",
                "settled_for_queue": True, "call_count": 1}
        candidate.update(call_offset=2, call_count=initial-3)
        return {"status": "processed", "materials": [
            {**done, "raw_item_id": raw_id+1, "call_offset": 0},
            {**done, "raw_item_id": raw_id+2, "call_offset": 1}, candidate,
            {**done, "raw_item_id": raw_id if case == "duplicate" else raw_id+3,
             "call_offset": initial-1 + {"overlap": -1, "gap": 1}.get(case, 0),
             "settled_for_queue": case != "unfinished_tail"},
        ]}

    def generate(self, **kwargs):
        self.calls += 1
        if case == "error":
            raise ValueError("Сбой проверки")
        return reviewer.generate_json(**kwargs)

    monkeypatch.setattr(server_cycle, "datetime", owner_review_prepare.datetime)
    monkeypatch.setattr(server_cycle, "fetch_documents", _live)
    monkeypatch.setattr(hosted_gpt_fallback, "run_hosted_fallback", run)
    monkeypatch.setattr(OpenAIResponsesProvider, "generate_json", generate)
    report = server_cycle._process_hosted_gpt(
        engine, 1, tmp_path, "test-key", current_only=case == "queue",
        resume_ids=frozenset({raw_id}) if case == "resumed" else None,
        owner_cooldown=lambda: 1800 if case == "short_pause" else 26005,
    )
    row = next(r for r in report["materials"] if r["raw_item_id"] == raw_id)
    assert report["status"] == "processed" and row["status"] == "human_review"
    assert sum(r["call_count"] for r in report["materials"]) == initial
    assert report["model_calls"] == initial + report.get("owner_review_calls", 0)
    if case in ("available", "middle"):
        from relocant_media.ops.queue_cadence import _reserve_tasks, settled_reserve

        assert row["owner_review_offset"] == initial
        assert report["owner_review_calls"] == len(reviewer.calls) >= 2
        assert row["lifecycle_reason"] == "waiting_for_owner_approval"
        assert row["reason"] == "package_requires_review"
        tasks = ["rank"] * initial
        end = row["call_offset"] + row["call_count"]
        tasks[end-3:end] = ["claims", "verify", "draft"]
        calls = [{"provider": "openai", "status": "completed", "task": task}
                 for task in tasks + reviewer.calls]
        grouped = _reserve_tasks(report, calls)
        assert grouped[raw_id][row["call_count"]:] == reviewer.calls
        for other in report["materials"]:
            if other is not row:
                other["lifecycle_reason"] = "fallback_editorial_rejection"
        full = {"run_id": 1, "hosted_gpt_fallback": report}
        assert settled_reserve(full, calls) == [1, len(calls)]
        if case == "middle":
            assert grouped[raw_id+3] == ["rank"]
        assert not _reserve_tasks({**report, "owner_review_calls": 1}, calls)
        assert not _reserve_tasks(report, calls[:-1] + [{**calls[-1], "task": "rank"}])
        row["owner_review_offset"] -= 1
        assert not _reserve_tasks(report, calls)
        assert settled_reserve(full, calls) is None
    else:
        assert row["lifecycle_reason"] == "waiting_for_owner_review_preparation"
        assert report.get("owner_review_calls", 0) == int(case == "error")
        assert not reviewer.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    "policy_requires_human_review", "sensitive_topic_requires_human_review", "borderline_relevance",
])
async def test_manual_draft_survives_sweeps_and_needs_a_new_decision_after_revision(engine, reason):
    raw_id = _manual_draft(engine, reason)
    with Session(engine) as session:
        first = lifecycle_state(session, raw_id, now=NOW)
        assert first["next_action"] == "owner_prepare"
        session.commit()
    bot = ReviewBot()
    opts = dict(owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True)
    assert (await queue_owner_reviews(engine, bot, **opts))["queued"] == 0
    provider = ReviewProvider()
    assert prepare_owner_decision_holds(engine, provider, _live, now=NOW)["prepared"] == 1
    assert provider.calls == ["independent_facts", "independent_utility"]
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=NOW)
        assert state["next_action"] == "owner_approval"
        assert not eligible_policy_reassessment(session, raw_id, now=NOW)
        session.commit()
    assert (await queue_owner_reviews(engine, bot, **opts))["queued"] == 1
    later = NOW + timedelta(minutes=12)
    with Session(engine) as session:
        sweep = sweep_materials(session, city="belgrade", now=later)
        assert raw_id in sweep.excluded_ids
        assert not (sweep.due_ids or sweep.fallback_ids or sweep.rejection_audit_ids)
        assert not before_attempt(session, raw_id, now=later)
        assert not adopt_fallback_request(session, raw_id, now=later)
        assert not before_delivery_attempt(session, raw_id, now=later)
        assert not before_delivery_attempt(session, raw_id, now=later, channel="owner")
        review = session.scalar(select(Submission).where(Submission.kind == OWNER_REVIEW_KIND))
        assert review.status == "pending"
        review.status = "revision_requested"
        run = session.get(EditorialRun, raw_id)
        current = _stored_package(run)
        session.commit()
        version = RussianDraft(title="Отключение воды на Звездаре",
            body="Часть Звездары останется без воды с 08:00 до 18:00.", claim_ids=("c1",))
        revised = revise_package(current, ReviewProvider(version), _live, "Сократи заголовок.")
        replace_pending_package(session, review, revised)
        assert run.outcome["_owner_reason"] == reason
        assert run.outcome["status"] == session.get(Post, run.post_id).status == "human_review"
        assert run.outcome["reason"] == "package_requires_review"
        assert lifecycle_state(session, raw_id, now=later)["next_action"] == "owner_approval"
        assert not before_delivery_attempt(session, raw_id, now=later)
        assert not eligible_policy_reassessment(session, raw_id, now=later)
        assert review.status == "superseded"
    assert (await queue_owner_reviews(engine, bot, **opts))["queued"] == 1
    assert (await queue_owner_reviews(engine, bot, **opts))["queued"] == 0
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=later)
        assert state["deadline_at"] == first["deadline_at"]
        assert state["fallback_attempts"] == state["attempts"] == 0
        assert state["owner_prepare_attempts"] == 1
        assert lifecycle_state(session, raw_id, now=NOW+MATERIAL_TTL)["state"] == "blocked"


@pytest.mark.asyncio
async def test_official_manual_draft_with_independent_risk_still_needs_exact_approval(engine):
    raw_id = _manual_draft(engine, "sensitive_topic_requires_human_review")
    with Session(engine) as session:
        assert lifecycle_state(session, raw_id, now=NOW)["next_action"] == "owner_prepare"
        session.commit()

    class SensitiveProvider(ReviewProvider):
        def generate_json(self, **kwargs):
            output = super().generate_json(**kwargs)
            if kwargs["task"] != "independent_facts":
                return output
            review = json.loads(output)
            review["facts_check"].update(publication_scope="sensitive_substance",
                                         scope_claim_ids=["c1"])
            return json.dumps(review)

    assert prepare_owner_decision_holds(engine, SensitiveProvider(), _live, now=NOW) == {
        "prepared": 1, "blocked": 0,
    }
    with Session(engine) as session:
        assert lifecycle_state(session, raw_id, now=NOW)["next_action"] == "owner_approval"
        assert not before_delivery_attempt(session, raw_id, now=NOW)
        assert not before_delivery_attempt(session, raw_id, now=NOW, channel="owner")
        session.commit()
    result = await queue_owner_reviews(
        engine, ReviewBot(), owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True,
    )
    assert result["queued"] == 1
    with Session(engine) as session:
        review = session.scalar(select(Submission).where(Submission.kind == OWNER_REVIEW_KIND))
        assert review.status == "pending"
        review.status = "approved"
        package_sha = review.payload["package_sha256"]
        review.payload = {**review.payload, "package_sha256": "0"*64}
        assert not before_delivery_attempt(session, raw_id, now=NOW, channel="owner")
        review.payload = {**review.payload, "package_sha256": package_sha}
        assert not before_delivery_attempt(session, raw_id, now=NOW)
        assert lifecycle_state(session, raw_id, now=NOW)["next_action"] == "owner_delivery"


def test_sensitive_draft_from_media_cannot_reach_owner_without_official_source(engine):
    raw_id = _manual_draft(engine, "sensitive_topic_requires_human_review", ownership="media")
    with Session(engine) as session:
        assert lifecycle_state(session, raw_id, now=NOW)["next_action"] == "owner_prepare"
        session.commit()
    provider = ReviewProvider()
    audit = []
    assert prepare_owner_decision_holds(engine, provider, _live, now=NOW, audit=audit.append) == {
        "prepared": 0, "blocked": 1,
    }
    assert audit[-1]["error_detail"] == "official_evidence_required"
    assert provider.calls == []
    later = NOW + timedelta(minutes=35)
    assert not pending_owner_decision_holds(engine, now=later)
    assert prepare_owner_decision_holds(engine, provider, _live, now=later) == {
        "prepared": 0, "blocked": 0,
    }
    with Session(engine) as session:
        assert lifecycle_state(session, raw_id, now=later)["owner_prepare_attempts"] == 1
        assert "_package" not in session.get(EditorialRun, raw_id).outcome
        assert not before_delivery_attempt(session, raw_id, now=later)


def _sensitive_public_story(engine, text):
    with Session(engine) as session:
        service, provider, raw_id = prepare_service(session, category="culture")
        sync_source(session, "belgrade", load_source_file(
            Path("cities/belgrade/sources/media_nova.yaml")))
        item = session.get(RawItem, raw_id)
        item.source_id, item.url = "media_nova", "https://nova.rs/vesti/grad/primer/"
        item.title = "Izložba u muzeju grada Beograda kod Kalemegdana"
        item.body = text
        item.published_at, item.published_at_precision = NOW, "instant"
        claims = _claims(text).model_dump()
        claims["claims"][0]["citations"][0].update(source_id=item.source_id, url=item.url)
        claims["claims"][0]["text"] = "В городском музее открылась выставка."
        provider._responses["claims"] = type(_claims()).model_validate(claims)
        provider._responses["draft"] = RussianDraft(
            title="В музее Белграда открылась выставка",
            body="В городском музее у Калемегдана открылась выставка.", claim_ids=("c1",))
        session.commit()
        run = service.prepare(raw_id)
        assert run.outcome["reason"] == "sensitive_topic_requires_human_review"
        assert lifecycle_state(session, raw_id, now=NOW)["next_action"] == "owner_prepare"
        session.commit()
        return raw_id


@pytest.mark.parametrize("case", ["valid", "different", "changed", "disabled", "unregistered"])
def test_late_matching_official_source_allows_live_checks_only(engine, case):
    text = "U muzeju je otvorena izložba o umetniku koji je preminuo u Beogradu."
    key = _sensitive_public_story(engine, text)
    provider = ReviewProvider()
    assert prepare_owner_decision_holds(engine, provider, _live, now=NOW)["blocked"] == 1
    later = NOW + timedelta(minutes=5)
    assert pending_owner_decision_holds(engine, now=later) == []
    with Session(engine) as session, session.begin():
        row = session.get(RawItem, key)
        assert lifecycle_state(session, key, now=later)["owner_prepare_attempts"] == 1
        city = session.get(Source, "city_beograd_news")
        if case == "disabled":
            city.enabled = False
        if case == "changed":
            row.body += " Nova informacija."
        session.add(RawItem(source_id=city.id, external_id="supplement",
                            url=("https://other.example/vesti/" if case == "unregistered"
                                 else "https://www.beograd.rs/lat/vesti/12345/"),
                            title=row.title, body=text.replace("umetniku", "piscu")
                            if case == "different" else text, published_at=later,
                            published_at_precision="instant", ingested_at=later))
    result = prepare_owner_decision_holds(engine, provider, _live, now=later)
    if case != "valid":
        assert not provider.calls and result["prepared"] == 0
        return
    assert result == {"prepared": 1, "blocked": 0}
    with Session(engine) as session:
        run = session.get(EditorialRun, key)
        assert [d["ownership"] for d in run.evidence["documents"]] == ["media", "official"]
        assert run.outcome["_package"]["event"]["documents"] == run.evidence["documents"]
        assert lifecycle_state(session, key, now=later)["next_action"] == "owner_approval"
        assert not before_delivery_attempt(session, key, now=later)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "Izložba govori o umetnici koja je preminula 14. septembra 1487. godine.",
    "Na izložbi su predstavljena stara imena za dečake i njihova značenja.",
    "Izložba je posvećena književnici. Preminula je u Beogradu 5. aprila 1958. godine.",
    "Prikazana je istorija grada. Tito je preminuo 1980. godine.",
    "Nova knjiga u prodaji. Glavni junak ove bajke je dečak Lumen. Lumen je heroj priče.",
])
async def test_cultural_reference_goes_to_owner_only_after_independent_review(engine, text):
    key = _sensitive_public_story(engine, text)
    provider = ReviewProvider()
    assert prepare_owner_decision_holds(engine, provider, _live, now=NOW)["prepared"] == 1
    # Тестовый провайдер возвращает полную схему на запрос сокращённой.
    assert provider.calls == ["independent_facts", "independent_facts", "independent_utility"]
    with Session(engine) as session:
        assert lifecycle_state(session, key, now=NOW)["next_action"] == "owner_approval"
        assert not before_delivery_attempt(session, key, now=NOW)
    result = await queue_owner_reviews(
        engine, ReviewBot(), owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True,
    )
    assert result["queued"] == 1


@pytest.mark.parametrize("suffix", [
    " Dečak Marko je nestao.", " U pitanju je istinita priča.", " Ima 11 godina.",
    " Autor govori o nasilju.", " Dečak Lumen je nestao.",
])
def test_fictional_character_never_clears_other_risk(suffix):
    from relocant_media.services.owner_evidence import cultural_reference

    story = "Nova knjiga. Glavni junak ove bajke je dečak Lumen. Lumen je heroj priče."
    assert not cultural_reference("culture", [story + suffix], "Новая книга.")
    assert not cultural_reference("culture", [story], "Пропал мальчик.")
    assert not cultural_reference("culture", [story.replace("Lumen je", "Petar je")],
                                  "Вышла книга.")
    assert not cultural_reference("culture", story.split(" je dečak ")[:1] + ["dečak Lumen"],
                                  "Вышла книга.")


@pytest.mark.parametrize("suffix", [
    "Juče je preminula jedna osoba.", "Preminuo je 2026. godine.",
    "Dečak je nestao.", "Progovorila je o nasilju.", "Preminuo je u Beogradu.",
    "Preminula je juče. Rođena je 1958. godine.",
])
def test_background_year_does_not_clear_other_sensitive_facts(suffix):
    from relocant_media.services.owner_evidence import cultural_reference

    background = "Preminula je u Beogradu 5. aprila 1958. godine."
    assert not cultural_reference("culture", [background, suffix], "Открылась выставка.")
    assert not cultural_reference("culture", [background], "Она умерла 5 апреля 1958 года.")
    assert not cultural_reference("city", [background], "Открылась выставка.")


@pytest.mark.parametrize("other", [
    "Juče je preminula jedna osoba.", "Preminula 14. septembra 2026. godine.",
    "Izložba o nestalom detetu, dečak je nestao.", "Deca su trpela nasilje.",
])
def test_cultural_reference_does_not_cancel_other_sensitive_signals(engine, other):
    text = "Kraljica je preminula 14. septembra 1487. godine. " + other
    _sensitive_public_story(engine, text)
    provider = ReviewProvider()
    assert prepare_owner_decision_holds(engine, provider, _live, now=NOW)["blocked"] == 1
    assert not provider.calls


def test_historical_date_cannot_overrule_independent_sensitive_decision(engine):
    key = _sensitive_public_story(
        engine, "Izložba govori o umetnici koja je preminula 14. septembra 1487. godine.")

    class SensitiveProvider(ReviewProvider):
        def generate_json(self, **kwargs):
            output = super().generate_json(**kwargs)
            if kwargs["task"] != "independent_facts":
                return output
            review = json.loads(output)
            review["facts_check"].update(publication_scope="sensitive_substance",
                                         scope_claim_ids=["c1"])
            return json.dumps(review)

    assert prepare_owner_decision_holds(engine, SensitiveProvider(), _live, now=NOW) == {
        "prepared": 0, "blocked": 1}
    with Session(engine) as session:
        assert "_package" not in session.get(EditorialRun, key).outcome
        assert not before_delivery_attempt(session, key, now=NOW)


def test_owner_cooldown_does_not_spend_a_review_attempt(engine):
    raw_id = _manual_draft(engine, "policy_requires_human_review")
    with Session(engine) as session:
        assert lifecycle_state(session, raw_id, now=NOW)["next_action"] == "owner_prepare"
        session.commit()
    provider = ReviewProvider()
    assert prepare_owner_decision_holds(
        engine, provider, _live, now=NOW, cooldown_remaining=lambda: 30,
    ) == {"prepared": 0, "blocked": 0}
    assert provider.calls == []
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=NOW)
        assert not state.get("owner_prepare_attempts") and not state.get("owner_prepare_after")
        assert "_package" not in session.get(EditorialRun, raw_id).outcome
    later = NOW + timedelta(minutes=5)
    assert prepare_owner_decision_holds(
        engine, provider, _live, now=later, cooldown_remaining=lambda: 0,
    ) == {"prepared": 1, "blocked": 0}
    assert provider.calls == ["independent_facts", "independent_utility"]
    with Session(engine) as session:
        assert lifecycle_state(session, raw_id, now=later)["owner_prepare_attempts"] == 1
        assert session.get(EditorialRun, raw_id).outcome["status"] == "human_review"
        assert session.scalar(select(func.count()).select_from(Submission)) == 0


def _two_owner_drafts(engine):
    first = _manual_draft(engine, "policy_requires_human_review")
    with Session(engine) as session:
        row = session.get(RawItem, first)
        run = session.get(EditorialRun, first)
        post = session.get(Post, run.post_id)
        another = RawItem(source_id=row.source_id, external_id="another", url=row.url + "?v=2",
                          title="Другой район", body=row.body, published_at=NOW)
        draft = Post(city=post.city, category=post.category, status=post.status,
                     title=post.title, body=post.body, confidence=post.confidence)
        session.add_all([another, draft])
        session.flush()
        second = another.id
        session.add(EditorialRun(raw_item_id=second, outcome=run.outcome, evidence=run.evidence,
                                 post_id=draft.id))
        session.flush()
        for raw_id in (first, second):
            assert lifecycle_state(session, raw_id, now=NOW)["next_action"] == "owner_prepare"
        session.commit()
    assert pending_owner_decision_holds(engine, now=NOW) == [first, second]
    return first, second


def test_preparation_uses_remaining_deadline_before_arrival_order(engine):
    from relocant_media.services.material_lifecycle import _read_record

    first, second = _two_owner_drafts(engine)
    with Session(engine) as session, session.begin():
        record = _read_record(session, second)
        end = (NOW + timedelta(minutes=19)).isoformat()
        record.details = {**record.details, "deadline_at": end, "next_attempt_at": end}
    assert pending_owner_decision_holds(engine, now=NOW) == [second, first]


def test_sensitive_draft_without_official_source_does_not_displace_other_drafts(engine):
    first, second = _two_owner_drafts(engine)
    with Session(engine) as session:
        run = session.get(EditorialRun, first)
        run.outcome = {**run.outcome, "reason": "sensitive_topic_requires_human_review"}
        session.commit()
        assert pending_owner_decision_holds(engine, now=NOW) == [first, second]
        run.evidence = {**run.evidence, "documents": [
            {**doc, "ownership": "media"} for doc in run.evidence["documents"]]}
        session.commit()
    assert pending_owner_decision_holds(engine, now=NOW) == [second, first]
    prepare_owner_decision_holds(engine, ReviewProvider(), _live, now=NOW, limit=1)
    with Session(engine) as session:
        assert not lifecycle_state(session, first, now=NOW).get("owner_prepare_attempts")
        assert lifecycle_state(session, second, now=NOW)["owner_prepare_attempts"] == 1


@pytest.mark.parametrize("delay", [0, 60])
def test_owner_preparation_checks_remaining_delay_between_drafts(engine, delay):
    first, second = _two_owner_drafts(engine)

    class Limited(ReviewProvider):
        remaining = 0

        def generate_json(self, **kwargs):
            if kwargs["task"] == "independent_utility":
                self.remaining = delay
                error = GeminiWorkerError("GeminiHTTPRejected")
                error.phase = "http_error_429"
                raise error
            return super().generate_json(**kwargs)

    provider = Limited()
    result = prepare_owner_decision_holds(
        engine, provider, _live, now=NOW, cooldown_remaining=lambda: provider.remaining,
    )
    assert provider.remaining == delay
    assert result == {"prepared": 0, "blocked": 1 if delay else 2}
    with Session(engine) as session:
        assert lifecycle_state(session, first, now=NOW)["owner_prepare_attempts"] == 1
        state = lifecycle_state(session, second, now=NOW)
        assert state.get("owner_prepare_attempts", 0) == (0 if delay else 1)
        assert bool(state.get("owner_prepare_after")) == (not delay)
    assert pending_owner_decision_holds(engine, now=NOW) == ([second] if delay else [])


@pytest.mark.parametrize("minutes,changed,allowed", [
    (20, False, True), (34, False, True), (35, False, False),
    (7, False, False), (20, True, False),
])
def test_one_delay_can_use_second_owner_attempt_if_no_time_after_pause(
    engine, minutes, changed, allowed,
):
    from relocant_media.services.material_lifecycle import _read_record
    from relocant_media.services.owner_review_prepare import paused_owner_draft

    raw_id = _reserve_draft(engine)
    end = (NOW + timedelta(minutes=minutes)).isoformat()
    with Session(engine) as session, session.begin():
        record = _read_record(session, raw_id)
        record.details = {**record.details, "deadline_at": end, "next_attempt_at": end}
    error = GeminiWorkerError("unavailable")
    error.phase = "http_error_5xx"
    error.server_delay = error.delay_within_30m = True
    prepare_owner_decision_holds(
        engine, InterruptedReview("independent_facts", error), _live, now=NOW)
    if changed:
        with Session(engine) as session, session.begin():
            run = session.get(EditorialRun, raw_id)
            run.outcome = {**run.outcome, "_extra": "changed"}
    now = NOW + timedelta(minutes=4)
    assert paused_owner_draft(engine, now) == (raw_id if allowed else None)
    result = prepare_owner_decision_holds(
        engine, ReviewProvider(), _live, now=now, reserve_raw_id=raw_id, quota_reserve=True,
    )
    assert result == {"prepared": int(allowed), "blocked": 0}
    assert paused_owner_draft(engine, now) is None
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=now)
        assert state["deadline_at"] == end
        assert state["owner_prepare_attempts"] == 1 + int(allowed)
        if allowed:
            assert state["next_action"] == "owner_approval"


class InterruptedReview(ReviewProvider):
    def __init__(self, task, error, *, reject=False):
        super().__init__()
        self.task, self.error, self.reject = task, error, reject

    def generate_json(self, **kwargs):
        if kwargs["task"] == self.task:
            self.calls.append(self.task)
            raise self.error
        data = json.loads(super().generate_json(**kwargs))
        if self.reject:
            data["verdict"] = "reject"
        return json.dumps(data)


def _quota_interruption(engine, task="independent_facts", seconds=21600, reject=False):
    error = GeminiWorkerError("PRIVATE RESPONSE")
    error.phase = "http_error_429"
    error.quota = {"retry_seconds": seconds}
    result = prepare_owner_decision_holds(
        engine, InterruptedReview(task, error, reject=reject), _live, now=NOW,
    )
    assert result == {"prepared": 0, "blocked": 1}


@pytest.mark.parametrize("first", ["short", "long", "server", "reject", "unknown", "changed",
                                    "tamper", "expired_pause", "changed_after", "second_reject"])
def test_last_owner_slot_after_repeated_outage_is_only_for_matching_reserve(engine, first):
    from relocant_media.services.material_lifecycle import _read_record
    from relocant_media.services.owner_review_prepare import paused_owner_draft

    raw_id = _reserve_draft(engine)
    if first == "server":
        error = GeminiWorkerError("HTTP")
        error.phase = "http_error_5xx"
        error.server_delay = error.delay_within_30m = True
        prepare_owner_decision_holds(
            engine, InterruptedReview("independent_facts", error), _live, now=NOW)
    else:
        _quota_interruption(engine, "independent_utility",
                            {"long": 1860, "unknown": 0}.get(first, 45), reject=first == "reject")
    second = NOW + timedelta(minutes=32)
    with Session(engine) as session, session.begin():
        deadline = _read_record(session, raw_id).details["deadline_at"]
        if first == "changed":
            run = session.get(EditorialRun, raw_id)
            run.outcome = {**run.outcome, "_extra": "new"}
    quota = GeminiWorkerError("HTTP")
    quota.phase = "http_error_429"
    quota.quota = {"retry_seconds": 2100}
    assert prepare_owner_decision_holds(
        engine, InterruptedReview("independent_utility", quota, reject=first == "second_reject"),
        _live, now=second,
    ) == {"prepared": 0, "blocked": 1}
    with Session(engine) as session, session.begin():
        record = _read_record(session, raw_id)
        if first == "tamper":
            record.details = {**record.details, "owner_first_quota_version": "changed"}
        if first == "changed_after":
            run = session.get(EditorialRun, raw_id)
            run.outcome = {**run.outcome, "_extra": "new"}
    due = second + timedelta(minutes=35 if first == "expired_pause" else 5)
    allowed = first in ("short", "long", "server")
    assert paused_owner_draft(engine, due) == (raw_id if allowed else None)
    assert not pending_owner_decision_holds(engine, now=second + timedelta(minutes=36))
    reviewer = ReviewProvider()
    assert prepare_owner_decision_holds(
        engine, reviewer, _live, now=due, reserve_raw_id=raw_id, quota_reserve=True,
    ) == {"prepared": int(allowed), "blocked": 0}
    # Заглушка отвечает полной схемой, поэтому после короткой схемы есть повтор.
    assert reviewer.calls == (["independent_facts"] * 2 + ["independent_utility"]
                              if allowed else [])
    assert paused_owner_draft(engine, due) is None
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=due)
        assert state["deadline_at"] == deadline
        assert state["owner_prepare_attempts"] == 2 + int(allowed)
        assert state["next_action"] == ("owner_approval" if allowed else "owner_prepare")
        assert not session.scalar(select(func.count()).select_from(Submission))


@pytest.mark.parametrize("stop", [
    "repair", "facts", "utility", "coverage", "after_reject", "second_repair", "after_two",
])
def test_initial_translation_and_coverage_retry_survive_worker_interruption(engine, stop):
    raw_id = _reserve_draft(engine)
    with Session(engine) as session, session.begin():
        run = session.get(EditorialRun, raw_id)
        original = run.outcome["draft"]
        if stop != "coverage":
            body = "Саопштено је да почињу радови."
            run.outcome = {**run.outcome, "draft": {**original, "body": body}}
            session.get(Post, run.post_id).body = body

    class Interrupted(ReviewProvider):
        def generate_json(self, **kwargs):
            task = kwargs["task"]
            payload = json.loads(kwargs["prompt"])
            if task == "repair_draft":
                self.calls.append(task)
                assert payload["review_comments"][0]["role"] == "language_guard"
                if stop in ("second_repair", "after_two") and len(self.calls) == 1:
                    return json.dumps(payload["package"]["outcome"]["draft"])
                if stop not in ("repair", "second_repair"):
                    return json.dumps(original)
            else:
                response = json.loads(super().generate_json(**kwargs))
                if task == "independent_facts":
                    if stop == "coverage" and "coverage_correction" not in payload:
                        response["facts_check"]["segments"][1]["text"] += " Дополнение."
                        return json.dumps(response)
                    if stop == "after_reject":
                        return json.dumps({**response, "verdict": "reject"})
                    if stop == "utility":
                        return json.dumps(response)
            error = GeminiWorkerError("HTTP")
            error.phase = "http_error_5xx"
            error.server_delay = error.delay_within_30m = True
            raise error

    for minute in (0, 30):
        broken, audit = Interrupted(), []
        assert prepare_owner_decision_holds(
            engine, broken, _live, now=NOW + timedelta(minutes=minute), audit=audit.append,
        ) == {"prepared": 0, "blocked": 1}
        if stop == "coverage":
            assert "facts_answer_retry" in [row["role"] for row in audit]
            assert broken.calls == ["independent_facts"] * 3
        else:
            assert broken.calls[0] == "repair_draft"
    due = NOW + timedelta(minutes=60)
    assert pending_owner_decision_holds(engine, now=due) == (
        [] if stop == "after_reject" else [raw_id])
    with Session(engine) as session:
        assert "_package" not in session.get(EditorialRun, raw_id).outcome

    class Restored(ReviewProvider):
        def generate_json(self, **kwargs):
            if kwargs["task"] == "repair_draft":
                self.calls.append(kwargs["task"])
                return json.dumps(original)
            assert json.loads(kwargs["prompt"])["package"]["outcome"]["draft"] == original
            return super().generate_json(**kwargs)

    restored = Restored()
    if stop != "after_reject":
        assert prepare_owner_decision_holds(engine, restored, _live, now=due) == {
            "prepared": 1, "blocked": 0}
        assert restored.calls == ([] if stop == "coverage" else ["repair_draft"]) + [
            "independent_facts", "independent_facts", "independent_utility"]
    with Session(engine) as session:
        assert session.get(EditorialRun, raw_id).outcome["status"] == "human_review"
        assert not session.scalar(select(func.count()).select_from(Submission))


@pytest.mark.parametrize("task", ["independent_facts", "independent_utility"])
@pytest.mark.parametrize("primary", [False, True])
def test_quota_preserves_second_review_for_one_fresh_public_draft(engine, task, primary):
    from relocant_media.services.material_lifecycle import _read_record
    from relocant_media.services.owner_review_prepare import paused_owner_draft

    raw_id = _reserve_draft(engine)
    if primary:
        with Session(engine) as session, session.begin():
            record = _read_record(session, raw_id)
            record.details = {**record.details, "attempt_kind": "primary",
                              "attempts": 1, "fallback_attempts": 0}
    _quota_interruption(engine, task)
    after = NOW + timedelta(minutes=35)
    assert not pending_owner_decision_holds(engine, now=after)
    assert paused_owner_draft(engine, after) == raw_id
    with Session(engine) as session:
        data = lifecycle_state(session, raw_id, now=after)
        assert data["owner_prepare_attempts"] == 1
        assert "PRIVATE" not in str(data)
    provider = ReviewProvider()
    for key in [raw_id + 1, raw_id, raw_id]:
        prepare_owner_decision_holds(
            engine, provider, _live, now=after, reserve_raw_id=key, quota_reserve=True,
        )
    assert provider.calls.count("independent_utility") == 1
    assert provider.calls[-2:] == ["independent_facts", "independent_utility"]
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=after)
        assert state["next_action"] == "owner_approval" and state["owner_prepare_attempts"] == 2
        assert "owner_gemini_until" not in state and "owner_quota_version" not in state
        assert state["deadline_at"] == data["deadline_at"]
        assert not session.scalar(select(func.count()).select_from(Submission))
        assert session.get(EditorialRun, raw_id).delivery_status == "pending"


@pytest.mark.parametrize("case", ["short", "invalid", "elapsed", "reader", "reject", "changed",
                                  "receipt", "expired", "another_source", "unregistered"])
def test_quota_does_not_open_unverified_drafts_or_extend_deadlines(engine, case):
    from relocant_media.services.material_lifecycle import _read_record
    from relocant_media.services.owner_review_prepare import paused_owner_draft

    raw_id = _reserve_draft(engine)
    seconds = {"short": 1800, "invalid": True, "elapsed": 2100}.get(case, 21600)
    _quota_interruption(engine, "independent_utility", seconds, reject=case == "reject")
    after = NOW + timedelta(minutes=35)
    with Session(engine) as session, session.begin():
        run = session.get(EditorialRun, raw_id)
        record = _read_record(session, raw_id)
        if case == "reader":
            run.outcome = {**run.outcome, "_reader_submission_id": 501}
        elif case == "changed":
            run.outcome = {**run.outcome, "extra": "new"}
        elif case == "receipt":
            run.staging_message_id = 300
        elif case == "expired":
            after = datetime.fromisoformat(record.details["deadline_at"])
        elif case == "another_source":
            session.get(RawItem, raw_id).url += "changed"
        elif case == "unregistered":
            session.get(Source, "media_nova").url = "https://unknown.example/"
    if case in ("short", "invalid", "elapsed", "reject"):
        assert pending_owner_decision_holds(engine, now=after) == [raw_id]
    assert paused_owner_draft(engine, after) is None
    reviewer = ReviewProvider()
    assert prepare_owner_decision_holds(
        engine, reviewer, _live, now=after, reserve_raw_id=raw_id, quota_reserve=True,
    ) == {"prepared": 0, "blocked": 0}
    assert not reviewer.calls
    with Session(engine) as session:
        assert _read_record(session, raw_id).details["owner_prepare_attempts"] == 1


@pytest.mark.parametrize("case", [
    "idle", "after_packet", "unfinished", "busy", "additional", "no_access", "spent",
    "unavailable", "no_marker", "unclaimed", "provider_error", "settled", "omitted",
    "unsettled", "interrupted", "spent_packet", "empty_packet", "extra_packet",
    "empty_omitted", "empty_paused", "empty_unstarted", "empty_queue_only",
])
def test_quota_retry_uses_only_idle_capacity_in_a_full_cycle(engine, tmp_path, monkeypatch, case):
    from relocant_media.ai.openai_responses import MIN_CALLS_TO_START, OpenAIResponsesProvider
    from relocant_media.ops import hosted_gpt_fallback, server_cycle
    from relocant_media.services import owner_review_prepare
    from relocant_media.services.material_lifecycle import _read_record

    raw_id = _reserve_draft(engine)
    _quota_interruption(engine, seconds=60 if case == "no_marker" else 21600)
    reviewer = ReviewProvider()
    checked = []
    packet = case in ("settled", "omitted", "unsettled", "interrupted", "spent_packet",
                      "extra_packet") or case.startswith("empty_")
    initial = {"after_packet": 10, "spent": 19, "unfinished": 1, "spent_packet": 19}.get(
        case, 10 if packet and not case.startswith("empty_") else 0)

    def run(*args, **kwargs):
        if case in ("unclaimed", "omitted", "empty_omitted"):
            kwargs["selection"].decisions[raw_id + 2] = "capacity"
        if case == "empty_paused":
            return {"status": "no_pending_candidates", "materials": [], "stop_reason": "quota"}
        if case == "empty_unstarted":
            return {"status": "no_pending_candidates", "materials": [], "not_started_count": 1}
        if not initial:
            return {"status": "provider_unavailable" if case == "unavailable"
                    else "no_pending_candidates", "materials": []}
        kwargs["can_start"].__self__.calls = initial
        return {"status": "processed", "materials": [
            {"raw_item_id": raw_id + 1, "call_offset": 0, "call_count": initial,
             "status": "failed" if case == "interrupted" else "skipped",
             "settled_for_queue": case not in ("unfinished", "unsettled")}]}

    def access(self):
        checked.append(self.calls)
        if case == "no_access":
            raise ValueError("PRIVATE")

    def generate(self, **kwargs):
        self.calls += 1
        assert self.calls <= self.call_limit == initial + MIN_CALLS_TO_START
        if case == "provider_error":
            raise ValueError("PRIVATE")
        return reviewer.generate_json(**kwargs)

    monkeypatch.setattr(server_cycle, "datetime", owner_review_prepare.datetime)
    monkeypatch.setattr(server_cycle, "fetch_documents", _live)
    monkeypatch.setattr(hosted_gpt_fallback, "run_hosted_fallback", run)
    monkeypatch.setattr(OpenAIResponsesProvider, "check_access", access)
    monkeypatch.setattr(OpenAIResponsesProvider, "generate_json", generate)
    report = server_cycle._process_hosted_gpt(
        engine, 1, tmp_path, "test-key",
        current_only=case in ("additional", "extra_packet", "empty_queue_only"),
        owner_retry=case != "busy" and not packet, owner_cooldown=lambda: 0,
        owner_retry_after_packet=packet,
    )
    assert checked == ([0] if case in ("idle", "provider_error", "no_access", "empty_packet")
                       else [])
    assert "PRIVATE" not in str(report)
    assert len(report["materials"]) == int(bool(initial))
    assert report["model_calls"] == initial + report.get("owner_retry_calls", 0)
    with Session(engine) as session:
        data = _read_record(session, raw_id).details
    if case in ("idle", "after_packet", "settled", "empty_packet"):
        assert report["owner_retry_offset"] == initial
        assert data["owner_prepare_attempts"] == 2 and data["next_action"] == "owner_approval"
        assert report["owner_retry_prepared"] == 1 and not report["owner_retry_blocked"]
        assert report["owner_retry_calls"] == len(reviewer.calls) >= 2
    elif case == "provider_error":
        assert report["owner_retry_blocked"] == 1 and report["owner_retry_calls"] == 1
        history = data["owner_prepare_failures"]
        assert history["1"]["reason"] == "http_error_429"
        assert history["2"]["provider"] == "reserve" and history["2"]["reason"] == "other"
        assert "PRIVATE" not in str(history)
        assert data["owner_prepare_attempts"] == 2 and "owner_prepare_interrupted" not in data
    else:
        assert report.get("owner_retry_error", 0) == int(case == "no_access")
        assert data["owner_prepare_attempts"] == 1 and "owner_retry_calls" not in report
        assert not reviewer.calls


@pytest.mark.parametrize("case", [
    "facts", "utility", "changed", "unconfirmed", "no_delay", "first_rejected",
    "second_rejected", "no_time", "tamper", "resumed", "last_error",
    "new_pause", "late_pause", "changed_in_pause",
])
def test_only_two_matching_server_delays_can_move_the_last_review_to_gpt(engine, case):
    from relocant_media.services.material_lifecycle import _read_record
    from relocant_media.services.owner_review_prepare import paused_owner_draft

    raw_id = _reserve_draft(engine)
    second = NOW + timedelta(minutes=30)
    if case == "no_time":
        with Session(engine) as session, session.begin():
            record = _read_record(session, raw_id)
            end = (second + timedelta(minutes=29)).isoformat()
            record.details = {**record.details, "deadline_at": end, "next_attempt_at": end}
    for i, when in enumerate([NOW, second]):
        error = GeminiWorkerError("PRIVATE")
        error.phase = "http_error_5xx"
        error.server_delay = not (case == "no_delay" and i == 0)
        error.transient_http = not error.server_delay
        error.delay_within_30m = not (case == "unconfirmed" and i == 1)
        rejected = case == ("first_rejected", "second_rejected")[i]
        task = "independent_utility" if rejected or case == "utility" else "independent_facts"
        assert prepare_owner_decision_holds(
            engine, InterruptedReview(task, error, reject=rejected), _live, now=when,
        ) == {"prepared": 0, "blocked": 1}
        if not i:
            assert paused_owner_draft(engine, when + timedelta(minutes=10)) is None
            if case == "changed":
                with Session(engine) as session, session.begin():
                    run = session.get(EditorialRun, raw_id)
                    run.outcome = {**run.outcome, "_extra": "new"}
    if case in ("tamper", "changed_in_pause"):
        with Session(engine) as session, session.begin():
            record = _read_record(session, raw_id)
            record.details = {**record.details, "owner_first_5xx_version": "changed"}
    now = second + timedelta(minutes=5)
    assert not pending_owner_decision_holds(engine, now=now)
    if case == "resumed":
        now = second + timedelta(minutes=30)
        assert pending_owner_decision_holds(engine, now=now) == [raw_id]
    paused = case in ("new_pause", "late_pause", "changed_in_pause")
    if paused:
        now = second + timedelta(minutes=60 if case == "late_pause" else 38)
        assert paused_owner_draft(engine, now) is None
    allowed = case in ("facts", "utility", "last_error", "new_pause")
    assert paused_owner_draft(engine, now, primary_paused=paused) == (raw_id if allowed else None)
    provider = (InterruptedReview("independent_facts", ValueError("PRIVATE"))
                if case == "last_error" else ReviewProvider())
    result = prepare_owner_decision_holds(
        engine, provider, _live, now=now, reserve_raw_id=raw_id, quota_reserve=True,
        primary_paused=paused,
    )
    assert result == {"prepared": int(allowed and case != "last_error"),
                      "blocked": int(case == "last_error")}
    assert bool(provider.calls) == allowed
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=now)
        assert state["owner_prepare_attempts"] == (3 if allowed else 2)
        assert not session.scalar(select(func.count()).select_from(Submission))
        if result["prepared"]:
            assert state["next_action"] == "owner_approval"
    if allowed:
        assert paused_owner_draft(engine, now) is None
        assert not pending_owner_decision_holds(engine, now=second + timedelta(hours=1))


@pytest.mark.parametrize("task", ["independent_facts", "independent_utility"])
@pytest.mark.parametrize("pause", [False, True])
def test_owner_review_preserves_next_draft_only_on_explicit_5xx_delay(engine, task, pause):
    from relocant_media.services.owner_review_prepare import summarize_preparation_audit

    first, second = _two_owner_drafts(engine)
    error = GeminiWorkerError("PRIVATE RESPONSE")
    error.phase = "http_error_5xx"
    error.server_delay = pause
    error.transient_http = not pause
    interrupted = InterruptedReview(task, error)
    audit = []
    result = prepare_owner_decision_holds(
        engine, interrupted, _live, now=NOW, cooldown_remaining=lambda: 0, audit=audit.append,
    )
    assert result == {"prepared": 0, "blocked": 1 if pause else 2}
    with Session(engine) as session:
        assert lifecycle_state(session, first, now=NOW)["owner_prepare_attempts"] == 1
        other = lifecycle_state(session, second, now=NOW)
        assert other.get("owner_prepare_attempts", 0) == (0 if pause else 1)
        assert ("owner_prepare_after" in other) is not pause
    assert pending_owner_decision_holds(engine, now=NOW) == ([second] if pause else [])
    details = summarize_preparation_audit(audit)
    assert details[0]["error_detail"] == (
        "http_error_5xx.server_delay" if pause else "http_error_5xx.transient"
    )
    assert "PRIVATE" not in str(details)
    if pause:
        assert interrupted.calls.count(task) == 1 and len(details) == 1


def test_confirmed_delay_runs_from_failure_and_does_not_extend_draft_deadline(engine):
    from relocant_media.services.material_lifecycle import (
        defer_interrupted_owner_review,
        owner_preparation_due,
    )

    raw_id = _manual_draft(engine, "policy_requires_human_review", ownership="media")
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=NOW)
        deadline = datetime.fromisoformat(state["deadline_at"])
        assert owner_preparation_due(session, raw_id, now=NOW, claim=True)
        failed = NOW + timedelta(minutes=3)
        defer_interrupted_owner_review(session, raw_id, claimed_at=NOW, failed_at=failed,
                                       phase="http_error_5xx", server_delay=True)
        due = failed + timedelta(minutes=30)
        assert not owner_preparation_due(session, raw_id, now=due - timedelta(seconds=1))
        assert owner_preparation_due(session, raw_id, now=due)
        second = deadline - timedelta(minutes=31)
        assert owner_preparation_due(session, raw_id, now=second, claim=True)
        defer_interrupted_owner_review(session, raw_id, claimed_at=second,
                                       failed_at=second + timedelta(minutes=1),
                                       phase="http_error_5xx", server_delay=True)
        current = lifecycle_state(session, raw_id, now=second + timedelta(minutes=2))
        assert "owner_prepare_interrupted" not in current
        assert current["deadline_at"] == state["deadline_at"]
        assert current["owner_prepare_attempts"] == 2
        assert not owner_preparation_due(session, raw_id, now=deadline - timedelta(seconds=1))


@pytest.mark.parametrize("task", ["independent_facts", "independent_utility"])
@pytest.mark.parametrize("phase", ["http_error_429", "http_error_5xx", "short_server_delay"])
def test_last_owner_review_interruption_allows_one_fresh_pair(engine, task, phase):
    raw_id = _manual_draft(engine, "policy_requires_human_review", ownership="media")
    with Session(engine) as session:
        lifecycle_state(session, raw_id, now=NOW)
        session.commit()
    error = GeminiWorkerError("HTTP")
    error.phase = phase
    if phase == "http_error_429":
        error.quota = {"retry_seconds": 45, "limits": [
            {"metric": "generate_content_requests", "period": "minute", "limit": 10}]}
    elif phase == "short_server_delay":
        error.phase = "http_error_5xx"
        error.server_delay = error.delay_within_30m = True
    else:
        error.transient_http = True
    interrupted = InterruptedReview(task, error)
    audit = []
    for minute in (0, 30):
        assert prepare_owner_decision_holds(
            engine, interrupted, _live, now=NOW + timedelta(minutes=minute), audit=audit.append,
        ) == {"prepared": 0, "blocked": 1}
    if phase == "short_server_delay":
        assert audit[-1]["error_detail"] == "http_error_5xx.delay_within_30m"
    assert pending_owner_decision_holds(engine, now=NOW + timedelta(minutes=59)) == []
    later = NOW + timedelta(hours=1)
    assert pending_owner_decision_holds(engine, now=later) == [raw_id]
    assert pending_owner_decision_holds(engine, now=NOW + timedelta(hours=7)) == []
    restored = ReviewProvider()
    assert prepare_owner_decision_holds(engine, restored, _live, now=later) == {
        "prepared": 1, "blocked": 0,
    }
    assert restored.calls == ["independent_facts", "independent_utility"]
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=later)
        assert state["owner_prepare_attempts"] == 3
        assert state["attempts"] == state["fallback_attempts"] == 0
        run = session.get(EditorialRun, raw_id)
        assert run.outcome["status"] == "human_review" and "_package" in run.outcome
        assert session.scalar(select(func.count()).select_from(Submission)) == 0


@pytest.mark.parametrize("case", [
    "third_failure", "day", "unknown", "zero", "no_delay", "delay", "server_delay",
    "unconfirmed", "rejected_facts", "live_fetch", "first_only", "third_delay",
    "invalid_delay", "quota_and_delay", "delay_after_rejection",
])
def test_owner_provider_recovery_is_bounded_and_only_for_interrupted_reviews(engine, case):
    raw_id = _manual_draft(engine, "policy_requires_human_review", ownership="media")
    with Session(engine) as session:
        lifecycle_state(session, raw_id, now=NOW)
        session.commit()
    error = GeminiWorkerError("HTTP")
    error.phase = "http_error_5xx"
    error.transient_http = case != "unconfirmed"
    error.server_delay = case == "server_delay"
    if case in ("third_delay", "invalid_delay", "quota_and_delay", "delay_after_rejection"):
        error.transient_http = False
        error.server_delay = True
        error.delay_within_30m = 1 if case == "invalid_delay" else True
        if case == "quota_and_delay":
            error.quota = {"retry_seconds": 120}
    if case in {"day", "unknown", "zero", "no_delay", "delay"}:
        error.phase = "http_error_429"
        error.quota = {"retry_seconds": {"no_delay": 0, "delay": 3600}.get(case, 30),
                       "limits": [{"metric": "generate_content_requests",
                                   "period": case if case in {"day", "unknown"} else "minute",
                                   "limit": 0 if case == "zero" else 10}]}

    def unavailable(_):
        raise error

    broken = InterruptedReview("independent_utility", error,
                               reject=case in ("rejected_facts", "delay_after_rejection"))
    for minute in (0, 30, 60, 90):
        live = unavailable if case == "live_fetch" or case == "first_only" and minute else _live
        result = prepare_owner_decision_holds(
            engine, broken, live, now=NOW + timedelta(minutes=minute),
        )
        expected = minute < 60 or (minute == 60 and case in ("third_failure", "third_delay"))
        assert result == {"prepared": 0, "blocked": int(expected)}
    with Session(engine) as session:
        assert "_package" not in session.get(EditorialRun, raw_id).outcome
        assert session.scalar(select(func.count()).select_from(Submission)) == 0


@pytest.mark.parametrize("task", ["independent_facts", "independent_utility"])
@pytest.mark.parametrize("case", ["restored", "still_invalid", "rejected_facts", "correction"])
def test_invalid_initial_review_has_one_delayed_full_retry(engine, task, case):
    raw_id = _manual_draft(engine, "policy_requires_human_review", ownership="media")
    with Session(engine) as session:
        lifecycle_state(session, raw_id, now=NOW)
        session.commit()

    class Invalid(ReviewProvider):
        def generate_json(self, **kwargs):
            response = super().generate_json(**kwargs)
            if kwargs["task"] == "independent_facts" and case == "rejected_facts":
                return json.dumps({**json.loads(response), "verdict": "reject"})
            if kwargs["task"] == task:
                if case == "correction" and "response_format_correction" in json.loads(
                        kwargs["prompt"]):
                    return response
                return "{}"
            return response

    entries = []
    for minute in (0, 30):
        prepare_owner_decision_holds(engine, Invalid(), _live,
                                     now=NOW + timedelta(minutes=minute), audit=entries.append)
    due = NOW + timedelta(minutes=60)
    assert not pending_owner_decision_holds(engine, now=due - timedelta(seconds=1))
    if case in ("rejected_facts", "correction"):
        assert not pending_owner_decision_holds(engine, now=due)
        assert not any(e.get("error_detail", "").startswith("review_format_interrupted")
                       for e in entries)
        return
    assert pending_owner_decision_holds(engine, now=due) == [raw_id]
    assert entries[-1]["error_detail"] == f"review_format_interrupted.{task}.missing.verdict"
    provider = ReviewProvider() if case == "restored" else Invalid()
    result = prepare_owner_decision_holds(engine, provider, _live, now=due)
    if case == "restored":
        assert provider.calls == ["independent_facts", "independent_utility"]
        assert result == {"prepared": 1, "blocked": 0}
    else:
        assert result == {"prepared": 0, "blocked": 1}
    assert not pending_owner_decision_holds(engine, now=due + timedelta(minutes=31))
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=due)
        assert state["owner_prepare_attempts"] == 3
        assert state["attempts"] == state["fallback_attempts"] == 0
        run = session.get(EditorialRun, raw_id)
        assert run.outcome["status"] == "human_review"
        assert ("_package" in run.outcome) == (case == "restored")
        assert session.scalar(select(func.count()).select_from(Submission)) == 0


@pytest.mark.parametrize("case", [
    "facts_retry", "utility", "utility_retry", "utility_format", "rejected", "long_delay",
])
def test_owner_format_retry_preserves_primary_review_stage_and_limits(engine, case):
    raw_id = _manual_draft(engine, "policy_requires_human_review", ownership="media")
    with Session(engine) as session:
        lifecycle_state(session, raw_id, now=NOW)
        session.commit()

    class Interrupted(ReviewProvider):
        def generate_json(self, **kwargs):
            answer = super().generate_json(**kwargs)
            task = kwargs["task"]
            if task == "independent_facts":
                if self.calls.count(task) == 1:
                    return "{}"
                if case == "rejected":
                    return json.dumps({**json.loads(answer), "verdict": "reject"})
                if case != "facts_retry":
                    return answer
            elif case == "utility_format":
                return json.dumps({**json.loads(answer), "private_field": "private_value"})
            elif case == "utility_retry" and self.calls.count(task) == 1:
                return "{}"
            error = GeminiWorkerError("HTTP")
            error.phase = "http_error_5xx"
            if case == "long_delay":
                error.server_delay = True
            else:
                error.transient_http = True
            raise error

    for minute in (0, 30):
        broken, audit = Interrupted(), []
        assert prepare_owner_decision_holds(
            engine, broken, _live, now=NOW + timedelta(minutes=minute), audit=audit.append,
        ) == {"prepared": 0, "blocked": 1}
        utility_calls = 0 if case == "facts_retry" else 1 + int(
            case in ("utility_format", "utility_retry"))
        assert broken.calls == ["independent_facts"] * 2 + ["independent_utility"] * utility_calls
        assert sum(e["role"] == "facts_format_retry" for e in audit) == 1
        if case == "utility_format":
            assert audit[-1]["error_detail"] == (
                "review_format_interrupted.independent_utility.extra_forbidden")
            assert "private_" not in json.dumps(audit)
    due = NOW + timedelta(hours=1)
    assert not pending_owner_decision_holds(engine, now=due - timedelta(seconds=1))
    restored = ReviewProvider()
    allowed = case not in ("rejected", "long_delay")
    assert prepare_owner_decision_holds(engine, restored, _live, now=due) == {
        "prepared": int(allowed), "blocked": 0,
    }
    assert restored.calls == (["independent_facts", "independent_utility"] if allowed else [])
    assert not pending_owner_decision_holds(engine, now=due + timedelta(minutes=30))
    with Session(engine) as session:
        assert session.get(EditorialRun, raw_id).outcome["status"] == "human_review"
        assert session.scalar(select(func.count()).select_from(Submission)) == 0


def test_manual_draft_failed_reviews_have_a_separate_bounded_budget(engine):
    raw_id = _manual_draft(engine, "policy_requires_human_review")
    with Session(engine) as session:
        lifecycle_state(session, raw_id, now=NOW)
        session.commit()

    def unavailable(_):
        raise TimeoutError("no live evidence")

    for minutes, expected in [(0, 1), (5, 0), (30, 1), (70, 0)]:
        result = prepare_owner_decision_holds(
            engine, ReviewProvider(), unavailable, now=NOW + timedelta(minutes=minutes),
        )
        assert result == {"prepared": 0, "blocked": expected}
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=NOW + timedelta(hours=2))
        assert state["next_action"] == "owner_prepare"
        assert state["owner_prepare_attempts"] == 2
        assert state["attempts"] == state["fallback_attempts"] == 0
        assert "_package" not in session.get(EditorialRun, raw_id).outcome
        assert session.scalar(select(func.count()).select_from(Submission)) == 0


@pytest.mark.asyncio
async def test_fresh_low_risk_hold_is_reviewed_and_offered_to_the_owner(engine):
    raw_id = _undecided_event_hold(engine)
    assert pending_owner_decision_holds(engine, now=NOW) == [raw_id]

    provider = ReviewProvider()
    assert prepare_owner_decision_holds(engine, provider, _live, now=NOW) == {
        "prepared": 1, "blocked": 0,
    }
    assert provider.calls == ["independent_facts", "independent_utility"]
    with Session(engine) as session:
        run = session.get(EditorialRun, raw_id)
        assert run.outcome["status"] == "human_review"
        assert run.outcome["reason"] == "package_requires_review"
        assert session.get(Post, run.post_id).status == "human_review"

    bot = ReviewBot()
    queued = await queue_owner_reviews(
        engine, bot, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True,
    )
    assert queued == {"status": "ready", "queued": 1, "uncertain": 0}
    send = next(payload for method, payload in bot.calls if method == "sendMessage")
    assert _button_labels(send) == [
        "✅ В редакцию", "📝 В черновик", "✏️ Доработать без комментария",
        "⏭ Пропустить", "❌ Отклонить",
    ]


@pytest.mark.parametrize(
    "reason", ["publication_date_unknown", "source_changed_requires_review"],
)
def test_provenance_and_date_holds_never_become_owner_decisions(engine, reason):
    _undecided_event_hold(engine, reason=reason)
    provider = ReviewProvider()
    assert pending_owner_decision_holds(engine, now=NOW) == []
    assert prepare_owner_decision_holds(engine, provider, _live, now=NOW) == {
        "prepared": 0, "blocked": 0,
    }
    assert provider.calls == []


def test_stale_hold_is_not_offered_to_the_owner(engine):
    _undecided_event_hold(engine, age=timedelta(days=3))
    assert pending_owner_decision_holds(engine, now=NOW) == []


@pytest.mark.asyncio
async def test_owner_queue_has_publish_reject_buttons_and_is_idempotent(engine):
    raw_id = _store_reviewed_politics(engine)
    bot = ReviewBot()

    first = await queue_owner_reviews(
        engine,
        bot,
        owner_user_id=OWNER,
        owner_chat_id=OWNER_CHAT,
        enabled=True,
    )
    second = await queue_owner_reviews(
        engine,
        bot,
        owner_user_id=OWNER,
        owner_chat_id=OWNER_CHAT,
        enabled=True,
    )

    assert first == {"status": "ready", "queued": 1, "uncertain": 0}
    assert second == {"status": "ready", "queued": 0, "uncertain": 0}
    sends = [payload for method, payload in bot.calls if method == "sendMessage"]
    assert len(sends) == 1
    sent = sends[0]
    assert _button_labels(sent) == [
        "✅ В редакцию", "📝 В черновик", "✏️ Доработать без комментария",
        "⏭ Пропустить", "❌ Отклонить",
    ]
    assert "Источник" in sent["text"]
    assert "https://www.beograd.rs/example.html" not in sent["text"]
    assert sent["link_preview_options"]["url"] == "https://www.beograd.rs/example.html"
    with Session(engine) as session:
        review = session.scalar(select(Submission).where(Submission.kind == OWNER_REVIEW_KIND))
        assert review is not None and review.status == "pending"
        assert review.telegram_message_id == 501
        assert review.payload["raw_item_id"] == raw_id


def test_owner_callback_requires_exact_user_chat_message_and_pending_version(engine):
    raw_id = _store_reviewed_politics(engine)
    with Session(engine) as session:
        review = _owner_review_row(session, raw_id)
        callback = {
            "from": {"id": OWNER, "is_bot": False},
            "data": f"or:publish:{review.id}",
            "message": {"message_id": 501, "chat": {"id": OWNER_CHAT}},
        }
        wrong = {**callback, "from": {"id": OWNER + 1, "is_bot": False}}
        assert record_owner_callback(
            session, wrong, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT
        ) is None
        assert session.get(Submission, review.id).status == "pending"
        result = record_owner_callback(
            session, callback, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT
        )
        assert result is not None and result.accepted
        session.commit()
        assert session.get(Submission, review.id).status == "approved"
        stale = record_owner_callback(
            session, callback, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT
        )
        assert stale is not None and not stale.accepted


def _button_labels(payload):
    return [button["text"] for row in payload["reply_markup"]["inline_keyboard"]
            for button in row]


def _press(session, review_id, action, *, message_id=501):
    return record_owner_callback(session, {
        "from": {"id": OWNER, "is_bot": False}, "data": f"or:{action}:{review_id}",
        "message": {"message_id": message_id, "chat": {"id": OWNER_CHAT}},
    }, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT)


@pytest.mark.parametrize(("action", "status"), [
    ("skip", "skipped"), ("draft", "postponed"), ("reject", "rejected"),
    ("publish", "approved"), ("revise", "revision_requested"),
])
def test_each_owner_button_moves_the_exact_version_to_its_own_pipeline(engine, action, status):
    raw_id = _store_reviewed_politics(engine)
    with Session(engine) as session:
        review = _owner_review_row(session, raw_id)
        result = _press(session, review.id, action)
        assert result is not None and result.accepted
        session.commit()
        assert session.get(Submission, review.id).status == status
        assert session.get(Submission, review.id).payload["owner_decision"] == action


def test_revise_button_without_a_comment_leaves_the_rewrite_to_the_editorial(engine):
    raw_id = _store_reviewed_politics(engine)
    with Session(engine) as session:
        review = _owner_review_row(session, raw_id)
        result = _press(session, review.id, "revise")
        assert result is not None and result.accepted
        session.commit()
        stored = session.get(Submission, review.id)
        assert stored.status == "revision_requested"
        comment = stored.payload["owner_comment"]
        assert "усмотрение редакции" in comment and "новые факты не добавлять" in comment


@pytest.mark.asyncio
async def test_skipped_version_is_never_offered_again(engine):
    raw_id = _store_reviewed_politics(engine)
    with Session(engine) as session:
        review = _owner_review_row(session, raw_id)
        _press(session, review.id, "skip")
        session.commit()
    bot = ReviewBot()
    queued = await queue_owner_reviews(
        engine, bot, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True,
    )
    assert queued["queued"] == 0 and bot.calls == []


@pytest.mark.asyncio
async def test_draft_postpones_to_the_next_cycle_and_comes_back_as_a_new_version(engine):
    raw_id = _store_reviewed_politics(engine)
    with Session(engine) as session:
        review = _owner_review_row(session, raw_id)
        _press(session, review.id, "draft")
        session.commit()
    bot = ReviewBot()

    async def queue():
        return await queue_owner_reviews(
            engine, bot, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True,
        )

    assert (await queue())["queued"] == 0  # this cycle: nothing comes back yet
    with Session(engine) as session:
        review = session.scalar(select(Submission).where(Submission.kind == OWNER_REVIEW_KIND))
        assert review.status == "postponed"
        review.payload = {
            **review.payload, "decided_at": (NOW - timedelta(minutes=40)).isoformat(),
        }
        session.commit()
    assert (await queue())["queued"] == 1  # next cycle: offered again as a new version
    with Session(engine) as session:
        versions = sorted(row.payload["version"] for row in session.scalars(
            select(Submission).where(Submission.kind == OWNER_REVIEW_KIND)))
        assert versions == [1, 2]


def test_owner_reply_requests_revision_only_for_exact_pending_review(engine):
    raw_id = _store_reviewed_politics(engine)
    with Session(engine) as session:
        review = _owner_review_row(session, raw_id)
        message = {
            "from": {"id": OWNER, "is_bot": False},
            "chat": {"id": OWNER_CHAT, "type": "private"},
            "text": "Сделай заголовок короче, факты не меняй.",
            "reply_to_message": {"message_id": 501},
        }
        result = record_owner_reply(
            session, message, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT
        )
        assert result is not None and result.accepted
        session.commit()
        stored = session.get(Submission, review.id)
        assert stored.status == "revision_requested"
        assert stored.payload["owner_comment"].startswith("Сделай заголовок")
        stale = record_owner_reply(
            session, message, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT
        )
        assert stale is not None and not stale.accepted


@pytest.mark.parametrize("first_invalid", [None, "extra_field", "unknown_claim"])
def test_owner_revision_discards_old_reviews_and_creates_new_exact_version(engine, first_invalid):
    raw_id = _store_reviewed_politics(engine)
    revised_draft = RussianDraft(
        title="Отключение воды на Звездаре",
        body="Часть Звездары останется без воды с 08:00 до 18:00.",
        claim_ids=("c1",),
    )
    class RevisionProvider(ReviewProvider):
        def generate_json(self, *, task, system_instruction, prompt, response_schema):
            if task == "owner_revision":
                assert json.loads(prompt)["owner_comment"] == "Сократи заголовок."
                assert response_schema["additionalProperties"] is False
                if first_invalid and task not in self.calls:
                    self.calls.append(task)
                    wrong = revised_draft.model_dump(mode="json")
                    if first_invalid == "extra_field":
                        wrong["comment"] = "Лишнее поле"
                    else:
                        wrong["claim_ids"] = ["not-verified"]
                    return json.dumps(wrong)
            return super().generate_json(task=task, system_instruction=system_instruction,
                                         prompt=prompt, response_schema=response_schema)

    provider = RevisionProvider(revised_draft)
    with Session(engine) as session:
        review = _owner_review_row(session, raw_id)
        review.status = "revision_requested"
        review.payload = {**review.payload, "owner_comment": "Сократи заголовок."}
        run = session.get(EditorialRun, raw_id)
        package = _stored_package(run)
        session.commit()

    revised = revise_package(
        package,
        provider,
        _live,
        "Сократи заголовок.",
    )
    attempts = 2 if first_invalid else 1
    assert provider.calls == ["owner_revision"] * attempts + [
        "independent_facts", "independent_utility",
    ]
    assert revised.outcome.draft.title == "Отключение воды на Звездаре"
    assert revised.outcome.writing_matrix_version == CHANNEL_STYLE_VERSION
    assert all(review.reviewer_id.startswith("server-") for review in revised.reviews)

    with Session(engine) as session:
        review = session.scalar(select(Submission).where(Submission.kind == OWNER_REVIEW_KIND))
        replace_pending_package(session, review, revised)
        run = session.get(EditorialRun, raw_id)
        post = session.get(Post, run.post_id)
        assert review.status == "superseded"
        assert post.title == "Отключение воды на Звездаре"
        assert run.outcome["writing_matrix_version"] == CHANNEL_STYLE_VERSION
        assert run.outcome["_package_sha256"] == _package_hash(revised)
        assert review.payload["successor_package_sha256"] == _package_hash(revised)


@pytest.mark.asyncio
@pytest.mark.parametrize("precision", ["unknown", "day", "instant"])
async def test_owner_publish_is_separate_at_most_once_path(engine, precision):
    raw_id = _store_reviewed_politics(engine, precision=precision)
    publisher = Publisher()
    with Session(engine) as session:
        review = _owner_review_row(session, raw_id)
        review.status = "approved"
        run = session.get(EditorialRun, raw_id)
        package = _stored_package(run)
        session.commit()

        with pytest.raises(DeliveryBlockedError):
            await deliver_reviewed(
                session,
                raw_id,
                publisher,
                target_channel_id=APPROVED_CHANNEL_ID,
                enabled=True,
            )
        result = await deliver_owner_approved(
            session,
            review,
            publisher,
            live_documents=_live(package),
            target_channel_id=APPROVED_CHANNEL_ID,
            enabled=True,
        )
        assert result.message_id == 777
        assert len(publisher.calls) == 1
        session.refresh(run)
        session.refresh(review)
        assert run.delivery_status == "sent"
        assert review.status == "published"
        post = session.get(Post, run.post_id)
        assert post.telegram_message_id == 777
        with pytest.raises(DeliveryBlockedError):
            await deliver_owner_approved(
                session,
                review,
                publisher,
                live_documents=_live(package),
                target_channel_id=APPROVED_CHANNEL_ID,
                enabled=True,
            )
        assert len(publisher.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "source_changed", "result_status", "notice"),
    [
        ({}, False, "published", "Опубликовано"),
        ({}, True, "publish_blocked", "первоисточник изменился"),
        ({"publish_claimed_at": NOW.isoformat()}, False, "publish_blocked", None),
        ({"publish_block_reason": "delivery_guard"}, False, "publish_blocked", None),
    ],
)
async def test_recovers_only_exact_unsent_precision_block(
    engine, extra, source_changed, result_status, notice,
):
    raw_id = _store_reviewed_politics(engine, precision="day")
    with Session(engine) as session:
        review = _owner_review_row(session, raw_id)
        review_id = review.id
        review.created_at = NOW
        review.status = "publish_blocked"
        review.payload = {
            **review.payload, "owner_decision": "publish", "decided_at": NOW.isoformat(),
            "publish_error_type": "DeliveryBlockedError", "blocked_at": NOW.isoformat(), **extra,
        }
        session.commit()

    def live(package):
        documents = _live(package)
        if source_changed:
            return (documents[0].model_copy(update={"body": "Изменённый текст источника."}),)
        return documents

    publisher = Publisher()
    bot = ReviewBot()
    for _ in range(2):
        await process_owner_actions(
            engine, bot, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, provider=None,
            live_document_fetcher=live, publisher=publisher, publish_enabled=True,
        )
    with Session(engine) as session:
        review = session.get(Submission, review_id)
        assert review.status == result_status
        assert ("publish_recovered_at" in review.payload) == (result_status == "published")
        if source_changed:
            assert review.payload["publish_block_reason"] == "source_changed"
    assert len(publisher.calls) == (1 if result_status == "published" else 0)
    if notice:
        [(method, payload)] = bot.calls
        assert method == "sendMessage"
        assert notice in payload["text"]
        assert payload["reply_parameters"]["message_id"] == 501
    else:
        assert bot.calls == []


@pytest.mark.asyncio
async def test_old_owner_approval_cannot_override_a_source_change(engine):
    raw_id = _manual_draft(engine, "policy_requires_human_review")
    assert prepare_owner_decision_holds(engine, ReviewProvider(), _live, now=NOW)["prepared"] == 1
    with Session(engine) as session:
        review = _owner_review_row(session, raw_id)
        review.status = "approved"
        run = session.get(EditorialRun, raw_id)
        package = _stored_package(run)
        item = session.get(RawItem, raw_id)
        changed = CollectedItem(item.source_id, item.external_id, item.url, item.title,
                                item.body + " changed", item.published_at)
        assert capture_collected_batch(session, [changed]) == (0, 1)
        session.commit()
        assert run.outcome["reason"] == "source_changed_requires_review"
        publisher = Publisher()
        with pytest.raises(DeliveryBlockedError, match="changed source"):
            await deliver_owner_approved(
                session, review, publisher, live_documents=_live(package),
                target_channel_id=APPROVED_CHANNEL_ID, enabled=True,
            )
        assert not publisher.calls


@pytest.mark.asyncio
async def test_owner_approval_of_low_risk_hold_still_runs_every_delivery_check(engine):
    raw_id = _undecided_event_hold(engine)
    assert prepare_owner_decision_holds(engine, ReviewProvider(), _live, now=NOW)["prepared"] == 1
    await queue_owner_reviews(
        engine, ReviewBot(), owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True,
    )
    publisher = Publisher()
    with Session(engine) as session:
        review = session.scalar(select(Submission).where(Submission.kind == OWNER_REVIEW_KIND))
        review.status = "approved"
        run = session.get(EditorialRun, raw_id)
        package = _stored_package(run)
        session.commit()
        with pytest.raises(DeliveryBlockedError):  # the automatic path stays closed
            await deliver_reviewed(
                session, raw_id, publisher, target_channel_id=APPROVED_CHANNEL_ID, enabled=True,
            )
        changed = tuple(
            document.model_copy(update={"body": document.body + " Izmena izvora."})
            for document in _live(package)
        )
        with pytest.raises(DeliveryBlockedError):  # approval never skips the live-source check
            await deliver_owner_approved(
                session, review, publisher, live_documents=changed,
                target_channel_id=APPROVED_CHANNEL_ID, enabled=True,
            )
        assert publisher.calls == []
        result = await deliver_owner_approved(
            session, review, publisher, live_documents=_live(package),
            target_channel_id=APPROVED_CHANNEL_ID, enabled=True,
        )
        assert result.message_id == 777 and len(publisher.calls) == 1


@pytest.mark.asyncio
async def test_media_story_reaches_owner_cites_the_original_and_publishes_after_checks(engine):
    raw_id = _undecided_event_hold(engine, ownership="media")
    assert pending_owner_decision_holds(engine, now=NOW) == [raw_id]
    assert prepare_owner_decision_holds(engine, ReviewProvider(), _live, now=NOW)["prepared"] == 1
    bot = ReviewBot()
    await queue_owner_reviews(
        engine, bot, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True,
    )
    send = next(payload for method, payload in bot.calls if method == "sendMessage")
    assert send["link_preview_options"]["url"] == "https://www.beograd.rs/example.html"
    publisher = Publisher()
    with Session(engine) as session:
        review = session.scalar(select(Submission).where(Submission.kind == OWNER_REVIEW_KIND))
        review.status = "approved"
        run = session.get(EditorialRun, raw_id)
        package = _stored_package(run)
        session.commit()
        result = await deliver_owner_approved(
            session, review, publisher, live_documents=_live(package),
            target_channel_id=APPROVED_CHANNEL_ID, enabled=True,
        )
        assert result.message_id == 777
        assert publisher.calls[0].endswith("Источник: https://www.beograd.rs/example.html")


def test_media_cannot_support_a_high_risk_topic(engine):
    _undecided_event_hold(engine, ownership="media", category="law")
    provider = ReviewProvider()
    assert prepare_owner_decision_holds(engine, provider, _live, now=NOW) == {
        "prepared": 0, "blocked": 1,
    }
    assert provider.calls == []


def test_media_draft_that_copies_the_source_is_blocked_before_any_review():
    from relocant_media.services.owner_review_prepare import assert_primary_evidence

    text = " ".join(f"rec{n}" for n in range(30))
    draft = RussianDraft(title="Заголовок", body=text, claim_ids=["c1"])
    with pytest.raises(DeliveryBlockedError, match="copies"):
        assert_primary_evidence(["media"], "events", draft, ["Naslov " + text])
    assert assert_primary_evidence(["media"], "events", draft, ["drugi tekst"]) == "media"
    assert assert_primary_evidence(["official"], "law", draft, ["x " + text]) == "official"


@pytest.mark.asyncio
async def test_guide_reaches_owner_with_its_verification_date_and_publishes_after_checks(engine):
    raw_id = _undecided_event_hold(engine, guide=True, age=timedelta(days=12))
    assert pending_owner_decision_holds(engine, now=NOW) == [raw_id]
    assert prepare_owner_decision_holds(engine, ReviewProvider(), _live, now=NOW)["prepared"] == 1
    bot = ReviewBot()
    await queue_owner_reviews(
        engine, bot, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True,
    )
    send = next(payload for method, payload in bot.calls if method == "sendMessage")
    assert "Проверено по официальному источнику: 23.10.2026" in send["text"]
    publisher = Publisher()
    with Session(engine) as session:
        review = session.scalar(select(Submission).where(Submission.kind == OWNER_REVIEW_KIND))
        review.status = "approved"
        package = _stored_package(session.get(EditorialRun, raw_id))
        session.commit()
        changed = tuple(
            document.model_copy(update={"body": document.body + " Izmena."})
            for document in _live(package)
        )
        with pytest.raises(DeliveryBlockedError):  # the live official page is checked again
            await deliver_owner_approved(
                session, review, publisher, live_documents=changed,
                target_channel_id=APPROVED_CHANNEL_ID, enabled=True,
            )
        result = await deliver_owner_approved(
            session, review, publisher, live_documents=_live(package),
            target_channel_id=APPROVED_CHANNEL_ID, enabled=True,
        )
        assert result.message_id == 777
        assert "Проверено по официальному источнику: 23.10.2026" in publisher.calls[0]


def test_guide_older_than_thirty_days_is_not_offered(engine):
    _undecided_event_hold(engine, guide=True, age=timedelta(days=31))
    assert pending_owner_decision_holds(engine, now=NOW) == []


def test_news_text_never_gets_a_verification_line(engine):
    raw_id = _undecided_event_hold(engine)
    prepare_owner_decision_holds(engine, ReviewProvider(), _live, now=NOW)
    with Session(engine) as session:
        from relocant_media.services.owner_review import _publication_text

        package = _stored_package(session.get(EditorialRun, raw_id))
        assert "Проверено" not in _publication_text(package, "official_city_news")


def test_owner_review_rows_never_enter_normal_submission_queue(engine):
    raw_id = _store_reviewed_politics(engine)
    with Session(engine) as session:
        _owner_review_row(session, raw_id)
        from relocant_media.services.submission_queue import batch_submissions

        assert batch_submissions(session) == []
        assert session.scalar(
            select(func.count()).select_from(Submission).where(
                Submission.kind == OWNER_REVIEW_KIND
            )
        ) == 1


@pytest.mark.parametrize(
    ("published", "body"),
    [
        (NOW - timedelta(days=4), "Koncert se održava 20. oktobra 2026."),
        (NOW - timedelta(days=4), "Poziv dobrovoljnim davaocima krvi."),
        (NOW - timedelta(hours=1), "Koncert se održava 20. oktobra 2026."),
        (None, "Poziv dobrovoljnim davaocima krvi."),
        (NOW + timedelta(hours=1), "Poziv dobrovoljnim davaocima krvi."),
    ],
)
def test_owner_preparation_skips_unfresh_before_network_or_ai(engine, published, body):
    with Session(engine) as session:
        service, _, raw_id = prepare_service(session, category="politics")
        run = service.prepare(raw_id)
        original_outcome = json.loads(json.dumps(run.outcome))
        item = session.get(RawItem, raw_id)
        item.published_at = published
        item.body = body
        session.commit()
    provider = ReviewProvider()

    def forbidden_fetch(package):
        raise AssertionError("stale evidence must not reach the network")

    assert pending_owner_decision_holds(engine, now=NOW) == []
    assert prepare_owner_decision_holds(
        engine, provider, forbidden_fetch, now=NOW
    ) == {"prepared": 0, "blocked": 0}
    assert provider.calls == []
    with Session(engine) as session:
        run = session.get(EditorialRun, raw_id)
        assert run.outcome == original_outcome
        assert run.delivery_status == "pending"


def test_owner_selection_keeps_older_explicit_upcoming_event(engine):
    with Session(engine) as session:
        service, _, raw_id = prepare_service(session, category="politics")
        service.prepare(raw_id)
        item = session.get(RawItem, raw_id)
        item.published_at = NOW - timedelta(days=4)
        item.body = "Koncert se održava 27. oktobra 2026."
        session.commit()
    assert pending_owner_decision_holds(engine, now=NOW) == [raw_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [timedelta(hours=25), -timedelta(minutes=1)])
async def test_owner_publish_rejects_expired_or_future_reviews(engine, age):
    raw_id = _store_reviewed_politics(engine)
    publisher = Publisher()
    with Session(engine) as session:
        run = session.get(EditorialRun, raw_id)
        package = _stored_package(run)
        package = package.model_copy(update={
            "reviews": tuple(
                review.model_copy(update={"reviewed_at": NOW - age})
                for review in package.reviews
            ),
        })
        run.outcome = {
            **run.outcome,
            "_package": package.model_dump(mode="json"),
            "_package_sha256": _package_hash(package),
        }
        review = _owner_review_row(session, raw_id)
        review.status = "approved"
        session.commit()

        with pytest.raises(DeliveryBlockedError, match="fresh independent approvals"):
            await deliver_owner_approved(
                session,
                review,
                publisher,
                live_documents=_live(package),
                target_channel_id=APPROVED_CHANNEL_ID,
                enabled=True,
            )
        assert publisher.calls == []
        session.refresh(run)
        assert run.delivery_status == "pending"
        assert session.get(Post, run.post_id).telegram_message_id is None


def test_block_without_calls_does_not_inherit_reviews_from_previous_prepared_draft(engine):
    from relocant_media.services.owner_review_prepare import summarize_preparation_audit

    first, second = _two_owner_drafts(engine)
    audit = []
    result = prepare_owner_decision_holds(
        engine, ReviewProvider(), _live, now=NOW, audit=audit.append)
    assert result == {"prepared": 1, "blocked": 1}
    assert any(e["role"] == "utility" and e["verdict"] == "approve" for e in audit)
    assert [e["raw_item_id"] for e in audit if e.get("status") == "started"] == [first, second]
    details = summarize_preparation_audit(audit)
    assert len(details) == 1 and details[0]["raw_item_id"] == second
    assert details[0]["reviews"] == []


def test_preparation_audit_is_summarised_per_blocked_candidate_without_any_text():
    from relocant_media.services.owner_review_prepare import summarize_preparation_audit

    entries = [
        {"role": "facts", "verdict": "approve", "score": 90, "computed_score": 90,
         "flags": [], "reason": "PRIVATE REASON TEXT", "context_sha256": "x"},
        {"role": "utility", "verdict": "hold", "score": 40, "computed_score": 44,
         "flags": ["audience_mismatch", "A" * 80],
         "rubric": {"local_relevance": 2, "practical_value": 4, "timeliness": 0, "clarity": 3},
         "reason": "PRIVATE REASON TEXT"},
        {"role": "owner_review_prepare", "raw_item_id": 827, "status": "blocked",
         "error_type": "DeliveryBlockedError",
         "error_detail": "Gemini worker did not return structured text (ClientError)"},
        {"role": "owner_review_prepare", "raw_item_id": 987, "status": "blocked",
         "error_type": "ValueError"},
    ]
    details = summarize_preparation_audit(entries)
    assert details == [
        {"raw_item_id": 827, "error_type": "DeliveryBlockedError",
         "error_detail": "Gemini worker did not return structured text (ClientError)",
         "reviews": [
            {"role": "facts", "verdict": "approve", "score": 90, "flags": []},
            {"role": "utility", "verdict": "hold", "score": 44,
             "flags": ["audience_mismatch"],
             "rubric": {"local_relevance": 2, "practical_value": 4, "timeliness": 0,
                        "clarity": 3}}]},
        {"raw_item_id": 987, "error_type": "ValueError", "reviews": []},
    ]
    assert "PRIVATE" not in str(details)


@pytest.mark.parametrize(("reason", "category", "needle"), [
    ("source_auto_publish_disabled", "events", "источник"),
    ("category_not_auto_publishable", "schools", "автоматически"),
    ("package_requires_review", "city", "автоматически"),
    ("policy_requires_human_review", "politics", "политика"),
    ("borderline_relevance", "events", "сомнева"),
])
def test_owner_is_told_in_plain_words_why_a_story_was_not_published_automatically(
        reason, category, needle):
    from relocant_media.services.owner_review_prepare import owner_reason_text

    text = owner_reason_text(reason, category)
    assert needle in text.lower() and len(text) < 200


def test_unknown_reason_is_shown_as_a_plain_code_and_never_as_free_text():
    from relocant_media.services.owner_review_prepare import owner_reason_text

    assert owner_reason_text("some_new_reason", "x").endswith("some_new_reason")
    assert "<" not in owner_reason_text("<script>alert(1)</script>", "x")


@pytest.mark.asyncio
async def test_card_opens_with_the_reason_and_keeps_it_out_of_the_published_text(engine):
    raw_id = _undecided_event_hold(engine)
    assert prepare_owner_decision_holds(engine, ReviewProvider(), _live, now=NOW)["prepared"] == 1
    with Session(engine) as session:
        run = session.get(EditorialRun, raw_id)
        assert run.outcome["_owner_reason"] == "source_auto_publish_disabled"
        assert run.outcome["reason"] == "package_requires_review"
    bot = ReviewBot()
    await queue_owner_reviews(
        engine, bot, owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True,
    )
    send = next(payload for method, payload in bot.calls if method == "sendMessage")
    assert send["text"].startswith("Почему это у вас:")
    from relocant_media.services.owner_review import _publication_text

    with Session(engine) as session:
        package = _stored_package(session.get(EditorialRun, raw_id))
    assert "Почему" not in _publication_text(package)


def _store_reviewed_story(
    engine, *, category="events", ownership="media", news_media=False, title=None,
):
    """A fully reviewed story from a verified media source on the normal (auto) path."""
    with Session(engine) as session:
        _, _, raw_id = prepare_service(session, category=category)
        item = session.get(RawItem, raw_id)
        source = session.get(Source, item.source_id)
        item.published_at = NOW
        source.ownership = ownership
        source.auto_publish = True
        session.commit()
        payload = package_payload()
        if title:
            item.title = payload["evidence"]["title"] = title
        if news_media:
            source.source_type = "news_media"
            session.commit()
        payload.update(version=2, policy_version="subscription-editorial-v2", raw_item_id=raw_id)
        payload["outcome"]["ranking"]["category"] = category
        payload["evidence"]["published_at"] = NOW.isoformat()
        payload["event"] = {
            "event_key": event_key(_candidate(item)),
            "editorial_rule_version": "belgrade-editorial-v2",
            "documents": [_snapshot_member(item, source)],
        }
        draft = parse({**payload, "reviews": payload["reviews"]}).outcome.draft
        for review in payload["reviews"]:
            review["reviewed_at"] = NOW.isoformat()
            review["draft_sha256"] = draft_sha256(draft)
        bind_context(payload)
        run = import_package(session, parse(payload), now=NOW)
        return raw_id, run.outcome["status"], run.outcome.get("reason")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "valid", "no_receipt", "changed", "expired", "different", "wrong_draft", "duplicate",
])
async def test_only_received_durable_media_gets_one_owner_window(engine, case):
    key, _, _ = _store_reviewed_story(
        engine, category="economy", news_media=True, title="Novi minimalac u Srbiji")
    with Session(engine) as session, session.begin():
        state = lifecycle_state(session, key, now=NOW)
        assert state["next_action"] == "owner_approval"
    args = dict(owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True)
    assert (await queue_owner_reviews(engine, ReviewBot(), **args))["queued"] == 1
    sent = NOW + timedelta(minutes=10)
    with Session(engine) as session, session.begin():
        card = session.scalar(select(Submission).where(Submission.kind == OWNER_REVIEW_KIND))
        card.created_at = sent
        if case == "no_receipt":
            card.telegram_message_id = None
        elif case == "changed":
            session.get(RawItem, key).title += "!"
        elif case == "different":
            card.payload = {**card.payload, "package_sha256": "1" * 64}
        elif case == "wrong_draft":
            card.payload = {**card.payload, "draft_sha256": "1" * 64}
        elif case == "duplicate":
            card.payload = {**card.payload, "version": 2}
    now = datetime.fromisoformat(state["deadline_at"]) if case == "expired" else sent
    with Session(engine) as session, session.begin():
        final = lifecycle_state(session, key, now=now)
        if case != "valid":
            assert final["deadline_at"] == state["deadline_at"]
            assert "owner_original_deadline_at" not in final
            return
        assert final["owner_original_deadline_at"] == state["deadline_at"]
        assert final["deadline_at"] == (sent+timedelta(hours=16)).isoformat()
        later = sent + timedelta(hours=13)
        assert lifecycle_state(session, key, now=later)["deadline_at"] == final["deadline_at"]
        assert not before_delivery_attempt(session, key, now=later, channel="owner")
        assert not before_delivery_attempt(session, key, now=later)
        assert lifecycle_state(session, key, now=sent+timedelta(hours=16))["reason"] == (
            "material_deadline_exceeded")


def test_response_window_is_capped_and_excludes_warnings():
    from relocant_media.services.material_lifecycle import _owner_response_end

    kwargs = dict(first=NOW, sent=NOW+timedelta(hours=5), published=NOW,
                  event_end=NOW+timedelta(hours=15))
    assert _owner_response_end(
        "utilities", "Prijava stanja brojila", **kwargs) == kwargs["event_end"]
    assert _owner_response_end("events", "Filmski festival", **kwargs) == kwargs["event_end"]
    assert _owner_response_end("utilities", "Upozorenje: stanje brojila", **kwargs) is None
    assert _owner_response_end("utilities", "RHMZ najavljuje sneg", **kwargs) is None
    assert _owner_response_end("transport", "Autobus", **kwargs) is None
    kwargs["event_end"] = None
    assert _owner_response_end("culture", "Festival", **kwargs) is None
    assert _owner_response_end("economy", "Minimalac", **kwargs) == NOW+timedelta(hours=20)


def _service_draft(engine, category):
    with Session(engine) as session:
        service, _, raw_id = prepare_service(session, category=category)
        item = session.get(RawItem, raw_id)
        item.published_at = NOW
        source = session.get(Source, item.source_id)
        source.ownership = "media"
        source.source_type = "news_media"
        source.auto_publish = True
        session.commit()
        run = service.prepare(raw_id)
        run.outcome = {**run.outcome, "status": "human_review",
                       "reason": "policy_requires_human_review"}
        session.get(Post, run.post_id).status = "human_review"
        session.commit()
        return raw_id


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["utilities", "schools", "economy"])
@pytest.mark.parametrize("prepared", [True, False])
async def test_media_service_draft_goes_only_to_exact_owner_decision(engine, category, prepared):
    if prepared:
        raw_id, status, reason = _store_reviewed_story(engine, category=category, news_media=True)
        assert (status, reason) == ("human_review", "package_requires_review")
    else:
        raw_id = _service_draft(engine, category)
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=NOW)
        assert state["next_action"] == ("owner_approval" if prepared else "owner_prepare"), state
        assert not before_delivery_attempt(session, raw_id, now=NOW)
        session.commit()
    provider = ReviewProvider()
    result = prepare_owner_decision_holds(engine, provider, _live, now=NOW)
    assert result == {"prepared": int(not prepared), "blocked": 0}
    assert provider.calls == ([] if prepared else ["independent_facts", "independent_utility"])
    with Session(engine) as session:
        assert lifecycle_state(session, raw_id, now=NOW)["next_action"] == "owner_approval"
        sweep = sweep_materials(session, city="belgrade", now=NOW)
        assert raw_id in sweep.excluded_ids
        assert not (sweep.due_ids or sweep.fallback_ids or sweep.rejection_audit_ids)
        assert not before_delivery_attempt(session, raw_id, now=NOW, channel="owner")
        assert not before_delivery_attempt(session, raw_id, now=NOW)
        session.commit()
    bot = ReviewBot()
    args = dict(owner_user_id=OWNER, owner_chat_id=OWNER_CHAT, enabled=True)
    assert (await queue_owner_reviews(engine, bot, **args))["queued"] == 1
    assert (await queue_owner_reviews(engine, bot, **args))["queued"] == 0
    with Session(engine) as session:
        review = session.scalar(select(Submission).where(Submission.kind == OWNER_REVIEW_KIND))
        run = session.get(EditorialRun, raw_id)
        assert review.status == "pending"
        assert review.payload["package_sha256"] == run.outcome["_package_sha256"]
        assert run.delivery_status == "pending"
        assert lifecycle_state(session, raw_id, now=NOW)["deadline_at"] == state["deadline_at"]
        publisher = Publisher()
        package = _stored_package(run)
        with pytest.raises(DeliveryBlockedError):
            await deliver_owner_approved(
                session, review, publisher, live_documents=_live(package),
                target_channel_id=APPROVED_CHANNEL_ID, enabled=True)
        assert not publisher.calls
        assert _press(session, review.id, "publish").accepted
        session.commit()
        assert lifecycle_state(session, raw_id, now=NOW)["next_action"] == "owner_delivery"
        assert not before_delivery_attempt(session, raw_id, now=NOW)
        result = await deliver_owner_approved(
            session, review, publisher, live_documents=_live(package),
            target_channel_id=APPROVED_CHANNEL_ID, enabled=True)
        assert result.message_id == 777 and len(publisher.calls) == 1


@pytest.mark.parametrize("issue", [
    "hash", "changed_draft", "unapproved", "evidence", "wrong_category", "receipt",
    "high_risk", "source_disabled", "sensitive", "changed_source", "expired", "sensitive_scope",
])
def test_service_review_never_overrides_other_blocks(engine, issue):
    if issue == "sensitive":
        raw_id = _service_draft(engine, "schools")
    else:
        raw_id, _, _ = _store_reviewed_story(engine, category="utilities", news_media=True)
    with Session(engine) as session:
        run = session.get(EditorialRun, raw_id)
        post = session.get(Post, run.post_id)
        source = session.get(Source, session.get(RawItem, raw_id).source_id)
        if issue == "hash":
            run.outcome = {**run.outcome, "_package_sha256": "0" * 64}
        elif issue == "unapproved":
            package = _stored_package(run)
            held = package.reviews[0].model_copy(update={"verdict": "hold"})
            package = package.model_copy(update={"reviews": (held, package.reviews[1])})
            run.outcome = {**run.outcome, "_package": package.model_dump(mode="json"),
                           "_package_sha256": _package_hash(package)}
        elif issue == "sensitive_scope":
            package = _stored_package(run)
            reviews = tuple(r.model_copy(update={"facts_check": r.facts_check.model_copy(
                update={"publication_scope": "sensitive_substance"})})
                if r.role == "facts" else r for r in package.reviews)
            package = package.model_copy(update={"reviews": reviews})
            run.outcome = {**run.outcome, "_package": package.model_dump(mode="json"),
                           "_package_sha256": _package_hash(package)}
        elif issue == "changed_draft":
            post.title += " Изменение"
        elif issue == "evidence":
            run.evidence = {**run.evidence, "documents": []}
        elif issue == "wrong_category":
            post.category = "politics"
        elif issue == "receipt":
            run.staging_message_id = 44
        elif issue == "high_risk":
            source.high_risk = True
        elif issue == "source_disabled":
            source.auto_publish = False
        elif issue == "sensitive":
            post.title = "Пропал школьник"
            run.outcome = {**run.outcome, "draft": {**run.outcome["draft"], "title": post.title}}
        elif issue == "changed_source":
            run.outcome = {**run.outcome, "reason": "source_changed_requires_review"}
        session.commit()
        now = NOW
        if issue == "expired":
            state = lifecycle_state(session, raw_id, now=NOW)
            now = datetime.fromisoformat(state["deadline_at"])
        state = lifecycle_state(session, raw_id, now=now)
        assert state["state"] == "blocked"
        assert not before_delivery_attempt(session, raw_id, now=now, channel="owner")
        assert not before_delivery_attempt(session, raw_id, now=now)
        session.commit()
    assert not pending_owner_decision_holds(engine, now=now)


@pytest.mark.parametrize("category", ["politics", "crime", "law", "medicine", "unknown"])
def test_other_media_holds_keep_their_block(engine, category):
    raw_id = _service_draft(engine, category)
    with Session(engine) as session:
        state = lifecycle_state(session, raw_id, now=NOW)
        assert state["reason"] == "separate_publication_approval_required"
        session.commit()
    assert not pending_owner_decision_holds(engine, now=NOW)


@pytest.mark.asyncio
async def test_verified_media_story_publishes_on_the_normal_path_without_the_owner(engine):
    raw_id, status, reason = _store_reviewed_story(engine, category="transport")
    assert (status, reason) == ("ready", "package_independently_reviewed")
    publisher = Publisher()
    with Session(engine) as session:
        result = await deliver_reviewed(
            session, raw_id, publisher, target_channel_id=APPROVED_CHANNEL_ID, enabled=True,
        )
        assert result.message_id == 777
        assert publisher.calls[0].endswith("Источник: https://www.beograd.rs/example.html")


@pytest.mark.asyncio
async def test_legacy_event_media_package_waits_for_its_place_before_delivery(engine):
    raw_id, status, reason = _store_reviewed_story(engine)
    # Старый пакет и его исходные одобрения не переписываются задним числом.
    assert (status, reason) == ("ready", "package_independently_reviewed")
    publisher = Publisher()
    with Session(engine) as session:
        with pytest.raises(DeliveryBlockedError, match="event_place_requires_verification"):
            await deliver_reviewed(session, raw_id, publisher,
                target_channel_id=APPROVED_CHANNEL_ID, enabled=True)
    assert publisher.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("category", "ownership"), [("politics", "media"), ("law", "media"),
                                                      ("events", "unknown")])
async def test_media_never_auto_publishes_high_risk_topics_and_unknown_sources_never_publish(
        engine, category, ownership):
    raw_id, status, _ = _store_reviewed_story(engine, category=category, ownership=ownership)
    publisher = Publisher()
    with Session(engine) as session:
        with pytest.raises(DeliveryBlockedError):
            await deliver_reviewed(
                session, raw_id, publisher, target_channel_id=APPROVED_CHANNEL_ID, enabled=True,
            )
    assert publisher.calls == []
