"""Проверка конкретной пары после широкого тематического поиска."""
from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import timedelta
from zoneinfo import ZoneInfo

from relocant_media.domain.dedup import EventCandidate
from relocant_media.domain.event_facts import conflicting_facts
from relocant_media.domain.media_triage import _clean, _roots, _topics

PUBLIC_MEDIA_HOSTS = {
    "media_danas": "danas.rs", "media_n1_srbija": "n1info.rs",
    "media_nova": "nova.rs", "media_rts": "rts.rs",
}

_CHANGE = re.compile(
    r"\b(?:ne\b|nije\b|nisu\b|bez\b|demant|opovrg|isprav|otkaz|otvor|zatvor|odloz|"
    r"povuc|ukida|obnov|produz|nastav|ponovo|izmen|promen|potvrd|zavrs|opet|prekid|"
    r"sutra\b|danas\b|juce\b|od\b|do\b|poskup|pojeft|smanj|povec|pala\b|poras|"
    r"ponedel|utorak|utork|sred[aeu]\b|cetvrt|petak|petk|subot|nedelj|"
    r"januar|februar|mart[au]?\b|april|maj[au]?\b|jun[au]?\b|jul[au]?\b|avgust|"
    r"septemb|oktob|novemb|decemb|dinar|evr[ao]|procenat|odsto)\w*")
_NOVA = re.compile(
    r"^.{0,720}?\bautor:\s.{1,180}?\d{1,2}:\d\d\s+\d+\s+Podeli vest:\s*"
    r"Postavi Nova\.rs za omiljeni Google izvor\s+(?:Više\s+)?", re.I | re.S)
_DANAS = re.compile(
    r"^(?:.{0,100}?\bFoto:?\s.{1,110}?|.{1,100}?/Danas)\s+\d+\s+komentara?\s+", re.I | re.S)
_RELATED = re.compile(
    r"\bPročitajte još:\s+(?:.{8,280}?\s+(?:Hronika|Društvo|Politika|Biznis|Sport|"
    r"Svet|Kultura|Showbiz)\s+\d{1,4}\s+){2}", re.S)


def article_text(source_id: str, body: str) -> str:
    """Убираем только известные элементы сайта. Оригинал для редакции не меняется."""
    if source_id == "media_nova":
        body = _NOVA.sub("", body)
        body = body.partition("Pratite nas na društvenim mrežama:")[0]
        body = _RELATED.sub(" ", body).replace("Podeli vest: Oglas", " ")
    if source_id == "media_danas":
        body = _DANAS.sub("", body)
        body = body.partition("Pratite nas na našoj Facebook i Instagram stranici")[0]
        body = re.sub(r", (?:javlja|prenosi) N1\s*\.", ".", body)
    return body.strip()


def _headline(row: EventCandidate) -> str:
    if row.source_id == "media_danas":
        return re.sub(r" - [^-]{1,60} - Dnevni list Danas\s*$", "", row.title)
    return row.title


def _facts(text: str) -> set[str]:
    # Сохраняем знак, единицу измерения и последовательности с десятичной частью.
    return {match.replace(" ", "") for match in
            re.findall(r"[+-]?\d+(?:[.,:]\d+)*(?: *[%€$°])?", text.replace("−", "-"))}


def _overlap(left: set[str], right: set[str], minimum: int, threshold: float) -> bool:
    common = len(left & right)
    return common >= minimum and common >= threshold * max(len(left), len(right))


def _shared_passage(left: str, right: str) -> bool:
    """Дословное совпадение длинного фрагмента защищает от схожих шаблонов."""
    def phrases(text: str) -> set[tuple[str, ...]]:
        words = text.split()
        return {tuple(words[i:i+24]) for i in range(len(words) - 23)}

    return bool(phrases(left) & phrases(right))


def same_media_copy(left: EventCandidate, right: EventCandidate, *, jev: bool = False) -> bool:
    """Jev может подтвердить пересказ. Новые условия всегда идут отдельно."""
    if (left.published_at is None or right.published_at is None
            or abs(left.published_at - right.published_at) > timedelta(hours=18)
            or left._is_source_revision or right._is_source_revision):
        return False
    zone = ZoneInfo("Europe/Belgrade")
    if left.published_at.astimezone(zone).date() != right.published_at.astimezone(zone).date():
        return False
    first, second = _headline(left), _headline(right)
    lead = article_text(left.source_id, left.body)
    other = article_text(right.source_id, right.body)
    lt, rt = _clean(first), _clean(second)
    lb, rb = _clean(lead), _clean(other)
    if not lt or not rt or min(len(lb.split()), len(rb.split())) < 4:
        return False
    a, b = lt + " " + lb, rt + " " + rb
    if (set(_CHANGE.findall(a)) != set(_CHANGE.findall(b))
            or _facts(first + "\n" + lead) != _facts(second + "\n" + other)
            or re.findall(r"\d+", a) != re.findall(r"\d+", b)):
        return False
    if (lt, lb) == (rt, rb):
        return True
    if conflicting_facts(first + "\n" + lead, second + "\n" + other,
                         left.published_at.year, right.published_at.year):
        return False
    if not _overlap(_roots(lt), _roots(rt), 2, 0.40 if jev else 0.50):
        return False
    if lb == rb:
        return True
    # Только прямое сравнение с представителем. Одна лишь общая тема,
    # имена участников или совпадение заголовка недостаточны.
    if jev:
        return _overlap(_roots(lb), _roots(rb), 6, 0.65)
    return (_overlap(_roots(lb), _roots(rb), 6, 0.85)
            and _shared_passage(lb, rb))


def media_copies(items: Iterable[EventCandidate]) -> dict[int, int]:
    """Вход уже упорядочен по сроку. Вторую копию никогда не делаем лидером."""
    rows = {row.raw_item_id: row for row in items}
    texts = {key: (_clean(_headline(row)), _clean(article_text(row.source_id, row.body)))
             for key, row in rows.items()}
    topics = _topics({key: (t, lead[:500]) for key, (t, lead) in texts.items()})
    exact: dict[tuple[str, str], int] = {}
    bodies: dict[str, int] = {}
    copies: dict[int, int] = {}
    for key, row in rows.items():
        signature = texts[key]
        for candidate in (exact.get(signature), bodies.get(signature[1]), topics[key]):
            if candidate is None or candidate == key:
                continue
            leader = copies.get(candidate, candidate)
            if same_media_copy(rows[leader], row):
                copies[key] = leader
                break
        else:
            exact[signature] = key
            bodies[signature[1]] = key
    return copies
