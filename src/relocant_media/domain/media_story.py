"""Общий сюжет для подготовки одного текста. Не доказательство для отклонения."""
from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import timedelta
from functools import cached_property
from zoneinfo import ZoneInfo

from relocant_media.domain.dedup import EventCandidate
from relocant_media.domain.event_facts import (
    clock_ranges,
    event_dates,
    location_anchors,
    transport_routes,
)
from relocant_media.domain.media_copies import _headline, _public_wire_source, article_text
from relocant_media.domain.media_triage import _clean, _roots

_CHANGE = re.compile(
    r"\b(?:ne\b|nije\b|nisu\b|demant|opovrg|isprav|otkaz|otvor|zatvor|odloz|"
    r"povuc|ukida|obnov|produz|nastav|ponovo|izmen|promen|potvrd|zavrs|opet|"
    r"prekid|obustav|sutra\b|pomeren|odustan|odustao|otklonj|proradi)\w*")
_CORRECTION = re.compile(r"\b(?:demant|opovrg|ispravk|netacn|neistin|azuriran|dopunjen)")
_NUMBER = re.compile(r"[+-]?\d+(?:[.,:]\d+)*(?: *[%€$°])?")


def film_portrait(title: str, body: str) -> bool:
    """Сербский прототип роли в текущем фильме, а не просто место премьеры."""
    return bool(
        re.search(r"\b(?:inspiraci|inspiris|uzor)\w*", title)
        and re.search(r"\b(?:ulog|lik)\w*", title)
        and re.search(r"\bglum\w*", title)
        and re.search(r"\b(?:bioskop|premijer)\w*", body[:600])
        and re.search(r"\bsrpsk\w* (?:kosark|sportist|fudbaler|muzicar|glum|pevac)\w*",
                      body[:900])
        and re.search(r"\bigra(?:o|la) sam srpsk\w*", body[:1600])
        and not _CORRECTION.search(body)
    )


def _prices(title: str, body: str) -> tuple[str, str] | None:
    """Цены на колонке, строго с привязкой к продукту, до сравнения с прошлой неделей."""
    if (not re.search(r"\bgoriv", title)
            or not re.search(r"\b(?:jeftin|pojeftin|poskup|nove cene)", title)
            or re.search(r"\b(?:ne\b|nije\b|sutra|region|hrvatsk|crnoj|bosni|prognoz|mogl)",
                         title + " " + body[:90])):
        return None
    lead = re.split(r"\b(?:prosle|prethodne|ranije|do sada|nekada|lani)\b", body[:300])[0]
    prices = []
    for product in (r"evrodizel\w*", r"benzin\w*"):
        match = re.search(r"\b" + product + r"\b(?:(?!\b(?:benzin|evrodizel)).){0,70}?"
                          r"\b(\d{3}) dinara?\b", lead)
        if match is None:
            return None
        prices.append(match[1])
    return prices[0], prices[1]


