"""Structured evidence from the official Museum of Yugoslavia program calendar."""

from __future__ import annotations

import ipaddress
import re
from datetime import date
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup, Tag

from relocant_media.collectors.base import RawItem
from relocant_media.collectors.page_snapshot import normalize_visible_text
from relocant_media.sources.registry import SourceConfig

MAX_BYTES = 3_000_000
MAX_PROGRAMS = 30
MAX_ITEM_ERROR_MESSAGE = 200
_LIST_PATH = "/rs/kalendar"
_PROGRAM_LIST_PATH = "/rs/lista-programa"
_DETAIL_SLUG = re.compile(r"[a-z0-9\u0400-\u04ff][a-z0-9\u0400-\u04ff-]*")
_LOCATION_PATH = re.compile(r"^/rs/lokacija/[a-z0-9][a-z0-9-]*/?$")
_ROOM_QUERY = re.compile(r"building=[0-9]+&room=[0-9]+")
_CALENDAR_HEADING = "ИЗЛОЖБЕ И ПРОГРАМИ"
_PROGRAM_LIST_HEADING = "Актуелни програми"
_DAY = re.compile(
    r"^Дан:\s*(?P<start_day>\d{2})\.(?P<start_month>\d{2})-"
    r"(?P<end_day>\d{2})\.(?P<end_month>\d{2})\.(?P<year>20\d{2})\.$"
)
_TIME = re.compile(r"^Време:\s*(?P<hour>[01]\d|2[0-3]):(?P<minute>[0-5]\d)$")
_PROGRAM_PLACE = re.compile(r"^(?:Где|Gde)\s*[?:]\s*(.+)$", re.IGNORECASE)


def _item_error_message(error: BaseException) -> str:
    return " ".join(str(error).split())[:MAX_ITEM_ERROR_MESSAGE]


