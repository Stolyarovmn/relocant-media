"""Подхват открытого резерва в том же каноническом цикле Actions."""

from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from relocant_media.ai.diagnostics import ReviewEvidenceChanged
from relocant_media.ai.openai_responses import (
    OpenAICycleBudgetExceeded,
    OpenAIQuotaUnavailable,
    OpenAIReserveError,
)
from relocant_media.ai.provider import StructuredOutputError
from relocant_media.domain.freshness import RESERVE_MIN_REMAINING as MIN_REMAINING
from relocant_media.ops.gpt_export_receipt import require_public_documents
from relocant_media.ops.gpt_fallback_worker import (
    FallbackClaimError,
    _claim_fallback,
    _ensure_fallback_lease,
    _fail_claimed_fallback,
    _owns_fallback_lease,
)
from relocant_media.ops.material_errors import material_failure, reserve_audit_scheduled
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services.gpt_fallback import (
    FallbackValidationError,
    HostedSelection,
    build_hosted_requests,
    validate_fallback_candidate,
)
from relocant_media.services.material_lifecycle import (
    after_result,
    lifecycle_state,
    release_fallback_attempt,
    response_deadline,
)
from relocant_media.storage.locks import lock_editorial_city


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _budget_stop(
    materials: list[dict[str, Any]], unstarted: list[dict[str, Any]], *,
    resume_by: datetime | None = None,
) -> dict[str, Any]:
    deadlines = [datetime.fromisoformat(row["respond_by"]) for row in unstarted]
    if resume_by is not None:
        deadlines.append(resume_by)
    return {"status": "budget_or_provider_unavailable", "materials": materials,
            "not_started_count": len(unstarted),
            **({"first_respond_by": min(deadlines).isoformat()} if deadlines else {})}


def _confirmed_tail(report: dict[str, Any], rows: list[dict[str, Any]],
                    remaining: list[int], calls: int, ranked_ids: tuple[int, ...] = ()) -> bool:
    """Расширение доступно только нетронутому второму пакету после пяти решений."""
    errors = report.get("processing_errors")
    if report.get("queue_only") is not True or len(rows) != 5 or not 1 <= len(remaining) <= 5:
        return False
    done = [row.get("raw_item_id") for row in rows]
    actual = [*done, *remaining]
    if (not all(type(i) is int and i > 0 for i in actual)
            or len(set(actual)) != len(actual)):
        return False
    if ranked_ids:
        # После 429 весь проход посвящён нетронутым темам исходного сравнения.
        # Закрываем перенос, даже если при повторной проверке отпала одна тема.
        offered = report.get("lifecycle_fallback_ids")
        if (report.get("queue_first") or report.get("extension_stop") or errors != []
                or report.get("processed_raw_item_ids") != [] or not isinstance(offered, list)
                or not all(type(i) is int for i in (*ranked_ids, *offered))
                or Counter(ranked_ids) != Counter(actual) or Counter(offered) != Counter(actual)):
            return False
    else:
        tail = report.get("error_media_tail_ids")
        if (report.get("queue_first") is not True or report.get("extension_stop") != "errors"
                or not isinstance(errors, list) or len(errors) != 5 or not isinstance(tail, list)
                or not all(isinstance(e, dict) and e.get("scope") == "gemini_5xx" for e in errors)):
            return False
        failed = [e.get("raw_item_id") for e in errors]
        if (not all(type(i) is int for i in failed + tail)
                or Counter(failed) != Counter(done) or Counter(tail) != Counter(remaining)):
            return False
    offset = 0
    for row in rows:
        size = row.get("call_count")
        decision, state = row.get("status"), row.get("lifecycle_state")
        closed = decision in ("skipped", "human_review", "blocked") and state == "blocked"
        review = (decision == "human_review" and state == "waiting"
                  and row.get("lifecycle_reason") == "waiting_for_owner_review_preparation")
        if (not (closed or review or reserve_audit_scheduled(row) or decision == state == "ready")
                or type(row.get("call_offset")) is not int or row["call_offset"] != offset
                or type(size) is not int or size < 1):
            return False
        offset += size
    return offset == calls


