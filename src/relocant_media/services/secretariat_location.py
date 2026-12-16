"""Одна привязка к дому, перекрёстку или участку для всех указанных дней работ."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from relocant_media.ai.models import EvidenceDocument
from relocant_media.ai.package import canonical_json
from relocant_media.collectors.bgprevoz_changes import transport_notice_suspended
from relocant_media.collectors.bgsaobracaj_notices import SOURCE_ID, match_bgsaobracaj_notice
from relocant_media.services.local_outage_geometry import AreaIndex
from relocant_media.services.local_street_geometry import StreetIndex
from relocant_media.services.road_scope import (
    _CALENDAR_DATE,
    _MAX_NOTICE_BYTES,
    _PLACE,
    _PRINTED_DATE,
    _WEEKDAY,
    _WEEKDAYS,
    _cross_name,
    _printed_date,
    _resolve,
)
from relocant_media.services.utility_geography import _MUNICIPALITIES, _name
from relocant_media.services.utility_map import belgrade_area_index

# Только один явно описанный объект. Номер кадастрового участка не является адресом.
_SITE = re.compile(
    r"\b(?:обустав[еа] саобраћаја(?: и заузећа коловоза|, заузећа и раскопавања коловоза)?"
    r"|заузет (?:део )?коловоза?(?: \(крајња десна саобраћајна трака\))?) "
    rf"у (?:ул\.|улици) (?P<street>{_PLACE})"
    rf"(?: (?:испред |код )?бр\.\s*(?P<number>[1-9]\d{{0,4}}[а-яђјљњћџ]?)"
    rf"(?: \(испред кп \d+(?:/\d+)? ко (?P<cadastre>{_PLACE})\))?"
    rf"| код раскрснице са (?:ул\.|улицом) (?P<cross>{_PLACE})"
    rf"| *, од (?:ул\.|улице) (?P<start>{_PLACE}) до (?:ул\.|улице) (?P<end>{_PLACE}))"
    rf" *, (?:фаза (?P<phase>\d+), )?(?:у београду, )?"
    rf"на територији (?:градске )?општине (?P<municipality>{_PLACE}), (?P<calendar>.+)\Z"
)
_DAYS = re.compile(
    rf"(?:дана|данима) *:? *(?P<dates>{_PRINTED_DATE}"
    rf"(?:(?: *, *| и ){_PRINTED_DATE}){{0,299}})(?: године)?\.?"
)
_PERIOD = re.compile(
    rf"у (?:временском )?периоду од (?P<first>{_PRINTED_DATE})(?: године)? "
    rf"до (?P<last>{_PRINTED_DATE})(?: године)?"
    rf"(?: \(свак(?:ог|е) (?P<weekday>{_WEEKDAY})\)"
    r"|(?P<phase> *\( *ф *аза \d+ *\)|, ф *аза \d+))?\.?"
)


@dataclass(frozen=True)
class RoadSite:
    label: str
    periods: tuple[tuple[date, date], ...]
    dates_only: bool
    geometry: dict[str, Any]

    def review(self) -> dict[str, Any]:
        geometry = self.geometry
        if "segment" in geometry:
            # Для проверки достаточно границ и отпечатка линии из того же справочника.
            geometry = {"segment": geometry["segment"], "geometry_sha256":
                        hashlib.sha256(canonical_json(geometry).encode()).hexdigest()}
        return {
            "label": self.label, "geometry": geometry, "dates_only": self.dates_only,
            "periods": [{"starts_on": a.isoformat(), "ends_on": b.isoformat()}
                        for a, b in self.periods],
        }


def _calendar(text: str, phase: str | None) -> tuple[tuple[tuple[date, date], ...], bool] | None:
    try:
        if listed := _DAYS.fullmatch(text):
            days = tuple(_printed_date(day) for day in _CALENDAR_DATE.findall(listed["dates"]))
            if not days or days != tuple(sorted(set(days))):
                return None
            return tuple((day, day) for day in days), True
        period = _PERIOD.fullmatch(text)
        if period is None or (phase and period["phase"]):
            return None
        first, last = _printed_date(period["first"]), _printed_date(period["last"])
        if last < first:
            return None
        if period["weekday"] is None:
            return ((first, last),), first == last
        offset = (_WEEKDAYS[period["weekday"]] - first.weekday()) % 7
        offsets = range(offset, (last - first).days + 1, 7)
        if not 1 <= len(offsets) <= 300:
            return None
        days = tuple(first + timedelta(days=n) for n in offsets)
        return tuple((day, day) for day in days), True
    except ValueError:
        return None


def _junction(street: str, cross: str, city: str, streets: StreetIndex) -> dict[str, Any] | None:
    roads = streets.get(city, {})
    left, right = _cross_name(street, roads), _cross_name(cross, roads)
    if left is None or right is None or left == right:
        return None
    shared = {p[0] for way in roads[left] for p in way[2]} & {
        p[0] for way in roads[right] for p in way[2]
    }
    if len(shared) != 1:
        return None
    coords = {(lat, lon) for key in (left, right) for way in roads[key]
              for node, lat, lon in way[2] if node in shared}
    if len(coords) != 1:
        return None
    lat, lon = coords.pop()
    return {"street": roads[left][0][1], "cross": roads[right][0][1],
            "municipality": city, "lat": lat, "lon": lon, "node": shared.pop()}


def secretariat_site(
    document: EvidenceDocument, streets: StreetIndex, areas: AreaIndex | None = None,
) -> RoadSite | None:
    if (document.source_id != SOURCE_ID or not match_bgsaobracaj_notice(document.url)
            or len(document.body.encode()) > _MAX_NOTICE_BYTES
            or transport_notice_suspended(document.body)):
        return None
    body = _name(document.body).removesuffix(" мапа заузећа")
    match = _SITE.search(body)
    if match is None or re.search(
        r"\b(?:ул\.|улици|бр\.|фаза\w*|данима|свак\w*|часов[аи]?|сати|општине)\s"
        r"|\d{1,2}[.:]\s*\d",
        body[:match.start()],
    ):
        return None
    city, street = match["municipality"], match["street"]
    if city not in _MUNICIPALITIES or match["cadastre"] not in (None, city):
        return None
    calendar = _calendar(match["calendar"], match["phase"])
    if calendar is None:
        return None
    periods, dates_only = calendar
    if number := match["number"]:
        found = (areas or belgrade_area_index()).address(street, number, city)
        if found is None:
            return None
        geometry = {"street": found.street, "number": found.number, "municipality": city,
                    "lat": found.point[0], "lon": found.point[1], "osm_url": found.osm_url,
                    "source_id": found.source_id, "source_url": found.source_url}
        label = f"У дома {found.street}, {found.number} · {city.title()}"
    elif cross := match["cross"]:
        junction = _junction(street, cross, city, streets)
        if junction is None:
            return None
        geometry = junction
        label = f"У перекрёстка {geometry['street']} и {geometry['cross']} · {city.title()}"
    else:
        names = {key: match[key] for key in ("street", "start", "end")}
        line = _resolve(names, streets, {city})
        if line is None:
            return None
        geometry = line
        segment = line["segment"]
        label = f"{segment['street']}: {segment['start']} — {segment['end']}"
    return RoadSite(label, periods, dates_only, geometry)
