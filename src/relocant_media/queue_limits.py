"""Размер первичного разбора. Пакеты резерва и приём обращений имеют свои пределы."""

SMALL_PASS = 5
MIXED_PASS = 8
MAX_PRIMARY_ITEMS = 10


def primary_limit(*, submissions: bool, first_only: bool, probe: bool) -> int:
    if submissions or probe:
        return SMALL_PASS
    return MAX_PRIMARY_ITEMS if first_only else MIXED_PASS
