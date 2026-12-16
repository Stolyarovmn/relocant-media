"""Проверка открытых зон работ BG Prevoz при построении карты в Actions."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from bs4 import BeautifulSoup

from relocant_media.ai.models import EvidenceDocument
from relocant_media.collectors.bgprevoz_changes import (
    MAX_LIST_BYTES,
    _parse_period,
    transport_notice_suspended,
)
from relocant_media.collectors.page_snapshot import normalize_visible_text
from relocant_media.services.local_street_geometry import StreetIndex
from relocant_media.services.road_scope import (
    _scope_candidates,
    is_road_restriction,
    resolve_road_segments,
)
from relocant_media.services.secretariat_scheme import StreetScheme
from relocant_media.services.transport_map import SOURCE_ID
from relocant_media.services.transport_map_source import _url_id, _visible, transport_index_entries
from relocant_media.services.utility_geography import _name

INDEX_URL = "https://www.bgprevoz.rs/linije/aktuelne-izmene"
_PHASE = re.compile(r"\b(фаза|деоница)\s*(\d+[а-я]?)\b")
_NARROW = re.compile(
    r"\b(?:на делу|на потезу|у делу|на деоници|у зони|испред|код|раскрсниц\w*|бр\.|број|"
    r"по фазама|фазама|смеру|траке|коловозне траке|часова|сати)\s"
)
_PROJECT = re.compile(
    r"\b(изградњ|реконструкциј|санациј|одржавањ|асфалтирањ)\w*\s+"
    r"((?:(?:дистрибутивне|секундарне|примарне|магистралне)\s+)?"
    r"(?:топловодне|водоводне|канализационе|гасоводне|електроенергетске) мреже"
    r"|коловоза|водовода|канализације|топловода|моста|трамвајских шина)\b"
)
_CLOSURE = re.compile(r"\b(?:обустављен\w* саобраћај\w*|обустав[ае] саобраћаја)\b")


@dataclass(frozen=True)
class TransportWork:
    notice: EvidenceDocument
    geometry: dict[str, Any]
    start: date
    end: date


def _table(html: str) -> dict[int, list[tuple[str, str]]]:
    result: dict[int, list[tuple[str, str]]] = {}
    for row in BeautifulSoup(html, "html.parser").select("tr"):
        cells = row.find_all("td", recursive=False)
        # Сайт прячет тип и период только на узких экранах. Сохраняем
        # все проверки видимости строки и любых других причин скрытия.
        for cell in cells[1:3]:
            classes = cell.get_attribute_list("class")
            if "hidden" in classes and "md:table-cell" in classes:
                classes.remove("hidden")
        if len(cells) != 4 or not all(_visible(c) for c in cells):
            continue
        title, kind, period = (" ".join(c.stripped_strings) for c in cells[:3])
        links = cells[-1].select("a[href]")
        if kind != "Радови" or len(links) != 1 or not _visible(links[0]):
            continue
        href = str(links[0]["href"])
        if href.startswith("/linije/"):
            href = "https://www.bgprevoz.rs" + href
        if key := _url_id(href):
            result.setdefault(key, []).append((title, period))
    return result


def _day(value: object) -> date:
    if not isinstance(value, str):
        raise ValueError("missing BG Prevoz display date")
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").date()


def current_works(html: str) -> dict[str, TransportWork]:
    """Один снимок сводки. Проверяем видимые строки и данные карты по одному ID."""
    if not html or len(html.encode()) > MAX_LIST_BYTES:
        return {}
    entries = transport_index_entries(html)
    if not entries:
        return {}
    rows = _table(html)
    works = {}
    for key, (source, geometry) in entries.items():
        if len(rows.get(key, ())) != 1 or source.get("deleted_at") is not None:
            continue
        title, period = rows[key][0]
        raw = source.get("tekst")
        if (not title or title != source.get("naslov_izmene") or not isinstance(raw, str)
                or len(raw.encode()) > 100_000):
            continue
        try:
            start, end = _parse_period(period)
            begin = _day(source.get("pocetak_izmene_display") or source["pocetak_izmene"])
            finish = _day(source.get("kraj_izmene_display") or source["kraj_izmene"])
            if (start.date(), end.date()) != (begin, finish):
                continue
            text = normalize_visible_text(raw)
        except (KeyError, ValueError, RecursionError):
            continue
        url = f"{INDEX_URL}/{key}"
        notice = EvidenceDocument(
            source_id=SOURCE_ID, title=title, url=url,
            body=f"Период измене: {start:%d.%m.%Y}–{end:%d.%m.%Y}.\n{text}",
        )
        if not transport_notice_suspended(notice.body) and is_road_restriction(notice):
            works[url] = TransportWork(notice, geometry, start.date(), end.date())
    return works


def _same_project(primary: str, work: TransportWork, first: date, last: date) -> bool:
    """Продление на транспорте никогда не продлевает срок самого перекрытия."""
    if not work.start <= first <= last <= work.end:
        return False
    secondary = _name(work.notice.body)
    phases = set(_PHASE.findall(primary))
    if len(phases) > 1 or phases != set(_PHASE.findall(_name(work.notice.title) + " " + secondary)):
        return False
    projects = set(_PROJECT.findall(primary))
    if len(projects) != 1 or projects != set(_PROJECT.findall(secondary)):
        return False
    if (first, last) == (work.start, work.end):
        return True
    return (not phases and f"радови се продужавају до {work.end:%d.%m.%Y}." in secondary
            and any("мреже" in subject for _, subject in projects))


def _near(a: list[str], b: list[str]) -> bool:
    # Разные стороны перекрёстка могут отстоять от оси дороги на несколько метров.
    return math.hypot((float(a[0]) - float(b[0])) * 111_200,
                      (float(a[1]) - float(b[1])) * 79_000) <= 35


def matching_work(
    document: EvidenceDocument, scheme: StreetScheme,
    works: dict[str, TransportWork], streets: StreetIndex,
) -> TransportWork | None:
    """Только одна улица, один участок и один согласованный период работ."""
    if (len(scheme.markers) != 1 or not scheme.date_only or scheme.recurring
            or len(scheme.periods) != 1):
        return None
    primary = _name(document.body)
    if _NARROW.search(primary) or not _CLOSURE.search(primary):
        return None
    street = _name(scheme.markers[0][0])
    (south, west), (north, east) = scheme.bounds
    start, end = scheme.periods[0]
    first, last = start.date(), end.date() - timedelta(days=1)
    matches = []
    for work in works.values():
        if not _same_project(primary, work, first, last):
            continue
        notice = work.notice
        candidates = _scope_candidates(notice)
        if (len(candidates) != 1 or candidates[0][0]["street"] != street
                or not re.search(r"\b(?:деоница|улица) (?:ће бити |биће |бити |је )?"
                                 r"затворена за саобраћај\b", _name(notice.body))):
            continue
        path = work.geometry["line"]
        if not all(south <= float(y) <= north and west <= float(x) <= east for y, x in path):
            continue
        # Проверяем оба явно названных перекрёстка по топологии улиц. На карту
        # попадает линия ведомства целиком, без замены её концов узлами графа.
        resolved = resolve_road_segments(notice, streets)
        if len(resolved) != 1:
            continue
        segment = resolved[0]["coordinates"]
        if any(_near(path[0], segment[i]) and _near(path[-1], segment[j])
               for i, j in ((0, -1), (-1, 0))):
            matches.append(work)
    return matches[0] if len(matches) == 1 else None
