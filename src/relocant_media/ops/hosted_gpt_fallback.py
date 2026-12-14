"""Подхват открытого резерва в том же каноническом цикле Actions."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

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
from relocant_media.ops.material_errors import material_failure
from relocant_media.services.gpt_fallback import (
    FallbackValidationError,
    build_request,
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


def run_hosted_fallback(
    engine: Engine, cycle_id: int, *,
    prepare: Callable[[int], dict[str, Any]], check_access: Callable[[], None],
    can_start: Callable[[], bool], clock: Callable[[], datetime] = _utc_now,
    skip_raw_id: int | None = None,
    current_only: bool = False,
) -> dict[str, Any]:
    """Использовать существующий лимит GPT и журнал, затем общую очередь доставки."""
    with Session(engine) as session:
        now = clock()
        request = build_request(session, now=now, scheduler_run_id=cycle_id,
                                minimum_response_time=MIN_REMAINING, include_linked_flights=False)
        if request is None and not current_only:
            request = build_request(session, now=now, minimum_response_time=MIN_REMAINING,
                                    include_linked_flights=False)
        if request is None:
            return {"status": "no_pending_candidates", "materials": []}
        require_public_documents(request)
    candidates = [row for row in request["candidates"] if row["raw_item_id"] != skip_raw_id]
    if not candidates:
        return {"status": "no_valid_candidates", "materials": []}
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
        now = clock()
        if not can_start():
            return _budget_stop(materials, candidates[index:])
        if datetime.fromisoformat(candidate["respond_by"]) < now + MIN_REMAINING:
            continue
        raw_id = candidate["raw_item_id"]
        with Session(engine) as session:
            try:
                validate_fallback_candidate(session, request, raw_id, now=now)
                lease = _claim_fallback(session, raw_id, now=now)
            except (FallbackValidationError, FallbackClaimError):
                continue
        if lease is None:
            continue
        stage = "prepare"
        try:
            result = prepare(raw_id)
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
            if isinstance(error, StructuredOutputError) and error.stage:
                failed["error_stage"] = error.stage
            materials.append(failed)
        else:
            materials.append({
                "raw_item_id": result["raw_item_id"], "status": result["status"],
                "reason": result["reason"], "lifecycle_state": state["state"],
                "lifecycle_reason": state["reason"],
            })
    return {"status": "processed" if materials else "no_valid_candidates", "materials": materials}
