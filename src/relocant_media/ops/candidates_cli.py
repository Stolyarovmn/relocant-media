"""Export unreviewed staging evidence without loading runtime or AI settings."""

import argparse
import hashlib
import json
import os
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import and_, create_engine, func, or_, select, text
from sqlalchemy.orm import Session

from relocant_media.domain.audience import local_reader_interest, local_road_closure
from relocant_media.domain.dedup import EventCandidate, cluster_events, event_key
from relocant_media.domain.freshness import GUIDE_MAX_AGE, GUIDE_SOURCE_TYPE, evidence_freshness
from relocant_media.domain.media_triage import MediaItem, rotate_media, spread_deadline_group
from relocant_media.domain.publication_time import publication_interval
from relocant_media.domain.queue_locality import queue_scope_matcher
from relocant_media.ops.jev_queue import MediaPanel
from relocant_media.queue_limits import MAX_PRIMARY_ITEMS, MIXED_PASS, SMALL_PASS
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services.editorial import (
    ReviewedEventInputs,
    _reviewed_event_candidates,
    _reviewed_event_match,
)
from relocant_media.storage.models import EditorialRun, RawItem, Source
from relocant_media.storage.sqlite_schema import verify_sqlite_schema

LOCAL_DEADLINE_WINDOW = timedelta(hours=2)
# В аудите интервал между полными проходами достигал 51 минуты.
FIRST_ATTEMPT_WINDOW = timedelta(hours=1)
NEXT_COLLECTION_WINDOW = timedelta(minutes=30)
MEDIA_LOOKAHEAD = FIRST_ATTEMPT_WINDOW + NEXT_COLLECTION_WINDOW
_TRANSPORT_DISRUPTION = re.compile(
    r"obustav|izmen.*saobra|preusmer|затвор|обустав|измен.*саобра", re.I,
)


def protected_source(ownership: str, source_type: str, title: str) -> bool:
    return (source_type == GUIDE_SOURCE_TYPE
            or ownership == "official" and bool(_TRANSPORT_DISRUPTION.search(title)))


def aware_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Требуется дата с часовым поясом")
    return parsed.astimezone(UTC)


def evidence_sha256(evidence: dict[str, Any]) -> str:
    canonical = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _event_candidate(item: RawItem) -> EventCandidate:
    return EventCandidate(
        raw_item_id=item.id,
        source_id=item.source_id,
        url=item.url,
        title=item.title,
        body=item.body,
        published_at=item.published_at,
        canonical_url=item.canonical_url,
        content_sha256=item.content_sha256,
    )


def _evidence(item: RawItem) -> dict[str, Any]:
    return {
        "source_id": item.source_id,
        "url": item.url,
        "title": item.title,
        "body": item.body,
        "published_at": (
            item.published_at.astimezone(UTC).isoformat() if item.published_at else None
        ),
        "published_at_precision": item.published_at_precision,
    }


