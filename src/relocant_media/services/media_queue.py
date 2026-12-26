"""Один жизненный цикл на новость, отдельный журнал для каждого источника."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from relocant_media.domain.media_copies import article_text, media_copies, same_media_copy
from relocant_media.domain.media_story import Story, compatible
from relocant_media.domain.media_triage import MediaItem, can_defer_media
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services import material_lifecycle as life
from relocant_media.services.editorial import (
    MAX_CANDIDATE_TEXT,
    MAX_DOCUMENT_BODY,
    MAX_DOCUMENT_TITLE,
    MAX_DOCUMENTS,
    _candidate,
    _snapshot_member,
)
from relocant_media.storage.models import EditorialRun, RawItem, Source

GROUPED = "media_story_grouped"
JEV_REASONS = {"jev_politics", "jev_noise", "jev_repeat"}


def public_media(source: Source) -> bool:
    return (source.city == "belgrade" and source.enabled and source.ownership == "media"
            and source.source_type == "news_media" and source.auto_publish and not source.high_risk)


def fresh_record(raw: RawItem, source: Source, record: SchedulerRun | None,
                 *, now: datetime) -> bool:
    if not record or record.status != "waiting" or not public_media(source):
        return False
    data = record.details
    return (life._validate(data) and data["state"] == "waiting"
            and data["raw_item_id"] == raw.id and not data.get("replacement_raw_item_id")
            and not data.get("lifecycle_root_raw_id")
            and data["next_action"] == "prepare" and data["reason"] == "awaiting_first_attempt"
            and not any(data[k] for k in ("attempts", "fallback_attempts", "audit_attempts",
                                          "delivery_attempts"))
            and life._stamp(data["next_attempt_at"]) <= now < life._stamp(data["deadline_at"])
            and data.get("fingerprint") == data.get("fingerprints", {}).get(str(raw.id))
            == life._fingerprint(raw))


def _link(raw: RawItem, child: SchedulerRun, leader: RawItem, parent: SchedulerRun,
          *, now: datetime, method: str) -> bool:
    if (child.details.get("media_members") or child is parent
            or child.details.get("media_context") or parent.details.get("media_context")
            or not 0 < len(leader.title) <= MAX_DOCUMENT_TITLE
            or not 0 < len(leader.body) <= MAX_DOCUMENT_BODY
            or not 0 < len(raw.title) <= MAX_DOCUMENT_TITLE
            or not 0 < len(raw.body) <= MAX_DOCUMENT_BODY):
        return False
    members = dict(parent.details.get("media_members", {}))
    size = int(parent.details.get("media_size", len(leader.title) + len(leader.body)))
    size += len(raw.title) + len(raw.body)
    if len(members) >= MAX_DOCUMENTS - 1 or size > MAX_CANDIDATE_TEXT:
        return False
    members[str(raw.id)] = life._fingerprint(raw)
    parent.details = {**parent.details, "media_members": members, "media_size": size}
    life._set(child, now=now, state="blocked", action=None, reason=GROUPED,
              media_leader_raw_id=leader.id, media_leader_fingerprint=life._fingerprint(leader),
              media_group_method=method)
    return True


def _pending_context(session: Session, cache: life._SweepCache, stories: list[Story],
                     record: SchedulerRun, *, now: datetime) -> None:
    """Позднее издание проходит новое полное ревью. Старую карточку пока не трогаем."""
    if record.details.get("media_context"):
        return
    for review in cache.owner_reviews:
        key = review.payload.get("raw_item_id")
        if (review.status != "pending" or not review.telegram_message_id
                or type(key) is not int or key not in cache.objects):
            continue
        old, policy, run, post = cache.objects[key]
        previous = cache.records.get(life._key(policy.city, key))
        if (not previous or previous.status != "waiting"
                or previous.details.get("next_action") != "owner_approval"
                or life._stamp(previous.details["deadline_at"]) <= now
                or not public_media(policy) or run is None or run.delivery_status != "pending"
                or post is None or post.status != "human_review" or life._has_receipt(run, post)
                or not run.outcome.get("_package_sha256")
                or run.outcome["_package_sha256"] != review.payload.get("package_sha256")
                or run.outcome.get("_reader_submission_id")
                or not compatible(stories, Story(_candidate(old)))):
            continue
        documents = run.evidence.get("documents")
        if (not isinstance(documents, list) or _snapshot_member(old, policy) not in documents
                or len(stories) + len(documents) > MAX_DOCUMENTS):
            continue
        members: dict[str, str] = {}
        size = sum(len(s.item.title) + len(s.item.body) for s in stories)
        for doc in documents:
            if not isinstance(doc, dict) or type(doc.get("raw_item_id")) is not int:
                break
            raw = session.get(RawItem, doc["raw_item_id"])
            source = session.get(Source, raw.source_id) if raw else None
            if (not raw or not source or not public_media(source)
                    or doc != _snapshot_member(raw, source)
                    or life._fresh(raw, source, now).action != "keep"
                    or not compatible(stories, Story(_candidate(raw)))):
                break
            members[str(raw.id)] = life._fingerprint(raw)
            size += len(raw.title) + len(raw.body)
        else:
            if size <= MAX_CANDIDATE_TEXT:
                record.details = {**record.details, "media_context": members,
                                  "media_prior_review": review.id}
                return


def group_waiting(session: Session, cache: life._SweepCache, deadlines: dict[int, datetime], *,
                  now: datetime, protected: set[int]) -> set[int]:
    eligible = {}
    for key in sorted(deadlines, key=lambda k: (deadlines[k], k)):
        raw, source, run, _ = cache.objects[key]
        if run is not None or key in protected or not public_media(source):
            continue
        record = cache.records[life._key(source.city, key)]
        if fresh_record(raw, source, record, now=now):
            eligible[key] = raw, record
    if not eligible:
        return set()
    copies = media_copies(_candidate(raw) for raw, _ in eligible.values())
    grouped = {key for key, leader in copies.items()
               if _link(*eligible[key], *eligible[leader], now=now, method="python")}
    leaders: dict[int, list[Story]] = {}
    for key, (raw, record) in eligible.items():
        if key in grouped or record.details.get("media_context"):
            continue
        story = Story(_candidate(raw))
        for leader, stories in leaders.items():
            if compatible(stories, story) and _link(
                    raw, record, *eligible[leader], now=now, method="story"):
                grouped.add(key)
                stories.append(story)
                break
        else:
            linked = linked_sources(session, raw, cache.objects[key][1])
            leaders[key] = [story, *(Story(_candidate(row)) for row, _ in linked)]
    for key, stories in leaders.items():
        _pending_context(session, cache, stories, eligible[key][1], now=now)
    return grouped


def linked_sources(
    session: Session, anchor: RawItem, source: Source,
) -> list[tuple[RawItem, Source]]:
    """По одному документу на издание. Это же чтение используют резерв и повторное ревью."""
    if not public_media(source):
        return []
    parent = life._find_record(session, source.city, anchor.id)
    if not parent or not (parent.details.get("media_members")
                          or parent.details.get("media_context")):
        return []
    fingerprint = life._fingerprint(anchor)
    if parent.details.get("fingerprint") != fingerprint:
        return []
    result = []
    seen = {anchor.source_id}
    context = parent.details.get("media_context", {})
    for key, version in {**parent.details.get("media_members", {}), **context}.items():
        raw = session.get(RawItem, int(key))
        if not raw or raw.source_id in seen or life._fingerprint(raw) != version:
            continue
        other = session.get(Source, raw.source_id)
        if key in context and other and public_media(other):
            result.append((raw, other))
            seen.add(raw.source_id)
            continue
        child = life._find_record(session, source.city, raw.id)
        if (other and public_media(other) and child and child.status == "blocked"
                and child.details.get("reason") == GROUPED
                and child.details.get("media_leader_raw_id") == anchor.id
                and child.details.get("media_leader_fingerprint") == fingerprint):
            result.append((raw, other))
            seen.add(raw.source_id)
    return result


def release_orphans(records: dict[str, SchedulerRun], *, now: datetime) -> None:
    """Сохраняем более свежую копию, если лидер выбыл, так и не получив попытки."""
    for child in records.values():
        info = child.details
        if (child.status != "blocked" or info.get("reason") != GROUPED
                or life._stamp(info["deadline_at"]) <= now):
            continue
        parent = records.get(life._key(child.city, info["media_leader_raw_id"]))
        if not parent or parent.status != "blocked":
            continue
        data = parent.details
        if (data.get("reason") not in {"material_deadline_exceeded", "event_expired",
                                      "source_or_evidence_changed", "fallback_deadline_exceeded"}
                or any(data.get(k) for k in ("attempts", "fallback_attempts", "audit_attempts",
                                             "delivery_attempts"))):
            continue
        members = dict(data.get("media_members", {}))
        members.pop(str(info["raw_item_id"]), None)
        parent.details = {**data, "media_members": members}
        child.finished_at = None
        life._set(child, now=now, state="waiting", action="prepare", next_at=now,
                  reason="awaiting_first_attempt", media_leader_raw_id=None,
                  media_leader_fingerprint=None, media_group_method=None)


def close_screened(session: Session, *, now: datetime, key: int, fingerprint: str,
                   reason: str, partner: int | None, partner_fingerprint: str | None,
                   archive: bool, reviewed: set[int], full_guard: set[int] | None = None) -> bool:
    """Запись только до первой попытки и только для той версии, которую видел Jev."""
    if key in reviewed or reason not in JEV_REASONS:
        return False
    raw = session.get(RawItem, key)
    source = session.get(Source, raw.source_id) if raw else None
    record = life._find_record(session, "belgrade", key)
    if (raw is None or source is None or record is None
            or record.details.get("media_context")
            or (record.details.get("media_members") and reason != "jev_repeat")
            or session.get(EditorialRun, key) is not None or life._fingerprint(raw) != fingerprint
            or not fresh_record(raw, source, record, now=now)):
        return False
    # Модель видела короткое начало. Перед отказом проверяем и остальную статью.
    full = MediaItem(key, raw.title, article_text(raw.source_id, raw.body),
                     life._stamp(record.details["deadline_at"]), False, True)
    if not can_defer_media(full, noise=reason == "jev_noise", politics=reason == "jev_politics"):
        if full_guard is not None:
            full_guard.add(key)
        return False
    fields: dict[str, Any] = {}
    if reason == "jev_repeat":
        if (not partner or partner == key or partner in reviewed
                or record.details.get("media_members")):
            return False
        leader = session.get(RawItem, partner)
        other = session.get(Source, leader.source_id) if leader else None
        if (leader is None or other is None or not public_media(other)
                or life._fingerprint(leader) != partner_fingerprint
                or not same_media_copy(_candidate(leader), _candidate(raw), jev=True)):
            return False
        run = session.get(EditorialRun, partner)
        if not archive:
            parent = life._find_record(session, "belgrade", partner)
            return (parent is not None and run is None
                    and fresh_record(leader, other, parent, now=now)
                    and _link(raw, record, leader, parent, now=now, method="jev"))
        if run is None or not (run.delivery_status == "sent" or run.outcome.get("reason") in {
            "lifecycle_rejection_confirmed", "lifecycle_fallback_editorial_rejection",
        }):
            return False
        fields.update(media_leader_raw_id=partner, media_leader_fingerprint=partner_fingerprint)
    life._set(record, now=now, state="blocked", action=None, reason=reason,
              closed_before_selection=True, **fields)
    return True
