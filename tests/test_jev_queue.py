"""Предварительный отсев Jev и изоляция приватных полей."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from relocant_media.ai import jev_media
from relocant_media.domain.media_triage import MediaItem, rotate_media
from relocant_media.ops import jev_queue
from relocant_media.ops.editorial_cycle_observation import _triage_counts
from relocant_media.ops.jev_queue import MediaPanel
from relocant_media.ops.primary_cycle import run_cycle
from relocant_media.storage.models import EditorialRun, RawItem, Source
from relocant_media.storage.sqlite_schema import initialize_sqlite

NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)


def source():
    return Source(id="media_nova", url="https://nova.rs/", city="belgrade", ownership="media",
                  source_type="news_media", name="Nova", enabled=True,
                  auto_publish=True, high_risk=False, trust=1)


def article(i):
    return RawItem(id=i, source_id="media_nova", url=f"https://nova.rs/topic/{i}",
                   external_id=f"private-{i}", title=f"Naslov {i}",
                   body=f"Vest broj {i} user@domain.rs +38132145675 https://example.com",
                   published_at=NOW - timedelta(minutes=i), published_at_precision="instant",
                   ingested_at=NOW - timedelta(minutes=i))


def item(i, movable=True):
    return MediaItem(i, f"Vest broj {i}", f"Tema {i}", NOW + timedelta(hours=4, minutes=-i),
                     False, movable)


def test_negation_in_commentary_only_allows_confirmed_noise():
    panel = MediaPanel(assist=True, cached_only=True)
    rows = [
        ("Mišljenje komentatora", "Želi da ne bude u centru pažnje."),
        ("Ne prihvata predlog", "Mišljenje komentatora."),
        ("Mišljenje komentatora", "Prelaz ne radi."),
        ("Mišljenje komentatora", "Most ne bude otvoren."),
        ("Mišljenje komentatora", "Želi da ne bude u centru pažnje."),
        ("Mišljenje komentatora", "Želi da ne bude u centru pažnje."),
        ("Mišljenje komentatora", "Odlazak je otkazan."),
        ("Mišljenje komentatora", "Путници не могу да прођу."),
    ]
    for i, (title, lead) in enumerate(rows, 1):
        raw = article(i)
        raw.title, raw.body = title, lead
        panel.include(MediaItem(i, title, lead, item(i).deadline, False, i != 6), raw, source())
        digest = panel.items[i][0]
        panel.confirmed[digest] = panel.fingerprints[i]
        panel.flags[digest] = False
        if i == 5:
            panel.screening[digest] = None
        else:
            panel.noise.add(digest)
    assert panel.decisions(set()) == {1: ("jev_noise", None, False)}
    assert panel.stats["noise_candidates"] == 1
    assert not panel.decisions({1})


def test_scopes_and_switches(monkeypatch):
    monkeypatch.setenv("JEV_MEDIA_MODE", "assist")
    monkeypatch.setenv("JEV_ENABLED", "true")
    monkeypatch.setenv("EDITORIAL_ACTIONS_CHECKPOINT", "true")
    monkeypatch.setenv("RELOCANT_RUNTIME_PLATFORM", "server")
    assert MediaPanel.for_actions(queue_only=False) is None
    monkeypatch.setenv("RELOCANT_RUNTIME_PLATFORM", "github-actions")
    panel = MediaPanel.for_actions(queue_only=True)
    assert panel.cached_only
    monkeypatch.setenv("JEV_ENABLED", "false")
    assert MediaPanel.for_actions(queue_only=False) is None
    for name, value in (("id", "reader"), ("city", "other"), ("source_type", "private"),
                        ("url", "https://nova.rs.example"), ("ownership", "community"),
                        ("auto_publish", False), ("enabled", False), ("high_risk", True)):
        s = source()
        setattr(s, name, value)
        panel.include(item(1), article(1), s)
    for name, value in (("url", "https://nova.rs@evil.rs/"), ("url", "https://["),
                        ("canonical_url", "https://example.com"), ("source_id", "private")):
        raw = article(1)
        setattr(raw, name, value)
        panel.include(item(1), raw, source())
    assert not panel.items


def test_controls_and_contextual_repeats(monkeypatch):
    yes = {"scope_positive", "change_positive", "detour", "repeat_test1", "update_test2",
           "noise_statement", "politics_statement", "city_concert",
           "scope_0", "change_0", "action_0",
           "scope_1", "change_1", "action_1", "scope_2", "change_2", "city_2", "repeat_0"}

    def request(state, questions, *, model_id):
        return {"status": "ok", "model": model_id,
                "probabilities": {k: 0.95 if k in yes else 0.03 for k in questions}}

    monkeypatch.setattr(jev_media, "_request", request)
    assert jev_media.evaluate([{}] * 3)[1] == [True, False, True]
    yes.add("update_2")
    assert jev_media.evaluate([{}] * 3)[1] == [True, True, True]
    yes.add("noise_1")
    yes.remove("action_0")
    assert jev_media.evaluate([{}] * 3)[1] == [False, False, True]
    yes.remove("change_2")
    # Подтверждённое городское событие не обязано менять правила услуги.
    assert jev_media.evaluate([{}] * 3)[1] == [False, False, True]
    yes.remove("city_2")
    assert not any(jev_media.evaluate([{}] * 3)[1])
    yes.add("repeat_test2")
    info, flags = jev_media.evaluate([{}] * 3)
    assert info["status"] == "control_failed" and not flags
    assert info["controls_passed"] == 17 and info["failed_controls"] == 256
    yes.remove("repeat_test2")
    yes.update({"repeat_0", "update_0"})
    screening = {}
    info, _ = jev_media.evaluate([{}] * 3, screen=screening)
    assert info["controls_passed"] == 18
    assert info["updates_protected"] >= 2 and not screening


def test_political_signals_count_only_current_items_without_changing_decisions(monkeypatch):
    yes = {"scope_positive", "change_positive", "detour", "repeat_test1", "update_test2",
           "noise_statement", "politics_statement", "city_concert",
           "politics_0", "noise_0", "politics_1", "politics_2", "noise_2", "change_2",
           "politics_3", "noise_3", "politics_4", "noise_4", "update_0"}

    def request(state, questions, *, model_id):
        return {"status": "ok", "model": model_id,
                "probabilities": {k: 0.95 if k in yes else 0.03 for k in questions}}

    monkeypatch.setattr(jev_media, "_request", request)
    screening = {}
    result, _ = jev_media.evaluate([{}] * 5, screen=screening, history_size=1)
    assert result["politics_signals"] == 4
    assert result["politics_ambiguous"] == 1
    assert result["politics_changes"] == 1
    assert result["politics_updates"] == 0
    assert result["politics_marked"] == 2
    assert screening == {3: None, 4: None}
    yes.add("noise_1")
    screening.clear()
    result, _ = jev_media.evaluate([{}] * 5, screen=screening, history_size=1)
    assert result["politics_updates"] == 1
    assert result["politics_ambiguous"] == 0
    assert screening == {3: None, 4: None}


def test_noise_counters_exclude_archive_rhetoric_and_protected_news(monkeypatch):
    yes = {"scope_positive", "change_positive", "detour", "repeat_test1", "update_test2",
           "noise_statement", "politics_statement", "city_concert",
           "update_0", "action_2", "scope_3", "politics_4"}
    yes.update({"noise_" + str(k) for k in range(6)})

    def request(state, questions, *, model_id):
        assert "street hazard" in questions["action_2"]["instructions"]
        assert "poll" in questions["politics_4"]["instructions"]
        assert "lifestyle" in questions["noise_5"]["instructions"]
        return {"status": "ok", "model": model_id,
                "probabilities": {k: 0.99 if k in yes else 0.01 for k in questions}}

    monkeypatch.setattr(jev_media, "_request", request)
    screen, noise = {}, set()
    result, _ = jev_media.evaluate([{}] * 6, history_size=1, screen=screen, noise=noise)
    assert screen == {4: None} and noise == {5}
    public = _triage_counts({"jev_media": {"stats": result}}, [])["jev_media"]
    assert public["noise_signals"] == 4
    assert public["noise_marked"] == public["noise_updates"] == 1
    assert public["noise_changes"] == public["noise_scope"] == 1


def test_previous_criteria_cannot_apply_a_cached_screen(outcomes):
    old = history()
    data = old["jev_media"]
    digest = data["versions"]["60"]
    data.update(version=3, stats={"status": "ok", "controls_passed": 18},
                screening={digest: None})
    panel = MediaPanel(assist=True, cached_only=True)
    panel.include(item(60), article(60), source())
    panel.restore([old], session=outcomes, now=NOW)
    assert not panel.flags and not panel.screening and not panel.decisions(set())


def history(good=True):
    panel = MediaPanel(assist=False, cached_only=True)
    for i in range(50, 70):
        panel.include(item(i), article(i), source())
    versions = {str(k): v[0] for k, v in panel.items.items()}
    signals = {v: i < 5 for i, v in enumerate(versions.values())}
    labels = {v: (i < 3 if good else i >= 5) for i, v in enumerate(versions.values())}
    return {"jev_media": {"signals": signals, "comparisons": labels,
                          "version": 4, "versions": versions}}


def test_early_screen_keeps_changes_and_rechecks_full_versions(monkeypatch, outcomes):
    yes = {"scope_positive", "change_positive", "detour", "repeat_test1", "update_test2",
           "noise_statement", "politics_statement", "city_concert", "repeat_0",
           "politics_2", "noise_2", "politics_3", "noise_3", "politics_4", "noise_4"}
    calls = []

    def request(state, questions, *, model_id):
        calls.append(len(state["news"]))
        return {"status": "ok", "model": model_id,
                "probabilities": {k: 0.99 if k in yes else 0.01 for k in questions}}

    monkeypatch.setattr(jev_media, "_request", request)
    pool = [{"raw_item_id": i} for i in range(1, 15)]

    def read(*, history=None, assist=True, changed=False, figures=False):
        panel = MediaPanel(assist=assist, cached_only=history is not None)
        for i in range(1, 15):
            raw = article(i)
            if i in (1, 2):
                raw.title = "Beogradski turnir"
                raw.body = "Rezultat 71" if i == 2 and figures else "Rezultat 70"
            if changed and i == 1:
                raw.body = "Izmenjen izveštaj"
            row = item(i, movable=i != 5)
            if i == 4:
                row = item(i, movable=True)
                row = MediaItem(i, "Ministar: novi zakon o boravku", "", row.deadline, False, True)
            panel.include(row, raw, source())
        panel.restore(history or [], session=outcomes)
        panel.score(pool)
        return panel

    def removed(panel):
        return set(panel.decisions(set()))

    panel = read()
    assert not panel.decisions({2, 3})
    assert removed(panel) == {2, 3}
    assert panel.stats["repeat_candidates"] == panel.stats["politics_candidates"] == 1
    assert removed(read(history=[{"jev_media": panel.record}])) == {2, 3}
    assert calls == [14]
    assert not removed(read(assist=False))
    assert removed(read(figures=True)) == {3}
    record = read().record
    assert removed(read(history=[{"jev_media": record}], changed=True)) == {3}
    record.pop("screened_fingerprints")
    assert not removed(read(history=[{"jev_media": record}]))
    yes.add("update_1")  # новые сведения о той же теме, включая заявление
    assert not removed(read())
    yes.remove("update_1")
    yes.add("politics_measure")
    assert not removed(read())
    public = _triage_counts({"jev_media": panel.record}, [])["jev_media"]
    assert public["politics_candidates"] == public["repeat_candidates"] == 1
    assert "screening" not in public and "held" not in public


@pytest.fixture
def outcomes(tmp_path):
    path = tmp_path / "quality.sqlite"
    initialize_sqlite(path)
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    with Session(engine) as session:
        session.add(source())
        session.flush()
        session.add_all([article(50), article(60)])
        session.flush()
        session.add_all([
            EditorialRun(raw_item_id=50, outcome={"status": "ready", "_package": {"id": 1}},
                         evidence={}),
            EditorialRun(raw_item_id=60, outcome={"status": "skipped"}, evidence={})])
        session.commit()
        yield session
    engine.dispose()


@pytest.mark.parametrize("kind", ["noise", "politics", "repeat"])
def test_useful_mark_blocks_only_its_own_rule_including_cached_versions(outcomes, kind):
    run = history()
    data = run["jev_media"]
    digest = data["versions"]["50"]
    partner = data["versions"]["60"]
    data.update(stats={"status": "ok", "controls_passed": 18}, screening={})
    if kind == "noise":
        data["noise"] = [digest]
    else:
        data["screening"][digest] = partner if kind == "repeat" else None
    panel = MediaPanel(assist=True, cached_only=True)
    panel.restore([run], session=outcomes)
    for i in (1, 2, 3, 4):
        panel.include(item(i), article(i), source())
        current = panel.items[i][0]
        panel.flags[current] = False
        panel.confirmed[current] = panel.fingerprints[i]
    panel.noise.add(panel.items[1][0])
    panel.screening[panel.items[2][0]] = None
    panel.screening[panel.items[3][0]] = panel.items[4][0]
    panel.items[4][1].update(panel.items[3][1])
    expected = {1: ("jev_noise", None, False), 2: ("jev_politics", None, False),
                3: ("jev_repeat", 4, False)}
    assert panel.decisions(set()) == {
        k: row for k, row in expected.items() if row[0] != "jev_" + kind}
    assert panel.stats["useful_marked"] == 1
    assert _triage_counts({"jev_media": panel.record}, [])["jev_media"][
        kind + "_quality_blocked"] == 1
    panel.stats["useful_held"] = 1
    assert not panel.decisions(set())


def test_queue_requires_editorial_results_and_unchanged_versions(outcomes):
    def check(run):
        panel = MediaPanel(assist=True, cached_only=True)
        panel.restore([run] * 4, session=outcomes)
        return panel

    run = history()
    assert check(run).stats["useful_high"] == 1
    run["jev_media"].update(stats={"status": "ok", "controls_passed": 18}, screening={},
                            noise=[run["jev_media"]["versions"]["50"]])
    assert check(run).stats["reviewed_marked"] == check(run).stats["useful_marked"] == 1
    run["jev_media"]["held"] = [run["jev_media"]["versions"]["50"]]
    assert check(run).stats["useful_held"] == 1
    other = outcomes.get(EditorialRun, 60)
    other.outcome = {"status": "blocked", "reason": "lifecycle_material_deadline_exceeded"}
    assert check(run).stats["reviewed_other"] == 0
    other.outcome = {**other.outcome, "_lifecycle_block": {
        "previous_status": "skipped", "previous_reason": "ranking_rejected"}}
    assert check(run).stats["reviewed_other"] == 1 and check(run).ready
    run["jev_media"]["version"] = 1
    assert check(run).stats["checked"] == 0
    run = history()
    outcomes.get(EditorialRun, 50).outcome = {"status": "skipped"}
    assert not check(run).ready
    outcomes.get(EditorialRun, 50).outcome = {"status": "blocked", "_lifecycle_block": {
        "previous_status": "skipped", "previous_reason": "ranking_rejected"}}
    assert check(run).stats["reviewed_high"] == 1 and not check(run).ready
    outcomes.get(EditorialRun, 50).outcome = {"status": "human_review"}
    assert not check(run).ready
    outcomes.get(EditorialRun, 50).delivery_status = "sent"
    assert check(run).ready
    outcomes.get(RawItem, 50).title = "Исправленный заголовок"
    assert not check(run).ready


@pytest.mark.parametrize("published", [True, False])
def test_jev_marks_archive_repeat_and_opinions_within_one_request(monkeypatch, outcomes, published):
    prior = outcomes.get(RawItem, 50)
    prior.title, prior.body = "Izbori opozicija zahteva ostavku predsednika", "Opozicija kritikuje"
    old = outcomes.get(EditorialRun, 50)
    if published:
        old.delivery_status = "sent"
    else:
        old.outcome = {"status": "blocked", "reason": "lifecycle_rejection_confirmed",
                       "_lifecycle_block": {"previous_reason": "ranking_rejected"}}
    outcomes.commit()
    pool = [{"raw_item_id": i} for i in range(1, 25)]
    calls = []

    def request(state, questions, *, model_id):
        calls.append(state["news"])
        assert len(state["news"]) == 24 and state["news"][0]["title"] == prior.title
        assert all(set(row) == {"title", "lead"} for row in state["news"])
        yes = {"scope_positive", "change_positive", "detour", "repeat_test1", "update_test2",
               "noise_statement", "politics_statement", "city_concert", "repeat_0", "noise_3"}
        scores = {k: 0.99 if k in yes else 0.01 for k in questions}
        scores.update(politics_2=0.86, noise_2=0.84, noise_4=0.99, action_4=0.93)
        return {"status": "ok", "model": model_id, "probabilities": scores}

    def run(history, assist=True):
        panel = MediaPanel(assist=assist, cached_only=bool(history))
        for i in range(1, 25):
            raw = article(i)
            if i == 1:
                raw.title, raw.body = prior.title, prior.body
            if i == 2:
                raw.title = "Opozicija: kritika vlasti"
            row = MediaItem(i, raw.title, raw.body, item(i).deadline, False, True)
            panel.include(row, raw, source())
        panel.restore(history, session=outcomes, now=NOW)
        panel.score(pool)
        return panel

    monkeypatch.setattr(jev_media, "_request", request)
    panel = run([])
    assert panel.decisions(set()) == {
        1: ("jev_repeat", 50, True), 2: ("jev_politics", None, False),
        3: ("jev_noise", None, False)}
    assert panel.stats["repeat_candidates"] == panel.stats["noise_candidates"] == 1
    assert panel.stats["politics_candidates"] == 1 and panel.stats["current_items"] == 23
    assert "Opozicija" not in json.dumps(panel.record)
    assert run([{"jev_media": panel.record}]).decisions(set()) == panel.decisions(set())
    assert len(calls) == 1
    assert not run([], assist=False).decisions(set())
    prior.ingested_at = NOW - timedelta(days=3)
    outcomes.commit()
    assert not run([{"jev_media": panel.record}]).past


@pytest.mark.parametrize("assist,good", [(True, True), (True, False), (False, True)])
def test_unique_decisions_cache_freshness_and_fallback_order(assist, good, monkeypatch, outcomes):
    panel = MediaPanel(assist=assist, cached_only=False)
    panel.restore([history(good)] * 4, session=outcomes)
    assert panel.stats["checked"] == 20
    assert panel.ready == (assist and good)
    for i in range(1, 5):
        panel.include(item(i, movable=i != 1), article(i), source())
    monkeypatch.setattr(jev_queue, "evaluate", lambda rows, **kwargs: (
        {"status": "ok"}, [False, False, True, False]))
    pool = [{"raw_item_id": i} for i in range(1, 5)]
    panel.score(pool)
    assert panel.fallback_order(pool) == (
        [pool[0], pool[2], pool[1], pool[3]] if assist and good else pool)
    assert panel.fallback_order(pool[::-1]) == pool[::-1]
    panel.compare({"status": "fallback"})
    assert "comparisons" not in panel.record
    panel.compare({"status": "ranked", "selected_ids": [2, 3], "deferred_ids": [1, 4]})
    assert panel.stats["matched"] == panel.stats["overlooked"] == 1
    assert "Vest" not in json.dumps(panel.record)
    cached = MediaPanel(assist=True, cached_only=True)
    cached.restore([{"jev_media": panel.record}, history(good)], session=outcomes)
    assert cached.stats["checked"] == 24
    cached.include(item(3), article(3), source())
    cached.score([])
    assert cached.stats["cached"] == 1 and "signals" not in cached.record
    changed = article(3)
    changed.body = "Izmena"
    cached.include(item(3), changed, source())
    assert 3 not in cached.preferred()


def test_extra_rotation_obeys_deadline_and_does_not_remove_unseen():
    rows = [item(1), item(2), item(3)]
    run = {"batch_preselection": {"status": "ranked", "deferred_ids": [2]}}
    assert not rotate_media(rows, [2], [run], preferred={1})[0]
    assert not rotate_media(rows, [2], [], preferred={3})[0]
    assert rotate_media(rows, [2], [run], preferred={3})[0] == {2: 3}
    assert not rotate_media([item(2, False), item(3)], [2], [run], preferred={3})[0]


@pytest.mark.parametrize("mode", ["ok", "failure", "cached_only"])
def test_full_cycle_sees_beyond_thirty_and_never_relies_on_jev(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("JEV_MEDIA_MODE", "assist")
    monkeypatch.setenv("JEV_ENABLED", "true")
    monkeypatch.setenv("RELOCANT_RUNTIME_PLATFORM", "github-actions")
    monkeypatch.setenv("EDITORIAL_ACTIONS_CHECKPOINT", "true")
    calls = []

    def evaluate(rows, **kwargs):
        calls.append(rows)
        if mode == "failure":
            raise ValueError("private")
        return {"status": "ok"}, [True] * len(rows)

    monkeypatch.setattr(jev_queue, "evaluate", evaluate)
    path = tmp_path / "queue.sqlite"
    initialize_sqlite(path)
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        with Session(engine) as session:
            session.add(source())
            session.flush()
            session.add_all(article(i) for i in range(1, 51))
            session.commit()
        pool_ids = []

        def choose(pool, size):
            pool_ids.extend(row["raw_item_id"] for row in pool)
            return pool[:size], {"status": "ranked", "selected_ids": pool_ids[:size],
                                 "deferred_ids": pool_ids[size:]}

        queue = mode == "cached_only"
        report = run_cycle(
            engine, city="belgrade", output=tmp_path / "cycle", now=NOW,
            ingest=lambda: {"queue_only": queue, "failures": 0, "raw_items_written": 0},
            process=lambda key: {"status": "skipped"}, preselect=choose, limit=8,
            close_window=not queue, newest_first=True, freshness_timezone="Europe/Belgrade",
            first_attempt_deadlines=lambda: {i: item(i).deadline for i in range(1, 51)},
        )
        assert len(pool_ids) == 30
        assert report["processed_raw_item_ids"] == pool_ids[:8]
        assert report["media_triage"]["screened"] == 50
        panel = report["jev_media"]
        assert panel["stats"]["eligible"] == 50
        if queue:
            assert not calls and panel["stats"]["status"] == "cached_only"
        else:
            assert len(calls) == 1 and len(calls[0]) == 24
            assert any(int(x["title"].split()[1]) not in pool_ids for x in calls[0])
            assert all(set(r) == {"title", "lead"} for r in calls[0])
            assert not any(token in json.dumps(calls) for token in ("http", "@", "381", "private"))
            if mode == "failure":
                assert panel["stats"]["status"] == "unavailable"
            else:
                assert panel["stats"]["compared"] == 20
                assert len(panel["reviews"]) == 8
        public = json.dumps(_triage_counts(report, []))
        assert not any(k in public for k in ("reviews", "signals", "private", "Vest"))
    finally:
        engine.dispose()
