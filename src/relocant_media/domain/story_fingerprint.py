"""Deterministic "same story" check between a new Russian draft and recent posts (#333).

Разные источники могут пересказать одно событие разными словами. Здесь сравниваем
только явные признаки сообщения о транспорте, расписании погранперехода,
результате матча и эвакуации учреждения. Новые факты остаются на редакционном разборе.
"""
import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Literal

from relocant_media.domain.event_facts import (
    conflicting_facts,
    event_dates,
    location_anchors,
    numeric_facts,
)

STORY_WINDOW = timedelta(hours=72)
StoryKind = Literal["transport", "sport", "facility_evacuation"]

_DATE_DOT = re.compile(r"(?<![\d.])(\d{1,2})\.(\d{1,2})(?:\.(\d{4}|\d{2}))?(?![\d.])")
_DAY_RANGE = re.compile(r"\b(\d{1,2})\s+по\s+(?=\d{1,2}\s+[а-я])", re.IGNORECASE)
_ROUTE_LIST = re.compile(
    r"(?:№|маршрут\w*|автобус\w*|трамва\w*|троллейбус\w*|лини\w*)\s*"
    r"(№?[ \t]*\d{1,3}[a-zа-я]?\b(?:[ \t]*(?:,|и|/)[ \t]*№?[ \t]*\d{1,3}[a-zа-я]?\b)*)",
    re.IGNORECASE,
)
_ROUTE = re.compile(r"\d{1,3}[a-zа-я]?\b", re.IGNORECASE)
_SCORE = re.compile(r"(?<![\d:.])(\d{1,3})\s*[:–—-]\s*(\d{1,3})(?![\d:.])")
_SCORE_CONTEXT = re.compile(
    r"сч[её]т|победил|обыграл|проиграл|матч|игр[аеыу]|тур[аеу]?\b|финал|ничь", re.I)
# Proper names: quoted («Партизан») or capitalised mid-sentence, never a sentence start.
_QUOTED = re.compile(r"«([^»]{2,40})»")
_NAME = re.compile(r"(?<=[\w,:;)»] )([A-ZА-ЯЁ][\w-]{3,})")
_LATIN_LIKE = str.maketrans({"n": "н", "a": "а", "b": "б", "e": "е"})
_PLACE_NAME = r"([A-ZА-ЯЁČĆŠŽĐ][\w-]+(?:[ \t]+[A-ZА-ЯЁČĆŠŽĐ][\w-]+)*)"
_TRANSPORT_SCOPE = re.compile(
    r"\b(?i:на|по|от|до|из|между|через|ул\.|улиц\w*|бульвар\w*|район\w*|"
    r"сторон\w*|остановк\w*|участ\w*|объезд\w*)"
    r"[ \t]+[«„\"]?" + _PLACE_NAME
    + r"|" + _PLACE_NAME + r"[ \t]+(?i:улиц\w*|бульвар\w*|мост\w*)\b"
)
_SCOPE_CHANGE = re.compile(
    r"\b(?:продл\w*|сократ\w*|перенес\w*|перенёс\w*|расшир\w*|отмен\w*|"
    r"возобнов\w*|восстанов\w*|обратн\w*\s+направлен\w*)\b",
    re.IGNORECASE,
)
_BORDER_CROSSING = re.compile(
    r"\b(?i:переход\w*|погранпереход\w*)[ \t]+[«\"]?" + _PLACE_NAME
)
_BORDER_DAYS = re.compile(
    r"\b(\d{1,2})\s*(?:[-–—]|до|по)\s*(\d{1,2})\s+[а-яё]+"
    r"(?:\s+\d{4}\b)?", re.I,
)
_BORDER_REGULAR_HOURS = re.compile(
    r"\bв остальные дни[^.\n]{0,80}?\bс\s+(\d{1,2}:\d{2})\s+до\s+(\d{1,2}:\d{2})\b",
    re.I,
)
_BORDER_CLOCK = re.compile(r"\b\d{1,2}:\d{2}\b")
_BORDER_SCOPE = re.compile(
    r"\b(?:только|кроме|исключ\w*|огранич\w*|грузов\w*|легков\w*|"
    r"пассажир\w*|пешеход\w*|велосипед\w*|автобус\w*|ремонт\w*|"
    r"объедин\w*|досмотр\w*|документ\w*|пошлин\w*|закрыт(?:а|о|ы)?|"
    r"не\s+(?:будет\s+)?(?:откры\w*|работа\w*|действ\w*|пропуска\w*|круглосуточ\w*|с\s+\d)|"
    r"(?:въезд|выезд)\w*|(?:в|из)\s+(?:сторон\w*|направлен\w*))\b", re.I,
)
_EVACUATION = re.compile(r"\bэваку\w*\b", re.I)
_FACILITY = {
    "hospital": re.compile(r"\b(?:роддом|больниц|клиник|госпитал)\w*\b", re.I),
    "school": re.compile(r"\b(?:школ|гимнази|лице[йеяю])\w*\b", re.I),
    "kindergarten": re.compile(r"\bдетск\w*\s+сад\w*\b", re.I),
}
_NAMED_STREET = re.compile(
    rf"\b(?:(?i:улиц[еауы])\s+{_PLACE_NAME}|{_PLACE_NAME}\s+(?i:улиц[еауы]))\b",
)
_EVACUATION_CAUSE = {
    "building_damage": re.compile(r"\b(?:трещин|обрушен|разрушен)\w*\b", re.I),
    "fire": re.compile(r"\b(?:пожар|возгоран|задымлен)\w*\b", re.I),
    "flood": re.compile(r"\b(?:подтоплен|затоплен|наводнен)\w*\b", re.I),
    "gas": re.compile(r"\bутечк\w*\s+газ\w*\b", re.I),
}
_EVACUATION_CHANGE = re.compile(
    r"\b(?:заверш\w*|возобнов\w*|возвра\w*|отмен\w*|опроверг\w*|"
    r"учебн\w*|учени[еяй]|снова|повторно|нов\w*\s+(?:адрес|маршрут)\w*)\b", re.I,
)
_RECEIVING_FACILITY = re.compile(
    rf"\b(?i:в|на)\s+(?i:больниц\w*|клиник\w*|госпитал\w*|школ\w*)\s+{_PLACE_NAME}",
)


