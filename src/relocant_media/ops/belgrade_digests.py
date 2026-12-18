"""Два ограниченных по времени выпуска из официальных данных и опубликованной ленты."""

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from html import escape
from pathlib import Path
from typing import Any, Literal, Self, cast
from zoneinfo import ZoneInfo

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from relocant_media.ai.models import EvidenceDocument
from relocant_media.bot.api import TelegramBotAPI
from relocant_media.bot.formatting import TELEGRAM_TEXT_LIMIT, formatted_text_units
from relocant_media.collectors.beograd_article import BelgradeArticleCollector
from relocant_media.collectors.bgprevoz_changes import transport_notice_suspended
from relocant_media.collectors.factory import build_collector
from relocant_media.collectors.rhmz_forecast import (
    FORECAST_URL,
    WARNING_URL,
    Forecast,
    collect_weather,
)
from relocant_media.collectors.tls import source_ssl_context
from relocant_media.domain.city_profile import load_city_profile
from relocant_media.domain.draft_language import serbian_cyrillic_words
from relocant_media.domain.flight_notices import flight_cancellation_key
from relocant_media.domain.map_links import map_digest_url, map_event_url
from relocant_media.domain.presentation import NEWS_SECTION_MARKERS
from relocant_media.domain.roundup_receipt import MAX_MEMBERS
from relocant_media.domain.topic_tags import strip_draft_tags
from relocant_media.ops.events_export import export_events
from relocant_media.ops.map_export import (
    Address,
    Incident,
    PrintedRange,
    Segment,
    Settlement,
    _road,
    _verified_transport_revision,
    _water,
    export_map,
)
from relocant_media.services.channel_delivery import APPROVED_CHANNEL_ID
from relocant_media.services.event_place import event_occurrences, resolve_event_place
from relocant_media.services.local_street_geometry import load_street_index
from relocant_media.services.published_text import effective_published_text
from relocant_media.services.road_scope import resolve_road_segments
from relocant_media.services.transport_map import SOURCE_ID, _signature
from relocant_media.services.transport_map_source import _notice_id, extract_transport_map
from relocant_media.services.utility_geography import _name as serbian_name_key
from relocant_media.services.utility_scope import (
    extract_power_scopes,
    house_in_range,
    split_settlement_context,
)
from relocant_media.services.water_outage_scope import (
    extract_water_outage_scopes,
    reported_water_places,
    water_outage_window,
)
from relocant_media.sources.registry import load_source_file
from relocant_media.storage.models import EditorialRun, Post, RawItem, Source

_CITY = "belgrade"
_CHANNEL = "https://t.me/eduvbelgrad"
_HISTORY = "digest_receipts"
_TRANSPORT_REPEAT_DAYS = 7
MORNING_ATTEMPT = "last_morning_digest_attempt"
EVENING_ATTEMPT = "last_evening_digest_attempt"
DIGEST_ATTEMPT_KEYS = {"morning": MORNING_ATTEMPT, "evening": EVENING_ATTEMPT}
DIGEST_SKIP_REASONS = {
    "morning": frozenset({"insufficient_items", "window_closed"}),
    "evening": frozenset({"insufficient_items", "window_closed", "reminder_source_unconfirmed"}),
}
_PERIOD = re.compile(r"Период измене: (\d{2}\.\d{2}\.\d{4})–(\d{2}\.\d{2}\.\d{4})\.")
_MONTHS = ("января февраля марта апреля мая июня июля августа сентября октября ноября декабря"
           .split())
_PRIORITY = {"transport": 0, "utilities": 1, "immigration": 2, "city": 3, "events": 5}
_LABELS = {
    key: f"{NEWS_SECTION_MARKERS[key]} {label}"
    for key, label in {
        "road": "Перекрытия", "route": "Транспорт", "weather": "Погода",
        "water": "Отключения воды", "power": "Отключения света", "event": "Событие",
    }.items()
}
_SECTIONS = {_LABELS[key] for key in ("road", "route", "water", "power")}
_TITLE = {"morning": "Белград сегодня", "evening": "Главное за день",
          "reminder": "Напоминание на завтра"}
_EMOJI = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u200D\uFE0F\u20E3]+")
_CIRCULAR_ROUTE = re.compile(r"\b(?:кружна линија|kružna linija)\b", re.I)
_EXISTING_STOPS = re.compile(
    r"\b(?:сва постојећа стајалишта|sva postojeća stajališta)\b", re.I,
)
_MISPRINTED_ROUTE_NUMBER = re.compile(
    r"\b((?:линиј[аеу]|linij[aeu])\s+)6[рp]\.(?=\s*\d)", re.I,
)
_MOVED_STOP = re.compile(
    r"(?:стајалиште|stajalište)\s+[„“\"]([^»“”\"]{2,70})[»“”\"]"
    r"[^.;]{0,100}\b(?:се измешта|se izmešta)\b", re.I,
)


