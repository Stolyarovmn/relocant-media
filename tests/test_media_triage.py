"""Проверяем только порядок отбора на копии очереди, без вызовов моделей."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from test_queue_scan_cost import NOW, seed

from relocant_media.domain.media_triage import (
    MediaItem,
    can_defer_media,
    rotate_media,
    spread_deadline_group,
)
from relocant_media.ops.candidates_cli import select_candidates
from relocant_media.ops.editorial_cycle_observation import _triage_counts
from relocant_media.ops.primary_cycle import run_cycle
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services.material_lifecycle import before_attempt
from relocant_media.storage.models import RawItem
from relocant_media.storage.sqlite_schema import initialize_sqlite


def item(key, title, *, local=False, movable=True, lead=""):
    return MediaItem(key, title, lead, NOW + timedelta(hours=4), local, movable)


def test_voter_access_survives_political_label_while_speech_can_wait():
    speech = item(1, "Izbori: poruke kandidata", lead="Kandidat je glasao.")
    assert can_defer_media(speech, politics=True)
    for detail in ("Uputstvo za glasanje van biračkog mesta.",
                   "Премештена су бирачка места.", "Biračka mesta su premeštena."):
        change = item(2, speech.title, lead=speech.lead + " " + detail)
        assert not can_defer_media(change, politics=True)
        assert not can_defer_media(change, noise=True)


def history(ids, status="ranked"):
    return {"batch_preselection": {"status": status, "deferred_ids": ids}}


def test_shared_deadline_protects_local_preferred_and_earlier_slots():
    items = [
        item(1, "Rezultat", local=True), item(2, "Tema", movable=False),
        item(3, "Пензије"), item(4, "Sajam"), item(5, "Odložen nastup"),
        item(6, "Vest iz privrede"), item(7, "Nova sezona"),
        MediaItem(8, "Raniji rok", "", NOW + timedelta(hours=3), False, True),
        item(9, "Objava"), item(10, "Koncert"),
        item(11, "Predstavljanje novih naučnih radova na fakultetu"),
        item(12, "Predstavljanje novih naučnih radova na fakultetu"),
    ]
    group = {6, 7, 9, 10, 11, 12}
    swaps, fresh = spread_deadline_group(
        items, list(range(1, 10)), [history([1, 2, 3, 4, 5, 6, 7, 8])] * 2
        + [history([9, 10], "fallback")], group=group, target=5, preferred={4, 10})
    assert set(swaps) == {6, 7}
    assert fresh == {9, 10, 11}
    assert set(swaps.values()) == {10, 11}


@pytest.mark.parametrize("extra", [True, False])
def test_shared_deadline_rotates_before_last_hour_and_preserves_first_attempts(
        tmp_path, extra, monkeypatch):
    # 42 из 83 с общим сроком, девять уже попадали в сравнение.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW + timedelta(minutes=step * 10 + 1)

    monkeypatch.setattr("relocant_media.ops.primary_cycle.datetime", Clock)
    path = tmp_path / "spread.sqlite"
    initialize_sqlite(path)
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    deadlines = {i: NOW + timedelta(minutes=205 if i >= 42 else 315) for i in range(1, 84)}
    try:
        with Session(engine) as session:
            seed(session, 83, 0)
            for i in (1, 2):
                when = NOW - timedelta(minutes=15 * i)
                session.add(SchedulerRun(
                    task_key="editorial-primary:belgrade", task_type="editorial_primary",
                    city="belgrade", scheduled_for=when, started_at=when, finished_at=when,
                    status="partial", details={**history(list(range(42, 51))), "window": {
                        "since": (NOW - timedelta(days=1)).isoformat(), "until": when.isoformat()}},
                ))
            session.commit()

        windows = []
        started = []

        def process(key):
            started.append(key)
            # Во втором варианте проверяем пропуск до захвата материала.
            if extra:
                with Session(engine) as session:
                    assert before_attempt(session, key, now=Clock.now())
                    session.commit()
            return {"status": "skipped"}

        def choose(pool, size):
            ids = sorted(row["raw_item_id"] for row in pool)
            windows.append(set(ids))
            # Основная модель каждый раз предпочитает самые свежие.
            return ([next(row for row in pool if row["raw_item_id"] == i) for i in ids[:size]],
                    {"status": "ranked", "submitted_count": len(ids),
                     "selected_ids": ids[:size], "deferred_ids": ids[size:]})

        for step in (0, 1):
            report = run_cycle(
                engine, city="belgrade", output=tmp_path / str(step),
                now=NOW + timedelta(minutes=step * 10), refresh_until=True,
                ingest=lambda: {"failures": 0, "queue_only": extra},
                process=process,
                preselect=choose, extend_media=True, limit=8, newest_first=True,
                close_window=not extra, freshness_timezone="Europe/Belgrade",
                lifecycle_due=lambda: ([], set(started)),
                first_attempt_deadlines=lambda: {k: v for k, v in deadlines.items()
                                                 if k not in started},
            )
            assert report["status"] == "PRIMARY_PARTIAL", report
            stats = _triage_counts(report, [])["media_triage"]
            assert stats["deadline_group"] == 42 - step * 2
            assert stats["deadline_new"] >= stats["deadline_target"] == 8
            assert stats["deadline_ranked"] == stats["deadline_new"]
            assert len(windows[step]) == 30
            assert len(started) == len(set(started)) == 10 * (step + 1)
            unseen = set(range(51, 84)) - set().union(*windows[:step])
            assert len(windows[step] & unseen) >= 8
            assert set(started[-2:]) & unseen
            assert stats["deadline_started"] == (len(set(started[-2:]) & unseen) if extra else 0)
    finally:
        engine.dispose()


def test_coverage_grouping_and_updates():
    items = [
        item(1, "Sport"), item(2, "Sport"), item(3, "Sport"), item(4, "Sport"),
        item(5, "Isplata penzija u Beogradu počinje 15 decembra"),
        item(6, "Исплата пензија у Београду почиње 15 децембра"),
        item(7, "Isplata penzija u Beogradu počinje 16 decembra"),
        item(8, "Isplata penzija u Beogradu počinje 15 decembra - demanti"),
        item(9, "Ranije viđena vest"),
    ]
    previous = [history([1, 2, 3, 4])] * 2 + [history([9])]
    swaps, stats = rotate_media(items, [1, 2, 3, 4], previous)
    assert set(swaps.values()) == {5, 7, 8}
    assert stats == {"evaluated": 9, "topics": 8, "grouped": 2, "unseen": 4, "rotated": 3}
    assert set(rotate_media(items, [1, 2, 3, 4, 6], previous)[0].values()) == {7, 8}


def test_only_distinct_successful_comparisons_release_slots():
    items = [item(1, "Stara vest"), item(2, "Druga vest")]
    previous = [history([1, 1]), history([1], "fallback"), history([1], "gpt_waiting"),
                {}, {"batch_preselection": None}, history(["1"])]
    assert not rotate_media(items, [1], previous)[0]
    assert rotate_media(items, [1], previous + [history([1])])[0] == {1: 2}
    previous.append({"batch_preselection": {"full_review_ids": [2]}})
    assert not rotate_media(items, [1], previous + [history([1])])[0]


def test_new_local_service_before_ordinary_and_no_replacement_of_services():
    items = [
        item(1, "Rezultat", local=True), item(2, "Aleksandar", movable=False),
        item(3, "Isplata penzija u Beogradu"), item(4, "Druga vest"),
        item(5, "Премештена је амбуланта", lead="Дом здравља у Обреновцу"),
    ]
    previous = [history([1, 2, 3])] * 2
    assert rotate_media(items, [1, 2, 3], previous)[0] == {1: 5}
    assert not rotate_media(items[:-1], [1, 2, 3], previous)[0]
    items[0] = item(1, "Отказан меч", local=True)
    assert not rotate_media(items, [1, 2, 3], previous)[0]


def test_max_five_swaps_and_empty_vectors():
    items = [item(key, str(key)) for key in range(200)]
    window = list(range(30))
    swaps, stats = rotate_media(items, window, [history(window)] * 2)
    assert stats["evaluated"] == stats["topics"] == 200
    assert stats["rotated"] == 5
    assert set(swaps.values()) == set(range(30, 35))
    assert len({swaps.get(key, key) for key in window}) == 30


def test_prioritize_more_frequent_cause_without_waiting_for_gemini():
    match = "Pobeda košarkaša na međunarodnom turniru"
    items = [item(1, match), item(2, match), item(3, match),
             item(4, "Председник: Опозиција критикује владу"),
             item(5, "Samostalna izložba u Beogradu", local=True)]
    swaps, stats = rotate_media(items, [1, 2, 3, 4], [])
    assert swaps == {3: 5} and stats["similar_slots"] == 2
    assert stats["similar_replaced"] == stats["statement_slots"] == 1
    second = [*items[:2], *items[3:], item(6, "Ministar poručio da su izbori važni")]
    swaps, stats = rotate_media(second, [1, 2, 4, 6], [])
    assert swaps == {6: 5} and stats["statement_slots"] == 2
    assert stats["statement_replaced"] == stats["similar_slots"] == 1
    # Остаётся один источник даже при повторных откладываниях.
    more = [*items, item(7, "Rezultat plivača"), item(8, "Vesti"), item(9, "Dan muzeja")]
    assert 1 not in rotate_media(more, [1, 2, 3, 4], [history([1])] * 2)[0]


def test_priority_preserves_measures_new_figures_and_urgent_or_preferred_slots():
    title = "Pobeda košarkaša na međunarodnom turniru"
    items = [item(1, title, lead="Rezultat 82"), item(2, title, lead="Rezultat 83"),
             item(3, "Ministar: kritika opozicije", lead="Usvojen zakon o boravku stranaca"),
             item(4, "Председник: нова тарифа за превоз"),
             item(5, "Poslanik: odgovor", movable=False),
             item(6, "Premijer: opozicija se oglasila"),
             item(7, "Lokalni sajam u Beogradu")]
    assert not rotate_media(items, [1, 2, 3, 4, 5, 6], [], preferred={6})[0]
    later = MediaItem(8, "Najava sezone", "", NOW + timedelta(hours=5), False, True)
    assert not rotate_media([items[5], later], [6], [])[0]


@pytest.mark.parametrize("mode", ["normal", "queue_only", "small", "stale", "urgent"])
def test_real_selector_uses_one_history_read_only_on_full_pass(tmp_path, mode):
    path = tmp_path / "media.db"
    initialize_sqlite(path)
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        with Session(engine) as session:
            seed(session, 40, 0)
            deadlines = {i: NOW + timedelta(hours=3, minutes=41 - i) for i in range(1, 41)}
            for i in range(1, 41):
                row = session.get(RawItem, i)
                row.title = f"Rezultat sportskog turnira {i} u Beogradu"
                row.body = f"Detalji takmičenja {i}. " * 15
                row.url = f"https://example.test/sport/{i}"
            session.get(RawItem, 36).title = "Isplata penzija u Beogradu"
            if mode == "urgent":
                deadlines[2] = NOW + timedelta(minutes=90)
            for i in (1, 2):
                when = NOW - timedelta(minutes=20 * i, hours=6 if mode == "stale" else 0)
                session.add(SchedulerRun(
                    task_key="editorial-primary:belgrade", task_type="editorial_primary",
                    city="belgrade", scheduled_for=when, started_at=when, finished_at=when,
                    status="success", details=history([2]),
                ))
            session.commit()
            reads = []

            @event.listens_for(engine, "before_cursor_execute")
            def count(conn, cursor, statement, params, context, many):
                if "FROM scheduler_run" in statement:
                    reads.append(1)

            stats = {}
            result = select_candidates(
                session, city="belgrade", since=NOW - timedelta(days=1), until=NOW,
                limit=30, newest_first=True, freshness_timezone="Europe/Belgrade",
                locality_aliases=("Beograd",), first_attempt_deadlines=deadlines,
                prioritize_expiring=True, expanded_pass=mode != "small",
                queue_only=mode == "queue_only", media_triage=stats,
            )
            ids = [item["raw_item_id"] for item in result["candidates"]]
            assert len(set(ids)) == len(ids) == 30
            assert (36 in ids) == (mode == "normal")
            assert (2 in ids) == (mode != "normal")
            assert len(reads) == int(mode not in {"small", "queue_only"})
            if reads:
                assert stats["screened"] == 40
                assert stats["evaluated"] == 40
                assert stats["rotated"] == int(mode == "normal")
            assert not session.new and not session.dirty and not session.deleted
    finally:
        engine.dispose()