def select_candidates(
    session: Session, *, city: str, since: datetime, until: datetime, limit: int,
    newest_first: bool = False, source_priorities: dict[str, int] | None = None,
    priority_raw_ids: set[int] | None = None,
    recent_source_counts: dict[str, int] | None = None,
    allowed_raw_ids: set[int] | None = None,
    excluded_raw_ids: set[int] | None = None,
    deferred_raw_ids: set[int] | None = None,
    locality_aliases: tuple[str, ...] = (),
    local_place_aliases: tuple[str, ...] = (),
    local_sports_club_aliases: tuple[str, ...] = (),
    freshness_timezone: str | None = None,
    first_attempt_deadlines: dict[int, datetime] | None = None,
    prioritize_expiring: bool = False,
    expanded_pass: bool = False,
    allow_extra_audit_slot: bool = False,
    queue_only: bool = False,
    media_triage: dict[str, int] | None = None,
    media_panel: MediaPanel | None = None,
    outside_headline_phrases: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Only SELECT; the caller supplies a consistent read-only transaction."""
    if not city.strip() or not 1 <= limit <= 50:
        raise ValueError("Нужны город и лимит от 1 до 50")
    since = aware_datetime(since.isoformat())
    until = aware_datetime(until.isoformat())
    if since >= until:
        raise ValueError("Начало окна должно предшествовать концу")

    base = select(RawItem, Source).join(Source, Source.id == RawItem.source_id).where(
        Source.city == city,
        Source.enabled.is_(True),
        ~select(EditorialRun.raw_item_id).where(EditorialRun.raw_item_id == RawItem.id).exists(),
    )
    if allowed_raw_ids is not None:
        base = base.where(RawItem.id.in_(allowed_raw_ids))
    if excluded_raw_ids:
        base = base.where(RawItem.id.not_in(excluded_raw_ids))
    # A day boundary is not the publication instant. Include overlapping days
    # (allow 26 hours for DST), plus newly discovered dated articles, then check
    # the real local calendar interval below. All publication guards still run.
    eligible = base.where(RawItem.published_at.is_not(None), RawItem.published_at < until, or_(
        RawItem.published_at >= since,
        and_(RawItem.published_at_precision == "day", or_(
            RawItem.published_at >= since - timedelta(hours=26),
            and_(RawItem.ingested_at >= since, RawItem.ingested_at < until),
        )),
    ))
    queried = session.execute(eligible.order_by(RawItem.published_at, RawItem.id)).all()
    priority_ids = priority_raw_ids or set()
    window_matches: dict[int, str] = {}
    freshness_discarded: Counter[str] = Counter()
    retained = []
    local_deadlines: dict[int, datetime] = {}
    city_deadlines: dict[int, datetime] = {}
    media_deadlines: dict[int, datetime] = {}
    ordinary_media: dict[int, datetime] = {}
    queue_scope = queue_scope_matcher(
        (*locality_aliases, *local_place_aliases), outside_headline_phrases,
    )
    outside_title = queue_scope_matcher((), outside_headline_phrases)
    for item, source in queried:
        assert item.published_at is not None
        if (freshness_timezone is not None and source.ownership in {"official", "media"}
                and source.source_type != GUIDE_SOURCE_TYPE and item.id not in priority_ids):
            freshness = evidence_freshness(
                item.title, item.body, item.published_at, until,
                precision=item.published_at_precision, source_type=source.source_type,
                verified_at=None, timezone_name=freshness_timezone,
            )
            if freshness.action == "discard":
                freshness_discarded[freshness.reason] += 1
                continue
            deadline = (first_attempt_deadlines or {}).get(item.id)
            if (freshness.action == "keep" and deadline is not None
                    and until < deadline and item.id not in (deferred_raw_ids or ())
                    and source.auto_publish and not source.high_risk):
                scope = queue_scope(item.title, item.body[:500])
                if scope == "local":
                    local_deadlines[item.id] = deadline
                elif scope == "unknown" and outside_title(item.title, "") != "outside":
                    # География остаётся неизвестной. Происхождение задаёт только
                    # порядок отбора и не служит доказательством места события.
                    if (deadline <= until + FIRST_ATTEMPT_WINDOW
                            and source.ownership == "official" and source.source_type in
                            ("official_city_news", "official_municipal_news")):
                        city_deadlines[item.id] = deadline
                    elif source.ownership == "media" and source.source_type == "news_media":
                        if deadline <= until + FIRST_ATTEMPT_WINDOW:
                            media_deadlines[item.id] = deadline
                        elif prioritize_expiring:
                            ordinary_media[item.id] = deadline
        if item.published_at_precision == "day":
            lower, upper = publication_interval(item.published_at, "day")
            if lower < until and upper > since:
                match = "calendar_day_overlap"
            elif since <= item.ingested_at < until:
                match = "late_discovery"
            else:
                continue
        else:
            match = ("exact_timestamp" if item.published_at_precision == "instant"
                     else "stored_timestamp_precision_unknown")
        window_matches[item.id] = match
        retained.append((item, source))
    # Evergreen guides have no publication date by design: they are valid for 30 days from
    # the moment their text was first seen, whatever the editorial window is.
    guides = session.execute(base.where(
        Source.source_type == GUIDE_SOURCE_TYPE, RawItem.published_at.is_(None),
        RawItem.ingested_at <= until, RawItem.ingested_at >= until - GUIDE_MAX_AGE,
    ).order_by(RawItem.id)).all()
    for item, source in guides:
        window_matches[item.id] = "guide_verified"
        retained.append((item, source))
    rows = retained

    by_id: dict[int, tuple[RawItem, Source]] = {}
    event_inputs: list[EventCandidate] = []
    # Один снимок истории на этот запрос. После обработки пересчёт читает историю
    # заново, включая только что сохранённые решения и квитанции.
    with session.no_autoflush:
        targets = _reviewed_event_candidates(session, city) if rows else []
        inputs = ReviewedEventInputs()
        for item, source in rows:
            if _reviewed_event_match(session, anchor=item, anchor_source=source,
                                     candidates=targets, inputs=inputs) is not None:
                continue
            by_id[item.id] = (item, source)
            event_inputs.append(_event_candidate(item))

    clusters = cluster_events(event_inputs)
    # A deferred raw item outside the window or in an event with an available
    # source does not remove a whole event from the next pass.
    deferred = deferred_raw_ids or set()
    deferred_count = sum(all(member.raw_item_id in deferred for member in group)
                         for group in clusters) if deferred else 0
    local_closure_ids: set[int] = set()
    if newest_first:
        priorities = source_priorities or {}
        # Только настроенные местные ориентиры; название общенациональной организации
        # не подставляется вместо географии. Это порядок рассмотрения, не доказательство.
        locality_names = (*locality_aliases, *local_place_aliases)
        locality = re.compile(
            r"(?<!\w)(?:" + "|".join(re.escape(alias.casefold()) for alias in locality_names)
            + r")\w*", re.I,
        ) if locality_names else None
        # «Objavio» не относится к авиации, «slatkiš» и «Kišjuhas» к дождю.
        # Составные слова hidroavion и prokišnjavanje остаются защищёнными.
        practical = re.compile(
            r"saobrać|prevoz|isklju|bez vode|bez struje|grejanj|letov|otkaz|"
            r"\bavio|avion|aerodrom|kašnjen|poremećaj|poplav|(?:\b|pro)kiš(?!j)|vremensk|nevrem|"
            r"izložb|koncert|festival|vaučer|радов|превоз|искључ|грејањ|"
            r"изложб|концерт|фестивал|отключ|перекры|выставк|рейс|"
            r"\bавио|авион|аеродром|кашњењ|поплав|(?:\b|про)киш(?!ј)|непогод|временск|затоп|погод",
            re.I,
        )
        if locality is not None:
            local_closure_ids = {
                item.id for item, source in by_id.values()
                if source.source_type == "news_media" and source.ownership == "media"
                and local_road_closure(item.title, item.body, locality)
            }

        def queue_order(
            group: list[EventCandidate],
        ) -> tuple[int, int, int, int, datetime | None, int]:
            item, source = by_id[group[0].raw_item_id]
            # Direct transport disruptions retain precedence over leisure mentions.
            disruption = _TRANSPORT_DISRUPTION.search(item.title)
            private_priority = any(member.raw_item_id in priority_ids for member in group)
            guide = source.source_type == GUIDE_SOURCE_TYPE
            lead = item.title + "\n" + item.body[:500]
            media = source.source_type == "news_media"
            local = bool(locality and locality.search(lead))
            local_practical = bool(media and (
                (local and practical.search(lead)) or local_reader_interest(
                    item.title, item.body, locality_names,
                    local_sports_club_aliases=local_sports_club_aliases,
                )))
            media_closure = item.id in local_closure_ids
            # Национальный поток не получает транспортный приоритет только из-за
            # слова «отмена» о чужом городе. Локальная практическая новость СМИ
            # не остаётся навечно ниже любой общей официальной заметки.
            band = (4 if private_priority or guide else
                    3 if media_closure or disruption and (not media or local) else
                    max(0, priorities.get(source.id, 0)) if local_practical else
                    priorities.get(source.id, 0))
            return (band, int(band == 3 and bool(disruption) and not media),
                    int(local_practical or media_closure),
                    -(recent_source_counts or {}).get(source.id, 0),
                    item.published_at or item.ingested_at, item.id)
        clusters.sort(key=queue_order, reverse=True)
    shortlist = clusters[:limit]
    # Считаем только представителей доступных событий с первой попыткой.
    urgent_until = until + LOCAL_DEADLINE_WINDOW
    representatives = {group[0].raw_item_id: group for group in clusters}
    local = sorted((deadline, key) for key, deadline in local_deadlines.items()
                   if key in representatives)
    urgent = [(deadline, key) for deadline, key in local if deadline <= urgent_until]
    city_due = sorted((deadline, key) for key, deadline in city_deadlines.items()
                      if key in representatives)
    media_due = sorted((deadline, key) for key, deadline in media_deadlines.items()
                       if key in representatives)
    first_local = local[0][1] if local else None
    # Одно дополнительное место. Сначала второе срочное городское событие.
    near_deadline = urgent[1:] + city_due + media_due
    rescue_id = near_deadline[0][1] if near_deadline else None
    before_collection = until + NEXT_COLLECTION_WINDOW
    pressure_ids: list[int] = []
    if prioritize_expiring and len(urgent) + len(city_due) + len(media_due) >= 5:
        # До следующего сбора может не быть другого прохода. Не рассчитываем
        # на успешное восстановление модели или на наличие свободной квоты.
        pressure_ids = [key for stamp, key in near_deadline[1:] if stamp <= before_collection][:2]
        if allow_extra_audit_slot and not pressure_ids:
            pressure_ids = [near_deadline[1][1]]
        if queue_only and not pressure_ids and len(media_due) >= 5:
            # До следующего дополнительного прохода эти темы могут не дожить.
            # На свободное место сначала претендуют местные и городские до часа.
            pressure_ids = [key for stamp, key in near_deadline[1:]
                            if stamp <= until + FIRST_ATTEMPT_WINDOW][:1]
    if prioritize_expiring and expanded_pass:
        # Даже одна–три оставшиеся темы СМИ могут истечь до следующего сбора.
        # Сохраняем приоритет местных событий и не дублируем первое место.
        imminent = [key for stamp, key in near_deadline[1:] if stamp <= before_collection]
        # Сам разбор ограничит число мест после защищённых источников и
        # повторов. В десятке оставляем одну позицию под обычный выбор,
        # ещё одна уже отведена первому кандидату с близким сроком.
        pressure_ids = list(dict.fromkeys([*pressure_ids, *imminent]))[:MAX_PRIMARY_ITEMS - 2]
    # Обычная позиция модели тоже должна видеть темы, которые не доживут
    # до следующего сбора. В расширенном проходе оставляем в сравнении
    # запас на один пакет при сбое модели, не трогая защищённые места.
    imminent_media = [key for stamp, key in media_due if stamp <= before_collection]
    compare_limit = MAX_PRIMARY_ITEMS + (SMALL_PASS if expanded_pass else 0)
    compare_ids = (imminent_media[:compare_limit] if prioritize_expiring and limit == 30
                   and len(imminent_media) >= 5 else [])
    # После сбоя следующая возможность может появиться только через полный интервал.
    # Используем те же события окна, без расширения списка для модели.
    pressure_order = {}
    if prioritize_expiring and limit == 30 and len(media_due) >= 5:
        nearest = compare_ids or [key for _, key in media_due[:5]]
        pressure_order = {key: index for index, key in enumerate(nearest)}
    # Следующая группа не должна ждать последних 30 минут. Отдельно от
    # часового счётчика учитываем только доступных представителей событий.
    early_media = sorted(
        (stamp, key) for key, stamp in (media_deadlines | ordinary_media).items()
        if key in representatives and before_collection < stamp <= until + MEDIA_LOOKAHEAD
    ) if prioritize_expiring and limit == 30 else []
    early_order = {key: index for index, (_, key) in enumerate(early_media)}
    # Если свежие публикации заполнили всё сравнение, сортировка уже внутри
    # его тридцатки не видит более старые материалы. Берём кандидатов до среза.
    backlog_ids: list[int] = []
    deadline_group: set[int] = set()
    first_comparison: set[int] = set()
    target = 0
    crowded = False
    if expanded_pass and prioritize_expiring and limit == 30:
        ordinary = sorted((stamp, key) for key, stamp in ordinary_media.items()
                          if key in representatives)
        crowded = len(ordinary) + len(media_due) > limit
        if crowded:
            # На пике дополнительные проходы могут исчезнуть. Оцениваем, сколько
            # первых попыток нужно за сбор, чтобы разобрать ближайшие сроки.
            # Для остальных тем оставляем как минимум половину обычного пакета.
            if not queue_only and len(early_media) >= MIXED_PASS:
                within_hour = sum(stamp <= until + FIRST_ATTEMPT_WINDOW
                                  for stamp, _ in early_media)
                required = min(MIXED_PASS // 2, max((within_hour + 1) // 2,
                                                    (len(early_media) + 2) // 3))
                if required > 1:
                    if rescue_id is None:
                        rescue_id = early_media[0][1]
                    first = {first_local, rescue_id, *pressure_ids}
                    more = [key for _, key in early_media if key not in first]
                    pressure_ids.extend(more[:max(0, required - 1 - len(pressure_ids))])
            backlog_ids = [key for stamp, key in ordinary if stamp > until + MEDIA_LOOKAHEAD]
            if backlog_ids:
                nearest_stamp = ordinary_media[backlog_ids[0]]
                same = {k for k in backlog_ids if ordinary_media[k] == nearest_stamp
                        and len(representatives[k]) == 1 and k not in priority_ids}
                if len(same) >= 2 * MIXED_PASS:
                    # Разделить массовое поступление до последних 30 минут.
                    # Считаем только полные сборы. Дополнительные проходы могут
                    # пропасть из-за сбоя модели. Размер сравнения остаётся 30.
                    rounds = max(1, (nearest_stamp - before_collection) // NEXT_COLLECTION_WINDOW)
                    target = min(MIXED_PASS, (len(same) + rounds - 1) // rounds)
                    deadline_group = same
            backlog_ids = backlog_ids[:MAX_PRIMARY_ITEMS - MIXED_PASS]
    early_limit = 5
    if crowded and not queue_only:
        # Собрать следующие позиции до среза. Полный разбор и резерв после
        # сбоев должны видеть разные темы с ближайшими сроками из тех же 30.
        cutoff = before_collection + timedelta(minutes=10)
        at_risk = sum(stamp <= cutoff for stamp, _ in early_media)
        room = limit // 2 - len(imminent_media)
        early_limit = max(early_limit, min(room, at_risk))
    early_ids = [key for _, key in early_media[:early_limit]] if (
        crowded or len(early_media) >= 5) else []
    protected_ids = (first_local, rescue_id, *pressure_ids)
    reserved: set[int] = set()
    for key in (*protected_ids, *compare_ids, *early_ids, *backlog_ids):
        if key is None or key in reserved:
            continue
        reserved.add(key)
        if representatives[key] in shortlist:
            continue
        for index in reversed(range(len(shortlist))):
            slot = shortlist[index]
            item, source = by_id[slot[0].raw_item_id]
            if key not in protected_ids and item.id not in ordinary_media:
                continue
            if (key in early_ids and key not in protected_ids
                    and ordinary_media[item.id] <= until + MEDIA_LOOKAHEAD):
                continue
            if key in backlog_ids and ordinary_media[item.id] <= ordinary_media[key]:
                continue
            if (item.id in reserved or item.id in local_closure_ids
                    or any(member.raw_item_id in priority_ids for member in slot)
                    or protected_source(source.ownership, source.source_type, item.title)):
                continue
            shortlist[index] = representatives[key]
            break
    rotate = not queue_only and allowed_raw_ids is None
    if (city == "belgrade" and prioritize_expiring and expanded_pass and newest_first
            and limit == 30 and (rotate or media_panel is not None or deadline_group)):
        # Только первые попытки после строгих проверок. Нельзя вытеснить защищённые
        # места, предупреждения или событие с несколькими источниками.
        media = []
        available = ordinary_media | media_deadlines | local_deadlines
        screened = sum(
            key in (first_attempt_deadlines or {}) and source.ownership == "media"
            and source.source_type == "news_media"
            for key, (_, source) in by_id.items()
        )
        if media_triage is not None:
            media_triage["screened"] = screened
        for key, group in representatives.items():
            item, source = by_id[key]
            if (key not in available or source.ownership != "media"
                    or source.source_type != "news_media" or len(group) != 1):
                continue
            local_item = key in local_deadlines
            sport = re.match(r"^https?://[^/?#]+/sport/", item.url, re.I)
            movable = (
                key not in reserved and key not in local_closure_ids
                and available[key] > (urgent_until if local_item else until + MEDIA_LOOKAHEAD)
                and (not local_item or sport is not None)
                and not _TRANSPORT_DISRUPTION.search(item.title)
                and not practical.search(item.title + "\n" + item.body[:500])
                and not re.search(r"otkaz|odložen|отказ|одложен", item.title, re.I)
            )
            media.append(MediaItem(key, item.title, item.body[:500], available[key],
                                   local_item, movable))
            if media_panel is not None and key not in priority_ids:
                media_panel.include(media[-1], item, source)
        history: list[dict[str, Any]] = []
        if media:
            history = list(session.scalars(select(SchedulerRun.details).where(
                SchedulerRun.task_key == f"editorial-primary:{city}",
                SchedulerRun.started_at >= until - timedelta(hours=6),
                SchedulerRun.finished_at <= until,
            ).order_by(SchedulerRun.started_at.desc(), SchedulerRun.id.desc()).limit(32)))
            if media_panel is not None:
                media_panel.restore(history, session=session, now=until)
        if media and rotate:
            swaps, stats = rotate_media(
                media, [g[0].raw_item_id for g in shortlist], history,
                preferred=media_panel.preferred() if media_panel is not None else None,
                screen_in_python=True,
            )
            if media_panel is not None:
                media_panel.stats["promoted"] = stats.get("promoted", 0)
            if media_triage is not None:
                media_triage.update(stats)
            for index, group in enumerate(shortlist):
                if (replacement := swaps.get(group[0].raw_item_id)) is not None:
                    shortlist[index] = representatives[replacement]
        if deadline_group and media:
            ids = [g[0].raw_item_id for g in shortlist]
            moved, first_comparison = spread_deadline_group(
                media, ids, history, group=deadline_group, target=target,
                preferred=media_panel.preferred() if media_panel else set(),
            )
            for index, key in enumerate(ids):
                if key in moved:
                    shortlist[index] = representatives[moved[key]]
            if media_triage is not None:
                media_triage.update(deadline_group=len(deadline_group), deadline_target=target,
                                    deadline_rotated=len(moved), deadline_new=len(first_comparison))
    candidates = []
    for cluster in shortlist:
        representative = cluster[0]
        item, source = by_id[representative.raw_item_id]
        evidence = _evidence(item)
        event_evidence = []
        source_ids: list[str] = []
        for member in cluster:
            member_item, member_source = by_id[member.raw_item_id]
            event_evidence.append({
                "raw_item_id": member_item.id,
                "ownership": member_source.ownership,
                "trust": str(member_source.trust),
                "evidence": _evidence(member_item),
            })
            if member_item.source_id not in source_ids:
                source_ids.append(member_item.source_id)
        candidates.append({
            "raw_item_id": item.id,
            "article_id": item.external_id,
            "source_id": item.source_id,
            "window_match": window_matches[item.id],
            "evidence": evidence,
            "evidence_sha256": evidence_sha256(evidence),
            "source": {
                "name": source.name,
                "url": source.url,
                "type": source.source_type,
                "ownership": source.ownership,
                "auto_publish": source.auto_publish,
                "high_risk": source.high_risk,
            },
            "event": {
                "key": event_key(representative),
                "member_count": len(cluster),
                "member_raw_item_ids": [member.raw_item_id for member in cluster],
                "source_ids": source_ids,
                "evidence": event_evidence,
            },
        })
        if item.id in local_closure_ids:
            candidates[-1]["local_road_closure"] = True
        if item.id == first_local:
            candidates[-1]["local_first_attempt"] = True
            if local_deadlines[item.id] <= urgent_until:
                candidates[-1]["local_deadline_first_attempt"] = True
        if item.id == rescue_id:
            candidates[-1]["first_attempt_rescue"] = (
                "local" if item.id in local_deadlines else
                "city_source" if item.id in city_deadlines else "media")
        if item.id in pressure_ids:
            candidates[-1]["first_attempt_priority"] = pressure_ids.index(item.id)
        if item.id in media_deadlines:
            candidates[-1]["urgent_media"] = True
        if item.id in compare_ids:
            candidates[-1]["queue_deadline_30m"] = True
        if item.id in pressure_order:
            candidates[-1]["media_pressure_order"] = pressure_order[item.id]
            candidates[-1]["media_pressure_deadline"] = media_deadlines[item.id].isoformat()
        if item.id in early_order:
            candidates[-1]["early_media_order"] = early_order[item.id]
        if item.id in first_comparison:
            candidates[-1]["deadline_new"] = True
        if ((early_ids or pressure_order) and item.id in ordinary_media
                and ordinary_media[item.id] > until + MEDIA_LOOKAHEAD
                and item.id not in local_closure_ids
                and not any(member.raw_item_id in priority_ids for member in cluster)):
            if early_ids:
                candidates[-1]["later_media"] = True
            if pressure_order and not _TRANSPORT_DISRUPTION.search(item.title):
                candidates[-1]["long_window_media"] = True
        # Только дополнительная местная новость с большим запасом. Защищённые
        # обращения, перекрытия и практические предупреждения не участвуют.
        if (early_ids and newest_first and item.id in local_deadlines
                and local_deadlines[item.id] > urgent_until
                and source.ownership == "media" and source.source_type == "news_media"
                and item.id not in local_closure_ids
                and not any(member.raw_item_id in priority_ids for member in cluster)
                and not _TRANSPORT_DISRUPTION.search(item.title)
                and not practical.search(item.title + "\n" + item.body[:500])):
            candidates[-1]["later_local_media"] = True

    missing = base.where(RawItem.published_at.is_(None), Source.source_type != GUIDE_SOURCE_TYPE)
    missing_count = session.scalar(select(func.count()).select_from(missing.subquery())) or 0
    excluded = [{
        "raw_item_id": item.id,
        "source_id": item.source_id,
        "article_id": item.external_id,
        "url": item.url,
        "status": "excluded_missing_published_at",
    } for item, _source in session.execute(missing.order_by(RawItem.id).limit(limit)).all()]
    return {
        "version": 2,
        "city": city,
        "window": {
            "since": since.isoformat(),
            "until": until.isoformat(),
            "semantics": "timestamp window; calendar-day overlap or newly ingested day-only item",
        },
        "exported_at": datetime.now(UTC).isoformat(),
        "candidate_count": len(candidates),
        "eligible_count": len(clusters),
        **({"early_media_count": len(early_media)} if prioritize_expiring else {}),
        **({"local_deadline_count": len(urgent), "media_deadline_count": len(media_due),
            "media_30m_count": len(imminent_media),
            "city_source_deadline_count": len(city_due)}
           if first_attempt_deadlines is not None else {}),
        **({"deferred_event_count": deferred_count} if deferred_raw_ids is not None else {}),
        "truncated": len(clusters) > limit,
        **({"freshness_discarded": dict(freshness_discarded)} if freshness_discarded else {}),
        "candidates": candidates,
        "deduplication": (
            "canonical URL + normalized content SHA256; cross-source title similarity "
            "within a 48h event window; previous events require verified snapshot "
            "or transport proof"
        ),
        "missing_published_at_count": missing_count,
        "missing_published_at_scope": "all unreviewed enabled city sources, outside dated window",
        "excluded_missing_published_at": excluded,
        "missing_published_at_truncated": missing_count > limit,
    }


def export_candidates(
    *, city: str, since: datetime, until: datetime, limit: int, output: Path,
) -> dict[str, Any]:
    if os.environ.get("APP_ENV", "").lower() != "staging":
        raise ValueError("Экспорт разрешён только при APP_ENV=staging")
    if output.exists():
        raise ValueError("Каталог выпуска уже существует; перезапись запрещена")
    if not city.strip() or not 1 <= limit <= 50:
        raise ValueError("Нужны город и лимит от 1 до 50")
    since = aware_datetime(since.isoformat())
    until = aware_datetime(until.isoformat())
    if since >= until:
        raise ValueError("Начало окна должно предшествовать концу")
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise ValueError("DATABASE_URL не задан")
    engine = create_engine(database_url)
    try:
        if engine.dialect.name == "postgresql":
            engine = engine.execution_options(isolation_level="REPEATABLE READ")
        elif engine.dialect.name == "sqlite":
            verify_sqlite_schema(engine)
        else:
            raise ValueError("unsupported export database")
        with Session(engine) as session, session.begin():
            if engine.dialect.name == "sqlite":
                session.execute(text("PRAGMA query_only=ON"))
                session.execute(text("BEGIN"))
            else:
                session.execute(text("SET TRANSACTION READ ONLY"))
            result = select_candidates(session, city=city, since=since, until=until, limit=limit)
        # Exclusive directory creation prevents a concurrent export from overwriting evidence.
        output.mkdir(parents=True, exist_ok=False)
        with (output / "manifest.json").open("x", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.write("\n")
        return result
    finally:
        engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Экспорт кандидатов для независимого ревью")
    parser.add_argument("--city", required=True)
    parser.add_argument("--since", required=True, type=aware_datetime)
    parser.add_argument("--until", required=True, type=aware_datetime)
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = export_candidates(**vars(args))
    except Exception:
        # Database/driver exceptions can contain credentials; never print their contents.
        parser.exit(1, "Экспорт не выполнен: проверьте staging, параметры, БД и новый каталог.\n")
    print(json.dumps({
        "candidate_count": result["candidate_count"],
        "missing_published_at_count": result["missing_published_at_count"],
        "manifest": str(args.output / "manifest.json"),
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
