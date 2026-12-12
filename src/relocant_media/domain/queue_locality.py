"""Общий признак местности для порядка очереди и её отчёта."""

import re
from collections.abc import Callable
from typing import Literal

from relocant_media.domain.attention import normalize

QueueScope = Literal["local", "outside", "unknown"]


def queue_scope_matcher(
    city_names: tuple[str, ...], outside_phrases: tuple[str, ...],
) -> Callable[[str, str], QueueScope]:
    names = "|".join(re.escape(value) for name in city_names if (value := normalize(name)))
    places = re.compile(
        rf"(?<!\w)(?:{names})(?:[aeiu]|om|[аеёиуы]|ом)?(?!\w)",
    ) if names else None
    outside_headlines = tuple(
        f" {value} " for phrase in outside_phrases if (value := normalize(phrase))
    )

    def match(title: str, lead: str) -> QueueScope:
        headline = f" {normalize(title)} "
        local = places is not None and bool(places.search(normalize(f"{title}\n{lead}")))
        outside = any(phrase in headline for phrase in outside_headlines)
        if local == outside:
            return "unknown"
        return "local" if local else "outside"

    return match