class TransportBrief(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str = Field(min_length=1, max_length=230)
    details: tuple[str, ...] = Field(max_length=12)

    @model_validator(mode="after")
    def russian_spelling(self) -> Self:
        if words := serbian_cyrillic_words(" ".join((self.text, *self.details))):
            raise ValueError(f"transport brief keeps Serbian Cyrillic: {', '.join(words[:3])}")
        return self


class Pilot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    starts_at: datetime
    ends_before: datetime | None = None
    morning: time
    evening: time
    delivery_window_minutes: int = Field(ge=5, le=60)
    # A morning digest missed because cycles were failing is still useful before noon:
    # any later cycle in this window delivers it once (slot key keeps it idempotent).
    morning_catch_up_until: time | None = None
    reminders_from: date | None = None
    municipality_labels: dict[str, str] = Field(default_factory=dict)
    official_reminder_sources: dict[date, tuple[str, ...]] = Field(default_factory=dict)
    transport_briefs: dict[str, TransportBrief] = Field(default_factory=dict)


@dataclass(frozen=True)
class Slot:
    kind: Literal["morning", "evening", "reminder"]
    scheduled: datetime
    expires: datetime

    @property
    def key(self) -> str:
        return f"{_CITY}:{self.scheduled.date()}:{self.kind}"


@dataclass(frozen=True)
class DigestDelivery:
    slot: Slot
    status: Literal["sent", "unconfirmed", "missed"]
    reason: str

    @property
    def needs_alert(self) -> bool:
        return self.status != "sent" and (
            self.slot.kind != "evening" or self.reason != "insufficient_items"
        )


@dataclass(frozen=True)
class Entry:
    label: str
    text: str
    url: str
    link_text: str = "Источник"
    map_id: str = ""
    starts_on: date | None = None
    source_url: str = ""
    reminder: bool = False
    original: int | None = None
    source_id: str = ""
    evidence_sha: str = ""
    place: bool = False
    scheduled_start: datetime | None = None
    scheduled_end: datetime | None = None
    address_rows: tuple[str, ...] = ()
    address_link: str = ""
    continuation_text: str = ""
    recap_section: str = ""


@dataclass(frozen=True)
class Digest:
    html: str
    map_url: str | None
    full_transport_revisions: tuple[str, ...] = ()


def _policy() -> Pilot:
    return Pilot.model_validate(yaml.safe_load(
        Path("cities/belgrade/digests.yaml").read_text(encoding="utf-8"),
    ))


def _local_clock(now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("digest clock requires a timezone")
    return now.astimezone(ZoneInfo(load_city_profile(_CITY).timezone))


def _regular_slot(
    policy: Pilot, local: datetime, kind: Literal["morning", "evening"],
) -> Slot | None:
    scheduled = datetime.combine(local.date(), getattr(policy, kind), tzinfo=local.tzinfo)
    naive = scheduled.replace(tzinfo=None)
    if naive < policy.starts_at or (policy.ends_before is not None and naive >= policy.ends_before):
        return None
    expires = scheduled + timedelta(minutes=policy.delivery_window_minutes)
    if kind == "morning" and policy.morning_catch_up_until is not None:
        expires = max(expires, datetime.combine(
            local.date(), policy.morning_catch_up_until, tzinfo=local.tzinfo))
    return Slot(kind, scheduled, expires)


def due_slot(now: datetime) -> Slot | None:
    policy = _policy()
    local = _local_clock(now)
    for kind in ("morning", "evening"):
        slot = _regular_slot(policy, local, kind)
        if slot is not None and slot.scheduled <= local < slot.expires:
            return slot
    if policy.reminders_from is not None and policy.reminders_from <= local.date():
        scheduled = datetime.combine(local.date(), policy.evening, tzinfo=local.tzinfo)
        expires = scheduled + timedelta(minutes=policy.delivery_window_minutes)
        if scheduled <= local < expires:
            return Slot("reminder", scheduled, expires)
    return None


def digest_end_warning(now: datetime) -> datetime | None:
    """Обнаружить запланированную остановку за три дня или при первом позднем обходе."""
    local = _local_clock(now)
    end = _policy().ends_before
    if end is None or local.replace(tzinfo=None) < end - timedelta(days=3):
        return None
    return end.replace(tzinfo=local.tzinfo)


def digest_delivery(
    state: dict[str, Any], now: datetime, kind: Literal["morning", "evening"],
) -> DigestDelivery | None:
    if state.get("status") not in ("ready", "busy"):
        return None
    local = _local_clock(now)
    slot = _regular_slot(_policy(), local, kind)
    if slot is None or local < slot.expires:
        return None
    receipts = state.get(_HISTORY, {})
    if not isinstance(receipts, dict):
        return DigestDelivery(slot, "unconfirmed", "invalid_receipt")
    if slot.key in receipts:
        receipt = receipts[slot.key]
        if isinstance(receipt, dict):
            message_id = receipt.get("message_id")
            if receipt.get("state") == "sent" and type(message_id) is int and message_id > 0:
                return DigestDelivery(slot, "sent", "confirmed")
            if receipt.get("state") in ("sending", "uncertain"):
                return DigestDelivery(slot, "unconfirmed", "telegram_unconfirmed")
        return DigestDelivery(slot, "unconfirmed", "invalid_receipt")
    attempt = state.get(DIGEST_ATTEMPT_KEYS[kind])
    if isinstance(attempt, dict) and attempt.get("slot") == slot.key:
        reason = attempt.get("reason")
        if isinstance(reason, str) and reason in DIGEST_SKIP_REASONS[kind]:
            return DigestDelivery(slot, "missed", reason)
    return DigestDelivery(slot, "missed", "no_recorded_result")


def morning_delivery(state: dict[str, Any], now: datetime) -> DigestDelivery | None:
    return digest_delivery(state, now, "morning")


def public_digest_days(state: dict[str, Any], now: datetime) -> dict[str, dict[str, Any]]:
    """Report scheduled editions and public receipts without exporting state details."""
    local = _local_clock(now)
    policy = _policy()
    receipts = state.get(_HISTORY, {})
    days: dict[str, dict[str, Any]] = {}
    for offset in (1, 0):
        day = local - timedelta(days=offset)
        editions: dict[str, Any] = {}
        for kind in ("morning", "evening"):
            slot = _regular_slot(policy, day, kind)
            status = "not_scheduled"
            if slot is not None:
                receipt = receipts.get(slot.key) if isinstance(receipts, dict) else None
                if isinstance(receipt, dict) and receipt.get("state") == "sent":
                    message_id = receipt.get("message_id")
                    if type(message_id) is int and 0 < message_id < 2**63:
                        editions[kind] = {"status": "sent", "message_id": message_id}
                        continue
                undelivered = isinstance(receipts, dict) and slot.key not in receipts
                status = "pending" if undelivered and local < slot.expires else "unconfirmed"
            editions[kind] = {"status": status}
        days[day.date().isoformat()] = editions
    return days


def _clip_text(value: str, limit: int) -> str:
    text = " ".join(value.split())
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut) + "…"


def _short(value: str) -> str:
    return _clip_text(value, 230)


def _complete_text(value: str, limit: int, *, words: int | None = None) -> str:
    text = " ".join(value.split())
    if len(text) <= limit and (words is None or len(text.split()) <= words):
        return text
    result = ""
    for match in re.finditer(r'[.!?]+[»”")]*\s+(?=[«„"А-ЯЁA-Z0-9])', text):
        prefix = text[:match.end()].rstrip()
        if len(prefix) > limit or words is not None and len(prefix.split()) > words:
            break
        if not re.search(r"\b(?:г|д|ул|им|ст|п|пл|просп|т\.\s?[едп])\.$", prefix, re.I):
            result = prefix
    return result


def _recap_text(value: str) -> str:
    return " ".join(_EMOJI.sub("", strip_draft_tags(value)).split())


def _day(value: date, *, year: int | None = None) -> str:
    label = f"{value.day} {_MONTHS[value.month - 1]}"
    return f"{label} {value.year} года" if year is not None and value.year != year else label


def _evidence_sha(document: EvidenceDocument) -> str:
    return _content_sha(document.title, document.body)


def _content_sha(title: str, body: str) -> str:
    return hashlib.sha256((title + "\n" + body).encode()).hexdigest()


def _incidents(session: Session, now: datetime, policy: Pilot) -> list[Entry]:
    tomorrow = datetime.combine(now.date() + timedelta(days=1), time.min, now.tzinfo)
    result = []
    streets = load_street_index(Path("cities/belgrade/map/roads.json.gz"))
    feed = export_map(session, observed_at=now, streets=streets)
    for notice in sorted(feed.incidents, key=lambda item: (
        (item.starts_at or tomorrow).astimezone(now.tzinfo).date() != now.date(),
        item.starts_at or tomorrow,
    )):
        if notice.id in feed.water_aliases:
            continue
        if notice.archived or notice.starts_at is None or notice.ends_at is None:
            continue
        if not any(window.starts_at < tomorrow and now < window.ends_at
                   for window in notice.windows):
            continue
        if notice.kind == "road" and (notice.starts_on is None or notice.ends_on is None):
            continue
        text, address_rows = _incident_content(notice, now, tomorrow, policy)
        if notice.kind == "road" and not text:
            source = session.scalar(select(RawItem).where(
                RawItem.source_id == SOURCE_ID, RawItem.url == notice.source_map_url,
            ).order_by(RawItem.ingested_at.desc()).limit(1))
            if source is not None:
                doc = EvidenceDocument.model_validate(source, from_attributes=True)
                segments = [Segment.model_validate(value["segment"])
                            for value in resolve_road_segments(doc, streets)]
                text = _road_text(notice, segments)
        if text or notice.kind == "road" and notice.lines:
            map_id = notice.id if (notice.points or notice.lines or notice.areas
                                  or notice.addresses or notice.segments
                                  or notice.reported_scope) else ""
            starts_on = notice.starts_at.astimezone(now.tzinfo).date()
            url = (notice.source_map_url or notice.source_url
                   if notice.kind == "road" else notice.source_url)
            raw = session.scalar(select(RawItem).join(Source).where(
                RawItem.url == url, Source.city == _CITY, Source.ownership == "official",
                Source.enabled.is_(True),
            ).order_by(RawItem.ingested_at.desc(), RawItem.id.desc()).limit(1))
            raw_document = (EvidenceDocument.model_validate(raw, from_attributes=True)
                            if raw else None)
            if raw_document and notice.kind == "road":
                if raw is not None and (revised := _verified_transport_revision(session, raw, now)):
                    if raw.source_id == SOURCE_ID and revised.body != raw_document.body:
                        # An older operator map cannot substantiate the changed road scope.
                        continue
                    raw_document = revised
                brief = policy.transport_briefs.get(_evidence_sha(raw_document))
                if brief is not None:
                    text, address_rows = brief.text, brief.details
            elif raw_document and notice.kind == "water" and notice.reported_scope:
                if reported := reported_water_places(raw_document):
                    address_rows = (f"Посёлки: {', '.join(reported[1])}", f"Улицы: {reported[2]}")
            continuation = ""
            if (notice.kind == "road" and len(notice.windows) == len(notice.segments) == 1
                    and notice.ends_on is not None and notice.ends_on > starts_on):
                street = notice.segments[0].street
                if not serbian_cyrillic_words(street):
                    until = _day(notice.ends_on, year=now.year)
                    continuation = f"Продолжаются работы на улице {street} до {until}."
            result.append(Entry(_LABELS[notice.kind], text, url, map_id=map_id,
                                starts_on=starts_on, source_url=notice.source_url,
                                source_id=raw_document.source_id if raw_document else "",
                                evidence_sha=_evidence_sha(raw_document) if raw_document else "",
                                address_rows=address_rows, continuation_text=continuation))
    return result


def _road_text(notice: Incident, segments: Sequence[Segment]) -> str:
    assert notice.starts_on is not None and notice.ends_on is not None
    scope = "; ".join(f"{row.street}, от {row.start} до {row.end}" for row in segments)
    if not scope:
        return ""
    period = (_day(notice.starts_on) if notice.starts_on == notice.ends_on else
              f"с {_day(notice.starts_on)} по {_day(notice.ends_on, year=notice.starts_on.year)}")
    timing = f"Период работ — {period}."
    return f"{scope}. {timing}" if len(scope) <= 230 else timing


def _outage_period(start: datetime, end: datetime, now: datetime) -> str:
    local_start, local_end = start.astimezone(now.tzinfo), end.astimezone(now.tzinfo)
    begin = f"{local_start:%H:%M}"
    finish = f"{local_end:%H:%M}"
    if local_start.date() != now.date():
        begin = f"{_day(local_start.date())} в {begin}"
    if local_end.date() != local_start.date():
        finish = f"{_day(local_end.date())} в {finish}"
    return f"{begin}–{finish}"


def _municipality_label(value: str, policy: Pilot) -> str:
    key = serbian_name_key(value).removeprefix("градска општина ").removeprefix("општина ")
    return policy.municipality_labels.get(key, value)


def _incident_content(
    notice: Incident, now: datetime, tomorrow: datetime, policy: Pilot,
) -> tuple[str, tuple[str, ...]]:
    if notice.kind == "road":
        return _road_text(notice, notice.segments), ()
    if notice.reported_scope and notice.starts_at and notice.ends_at:
        district = _municipality_label(notice.reported_scope.partition(":")[0], policy)
        period = _outage_period(notice.starts_at, notice.ends_at, now)
        return f"{district} — {period}.", (notice.reported_scope,)
    rows: list[Settlement | Address | PrintedRange] = [
        *notice.settlements, *notice.addresses, *notice.ranges,
    ]
    active = sorted((row for row in rows if row.starts_at < tomorrow and now < row.ends_at),
                    key=lambda row: (row.starts_at, row.ends_at, row.municipality))
    printed_ranges: dict[tuple[str, str, datetime, datetime], list[str]] = {}
    for row in active:
        if isinstance(row, PrintedRange):
            key = row.municipality, row.street, row.starts_at, row.ends_at
            printed_ranges.setdefault(key, []).append(row.number)
    grouped: dict[tuple[str, str, datetime, datetime], list[str]] = {}
    whole_streets: set[tuple[str, str, datetime, datetime]] = set()
    for scope in notice.water_districts:
        if scope.starts_at >= tomorrow or scope.ends_at <= now:
            continue
        if scope.boundary:
            block = f"квартал между улицами {', '.join(scope.boundary)}"
            grouped[(scope.municipality, block, scope.starts_at, scope.ends_at)] = []
        for street in scope.whole_streets:
            whole_streets.add((scope.municipality, street, scope.starts_at, scope.ends_at))
            grouped[(scope.municipality, street, scope.starts_at, scope.ends_at)] = []
        if scope.neighborhoods:
            places = ", ".join(scope.neighborhoods)
            grouped[(scope.municipality, places, scope.starts_at, scope.ends_at)] = []
        for segment in scope.segments:
            place = f"{segment.street}, от {segment.start} до {segment.end}"
            grouped[(scope.municipality, place, scope.starts_at, scope.ends_at)] = []
    for row in active:
        if isinstance(row, Settlement):
            place = f"{row.name} ({row.parent})" if row.parent else f"{row.name} целиком"
            number = ""
        else:
            place, number = row.street, row.number
        key = row.municipality, place, row.starts_at, row.ends_at
        if isinstance(row, Address) and (key in whole_streets or any(
            house_in_range(number, part.strip())
            for printed in printed_ranges.get(key, ()) for part in printed.split(",")
        )):
            continue
        grouped.setdefault(key, []).append(number)
    if notice.kind == "water":
        timed_segments = {segment for scope in notice.water_districts for segment in scope.segments}
        for segment in notice.segments:
            if segment in timed_segments:
                continue
            periods = {(scope.starts_at, scope.ends_at) for scope in notice.water_districts
                       if scope.municipality == segment.municipality}
            if not periods and len(notice.windows) == 1:
                window = notice.windows[0]
                periods = {(window.starts_at, window.ends_at)}
            if len(periods) != 1:
                continue
            (start, end), = periods
            if start < tomorrow and now < end:
                place = f"{segment.street}, от {segment.start} до {segment.end}"
                grouped.setdefault((segment.municipality, place, start, end), [])
    districts: dict[str, None] = {}
    details: list[str] = []
    for (scope_name, place, start, end), numbers in grouped.items():
        municipality, settlement = split_settlement_context(scope_name)
        district = _municipality_label(municipality, policy)
        districts[district] = None
        address = ", ".join(part for part in (district, settlement, place, *dict.fromkeys(numbers))
                            if part)
        details.append(f"{address} — {_outage_period(start, end, now)}")
    names = list(districts)
    if not names:
        return "", ()
    lead = ", ".join(names[:3])
    other = len(names) - 3
    if other > 0:
        word = "район" if other == 1 else "района" if 2 <= other <= 4 else "районов"
        lead += f" и ещё {other} {word}"
    return lead + ".", tuple(details)


def _routes(session: Session, now: datetime, policy: Pilot) -> list[Entry]:
    today = now.date()
    result = []
    items = session.scalars(select(RawItem).join(Source).where(
        Source.id == SOURCE_ID, Source.city == _CITY, Source.enabled.is_(True),
        Source.ownership == "official",
    ).order_by(RawItem.ingested_at.desc(), RawItem.id.desc()).limit(70))
    for item in items:
        doc = (_verified_transport_revision(session, item, now)
               or EvidenceDocument.model_validate(item, from_attributes=True))
        if _notice_id(doc) is None or transport_notice_suspended(doc.body):
            continue
        period = _PERIOD.fullmatch(doc.body.partition("\n")[0])
        if period is None:
            continue
        try:
            start, end = (datetime.strptime(value, "%d.%m.%Y").date() for value in period.groups())
        except ValueError:
            continue
        if not start <= today <= end:
            continue
        route_text = _MISPRINTED_ROUTE_NUMBER.sub(r"\1бр.", doc.body)
        _, routes, _, _ = _signature(doc.title, route_text, today.year)
        if not routes:
            continue
        numbers = ", ".join(sorted(routes)[:8]).upper()
        period_text = f"до {_day(end, year=today.year)}"
        brief = policy.transport_briefs.get(_evidence_sha(doc))
        if brief is not None:
            text, details = brief.text, brief.details
        elif len(routes) == 1 and _CIRCULAR_ROUTE.search(doc.body):
            text = f"Линия {numbers} работает по кольцевому маршруту {period_text}."
            details = (("На изменённом участке сохраняются все остановки.",)
                       if _EXISTING_STOPS.search(doc.body) else ())
        elif len(routes) == 1 and (moved := _MOVED_STOP.findall(" ".join(doc.body.split()))):
            moved = list(dict.fromkeys(moved))
            stops = ", ".join(f"«{stop.strip()}»" for stop in moved[:4])
            text = f"На маршруте {numbers} {period_text} изменены остановки: {stops}."
            details = ()
        else:
            continue
        route_label = "линии" if len(routes) == 1 else "линиях"
        continuation = (f"Продолжаются изменения на {route_label} {numbers} {period_text}."
                        if start < end else "")
        result.append(Entry(_LABELS["route"], text, item.url, starts_on=start, source_url=item.url,
                            source_id=doc.source_id, evidence_sha=_evidence_sha(doc),
                            address_rows=details, continuation_text=continuation))
    return sorted(result, key=lambda entry: entry.starts_on != today)


def morning_entries(session: Session, now: datetime, forecast: Forecast | None,
                    warning: str | None = None) -> list[Entry]:
    policy = _policy()
    notices = _incidents(session, now, policy)
    roads = [item for item in notices if item.label == _LABELS["road"]]
    routes = _routes(session, now, policy)
    road_maps = {(item.url, item.evidence_sha): item.map_id for item in roads if item.map_id}
    routes = [replace(item, map_id=road_maps.get((item.url, item.evidence_sha), ""))
              for item in routes]
    route_url = routes[0].url if routes else None
    roads = [item for item in roads if item.text and item.url != route_url]
    routes = [_link_to_published(session, entry, now) for entry in routes]
    roads = [_link_to_published(session, entry, now) for entry in roads]
    utility = [_link_to_published(session, entry, now)
               for entry in notices if entry.label != _LABELS["road"]]
    weather = [Entry(_LABELS["weather"], forecast.text, FORECAST_URL, "РХМЗ")] if forecast else []
    if warning:
        weather = [Entry(_LABELS["weather"], warning, WARNING_URL, "РХМЗ / MeteoAlarm")]
    traffic = roads[:1] + routes[:1]
    first = weather + traffic if warning or (forecast and forecast.hazardous) else traffic + weather
    chosen = (first + utility + roads[1:2])[:4]
    # Дополнительный маршрут занимает только свободное место и не повторяет
    # выбранное сообщение о работах из того же источника.
    seen = {url for e in chosen for url in (e.source_url, e.url) if url}
    for route in routes[1:]:
        if len(chosen) == 4:
            break
        if route.url not in seen and route.source_url not in seen:
            chosen.append(route)
            seen.update((route.url, route.source_url))
    return chosen


def evening_entries(session: Session, now: datetime) -> list[Entry]:
    since = datetime.combine(now.date(), time.min, now.tzinfo)
    posts = session.execute(select(Post, EditorialRun, RawItem.url)
        .join(EditorialRun, EditorialRun.post_id == Post.id)
        .join(RawItem, RawItem.id == EditorialRun.raw_item_id).where(
        Post.city == _CITY, Post.telegram_message_id > 0, Post.published_at >= since,
        Post.published_at <= now, EditorialRun.delivery_status == "sent",
        ~Post.title.startswith("[тестовый запуск]"),
    ).order_by(Post.published_at.desc(), Post.id.desc()).limit(30 * MAX_MEMBERS)).all()
    covered_flights: dict[tuple[object, ...], set[tuple[str, str]]] = {}
    scanned_messages: set[int] = set()
    candidates = []
    for post, run, source_url in posts:
        message_id = post.telegram_message_id
        if message_id is None:
            continue
        if message_id not in scanned_messages:
            if len(scanned_messages) >= 30:
                continue
            scanned_messages.add(message_id)
        published = effective_published_text(post, run)
        if "_published_correction" in run.outcome and not published.corrected:
            continue
        if published.body.lstrip().startswith("Реклама\n") or published.title.startswith("Реклама"):
            continue
        title = _short(_recap_text(published.title))
        title_key = re.sub(r"[^\w]+", " ", title.casefold()).strip()
        if not title_key:
            continue
        published_at = post.published_at
        if published_at is not None and published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=UTC)
        flight = flight_cancellation_key(
            published.title, published.body, published_at=published_at, city=_CITY)
        if flight is not None:
            identity, directions = flight
            if directions:
                covered = covered_flights.setdefault(identity, set())
                if directions <= covered:
                    continue
                covered.update(directions)
        lead = _complete_text(_recap_text(published.body.partition("\n\n")[0]), 240, words=36)
        if (published.body.lstrip().startswith("#") or "https://" in lead
                or lead.casefold().rstrip(".") == title.casefold()):
            lead = ""
        # Сохраняем подтверждённый маркер до удаления эмодзи из текста.
        # Общая категория транспорта включает, например, и авиарейсы.
        keys = {"transport": ("road", "route"), "utilities": ("water", "power")}
        section = next((_LABELS[k] for k in keys.get(post.category, ())
                        if published.title.startswith(NEWS_SECTION_MARKERS[k] + " ")), "")
        entry = Entry(title, lead, f"{_CHANNEL}/{post.telegram_message_id}", "Подробнее",
                      source_url=source_url, recap_section=section)
        candidates.append((_PRIORITY.get(post.category, 4), (title_key, flight), message_id, entry))
    seen = set()
    used_messages: set[int] = set()
    entries = []
    for _, dedup_key, message_id, entry in sorted(candidates, key=lambda row: row[0]):
        if dedup_key in seen or message_id in used_messages:
            continue
        seen.add(dedup_key)
        used_messages.add(message_id)
        entries.append(entry)
    return entries[:4]