def facility_evacuation(title: str) -> bool:
    return bool(_EVACUATION.search(title)
                and any(rule.search(title) for rule in _FACILITY.values()))


def _evacuation_identity(title: str) -> tuple[str, str, str] | None:
    if not facility_evacuation(title):
        return None
    places = {(before or after).casefold() for before, after in _NAMED_STREET.findall(title)}
    facilities = [key for key, rule in _FACILITY.items() if rule.search(title)]
    causes = [key for key, rule in _EVACUATION_CAUSE.items() if rule.search(title)]
    if len(places) == len(facilities) == len(causes) == 1:
        return facilities[0], next(iter(places)), causes[0]
    return None


def _same_evacuation(
    new_title: str, new: str, old_title: str, old: str, year: int | None,
) -> bool:
    identity = _evacuation_identity(new_title)
    if identity is None or identity != _evacuation_identity(old_title):
        return False
    if _EVACUATION_CHANGE.search(new) or _EVACUATION_CHANGE.search(old):
        return False
    reference_year = year or date.today().year
    new_dates, old_dates = event_dates(new, reference_year), event_dates(old, reference_year)
    if new_dates and old_dates and new_dates != old_dates:
        return False
    # Уточнение даты того же распоряжения и ссылка на видео не создают новую эвакуацию.
    # Новый адрес назначения, число пациентов или другой период оставляют тему на разборе.
    return (not location_anchors(new).difference(location_anchors(old))
            and not set(_RECEIVING_FACILITY.findall(new)).difference(
                _RECEIVING_FACILITY.findall(old))
            and not (numeric_facts(new, reference_year) - new_dates).difference(
                numeric_facts(old, reference_year) - old_dates))