class Story:
    """Подготовленные признаки живут только до конца прохода по очереди."""

    def __init__(self, item: EventCandidate):
        self.item = item
        self.title = _clean(_headline(item))
        self.words = _roots(self.title)

    @cached_property
    def raw(self) -> str:
        text = article_text(self.item.source_id, self.item.body)
        if self.item.source_id != "media_danas" or self.item.published_at is None:
            return text
        # В Danas перед цитатой вклеивается заголовок старой статьи со спикером
        # и датой. Исключаем его только при сравнении, полное evidence сохраняется.
        day = self.item.published_at.astimezone(ZoneInfo("Europe/Belgrade")).date()
        def historical(match: re.Match[str]) -> str:
            dates = event_dates(match[0], day.year)
            return "" if dates and max(dates) < (day - timedelta(days=30)).isoformat() else match[0]
        return re.sub(r"(?<=\. )[A-ZČĆŠŽĐ][a-zčćšžđ]+ \([A-Z]{2,8}\): [^„“!?]{30,150} (?=„)",
                      historical, text)

    @cached_property
    def body(self) -> str:
        return _clean(self.raw)

    @cached_property
    def prices(self) -> tuple[str, str] | None:
        return _prices(self.title, self.body)

    @cached_property
    def terms(self) -> set[str]:
        return _roots(self.body)

    @cached_property
    def lead(self) -> set[str]:
        return _roots(self.body[:600])

    @cached_property
    def numbers(self) -> list[str]:
        return list(dict.fromkeys(_NUMBER.findall(self.raw)))

    @cached_property
    def details(self) -> tuple[object, ...]:
        text = _headline(self.item) + "\n" + self.raw
        return (clock_ranges(text), transport_routes(text), location_anchors(self.raw),
                _CHANGE.findall(self.title + " " + self.body))

    @cached_property
    def school_access(self) -> tuple[str, str, frozenset[str]] | None:
        """Два дословных условия одного сообщения министерства, включая срок и адресата."""
        if not re.search(r"\b(?:esdnevnik|elektronsk\w* dnevnik)", self.title):
            return None
        text = self.title + " " + self.body
        if (not re.search(r"\bministarstvo prosvete\b", self.body[:600])
                or _CORRECTION.search(text)
                or re.search(r"\b(?:odloz|produz|promenjen|pomer|otkaz|nece|umesto roka|"
                             r"nije zavrs|nisu zavrs|bez pristupa|demant)", text)):
            return None
        first = re.search(r"\bnajpre ce direktori skola imati pristup esdnevniku\b"
                          r"(?: \w+){8}", self.body)
        last = re.search(r"\bnajkasnije do kraja \w+ 20\d\d godine svi nastavnici "
                         r"pristupe elektronskom dnevniku\b(?: \w+){10}", self.body)
        if not first or not last:
            return None
        return (first[0], last[0], frozenset(re.findall(
            r"\bdo (?:kraja|pocetka) (?:(?:ove|ovog|drugog|prvog|sledeceg) )?\w+", text)))

    @cached_property
    def family_custom(self) -> str | None:
        """Объяснения одного семейного обычая. Отдельные мероприятия не объединяем."""
        name = re.search(r"\b(detinjci|materice|oci)\b", self.title)
        if (not name or not re.search(r"\b(?:roditelj|majk|ocev)\w*", self.title)
                or not re.search(r"\bdec[au]\b", self.title)
                or not re.search(r"\bvezuju\b", self.title)
                or not re.search(r"\bpoklon\w*", self.body[:800])
                or not re.search(r"\bbozic\w*", self.body[:800])
                or _CORRECTION.search(self.body)
                or re.search(r"\b(?:ulaz|prijav|koncert|manifestaci|program|organiz|"
                             r"okupljanj\w* u|sati|casova|sutra|juce)\w*",
                             self.title + " " + self.body)):
            return None
        return name[1]

    def _same_announcement(self, other: Story) -> bool:
        """Один релиз с врезкой Danas. Оба полных документа остаются в проверке."""
        if (self.item.source_id != "media_danas" or self.title != other.title
                or len(self.words) < 5 or len(other.body) < 600
                or not re.search(r"\bprikuplj\w* \d+ \w+ dinara\b", self.title)
                or _CORRECTION.search(self.body) or _CORRECTION.search(other.body)):
            return False
        # Заголовок со спикером внутри дословной перепечатки. Нельзя убрать
        # изменение суммы или условий, подмену получателя или даты распределения.
        for match in re.finditer(r"(?<=\. )[A-ZČĆŠŽĐ][a-zčćšžđ]{2,24}: ", self.raw):
            if match.start() < 150 or len(self.raw) - match.end() < 180:
                continue
            tail = self.raw[match.end():match.end()+120]
            for boundary in re.finditer(r" [A-ZČĆŠŽĐ]", tail):
                phrase = tail[:boundary.start()]
                insert = _clean(phrase)
                if (len(phrase) < 25 or re.search(r"[.?!]", phrase) or _CHANGE.search(insert)
                        or re.search(r"\b(?:dinar|evr|podel|prikup|pomoc|rok|racun)", insert)):
                    continue
                rest = self.raw[match.end()+len(phrase):]
                if _clean(self.raw[:match.start()] + rest) == other.body:
                    return True
        return False

    def matches(self, other: Story) -> bool:
        a, b = self.item, other.item
        zone = ZoneInfo("Europe/Belgrade")
        shared = len(self.words & other.words)
        if (not shared or a.source_id == b.source_id or a.published_at is None
                or b.published_at is None or not _public_wire_source(a)
                or not _public_wire_source(b)
                or abs(a.published_at - b.published_at) > timedelta(hours=4)
                or a.published_at.astimezone(zone).date() != b.published_at.astimezone(zone).date()
                or _CORRECTION.search(self.title) or _CORRECTION.search(other.title)):
            return False
        if self.family_custom and self.family_custom == other.family_custom:
            return True
        if self.school_access or other.school_access:
            return (self.school_access == other.school_access and shared >= 4
                    and abs(a.published_at - b.published_at) <= timedelta(hours=1)
                    and self.numbers == other.numbers
                    and self.details[:3] == other.details[:3]
                    and event_dates(self.raw, a.published_at.year)
                    == event_dates(other.raw, b.published_at.year)
                    and len(self.terms & other.terms) >= max(
                        60, .90 * min(len(self.terms), len(other.terms))))
        if (shared >= 4 and film_portrait(self.title, self.body)
                and film_portrait(other.title, other.body)):
            # У двух интервью могут совпасть и актёр, и фильм. Требуем одинаковую
            # прямую речь о прототипе и его имя в обоих заголовках.
            for left, right in ((self, other), (other, self)):
                for quote in re.findall(r"[„«“\"]([^„“”«»\"]{75,350})[“”»\"]", left.raw[:1800]):
                    phrase = _clean(quote)
                    if (phrase.startswith(("igrao sam srpsk", "igrala sam srpsk"))
                            and len(phrase.split()) >= 14
                            and f" {phrase} " in f" {right.body[:1800]} "
                            and len(_roots(phrase) & self.words & other.words) >= 2):
                        return True
        if self._same_announcement(other) or other._same_announcement(self):
            return True
        if "goriv" in self.title and "goriv" in other.title:
            first = event_dates(self.raw, a.published_at.year)
            second = event_dates(other.raw, b.published_at.year)
            return (self.prices is not None and self.prices == other.prices
                    and not (first and second and first != second)
                    and clock_ranges(self.raw) == clock_ranges(other.raw)
                    and abs(a.published_at - b.published_at) <= timedelta(hours=1)
                    and not _CORRECTION.search(self.body) and not _CORRECTION.search(other.body)
                    and not (re.search(r"\bposkup", self.title) and "jeftin" in other.title
                             or re.search(r"\bposkup", other.title) and "jeftin" in self.title))
        if (shared < 3 or shared < .65 * min(len(self.words), len(other.words))
                or len(self.lead & other.lead) < max(28, .75 * max(len(self.lead), len(other.lead)))
                or len(self.terms & other.terms) < .87 * max(len(self.terms), len(other.terms))
                or self.details != other.details
                or _CORRECTION.search(self.body) or _CORRECTION.search(other.body)):
            return False
        # Разрешаем уточнение в одной версии. Замена значения или обмен местами
        # двух сумм, разные сроки и разные номера маршрутов остаются отдельно.
        short, long = sorted((self.numbers, other.numbers), key=len)
        if (short != [n for n in long if n in short]
                or (long and not short)
                or not set(_NUMBER.findall(_headline(a))) <= set(long)
                or not set(_NUMBER.findall(_headline(b))) <= set(long)):
            return False
        dates = event_dates(self.raw, a.published_at.year)
        other_dates = event_dates(other.raw, b.published_at.year)
        return dates == other_dates


def compatible(stories: Iterable[Story], extra: Story) -> bool:
    """Совпадение с каждым источником предотвращает объединения по цепочке."""
    return all(story.matches(extra) for story in stories)