def _settled_for_queue(raw_id: int, result: dict[str, Any], state: dict[str, Any]) -> bool:
    """Результат сохранён, дальнейшая работа по теме назначена отдельно."""
    if (result.get("raw_item_id") != raw_id or state.get("raw_item_id") != raw_id
            or state.get("lifecycle_root_raw_id") or state.get("replacement_raw_item_id")
            or type(state.get("delivery_attempts")) is not int or state["delivery_attempts"] != 0
            or "next_action" not in state):
        return False
    if state.get("state") == "blocked" and state["next_action"] is None:
        return result.get("status") in ("skipped", "blocked", "human_review")
    if result.get("status") == "skipped" and result.get("reason") == "ranking_rejected":
        return (state.get("state") == "waiting" and state["next_action"] == "audit_rejection"
                and state.get("reason") == "rejection_requires_audit"
                and state.get("retry_authorized") is False
                and state.get("attempt_kind") == "fallback"
                and state.get("fallback_attempts") == 1 and state.get("audit_attempts") == 0
                and isinstance(state.get("first_reserve_rejection_at"), str)
                and state["first_reserve_rejection_at"] == state.get("next_attempt_at"))
    if result.get("status") != "human_review" or state.get("state") != "waiting":
        return False
    if state["next_action"] in ("owner_prepare", "owner_approval"):
        return True
    # №24133 и №24149. Уточнение места, фактов или обоснования остаётся
    # отдельной задачей исходной версии. Повторный захват здесь исключён.
    return (state["next_action"] == "repair"
            and isinstance(result.get("reason"), str) and bool(result["reason"])
            and state.get("reason") == result["reason"]
            and isinstance(state.get("next_attempt_at"), str) and bool(state["next_attempt_at"])
            and state.get("retry_authorized") is False)


