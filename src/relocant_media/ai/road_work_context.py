"""Source-bound calendar context for explicit overnight road work."""

import re
from datetime import UTC, datetime
from typing import cast
from zoneinfo import ZoneInfo

from relocant_media.ai.models import ClaimSet, EvidenceDocument, RussianDraft
from relocant_media.domain.city_profile import CityEditorialProfile
from relocant_media.domain.freshness import _draft_date_parts, draft_date_reason
from relocant_media.domain.road_work_time import overnight_road_schedule, road_work_clauses

ROAD_WORK_CONTEXT_INSTRUCTION = (
    " Сверь source_road_windows с исходной цитатой, где указан напечатанный интервал "
    "source_dates. Для каждого направления проверь свои даты. Общие часы не означают "
    "одинаковые даты для разных направлений или участков. Ночную смену указывай с датой "
    "начала и датой окончания. В практической части оставляй текущие и предстоящие смены; "
    "прошедшую смену не описывай как действующую. Если ещё есть текущая или предстоящая "
    "смена этого объявления, не считай его истекшим из-за завершения другой смены. "
    "Истекшие смены не дают основания для выпуска как текущей новости. "
    "Подсказка вычислена из исходной цитаты и не заменяет проверенные claims и evidence. "
)
_MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)


_DAILY_LINE = re.compile(
    r"^Когда: (?P<daily>Ежедневно с (?P<start>\d{1,2}:\d{2}) до (?P<end>\d{1,2}:\d{2}))"
    r"(?=\.|$)", re.MULTILINE,
)
_WEEKDAYS = ("ponedeljka", "utorka", "srede", "četvrtka", "petka", "subote", "nedelje")


def restore_daily_start[Draft: RussianDraft](
    draft: Draft, article: EvidenceDocument, claims: ClaimSet, supported: set[str],
) -> Draft | None:
    """Только прямо указанный старт ежедневного режима в день сообщения."""
    stamp = article.published_at
    if (not stamp or not stamp.tzinfo or article.published_at_precision != "instant"
            or draft.body.casefold().count("когда:") != 1
            or _draft_date_parts(draft.title + "\n" + draft.body)
            or article.body.casefold().count("svakog dana od") != 1
            or not (line := _DAILY_LINE.search(draft.body))):
        return None
    day = stamp.astimezone(ZoneInfo("Europe/Belgrade")).date()
    printed = f"{day.day} {_MONTHS[day.month-1]}"
    dates = [(day.day, day.month, None)]
    start, end = line["start"], line["end"]
    if (not all(re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", t) for t in (start, end))
            or start.zfill(5) >= end.zfill(5)):
        return None
    russian = rf"\bежедневно с {start} до {end}\b"
    source = (rf"^Od (?:{_WEEKDAYS[day.weekday()]}, )?{day.day}\. [a-z]+, "
              rf"na snazi je izmenjen režim saobraćaja[^.!?]{{0,120}}?"
              rf"\bsvakog dana od {re.escape(start.replace(':', '.'))} "
              rf"do {re.escape(end.replace(':', '.'))}\b")
    # Дата публикации служит только сверкой. Нужны дата и те же часы
    # одновременно в исходной цитате и в проверенном русском утверждении.
    matches = []
    for claim in claims.claims:
        if (claim.claim_id not in supported or claim.claim_id not in draft.claim_ids
                or not claim.material or not re.search(russian, claim.text, re.I)):
            continue
        matches.append(claim)
    if len(matches) != 1:
        return None
    claim = matches[0]
    if (len(claim.citations) != 1 or _draft_date_parts(claim.text) != dates
            or not re.search(r"режим\w* (?:дорожного )?движения", claim.text, re.I)
            or not re.match(rf"^(?:Начиная )?с (?:[а-яё]+, )?{printed}\b", claim.text, re.I)):
        return None
    ref = claim.citations[0]
    if ((ref.source_id, ref.url) != (article.source_id, article.url)
            or article.body.count(ref.quote) != 1 or _draft_date_parts(ref.quote) != dates
            or not re.match(source, ref.quote, re.I)
            or re.search(r"\b(?:не|кроме|если|ne|nije|osim|ako|izuzev)\b",
                         ref.quote + " " + claim.text, re.I)):
        return None
    body = (draft.body[:line.start("daily")] + f"С {printed} " +
            line["daily"].lower() + draft.body[line.end("daily"):])
    return None if draft_date_reason(draft.title, body) else draft.model_copy(update={"body": body})


def road_work_context(
    documents: tuple[EvidenceDocument, ...],
    now: datetime,
    profile: CityEditorialProfile | None,
) -> list[dict[str, object]]:
    zone = ZoneInfo(profile.timezone if profile else "Europe/Belgrade")
    now = now.astimezone(UTC)
    result: list[dict[str, object]] = []
    for document in documents:
        published = document.published_at
        if published is None or published.tzinfo is None:
            continue
        local_published = published.astimezone(zone)
        for clause in road_work_clauses(f"{document.title}\n{document.body}"):
            schedule = overnight_road_schedule(clause, local_published)
            if not schedule:
                continue
            windows = []
            for start, end, source_dates in schedule:
                status = "active"
                if end.astimezone(UTC) <= now:
                    status = "ended"
                elif now < start.astimezone(UTC):
                    status = "upcoming"
                windows.append({
                    "source_dates": source_dates,
                    "starts_at": start.isoformat(),
                    "ends_at": end.isoformat(),
                    "status": status,
                })
            result.append({
                "source_id": document.source_id,
                "url": document.url,
                "quote": clause.strip(),
                "windows": windows,
            })
    return result


def matching_live_road_window(
    draft: str, clauses: list[dict[str, object]],
) -> dict[str, object] | None:
    """Find an explicitly printed overnight interval in the unchanged draft."""
    for clause in clauses:
        for window in cast(list[dict[str, str]], clause["windows"]):
            if window["status"] == "ended":
                continue
            start = datetime.fromisoformat(window["starts_at"])
            end = datetime.fromisoformat(window["ends_at"])
            first_month = rf"\s+{_MONTHS[start.month - 1]}(?:\s+{start.year}(?:\s+года)?)?"
            if (start.month, start.year) == (end.month, end.year):
                first_month = f"(?:{first_month})?"
            interval = (
                rf"\bночь\s+с\s+{start.day}{first_month}\s+на\s+"
                rf"{end.day}\s+{_MONTHS[end.month - 1]}(?:\s+{end.year}(?:\s+года)?)?"
                rf"\s*,?\s+с\s+{start:%H:%M}\s+до\s+{end:%H:%M}\b"
            )
            if re.search(interval, draft, re.I):
                return {"source_id": clause["source_id"], "url": clause["url"], **window}
    return None