def _tomorrow_entries(session: Session, now: datetime) -> list[Entry]:
    tomorrow = now.date() + timedelta(days=1)
    tomorrow_start = datetime.combine(tomorrow, time.min, now.tzinfo)
    policy = _policy()
    entries = {entry.url: entry for entry in _incidents(session, tomorrow_start, policy)
               if entry.starts_on == tomorrow and entry.text}
    # Preserve a separately requested announcement if the normal scan is unusually busy.
    for source in policy.official_reminder_sources.get(tomorrow, ()):
        candidate = entries.pop(source, None)
        entries = {source: candidate or Entry(_LABELS["water"], "", source, starts_on=tomorrow,
                                              source_id="city_beograd_news"), **entries}
    for event in export_events(session, observed_at=now).events:
        if (event.archived or event.sponsored
                or event.starts_at.astimezone(now.tzinfo).date() != tomorrow):
            continue
        raw = session.scalar(select(RawItem).join(Source).where(
            RawItem.url == event.source_url, Source.city == _CITY, Source.ownership == "official",
            Source.enabled.is_(True),
        ).order_by(RawItem.ingested_at.desc(), RawItem.id.desc()).limit(1))
        if raw is not None:
            document = EvidenceDocument.model_validate(raw, from_attributes=True)
            entries.setdefault(raw.url, Entry(
                _LABELS["event"], event.title, raw.url, map_id=event.id,
                starts_on=tomorrow, source_id=raw.source_id,
                evidence_sha=_evidence_sha(document), place=True,
                original=int(event.post_url.rsplit("/", 1)[-1]),
                scheduled_start=event.starts_at, scheduled_end=event.ends_at,
            ))
    return list(entries.values())


