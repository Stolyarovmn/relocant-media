"""Публичная карта из подтверждённых источников завершённого снимка редакции."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import create_engine, or_, select
from sqlalchemy.orm import Session

from relocant_media.ai.models import EvidenceDocument
from relocant_media.collectors.bgprevoz_changes import transport_notice_suspended
from relocant_media.collectors.bgsaobracaj_notices import SOURCE_ID as SECRETARIAT_SOURCE_ID
from relocant_media.collectors.bgsaobracaj_notices import match_bgsaobracaj_notice
from relocant_media.domain.map_links import MAP_ARCHIVE_AGE, map_event_id
from relocant_media.services.local_outage_geometry import (
    AreaIndex,
    AreaPolygon,
    load_area_index,
    within_outage_segment,
)
from relocant_media.services.local_street_geometry import (
    StreetIndex,
    load_street_index,
    local_block_edges,
    local_street_line,
    local_street_name,
)
from relocant_media.services.media_review_packet import _valid_snapshot
from relocant_media.services.road_scope import (
    WeeklyRoadSchedule,
    is_road_restriction,
    resolve_road_segments,
    resolve_secretariat_stretches,
    secretariat_weekly_schedule,
)
from relocant_media.services.secretariat_location import RoadSite, secretariat_site
from relocant_media.services.secretariat_scheme import StreetScheme, scheme_bounds, street_scheme
from relocant_media.services.transport_map import MAP_MODE, SOURCE_ID, matches_transport_notice
from relocant_media.services.transport_map_source import extract_transport_map
from relocant_media.services.transport_works import INDEX_URL, TransportWork, matching_work
from relocant_media.services.utility_geography import _name as geography_name
from relocant_media.services.utility_map import (
    BVK_NEWS_SOURCE,
    UTILITY_MAP_MODE,
    build_utility_point,
)
from relocant_media.services.utility_scope import (
    PowerScope,
    SettlementScope,
    extract_power_scopes,
    house_in_range,
    is_explicit_house,
    settlement_matches_context,
)
from relocant_media.services.water_outage_scope import (
    WaterScope,
    extract_water_outage_scopes,
    reported_water_places,
    water_outage_window,
)
from relocant_media.storage.media_models import RawItemMediaSnapshot
from relocant_media.storage.models import EditorialRun, Post, RawItem, Source, SourceRevision

_ZONE = ZoneInfo("Europe/Belgrade")
_CITY_SOURCE = "city_beograd_news"
_PUBLIC_HOSTS = {"beograd.rs", "www.beograd.rs", "bvk.rs", "www.bvk.rs",
                 "bgprevoz.rs", "www.bgprevoz.rs"}
_ROAD_PERIOD = re.compile(
    r"Период измене: (\d{2}\.\d{2}\.\d{4})[–-](\d{2}\.\d{2}\.\d{4})\.",
)
_TRANSPORT_TITLE = re.compile(
    r"Информација о (?:промени|измени) режима рада линиј[ае] [јj][аa]вног превоза\s+",
    re.I,
)
_TRANSPORT_WORK = re.compile(r"током извођења радова (?:у улици|на)\s+", re.I)
_TRANSPORT_STOP = re.compile(r"Информација о привременом измештању стајалишта\s+", re.I)
_TRANSPORT_ROUTE = re.compile(r"бр\.?\s*(\d{1,4}[A-ZА-Я]?)", re.I)
_TRANSPORT_WORK_LOCATIONS = (
    ("продужењу улице ", "Продление улицы"),
    ("реконструкцији друмског моста у насељу ", "Ремонт моста"),
    ("уређењу окретнице ", "Работы на разворотной площадке"),
)
_MAX_INCIDENTS = 1500
_MAX_FEED_BYTES = 4_000_000
_MAX_HOUSES = 1200
_MAX_AREAS = 650
Label = Annotated[str, Field(min_length=1, max_length=260)]
Latitude = Annotated[float, Field(ge=44.2, le=45.2, allow_inf_nan=False)]
Longitude = Annotated[float, Field(ge=19.8, le=21.1, allow_inf_nan=False)]
Coordinate = tuple[Latitude, Longitude]
Kind = Literal["water", "power", "road"]
EventId = Annotated[str, Field(pattern=r"^event_[a-f0-9]{20}$")]


class PublicModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Window(PublicModel):
    starts_at: datetime
    ends_at: datetime

    @model_validator(mode="after")
    def ordered(self) -> Window:
        if self.starts_at.tzinfo is None or self.ends_at.tzinfo is None:
            raise ValueError("map windows require a timezone")
        if self.ends_at <= self.starts_at:
            raise ValueError("map window end must follow start")
        return self


class Address(Window):
    municipality: Label
    street: Label
    number: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,4}[^\W\d_]?$")]


class Segment(PublicModel):
    municipality: Label
    street: Label
    start: Label
    end: Label


class PrintedRange(Window):
    municipality: Label
    street: Label
    number: Label


class Settlement(Window):
    municipality: Label
    name: Label
    parent: Label | None = None


class WaterDistrict(Window):
    municipality: Label
    boundary: Annotated[tuple[Label, ...], Field(max_length=8)] = ()
    whole_streets: Annotated[tuple[Label, ...], Field(max_length=120)] = ()
    segments: Annotated[tuple[Segment, ...], Field(max_length=120)] = ()
    neighborhoods: Annotated[tuple[Label, ...], Field(max_length=120)] = ()


class Pin(PublicModel):
    lat: Latitude
    lon: Longitude
    label: Label
    address: Address | None = None
    window: Window | None = None
    coordinate_source: Literal["rgz"] | None = None
    approximate: bool = False


Ring = Annotated[tuple[Coordinate, ...], Field(min_length=4, max_length=1000)]


class Area(Window):
    scope: Literal["building", "settlement"]
    rings: Annotated[tuple[Ring, ...], Field(min_length=1, max_length=16)]
    label: Label
    address: Address | None = None

    @field_validator("rings")
    @classmethod
    def closed(cls, rings: tuple[Ring, ...]) -> tuple[Ring, ...]:
        if any(ring[0] != ring[-1] or len(set(ring)) < 3 for ring in rings):
            raise ValueError("map polygon rings must be closed")
        return rings

    @model_validator(mode="after")
    def tied_to_address(self) -> Area:
        if (self.scope == "building") != (self.address is not None):
            raise ValueError("only building polygons require an address")
        if self.address is not None and (
            self.starts_at != self.address.starts_at or self.ends_at != self.address.ends_at
        ):
            raise ValueError("building and address windows must agree")
        return self


RoadLineScope = Literal["sidewalk", "traffic_change"]


class Line(PublicModel):
    coordinates: Annotated[tuple[Coordinate, ...], Field(min_length=2, max_length=1000)]
    label: Label
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    boundary: bool = False
    scope: RoadLineScope | None = None

    @model_validator(mode="after")
    def ordered_if_timed(self) -> Line:
        if self.starts_at is not None and self.ends_at is not None:
            Window(starts_at=self.starts_at, ends_at=self.ends_at)
        elif self.starts_at is not None or self.ends_at is not None:
            raise ValueError("map line requires both ends of its window")
        return self


class SchemeView(PublicModel):
    url: str
    bounds: tuple[Coordinate, Coordinate]

    @model_validator(mode="after")
    def validate_view(self) -> SchemeView:
        expected = scheme_bounds(self.url)
        # При обратном преобразовании Web Mercator последние биты широты
        # могут отличаться между платформами. Сохраняем исходные координаты.
        if expected is None or any(
            abs(value - projected) > 4 * math.ulp(projected)
            for point, reference in zip(self.bounds, expected, strict=True)
            for value, projected in zip(point, reference, strict=True)
        ):
            raise ValueError("Некорректная ссылка или область схемы секретариата")
        return self


class Incident(PublicModel):
    id: EventId
    kind: Kind
    title: Label
    display_title: Label | None = None
    source_url: str
    source_map_url: str | None = None
    scheme_view: SchemeView | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    starts_on: date | None = None
    ends_on: date | None = None
    published_at: datetime | None = None
    archived: bool = False
    repair_site: Literal[True] | None = None
    road_schedule: Literal["weekly_day", "weekly_hours", "listed_days"] | None = None
    points: Annotated[tuple[Pin, ...], Field(max_length=_MAX_HOUSES)] = ()
    lines: Annotated[tuple[Line, ...], Field(max_length=16)] = ()
    areas: Annotated[tuple[Area, ...], Field(max_length=_MAX_AREAS)] = ()
    addresses: Annotated[tuple[Address, ...], Field(max_length=_MAX_HOUSES)] = ()
    ranges: Annotated[tuple[PrintedRange, ...], Field(max_length=_MAX_HOUSES)] = ()
    settlements: Annotated[tuple[Settlement, ...], Field(max_length=120)] = ()
    water_districts: Annotated[tuple[WaterDistrict, ...], Field(max_length=120)] = ()
    reported_scope: Label | None = None
    segments: Annotated[tuple[Segment, ...], Field(max_length=3)] = ()
    windows: Annotated[tuple[Window, ...], Field(max_length=300)] = ()

    @field_validator("source_url", "source_map_url")
    @classmethod
    def official_url(cls, value: str | None) -> str | None:
        if value is None:
            return value
        parts = urlsplit(value)
        if (parts.scheme != "https"
                or (parts.netloc not in _PUBLIC_HOSTS and not match_bgsaobracaj_notice(value))
                or len(value) > 750 or parts.query or parts.fragment
                or any(ord(character) <= 32 for character in value)):
            raise ValueError("map must link to an official source")
        return value

    @model_validator(mode="after")
    def bound_to_source(self) -> Incident:
        if self.id != map_event_id(self.source_url):
            raise ValueError("map id does not match source")
        if self.scheme_view:
            (s, w), (n, e) = self.scheme_view.bounds
            if (self.kind != "road" or not match_bgsaobracaj_notice(self.source_url)
                    or self.source_map_url or self.areas or self.lines or self.addresses
                    or self.segments or not self.points or not self.windows
                    or any(not p.approximate or p.address
                           or not (s <= p.lat <= n and w <= p.lon <= e)
                           for p in self.points)):
                raise ValueError("На схеме допустимы только ориентиры на указанных улицах")
        if self.starts_at is not None and self.ends_at is not None:
            Window(starts_at=self.starts_at, ends_at=self.ends_at)
        if self.published_at is not None and self.published_at.tzinfo is None:
            raise ValueError("map publication date requires a timezone")
        if self.kind != "road" and any(line.scope is not None for line in self.lines):
            raise ValueError("road line scopes belong to the road layer")
        if self.road_schedule and (
            self.kind != "road" or not self.windows or len(self.lines) > 1
            or any(line.starts_at is not None for line in self.lines)
        ):
            raise ValueError("road schedule requires shared windows for one location")
        if self.repair_site and (self.kind != "water" or self.ends_at is None
                                 or self.ends_at.tzinfo is None or self.starts_at is not None
                                 or not self.points or any(point.address for point in self.points)
                                 or self.areas or self.lines or self.addresses or self.windows):
            raise ValueError("water repair sites require isolated points and an explicit deadline")
        return self


class MapFeed(PublicModel):
    version: Literal[1] = 1
    generated_at: datetime | None = None
    incidents: Annotated[tuple[Incident, ...], Field(max_length=_MAX_INCIDENTS)] = ()
    water_aliases: dict[EventId, EventId] = Field(default_factory=dict, max_length=_MAX_INCIDENTS)

    @model_validator(mode="after")
    def validate_water_aliases(self) -> MapFeed:
        waters = {event.id for event in self.incidents if event.kind == "water"}
        for alias, target in self.water_aliases.items():
            if alias == target or alias not in waters or target not in waters:
                raise ValueError("water alias must point to a distinct water announcement")
            if target in self.water_aliases:
                raise ValueError("water alias chains are not supported")
        return self


def read_map_feed(content: bytes) -> MapFeed:
    if len(content) > _MAX_FEED_BYTES:
        raise ValueError("map feed too large")
    return MapFeed.model_validate_json(content)


def encode_map_feed(feed: MapFeed) -> bytes:
    content = feed.model_dump_json(
        exclude_none=True, exclude=None if feed.water_aliases else {"water_aliases"},
    ).encode()
    if len(content) > _MAX_FEED_BYTES:
        raise ValueError("map feed too large")
    return content


def write_map_feed(path: Path, feed: MapFeed) -> None:
    content = encode_map_feed(feed)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(content)
    temporary.replace(path)


def _coords(latitude: object, longitude: object) -> Coordinate | None:
    if any(type(value) not in {str, int, float} for value in (latitude, longitude)):
        return None
    try:
        lat, lon = float(str(latitude)), float(str(longitude))
    except ValueError:
        return None
    return (lat, lon) if 44.2 <= lat <= 45.2 and 19.8 <= lon <= 21.1 else None


def _line(values: list[list[str]], label: str, window: Window | None = None, *,
          boundary: bool = False, scope: RoadLineScope | None = None) -> Line | None:
    coords = [_coords(*value) if isinstance(value, list) and len(value) == 2 else None
              for value in values]
    if None in coords or len(set(coords)) < 2:
        return None
    return Line(coordinates=tuple(pair for pair in coords if pair is not None), label=label,
                starts_at=window.starts_at if window else None,
                ends_at=window.ends_at if window else None, boundary=boundary, scope=scope)


def _incident(
    document: EvidenceDocument, kind: Kind, title: str, windows: tuple[Window, ...], *,
    display_title: str | None = None, **extra: Any,
) -> Incident:
    return Incident(
        id=map_event_id(document.url), kind=kind, source_url=document.url,
        title=" ".join(title.split())[:260], published_at=document.published_at,
        display_title=(" ".join(display_title.split())[:260]
                       if display_title and display_title != title else None),
        starts_at=min((w.starts_at for w in windows), default=None),
        ends_at=max((w.ends_at for w in windows), default=None), windows=windows, **extra,
    )


def _key(address: Address | dict[str, str]) -> tuple[str, ...]:
    values = address.model_dump() if isinstance(address, Address) else address
    return tuple(geography_name(values[field]) for field in ("municipality", "street", "number"))


def _area(
    polygon: AreaPolygon, window: Window, label: str, address: Address | None = None,
) -> Area:
    return Area(rings=polygon.rings, scope="building" if address else "settlement", label=label,
                address=address, starts_at=window.starts_at, ends_at=window.ends_at)


def _settlement(
    scope: SettlementScope, window: Window, index: AreaIndex | None,
) -> tuple[Settlement, list[Area]]:
    entry = Settlement(municipality=scope.municipality, name=scope.name, parent=scope.parent,
                       starts_at=window.starts_at, ends_at=window.ends_at)
    polygons = index.settlement(scope.name, scope.municipality) if index is not None else ()
    return entry, [_area(polygon, window, scope.name) for polygon in polygons]


def _covered_by_settlement(
    address: Address, position: Coordinate | None, settlements: list[Settlement],
    index: AreaIndex | None,
) -> bool:
    municipality = address.municipality.split(",", 1)[0]
    for place in settlements:
        if (address.starts_at != place.starts_at or address.ends_at != place.ends_at
                or geography_name(municipality) != geography_name(place.municipality)):
            continue
        scope = SettlementScope(place.municipality, place.name, place.parent)
        if settlement_matches_context(scope, address.municipality):
            return True
        if (index is not None and position is not None
                and index.settlement_contains(place.name, place.municipality, position)):
            return True
    return False


def _power(
    document: EvidenceDocument, schedule: list[PowerScope], point: dict[str, Any] | None,
    title: str | None, index: AreaIndex | None,
) -> Incident:
    windows = tuple(Window(starts_at=start, ends_at=end) for start, end in sorted({
        (scope.starts_at, scope.ends_at) for scope in schedule
    }))
    geocoded = {
        _key(entry["address"]): _coords(entry["latitude"], entry["longitude"])
        for entry in (point["geography"]["points"] if point is not None else ())
    }
    addresses: dict[tuple[str, ...], Address] = {}
    ranges: set[PrintedRange] = set()
    settlements: list[Settlement] = []
    areas: list[Area] = []
    for scope in schedule:
        window = Window(starts_at=scope.starts_at, ends_at=scope.ends_at)
        if scope.settlement is not None:
            entry, polygons = _settlement(scope.settlement, window, index)
            if entry not in settlements:
                settlements.append(entry)
                areas.extend(polygons)
        for value in scope.addresses:
            number = value["number"]
            street, municipality = value["street"], value["municipality"]
            numbers: tuple[str, ...]
            if is_explicit_house(number):
                numbers = (number,)
            else:
                ranges.add(PrintedRange(
                    starts_at=scope.starts_at, ends_at=scope.ends_at,
                    municipality=municipality, street=street, number=number,
                ))
                locations = index.street(street, municipality) if index else ()
                numbers = tuple(item.number for item in locations
                                if house_in_range(item.number, number))
            for number in numbers:
                address = Address(
                    starts_at=scope.starts_at, ends_at=scope.ends_at,
                    municipality=municipality, street=street, number=number,
                )
                key = (*_key(address), scope.starts_at.isoformat(), scope.ends_at.isoformat())
                addresses.setdefault(key, address)
    pins: list[Pin] = []
    houses: list[Address] = []
    for address in addresses.values():
        if len(houses) >= _MAX_HOUSES:
            break
        label = f"{address.street}, {address.number}"
        location = (index.address(address.street, address.number, address.municipality)
                    if index is not None else None)
        position = location.point if location is not None else geocoded.get(_key(address))
        if _covered_by_settlement(address, position, settlements, index):
            continue
        houses.append(address)
        if location is not None and location.buildings and len(areas) < _MAX_AREAS:
            areas.extend(_area(polygon, address, label, address) for polygon in location.buildings)
        elif position is not None:
            pins.append(Pin(lat=position[0], lon=position[1], label=label, address=address,
                            coordinate_source="rgz" if location and location.osm_url is None
                            else None))
    return _incident(
        document, "power", title or "Плановые отключения света", windows,
        addresses=tuple(houses), points=tuple(pins), areas=tuple(areas[:_MAX_AREAS]),
        ranges=tuple(sorted(ranges, key=lambda item: (item.starts_at, item.municipality,
                                                      item.street, item.number))),
        settlements=tuple(settlements[:120]),
    )


def _water(
    document: EvidenceDocument, point: dict[str, Any] | None, title: str | None,
    streets: StreetIndex, index: AreaIndex | None, scopes: tuple[WaterScope, ...],
) -> Incident:
    period = water_outage_window(document)
    periods = {(scope.starts_at, scope.ends_at) for scope in scopes}
    if period is not None:
        periods.add(period)
    windows = tuple(Window(starts_at=start, ends_at=end) for start, end in sorted(periods))
    geography = {Segment.model_validate(value["segment"]): value
                 for value in (point["geography"]["lines"] if point else ())}
    segment_windows: dict[tuple[Segment, Window | None], None] = {}
    endpoints: dict[Segment, tuple[str, Coordinate] | None] = {}
    addresses: dict[Address, Coordinate | None] = {}
    areas: list[Area] = []
    pins: list[Pin] = []
    settlements: list[Settlement] = []
    lines: list[Line] = []
    ranges: list[PrintedRange] = []
    districts: list[WaterDistrict] = []
    for scope in scopes:
        window = Window(starts_at=scope.starts_at, ends_at=scope.ends_at)
        municipality = scope.municipality
        boundary = tuple(local_street_name(name, municipality, streets) for name in scope.boundary)
        whole = tuple(local_street_name(name, municipality, streets)
                      for name in scope.whole_streets)
        district_segments = []
        for edge in local_block_edges(boundary, municipality, streets):
            if (line := _line(edge["coordinates"], edge["street"], window, boundary=True)):
                lines.append(line)
        for street in whole:
            if index is not None:
                for house_location in index.street(street, municipality):
                    addresses[Address(**window.model_dump(), municipality=municipality,
                                      street=street, number=house_location.number)] = None
        for span in scope.ranges:
            street = local_street_name(span.street, municipality, streets)
            ranges.append(PrintedRange(**window.model_dump(), municipality=municipality,
                                       street=street, number=f"{span.first}–{span.last}"))
            if index is not None:
                for house_location in index.street(street, municipality):
                    number = re.match(r"[0-9]+", house_location.number)
                    if number is not None and span.first <= int(number[0]) <= span.last:
                        addresses[Address(**window.model_dump(), municipality=municipality,
                                          street=street, number=house_location.number)] = None
        for place in scope.settlements:
            place_entry, polygons = _settlement(place, window, index)
            if place_entry not in settlements:
                settlements.append(place_entry)
                areas.extend(polygons)
        for segment_entry in scope.segments:
            segment = Segment.model_validate({
                **segment_entry,
                "street": local_street_name(segment_entry["street"], municipality, streets),
            })
            district_segments.append(segment)
        for mixed in scope.mixed_segments:
            street = local_street_name(mixed.street, municipality, streets)
            segment = Segment.model_validate({**mixed.labels(municipality), "street": street})
            location = index.address(street, mixed.number, municipality) if index else None
            endpoints[segment] = (mixed.house_side, location.point) if location else None
            district_segments.append(segment)
        for segment in district_segments:
            segment_windows[(segment, window)] = None
        districts.append(WaterDistrict(**window.model_dump(), municipality=municipality,
            boundary=boundary, whole_streets=whole,
            segments=tuple(dict.fromkeys(district_segments))[:120],
            neighborhoods=scope.neighborhoods[:120]))
        if index is not None:
            for name in scope.neighborhoods:
                if reference := index.settlement_reference(name, municipality):
                    pins.append(Pin(lat=reference[0], lon=reference[1], label=name,
                                    approximate=True, window=window))
        for address_entry in scope.addresses:
            address = Address(
                starts_at=window.starts_at, ends_at=window.ends_at,
                municipality=address_entry["municipality"], street=address_entry["street"],
                number=address_entry["number"],
            )
            addresses[address] = None
    if not segment_windows and point is not None:
        fallback_window = Window(starts_at=period[0], ends_at=period[1]) if period else None
        segment_windows.update({(Segment.model_validate(entry), fallback_window): None
                                for entry in point["segments"]})
    segments = tuple(dict.fromkeys(segment for segment, _ in segment_windows))[:3]
    segment_lines = 0
    for segment, line_window in segment_windows:
        house = endpoints.get(segment)
        if segment in endpoints:
            found = local_street_line(segment.model_dump(), streets, house=house) if house else None
        else:
            found = geography.get(segment) or local_street_line(segment.model_dump(), streets)
        if found is not None and segment_lines < 3 and (
            line := _line(found["coordinates"], segment.street, line_window)
        ) is not None:
            lines.append(line)
            segment_lines += 1
            if index is not None and line_window is not None:
                for street_location in index.street(segment.street, segment.municipality):
                    if not within_outage_segment(street_location.point, line.coordinates):
                        continue
                    address = Address(**line_window.model_dump(),
                                      municipality=segment.municipality, street=segment.street,
                                      number=street_location.number)
                    addresses.setdefault(address, street_location.point)
        elif house is not None and line_window is not None:
            side, reference = house
            house_label = segment.start if side == "start" else segment.end
            pins.append(Pin(lat=reference[0], lon=reference[1],
                            label=f"{segment.street}, {house_label.split()[-1]} · граница участка",
                            approximate=True, window=line_window))
    houses: list[Address] = []
    for address, segment_position in sorted(addresses.items(), key=lambda item: _key(item[0])):
        if len(houses) >= _MAX_HOUSES:
            break
        location = (index.address(address.street, address.number, address.municipality)
                    if index is not None else None)
        position = location.point if location is not None else segment_position
        if _covered_by_settlement(address, position, settlements, index):
            continue
        houses.append(address)
        label = f"{address.street}, {address.number}"
        if location is not None and location.buildings:
            areas.extend(_area(polygon, address, label, address) for polygon in location.buildings)
        elif segment_position is None and position is not None:
            pins.append(Pin(lat=position[0], lon=position[1], label=label, address=address,
                            coordinate_source="rgz" if location and location.osm_url is None
                            else None))
    reported = reported_water_places(document)
    reported_scope = None
    if reported is not None:
        municipality, names, street_text = reported
        reported_scope = f"{municipality}: {', '.join(names)}; улицы: {street_text}"[:260]
        if index is not None:
            for name in names:
                if position := index.settlement_reference(name, municipality):
                    pins.append(Pin(lat=position[0], lon=position[1], label=name, approximate=True))
    fallback_title = (f"Отключение воды · {reported[0]}" if reported else
                      f"Отключение воды · {segments[0].street}" if segments else document.title)
    places = tuple(dict.fromkeys(scope.municipality for scope in scopes))
    broader_scope = any(
        scope.boundary or scope.whole_streets or scope.addresses or scope.ranges
        or scope.settlements or scope.neighborhoods
        for scope in scopes
    )
    display_title = None
    if not title and not reported and places and (
        len(segments) != 1 or len(places) > 1 or broader_scope
    ):
        display_title = (f"Отключение воды · {', '.join(places)}"
                         if len(places) <= 2 else "Отключение воды в нескольких районах")
    return _incident(
        document, "water", title or fallback_title, windows, segments=segments,
        display_title=display_title,
        lines=tuple(lines[:16]), source_map_url=point["official_map_url"] if point else None,
        addresses=tuple(houses), points=tuple(pins[:_MAX_HOUSES]), areas=tuple(areas[:_MAX_AREAS]),
        ranges=tuple(ranges[:_MAX_HOUSES]), water_districts=tuple(districts[:120]),
        settlements=tuple(settlements[:120]), reported_scope=reported_scope,
    )


def _water_repair(
    document: EvidenceDocument, title: str | None, repairs: dict[str, Any],
) -> Incident:
    return Incident(
        id=map_event_id(document.url), kind="water", source_url=document.url,
        title=" ".join((title or "Аварийные работы на водопроводе").split())[:260],
        published_at=document.published_at, ends_at=datetime.fromisoformat(repairs["ends_at"]),
        points=tuple(Pin.model_validate(point) for point in repairs["points"]), repair_site=True,
    )


def _transport_card_title(original: str) -> str:
    text = " ".join(original.split())
    if (stop := _TRANSPORT_STOP.match(text)) is not None:
        return f"Перенос остановки · {text[stop.end():]}"
    heading = _TRANSPORT_TITLE.match(text)
    if heading is None:
        return original
    subject = text[heading.end():]
    if (route := _TRANSPORT_ROUTE.fullmatch(subject)) is not None:
        return f"Изменения на маршруте №{route[1]}"
    if (work := _TRANSPORT_WORK.match(subject)) is None:
        return original
    place = subject[work.end():]
    for prefix, label in _TRANSPORT_WORK_LOCATIONS:
        if place.casefold().startswith(prefix):
            return f"{label} · {place[len(prefix):]}"
    return f"Дорожные работы · {place}" if place[:1].isupper() else original


def _road(
    document: EvidenceDocument, notice: EvidenceDocument, geometry: dict[str, Any] | None,
    title: str | None, streets: StreetIndex,
) -> Incident | None:
    if (not is_road_restriction(notice) or not notice.body
            or (period := _ROAD_PERIOD.fullmatch(notice.body.splitlines()[0])) is None):
        return None
    try:
        start, end = (datetime.strptime(value, "%d.%m.%Y").date() for value in period.groups())
    except ValueError:
        return None
    if end < start:
        return None
    window = Window(starts_at=datetime.combine(start, time.min, tzinfo=_ZONE),
                    ends_at=datetime.combine(end + timedelta(days=1), time.min, tzinfo=_ZONE))
    lines = _road_lines(geometry)
    segments = []
    if not lines:
        for resolved in resolve_road_segments(notice, streets):
            segment = Segment.model_validate(resolved["segment"])
            line = _line(resolved["coordinates"], segment.street)
            if line is not None:
                lines.append(line)
                segments.append(segment)
    return _incident(
        document, "road", title or notice.title, (window,), starts_on=start, ends_on=end,
        display_title=_transport_card_title(notice.title) if title is None else None,
        source_map_url=notice.url, lines=tuple(lines[:3]), segments=tuple(segments[:3]),
    )


def _road_lines(geometry: dict[str, Any] | None) -> list[Line]:
    raw_line = geometry.get("line") if geometry is not None else None
    line = (_line(raw_line, "Участок работ по схеме BG Prevoz")
            if isinstance(raw_line, list) else None)
    return [line] if line is not None else []


def _weekly_secretariat_road(
    document: EvidenceDocument, title: str | None, streets: StreetIndex,
    schedule: WeeklyRoadSchedule,
) -> Incident:
    windows = []
    for day in schedule.days:
        if schedule.hours is None:
            start = datetime.combine(day, time.min, tzinfo=_ZONE)
            end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=_ZONE)
        else:
            start = datetime.combine(day, schedule.hours[0], tzinfo=_ZONE)
            end = datetime.combine(day, schedule.hours[1], tzinfo=_ZONE)
        windows.append(Window(starts_at=start, ends_at=end))

    street = schedule.street.title()
    scope = None
    line = None
    if schedule.crossings:
        first, last = schedule.crossings
        scope = f"{street}: {first.title()} — {last.title()}"
        if stretches := resolve_secretariat_stretches(document, streets):
            _, _, geometry = stretches[0]
            segment = Segment.model_validate(geometry["segment"])
            street = segment.street
            line = _line(geometry["coordinates"], f"{street}: {segment.start} — {segment.end}")
            if line is not None:
                scope = None
    elif schedule.parcel and schedule.cadastre:
        scope = f"{street}, перед участком №{schedule.parcel} · {schedule.cadastre.title()}"

    return _incident(
        document, "road", title or f"Дорожные работы · {street}", tuple(windows),
        source_map_url=document.url, lines=(line,) if line else (), reported_scope=scope,
        road_schedule="weekly_hours" if schedule.hours else "weekly_day",
    )


def _road_site(document: EvidenceDocument, title: str | None, site: RoadSite) -> Incident | None:
    windows = tuple(Window(
        starts_at=datetime.combine(first, time.min, tzinfo=_ZONE),
        ends_at=datetime.combine(last + timedelta(days=1), time.min, tzinfo=_ZONE),
    ) for first, last in site.periods)
    geometry = site.geometry
    points: tuple[Pin, ...] = ()
    lines: tuple[Line, ...] = ()
    if "segment" in geometry:
        line = _line(geometry["coordinates"], site.label)
        if line is None:
            return None
        lines = (line,)
    else:
        points = (Pin(lat=geometry["lat"], lon=geometry["lon"], label=site.label,
                      coordinate_source="rgz" if geometry.get("source_id") else None),)
    return _incident(
        document, "road", title or f"Ограничение движения · {site.label}", windows,
        source_map_url=document.url, points=points, lines=lines, reported_scope=site.label,
        road_schedule="listed_days" if site.dates_only else None,
        starts_on=None if site.dates_only else site.periods[0][0],
        ends_on=None if site.dates_only else site.periods[0][1],
    )


def _scheme_incident(
    document: EvidenceDocument, title: str | None, scheme: StreetScheme,
) -> Incident:
    windows = tuple(Window(starts_at=a, ends_at=b) for a, b in scheme.periods)
    label = ", ".join(name for name, _, _ in scheme.markers)
    interval = scheme.date_only and not scheme.recurring
    return _incident(
        document, "road", title or f"Ограничение движения · {label}", windows,
        scheme_view=SchemeView(url=scheme.url, bounds=scheme.bounds),
        points=tuple(Pin(lat=lat, lon=lon, label=name, approximate=True)
                     for name, lat, lon in scheme.markers),
        reported_scope=label[:260], road_schedule="weekly_day" if scheme.recurring else None,
        starts_on=windows[0].starts_at.date() if interval else None,
        ends_on=windows[-1].ends_at.date() - timedelta(days=1) if interval else None,
    )


def _secretariat_road(
    document: EvidenceDocument, title: str | None, streets: StreetIndex, areas: AreaIndex | None,
    html: str | None = None,
    works: dict[str, TransportWork] | None = None,
) -> Incident | None:
    if site := secretariat_site(document, streets, areas):
        return _road_site(document, title, site)
    if schedule := secretariat_weekly_schedule(document):
        return _weekly_secretariat_road(document, title, streets, schedule)
    lines = []
    windows = []
    street = ""
    dates: dict[str, date] = {}
    fallback = "Дорожные работы"
    for start, end, geometry in resolve_secretariat_stretches(document, streets):
        window = Window(starts_at=datetime.combine(start, time.min, tzinfo=_ZONE),
                        ends_at=datetime.combine(end + timedelta(days=1), time.min, tzinfo=_ZONE))
        segment = Segment.model_validate(geometry["segment"])
        street = segment.street
        scope: RoadLineScope | None = geometry.get("scope")
        label = f"{street}: {segment.start} — {segment.end}"
        if scope == "sidewalk":
            fallback = "Работы на тротуаре"
            label = f"Тротуар · {label}"
        elif scope == "traffic_change":
            fallback = "Изменение движения"
            label = f"Изменение движения · {label}"
        if scope is not None:
            dates = {"starts_on": start, "ends_on": end}
        line = _line(geometry["coordinates"], label, window, scope=scope)
        if line is None:
            return None
        lines.append(line)
        windows.append(window)
    if not lines:
        scheme = street_scheme(document, html, streets)
        if not scheme:
            return None
        fallback_incident = _scheme_incident(document, title, scheme)
        work = matching_work(document, scheme, works, streets) if works else None
        if work and (confirmed := _road_lines(work.geometry)):
            # Даты и адрес новости остаются у исходного ведомства. Прямоугольник
            # геопортала и ориентир нельзя показывать в качестве границ работ.
            return _incident(
                document, "road", fallback_incident.title, fallback_incident.windows,
                starts_on=fallback_incident.starts_on, ends_on=fallback_incident.ends_on,
                reported_scope=fallback_incident.reported_scope, lines=tuple(confirmed),
                source_map_url=work.notice.url,
            )
        return fallback_incident
    return _incident(document, "road", title or f"{fallback} · {street}", tuple(windows),
                     source_map_url=document.url, lines=tuple(lines),
                     starts_on=dates.get("starts_on"), ends_on=dates.get("ends_on"))


def _covered_water_scope(narrow: Incident, full: Incident) -> bool:
    narrow_districts, full_districts = set(narrow.water_districts), set(full.water_districts)
    if (not narrow_districts <= full_districts
            or narrow.archived != full.archived
            or narrow.reported_scope and narrow.reported_scope != full.reported_scope
            or narrow.source_map_url and narrow.source_map_url != full.source_map_url):
        return False
    fields = ("windows", "segments", "ranges", "addresses", "points", "lines", "areas",
              "settlements")
    if narrow_districts == full_districts:
        return all(set(getattr(narrow, field)) == set(getattr(full, field)) for field in fields)
    return all(set(getattr(narrow, field)) <= set(getattr(full, field)) for field in fields)


def _water_aliases(
    incidents: tuple[Incident, ...], published: frozenset[str] = frozenset(),
) -> dict[str, str]:
    waters = [event for event in incidents if event.kind == "water" and event.water_districts]
    waters.sort(key=lambda event: (-len(event.water_districts), not event.source_map_url,
                                   not event.reported_scope, event.id not in published,
                                   event.source_url))
    canonical: list[Incident] = []
    aliases = {}
    for event in waters:
        covered_by = [full.id for full in canonical if _covered_water_scope(event, full)]
        if len(covered_by) == 1:
            aliases[event.id] = covered_by[0]
        else:
            canonical.append(event)
    return aliases


def _source_html(session: Session, item: RawItem) -> tuple[str, Any]:
    snapshot = session.get(RawItemMediaSnapshot, item.id)
    if (snapshot is None or snapshot.source_page != item.url or snapshot.source_html is None
            or not _valid_snapshot(snapshot)):
        return "", None
    return snapshot.source_html, snapshot.manifest.get("utility_geography")


def _verified_transport_revision(
    session: Session, item: RawItem, observed_at: datetime,
) -> EvidenceDocument | None:
    revision = session.scalar(select(SourceRevision).where(
        SourceRevision.raw_item_id == item.id, SourceRevision.observed_at <= observed_at,
    ).order_by(SourceRevision.observed_at.desc(), SourceRevision.id.desc()).limit(1))
    if revision is None:
        return None
    evidence = revision.evidence
    encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    title, body = evidence.get("title"), evidence.get("body")
    if (hashlib.sha256(encoded.encode()).hexdigest() != revision.snapshot_sha256
            or evidence.get("source_id") != item.source_id
            or evidence.get("article_id") != item.external_id or evidence.get("url") != item.url
            or not isinstance(title, str) or not title.strip()
            or not isinstance(body, str) or not body.strip()):
        return None
    return EvidenceDocument.model_validate(item, from_attributes=True).model_copy(
        update={"title": title, "body": body},
    )


def _transport_suspended(session: Session, item: RawItem, observed_at: datetime) -> bool:
    """Скрыть приостановленные работы, сохранив неизменным опубликованный снимок."""
    if transport_notice_suspended(item.body):
        return True
    revised = _verified_transport_revision(session, item, observed_at)
    return revised is not None and transport_notice_suspended(revised.body)


def _published_road(
    session: Session, document: EvidenceDocument, run: EditorialRun, post: Post,
    streets: StreetIndex, observed_at: datetime,
) -> Incident | None:
    native = ((run.outcome.get("_package") or {}).get("presentation") or {}).get("native_map") or {}
    point = native.get("point") or {}
    if (point.get("mode") != MAP_MODE or point.get("source_url") != document.url
            or type(native.get("source_raw_item_id")) is not int):
        return None
    item = session.get(RawItem, native["source_raw_item_id"])
    reviewed = point.get("transport_geometry")
    if not isinstance(reviewed, dict):
        return None
    if item is not None and item.source_id == SOURCE_ID and item.url == point.get("notice_url"):
        notice = EvidenceDocument.model_validate(item, from_attributes=True)
        geometry = extract_transport_map(notice, _source_html(session, item)[0])
        if (geometry is not None and geometry == reviewed
                and not _transport_suspended(session, item, observed_at)
                and matches_transport_notice(document, notice)):
            incident = _road(document, notice, geometry, post.title, streets)
            if incident is not None:
                return incident
    # Дата публикации ограничивает жизнь сохранённой геометрии без проверенного окна.
    lines = _road_lines(reviewed)
    archived = _incident(document, "road", post.title, (), archived=True, lines=tuple(lines),
                         source_map_url=point["notice_url"])
    return archived.model_copy(update={"published_at": post.published_at or document.published_at})


def _available_works(
    session: Session, observed_at: datetime, works: dict[str, TransportWork] | None,
) -> dict[str, TransportWork]:
    if not works:
        return {}
    source = session.get(Source, SOURCE_ID)
    if (source is None or not source.enabled or source.ownership != "official"
            or source.city != "belgrade" or source.url != INDEX_URL):
        return {}
    # До сопоставления исключаем приостановки независимо от порядка загрузки новостей.
    blocked = {
        item.url for item in session.scalars(select(RawItem).where(
            RawItem.source_id == SOURCE_ID, RawItem.url.in_(works.keys()),
        )) if _transport_suspended(session, item, observed_at)
    }
    today = observed_at.astimezone(_ZONE).date()
    return {url: work for url, work in works.items()
            if url not in blocked and work.end >= today and _road_lines(work.geometry)}


def export_map(
    session: Session, *, observed_at: datetime, streets: StreetIndex | None = None,
    areas: AreaIndex | None = None,
    transport_works: dict[str, TransportWork] | None = None,
) -> MapFeed:
    if observed_at.tzinfo is None:
        raise ValueError("snapshot timestamp requires a timezone")
    published = (EditorialRun.delivery_status == "sent") & (Post.telegram_message_id.is_not(None))
    cutoff = observed_at - timedelta(days=21)
    archive_cutoff = observed_at.astimezone(UTC) - MAP_ARCHIVE_AGE
    works = _available_works(session, observed_at, transport_works)
    recent = Source.enabled.is_(True) & or_(
        RawItem.ingested_at >= cutoff, RawItem.source_id.in_((SOURCE_ID, SECRETARIAT_SOURCE_ID)),
    )
    rows = session.execute(
        select(RawItem, EditorialRun, Post)
        .join(Source, Source.id == RawItem.source_id)
        .outerjoin(EditorialRun, EditorialRun.raw_item_id == RawItem.id)
        .outerjoin(Post, Post.id == EditorialRun.post_id)
        .where(Source.city == "belgrade", Source.ownership == "official",
               or_(RawItem.source_id.in_((BVK_NEWS_SOURCE, SOURCE_ID, SECRETARIAT_SOURCE_ID)),
                   (RawItem.source_id == _CITY_SOURCE) &
                   or_(RawItem.url.contains("/vodovod-i-kanalizacija/"),
                       RawItem.url.contains("/elektricna-energija/"),
                       RawItem.url.contains("/beoinfo-vesti/") & (
                           RawItem.title.ilike("%bez vode%") | RawItem.title.contains("без воде")
                           | RawItem.title.ilike("%vodovodnoj mreži%")
                           | RawItem.title.contains("водоводној мрежи")
                       ), published)),
               or_(published, recent))
        .order_by(RawItem.ingested_at.desc(), RawItem.id.desc())
    )
    incidents: dict[str, Incident] = {}
    road_aliases: set[str] = set()
    published_water: set[str] = set()
    for item, run, post in rows:
        document = EvidenceDocument.model_validate(item, from_attributes=True)
        sent = run is not None and run.delivery_status == "sent" and post is not None
        title = post.title if sent and post is not None and post.telegram_message_id else None
        if item.source_id == SOURCE_ID:
            if item.url in works:
                # Свежие работы со сводки добавляются ниже одним проходом.
                continue
            if _transport_suspended(session, item, observed_at):
                continue
            geometry = extract_transport_map(document, _source_html(session, item)[0])
            incident = _road(document, document, geometry, None, streets or {})
        elif item.source_id == SECRETARIAT_SOURCE_ID:
            revised = _verified_transport_revision(session, item, observed_at)
            if revised is not None:
                document = revised
                title = None
            # У текстовой правки нет собственного снимка HTML со ссылкой на схему.
            html = _source_html(session, item)[0] if revised is None else None
            incident = (_secretariat_road(document, title, streets or {}, areas, html, works)
                        if not transport_notice_suspended(document.body) else None)
        else:
            html, geography = _source_html(session, item)
            point = build_utility_point(document, html, geography, areas=areas)
            schedule = extract_power_scopes(document)
            water_scopes = extract_water_outage_scopes(document)
            if schedule:
                incident = _power(document, schedule, point, title, areas)
            elif point is not None and (repairs := point.get("repair_sites")) is not None:
                incident = _water_repair(document, title, repairs)
            elif (water_scopes or (point and point["mode"] == UTILITY_MAP_MODE)
                  or reported_water_places(document) is not None):
                incident = _water(document, point, title, streets or {}, areas, water_scopes)
            elif title and run is not None and post is not None:
                incident = _published_road(session, document, run, post, streets or {}, observed_at)
            else:
                incident = None
        if incident is None:
            continue
        end = incident.ends_at
        if incident.archived and end is None:
            end = incident.published_at
            if end is None:
                continue
        if end is not None and end < archive_cutoff:
            continue
        if (incident.kind == "road" and not incident.archived and incident.source_map_url
                and item.source_id != SECRETARIAT_SOURCE_ID
                and incident.source_map_url != incident.source_url):
            road_aliases.add(incident.source_map_url)
        if incident.kind == "water" and title is not None:
            published_water.add(incident.id)
        incidents.setdefault(incident.id, incident)
        if len(incidents) >= _MAX_INCIDENTS:
            break
    # Срок действия сообщения о транспорте может быть шире срока перекрытия.
    # Обе исходные ссылки должны по-прежнему открываться по своим идентификаторам.
    for work in works.values():
        if len(incidents) >= _MAX_INCIDENTS:
            break
        road = _road(work.notice, work.notice, work.geometry, None, streets or {})
        if road and road.lines:
            incidents.setdefault(road.id, road)
    visible = tuple(
        value for value in incidents.values() if value.source_url not in road_aliases
    )
    # Keep both official source IDs so already sent buttons can still be resolved.
    return MapFeed(generated_at=observed_at.astimezone(UTC), incidents=visible,
                   water_aliases=_water_aliases(visible, frozenset(published_water)))


def export_map_snapshot(
    database: Path, output: Path, observed_at: str, *, street_index: Path | None = None,
    area_index: Path | None = None,
    transport_works: dict[str, TransportWork] | None = None,
) -> None:
    streets = load_street_index(street_index) if street_index is not None else None
    areas = load_area_index(area_index) if area_index is not None else None
    engine = create_engine(f"sqlite:///{database.resolve().as_uri()}?mode=ro&uri=true")
    try:
        with Session(engine) as session:
            feed = export_map(session, observed_at=datetime.fromisoformat(observed_at),
                              streets=streets, areas=areas, transport_works=transport_works)
        write_map_feed(output, feed)
    finally:
        engine.dispose()