def _transport_facts_text(text: str, year: int) -> str:
    def full_date(match: re.Match[str]) -> str:
        day, month, stated_year = match.groups()
        parsed_year = year if stated_year is None else int(stated_year)
        if stated_year is not None and len(stated_year) == 2:
            parsed_year += (year // 100) * 100
        try:
            return date(parsed_year, int(month), int(day)).strftime("%d.%m.%Y")
        except ValueError:
            return match[0]

    # Номера маршрутов уже сравнены отдельно. «№82» не должно терять число
    # при сравнении с «линия 82» из-за преобразования знака № в «No».
    return _DATE_DOT.sub(full_date, _DAY_RANGE.sub(r"\1 до ", _ROUTE_LIST.sub(" ", text)))


def _transport_scope(text: str) -> frozenset[str]:
    return location_anchors(text) | frozenset(
        (first or second).casefold() for first, second in _TRANSPORT_SCOPE.findall(text)
    )


def _routes(text: str) -> frozenset[str]:
    routes: set[str] = set()
    for group in _ROUTE_LIST.findall(text):
        routes.update(route.lower().translate(_LATIN_LIKE) for route in _ROUTE.findall(group))
    return frozenset(routes)


def _border_schedule(
    text: str, year: int,
) -> tuple[str, frozenset[tuple[str, str]], tuple[str, str], frozenset[str]] | None:
    # Применяем только к объявлению о круглосуточных периодах с обычным
    # расписанием. Уточнения ограничений и неполные графики требуют разбора.
    text = text.translate(str.maketrans("", "", "*_`"))
    names = {re.sub(r"[-–—\s]+", " ", name).casefold()
             for name in _BORDER_CROSSING.findall(text)}
    hours = _BORDER_REGULAR_HOURS.findall(text)
    if (len(names) != 1 or len(hours) != 1 or len(_BORDER_CLOCK.findall(text)) != 2
            or not re.search(r"\bкруглосуточ\w*\b", text, re.I)
            or _SCOPE_CHANGE.search(text) or _BORDER_SCOPE.search(text)):
        return None
    dates = set()
    for period in _BORDER_DAYS.finditer(text):
        start, end = (int(day) for day in period.groups())
        normalized = re.sub(r"\s*(?:[-–—]|до|по)\s*", " до ", period[0], count=1, flags=re.I)
        pair = sorted(event_dates(normalized, year))
        if start >= end or len(pair) != 2:
            return None
        dates.add((pair[0], pair[1]))
    normalized_text = _DAY_RANGE.sub(r"\1 до ", text).replace("—", "–")
    if not dates or event_dates(normalized_text, year) != {day for pair in dates for day in pair}:
        return None
    start_time, end_time = hours[0]
    return (
        next(iter(names)), frozenset(dates), (start_time.zfill(5), end_time.zfill(5)),
        numeric_facts(normalized_text, year),
    )


def _scores(text: str) -> frozenset[tuple[int, int]]:
    if not _SCORE_CONTEXT.search(text):
        return frozenset()
    scores = set()
    for match in _SCORE.finditer(text):
        left, right = match.groups()
        # "19:30" is a clock time; scores are "2:1" or "103:73".
        if len(right) == 2 and int(left) <= 23 and int(right) <= 59:
            continue
        scores.add((int(left), int(right)))
    return frozenset(scores)


def _names(text: str) -> frozenset[str]:
    names = [quoted.split()[0] for quoted in _QUOTED.findall(text)] + _NAME.findall(text)
    # Six letters absorb Russian case endings: «Баварию» / «Баварии».
    return frozenset(name.casefold()[:6] for name in names)


def same_story(
    new_title: str, new_body: str, old_title: str, old_body: str, *, year: int | None = None,
) -> StoryKind | None:
    """Return the fingerprint kind when both texts describe one story, else ``None``."""
    new, old = f"{new_title}\n{new_body}", f"{old_title}\n{old_body}"
    if _same_evacuation(new_title, new, old_title, old, year):
        return "facility_evacuation"
    reference_year = year if year is not None else date.today().year
    border = _border_schedule(new, reference_year)
    if border is not None and border == _border_schedule(old, reference_year):
        return "transport"
    routes = _routes(new)
    if (routes and routes == _routes(old)
            and not (_SCOPE_CHANGE.search(new) or _SCOPE_CHANGE.search(old))):
        new_normalized = _transport_facts_text(new, reference_year)
        old_normalized = _transport_facts_text(old, reference_year)
        if (event_dates(new_normalized, reference_year)
                and _transport_scope(new) == _transport_scope(old)
                and not conflicting_facts(
                    new_normalized, old_normalized, reference_year, reference_year)):
            return "transport"
    scores = _scores(new) & _scores(old)
    if scores and len(_names(new) & _names(old)) >= 1:
        return "sport"
    return None


def find_same_story(
    title: str, body: str,
    publications: Sequence[tuple[int, str, str, datetime | None]],
    *, now: datetime, window: timedelta = STORY_WINDOW,
    kind: StoryKind | None = None,
) -> int | None:
    """Earliest-matching recent publication id that tells the same story."""
    for publication_id, old_title, old_body, published_at in publications:
        if published_at is not None and now - published_at > window:
            continue
        match = same_story(title, body, old_title, old_body, year=now.year)
        if match is not None and (kind is None or match == kind):
            return publication_id
    return None