def _original_post(
    session: Session, url: str, *, as_of: datetime | None = None, evidence_sha: str = "",
) -> int | None:
    query = select(Post.telegram_message_id, RawItem.title, RawItem.body).join(
        EditorialRun, EditorialRun.post_id == Post.id,
    ).join(RawItem, RawItem.id == EditorialRun.raw_item_id).where(
        Post.city == _CITY, EditorialRun.delivery_status == "sent", RawItem.url == url,
        Post.telegram_message_id > 0, ~Post.title.startswith("[тестовый запуск]"),
    )
    if as_of is None:
        query = query.order_by(Post.published_at.asc(), Post.id.asc())
    else:
        # Do not point today's schedule at a post about an earlier revision of the same URL.
        query = query.where(
            Post.published_at <= as_of,
            EditorialRun.evidence["title"].as_string() == RawItem.title,
            EditorialRun.evidence["body"].as_string() == RawItem.body,
        ).order_by(Post.published_at.desc(), Post.id.desc())
    if not evidence_sha:
        return session.scalars(query.limit(1)).first()
    for message_id, title, body in session.execute(query).tuples():
        if _content_sha(title, body) == evidence_sha:
            return message_id
    return None


def _link_to_published(session: Session, entry: Entry, now: datetime) -> Entry:
    for url in dict.fromkeys((entry.url, entry.source_url or entry.url)):
        if message_id := _original_post(session, url, as_of=now, evidence_sha=entry.evidence_sha):
            return replace(entry, url=f"{_CHANNEL}/{message_id}", link_text="Подробнее")
    return entry


