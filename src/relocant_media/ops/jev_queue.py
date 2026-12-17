"""Оценка открытых СМИ до полного разбора. Изменяется только порядок попыток."""

import hashlib
import os
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from relocant_media.ai.jev import jev_enabled
from relocant_media.ai.jev_media import MAX_ITEMS, _excerpt, evaluate
from relocant_media.domain.media_triage import MediaItem, can_defer_media
from relocant_media.queue_limits import MAX_PRIMARY_ITEMS
from relocant_media.storage.models import EditorialRun, RawItem, Source

_HOSTS = {
    "media_danas": "danas.rs", "media_n1_srbija": "n1info.rs",
    "media_nova": "nova.rs", "media_rts": "rts.rs",
}
_VERSION = 2


def _fingerprint(source: str, key: int, title: str, lead: str) -> str:
    return hashlib.sha256(f"{source}\0{key}\0{title}\0{lead}".encode()).hexdigest()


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
        self.deferrable: set[int] = set()
        self.screening: dict[str, str | None] = {}
        self.held: set[str] = set()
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
        fingerprint = _fingerprint(source.id, row.key, title, lead)
        if row.movable and not row.local:
            self.movable[row.key] = row.deadline
            if can_defer_media(row):
                self.deferrable.add(row.key)
        self.items[row.key] = fingerprint, {"title": title, "lead": lead}

    def restore(self, history: list[dict[str, Any]], *, session: Session) -> None:
        # Используем только первые независимые сравнения уникальных версий.
        high = low = hit = missed = 0
        versions: dict[int, str] = {}
        for run in reversed(history):
            panel = run.get("jev_media")
            if not isinstance(panel, dict) or panel.get("version") != _VERSION:
                continue
            signals = _read_flags(panel.get("signals"))
            self.flags.update(signals)
            checks = panel.get("screening")
            stats = panel.get("stats")
            if (isinstance(checks, dict) and len(checks) <= MAX_ITEMS
                    and isinstance(stats, dict) and stats.get("status") == "ok"
                    and stats.get("controls_passed") == 18):
                for digest, partner in checks.items():
                    if digest in signals and (partner is None or (
                            isinstance(partner, str) and partner in signals and partner != digest)):
                        self.screening[digest] = partner
            held = panel.get("held")
            if isinstance(held, list) and len(held) <= MAX_PRIMARY_ITEMS:
                self.held.update(v for v in held if isinstance(v, str) and v in self.flags)
            keys = panel.get("versions")
            if isinstance(keys, dict) and len(keys) <= MAX_ITEMS:
                for raw_id, digest in keys.items():
                    if (isinstance(raw_id, str) and re.fullmatch("[1-9][0-9]{0,17}", raw_id)
                            and isinstance(digest, str) and digest in signals):
                        versions[int(raw_id)] = digest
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
        # Сравнение списка не подтверждает ценность новости. Сверяем также
        # реальные решения Gemini и GPT, включая более поздние проходы.
        reviewed = [0, 0]
        useful = [0, 0]
        reviewed_held = useful_held = 0
        if versions:
            rows = session.execute(select(
                RawItem.id, RawItem.source_id, RawItem.title, RawItem.body,
                EditorialRun.outcome, EditorialRun.delivery_status,
            ).join(EditorialRun, EditorialRun.raw_item_id == RawItem.id).where(
                RawItem.id.in_(list(versions)), RawItem.source_id.in_(list(_HOSTS))))
            for item_id, source, title, body, outcome, delivery in rows:
                if (type(item_id) is not int or not isinstance(source, str)
                        or not isinstance(title, str) or not isinstance(body, str)):
                    continue
                digest = _fingerprint(source, item_id, _excerpt(title, 160), _excerpt(body, 280))
                if versions.get(item_id) != digest or not isinstance(outcome, dict):
                    continue
                passed = delivery == "sent" or (
                    outcome.get("status") in ("ready", "human_review")
                    and isinstance(outcome.get("_package"), dict) and bool(outcome["_package"]))
                # Закрытие по сроку или по правилам публикации меняет статус
                # карточки. Учитываем только явно сохранённый исходный отказ.
                block = outcome.get("_lifecycle_block")
                declined = outcome.get("status") == "skipped" or (
                    outcome.get("status") == "blocked" and isinstance(block, dict)
                    and block.get("previous_status") == "skipped"
                    and block.get("previous_reason") in (
                        "ranking_rejected", "gpt_ranking_rejected"))
                if not passed and not declined:
                    continue
                group = int(self.flags[digest])
                reviewed[group] += 1
                useful[group] += int(passed)
                if digest in self.held:
                    reviewed_held += 1
                    useful_held += int(passed)
        self.ready = (self.ready and useful[1] >= 1 and reviewed[0] >= 1
                      and useful[1] * reviewed[0] > useful[0] * reviewed[1])
        self.stats.update(criteria=_VERSION, reviewed_high=reviewed[1], useful_high=useful[1],
                          reviewed_held=reviewed_held, useful_held=useful_held,
                          reviewed_other=reviewed[0], useful_other=useful[0],
                          checked=high + low, flagged=high, hits=hit, missed=missed,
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
        # Основная часть пакета проверяется до первого обращения к Gemini.
        # Четыре места оставляем за пределами текущего сравнения.
        inside = {row["raw_item_id"] for row in pool}
        reserved = [k for k in fresh if k not in inside][:4]
        window = sorted((k for k in fresh if k in inside), key=lambda k: k not in self.deferrable)
        selected = set(list(dict.fromkeys([*reserved, *window, *fresh]))[:MAX_ITEMS])
        keys = [k for k in fresh if k in selected]
        try:
            screening: dict[int, int | None] = {}
            stats, flags = evaluate([self.items[key][1] for key in keys], screen=screening)
            self.stats.update(stats)
            if stats["status"] != "ok" or len(flags) != len(keys):
                self.ready = False
                self.stats["ready"] = 0
                return
            signals = {self.items[k][0]: flag for k, flag in zip(keys, flags, strict=True)}
            self.record["signals"] = signals
            self.record["versions"] = {str(k): self.items[k][0] for k in keys}
            self.flags.update(signals)
            self.stats["positive"] = sum(flags)
            if stats.get("controls_passed") == 18:
                checks = {self.items[keys[i]][0]: self.items[keys[other]][0]
                          if other is not None else None for i, other in screening.items()}
                self.screening.update(checks)
                self.record["screening"] = checks
        except Exception:
            self.ready = False
            self.stats.update(status="unavailable", ready=0)

    def screen(self, pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Пропустить один дорогой отбор, без изменения статуса и срока новости."""
        if (not self.assist or self.stats.get("useful_held")
                or self.stats.get("status") not in ("ok", "empty", "cached_only")):
            return pool
        present = {self.items[k][0]: k for row in pool
                   if (k := row["raw_item_id"]) in self.items}
        candidates: list[tuple[str, str | None]] = []
        leaders = {v for v in self.screening.values() if v in present}
        for digest, key in present.items():
            if (key not in self.deferrable or digest not in self.screening or digest in self.held
                    or digest in leaders or self.flags.get(digest) is not False):
                continue
            partner = self.screening[digest]
            if partner is not None:
                if partner not in present:
                    continue
                # При новых числах даже уверенное решение о повторе требует проверки.
                def numbers(i: int) -> list[str]:
                    return re.findall(r"\d+", " ".join(self.items[i][1].values()))

                if numbers(key) != numbers(present[partner]):
                    continue
            candidates.append((digest, partner))
        repeats = sum(other is not None for _, other in candidates)
        self.stats.update(repeat_candidates=repeats, politics_candidates=len(candidates)-repeats)
        # Сначала освобождаем места, которых занято больше. Десятку не сокращаем.
        repeat_first = repeats * 2 >= len(candidates)
        candidates.sort(key=lambda pair: ((pair[1] is not None) == repeat_first,
                                          self.movable[present[pair[0]]]), reverse=True)
        slots = min(MAX_PRIMARY_ITEMS, max(0, len(pool) - MAX_PRIMARY_ITEMS))
        held = dict(candidates[:slots])
        if not held:
            return pool
        self.record["held"] = list(held)
        self.held.update(held)
        repeats = sum(other is not None for other in held.values())
        self.stats.update(repeat_held=repeats, politics_held=len(held)-repeats)
        skip = {present[d] for d in held}
        return [row for row in pool if row["raw_item_id"] not in skip]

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
