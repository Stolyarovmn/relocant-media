"""Deterministic URL/content/event deduplication helpers.

The rules in this module are intentionally model-free. They are conservative: exact
URL/content matches are always duplicates, cross-source fuzzy matching stays bounded,
and same-source fuzzy matching is allowed only for strongly anchored transport reprints.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter, defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from relocant_media.domain.event_facts import (
    clock_ranges,
    conflicting_facts,
    enhanced_service_anchor,
    event_dates,
    location_anchors,
    material_words,
    numeric_facts,
    street_anchors,
    terminal_anchor,
    transport_routes,
)
from relocant_media.domain.topic_tags import is_topic_footer

_TRACKING_KEYS = {
    "fbclid",
    "gclid",
    "yclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "ref_src",
}
_WORDS = re.compile(r"[^\w]+", flags=re.UNICODE)
_EVENT_DATE_ANCHOR = re.compile(
    r"\b\d{1,2}\.\s*(?:\d{1,2}(?:\.\s*\d{2,4})?|[^\W\d_]{3,14})",
    flags=re.UNICODE,
)
_STOP_ID = re.compile(r"#\s*(\d{3,5})")
_ROUTE_INTRO = re.compile(
    r"\blinij\w*(?:\s+(?:broj|br))?\s+",
    flags=re.IGNORECASE | re.UNICODE,
)
_ROUTE_ID = re.compile(r"^\d{1,3}[a-z]?$", flags=re.IGNORECASE)
_TRANSPORT_ACTION = re.compile(
    r"\b(?:ukid\w*|izmešt\w*|izmest\w*|uspostav\w*|zatvar\w*|"
    r"u?dvosmer\w*|jednosmer\w*)\b",
    flags=re.IGNORECASE | re.UNICODE,
)
_BEOGRADE_WORK_SECTION = re.compile(r"\bradovi se izvode na ([^.]+)\.", re.I)
_BEOGRADE_SECTION_STREET = re.compile(r"^(kolovozu ulice )([^()]+)(?=\()", re.I)
_BEOGRADE_ORDERED_DETOUR = re.compile(
    r"\bu smeru ka ([^.,]+?),? (?:vozila )?će saobraćati ulicama ([^.]*) "
    r"i dalje redovn(?:o|om trasom)\s*, dok će u suprotnom smeru saobraćati redovnom trasom",
    re.I,
)
_BEOGRADE_SKIPPED_STOP = re.compile(
    r"\bu smeru ka ([^.,]+?), linija će koristiti sva postojeća stajališta, "
    r"osim stajališta ([^.]+)\.",
    re.I,
)
DEFAULT_EVENT_WINDOW = timedelta(hours=48)
DEFAULT_TITLE_SIMILARITY = 0.78
_SAME_SOURCE_BODY_SEQUENCE_SIMILARITY = 0.85
_SAME_SOURCE_BODY_TOKEN_SIMILARITY = 0.80
_SAME_SOURCE_MAX_BODY_CHARS = 8_000
_TRANSPORT_NEGATION = re.compile(r"\b(?:ne|neće|nece|nije|nisu|nema|bez)\b")


def normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(part for part in _WORDS.sub(" ", normalized).split() if part)


def canonicalize_url(value: str) -> str:
    """Canonicalize an HTTP(S) URL without changing its semantic path."""
    raw = value.strip()
    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return raw

    scheme = parsed.scheme.lower()
    hostname = parsed.hostname.lower()
    port = parsed.port
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        netloc = hostname
    else:
        netloc = f"{hostname}:{port}"

    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"

    query = []
    for key, item_value in parse_qsl(parsed.query, keep_blank_values=True):
        lowered = key.casefold()
        if lowered.startswith("utm_") or lowered in _TRACKING_KEYS:
            continue
        query.append((key, item_value))
    query.sort(key=lambda item: (item[0].casefold(), item[1]))
    return urlunsplit((scheme, netloc, path, urlencode(query, doseq=True), ""))


def content_sha256(title: str, body: str) -> str:
    payload = f"{normalize_text(title)}\n{normalize_text(body)}".encode()
    return hashlib.sha256(payload).hexdigest()


def title_similarity(left: str, right: str) -> float:
    left_tokens = set(normalize_text(left).split())
    right_tokens = set(normalize_text(right).split())
    if not left_tokens or not right_tokens:
        return 0.0
    union = left_tokens | right_tokens
    return len(left_tokens & right_tokens) / len(union)


def _body_token_similarity(left: str, right: str) -> float:
    left_tokens = set(normalize_text(left).split())
    right_tokens = set(normalize_text(right).split())
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / len(left_tokens | right_tokens)


def _event_date_anchors(value: str, *, publication_year: int | None = None) -> frozenset[str]:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    dates = set()
    for match in _EVENT_DATE_ANCHOR.finditer(normalized):
        anchor = normalize_text(match.group(0))
        # The month-name branch ends before the optional year. Never erase an
        # explicitly different event year when comparing annual announcements.
        following_year = re.match(r"\s+(\d{4})\b", normalized[match.end() :])
        if following_year:
            anchor += " " + following_year.group(1)
        elif publication_year is not None and not re.search(r"\b\d{4}\b", anchor):
            anchor += " " + str(publication_year)
        dates.add(anchor)
    return frozenset(dates)


def _transport_routes(value: str) -> frozenset[str]:
    normalized = normalize_text(value)
    routes: set[str] = set()
    for intro in _ROUTE_INTRO.finditer(normalized):
        for token in normalized[intro.end() :].split():
            if token == "i":
                continue
            if _ROUTE_ID.fullmatch(token) is None:
                break
            routes.add(token.upper())
    return frozenset(routes)


def _transport_stop_ids(value: str) -> frozenset[str]:
    return frozenset(_STOP_ID.findall(value))


def _transport_actions(value: str) -> frozenset[str]:
    normalized = normalize_text(value)
    return frozenset(
        "dvosmer" if match.group(0).startswith(("dvosmer", "udvosmer")) else match.group(0)
        for match in _TRANSPORT_ACTION.finditer(normalized)
    )


@dataclass(frozen=True, slots=True)
class _EventFacts:
    numbers: frozenset[str]
    material: frozenset[str]
    locations: frozenset[str]

    def conflicts_with(self, other: _EventFacts) -> bool:
        return (
            self.numbers != other.numbers
            or self.material != other.material
            or bool(self.locations and other.locations and self.locations != other.locations)
        )


@dataclass(frozen=True, slots=True)
class EventCandidate:
    raw_item_id: int
    source_id: str
    url: str
    title: str
    body: str
    published_at: datetime | None
    canonical_url: str | None = None
    content_sha256: str | None = None
    # Кэш принадлежит неизменяемому снимку, а не глобальной истории процесса.
    # dataclasses.replace создаёт чистый кэш при исправлении текста или даты.
    _canonical_cache: str | None = field(default=None, init=False, repr=False, compare=False)
    _content_cache: str | None = field(default=None, init=False, repr=False, compare=False)
    _revision_url_cache: bool | None = field(default=None, init=False, repr=False, compare=False)
    _transport_possible: bool | None = field(default=None, init=False, repr=False, compare=False)
    _title_tokens_cache: frozenset[str] | None = field(
        default=None,
        init=False,
        repr=False,
        compare=False,
    )
    _body_facts_cache: _EventFacts | None = field(
        default=None,
        init=False,
        repr=False,
        compare=False,
    )
    _document_facts_cache: _EventFacts | None = field(
        default=None,
        init=False,
        repr=False,
        compare=False,
    )

    @property
    def resolved_canonical_url(self) -> str:
        if self._canonical_cache is None:
            object.__setattr__(
                self, "_canonical_cache", self.canonical_url or canonicalize_url(self.url)
            )
        assert self._canonical_cache is not None
        return self._canonical_cache

    @property
    def resolved_content_sha256(self) -> str:
        if self._content_cache is None:
            object.__setattr__(
                self,
                "_content_cache",
                self.content_sha256 or content_sha256(self.title, self.body),
            )
        assert self._content_cache is not None
        return self._content_cache

    @property
    def _is_source_revision(self) -> bool:
        if self._revision_url_cache is None:
            query = urlsplit(self.resolved_canonical_url).query
            object.__setattr__(self, "_revision_url_cache",
                               "__source_revision" in dict(parse_qsl(query)))
        assert self._revision_url_cache is not None
        return self._revision_url_cache

    @property
    def _can_be_transport_reprint(self) -> bool:
        # Необходимые условия трёх правил для одного источника. Точные повторы
        # по адресу и содержанию проверяются отдельно, без этого ограничения.
        if self._transport_possible is None:
            short = len(self.body) <= _SAME_SOURCE_MAX_BODY_CHARS
            possible = (
                (short and self.source_id == "city_beograd_news"
                 and "osim stajališta" in self.body.casefold())
                or (short and len(transport_routes(self.body)) >= 2)
                # В этом правиле длина ограничивается только после нормализации.
                or len(_transport_routes(self.body)) >= 2
            )
            object.__setattr__(self, "_transport_possible", possible)
        assert self._transport_possible is not None
        return self._transport_possible

    def _facts(self, *, include_title: bool) -> _EventFacts:
        cache_name = "_document_facts_cache" if include_title else "_body_facts_cache"
        cached = self._document_facts_cache if include_title else self._body_facts_cache
        if cached is None:
            text = f"{self.title}\n{self.body}" if include_title else self.body
            cached = _EventFacts(
                numeric_facts(text, self.published_at.year if self.published_at else 0),
                material_words(text),
                location_anchors(text),
            )
            object.__setattr__(self, cache_name, cached)
        return cached

    @property
    def _title_tokens(self) -> frozenset[str]:
        if self._title_tokens_cache is None:
            object.__setattr__(
                self, "_title_tokens_cache", frozenset(normalize_text(self.title).split()),
            )
        assert self._title_tokens_cache is not None
        return self._title_tokens_cache

    def _title_similarity(self, other: EventCandidate) -> float:
        left, right = self._title_tokens, other._title_tokens
        return len(left & right) / len(left | right) if left and right else 0.0


def _same_source_transport_reprint(
    left: EventCandidate,
    right: EventCandidate,
    *,
    event_window: timedelta,
) -> bool:
    if left.source_id != right.source_id:
        return False
    if left.published_at is None or right.published_at is None:
        return False
    if abs(left.published_at - right.published_at) > event_window:
        return False

    if not left._can_be_transport_reprint or not right._can_be_transport_reprint:
        return False
    left_host = urlsplit(left.resolved_canonical_url).hostname
    right_host = urlsplit(right.resolved_canonical_url).hostname
    if left_host is None or left_host != right_host:
        return False

    if left.source_id == "city_beograd_news" and _matching_single_route_detour(left, right):
        return True

    if (
        left._facts(include_title=False).numbers != right._facts(include_title=False).numbers
        or left._facts(include_title=True).material != right._facts(include_title=True).material
    ):
        return False

    if _anchored_transport_reprint(left, right):
        return True

    left_dates = _event_date_anchors(left.body, publication_year=left.published_at.year)
    right_dates = _event_date_anchors(right.body, publication_year=right.published_at.year)
    if not left_dates or left_dates != right_dates:
        return False

    left_routes = _transport_routes(left.body)
    right_routes = _transport_routes(right.body)
    if len(left_routes) < 2 or left_routes != right_routes:
        return False

    left_stops = _transport_stop_ids(left.body)
    right_stops = _transport_stop_ids(right.body)
    if not left_stops or left_stops != right_stops:
        return False

    left_actions = _transport_actions(left.body)
    right_actions = _transport_actions(right.body)
    if not left_actions or left_actions != right_actions:
        return False

    left_body = normalize_text(left.body)
    right_body = normalize_text(right.body)
    if sorted(_TRANSPORT_NEGATION.findall(left_body)) != sorted(
        _TRANSPORT_NEGATION.findall(right_body)
    ):
        return False
    # Disabling character-popularity suppression keeps ordinary Serbian letters
    # usable as evidence. Bound this potentially quadratic comparison first.
    if max(len(left_body), len(right_body)) > _SAME_SOURCE_MAX_BODY_CHARS:
        return False
    if (
        SequenceMatcher(None, left_body, right_body, autojunk=False).ratio()
        < _SAME_SOURCE_BODY_SEQUENCE_SIMILARITY
    ):
        return False
    return _body_token_similarity(left.body, right.body) >= _SAME_SOURCE_BODY_TOKEN_SIMILARITY


def _serbian_inflection_key(value: str) -> str:
    # Короткие окончания в официальных вариантах одного сообщения о маршруте.
    # Порядок улиц, даты, номера, остановка и направление сверяются отдельно.
    return " ".join(
        re.sub(r"(?:om|em|im|oj|a|e|i|u)$", "", word) if len(word) > 4 else word
        for word in normalize_text(value).split()
    )


def _single_route_detour(candidate: EventCandidate) -> tuple[object, ...] | None:
    """Опознаёт повтор объявления об объезде одного маршрута по точным деталям."""
    if candidate.published_at is None or len(candidate.body) > _SAME_SOURCE_MAX_BODY_CHARS:
        return None
    if "osim stajališta" not in candidate.body.casefold():
        return None
    body = " ".join(candidate.body.split())
    routes = transport_routes(body)
    if len(routes) != 1:
        return None
    site = _BEOGRADE_WORK_SECTION.search(body)
    detour = _BEOGRADE_ORDERED_DETOUR.search(body)
    stop = _BEOGRADE_SKIPPED_STOP.search(body)
    if site is None or detour is None or stop is None:
        return None
    direction, streets = detour.groups()
    if normalize_text(direction) != normalize_text(stop[1]):
        return None
    ordered_streets = tuple(_serbian_inflection_key(street) for street in streets.split(","))
    if len(ordered_streets) < 3 or not all(ordered_streets):
        return None

    local = candidate.published_at.astimezone(ZoneInfo("Europe/Belgrade"))
    dates = event_dates(body, local.year)
    numbers = numeric_facts(body, local.year)
    if re.search(r"\bod sutra do\b", body, re.I) and len(dates) == 1:
        start = (local.date() + timedelta(days=1)).isoformat()
        dates |= {start}
        numbers |= {start}
    if len(dates) != 2:
        return None
    section = _BEOGRADE_SECTION_STREET.sub(
        lambda match: match[1] + _serbian_inflection_key(match[2]) + " ", site[1],
    )
    return (
        routes, dates, numbers, candidate._facts(include_title=True).material,
        re.sub(r"\bu smeru ka ulici ", "u smeru ka ", normalize_text(section)),
        normalize_text(direction), ordered_streets,
        normalize_text(stop[2]),
    )


def _matching_single_route_detour(left: EventCandidate, right: EventCandidate) -> bool:
    detour = _single_route_detour(left)
    return bool(
        detour is not None and detour == _single_route_detour(right)
        and _body_token_similarity(
            _serbian_inflection_key(left.body), _serbian_inflection_key(right.body),
        ) >= _SAME_SOURCE_BODY_TOKEN_SIMILARITY
    )


def same_verified_route_detour(left: EventCandidate, right: EventCandidate) -> bool:
    """Строгое совпадение двух снимков официального объявления об объезде."""
    if (left.source_id != "city_beograd_news" or right.source_id != left.source_id
            or left.published_at is None or right.published_at is None
            or abs(left.published_at - right.published_at) > DEFAULT_EVENT_WINDOW):
        return False
    for candidate in (left, right):
        url = urlsplit(candidate.url)
        if (url.scheme != "https" or url.netloc.casefold() not in {"beograd.rs", "www.beograd.rs"}
                or "__source_revision" in dict(parse_qsl(url.query, keep_blank_values=True))):
            return False
    return _matching_single_route_detour(left, right)


def _anchored_transport_reprint(left: EventCandidate, right: EventCandidate) -> bool:
    """Две ограниченные формы объявления, не общий смысловой классификатор."""
    if max(len(left.body), len(right.body)) > _SAME_SOURCE_MAX_BODY_CHARS:
        return False
    assert left.published_at is not None and right.published_at is not None
    dates = event_dates(left.body, left.published_at.year)
    if not dates or dates != event_dates(right.body, right.published_at.year):
        return False
    routes = transport_routes(left.body)
    if len(routes) < 2 or routes != transport_routes(right.body):
        return False
    left_facts = left._facts(include_title=False)
    right_facts = right._facts(include_title=False)
    if left_facts.numbers != right_facts.numbers or left_facts.material != right_facts.material:
        return False

    # Сокращённый маршрут: совпадают улицы, конечная, все маршруты и период.
    terminal = terminal_anchor(left.body)
    streets = street_anchors(left.body)
    if (
        terminal
        and terminal == terminal_anchor(right.body)
        and len(streets) >= 2
        and streets == street_anchors(right.body)
    ):
        return True

    # Усиление движения: кроме большой группы маршрутов нужны одинаковые
    # часы и временный маршрут с обоими концами (в том же порядке).
    enhanced = enhanced_service_anchor(left.body)
    return bool(
        len(routes) >= 5
        and enhanced
        and enhanced == enhanced_service_anchor(right.body)
        and clock_ranges(left.body)
        and clock_ranges(left.body) == clock_ranges(right.body)
    )


def same_event(
    left: EventCandidate,
    right: EventCandidate,
    *,
    event_window: timedelta = DEFAULT_EVENT_WINDOW,
    title_threshold: float = DEFAULT_TITLE_SIMILARITY,
) -> bool:
    if left.resolved_canonical_url == right.resolved_canonical_url:
        return True
    if left.resolved_content_sha256 == right.resolved_content_sha256:
        return True

    if (left.published_at is None or right.published_at is None
            or abs(left.published_at - right.published_at) > event_window):
        return False

    # Материализованная правка первоисточника уже назначена на новое ревью.
    # Не превращаем её обратно в прочитанный исходный материал через fuzzy.
    if left._is_source_revision or right._is_source_revision:
        return False

    if left.source_id == right.source_id:
        return _same_source_transport_reprint(left, right, event_window=event_window)
    # Разные заголовки уже исключают межисточниковый fuzzy-повтор.
    # Разбор фактов нужен только оставшимся похожим парам: inbox сравнивает
    # тысячи материалов, и иначе повторно сканирует каждый body для каждой пары.
    if not left._title_similarity(right) >= title_threshold:
        return False
    if left._facts(include_title=True).conflicts_with(right._facts(include_title=True)):
        return False
    return True


def find_repeated_publication(
    title: str,
    body: str,
    publications: Sequence[tuple[int, str, str]],
) -> int | None:
    """Ищет дословный/почти дословный повтор уже опубликованного содержания.

    Вызывающий код задаёт город и временное окно публикаций. Это отдельный
    контроль готового текста: исходные статьи, хеши и квитанции не меняются.
    Короткие тексты сравниваем только точно; более свободные пересказы требуют
    редакционной оценки новизны, а не удаления по одному счёту или названию.
    """
    body = _publication_content(body)
    title = re.sub(r"^\s*\[тестовый запуск\]\s*", "", title, flags=re.I)
    normalized_body = normalize_text(body)
    if not normalized_body:
        return None
    for publication_id, old_title, old_body in publications:
        old_body = _publication_content(old_body)
        old_title = re.sub(r"^\s*\[тестовый запуск\]\s*", "", old_title, flags=re.I)
        previous = normalize_text(old_body)
        if conflicting_facts(f"{title}\n{body}", f"{old_title}\n{old_body}", 0, 0):
            continue
        if normalized_body == previous:
            return publication_id
        if min(len(normalized_body), len(previous)) < 160:
            continue
        if max(len(normalized_body), len(previous)) > _SAME_SOURCE_MAX_BODY_CHARS:
            continue
        if title_similarity(title, old_title) < 0.9:
            continue
        if _body_token_similarity(body, old_body) < 0.96:
            continue
        if SequenceMatcher(None, normalized_body, previous, autojunk=False).ratio() >= 0.97:
            return publication_id
    return None


def _publication_content(value: str) -> str:
    """Убирает только известные отдельные строки оформления публикации."""
    plain = re.sub(
        r"(?m)^(?:Рубрика: [^\r\n]+|Карта из источника: https?://\S+)\r?$",
        "",
        value,
    ).strip()
    content, separator, footer = plain.rpartition("\n")
    return content.rstrip() if separator and is_topic_footer(footer) else plain


def related_publications(
    title: str, body: str, history: Sequence[tuple[str, str, str]],
) -> list[dict[str, str]]:
    """Подсказка для сравнения новизны. Сходство слов не доказывает повтор."""
    def terms(text: str) -> set[str]:
        return {word[:5] for word in normalize_text(text).split()
                if len(word) >= 4 and word.isalpha()}

    headline = terms(title)
    text = terms(_publication_content(body)[:600])
    matches = []
    for stamp, previous, lead in history:
        shared = headline & terms(previous)
        if len(shared) < 3 or 2 * len(shared) < len(headline):
            continue
        overlap = text & terms(_publication_content(lead)[:600])
        if len(overlap) >= 6 and 2 * len(overlap) >= len(text):
            matches.append((len(shared) + len(overlap), {
                "published_at": stamp, "title": previous[:200], "body": lead[:600],
            }))
    return [post for _, post in sorted(matches, key=lambda x: -x[0])[:2]]


def _update_active_cluster(
    index: defaultdict[str, Counter[int]], key: str, cluster: int, increment: int,
) -> None:
    counts = index[key]
    counts[cluster] += increment
    if not counts[cluster]:
        del counts[cluster]
    if not counts:
        del index[key]


def cluster_events(candidates: list[EventCandidate]) -> list[list[EventCandidate]]:
    """Cluster candidates deterministically, preserving the earliest representative."""
    ordered = sorted(
        candidates,
        key=lambda item: (
            item.published_at or datetime.max.replace(tzinfo=UTC),
            item.raw_item_id,
        ),
    )
    clusters: list[list[EventCandidate]] = []
    by_url: dict[str, set[int]] = defaultdict(set)
    by_content: dict[str, set[int]] = defaultdict(set)
    active: deque[tuple[datetime, EventCandidate, int]] = deque()
    by_source: defaultdict[str, Counter[int]] = defaultdict(Counter)
    by_title_token: defaultdict[str, Counter[int]] = defaultdict(Counter)
    for candidate in ordered:
        url, fingerprint = candidate.resolved_canonical_url, candidate.resolved_content_sha256
        possible = by_url[url] | by_content[fingerprint]
        if candidate.published_at is not None:
            lower = candidate.published_at - DEFAULT_EVENT_WINDOW
            while active and active[0][0] < lower:
                _, expired, expired_cluster = active.popleft()
                if expired._can_be_transport_reprint:
                    _update_active_cluster(by_source, expired.source_id, expired_cluster, -1)
                for token in expired._title_tokens:
                    _update_active_cluster(by_title_token, token, expired_cluster, -1)
            # Same-source transport reprints can have different titles.
            if candidate._can_be_transport_reprint:
                possible.update(by_source.get(candidate.source_id, ()))
            tokens = candidate._title_tokens
            if tokens:
                # Jaccard similarity cannot exceed intersection size / left title size.
                # Any qualifying title shares a token in every subset of this size.
                minimum_overlap = max(1, int(DEFAULT_TITLE_SIMILARITY * len(tokens)))
                probe_size = len(tokens) - minimum_overlap + 1
                rare_tokens = sorted(
                    tokens, key=lambda key: (len(by_title_token.get(key, ())), key),
                )
                for token in rare_tokens[:probe_size]:
                    possible.update(by_title_token.get(token, ()))
        # Сохраняем прежнее правило: присоединение к самой ранней подходящей
        # группе, без слияния остальных групп даже при транзитивном совпадении.
        for cluster_index in sorted(possible):
            cluster = clusters[cluster_index]
            if any(same_event(candidate, member) for member in cluster):
                cluster.append(candidate)
                break
        else:
            cluster_index = len(clusters)
            clusters.append([candidate])
        by_url[url].add(cluster_index)
        by_content[fingerprint].add(cluster_index)
        if candidate.published_at is not None:
            active.append((candidate.published_at, candidate, cluster_index))
            if candidate._can_be_transport_reprint:
                _update_active_cluster(by_source, candidate.source_id, cluster_index, 1)
            for token in candidate._title_tokens:
                _update_active_cluster(by_title_token, token, cluster_index, 1)
    return clusters


def event_key(candidate: EventCandidate) -> str:
    seed = "\n".join(
        (
            candidate.resolved_canonical_url,
            candidate.resolved_content_sha256,
            normalize_text(candidate.title),
        )
    )
    return hashlib.sha256(seed.encode()).hexdigest()