async def _confirm_reminder(client: httpx.AsyncClient, entry: Entry) -> Entry | None:
    # The registry selects the parser. URL identity is checked again after the network call.
    if entry.starts_on is None or not re.fullmatch(r"[a-z0-9_]+", entry.source_id):
        return None
    registry = Path(f"cities/belgrade/sources/{entry.source_id}.yaml")
    if not registry.is_file():
        return None
    config = load_source_file(registry)
    if config.ownership != "official" or config.extraction.status != "active":
        return None
    zone = ZoneInfo("Europe/Belgrade")
    day_start = datetime.combine(entry.starts_on, time.min, zone)
    next_day = day_start + timedelta(days=1)
    try:
        async with asyncio.timeout(14):
            collector = (BelgradeArticleCollector(config, client)
                         if entry.source_id in {"city_beograd_news", "city_beograd"}
                         else build_collector(config, client))
            exact = getattr(collector, "collect_url", None)
            if not callable(exact):
                return None
            live = await exact(entry.url)
    except (TimeoutError, httpx.HTTPError, ValueError):
        return None
    if live.url != entry.url or live.source_id != entry.source_id:
        return None
    document = EvidenceDocument.model_validate(live, from_attributes=True)
    same = _evidence_sha(document) == entry.evidence_sha
    # If address or timing changed, an old map button could open stale boundaries.
    # Hold these for the revision loop unless the announcement is the explicitly
    # configured water source and supplies its full current scope.
    text, address_rows = entry.text, entry.address_rows
    if entry.place:
        place = resolve_event_place(document, live.source_html or "",
                                    profile=load_city_profile(_CITY))
        if place is None or not same:
            return None
        place = next((slot for slot in event_occurrences(place)
                      if slot["id"] == entry.map_id), None)
        if place is None:
            return None
        starts = datetime.fromisoformat(place["starts_at"]).astimezone(zone)
        end = datetime.fromisoformat(place["ends_at"]) if place["ends_at"] else None
        if starts.date() != entry.starts_on or (starts, end) != (
            entry.scheduled_start, entry.scheduled_end,
        ):
            return None
        text = f"{entry.text} · {starts:%H:%M}, {place['venue']['name']}."
    elif entry.label == _LABELS["water"]:
        period = water_outage_window(document)
        scopes = extract_water_outage_scopes(document)
        if period is None and not scopes:
            return None
        notice = _water(document, None, None, {}, None, scopes)
        if notice.starts_at is None or notice.starts_at.astimezone(zone).date() != entry.starts_on:
            return None
        reported = reported_water_places(document)
        if reported is not None and period is not None:
            starts, ends = period
            text = f"{reported[0]} — {starts:%H:%M}–{ends:%H:%M}."
            address_rows = (f"Посёлки: {', '.join(reported[1])}", f"Улицы: {reported[2]}")
        elif same:
            updated_text, address_rows = _incident_content(notice, day_start, next_day, _policy())
            text = updated_text or text
        else:
            return None
    elif entry.label == _LABELS["power"]:
        schedule = extract_power_scopes(document)
        if (not same or not schedule
                or min(row.starts_at for row in schedule).date() != entry.starts_on):
            return None
    elif entry.label == _LABELS["road"]:
        geometry = extract_transport_map(document, live.source_html or "")
        restriction = _road(document, document, geometry, None, {})
        if not same or restriction is None or restriction.starts_on != entry.starts_on:
            return None
    else:
        return None
    return replace(entry, text=_complete_text(text, 230), address_rows=address_rows,
                   evidence_sha=_evidence_sha(document),
                   map_id=entry.map_id if same else "", reminder=True)


