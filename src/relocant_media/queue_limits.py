"""Размер первичного разбора. Пакеты резерва и приём обращений имеют свои пределы."""

SMALL_PASS = 5
MIXED_PASS = 8
MAX_PRIMARY_ITEMS = 10


def primary_limit(*, submissions: bool, first_only: bool, probe: bool) -> int:
    if submissions:
        return SMALL_PASS
    # У проверки сравнение по-прежнему обязательно. При восьми местах
    # в обычной группе сравнения из десяти есть реальный выбор.
    return MAX_PRIMARY_ITEMS if first_only and not probe else MIXED_PASS