def run_hosted_fallback(
    engine: Engine, cycle_id: int, *,
    prepare: Callable[[int], dict[str, Any]], check_access: Callable[[], None],
    can_start: Callable[[], bool], clock: Callable[[], datetime] = _utc_now,
    skip_raw_id: int | None = None,
    current_only: bool = False,
    selection: HostedSelection | None = None,
    model_calls: Callable[[], int] | None = None,
    share_calls: Callable[[int], None] | None = None,
    ranked_ids: tuple[int, ...] = (),
) -> dict[str, Any]:
    """Использовать существующий лимит GPT и журнал, затем общую очередь доставки."""
    selection = selection or HostedSelection()
    selection.skip_raw_id = skip_raw_id
    with Session(engine) as session:
        requests = build_hosted_requests(session, now=clock(), cycle_id=cycle_id,
                                         minimum_response_time=MIN_REMAINING,
                                         current_only=current_only, selection=selection)
    packets = {}
    candidates = []
    for request in requests:
        require_public_documents(request)
        for row in request["candidates"]:
            raw_id = row["raw_item_id"]
            if raw_id in packets or raw_id == skip_raw_id:
                raise ValueError("Повтор или изолированный номер в резерве")
            packets[raw_id] = request
            candidates.append(row)
    if not candidates:
        skipped = skip_raw_id is not None and skip_raw_id in selection.decisions
        return {"status": "no_valid_candidates" if skipped else "no_pending_candidates",
                "materials": []}
    try:
        check_access()
    except OpenAICycleBudgetExceeded:
        return _budget_stop([], candidates)
    except OpenAIQuotaUnavailable:
        return {"status": "provider_quota_exceeded", "materials": []}
    except OpenAIReserveError as error:
        return {"status": "provider_unavailable", "reason": str(error), "materials": []}

    materials: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidates):
        if (index == 5 and share_calls and model_calls and current_only
                and selection.resume_ids is None and skip_raw_id is None):
            with Session(engine) as session:
                cycle = session.get(SchedulerRun, cycle_id)
                remaining = [row["raw_item_id"] for row in candidates[index:]]
                if (cycle and cycle.status == "partial" and _confirmed_tail(
                        cycle.details, materials, remaining, model_calls(), ranked_ids)):
                    share_calls(len(remaining))
        now = clock()
        if not can_start():
            return _budget_stop(materials, candidates[index:])
        raw_id = candidate["raw_item_id"]
        if datetime.fromisoformat(candidate["respond_by"]) < now + MIN_REMAINING:
            selection.decisions[raw_id] = "deadline"
            continue
        with Session(engine) as session:
            try:
                validate_fallback_candidate(session, packets[raw_id], raw_id, now=now)
                lease = _claim_fallback(session, raw_id, now=now)
            except (FallbackValidationError, FallbackClaimError):
                selection.decisions[raw_id] = "validation_or_claim"
                continue
        if lease is None:
            selection.decisions[raw_id] = "not_claimed"
            continue
        stage = "prepare"
        offset = model_calls() if model_calls else 0
        try:
            result = prepare(raw_id)
            if result["raw_item_id"] != raw_id:
                # Для замены источника решение относится к новому номеру.
                selection.decisions[raw_id] = "source_replaced"
            stage = "lease"
            with Session(engine) as session:
                completed = clock()
                _ensure_fallback_lease(session, raw_id, lease, now=completed)
                stage = "lifecycle"
                state = after_result(session, result["raw_item_id"], now=completed)
                stage = "commit"
                session.commit()
        except OpenAIQuotaUnavailable:
            with Session(engine) as session:
                lock_editorial_city(session, "belgrade")
                if _owns_fallback_lease(session, raw_id, lease):
                    release_fallback_attempt(session, raw_id, now=clock())
                session.commit()
            return {"status": "provider_quota_exceeded", "materials": materials}
        except Exception as error:
            if stage == "prepare" and isinstance(error, OpenAICycleBudgetExceeded):
                # No request was sent for this step. Only the current holder can
                # release the attempt, and normal expiry/receipt checks still apply.
                resume_by = None
                with Session(engine) as session:
                    lock_editorial_city(session, "belgrade")
                    if _owns_fallback_lease(session, raw_id, lease):
                        stopped = clock()
                        release_fallback_attempt(session, raw_id, now=stopped, cycle_budget=True)
                        state = lifecycle_state(session, raw_id, now=stopped)
                        waiting = state["state"] in {"waiting", "waiting_fallback"}
                        if waiting:
                            resume_by = response_deadline(session, raw_id)
                        materials.append({"raw_item_id": raw_id,
                                          "status": "waiting" if waiting else "blocked",
                                          "reason": "cycle_budget_exhausted",
                                          "lifecycle_state": state["state"],
                                          "lifecycle_reason": state["reason"]})
                        if (str(error) == "call_budget" and model_calls
                                and state["state"] == "waiting"
                                and state.get("next_action") == "retry_prepare"
                                and state.get("fallback_attempts") == 0
                                and state.get("fallback_reply_lease") is None
                                and state.get("attempt_kind") is None):
                            # В №24097 лимит прервал работу над отложенной темой
                            # до первой попытки Gemini. Фиксируем возврат только
                            # после проверки прежнего ожидания и снятия захвата.
                            quota = (state.get("reason") == "primary_quota_cooldown"
                                     and state.get("attempts") == state.get("audit_attempts") == 0
                                     and state.get("deferred_primary_at") is not None)
                            if quota or state.get("reason") == "processing_error":
                                materials[-1].update(retry_released=True, call_offset=offset,
                                                     call_count=model_calls() - offset)
                    else:
                        materials.append({"raw_item_id": raw_id, "status": "failed",
                                          "reason": "claim_lost"})
                    session.commit()
                return _budget_stop(materials, candidates[index+1:], resume_by=resume_by)
            closed = _fail_claimed_fallback(engine, raw_id, lease, error, now=clock())
            failed = {"raw_item_id": raw_id, "status": "failed", "failure_step": stage,
                      **material_failure(error)}
            if closed:
                failed.update(lifecycle_state="blocked", lifecycle_reason=closed)
                if (stage == "prepare" and model_calls and (
                        isinstance(error, ReviewEvidenceChanged)
                        or failed.get("scope") == "material_format")):
                    failed.update(call_offset=offset, call_count=model_calls() - offset)
            if isinstance(error, StructuredOutputError) and error.stage:
                failed["error_stage"] = error.stage
            materials.append(failed)
        else:
            materials.append({
                "raw_item_id": result["raw_item_id"], "status": result["status"],
                "reason": result["reason"], "lifecycle_state": state["state"],
                "lifecycle_reason": state["reason"],
            })
            if model_calls:
                materials[-1].update(call_offset=offset, call_count=model_calls() - offset)
                if _settled_for_queue(raw_id, result, state):
                    materials[-1]["settled_for_queue"] = True
    return {"status": "processed" if materials else "no_valid_candidates", "materials": materials}