def _allowed_url(value: str, source: SourceConfig, *, detail: bool) -> str:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as error:
        raise ValueError("unapproved Museum of Yugoslavia URL") from error

    source_url = urlsplit(str(source.url))
    allowed_hosts = {source_url.hostname, *source.extraction.approved_hosts}
    if (
        parsed.scheme.lower() != "https"
        or parsed.hostname not in allowed_hosts
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("unapproved Museum of Yugoslavia URL")
    try:
        ipaddress.ip_address(parsed.hostname or "")
    except ValueError:
        pass
    else:
        raise ValueError("IP Museum of Yugoslavia host forbidden")
    if parsed.hostname in {"localhost", "metadata.google.internal"}:
        raise ValueError("private Museum of Yugoslavia host forbidden")

    path = parsed.path.rstrip("/") or "/"
    if detail:
        prefix, _, slug = path.rpartition("/")
        if (
            prefix != "/rs/program"
            or _DETAIL_SLUG.fullmatch(unquote(slug, errors="strict")) is None
        ):
            raise ValueError("unapproved Museum of Yugoslavia detail path")
    elif path not in {_LIST_PATH, _PROGRAM_LIST_PATH}:
        raise ValueError("unapproved Museum of Yugoslavia listing path")
    return urlunsplit(("https", parsed.netloc, parsed.path or "/", "", ""))


def _program_links(html: str, source: SourceConfig, *, program_list: bool = False) -> list[str]:
    if len(html.encode("utf-8")) > MAX_BYTES:
        raise ValueError("Museum of Yugoslavia listing response too large")
    soup = BeautifulSoup(html, "html.parser")
    if program_list:
        section = soup.select_one("main section.exhibitions:has(h1)")
        heading = section.find("h1") if section is not None else None
        if (
            section is None
            or not isinstance(heading, Tag)
            or heading.get_text(" ", strip=True) != _PROGRAM_LIST_HEADING
        ):
            raise ValueError("Museum of Yugoslavia current program section missing")
        nodes = section.find_all("a")
    else:
        if _CALENDAR_HEADING not in normalize_visible_text(html).splitlines():
            raise ValueError("Museum of Yugoslavia calendar heading missing")
        nodes = soup.find_all("a")

    links: list[str] = []
    seen: set[str] = set()
    for node in nodes:
        if not isinstance(node, Tag):
            continue
        href = node.get("href")
        if not isinstance(href, str) or not href.strip():
            continue
        candidate = urljoin(str(source.url), href.strip())
        try:
            candidate = _allowed_url(candidate, source, detail=True)
        except ValueError:
            continue
        if candidate in seen:
            continue
        seen.add(candidate)
        links.append(candidate)
        if len(links) > MAX_PROGRAMS:
            raise ValueError("unexpected Museum of Yugoslavia program count")
    return links


def _parse_day(value: str) -> tuple[date, date]:
    match = _DAY.fullmatch(value.strip())
    if match is None:
        raise ValueError("invalid Museum of Yugoslavia program day range")
    year = int(match.group("year"))
    try:
        start = date(
            year,
            int(match.group("start_month")),
            int(match.group("start_day")),
        )
        end = date(
            year,
            int(match.group("end_month")),
            int(match.group("end_day")),
        )
    except ValueError as error:
        raise ValueError("invalid Museum of Yugoslavia program day range") from error
    if end < start:
        raise ValueError("Museum of Yugoslavia program end precedes start")
    return start, end


def _program_location(title: Tag, day: Tag, source_url: str) -> str | None:
    """Площадка программы подтверждается метаданными или явным полем «Где?»."""
    locations: set[str] = set()
    program_places: set[str] = set()
    for node in title.find_all_next():
        if node is day:
            break
        if not isinstance(node, Tag):
            continue
        if node.name == "p":
            text = " ".join(node.get_text(" ", strip=True).split())
            if match := _PROGRAM_PLACE.fullmatch(text):
                place = match[1].removesuffix(".").strip()
                if place:
                    program_places.add(place)
            continue
        if node.name != "a" or node.find_parent("p"):
            continue
        href = node.get("href")
        if not isinstance(href, str):
            continue
        try:
            parsed = urlsplit(urljoin(source_url, href))
            valid = (
                parsed.scheme == "https"
                and parsed.hostname == urlsplit(source_url).hostname
                and parsed.username is None and parsed.password is None
                and parsed.port in {None, 443}
                and (
                    (not parsed.query and not parsed.fragment
                     and _LOCATION_PATH.fullmatch(parsed.path) is not None)
                    or (
                        parsed.path == "/rs/posetite-nas/"
                        and _ROOM_QUERY.fullmatch(parsed.query) is not None
                        and (not parsed.fragment or (
                            parsed.fragment == "map"
                            and node.find_parent("div", class_="program-details__quick-info")
                            is not None
                        ))
                    )
                )
            )
        except ValueError:
            valid = False
        if not valid:
            continue
        text = node.get_text(" ", strip=True)
        if not text:
            raise ValueError("Museum of Yugoslavia program location label missing")
        locations.add(text)
    if len(locations) > 1:
        raise ValueError("Museum of Yugoslavia program location ambiguous")
    if len(program_places) > 1:
        return None
    return next(iter(locations or program_places), None)


def _detail_body(html: str, source_url: str) -> tuple[str, str]:
    if len(html.encode("utf-8")) > MAX_BYTES:
        raise ValueError("Museum of Yugoslavia program response too large")
    soup = BeautifulSoup(html, "html.parser")
    titles = [node for node in soup.find_all("h1") if node.get_text(" ", strip=True)]
    if len(titles) != 1 or not isinstance(titles[0], Tag):
        raise ValueError("Museum of Yugoslavia program title missing or ambiguous")
    title_node = titles[0]
    title = title_node.get_text(" ", strip=True)

    day_nodes = [
        node
        for node in soup.find_all("li")
        if isinstance(node, Tag) and node.get_text(" ", strip=True).startswith("Дан:")
    ]
    if len(day_nodes) != 1:
        raise ValueError("Museum of Yugoslavia program requires exactly one day range")
    day_node = day_nodes[0]
    day_text = day_node.get_text(" ", strip=True)
    _parse_day(day_text)

    time_nodes = [
        node
        for node in soup.find_all("li")
        if isinstance(node, Tag) and node.get_text(" ", strip=True).startswith("Време:")
    ]
    if len(time_nodes) > 1:
        raise ValueError("Museum of Yugoslavia program time is ambiguous")
    time_text: str | None = None
    if time_nodes:
        time_text = time_nodes[0].get_text(" ", strip=True)
        if _TIME.fullmatch(time_text) is None:
            raise ValueError("invalid Museum of Yugoslavia program time")

    location = _program_location(title_node, day_node, source_url)

    paragraphs: list[str] = []
    for node in title_node.find_all_next():
        if node is day_node:
            break
        if not isinstance(node, Tag) or node.name != "p":
            continue
        if node.find("p") is not None:
            continue
        text = node.get_text(" ", strip=True)
        if text and (not paragraphs or paragraphs[-1] != text):
            paragraphs.append(text)
    paragraph_text = "\n".join(paragraphs).strip()
    if len(paragraph_text) < 120:
        raise ValueError("Museum of Yugoslavia program body shorter than 120 characters")

    lines = [*paragraphs]
    if location is not None:
        lines.append(f"Место: {location}")
    lines.append(day_text)
    if time_text is not None:
        lines.append(time_text)
    return title, "\n".join(lines)


def parse_yugoslavia_program(html: str, url: str, source: SourceConfig) -> RawItem:
    canonical = _allowed_url(url, source, detail=True)
    title, body = _detail_body(html, canonical)
    return RawItem(
        source_id=source.id,
        external_id=canonical,
        url=canonical,
        title=title,
        body=body,
        published_at=None,
        canonical_url=canonical,
        source_html=html,
    )


class YugoslaviaProgramsCollector:
    def __init__(self, source: SourceConfig, client: httpx.AsyncClient) -> None:
        if source.extraction.strategy != "yugoslavia_programs":
            raise ValueError(source.extraction.strategy)
        if source.policy.auto_publish:
            raise ValueError(
                "Museum of Yugoslavia programs must stay review-only without publication dates"
            )
        self._source = source
        self._client = client
        self.item_failures: list[dict[str, str]] = []
        _allowed_url(str(source.url), source, detail=False)

    async def _fetch(self, value: str, *, detail: bool) -> str:
        current = _allowed_url(value, self._source, detail=detail)
        for _ in range(6):
            async with self._client.stream(
                "GET",
                current,
                follow_redirects=False,
                timeout=25,
                headers={"User-Agent": "RelocantMedia source monitoring/1.0"},
            ) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("Museum of Yugoslavia redirect without location")
                    current = _allowed_url(
                        urljoin(current, location),
                        self._source,
                        detail=detail,
                    )
                    continue
                if response.status_code == 525:
                    raise httpx.ConnectError(
                        "Museum of Yugoslavia upstream TLS handshake failed",
                        request=response.request,
                    )
                response.raise_for_status()
                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        declared = int(content_length)
                    except ValueError:
                        declared = 0
                    if declared > MAX_BYTES:
                        raise ValueError("Museum of Yugoslavia response too large")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_BYTES:
                        raise ValueError("Museum of Yugoslavia response too large")
                return data.decode(response.encoding or "utf-8")
        raise ValueError("Museum of Yugoslavia redirect limit")

    async def collect(self) -> list[RawItem]:
        self.item_failures = []
        listing_url = str(self._source.url)
        program_list = urlsplit(listing_url).path.rstrip("/") == _PROGRAM_LIST_PATH
        listing = await self._fetch(listing_url, detail=False)
        links = _program_links(listing, self._source, program_list=program_list)
        if not links and not program_list:
            fallback_url = urljoin(listing_url, f"{_PROGRAM_LIST_PATH}/")
            fallback = await self._fetch(fallback_url, detail=False)
            links = _program_links(fallback, self._source, program_list=True)
        items: list[RawItem] = []
        for link in links:
            try:
                item = parse_yugoslavia_program(
                    await self._fetch(link, detail=True),
                    link,
                    self._source,
                )
                items.append(item)
                if not any(line.startswith("Место: ") for line in item.body.splitlines()):
                    self.item_failures.append({
                        "url": link,
                        "error_type": "IncompleteProgramEvidence",
                        "error_message": "Museum of Yugoslavia program location absent from source",
                    })
            except (ValueError, httpx.HTTPError) as error:
                self.item_failures.append(
                    {
                        "url": link,
                        "error_type": type(error).__name__,
                        "error_message": _item_error_message(error),
                    }
                )
        if self.item_failures and not items:
            first = self.item_failures[0]
            raise ValueError(
                "all Museum of Yugoslavia program details failed extraction: "
                f"{first['error_type']}: {first['error_message']}"
            )
        return items
