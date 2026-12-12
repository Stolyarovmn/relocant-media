"""Сравнить сетевые проверки PR с той же проверкой базовой ревизии."""

import argparse
import json
import re
from pathlib import Path
from typing import Any

_SOURCE_ID = re.compile(r"[a-zA-Z0-9_.:-]{1,96}")
_DEGRADED = frozenset({"error", "partial", "transport_error"})
_ONLINE_STATUSES = _DEGRADED | {"ok", "empty", "disabled", "planned"}


def _rows(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if report.get("online") is not True or not isinstance(report.get("sources"), list):
        raise ValueError("Нужен отчёт сетевой проверки источников")
    rows = {}
    for row in report["sources"]:
        source_id = row.get("id") if isinstance(row, dict) else None
        if (not isinstance(source_id, str) or not _SOURCE_ID.fullmatch(source_id)
                or source_id in rows or row.get("status") not in _ONLINE_STATUSES):
            raise ValueError("Некорректная строка отчёта проверки источников")
        rows[source_id] = row
    return rows


def _failure_signature(row: dict[str, Any]) -> tuple[str, ...] | None:
    items = row.get("item_failures", [])
    if not isinstance(items, list) or any(
        not isinstance(item, dict) or not all(
            isinstance(item.get(key), str) and item[key]
            for key in ("url", "error_type", "error_message")
        ) for item in items
    ):
        return None
    status = row["status"]
    fields = [row.get(key) for key in ("url", "strategy", "type")]
    if status == "partial":
        if not items:
            return None
    else:
        fields.extend((row.get("error_type"), row.get("error_message")))
    if not all(isinstance(field, str) and field for field in fields):
        return None
    return (status, *fields, *sorted(json.dumps(item, sort_keys=True) for item in items))


def baseline_targets(head: dict[str, Any], changed: set[str]) -> tuple[str, ...]:
    """Только проблемные источники, чья конфигурация не изменялась в PR."""
    return tuple(
        source_id for source_id, row in _rows(head).items()
        if source_id not in changed and row["status"] in _DEGRADED
    )


def compare_health(
    head: dict[str, Any], baseline: dict[str, Any] | None, changed: set[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    current = _rows(head)
    previous = _rows(baseline) if baseline is not None else {}
    inherited, blocked = [], []
    for source_id, row in current.items():
        if row["status"] not in _DEGRADED:
            continue
        old = previous.get(source_id)
        if (source_id not in changed and old is not None and old["status"] in _DEGRADED
                and (signature := _failure_signature(row)) is not None
                and signature == _failure_signature(old)):
            inherited.append(source_id)
        else:
            blocked.append(source_id)
    return tuple(inherited), tuple(blocked)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--head", required=True, type=Path)
    parser.add_argument("--changed-ids", required=True, type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--list-baseline-targets", action="store_true")
    args = parser.parse_args()
    head = json.loads(args.head.read_text(encoding="utf-8"))
    changed = set(args.changed_ids.read_text(encoding="utf-8").splitlines())
    if args.list_baseline_targets:
        for source_id in baseline_targets(head, changed):
            print(source_id)
        return
    baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
    inherited, blocked = compare_health(head, baseline, changed)
    print("## Сравнение источников с базовой ревизией PR")
    for source_id in inherited:
        print(f"- `{source_id}`: та же ошибка воспроизведена на базе, см. отчёт проверки.")
    for source_id in blocked:
        print(f"- `{source_id}`: ошибка изменённого источника или регрессия относительно базы.")
    if not inherited and not blocked:
        print("- Проблемы у зарегистрированных источников не обнаружены.")
    if blocked:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