def reply_target(
    slot: Slot, confirmed: Sequence[Entry], originals: dict[str, int | None],
) -> int | None:
    """Only a standalone reminder answers its original post; a digest is its own post and
    must not show another story's headline above it (#335)."""
    if slot.kind == "reminder" and len(confirmed) == 1:
        return originals[confirmed[0].url]
    return None


def _transport_revision(entry: Entry) -> str | None:
    if not (entry.continuation_text and entry.source_url and entry.evidence_sha):
        return None
    content = json.dumps(
        [entry.evidence_sha, entry.text, entry.address_rows, entry.map_id, entry.continuation_text],
        ensure_ascii=False,
    )
    return _content_sha(entry.source_url, content)


def _morning_continuations(
    slot: Slot, entries: list[Entry], state: dict[str, Any],
) -> list[Entry]:
    originals: dict[str, int] = {}
    history = state.get(_HISTORY, {})
    for offset in range(1, _TRANSPORT_REPEAT_DAYS):
        day = slot.scheduled.date() - timedelta(days=offset)
        receipt = history.get(f"{_CITY}:{day}:morning", {})
        if not isinstance(receipt, dict):
            continue
        message_id = receipt.get("message_id")
        revisions = receipt.get("full_transport_revisions")
        if (receipt.get("state") == "sent" and type(message_id) is int and message_id > 0
                and isinstance(revisions, list)):
            for revision in revisions[:4]:
                if isinstance(revision, str):
                    originals.setdefault(revision, message_id)
    result = []
    for entry in entries:
        revision = _transport_revision(entry)
        if revision is not None and (original := originals.get(revision)):
            url = entry.url if entry.link_text == "Подробнее" else f"{_CHANNEL}/{original}"
            entry = replace(entry, text=entry.continuation_text, url=url, link_text="Подробнее",
                            address_rows=(), continuation_text="")
        result.append(entry)
    return result


