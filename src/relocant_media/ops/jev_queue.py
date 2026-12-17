"""Оценка открытых СМИ до полного разбора. Изменяется только порядок попыток."""

import hashlib
import os
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from relocant_media.ai.jev import jev_enabled
from relocant_media.ai.jev_media import MAX_ITEMS, _excerpt, evaluate
from relocant_media.domain.media_triage import MediaItem
from relocant_media.storage.models import RawItem, Source

_HOSTS = {
    "media_danas": "danas.rs", "media_n1_srbija": "n1info.rs",
    "media_nova": "nova.rs", "media_rts": "rts.rs",
}
_VERSION = 1


def _public(url: str, domain: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.netloc.lower() in (domain, "www." + domain)
    except ValueError:
        return False


def _read_flags(value: object) -> dict[str, bool]:
    if not isinstance(value, dict):
        return {}
    return {key: flag for key, flag in value.items()
            if isinstance(key, str) and re.fullmatch("[0-9a-f]{64}", key) and type(flag) is bool}


class MediaPanel:
    """В журнал попадают только отпечатки, бинарные оценки и агрегаты."""

    def __init__(self, *, assist: bool, cached_only: bool) -> None:
        self.assist = assist
        self.cached_only = cached_only
        self.items: dict[int, tuple[str, dict[str, str]]] = {}
        self.movable: dict[int, datetime] = {}
        self.flags: dict[str, bool] = {}
        self.labelled: set[str] = set()
        self.stats: dict[str, Any] = {"status": "cached_only" if cached_only else "empty"}
        self.record: dict[str, Any] = {"version": _VERSION, "stats": self.stats}
        self.ready = False

    @classmethod
    def for_actions(cls, *, queue_only: bool) -> "MediaPanel | None":
        mode = os.getenv("JEV_MEDIA_MODE")
        if (mode not in ("observe", "assist") or not jev_enabled()
                or os.getenv("RELOCANT_RUNTIME_PLATFORM") != "github-actions"
                or os.getenv("EDITORIAL_ACTIONS_CHECKPOINT") != "true"):
            return None
        return cls(assist=mode == "assist", cached_only=queue_only)

    def include(self, row: MediaItem, item: RawItem, source: Source) -> None:
        domain = _HOSTS.get(source.id)
        if (not domain or item.source_id != source.id or item.id != row.key
                or source.city != "belgrade" or source.enabled is not True
                or source.ownership != "media" or source.source_type != "news_media"
                or source.auto_publish is not True or source.high_risk is not False
                or not _public(source.url, domain) or not _public(item.url, domain)
                or item.canonical_url and not _public(item.canonical_url, domain)):
            return
        title, lead = _excerpt(item.title, 160), _excerpt(item.body, 280)
        if not title or not lead:
            return
        fingerprint = hashlib.sha256(
            f"{source.id}\0{row.key}\0{title}\0{lead}".encode()).hexdigest()
        if row.movable and not row.local:
            self.movable[row.key] = row.deadline
        self.items[row.key] = fingerprint, {"title": title, "lead": lead}

    def restore(self, history: list[dict[str, Any]]) -> None:
        # Используем только первые независимые сравнения уникальных версий.
        high = low = hit = missed = 0
        for run in reversed(history):
            panel = run.get("jev_media")
            if not isinstance(panel, dict) or panel.get("version") != _VERSION:
                continue
            self.flags.update(_read_flags(panel.get("signals")))
            for key, selected in _read_flags(panel.get("comparisons")).items():
                if key in self.labelled or key not in self.flags:
                    continue
                self.labelled.add(key)
                if self.flags[key]:
                    high += 1
                    hit += selected
                else:
                    low += 1
                    missed += selected
        self.ready = (self.assist and high + low >= 20 and high >= 4 and low >= 4
                      and hit >= 2 and hit * low > missed * high)
        self.stats.update(checked=high + low, flagged=high, hits=hit, missed=missed,
                          ready=int(self.ready))

    def preferred(self) -> set[int]:
        if not self.ready:
            return set()
        return {key for key, (digest, _) in self.items.items() if self.flags.get(digest)}

    def score(self, pool: list[dict[str, Any]]) -> None:
        # История содержит только новые ответы. Повторное чтение не продлевает срок.
        fresh = [k for k, (digest, _) in self.items.items() if digest not in self.flags]
        self.stats.update(eligible=len(self.items), cached=len(self.items) - len(fresh))
        if not fresh or self.cached_only:
            return
        # До половины мест оставляем за пределами текущего сравнения.
        inside = {row["raw_item_id"] for row in pool}
        reserved = [k for k in fresh if k not in inside][:MAX_ITEMS // 2]
        window = [k for k in fresh if k in inside]
        selected = set(list(dict.fromkeys([*reserved, *window, *fresh]))[:MAX_ITEMS])
        keys = [k for k in fresh if k in selected]
        try:
            stats, flags = evaluate([self.items[key][1] for key in keys])
            self.stats.update(stats)
            if stats["status"] != "ok" or len(flags) != len(keys):
                self.ready = False
                self.stats["ready"] = 0
                return
            signals = {self.items[k][0]: flag for k, flag in zip(keys, flags, strict=True)}
            self.record["signals"] = signals
            self.flags.update(signals)
            self.stats["positive"] = sum(flags)
        except Exception:
            self.ready = False
            self.stats.update(status="unavailable", ready=0)

    def compare(self, batch: dict[str, Any]) -> None:
        if batch.get("status") != "ranked" or self.stats.get("promoted"):
            return
        chosen = set(batch["selected_ids"])
        labels = {digest: key in chosen for key in chosen.union(batch["deferred_ids"])
                  if key in self.items and (digest := self.items[key][0]) in self.flags
                  and digest not in self.labelled}
        self.record["comparisons"] = labels
        matched = sum(picked and self.flags[d] for d, picked in labels.items())
        self.stats.update(compared=len(labels), picked=sum(labels.values()),
                          matched=matched, overlooked=sum(labels.values()) - matched)

    def track_reviews(self, ids: list[int]) -> None:
        self.record["reviews"] = {
            str(key): self.flags[self.items[key][0]] for key in ids
            if key in self.items and self.items[key][0] in self.flags
        }

    def fallback_order(self, pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """При недоступности модели продвигаем одну тему в рамках обычных мест."""
        priority = self.preferred()
        result = pool.copy()
        for i, row in enumerate(pool):
            key = row["raw_item_id"]
            if key not in self.movable or key in priority:
                continue
            for j in range(i + 1, len(pool)):
                other = pool[j]["raw_item_id"]
                if (other in priority and other in self.movable
                        and self.movable[other] <= self.movable[key]):
                    result[i], result[j] = result[j], result[i]
                    self.stats["advanced"] = 1
                    return result
        return result
