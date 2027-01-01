"""Report a bounded, sanitized decision summary from a private Actions snapshot."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from relocant_media.ai.diagnostics import (
    AI_PHASES,
    gemini_preselection_phase,
    review_format_summary,
)
from relocant_media.domain.audience import local_road_closure, local_utility_notice
from relocant_media.domain.event_map_policy import event_map_review_reason
from relocant_media.domain.flight_notices import city_carriers
from relocant_media.domain.map_links import is_map_event_url
from relocant_media.domain.policy import HIGH_RISK_CATEGORIES, OWNER_DECISION_REASONS
from relocant_media.domain.quiet_hours import QUIET_END, QUIET_START, QUIET_ZONE
from relocant_media.domain.roundup_receipt import ROUNDUP_RECEIPT, RoundupProof, confirmed_roundup
from relocant_media.ops.collection_timing import COLLECTION_GROUPS
from relocant_media.ops.material_errors import lifecycle_at_error
from relocant_media.ops.ssh_state_client import SSHConfig, SSHStateClient
from relocant_media.queue_limits import MAX_PRIMARY_ITEMS
from relocant_media.services.editorial_flow import late_freshness_triage

_TOKEN = re.compile(r"[a-zA-Z0-9_.:-]{1,80}")
_PRIMARY_STAGES = ("collection", "candidate_selection", "batch_preselection", "material_review",
                   "remaining_scan")
_CITY_NAMES = ("Белград", "Београд", "Beograd", "Belgrade")
_CITY_MENTION = re.compile(r"\b(?:" + "|".join(_CITY_NAMES) + r")\w*\b", re.I)
_OUTSIDE_CITY_TRANSPORT = re.compile(
    r"\b(?:пограничн\w*\s+переход\w*|погранпереход\w*|"
    r"авиарейс\w*|авиакомпани\w*|перел[её]т\w*)\b",
    re.I,
)
_FLIGHT = re.compile(r"\bрейс\w*\b", re.I)
_WATER_NOTICE_SOURCES = frozenset({"bvk_planned_works", "bvk_outage_news"})


def _token(value: object) -> str | None:
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else None


def _reported_decision(
    status: object, reason: object, delivery: object, has_post: bool,
    previous_status: object, previous_reason: object,
) -> tuple[str | None, str | None]:
    if (
        status == "blocked" and reason == "lifecycle_separate_publication_approval_required"
        and delivery == "pending" and not has_post
        and previous_status == "skipped" and previous_reason == "ranking_rejected"
    ):
        return "skipped", "ranking_rejected"
    return _token(status), _token(reason)


def _safe_durations(value: object, names: tuple[str, ...]) -> dict[str, float]:
    if not isinstance(value, dict):
        return {}
    return {
        name: round(seconds, 3) for name in names
        if isinstance(seconds := value.get(name), (int, float))
        and not isinstance(seconds, bool) and 0 <= seconds <= 24 * 60 * 60
    }


def _map_applicability(
    outcome: dict[str, Any], message_id: int, category: str, title: str, body: str,
    source_id: str | None,
) -> bool | None:
    """Whether the city map applies, independently of a confirmed delivery."""
    package = outcome.get("_package")
    package = package if isinstance(package, dict) else {}
    presentation = package.get("presentation")
    if isinstance(presentation, dict) and (
        presentation.get("event_place") or presentation.get("native_map")
    ):
        return True
    receipt = outcome.get("_rich_delivery")
    if (isinstance(receipt, dict) and receipt.get("message_ids") == [message_id]
            and isinstance(url := receipt.get("map_url"), str) and is_map_event_url(url)):
        return True
    if event_map_review_reason(None, category, title, body, current_delivery=True, city="belgrade"):
        return True
    if category == "transport":
        if source_id == "bgsaobracaj_notices" or local_road_closure(title, body, _CITY_MENTION):
            return True
        lead = body.partition("\n\n")[0]
        if _OUTSIDE_CITY_TRANSPORT.search(f"{title}\n{lead}") or (
            _FLIGHT.search(title)
            and any(pattern.search(title) for pattern in city_carriers("belgrade").values())
        ):
            return False
        return None
    if category == "utilities":
        if source_id == "beoelektrane_network_works":
            return False  # В Mini App есть слои воды и света.
        if source_id and (source_id in _WATER_NOTICE_SOURCES
                          or source_id.startswith("eds_belgrade_outages_")):
            return True
        evidence = package.get("evidence")
        if isinstance(evidence, dict) and all(isinstance(evidence.get(key), str) for key in (
            "source_id", "url", "title", "body",
        )):
            if local_utility_notice(evidence["source_id"], evidence["url"], evidence["title"],
                                    evidence["body"]):
                return True
        return None
    return False


def _map_button_evidence(outcome: dict[str, Any], message_id: int) -> str:
    receipt = outcome.get("_rich_delivery")
    if not isinstance(receipt, dict):
        package = outcome.get("_package")
        presentation = package.get("presentation") if isinstance(package, dict) else None
        if (isinstance(presentation, dict) and presentation.get("source_map")
                and not (presentation.get("event_place") or presentation.get("native_map"))):
            return "source_map_only_in_package"
        return "receipt_not_recorded"
    if receipt.get("state") != "sent":
        return "receipt_not_confirmed"
    if receipt.get("message_ids") != [message_id]:
        return "receipt_message_mismatch"
    url = receipt.get("map_url")
    if url in (None, ""):
        return "sent_without_map_url"
    return "confirmed" if isinstance(url, str) and is_map_event_url(url) else "invalid_map_url"


def _media_first_attempts(db: sqlite3.Connection, bounds: tuple[str, str]) -> dict[str, Any]:
    """Причины исчезновения из очереди. Наружу выходят только счётчики и номера циклов."""
    windows = db.execute(
        """SELECT id, julianday(started_at) FROM scheduler_run
           WHERE task_key = 'editorial-primary:belgrade'
             AND julianday(started_at) BETWEEN julianday(?) AND julianday(?)
           ORDER BY started_at DESC, id DESC LIMIT 8""", bounds,
    ).fetchall()
    rows = db.execute(
        """SELECT l.status, json_extract(l.details, '$.reason'),
                  julianday(json_extract(l.details, '$.updated_at')),
                  julianday(json_extract(l.details, '$.first_seen_at')),
                  julianday(json_extract(l.details, '$.deadline_at')) - julianday(?)
           FROM scheduler_run l
           JOIN raw_item r ON r.id = json_extract(l.details, '$.raw_item_id')
           JOIN source s ON s.id = r.source_id
           WHERE l.task_type = 'material_lifecycle' AND l.city = 'belgrade'
             AND s.city = 'belgrade' AND s.ownership = 'media' AND s.source_type = 'news_media'
             AND (l.status = 'waiting' OR (l.status = 'blocked' AND
                 julianday(json_extract(l.details, '$.updated_at')) BETWEEN
                 julianday(?) AND julianday(?)))
             AND json_extract(l.details, '$.attempts') = 0
             AND json_extract(l.details, '$.fallback_attempts') = 0
             AND json_extract(l.details, '$.audit_attempts') = 0
             AND json_extract(l.details, '$.delivery_attempts') = 0
             AND json_extract(l.details, '$.lifecycle_root_raw_id') IS NULL
             AND json_extract(l.details, '$.replacement_raw_item_id') IS NULL""",
        (bounds[1], *bounds),
    )
    closed: Counter[str] = Counter()
    by_window: dict[int, Counter[str]] = {}
    waiting = quota = near = 0
    for status, reason, updated, seen, left in rows:
        if status == "waiting":
            waiting += 1
            quota += int(reason == "primary_quota_cooldown")
            near += int(left is not None and left <= 90 / 1440)
            continue
        if seen is None or updated is None or (seen >= updated and reason not in (
                "media_story_grouped", "jev_politics", "jev_noise", "jev_repeat")):
            continue
        key = reason if reason in (
            "source_or_evidence_changed", "event_duplicate_confirmed",
            "media_story_grouped", "jev_politics", "jev_noise", "jev_repeat",
            "related_delivery_reconciliation_required", "separate_publication_approval_required",
            "material_deadline_exceeded", "publication_outside_news_window", "event_expired",
            "disruption_already_resolved", "publication_older_than_seven_days",
        ) else "other"
        closed[key] += 1
        for cycle_id, start in windows:
            if updated >= start:
                by_window.setdefault(cycle_id, Counter())[key] += 1
                break
    return {"waiting": waiting, "quota_waiting": quota, "within_90m": near,
            "closed_today": dict(closed), "closed_by_window": [
                {"since_run_id": key, "counts": dict(by_window[key])}
                for key, _ in windows if key in by_window]}


def _media_owner_backlog(db: sqlite3.Connection, now: str) -> dict[str, int]:
    """Остаток всех дней. Ожидание решения и отсутствие попыток считаем отдельно."""
    from relocant_media.services.material_lifecycle import _OWNER_RETRY_PHASES

    rows = db.execute(
        """SELECT json_extract(l.details, '$.next_action'),
                  json_extract(l.details, '$.owner_prepare_attempts'),
                  json_extract(l.details, '$.owner_prepare_interrupted'),
                  julianday(json_extract(l.details, '$.deadline_at')) <= julianday(?),
                  julianday(json_extract(l.details, '$.owner_gemini_until')) > julianday(?),
                  julianday(json_extract(l.details, '$.owner_prepare_after')) > julianday(?)
           FROM scheduler_run l
           JOIN raw_item r ON r.id = json_extract(l.details, '$.raw_item_id')
           JOIN source s ON s.id = r.source_id
           WHERE l.city = 'belgrade' AND l.task_type = 'material_lifecycle'
             AND l.status = 'waiting' AND json_extract(l.details, '$.state') = 'waiting'
             AND json_extract(l.details, '$.next_action') IN ('owner_prepare', 'owner_approval')
             AND json_extract(l.details, '$.lifecycle_root_raw_id') IS NULL
             AND json_extract(l.details, '$.replacement_raw_item_id') IS NULL
             AND s.city = 'belgrade' AND s.ownership = 'media' AND s.source_type = 'news_media'""",
        (now, now, now),
    )
    counts = dict.fromkeys(("past_deadline", "owner_approval", "attempts_exhausted",
                            "gemini_paused", "retry_later", "awaiting_check"), 0)
    for action, attempts, phase, expired, paused, later in rows:
        if expired:
            counts["past_deadline"] += 1
        elif action == "owner_approval":
            counts["owner_approval"] += 1
        elif type(attempts) is int and attempts >= (
                3 if phase in _OWNER_RETRY_PHASES or paused else 2):
            counts["attempts_exhausted"] += 1
        elif paused:
            counts["gemini_paused"] += 1
        else:
            counts["retry_later" if later else "awaiting_check"] += 1
    return counts


def _waiting_audits(db: sqlite3.Connection, now: str) -> dict[str, int]:
    """Все ожидающие перепроверки на момент снимка, включая отложенные до срока."""
    rows = db.execute(
        """SELECT json_extract(details, '$.reason') = 'primary_quota_cooldown'
                     AND json_extract(details, '$.next_attempt_at') =
                         json_extract(details, '$.deadline_at'),
                  ROUND((julianday(json_extract(details, '$.deadline_at')) - julianday(?))
                        * 86400, 3)
           FROM scheduler_run
           WHERE city = 'belgrade' AND task_type = 'material_lifecycle' AND status = 'waiting'
             AND json_extract(details, '$.state') = 'waiting'
             AND json_extract(details, '$.next_action') = 'audit_rejection'
             AND json_extract(details, '$.lifecycle_root_raw_id') IS NULL""", (now,),
    )
    waiting = quota = near = overdue = 0
    for paused, seconds in rows:
        waiting += 1
        quota += bool(paused)
        if seconds is not None:
            overdue += seconds <= 0
            near += 0 < seconds <= 3600
    return {"waiting": waiting, "quota_until_deadline": quota, "within_60m": near,
            "past_deadline": overdue}


def _daily_queue_flow(db: sqlite3.Connection, bounds: tuple[str, str]) -> dict[str, int]:
    """Raw inputs, primary work and expirations have different counting units."""
    ingested = db.execute(
        """SELECT COUNT(*) FROM raw_item r JOIN source s ON s.id = r.source_id
           WHERE s.city = 'belgrade'
             AND julianday(r.ingested_at) BETWEEN julianday(?) AND julianday(?)""", bounds,
    ).fetchone()[0]
    processed, distinct = db.execute(
        """SELECT COUNT(*), COUNT(DISTINCT item.value)
           FROM scheduler_run run, json_each(run.details, '$.processed_raw_item_ids') item
           WHERE run.task_key = 'editorial-primary:belgrade'
             AND julianday(run.started_at) BETWEEN julianday(?) AND julianday(?)
             AND item.type = 'integer' AND item.value > 0""", bounds,
    ).fetchone()
    # Exclude intake-time rejects, linked aliases and anything already reviewed.
    rows = db.execute(
        """WITH expired AS (
             SELECT json_extract(l.details, '$.reason') AS reason,
                    json_extract(l.details, '$.updated_at') AS closed_at,
                    COALESCE(json_extract(l.details, '$.replacement_raw_item_id'),
                             json_extract(l.details, '$.raw_item_id')) AS raw_id
             FROM scheduler_run l
             WHERE l.task_type = 'material_lifecycle' AND l.city = 'belgrade'
               AND l.status = 'blocked'
               AND julianday(json_extract(l.details, '$.updated_at'))
                   BETWEEN julianday(?) AND julianday(?)
               AND julianday(json_extract(l.details, '$.first_seen_at'))
                   < julianday(json_extract(l.details, '$.updated_at'))
               AND json_extract(l.details, '$.attempts') = 0
               AND json_extract(l.details, '$.fallback_attempts') = 0
               AND json_extract(l.details, '$.audit_attempts') = 0
               AND json_extract(l.details, '$.delivery_attempts') = 0
               AND json_extract(l.details, '$.lifecycle_root_raw_id') IS NULL
           )
           SELECT x.reason, x.closed_at, e.raw_item_id, e.outcome
           FROM expired x LEFT JOIN editorial_run e ON e.raw_item_id = x.raw_id
           WHERE x.reason IN ('material_deadline_exceeded', 'publication_outside_news_window',
                              'publication_older_than_seven_days', 'event_expired',
                              'disruption_already_resolved', 'guide_verification_expired')
             AND (e.raw_item_id IS NULL OR (
                  e.post_id IS NULL AND e.staging_message_id IS NULL
                  AND e.delivery_status = 'pending'
                  AND json_extract(e.outcome, '$.triage_version') = 'freshness-v1'))""", bounds,
    )
    deadline = stale = 0
    for reason, closed_at, reviewed_id, outcome in rows:
        if reviewed_id is not None:
            # Accept only the same zero-call, post-closure marker as the public panel.
            try:
                stamp = datetime.fromisoformat(closed_at)
            except (TypeError, ValueError):
                continue
            if stamp.tzinfo is None or not late_freshness_triage(json.loads(outcome), stamp):
                continue
        if reason == "material_deadline_exceeded":
            deadline += 1
        else:
            stale += 1
    return {"raw_ingested": ingested, "primary_processed": processed,
            "primary_processed_distinct": distinct, "deadline_before_first_attempt": deadline,
            "stale_before_first_attempt": stale}


def _approval_stop(outcome: dict[str, Any]) -> str:
    """Общий запрет выпуска сам по себе не доказывает чувствительность сюжета."""
    ranking = outcome.get("ranking")
    category = ranking.get("category") if isinstance(ranking, dict) else None
    if isinstance(category, str) and category in HIGH_RISK_CATEGORIES | {"health"}:
        return "category_or_source"
    block = outcome.get("_lifecycle_block")
    prior = block.get("previous_reason") if isinstance(block, dict) else None
    if isinstance(prior, str) and prior.startswith("draft_coverage_"):
        return "coverage"
    package = outcome.get("_package")
    reviews = package.get("reviews") if isinstance(package, dict) else None
    if not isinstance(reviews, list) or len(reviews) != 2 or not all(
            isinstance(r, dict) for r in reviews):
        return "category_or_source"
    for review in reviews:
        check = review.get("facts_check")
        if review.get("role") == "facts" and isinstance(check, dict):
            if check.get("publication_scope") == "sensitive_substance":
                return "sensitive"
            if check.get("publication_scope") == "uncertain":
                return "uncertain"
    if any(r.get("verdict") != "approve" or r.get("flags") for r in reviews):
        return "review_blocked"
    return "category_or_source"


def observe_day(snapshot: Path, now: datetime) -> dict[str, Any]:
    """Аудит календарного дня: только публичные номера, счётчики и коды причин.

    Отсутствие записи о кнопке означает необходимость проверки, а не доказанное
    отсутствие кнопки: старые кнопки могли быть добавлены отдельным backfill.
    """
    if now.tzinfo is None:
        raise ValueError("audit time must include timezone")
    local = now.astimezone(QUIET_ZONE)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    bounds = (start.astimezone(UTC).isoformat(), min(now, end).astimezone(UTC).isoformat())
    evening = datetime.combine(local.date() - timedelta(days=1), QUIET_START, QUIET_ZONE)
    morning = datetime.combine(local.date(), QUIET_END, QUIET_ZONE)
    evening_stamp = evening.astimezone(UTC).isoformat()
    morning_stamp = morning.astimezone(UTC).isoformat()
    uri = snapshot.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute(
            """SELECT post.telegram_message_id, post.category, editorial_run.outcome,
                      post.title, post.body, editorial_run.raw_item_id, raw_item.source_id
               FROM post JOIN editorial_run ON editorial_run.post_id = post.id
               LEFT JOIN raw_item ON raw_item.id = editorial_run.raw_item_id
               WHERE post.city = 'belgrade' AND editorial_run.delivery_status = 'sent'
                 AND post.telegram_message_id IS NOT NULL
                 AND julianday(post.published_at) >= julianday(?)
                 AND julianday(post.published_at) <= julianday(?)
               ORDER BY post.published_at, post.id""", bounds,
        ).fetchall()
        map_posts: dict[int, tuple[str, str]] = {}
        unknown_map_posts: dict[int, tuple[str, str]] = {}
        standalone: set[int] = set()
        roundups: dict[int, int] = {}
        messages: dict[int, list[RoundupProof]] = {}
        for message_id, category, raw, title, body, raw_id, source_id in rows:
            outcome = json.loads(raw)
            messages.setdefault(message_id, []).append(
                RoundupProof(raw_id, title, body, outcome),
            )
            applies = _map_applicability(outcome, message_id, category, title, body, source_id)
            if applies:
                _, previous = map_posts.get(message_id, (category, "receipt_not_recorded"))
                if previous != "confirmed":
                    map_posts[message_id] = (category, _map_button_evidence(outcome, message_id))
            elif applies is None:
                unknown_map_posts[message_id] = (
                    category, _map_button_evidence(outcome, message_id),
                )
        unconfirmed_roundups = []
        for message_id, members in messages.items():
            if confirmed_roundup(message_id, members):
                roundups[message_id] = len(members)
            elif len(members) == 1 and ROUNDUP_RECEIPT not in members[0].outcome:
                standalone.add(message_id)
            else:
                unconfirmed_roundups.append(message_id)
        media_stops = Counter(_approval_stop(json.loads(o)) for (o,) in db.execute(
            """SELECT e.outcome FROM editorial_run e
               JOIN raw_item r ON r.id=e.raw_item_id JOIN source s ON s.id=r.source_id
               WHERE s.city='belgrade' AND s.ownership='media' AND s.source_type='news_media'
                 AND julianday(e.created_at) BETWEEN julianday(?) AND julianday(?)
                 AND json_type(e.outcome,'$.draft')='object'
                 AND json_type(e.outcome,'$._reader_submission_id') IS NULL
                 AND json_extract(e.outcome,'$.status')='blocked'
                 AND json_extract(e.outcome,'$.reason')=
                    'lifecycle_separate_publication_approval_required'""", bounds))
        decisions = db.execute(
            """SELECT json_extract(editorial_run.outcome, '$.status'),
                      json_extract(editorial_run.outcome, '$.reason'),
                      editorial_run.delivery_status, editorial_run.post_id IS NOT NULL,
                      json_extract(editorial_run.outcome, '$._lifecycle_block.previous_status'),
                      json_extract(editorial_run.outcome, '$._lifecycle_block.previous_reason'),
                      json_type(editorial_run.outcome, '$._package') IS 'object',
                      CASE WHEN editorial_run.delivery_status = 'pending'
                                AND json_extract(editorial_run.outcome, '$.status') = 'human_review'
                                AND length(json_extract(
                                    editorial_run.outcome, '$._package_sha256')) = 64
                      THEN EXISTS (
                        SELECT 1 FROM submission AS review
                        WHERE review.kind = 'owner_editorial_review' AND review.status = 'pending'
                          AND json_extract(review.payload, '$.raw_item_id') =
                              editorial_run.raw_item_id
                          AND json_extract(review.payload, '$.package_sha256') =
                              json_extract(editorial_run.outcome, '$._package_sha256')
                      ) ELSE 0 END,
                      COUNT(*)
               FROM editorial_run JOIN raw_item ON raw_item.id = editorial_run.raw_item_id
               JOIN source ON source.id = raw_item.source_id
               WHERE source.city = 'belgrade'
                 AND julianday(editorial_run.created_at) >= julianday(?)
                 AND julianday(editorial_run.created_at) <= julianday(?)
               GROUP BY 1, 2, 3, 4, 5, 6, 7, 8""", bounds,
        ).fetchall()
        decision_counts: Counter[tuple[str | None, str | None]] = Counter()
        manual_blocks: Counter[tuple[str, str, bool]] = Counter()
        owner_flow = {"without_package": 0, "package_without_pending_review": 0,
                      "pending_exact_version": 0}
        for (status, reason, delivery, has_post, before_status, before_reason,
             has_package, pending, count) in decisions:
            if status == "blocked" and before_status == "human_review":
                cause = reason if reason in {
                    "lifecycle_unsupported_repair", "lifecycle_attempt_budget_exhausted",
                    "lifecycle_separate_publication_approval_required",
                    "lifecycle_material_deadline_exceeded",
                    "lifecycle_owner_review_draft_unavailable",
                } else "other"
                prior = before_reason if before_reason in OWNER_DECISION_REASONS else "other"
                if cause == "lifecycle_unsupported_repair" and before_reason in (
                    "source_changed_requires_review", "selection_ungrounded_evidence",
                    "selection_brief_missing", "facts_review_failed",
                    "event_place_requires_verification",
                ):
                    prior = before_reason
                manual_blocks[cause, prior, bool(has_post)] += count
            if (status == "human_review" and delivery == "pending" and has_post
                    and reason in OWNER_DECISION_REASONS):
                stage = ("without_package" if not has_package else
                         "pending_exact_version" if pending else "package_without_pending_review")
                owner_flow[stage] += count
            decision = _reported_decision(
                status, reason, delivery, bool(has_post), before_status, before_reason,
            )
            decision_counts[decision] += count
        # Count closures by their own timestamp, even when a later source revision
        # has already replaced the visible editorial outcome in an older snapshot.
        repair_closures = db.execute(
            """SELECT COUNT(*), COUNT(CASE WHEN json_extract(e.outcome, '$.reason')
                                              = 'source_changed_requires_review' THEN 1 END),
                      COUNT(CASE WHEN json_extract(l.details, '$.closed_before_selection')
                                      = 1 THEN 1 END)
               FROM scheduler_run AS l
               LEFT JOIN editorial_run AS e ON e.raw_item_id = COALESCE(
                   json_extract(l.details, '$.replacement_raw_item_id'),
                   json_extract(l.details, '$.raw_item_id'))
               WHERE l.city = 'belgrade' AND l.task_type = 'material_lifecycle'
                 AND l.status = 'blocked' AND json_extract(l.details, '$.reason') =
                     'unsupported_repair'
                 AND julianday(json_extract(l.details, '$.updated_at'))
                     BETWEEN julianday(?) AND julianday(?)""", bounds,
        ).fetchone()
        held = db.execute(
            """SELECT lifecycle.status, json_extract(lifecycle.details, '$.reason'),
                      post.telegram_message_id
               FROM scheduler_run AS lifecycle
               LEFT JOIN editorial_run ON editorial_run.raw_item_id = COALESCE(
                 json_extract(lifecycle.details, '$.replacement_raw_item_id'),
                 json_extract(lifecycle.details, '$.raw_item_id')
               ) AND editorial_run.delivery_status = 'sent'
               LEFT JOIN post ON post.id = editorial_run.post_id AND post.city = 'belgrade'
                 AND julianday(post.published_at) >= julianday(?)
                 AND julianday(post.published_at) <= julianday(?)
               WHERE lifecycle.city = 'belgrade' AND lifecycle.task_type = 'material_lifecycle'
                 AND julianday(json_extract(lifecycle.details, '$.morning_hold.at')) >= julianday(?)
                 AND julianday(json_extract(lifecycle.details, '$.morning_hold.at')) < julianday(?)
                 AND julianday(json_extract(lifecycle.details, '$.morning_hold.at')) <= julianday(?)
                 AND NOT EXISTS (
                   SELECT 1 FROM scheduler_run AS newer
                   WHERE newer.task_key = lifecycle.task_key AND newer.id > lifecycle.id
                 )""",
            (*bounds, evening_stamp, morning_stamp, bounds[1]),
        ).fetchall()
        flow = _daily_queue_flow(db, bounds)
        media = _media_first_attempts(db, bounds)
        media_owner = _media_owner_backlog(db, bounds[1])
        audits = _waiting_audits(db, bounds[1])
        cycle = db.execute(
            """SELECT status, details FROM scheduler_run
               WHERE task_key = 'editorial-primary:belgrade'
                 AND julianday(started_at) <= julianday(?) ORDER BY id DESC LIMIT 1""",
            (now.astimezone(UTC).isoformat(),),
        ).fetchone()
        details = json.loads(cycle[1]) if cycle else {}
        reader = db.execute(
            """SELECT status,
                      json_extract(payload, '$.reader_publication.ownership'),
                      json_extract(payload, '$.reader_publication.permission'),
                      COALESCE(json_extract(payload, '$.reader_resolution.outcome'),
                               json_extract(payload, '$.triage_reason')),
                      COUNT(*)
               FROM submission
               WHERE kind = 'news_tip'
                 AND json_extract(payload, '$.reader_intake') = 1
                 AND COALESCE(json_extract(payload, '$.test_only'), 0) = 0
                 AND julianday(created_at) >= julianday(?)
               GROUP BY 1, 2, 3, 4 ORDER BY 5 DESC LIMIT 30""",
            ((now - timedelta(days=30)).astimezone(UTC).isoformat(),),
        ).fetchall()
    unconfirmed_details = [
        {"message_id": message_id, "category": category, "reason": reason}
        for message_id, (category, reason) in map_posts.items() if reason != "confirmed"
    ]
    unconfirmed = [row["message_id"] for row in unconfirmed_details]
    unknown_applicability = [
        {"message_id": message_id, "category": category, "delivery_evidence": evidence}
        for message_id, (category, evidence) in unknown_map_posts.items()
        if message_id not in map_posts
    ]
    confirmed_count = len(map_posts) - len(unconfirmed)
    by_category: dict[str, dict[str, int]] = {}
    for category, reason in map_posts.values():
        counts = by_category.setdefault(category, {"posts": 0, "confirmed_at_send": 0})
        counts["posts"] += 1
        counts["confirmed_at_send"] += int(reason == "confirmed")
    return {
        "local_date": local.date().isoformat(), "timezone": QUIET_ZONE.key,
        "standalone_published_count": len(standalone),
        "published_message_ids": list(dict.fromkeys(row[0] for row in rows)),
        "published_material_count": len(rows),
        "news_roundups": [
            {"message_id": mid, "materials": count} for mid, count in roundups.items()
        ],
        "unconfirmed_roundups": unconfirmed_roundups,
        "map_button_delivery_unconfirmed": unconfirmed,
        "map_button_unconfirmed_details": unconfirmed_details,
        "map_button_applicability_unknown": unknown_applicability,
        "map_button_coverage": {
            "posts": len(map_posts),
            "confirmed_at_send": confirmed_count,
            "unconfirmed": len(unconfirmed),
            "unknown_applicability": len(unknown_applicability),
            "confirmed_percent": round(100 * confirmed_count / len(map_posts), 1)
            if map_posts else None,
            "by_category": by_category,
        },
        "morning_hold": {
            "materials": len(held),
            "published_message_ids": sorted({
                number for _, _, number in held if type(number) is int and number > 0
            }),
            "deadline_exceeded": sum(
                status == "blocked" and reason == "material_deadline_exceeded"
                for status, reason, _ in held
            ),
        },
        "decisions": [{"status": status, "reason": reason, "count": count}
                      for (status, reason), count in decision_counts.most_common(20)],
        # Current states of today's editorial runs, not a count of sends or approvals.
        "owner_review_flow": owner_flow,
        "media_approval_stops": dict(media_stops),
        "unsupported_repair_closures": {
            "total": repair_closures[0], "now_source_changed": repair_closures[1],
            "before_selection": repair_closures[2],
        },
        "blocked_after_human_review": [
            {"reason": reason, "previous_reason": prior, "has_post": post, "count": count}
            for (reason, prior, post), count in sorted(manual_blocks.items())
        ],
        "daily_queue_flow": flow,
        "media_first_attempts": media,
        "media_owner_backlog": media_owner,
        "rejection_audit_backlog": audits,
        "latest_cycle_status": _token(cycle[0]) if cycle else None,
        "gpt_deferred_count": details.get("gpt_deferred_count", 0),
        "remaining_count": details.get("remaining_count"),
        # Counts only (#470): why reader submissions did or did not reach the channel.
        "reader_submissions_30d": [
            {"status": _token(status), "ownership": _token(ownership),
             "permission": _token(permission), "outcome": _token(outcome), "count": count}
            for status, ownership, permission, outcome, count in reader
        ],
    }


def _source_counts(data: object) -> dict[str, dict[str, int]]:
    """Только имена из реестра проекта и ограниченный набор числовых полей."""
    if not isinstance(data, dict):
        return {}
    fields = ("invalid_article", "removed_article", "list_failed", "venue_failed",
              "sports_failed", "media_failed", "guide_failed", "articles", "deferred",
              "municipal_failed", "article_errors", "beyond_limit")
    result = {}
    for path in Path("cities/belgrade/sources").glob("*.yaml"):
        counts = data.get(path.stem)
        if not isinstance(counts, dict):
            continue
        values = {key: counts[key] for key in fields if type(counts.get(key)) is int
                  and 0 <= counts[key] <= 1_000_000}
        if values:
            result[path.stem] = values
    return result


def _triage_counts(details: dict[str, Any], materials: list[dict[str, Any]]) -> dict[str, Any]:
    # Внутренние отпечатки, тексты и произвольные поля никогда не попадают в Actions.
    result: dict[str, Any] = {}
    panel = details.get("jev_media")
    stats = panel.get("stats") if isinstance(panel, dict) else None
    for name, data, fields in (
        ("media_triage", details.get("media_triage"),
         ("screened", "evaluated", "topics", "grouped", "unseen", "rotated",
          "deadline_group", "deadline_target", "deadline_rotated", "deadline_new",
          "deadline_ranked", "deadline_started",
          "statements", "similar_slots", "similar_replaced", "statement_slots",
          "statement_replaced")),
        ("jev_media", stats, (
            "eligible", "cached", "submitted", "questions", "duration_ms", "input_tokens",
            "output_tokens", "controls_passed", "positive", "pairs", "repeats", "updates",
            "flagged", "hits", "missed", "ready", "compared", "picked", "matched", "overlooked",
            "checked", "promoted", "advanced", "criteria", "reviewed_high", "useful_high",
            "reviewed_other", "useful_other",
            "reviewed_held", "useful_held", "repeat_candidates", "politics_candidates",
            "repeat_held", "politics_held", "history_items", "current_items", "history_held",
            "repeat_marked", "politics_marked", "noise_marked", "noise_candidates", "noise_held",
            "politics_signals", "politics_ambiguous", "politics_updates", "politics_changes",
            "noise_signals", "noise_changes", "noise_updates", "noise_scope",
            "politics_full_guard", "noise_full_guard", "repeat_full_guard",
            "repeat_closed", "politics_closed", "noise_closed", "not_confirmed",
            "updates_protected", "failed_controls", "reviewed_marked", "useful_marked",
            "repeat_quality_blocked", "noise_quality_blocked", "politics_quality_blocked",
            "http_status", "model_mismatch", "invalid_response", "timeout", "transport_error",
        )),
    ):
        if isinstance(data, dict):
            result[name] = {k: data[k] for k in fields
                            if type(data.get(k)) is int and 0 <= data[k] <= 1_000_000}
    if isinstance(stats, dict) and stats.get("status") in (
        "cached_only", "empty", "ok", "control_failed", "unavailable",
    ):
        result["jev_media"]["status"] = stats["status"]
        reviews = panel.get("reviews") if isinstance(panel, dict) else None
        if isinstance(reviews, dict):
            for flag, group in ((True, "high"), (False, "other")):
                rows = [m for m in materials if reviews.get(str(m["raw_item_id"])) is flag]
                result["jev_media"][group + "_processed"] = len(rows)
                result["jev_media"][group + "_rejected"] = sum(
                    m["status"] == "skipped" and m["reason"] == "ranking_rejected" for m in rows)
                result["jev_media"][group + "_published"] = sum(
                    type(m.get("telegram_message_id")) is int for m in rows)
    return result


def observe_cycle(snapshot: Path, started_at: str) -> dict[str, Any] | None:
    uri = snapshot.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        cycle = db.execute(
            """SELECT id, status, details FROM scheduler_run
               WHERE task_key = 'editorial-primary:belgrade'
                 AND julianday(started_at) >= julianday(?)
               ORDER BY id DESC LIMIT 1""",
            (started_at,),
        ).fetchone()
        if cycle is None:
            return None
        cycle_id, status, raw_details = cycle
        details = json.loads(raw_details)
        materials = []
        for raw_id in details.get("processed_raw_item_ids", [])[:MAX_PRIMARY_ITEMS]:
            row = db.execute(
                """SELECT raw_item.source_id, editorial_run.outcome, editorial_run.post_id,
                          editorial_run.delivery_status, post.telegram_message_id, post.category
                   FROM raw_item
                   LEFT JOIN editorial_run ON editorial_run.raw_item_id = raw_item.id
                   LEFT JOIN post ON post.id = editorial_run.post_id
                   WHERE raw_item.id = ?""",
                (raw_id,),
            ).fetchone()
            if row is None:
                continue
            source, raw_outcome, post_id, delivery, message_id, category = row
            outcome = json.loads(raw_outcome) if raw_outcome else {}
            before = outcome.get("_lifecycle_block")
            previous = before if isinstance(before, dict) else {}
            decision_status, decision_reason = _reported_decision(
                outcome.get("status"), outcome.get("reason"), delivery, post_id is not None,
                previous.get("previous_status"), previous.get("previous_reason"),
            )
            presentation = (outcome.get("_package") or {}).get("presentation") or {}
            native_map = bool(presentation.get("native_map"))
            source_map = bool(presentation.get("source_map"))
            has_button = bool((outcome.get("_rich_delivery") or {}).get("map_url"))
            map_format = ("mini_app" if has_button else "telegram_html" if native_map else
                          "source_link" if source_map else None)
            materials.append({
                "raw_item_id": raw_id, "source_id": _token(source),
                "status": decision_status, "reason": decision_reason,
                "rubric": _token(presentation.get("rubric_id")),
                "has_map": native_map or source_map or has_button,
                "map_format": map_format,
                "event_map_needs_review": outcome.get("reason") ==
                "event_place_requires_verification" or (
                    category == "events" and delivery == "sent" and not has_button),
                "illustration": _token((presentation.get("illustration") or {}).get(
                    "illustration_mode")),
                "delivery": _token(delivery), "telegram_message_id": message_id,
            })
        batch = details.get("batch_preselection")
        waiting_for_gpt = isinstance(batch, dict) and batch.get("status") == "gpt_waiting"
        local_first = batch.get("local_first_attempt_id") if isinstance(batch, dict) else None
        local_due = (batch.get("local_deadline_first_attempt_id")
                     if isinstance(batch, dict) else None)
        rescue_scope = (batch.get("first_attempt_rescue_scope")
                        if isinstance(batch, dict) else None)
        attempts = details.get("first_attempts")
        first_attempts = {
            key: attempts[key] for key, limit in (
                ("selected", MAX_PRIMARY_ITEMS), ("started", MAX_PRIMARY_ITEMS),
                ("urgent_local", 1_000_000),
                ("urgent_city_source", 1_000_000),
                ("media_30m", 1_000_000), ("media_selected", MAX_PRIMARY_ITEMS),
                ("media_started", MAX_PRIMARY_ITEMS), ("media_30m_started", MAX_PRIMARY_ITEMS),
                ("media_early", 1_000_000), ("media_early_started", MAX_PRIMARY_ITEMS),
                ("media_advanced_started", 1), ("media_advanced_seconds", 5400),
                ("media_extra_selected", 2), ("media_extra_started", 2),
                ("media_extra_early_started", 2),
                ("media_pressure_seconds", 3600), ("media_pressure_started", 1),
                ("media_pressure_offered", 1),
                ("urgent_media", 1_000_000), ("min_seconds_at_window_end", 86_400),
            )
            if isinstance(attempts, dict) and type(attempts.get(key)) is int
            and 0 <= attempts[key] <= limit
        }
        submitted = batch.get("media_30m_submitted") if isinstance(batch, dict) else None
        if first_attempts and type(submitted) is int and 0 <= submitted <= 10:
            first_attempts["media_30m_submitted"] = submitted
        route = attempts.get("media_early_route") if isinstance(attempts, dict) else None
        if first_attempts and route in (
            "reserved", "second_reserved", "protected", "advanced", "after_miss", "selected",
            "fallback_advanced", "fallback_after_miss",
            "no_slot", "outside_pool", "not_ranked", "not_eligible", "kept_selection",
        ):
            first_attempts["media_early_route"] = route
        stage_seconds = _safe_durations(details.get("stage_seconds"), _PRIMARY_STAGES)
        collection_seconds = _safe_durations(details.get("collection_seconds"), COLLECTION_GROUPS)
        source_counts = _source_counts(details.get("source_counts"))
        discarded = details.get("queue_freshness_discarded")
        freshness_counts = {
            reason: discarded[reason] for reason in (
                "publication_older_than_seven_days", "publication_outside_news_window",
                "disruption_already_resolved", "event_expired",
            ) if isinstance(discarded, dict) and type(discarded.get(reason)) is int
            and 0 < discarded[reason] <= 1_000_000
        }
        selection = details.get("queue_selection")
        slots = {name: selection[name] for name in ("fresh", "retries_and_audits", "reassessments")
                 if isinstance(selection, dict) and type(selection.get(name)) is int
                 and 0 <= selection[name] <= MAX_PRIMARY_ITEMS}
        preselection_phase = gemini_preselection_phase(details)
        discovery = details.get("telegram_discovery")
        telegram = {key: discovery[key] for key in (
            "checked", "matched", "linked_items", "new_linked_items", "new_from_previews",
            "eligible", "primary_started",
        ) if isinstance(discovery, dict) and type(discovery.get(key)) is int
            and 0 <= discovery[key] <= 100_000}
        return {"scheduler_run_id": cycle_id, "status": _token(status),
                **_triage_counts(details, materials),
                **({"telegram_discovery": telegram} if telegram else {}),
                **({"preselection_phase": preselection_phase} if preselection_phase else {}),
                **({"recent_gemini_failure": True}
                   if details.get("recent_gemini_failure") is True else {}),
                **({"queue_selection": slots} if slots else {}),
                **({"first_attempts": first_attempts} if first_attempts else {}),
                **({"rejection_audit_deferred": True}
                   if details.get("rejection_audit_deferred") is True else {}),
                **({"first_attempt_rescue_scope": rescue_scope}
                   if rescue_scope in ("local", "city_source", "media") else {}),
                **{key: details[key] for key in ("remaining_eligible_count", "remaining_due_count",
                                                "remaining_audit_count", "spare_audit_count",
                                                "remaining_gpt_event_count",
                                                "remaining_local_deadline_count",
                                                "remaining_city_source_deadline_count",
                                                "remaining_media_30m_count",
                                                "remaining_media_deadline_count")
                   if type(details.get(key)) is int and 0 <= details[key] <= 1_000_000},
                "gpt_batch_waiting": waiting_for_gpt,
                **({"local_first_attempt_completed":
                    local_first in details.get("processed_raw_item_ids", [])}
                   if type(local_first) is int else {}),
                **({"extension_stop": details["extension_stop"]}
                   if details.get("extension_stop") in (
                       "quota", "errors", "time", "reserve_deadline") else {}),
                **{key: details[key] for key in (
                    "quota_deferred_count", "quota_fallback_count", "extension_deferred_count",
                    "error_media_tail_count", "renewed_quota_media_count",
                    "quota_audit_fallback_count")
                   if type(details.get(key)) is int and 0 < details[key] <= MAX_PRIMARY_ITEMS},
                **({"local_deadline_first_attempt_completed":
                    local_due in details.get("processed_raw_item_ids", [])}
                   if type(local_due) is int else {}),
                **({"stage_seconds": stage_seconds} if stage_seconds else {}),
                **({"collection_seconds": collection_seconds} if collection_seconds else {}),
                **({"source_counts": source_counts} if source_counts else {}),
                **({"queue_freshness_discarded": freshness_counts} if freshness_counts else {}),
                "materials": materials, "errors": [
                    {"raw_item_id": error["raw_item_id"], "type": _token(error.get("error_type")),
                     "site": _token(error.get("error_site")),
                     **review_format_summary(error.get("review_format")),
                     **lifecycle_at_error(error.get("lifecycle_at_error")),
                     **({"phase": error["error_phase"]}
                        if _token(error.get("error_phase")) in AI_PHASES else {}),
                     **({"scope": error["scope"]} if error.get("scope") in (
                         "material_format", "evidence_changed", "gemini_response", "gemini_5xx",
                     ) else {})}
                    for error in details.get("processing_errors", [])[:MAX_PRIMARY_ITEMS]
                ]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    try:
        run_id = os.environ["GITHUB_RUN_ID"]
        if args.receipt is not None:
            receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
            if (receipt.get("run_id") != run_id
                    or receipt.get("run_attempt") != os.environ["GITHUB_RUN_ATTEMPT"]):
                raise ValueError("snapshot has not been committed by this workflow attempt")
            snapshot_sha256 = receipt["snapshot_sha256"]
            started_at = receipt["started_at"]
            if datetime.fromisoformat(started_at).utcoffset() is None:
                raise ValueError("committed snapshot requires a timezone")
        else:
            client = SSHStateClient(SSHConfig.from_environment(os.environ))
            state, _ = client.read()
            if state.get("status") != "ready" or state.get("run_id") != run_id:
                raise ValueError("snapshot has not been committed by this workflow")
            snapshot = state["snapshot"]
            snapshot_sha256 = snapshot.get("sqlite_sha256", snapshot["sha256"])
            started_at = state["started_at"]
        with args.snapshot.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != snapshot_sha256:
                raise ValueError("local snapshot differs from committed state")
        observation = observe_cycle(args.snapshot, started_at)
        day_observation = observe_day(args.snapshot, datetime.now(UTC))
    except Exception as error:
        print(json.dumps({"cycle_observation_error_type": type(error).__name__}))
        raise SystemExit(1) from None
    print(json.dumps({"editorial_cycle_observation": observation,
                      "editorial_day_observation": day_observation}))


if __name__ == "__main__":
    main()