def _section_rows(entries: list[Entry]) -> list[tuple[Entry, str | None]]:
    """Группируем уже отобранные пункты. Напоминания на завтра идут отдельно."""
    groups: list[list[Entry]] = []
    sections: dict[tuple[str, bool], list[Entry]] = {}
    for item in entries[:4]:
        label = item.recap_section or item.label
        if label not in _SECTIONS:
            groups.append([item])
            continue
        key = label, item.reminder
        if key not in sections:
            sections[key] = []
            groups.append(sections[key])
        sections[key].append(item)
    rows: list[tuple[Entry, str | None]] = []
    for group in groups:
        if len(group) == 1:
            rows.append((group[0], None))
        else:
            header = group[0].recap_section or group[0].label
            rows.extend((item, header if i == 0 else "") for i, item in enumerate(group))
    return rows


def render(slot: Slot, entries: list[Entry], telegram_app: str | None = None) -> Digest | None:
    if not entries or (len(entries) < 2 and slot.kind != "morning"
                       and not any(entry.reminder for entry in entries)):
        return None
    reminder_only = bool(entries) and all(entry.reminder for entry in entries)
    title = _TITLE["reminder"] if reminder_only else _TITLE[slot.kind]
    day = slot.scheduled.date() + timedelta(days=1 if reminder_only else 0)
    lines = [f"<b>{title} · {_day(day)}</b>"]
    details: dict[int, tuple[str, tuple[str, ...]]] = {}
    displayed = _section_rows(entries)
    for entry, header in displayed:
        tomorrow = "Завтра · " if entry.reminder and not reminder_only else ""
        text = f" — {escape(entry.text)}" if entry.text else ""
        original = (f' · <a href="{_CHANNEL}/{entry.original}">Первый пост</a>'
                    if entry.original else "")
        location = ""
        if entry.place and entry.map_id:
            url = map_event_url(entry.url, telegram_app=telegram_app, places=True)
            location = f' · <a href="{escape(url, quote=True)}">На карте</a>'
        label_html = f"<b>{escape(tomorrow + entry.label)}</b>"
        link = f' <a href="{escape(entry.url, quote=True)}">{entry.link_text}</a>'
        if entry.address_link:
            link += f' · <a href="{escape(entry.address_link, quote=True)}">Все адреса</a>'
        if header is not None:
            label_html = f"<b>{escape(tomorrow + header)}</b>\n" if header else ""
            label_html += "• "
            if entry.recap_section:
                label_html += f"<b>{escape(entry.label)}</b>"
            else:
                text = escape(entry.text)
        elif entry.label in {_LABELS["road"], _LABELS["route"]} and entry.link_text == "Источник":
            label_html = f'<a href="{escape(entry.url, quote=True)}">{label_html}</a>'
            link = ""
        gap = "\n" if header == "" else "\n\n"
        lines.append(f"{gap}{label_html}{text}{link}{original}{location}")
        if entry.address_rows:
            heading = ("Адреса и время работ" if entry.label in {_LABELS["power"], _LABELS["water"]}
                       else "Подробнее")
            details[len(lines) - 1] = (heading, entry.address_rows)
    tag = ("#Коммуналка" if reminder_only and all(
        item.label in {_LABELS["water"], _LABELS["power"]} for item in entries
    ) else "#Сводка")
    lines.append("\n\n" + tag)
    units = formatted_text_units("".join(lines))
    remaining_rows = sum(len(rows) for _, rows in details.values())
    remaining_units = TELEGRAM_TEXT_LIMIT - units
    full_details = set()
    for index, (title, rows) in details.items():
        heading = f"<b>{title}</b>"
        overflow = "Полный список — по ссылке выше."
        budget = remaining_units * len(rows) // max(1, remaining_rows)
        remaining_rows -= len(rows)
        remaining = budget - formatted_text_units(heading + overflow) - 4
        quote = [heading]
        for row in rows:
            line = f"• {escape(row)}"
            remaining -= formatted_text_units(line) + 1
            if remaining < 0:
                quote.append(overflow)
                break
            quote.append(line)
        quote_html = "\n<blockquote expandable>" + "\n".join(quote) + "</blockquote>"
        quote_units = formatted_text_units(quote_html)
        if len(quote) > 1 and budget >= quote_units:
            lines[index] += quote_html
            remaining_units -= quote_units
            if quote[-1] != overflow:
                full_details.add(index)
    revisions = tuple(dict.fromkeys(
        revision for index, (entry, _) in enumerate(displayed, start=1)
        if (not entry.address_rows or index in full_details)
        and (revision := _transport_revision(entry))
    )) if slot.kind == "morning" else ()
    return Digest("".join(lines), map_digest_url(
        tuple(dict.fromkeys(item.map_id for item in entries[:4] if item.map_id and not item.place)),
        telegram_app=telegram_app,
    ), revisions)


