"""Official Kolarac calendar links and gallery detail pages."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

_BASE = "https://www.kolarac.rs/"
_HOSTS = {"www.kolarac.rs", "kolarac.rs"}
_GALLERY_PATH = re.compile(r"/galerija/[a-z0-9-]+/?")
_OPENING = re.compile(
    r"(?:Otvaranje izložbe|Отварање изложбе)\s*:?\s*"
    r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})\.?\s+[uу]\s+(\d{1,2})[:.](\d{2})",
    re.I,
)
_LAST_DAY = re.compile(r"(\d{1,2})\.\s+([a-zčćšžđа-я]+)\s+(\d{4})\.?", re.I)
_DAY_MONTH = re.compile(r"(\d{1,2})\.\s+([a-zčćšžđа-я]+)", re.I)
_CLOCK = re.compile(r"(\d{1,2})[:.](\d{2})")
_OPENING_LEAD = re.compile(r"\b(?:otvaranje izložbe|отварање изложбе)\b", re.I)
_VERBAL_START = re.compile(
    r"\b(\d{1,2})\.\s+([a-zčćšžđа-я]+)(?:\s+(\d{4})\.)?[,]?\s+[uу]\s+"
    r"(\d{1,2})(?:[:.](\d{2})|\s+(?:časova|sati|часова|сати))\b", re.I,
)
_MONTH_GROUPS = (
    "januar januara јануар јануара", "februar februara фебруар фебруара",
    "mart marta март марта", "april aprila април априла", "maj maja мај маја",
    "jun juna јун јуна", "jul jula јул јула", "avgust avgusta август августа",
    "septembar septembra септембар септембра", "oktobar oktobra октобар октобра",
    "novembar novembra новембар новембра", "decembar decembra децембар децембра",
)
_MONTHS = {name: i for i, names in enumerate(_MONTH_GROUPS, 1) for name in names.split()}
_CHANGE = re.compile(r"\b(?:otkaz|odlo[žz]|odlaž[eu]\b|отказ|одлож|одлаж[еу]\b)", re.I)


@dataclass(frozen=True, slots=True)
class GalleryAnnouncement:
    title: str
    event_name: str
    body: str
    published_at: datetime
    opening: datetime
    last_day: date


def gallery_url(url: str) -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if (parts.scheme != "https" or parts.netloc.lower() not in _HOSTS
            or parts.query or parts.fragment or not _GALLERY_PATH.fullmatch(parts.path)):
        return None
    return _BASE.rstrip("/") + parts.path.rstrip("/") + "/"


def calendar_gallery_links(html: str, now: datetime) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    calendar = soup.select_one("[data-kolarac-calendar-upcoming-items]")
    if calendar is None:
        raise ValueError("Kolarac calendar list missing")
    links: dict[str, None] = {}
    for row in calendar.select("article.kcl-item-galerija[data-kolarac-calendar-item]"):
        cutoff = row.get("data-kolarac-event-end")
        if not isinstance(cutoff, str) or re.fullmatch(r"[0-9]{1,10}", cutoff) is None:
            continue
        remaining = int(cutoff) - now.timestamp()
        if not 0 < remaining <= timedelta(days=120).total_seconds():
            continue
        link = row.select_one("a.kcl-details[href]")
        href = link.get("href") if link else None
        url = gallery_url(urljoin(_BASE, href)) if isinstance(href, str) else None
        if url is not None:
            links[url] = None
    return list(links)


def _publication(soup: BeautifulSoup, url: str) -> datetime:
    stamps = set()
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            payload = json.loads(script.get_text())
        except ValueError:
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("@graph"), list):
            continue
        for node in payload["@graph"]:
            if (not isinstance(node, dict) or node.get("@type") not in ("WebPage", "Article")
                    or not isinstance(node.get("url"), str) or gallery_url(node["url"]) != url
                    or not isinstance(node.get("datePublished"), str)):
                continue
            stamp = datetime.fromisoformat(node["datePublished"])
            if stamp.utcoffset() is not None:
                stamps.add(stamp.astimezone(UTC))
    if len(stamps) != 1:
        raise ValueError("Kolarac gallery publication date missing or ambiguous")
    return stamps.pop()


def _text(root: Tag, selector: str) -> str:
    nodes = root.select(selector, limit=2)
    return nodes[0].get_text(" ", strip=True) if len(nodes) == 1 else ""


def _opening_date(root: Tag, last_day: date) -> datetime:
    paragraphs = [p.get_text(" ", strip=True).rstrip(".")
                  for p in root.select(".kolarac-department-description p")]
    passages = [text for text in paragraphs if _OPENING_LEAD.search(text)]
    if len(passages) != 1:
        raise ValueError("Kolarac gallery opening paragraph missing or ambiguous")
    if match := _OPENING.fullmatch(passages[0]):
        day, month, year, hour, minute = map(int, match.groups())
        return datetime(year, month, day, hour, minute)

    # Some pages put the short date and time in the header. The opening
    # paragraph must agree, so a separate artist talk cannot set the start.
    header_day = _DAY_MONTH.fullmatch(_text(root, ".kolarac-department-date"))
    clock = _CLOCK.fullmatch(_text(root, ".kolarac-department-time"))
    starts = list(_VERBAL_START.finditer(passages[0]))
    if header_day is None or clock is None or len(starts) != 1:
        raise ValueError("Kolarac gallery exact opening not corroborated")
    day_text, month_name, stated_year, hour_text, minute_text = starts[0].groups()
    month_number = _MONTHS.get(month_name.casefold())
    day_number, hour_number = int(day_text), int(hour_text)
    minute_number = int(minute_text or 0)
    if month_number is None or (day_number, month_number, hour_number, minute_number) != (
        int(header_day[1]), _MONTHS.get(header_day[2].casefold()), int(clock[1]), int(clock[2]),
    ):
        raise ValueError("Kolarac gallery opening conflicts with the header")
    year_number = last_day.year - ((month_number, day_number) > (last_day.month, last_day.day))
    if stated_year is not None and int(stated_year) != year_number:
        raise ValueError("Kolarac gallery opening year conflicts with the closing date")
    return datetime(year_number, month_number, day_number, hour_number, minute_number)


def parse_gallery_announcement(html: str, url: str) -> GalleryAnnouncement:
    canonical = gallery_url(url)
    if canonical is None:
        raise ValueError("unsupported Kolarac gallery URL")
    soup = BeautifulSoup(html, "html.parser")
    nodes = soup.select("article.kolarac-department-event--galerija", limit=2)
    if len(nodes) != 1:
        raise ValueError("Kolarac gallery article missing or ambiguous")
    root = nodes[0]
    title = _text(root, "h1.kolarac-department-title")
    name = re.findall(r'[„«“"]([^„«“"»”]+)[“»”"]', title)
    body = _text(root, ".kolarac-department-description")
    # Предупреждение может стоять рядом с описанием и старым временем.
    if not title or not body or _CHANGE.search(root.get_text(" ", strip=True)):
        raise ValueError("Kolarac gallery event name missing or schedule changed")
    facts: dict[str, list[str]] = {}
    for row in root.select(".kolarac-department-fact"):
        label = _text(row, ".kolarac-department-fact-label").rstrip(":")
        value = _text(row, ".kolarac-department-fact-value")
        if label and value:
            facts.setdefault(label.casefold(), []).append(value)
    last_days = facts.get("izložba traje do", []) + facts.get("изложба траје до", [])
    deadline = _LAST_DAY.fullmatch(last_days[0]) if len(last_days) == 1 else None
    if deadline is None:
        raise ValueError("Kolarac gallery closing date missing or ambiguous")
    month_number = _MONTHS.get(deadline[2].casefold())
    if month_number is None:
        raise ValueError("unknown Kolarac gallery closing month")
    last_day = date(int(deadline[3]), month_number, int(deadline[1]))
    opening = _opening_date(root, last_day)
    if not timedelta(0) <= last_day - opening.date() <= timedelta(days=120):
        raise ValueError("inconsistent Kolarac gallery dates")
    details = " ".join(f"{label}: {values[0]}" for label, values in facts.items()
                       if len(values) == 1)
    return GalleryAnnouncement(
        title, name[0].strip() if len(name) == 1 else title,
        f"{body}\n\n{details}", _publication(soup, canonical),
        opening, last_day,
    )
