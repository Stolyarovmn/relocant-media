"""Ориентиры на улицах в пределах вида городской схемы. Вид не задаёт зону работ."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from bs4 import Tag

from relocant_media.ai.models import EvidenceDocument
from relocant_media.collectors.bgprevoz_changes import transport_notice_suspended
from relocant_media.collectors.bgsaobracaj_notices import (
    SOURCE_ID,
    match_bgsaobracaj_notice,
    notice_content,
)
from relocant_media.services.exhibition_map_point import MAX_HTML_BYTES
from relocant_media.services.local_street_geometry import StreetIndex, local_street_name
from relocant_media.services.road_scope import (
    _BELGRADE,
    _LIST_PERIOD,
    _MAX_NOTICE_BYTES,
    _PRINTED_DATE,
    _WEEKDAY,
    _WEEKDAYS,
    _cross_name,
    _listed_period,
    _printed_date,
)
from relocant_media.services.transport_map_source import _visible
from relocant_media.services.utility_geography import _MUNICIPALITIES, _name

_VIEWER = ("https://szsgis.beograd.gov.rs/portal/apps/webappviewer/index.html"
           "?id=d63574931dc04551b7109cdc1a3359ea&extent=")
_EXTENT = re.compile(r"(?:[0-9]{7}(?:\.[0-9]{1,12})?(?:%2[Cc]|,)){4}102100")
_DATE_RANGE = re.compile(
    rf"{_LIST_PERIOD}(?:\s*\(свак(?:е|ог) (?P<weekday>{_WEEKDAY})\)|, фаза \d+)? *\.?\Z"
)
_TIMED = re.compile(
    rf"дана (?P<day>{_PRINTED_DATE}) године у периоду од (?P<start>\d{{1,2}}) "
    r"до (?P<end>\d{1,2}) часова\.?\Z"
)
_DISTRICT = re.compile(r"на територији (?:градске )?општине ([^,]{1,45}),\s*\Z")
_ROAD = re.compile(
    r"\b(?:у (?:ул\.|улици) (?P<names>[^()]{1,240})"
    r"|у булевару (?P<avenue>[^,]{1,80})"
    r"|на (?P<route>[а-яђјљњћџ-]{2,50})ом путу)\Z"
)
_RESTRICTION = re.compile(
    r"\b(?:обустав[ае] саобраћаја|обустављен саобраћаја?|измењен режим саобраћаја"
    r"|измене режима саобраћаја|заузет део коловоза)\b"
)
_EXTRA_SCHEDULE = re.compile(
    r"\d{1,2}\.\s*\d{1,2}\.|\d{1,2}:\d{2}|\b(?:свак\w*|часов[аи]?|сати|одложен\w*)\b"
)
Bounds = tuple[tuple[float, float], tuple[float, float]]
Periods = tuple[tuple[datetime, datetime], ...]


def scheme_bounds(url: str) -> Bounds | None:
    """У фиксированного приложения Белграда extent в Web Mercator, WKID 102100."""
    if not url.startswith(_VIEWER):
        return None
    raw = url[len(_VIEWER):]
    if not _EXTENT.fullmatch(raw):
        return None
    x, y, u, v = map(float, re.split(r"%2[Cc]|,", raw)[:4])
    if not (0 < u - x <= 10_000 and 0 < v - y <= 10_000):
        return None

    def location(east: float, north: float) -> tuple[float, float]:
        return (math.degrees(math.atan(math.sinh(north / 6378137))),
                math.degrees(east / 6378137))

    south, west = location(x, y)
    north, east = location(u, v)
    if 44.2 <= south < north <= 45.2 and 19.8 <= west < east <= 21.1:
        return (south, west), (north, east)
    return None


def _link(body: Tag) -> str | None:
    # Редактор сайта оставляет старые обёртки <a>. Проверяем конечную ссылку
    # текста и независимую ссылку на значке ГИС. Не выбираем первую на странице.
    icons, captions = set(), set()
    for a in body.select("a[href]"):
        if a.find("a") is not None or not _visible(a):
            continue
        image = a.find("img")
        href = str(a["href"])
        if image and _visible(image) and str(image.get("src", "")).endswith("/GIS%20mapa.png"):
            icons.add(href)
        elif _name(a.get_text(" ", strip=True)) == "мапа заузећа":
            captions.add(href)
    return next(iter(icons)) if len(icons) == 1 and icons == captions else None


def _schedule(body: str) -> tuple[str, Periods, bool, bool] | None:
    """Вернуть остаток текста, местные интервалы, признаки даты без часов и повтора."""
    if timed := _TIMED.search(body):
        try:
            day = _printed_date(timed["day"])
            start, end = (datetime.combine(day, time(int(timed[k])), tzinfo=_BELGRADE)
                          for k in ("start", "end"))
        except ValueError:
            return None
        if start >= end or any(t.utcoffset() != t.replace(fold=1).utcoffset()
                               for t in (start, end)):
            return None
        return body[:timed.start()], ((start, end),), False, False
    period = _DATE_RANGE.search(body)
    if not period or not (span := _listed_period(period["first"], period["last"])):
        return None
    first, last = span
    start = datetime.combine(first, time.min, tzinfo=_BELGRADE)
    finish = datetime.combine(last + timedelta(days=1), time.min, tzinfo=_BELGRADE)
    prefix = body[:period.start()]
    if not period["weekday"]:
        return prefix, ((start, finish),), True, False
    offset = (_WEEKDAYS[period["weekday"]] - first.weekday()) % 7
    offsets = range(offset, (last - first).days + 1, 7)
    if not 1 <= len(offsets) <= 300:
        return None
    return prefix, tuple((start + timedelta(days=n), start + timedelta(days=n + 1))
                         for n in offsets), True, True


def _streets(prefix: str) -> tuple[list[str], str | None] | None:
    if not _RESTRICTION.search(prefix) or _EXTRA_SCHEDULE.search(prefix):
        return None
    district = _DISTRICT.search(prefix)
    city = district[1] if district else None
    if city and city not in _MUNICIPALITIES:
        return None
    if district:
        prefix = prefix[:district.start()]
    prefix = prefix.removesuffix("у београду, ").rstrip(" ,")
    prefix = prefix.removesuffix(" (у делу надлежности секретаријата за саобраћај)")
    prefix = re.sub(r", по фазама(?: [\d. -]+)?\Z", "", prefix)
    prefix = re.sub(r" у зони кп \d+(?:/\d+)? ко [^,()]+\Z", "", prefix)
    prefix = re.sub(r" бр\. \d+ \(испред кп \d+(?:/\d+)? ко [^()]+\)\Z", "", prefix)
    # Направления внутри описания перекрёстка не являются дополнительными зонами.
    if ", на делу од " in prefix and "у булевару " in prefix:
        prefix = prefix.split(", на делу од ", 1)[0]
    road = _ROAD.search(prefix.strip())
    if road is None:
        return None
    if road["route"]:
        names = [road["route"] + "и пут"]
    elif road["avenue"]:
        names = ["булевар " + road["avenue"]]
    else:
        names = [s.strip().removeprefix("улица ") for s in re.split(", | и ", road["names"])]
    if not 1 <= len(names) <= 8 or len(names) != len(set(names)):
        return None
    return names, city


@dataclass(frozen=True)
class StreetScheme:
    url: str
    bounds: Bounds
    # Реальные узлы улиц служат ориентирами. Никаких точек в центре прямоугольника.
    markers: tuple[tuple[str, float, float], ...]
    periods: Periods
    date_only: bool
    recurring: bool

    def review(self) -> dict[str, Any]:
        return {
            "url": self.url, "street_references": [
                {"street": name, "lat": lat, "lon": lon} for name, lat, lon in self.markers
            ],
            "periods": [{"start": a.isoformat(), "end_exclusive": b.isoformat()}
                        for a, b in self.periods],
            "date_only": self.date_only,
        }


def _references(
    names: list[str], city: str | None, bounds: Bounds, streets: StreetIndex,
) -> tuple[tuple[str, float, float], ...]:
    (south, west), (north, east) = bounds
    matches = []
    for district, roads in streets.items():
        if city and district != city:
            continue
        markers: list[tuple[str, float, float]] = []
        for name in names:
            key = _cross_name(name, roads)
            if not key and name not in roads and name.endswith("ој"):
                key = local_street_name(name, district, streets)
            if not key or key not in roads:
                break
            nodes = {(lat, lon) for way in roads[key] for _, lat, lon in way[2]
                     if south <= lat <= north and west <= lon <= east}
            if len(nodes) < 2:
                break
            label = roads[key][0][1]
            lat, lon = min(nodes, key=lambda p: (
                (2 * p[0] - south - north) ** 2 + (2 * p[1] - west - east) ** 2 * 0.5, p,
            ))
            markers.append((label, lat, lon))
        if len(markers) == len(names):
            matches.append(tuple(markers))
    return matches[0] if len(matches) == 1 else ()


def street_scheme(
    document: EvidenceDocument, html: str | None, streets: StreetIndex,
) -> StreetScheme | None:
    if (document.source_id != SOURCE_ID or not match_bgsaobracaj_notice(document.url)
            or not html or len(html.encode()) > MAX_HTML_BYTES
            or len(document.body.encode()) > _MAX_NOTICE_BYTES
            or transport_notice_suspended(document.body)):
        return None
    normalized = _name(document.body).removesuffix(" мапа заузећа")
    schedule = _schedule(normalized)
    if schedule is None or not (scope := _streets(schedule[0])):
        return None
    try:
        title, body, _, element = notice_content(html, document.url)
    except (ValueError, RecursionError):
        return None
    if title != document.title or body != document.body or not (url := _link(element)):
        return None
    bounds = scheme_bounds(url)
    if not bounds or not (markers := _references(*scope, bounds, streets)):
        return None
    return StreetScheme(url, bounds, markers, *schedule[1:])