def _cover(slot: Slot) -> tuple[Path, str] | None:
    base = Path("cities/belgrade/digest-covers")
    try:
        manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
        options = manifest[slot.kind]
        if not options:
            return None
        index = (slot.scheduled.date() - date(2026, 11, 13)).days % len(options)
        item = options[index]
        name = item["file"]
        if not re.fullmatch(r"(?:morning|evening)-[0-9]{2}\.jpg", name):
            return None
        path = base / name
        TelegramBotAPI._photo(path)
        url = item["url"]
        if not url.startswith("https://commons.wikimedia.org/wiki/File:"):
            return None
        credit = f'<a href="{escape(url, quote=True)}">Фото: {escape(item["artist"])}</a>'
        return path, f'{credit} · {escape(item["license"])} · кадрировано'
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _with_cover(
    slot: Slot, entries: list[Entry], digest: Digest, telegram_app: str | None,
) -> tuple[Digest, Path | None]:
    if slot.kind == "reminder" or all(entry.reminder for entry in entries):
        return digest, None
    cover = _cover(slot)
    if cover is None:
        return digest, None
    photo, credit = cover
    suffix = "\n\n" + credit
    if formatted_text_units(digest.html + suffix) <= 1024:
        return replace(digest, html=digest.html + suffix), photo

    compact = [
        entry if entry.label in _SECTIONS else replace(entry, text=_complete_text(entry.text, 125))
        for entry in entries[:4]
    ]
    utility = {_LABELS["water"], _LABELS["power"]}
    longest_first = sorted(
        range(len(compact)), key=lambda i: sum(map(len, compact[i].address_rows)), reverse=True,
    )
    for index in [None, *longest_first]:
        if index is not None:
            entry = compact[index]
            if entry.label not in utility or not entry.address_rows:
                continue
            address_link = (map_digest_url((entry.map_id,), telegram_app=telegram_app)
                            if entry.map_id else entry.url if entry.link_text == "Подробнее"
                            else None)
            if address_link is None:
                continue
            # An exact original already has a reader-facing link in the lead.
            compact[index] = replace(entry, address_rows=(),
                                     address_link=address_link if address_link != entry.url else "")
        candidate = render(slot, compact, telegram_app)
        if candidate is not None and formatted_text_units(candidate.html + suffix) <= 1024:
            return replace(candidate, html=candidate.html + suffix), photo
    return digest, None


Commit = Callable[[dict[str, Any], str, dict[str, Any]], tuple[dict[str, Any], str]]


async def deliver(slot: Slot, digest: Digest, state: dict[str, Any], sha: str, commit: Commit,
                  send: Callable[[], Awaitable[int]]) -> dict[str, Any]:
    receipts = state.get(_HISTORY, {})
    if slot.key in receipts:
        return cast(dict[str, Any], receipts[slot.key])
    intent = {"state": "sending", "scheduled_at": slot.scheduled.isoformat(),
              "html_sha256": hashlib.sha256(digest.html.encode()).hexdigest()}
    claimed, claimed_sha = commit(state, sha, {_HISTORY: {**receipts, slot.key: intent}})
    receipt: dict[str, Any]
    try:
        message_id = await send()
        if type(message_id) is not int or message_id <= 0:
            raise ValueError("invalid Telegram receipt")
    except Exception:
        receipt = {**intent, "state": "uncertain"}
    else:
        receipt = {**intent, "state": "sent", "message_id": message_id}
        if digest.full_transport_revisions:
            receipt["full_transport_revisions"] = list(digest.full_transport_revisions)
    commit(claimed, claimed_sha, {_HISTORY: {**receipts, slot.key: receipt}})
    return receipt


async def run(database: Path, slot: Slot, state: dict[str, Any], sha: str, commit: Commit,
              environment: dict[str, str]) -> dict[str, Any]:
    if slot.key in state.get(_HISTORY, {}):
        return cast(dict[str, Any], state[_HISTORY][slot.key])
    async with httpx.AsyncClient(
        timeout=12, follow_redirects=False, verify=source_ssl_context(),
    ) as client:
        now = datetime.now(UTC).astimezone(slot.scheduled.tzinfo)
        forecast = None
        warning = None
        weather_details: dict[str, Any] = {}
        if slot.kind == "morning":
            weather = await collect_weather(client, now)
            forecast, warning = weather.forecast, weather.warning
            weather_details["weather_sources"] = weather.statuses()
        engine = create_engine(f"sqlite:///{database.resolve().as_uri()}?mode=ro&uri=true")
        try:
            with Session(engine) as session:
                entries = (
                    morning_entries(session, now, forecast, warning) if slot.kind == "morning"
                    else evening_entries(session, now) if slot.kind == "evening" else []
                )
                candidates = _tomorrow_entries(session, now) if slot.kind != "morning" else []
                originals = {entry.url: entry.original or _original_post(
                    session, entry.source_url or entry.url,
                ) for entry in candidates}
                matching_posts = {entry.url: _link_to_published(session, entry, now)
                                  for entry in candidates if not entry.place
                                  and entry.evidence_sha}
        finally:
            engine.dispose()
        reply_to = None
        confirmed: list[Entry] = []
        for offset in range(0, min(12, len(candidates)), 4):
            confirmed.extend(entry for entry in await asyncio.gather(*(
                _confirm_reminder(client, candidate) for candidate in candidates[offset:offset + 4]
            )) if entry is not None)
            if len(confirmed) >= 4:
                break
        confirmed = confirmed[:4]
        priority_url = None
        if slot.kind != "morning":
            priority_url = next(iter(_policy().official_reminder_sources.get(
                now.date() + timedelta(days=1), (),
            )), None)
        priority_missing = bool(priority_url and all(row.url != priority_url for row in confirmed))
        if (((priority_missing or candidates and not confirmed) and len(entries) < 2)
                or priority_missing and now < slot.expires - timedelta(minutes=15)):
            return {"state": "reminder_source_unconfirmed", "items": len(candidates),
                    **weather_details}
        if confirmed:
            reply_to = reply_target(slot, confirmed, originals)
            for index, item in enumerate(confirmed):
                linked = matching_posts.get(item.url)
                if linked and linked.url != item.url and linked.evidence_sha == item.evidence_sha:
                    confirmed[index] = replace(item, url=linked.url, link_text=linked.link_text)
                else:
                    confirmed[index] = replace(item, original=originals[item.url])
            entries = confirmed + entries[:max(0, 4 - len(confirmed))]
        telegram_app = environment.get("RELOCANT_MAP_TELEGRAM_APP")
        if slot.kind == "morning":
            entries = _morning_continuations(slot, entries, state)
        digest = render(slot, entries, telegram_app)
        if digest is None:
            return {"state": "insufficient_items", "items": len(entries), **weather_details}
        digest, photo = _with_cover(slot, entries, digest, telegram_app)
        if datetime.now(UTC) >= slot.expires:
            return {"state": "window_closed", **weather_details}
        bot = TelegramBotAPI(environment["TELEGRAM_BOT_TOKEN"], client)
        receipt = await deliver(slot, digest, state, sha, commit, lambda: bot.send_digest_message(
            APPROVED_CHANNEL_ID, digest.html, map_url=digest.map_url,
            reply_to=reply_to, photo=photo,
        ))
        return {**receipt, **weather_details}
