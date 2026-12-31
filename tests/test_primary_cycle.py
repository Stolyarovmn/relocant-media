import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session
from test_editorial_integration import editorial_session as _editorial_session

from relocant_media.ai.batch_preselection import preselect_candidates
from relocant_media.ai.independent_reviews import _ask_review, _FactsResponse
from relocant_media.ai.provider import StructuredOutputError
from relocant_media.domain.city_profile import load_city_profile, load_queue_place_aliases
from relocant_media.ingestion.persistence import sync_source
from relocant_media.ops.actions_runtime import _queue_decision
from relocant_media.ops.primary_cycle import (
    _media_extension,
    _missed_early_media,
    _recent_gemini_failure,
    _recovery_pool,
    begin_window,
    run_cycle,
)
from relocant_media.ops.server_cycle import queue_priorities
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.services.material_lifecycle import lifecycle_state
from relocant_media.services.material_lifecycle_runtime import MaterialLifecycleRuntime
from relocant_media.sources.registry import load_source_file
from relocant_media.storage.models import EditorialRun, RawItem, Source
from relocant_media.storage.sqlite_schema import initialize_sqlite

editorial_session = _editorial_session
NOW = datetime(2026, 10, 20, 8, tzinfo=UTC)


@pytest.fixture(params=["postgresql", "sqlite"])
def queue(request, tmp_path):
    sqlite_engine = None
    if request.param == "sqlite":
        sqlite_engine = create_engine(f"sqlite:///{tmp_path / 'primary.sqlite3'}")
        initialize_sqlite(tmp_path / "primary.sqlite3")
        session = Session(sqlite_engine)
    else:
        session = request.getfixturevalue("editorial_session")
    session.execute(delete(SchedulerRun).where(SchedulerRun.task_type == "editorial_primary"))
    source = load_source_file(Path("cities/belgrade/sources/city_beograd_news.yaml"))
    sync_source(session, "belgrade", source)
    for index in range(12):
        session.add(RawItem(source_id=source.id, external_id=str(index),
                            url=f"https://example.test/{index}", title=f"Event {index}",
                            body=f"Separate news body {index}",
                            published_at=NOW - timedelta(hours=1)))
    session.commit()
    engine = session.get_bind()

    def process(raw_id):
        with Session(engine) as worker:
            worker.add(EditorialRun(raw_item_id=raw_id, outcome={"status": "skipped"},
                                    evidence={}, delivery_status="pending"))
            worker.commit()
        return {"transport": "fake", "raw_item_id": raw_id}

    yield engine, process
    if sqlite_engine is not None:
        session.close()
        sqlite_engine.dispose()


def ingest_ok():
    return {"failures": 0, "raw_items_written": 0, "review_required": 0}


def test_belgrade_road_notice_reaches_review_despite_national_volume_and_batch_rank(
    queue, tmp_path,
):
    engine, process = queue
    profile = load_city_profile("belgrade")
    with Session(engine) as session:
        official = session.scalar(select(RawItem).where(
            RawItem.source_id == "city_beograd_news", RawItem.external_id == "0",
        ))
        official.title = "Obustava saobraćaja u Geteovoj ulici"
        city_event = session.scalar(select(RawItem).where(
            RawItem.source_id == "city_beograd_news", RawItem.external_id == "1",
        ))
        city_event.title = "Nova izložba fotografija u Beogradu"
        city_event.body = "Kulturni centar predstavlja radove lokalnih fotografa."
        media = load_source_file(Path("cities/belgrade/sources/media_n1_srbija.yaml"))
        sync_source(session, "belgrade", media)
        for index in range(32):
            session.add(RawItem(source_id=media.id, external_id=f"national-{index}",
                                url=f"https://n1info.rs/vesti/topic-{index}/",
                                title=f"Vesti o svetu i diplomatiji: tema {index}",
                                body=f"Nacionalna vest {index} bez gradske teme.",
                                published_at=NOW - timedelta(minutes=20)))
        closure = RawItem(
            source_id=media.id, external_id="local-road", url="https://n1info.rs/vesti/local-road/",
            title="Na Zvezdari deo ulice zatvoren zbog bezbednosti",
            body="Saobraćajna policija zatvorila je deo ulice kod raskrsnice na Zvezdari.",
            published_at=NOW - timedelta(minutes=55),
        )
        session.add(closure)
        session.commit()
        official_id, closure_id, city_event_id = official.id, closure.id, city_event.id
        closure_url, city_event_url = closure.url, city_event.url

    class LowerLocalPriority:
        def generate_json(self, **request):
            rows = json.loads(request["prompt"])["candidates"]
            assert rows[0]["evidence"]["url"] == closure_url
            city_row = next(row for row in rows if row["evidence"]["url"] == city_event_url)
            ranked = [row for row in reversed(rows) if row != city_row] + [city_row]
            return json.dumps({"ranking": [row["candidate_number"] for row in ranked]})

    report = run_cycle(
        engine, city="belgrade", output=tmp_path / "local-road", now=NOW,
        ingest=ingest_ok, process=process, limit=3, newest_first=True,
        candidate_priorities=lambda: queue_priorities({}, (media.id,)),
        locality_aliases=profile.geography.city_aliases,
        local_place_aliases=load_queue_place_aliases("belgrade"),
        preselect=lambda items, limit: preselect_candidates(
            items, LowerLocalPriority(), profile=profile, limit=limit, now=NOW,
        ),
    )
    assert report["processed_raw_item_ids"] == [official_id, closure_id, city_event_id]
    assert report["batch_preselection"]["protected_ids"] == [official_id]
    assert report["batch_preselection"]["prioritized_local_road_closure_id"] == closure_id
    assert report["batch_preselection"]["prioritized_local_official_id"] == city_event_id
    assert report["remaining_count"] > 30


@pytest.mark.parametrize("age_hours", [2, 5])
def test_local_first_attempt_reaches_review_outside_model_window(queue, tmp_path, age_hours):
    engine, process = queue
    profile = load_city_profile("belgrade")
    with Session(engine) as session:
        official = session.scalar(select(RawItem).where(RawItem.external_id == "0"))
        assert official is not None
        official.title = "Obustava saobraćaja u Geteovoj ulici"
        official_id = official.id
        media = load_source_file(Path("cities/belgrade/sources/media_n1_srbija.yaml"))
        sync_source(session, "belgrade", media)
        for i in range(32):
            session.add(RawItem(
                source_id=official.source_id, external_id=f"official-{i}",
                url=f"https://beograd.rs/topic-{i}/", title=f"Gradska služba: tema {i}",
                body=f"Zvanično obaveštenje {i}.", published_at=NOW - timedelta(minutes=10),
                published_at_precision="instant", ingested_at=NOW - timedelta(minutes=9),
            ))
        inserted = [
            RawItem(source_id=media.id, external_id=f"media-{i}",
                    url=f"https://n1info.rs/media-{i}/", title=title, body=body,
                    published_at=NOW - timedelta(hours=age, minutes=5),
                    published_at_precision="instant", ingested_at=NOW - timedelta(hours=age))
            for i, (title, body, age) in enumerate([
                ("Radovi u Novom Sadu", "Radovi će uticati i na ljude u Beogradu.", 5),
                ("Rezultati konkursa u Beogradu", "Detalji ovogodišnjeg konkursa.", age_hours),
                ("U Beogradu otvorena nova galerija", "Svečano otvaranje centra.", 6),
                ("Promenjen radni raspored u Beogradu", "Nova odluka uprave.", 1),
            ])
        ]
        session.add_all(inserted)
        session.flush()
        outside_id, local_id, expired_id, fresh_id = [row.id for row in inserted]
        for row in inserted:
            lifecycle_state(session, row.id, now=row.ingested_at)
        session.commit()

    class ReverseOrder:
        def generate_json(self, **request):
            rows = json.loads(request["prompt"])["candidates"]
            return json.dumps({"ranking": [row["candidate_number"] for row in reversed(rows)]})

    provider = ReverseOrder()
    controller = MaterialLifecycleRuntime(engine, "belgrade", provider, now=NOW)
    deadlines = {}

    def lifecycle_due():
        sweep = controller.reconcile()
        deadlines.update(sweep.first_attempt_deadlines)
        return list(sweep.due_ids), set(sweep.excluded_ids)

    report = run_cycle(
        engine, city="belgrade", output=tmp_path / "local-deadline", now=NOW,
        ingest=ingest_ok, process=process, limit=3, newest_first=True,
        candidate_priorities=lambda: queue_priorities({}, (media.id,)),
        locality_aliases=profile.geography.city_aliases,
        outside_headline_phrases=("u Novom Sadu",),
        freshness_timezone=profile.timezone,
        lifecycle_due=lifecycle_due, first_attempt_deadlines=lambda: deadlines,
        preselect=lambda items, limit: preselect_candidates(
            items, provider, profile=profile, limit=limit, now=NOW,
        ),
    )
    assert report["batch_preselection"]["protected_ids"] == [official_id, local_id]
    assert report["batch_preselection"]["local_first_attempt_id"] == local_id
    assert ("local_deadline_first_attempt_id" in report["batch_preselection"]) == (age_hours == 5)
    assert report["processed_raw_item_ids"][:2] == [official_id, local_id]
    assert len(report["processed_raw_item_ids"]) == 3
    assert not {outside_id, expired_id, fresh_id} & set(report["processed_raw_item_ids"])


@pytest.mark.parametrize("second_local", [True, False])
def test_two_first_attempts_before_retries_even_beyond_shortlist(queue, tmp_path, second_local):
    engine, process = queue
    with Session(engine) as session:
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id).limit(3)))
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        rows = []
        for i, title in enumerate([
            "Radovi u Novom Sadu", "Prijave za studente", "Promene u Beogradu",
            "Izložba u Beogradu" if second_local else "Rezultati konkursa",
            "Izmena u Beogradu", "Već zatvoreno", "Ranije objavljeno",
        ]):
            rows.append(RawItem(
                source_id=media.id, external_id=f"older-{i}", url=f"https://nova.rs/old/{i}/",
                title=title, body=f"Detalji saopštenja {i}.", published_at_precision="instant",
                published_at=NOW - timedelta(hours=5), ingested_at=NOW - timedelta(hours=5)))
        session.add_all(rows)
        for i in range(35):
            session.add(RawItem(
                source_id=media.id, external_id=f"newer-{i}", url=f"https://nova.rs/new/{i}/",
                title=f"Novi rezultati {i}", body=f"Novosti sa takmičenja {i}.",
                published_at=NOW - timedelta(minutes=10), published_at_precision="instant"))
        session.flush()
        outside, other, local, second, held, expired, later = [r.id for r in rows]
        session.commit()
    deadlines = {key: NOW + timedelta(minutes=minutes) for key, minutes in (
        (outside, 3), (other, 25), (local, 15), (second, 80), (held, 5), (expired, 0),
        (later, 61))}
    called = []
    batch = []

    def process_with_quota(raw_id):
        called.append(raw_id)
        return process(raw_id) if len(called) <= 2 else {"status": "quota_deferred"}

    def preselect(pool, slots):
        batch.append(slots)
        return pool[:slots], {}

    report = run_cycle(
        engine, city="belgrade", output=tmp_path / "pressure", now=NOW,
        ingest=ingest_ok, process=process_with_quota, newest_first=True, preselect=preselect,
        lifecycle_due=lambda: (ids[:2], {expired}), deferred_items=lambda session: {held},
        first_attempt_deadlines=lambda: deadlines, reassessment_ids=lambda: ([ids[2]], []),
        freshness_timezone="Europe/Belgrade", locality_aliases=("Beograd",),
        outside_headline_phrases=("u Novom Sadu",),
    )
    expected = [local, second if second_local else other]
    assert called[:2] == expected
    assert report["processed_raw_item_ids"] == expected
    assert len(called) == len(set(called)) == 5 and set(ids[:2]) <= set(called)
    assert report["batch_preselection"]["full_review_ids"] == called
    assert batch == [1]
    assert report["queue_selection"] == {"fresh": 3, "retries_and_audits": 2, "reassessments": 0}
    assert report["quota_deferred_count"] == 3
    assert not {outside, expired, held, later} & set(called)
    assert report["batch_preselection"]["first_attempt_rescue_scope"] == (
        "local" if second_local else "media")
    assert report["first_attempts"]["urgent_local"] == (2 if second_local else 1)
    assert report["first_attempts"]["urgent_media"] == 1
    assert report["remaining_media_deadline_count"] == int(second_local)


def test_extra_deadline_preserves_private_and_transport_order(queue, tmp_path):
    engine, process = queue
    profile = load_city_profile("belgrade")
    with Session(engine) as session:
        tip, warning, retry = list(session.scalars(select(RawItem).order_by(RawItem.id).limit(3)))
        warning.title = "Obustava saobraćaja u Geteovoj ulici"
        media = load_source_file(Path("cities/belgrade/sources/media_n1_srbija.yaml"))
        sync_source(session, "belgrade", media)
        rows = [
            RawItem(source_id=media.id, external_id=str(i), url=f"https://n1info.rs/vesti/{i}/",
                    title=title, body=body, published_at=NOW - timedelta(hours=4),
                    published_at_precision="instant")
            for i, (title, body) in enumerate([
                ("Na Zvezdari deo ulice zatvoren zbog bezbednosti",
                 "Saobraćajna policija zatvorila je deo ulice kod raskrsnice na Zvezdari."),
                ("Statistika za ovu godinu", "Objavljene su nove procene."),
            ])
        ]
        session.add_all(rows)
        session.flush()
        priority, disruption, repeated = tip.id, warning.id, retry.id
        road, deadline = [r.id for r in rows]
        session.commit()

    def pick_road(pool, slots):
        assert slots == 1
        return [next(row for row in pool if row.get("local_road_closure"))], {}

    result = run_cycle(engine, city="belgrade", output=tmp_path / "mixed", now=NOW,
        ingest=ingest_ok, process=process, newest_first=True, preselect=pick_road,
        lifecycle_due=lambda: ([repeated], set()), priority_items=lambda: {priority},
        first_attempt_deadlines=lambda: {deadline: NOW + timedelta(minutes=30)},
        locality_aliases=profile.geography.city_aliases,
        local_place_aliases=load_queue_place_aliases("belgrade"),
        freshness_timezone=profile.timezone)
    assert result["processed_raw_item_ids"] == [priority, disruption, road, deadline, repeated]


@pytest.mark.parametrize("source_id", ["city_beograd_news", "cukarica_news"])
@pytest.mark.parametrize("outside", [False, True])
def test_city_source_deadline_without_city_name_is_not_a_locality_claim(
    queue, tmp_path, source_id, outside,
):
    engine, process = queue
    with Session(engine) as session:
        for name in (source_id, "media_nova"):
            sync_source(session, "belgrade",
                        load_source_file(Path(f"cities/belgrade/sources/{name}.yaml")))
        rows = [
            RawItem(source_id=name, external_id=f"urgent-{i}", title=title, body=body,
                    url=f"https://example.test/urgent/{i}", published_at=NOW - timedelta(hours=5),
                    published_at_precision="day" if i == 1 else "instant")
            for i, (name, title, body) in enumerate([
                ("media_nova", "Rezultati u Beogradu", "Konkurs za studente."),
                (source_id, "Radovi u Novom Sadu" if outside else "Nove prijave za učenike",
                 "Vest za Beograd" if outside else "Škole primaju prijave od sutra."),
                ("media_nova", "Izveštaj o rezultatima", "Rezultati ovogodišnjeg takmičenja."),
            ])
        ]
        session.add_all(rows)
        session.flush()
        local, official, media = [row.id for row in rows]
        session.commit()
    deadlines = {local: NOW + timedelta(minutes=50), official: NOW + timedelta(minutes=45),
                 media: NOW + timedelta(minutes=30)}
    report = run_cycle(
        engine, city="belgrade", output=tmp_path / "official", now=NOW,
        ingest=ingest_ok, process=process, limit=3, newest_first=True,
        preselect=lambda pool, n: (pool[:n], {}), first_attempt_deadlines=lambda: deadlines,
        locality_aliases=("Beograd",), outside_headline_phrases=("u Novom Sadu",),
        freshness_timezone="Europe/Belgrade",
    )
    assert report["processed_raw_item_ids"][:2] == [local, media if outside else official]
    assert report["first_attempts"]["urgent_local"] == 1
    assert report["first_attempts"]["urgent_city_source"] == int(not outside)
    assert report["batch_preselection"]["first_attempt_rescue_scope"] == (
        "media" if outside else "city_source")


@pytest.mark.parametrize("extra,age_hours,count,minutes,reason,shift", [
    (True, 1, 5, 10, "ranking_rejected", True),
    (False, 1, 5, 10, "ranking_rejected", True),
    (False, 1, 5, 32, "ranking_rejected", False),
    (True, 1, 5, 32, "ranking_rejected", True),
    (True, 4, 5, 10, "ranking_rejected", False),
    (False, 4, 5, 10, "ranking_rejected", False),
    (True, 1, 4, 10, "ranking_rejected", False),
    (True, 1, 5, 10, "event_already_reviewed", False),
    (False, 1, 5, 10, "event_already_reviewed", False),
])
def test_only_safe_rejection_audit_yields_to_first_attempts(
    queue, tmp_path, extra, age_hours, count, minutes, reason, shift,
):
    engine, process = queue
    with Session(engine) as session:
        retry, correction = session.scalars(select(RawItem.id).order_by(RawItem.id).limit(2))
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        rows = [RawItem(source_id=media.id, external_id=f"article-{i}", title=f"Vest {i}",
                        url=f"https://nova.rs/article/{i}/", body=f"Podaci za sektor {i}",
                        published_at=NOW - timedelta(hours=age_hours),
                        published_at_precision="instant") for i in range(count + 1)]
        session.add_all(rows)
        session.flush()
        audit, *urgent = [row.id for row in rows]
        session.add(EditorialRun(raw_item_id=audit, delivery_status="pending", evidence={},
                                 outcome={"status": "skipped", "reason": reason}))
        session.flush()
        state = lifecycle_state(session, audit, now=NOW - timedelta(hours=age_hours))
        assert state["next_action"] == "audit_rejection"
        session.commit()
    due = [retry, audit]
    deadlines = {key: NOW + timedelta(minutes=i + minutes) for i, key in enumerate(urgent)}

    def handle(raw_id):
        if raw_id in due:
            due.remove(raw_id)
            return {"raw_item_id": raw_id}
        return process(raw_id)

    result = run_cycle(engine, city="belgrade", output=tmp_path / "pressure", now=NOW,
        ingest=lambda: {**ingest_ok(), "queue_only": extra}, process=handle, newest_first=True,
        reassessment_ids=lambda: ([correction], []),
        lifecycle_due=lambda: (list(due), {audit}), preselect=lambda pool, n: (pool[:n], {}),
        first_attempt_deadlines=lambda: deadlines, freshness_timezone="Europe/Belgrade")
    seen = result["processed_raw_item_ids"]
    assert len(seen) == len(set(seen)) == 5 and retry in seen
    assert result["queue_selection"]["reassessments"] == 0
    assert (audit not in seen) == shift
    assert result["remaining_due_count"] == int(shift)
    assert result["queue_selection"]["fresh"] == (4 if shift else 3)
    assert result.get("rejection_audit_deferred", False) == shift
    if shift:
        assert seen[:2] == urgent[:2]
        if minutes == 10:
            assert seen[:3] == urgent[:3]
        with Session(engine) as session:
            assert lifecycle_state(session, audit, now=NOW) == state
            # В следующем проходе снова два повтора и ещё пять срочных тем.
            more = [RawItem(source_id=media.id, external_id=f"more-{i}", title=f"Nove vesti {i}",
                            url=f"https://nova.rs/more/{i}/", body=f"Detalji za grupu {i}",
                            published_at=NOW, published_at_precision="instant") for i in range(5)]
            session.add_all(more)
            session.flush()
            deadlines.update({row.id: NOW + timedelta(minutes=35) for row in more})
            session.commit()
        due.insert(0, retry)
        next_cycle = run_cycle(engine, city="belgrade", output=tmp_path / "next",
            now=NOW + timedelta(minutes=25), process=handle, refresh_until=True,
            ingest=lambda: {**ingest_ok(), "queue_only": not extra},
            lifecycle_due=lambda: (list(due), {audit}), preselect=lambda pool, n: (pool[:n], {}),
            first_attempt_deadlines=lambda: deadlines, freshness_timezone="Europe/Belgrade")
        assert audit in next_cycle["processed_raw_item_ids"]
        assert not next_cycle.get("rejection_audit_deferred")


@pytest.mark.parametrize("mixed,age,short,shift", [
    (True, 1, False, True), (False, 1, False, False),
    (True, 4, False, False), (True, 1, True, False),
])
def test_extended_pass_only_moves_nonurgent_audit_for_real_extra_item(
        queue, tmp_path, mixed, age, short, shift):
    engine, process = queue
    with Session(engine) as session:
        retry, *fresh = session.scalars(select(RawItem.id).order_by(RawItem.id))
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        item = RawItem(source_id=media.id, external_id="audit", title="Vest",
                       url="https://nova.rs/article/audit/", body="Podaci",
                       published_at=NOW - timedelta(hours=age), published_at_precision="instant")
        session.add(item)
        session.flush()
        audit = item.id
        session.add(EditorialRun(raw_item_id=audit, delivery_status="pending", evidence={},
                                 outcome={"status": "skipped", "reason": "ranking_rejected"}))
        session.flush()
        state = lifecycle_state(session, audit, now=NOW - timedelta(hours=age))
        session.commit()
    due = [retry, audit]

    def handle(raw_id):
        if raw_id in due:
            due.remove(raw_id)
            return {"raw_item_id": raw_id}
        return process(raw_id)

    def run(folder, extra, now):
        return run_cycle(engine, city="belgrade", output=tmp_path / folder, now=now,
            ingest=lambda: {**ingest_ok(), "queue_only": extra}, process=handle, limit=8,
            lifecycle_due=lambda: (list(due), {audit}), close_window=not extra,
            first_attempt_deadlines=lambda: {i: NOW + timedelta(hours=4) for i in fresh},
            preselect=lambda pool, n: (pool[:min(n, 6) if short else n], {"status": "ranked"}))

    result = run("mixed", mixed, NOW)
    assert result.get("rejection_audit_deferred", False) is shift
    assert result["queue_selection"]["fresh"] == (7 if shift else 6)
    assert len(set(result["processed_raw_item_ids"])) == 8
    assert due == ([audit] if shift else [])
    if shift:
        with Session(engine) as session:
            assert lifecycle_state(session, audit, now=NOW) == state
        assert audit in run("next-full", False, NOW + timedelta(minutes=25))[
            "processed_raw_item_ids"]


@pytest.mark.parametrize("minutes", [[66, 75, 82, 88], [96, 103, 113, 118]])
def test_first_attempt_deadlines_before_media_shortlist(queue, tmp_path, minutes):
    # Как в №22660, до 90 минут могут оставаться всего четыре темы из большой очереди.
    engine, process = queue
    with Session(engine) as session:
        other = set(session.scalars(select(RawItem.id)))
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        ids, deadlines = [], {}
        for i, left in enumerate([*minutes, *range(282, 325)]):
            stamp = NOW - timedelta(minutes=360 - left)
            row = RawItem(source_id=media.id, external_id=f"beyond-{i}",
                          title=f"Vest broj {i}", url=f"https://nova.rs/vesti/{i}/",
                          body=f"Podaci za sektor {i}", ingested_at=stamp, published_at=stamp,
                          published_at_precision="instant")
            session.add(row)
            session.flush()
            lifecycle_state(session, row.id, now=stamp)
            ids.append(row.id)
            deadlines[row.id] = NOW + timedelta(minutes=left)
        session.commit()
    runtime = MaterialLifecycleRuntime(engine, "belgrade", None, now=NOW)
    compared = []

    def choose(pool, limit):
        compared.extend(row["raw_item_id"] for row in pool)
        # Основной отбор предпочёл самые свежие публикации.
        recent = sorted(pool, key=lambda row: row["raw_item_id"], reverse=True)
        return recent[:limit], {"status": "ranked", "deferred_ids": [
            item["raw_item_id"] for item in recent[limit:]]}

    result = run_cycle(engine, city="belgrade", output=tmp_path / "wide", now=NOW,
        ingest=ingest_ok, process=lambda key: runtime.process(key, process),
        limit=8, newest_first=True, extend_media=True, lifecycle_due=lambda: ([], other),
        first_attempt_deadlines=lambda: deadlines, preselect=choose,
        freshness_timezone="Europe/Belgrade")
    assert result["status"] == "PRIMARY_PARTIAL", result
    assert len(compared) == len(set(compared)) == 30
    assert set(ids[:2]) <= set(compared)
    assert result["processed_raw_item_ids"] == [*reversed(ids[-8:]), *ids[:2]]
    assert result["first_attempts"]["started"] == 10
    assert result["first_attempts"]["media_extra_started"] == 2


def test_public_preview_items_count_at_first_attempt_only(queue, tmp_path):
    engine, process = queue
    with Session(engine) as session:
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
    runtime = MaterialLifecycleRuntime(engine, "belgrade", None, now=NOW)
    initial = {"checked": 10, "matched": 6, "linked_items": 5, "new_linked_items": 4,
               "new_from_previews": 3}
    output = tmp_path / "discovery"
    result = run_cycle(engine, city="belgrade", output=output, now=NOW,
        ingest=lambda: {**ingest_ok(), "telegram_discovery": initial,
                        "telegram_new_ids": [ids[0], ids[1], ids[2]]},
        process=lambda key: runtime.process(key, process),
        first_attempt_deadlines=lambda: {i: NOW + timedelta(hours=5) for i in ids[:2]},
        preselect=lambda pool, n: ([r for r in pool if r["raw_item_id"] == ids[0]], {}))
    assert result["status"] == "PRIMARY_PARTIAL", result
    assert result["telegram_discovery"] == {**initial, "eligible": 2, "primary_started": 1}
    assert "telegram_new_ids" not in result
    assert "telegram_new_ids" not in json.loads((output / "ingest.json").read_text())


@pytest.mark.parametrize("minutes", [45, 82])
def test_crowded_first_attempts_get_places_before_last_half_hour(queue, tmp_path, minutes):
    engine, process = queue
    with Session(engine) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        rows = []
        for i in range(47):
            stamp = NOW - timedelta(minutes=(360-minutes) if i < 12 else 10)
            rows.append(RawItem(source_id=media.id, external_id=f"backlog-{i}", title=f"Vest {i}",
                url=f"https://nova.rs/tema/{i}/", body=f"Podaci za sektor {i}",
                published_at=stamp, ingested_at=stamp, published_at_precision="instant"))
        session.add_all(rows)
        session.flush()
        keys = [row.id for row in rows]
        session.commit()
    deadlines = {k: NOW+timedelta(minutes=minutes if k in keys[:12] else 350) for k in keys}
    result = run_cycle(engine, city="belgrade", output=tmp_path / "crowded", now=NOW,
        ingest=ingest_ok, process=process, limit=8, newest_first=True,
        lifecycle_due=lambda: ([], set()), first_attempt_deadlines=lambda: deadlines,
        preselect=lambda pool, n: ([i for i in pool if i["raw_item_id"] not in keys[:12]][:n], {}),
        freshness_timezone="Europe/Belgrade")
    started = result["processed_raw_item_ids"]
    assert len(started) == len(set(started)) == 8
    assert set(keys[:4]) <= set(started)


def test_extended_pass_saves_small_imminent_media_group_before_next_collection(queue, tmp_path):
    engine, process = queue
    with Session(engine) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        rows = [RawItem(source_id=media.id, external_id=f"imminent-{i}", title=f"Vest {i}",
                        url=f"https://nova.rs/urgent/{i}/", body=f"Podaci za sektor {i}",
                        published_at=NOW - timedelta(hours=5), published_at_precision="instant")
                for i in range(3)]
        session.add_all(rows)
        session.flush()
        urgent = [row.id for row in rows]
        others = list(session.scalars(select(RawItem.id).where(RawItem.id.not_in(urgent))))
        session.commit()
    due = others[:2]
    deadlines = {i: NOW + timedelta(hours=4) for i in others[2:]}
    deadlines.update({i: NOW + timedelta(minutes=12) for i in urgent})
    result = run_cycle(engine, city="belgrade", output=tmp_path / "small", now=NOW,
        ingest=ingest_ok, process=process, limit=8, newest_first=True,
        lifecycle_due=lambda: (due, set()), first_attempt_deadlines=lambda: deadlines,
        preselect=lambda pool, n: ([i for i in pool if i["raw_item_id"] not in urgent][:n], {}),
        freshness_timezone="Europe/Belgrade")
    assert result["first_attempts"]["media_30m"] == 3
    assert set(urgent + due) <= set(result["processed_raw_item_ids"])
    assert len(result["processed_raw_item_ids"]) == 8


@pytest.mark.parametrize("minutes,expected", [
    (0, [4, 2]), (1, [4, 3]), (5, [5, 3]), (30, [5, 4]), (31, [5]),
])
def test_extra_media_include_collection_review_and_reserve_time(minutes, expected):
    deadlines = {i: NOW + timedelta(minutes=m)
                 for i, m in enumerate([5, 9, 10, 19, 40, 70, 80, 85])}
    rows = [{"raw_item_id": i, **({"urgent_media": True} if i < 4 else {"early_media_order": i})}
            for i in deadlines if i > 0]
    # №6 уже занят, №7 исключён при проверке свежести. Вторая позиция
    # с ближайшим сроком должна оставлять пять минут и на разбор, и на GPT.
    selected = _media_extension(
        rows, {"status": "ranked", "deferred_ids": list(range(1, 7))}, deadlines, occupied={6},
        review_at=NOW + timedelta(minutes=minutes), review_budget=timedelta(minutes=5),
        early_count=5,
    )
    assert [row["raw_item_id"] for row in selected] == expected


@pytest.mark.parametrize("status,stage,minutes,count,allowed", [
    ("ranked", None, 50, 1, True), ("ranked", None, 51, 1, False),
    ("ranked", None, 75, 5, True), ("fallback", "provider", 41, 1, True),
    ("fallback", "response", 41, 1, False), ("not_needed", None, 41, 1, False),
])
def test_extra_media_only_when_eligible_and_at_risk(status, stage, minutes, count, allowed):
    rows = [{"raw_item_id": 1, "early_media_order": 0}, {"raw_item_id": 2}]
    selected = _media_extension(
        rows, {"status": status, "error_stage": stage, "deferred_ids": [1, 2, 3]},
        {i: NOW + timedelta(minutes=minutes) for i in (1, 2, 3)}, occupied=set(),
        review_at=NOW, review_budget=timedelta(minutes=5), early_count=count,
    )
    assert selected == (rows[:1] if allowed else [])


@pytest.mark.parametrize(("change", "expected"), [
    ({}, [12, 10]), ({"submitted_count": 8}, []), ({"status": "fallback"}, []),
    ({"status": "not_needed"}, []), ({"selected_ids": [1, 2, 3, 4, 9]}, []),
    ({"deferred_ids": [12, 10, 10, 9]}, []), ({"deferred_ids": [35, 12, 9, 10]}, []),
    ({"deferred_ids": [12, True, 11, 10]}, []),
])
def test_full_review_only_extends_a_confirmed_comparison(change, expected):
    source = {"ownership": "media", "type": "news_media", "auto_publish": True, "high_risk": False}
    rows = [{"raw_item_id": i, "source": source} for i in range(4, 13)]
    audit = {"status": "ranked", "selected_ids": [4, 5, 6, 7, 8],
             "deferred_ids": [12, 10, 11, 9], "submitted_count": 9, **change}
    dates = dict.fromkeys(range(4, 13), NOW + timedelta(hours=6))
    result = _media_extension(rows, audit, dates, occupied=set(range(1, 9)), review_at=NOW,
                              review_budget=timedelta(minutes=5), early_count=0, fill_ranked=True)
    assert [row["raw_item_id"] for row in result] == expected


def test_full_extension_keeps_urgent_slots_and_excludes_unavailable_media():
    source = {"ownership": "media", "type": "news_media", "auto_publish": True, "high_risk": False}
    rows = [{"raw_item_id": i, "source": source} for i in range(1, 17)]
    rows[8]["source"] = {**source, "high_risk": True}
    rows[9]["source"] = {**source, "auto_publish": False}
    rows[10]["source"] = {**source, "ownership": "official"}
    rows[11]["local_road_closure"] = True
    rows[15]["urgent_media"] = True
    dates = dict.fromkeys(range(1, 17), NOW + timedelta(hours=3))
    del dates[13]
    dates[14] = NOW + timedelta(minutes=90)
    dates[15] = NOW + timedelta(hours=5)
    dates[16] = NOW + timedelta(minutes=25)
    audit = {"status": "ranked", "selected_ids": list(range(1, 9)),
             "deferred_ids": list(range(9, 17)), "submitted_count": 16}
    result = _media_extension(rows, audit, dates, occupied=set(range(1, 9)), review_at=NOW,
                              review_budget=timedelta(minutes=5), early_count=0, fill_ranked=True)
    assert [row["raw_item_id"] for row in result] == [16, 15]


@pytest.mark.parametrize(("extra", "quota", "attempted"), [
    (False, False, 8), (False, True, 6), (True, False, 6),
])
def test_ranked_media_fill_after_two_retries_without_waiting_for_deadlines(
        queue, tmp_path, extra, quota, attempted):
    engine, process = queue
    with Session(engine) as session:
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        for i, key in enumerate(ids[2:]):
            row = session.get(RawItem, key)
            row.source_id = media.id
            row.url = f"https://nova.rs/vesti/{i}/"
            row.title = f"Vest o privredi broj {i}"
            row.ingested_at = row.published_at = NOW - timedelta(minutes=5)
            row.published_at_precision = "instant"
            session.flush()
            lifecycle_state(session, key, now=NOW)
        session.commit()
    fresh = ids[2:]
    runtime = MaterialLifecycleRuntime(engine, "belgrade", None, now=NOW)
    seen = []

    def choose(pool, n):
        assert n == 6
        keys = [row["raw_item_id"] for row in pool]
        assert set(keys) == set(fresh)
        return pool[:n], {"status": "ranked", "selected_ids": keys[:n],
                          "deferred_ids": keys[n:], "submitted_count": len(keys)}

    def handle(key):
        seen.append(key)
        if quota and len(seen) == 8:
            return {"status": "quota_deferred"}
        if key in fresh:
            return runtime.process(key, lambda _: {"status": "skipped"})
        return process(key)

    result = run_cycle(engine, city="belgrade", output=tmp_path / "ranked", now=NOW,
        ingest=lambda: {**ingest_ok(), "queue_only": extra}, close_window=not extra,
        process=handle, limit=8, extend_media=True, newest_first=True,
        lifecycle_due=lambda: ([i for i in ids[:2] if i not in seen], set()),
        first_attempt_deadlines=lambda: runtime.reconcile().first_attempt_deadlines,
        preselect=choose,
        freshness_timezone="Europe/Belgrade")
    assert seen[:2] == ids[:2]
    assert len(seen) == len(set(seen)) == 2 + attempted
    audit = result["batch_preselection"]
    assert seen[2:8] == audit["selected_ids"]
    if extra:
        assert "media_extension_ids" not in audit
    else:
        assert len(audit["media_extension_ids"]) == 2
        assert result["first_attempts"]["media_extra_started"] == (0 if quota else 2)
        assert not set(audit["media_extension_ids"]) & set(audit["deferred_ids"])
        if quota:
            assert result["extension_stop"] == "quota"
        else:
            assert seen[8:] == audit["media_extension_ids"]


@pytest.mark.parametrize("mixed,stop", [
    (False, None), (True, None), (False, "quota"), (False, "reserve_deadline"),
])
def test_media_extension_keeps_base_eight_and_records_only_real_attempts(
        queue, tmp_path, mixed, stop):
    from relocant_media.ai.gemini_process import GeminiWorkerError

    engine, _ = queue
    with Session(engine) as session:
        existing = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        ids = []
        for i, minutes in enumerate([9, 13, 14, 15, 16, 17, 18, 42, 46, 50, 60, 75]):
            stamp = NOW - timedelta(minutes=360 - minutes)
            row = RawItem(source_id=media.id, external_id=f"queue-{i}", title=f"Vest broj {i}",
                          url=f"https://nova.rs/news/{i}/", body=f"Detalji sektora {i}",
                          ingested_at=stamp, published_at=stamp, published_at_precision="instant")
            session.add(row)
            session.flush()
            lifecycle_state(session, row.id, now=stamp)
            ids.append(row.id)
        session.commit()
    runtime = MaterialLifecycleRuntime(engine, "belgrade", None, now=NOW)
    calls = []

    def choose(pool, n):
        # Одна позиция модели сохраняется за материалом из другого источника.
        selected = [next(row for row in pool if row["raw_item_id"] == existing[2])]
        assert n == 1
        return selected, {"status": "ranked", "selected_ids": [existing[2]],
                          "deferred_ids": [row["raw_item_id"] for row in pool
                                           if row not in selected]}

    def process(raw_id):
        calls.append(raw_id)
        if stop == "reserve_deadline" and raw_id == ids[0]:
            error = GeminiWorkerError()
            error.phase = "http_error_5xx"
            raise error
        if stop == "quota" and len(calls) == 8:
            return {"status": "quota_deferred"}
        if raw_id in existing:
            return {"raw_item_id": raw_id}
        return runtime.process(raw_id, lambda _: {"status": "skipped"})

    result = run_cycle(
        engine, city="belgrade", output=tmp_path / "extra", now=NOW,
        ingest=lambda: {**ingest_ok(), "queue_only": mixed}, process=process,
        limit=8, extend_media=True, newest_first=True, close_window=not mixed,
        continue_on_error=True,
        lifecycle_due=lambda: (existing[:2], set()), preselect=choose,
        first_attempt_deadlines=lambda: runtime.reconcile().first_attempt_deadlines,
        freshness_timezone="Europe/Belgrade",
    )
    assert set(calls[:8]) == set(existing[:3] + ids[:5])
    batch = result["batch_preselection"]
    assert batch["media_extension_ids"] == [ids[7], ids[5]]
    assert len(set(batch["full_review_ids"])) == 10
    assert not set(batch["full_review_ids"]).intersection(batch["deferred_ids"])
    assert calls[8:] == ([] if stop else [ids[7], ids[5]])
    attempts = result["first_attempts"]
    assert attempts["media_extra_selected"] == 2
    assert attempts["media_extra_started"] == (0 if stop else 2)
    assert attempts["media_extra_early_started"] == (0 if stop else 1)
    if stop:
        assert result["extension_stop"] == stop and result["extension_deferred_count"] == 2
        assert set(batch["media_extension_ids"]) <= set(runtime.reconcile().first_attempt_deadlines)


def test_media_pressure_outside_shortlist_with_quota_and_two_technical_retries(queue, tmp_path):
    engine, _ = queue
    with Session(engine) as session:
        retry = list(session.scalars(select(RawItem.id).order_by(RawItem.id).limit(2)))
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        ids = []
        for i, minutes in enumerate([30, 8, 31, 34, 37, 42] + [350] * 35):
            stamp = NOW - timedelta(minutes=360 - minutes)
            row = RawItem(source_id=media.id, external_id=f"news-{i}", title=f"Rezultati {i}",
                          url=f"https://nova.rs/news/{i}/", body=f"Detalji programa {i}",
                          ingested_at=stamp, published_at=stamp, published_at_precision="instant")
            session.add(row)
            session.flush()
            lifecycle_state(session, row.id, now=stamp)
            ids.append(row.id)
        session.commit()
    runtime = MaterialLifecycleRuntime(engine, "belgrade", None, now=NOW)
    calls = []

    def process(raw_id):
        calls.append(raw_id)
        if len(calls) > 1:
            return {"status": "quota_deferred"}
        return runtime.process(raw_id, lambda _: {"status": "skipped"})

    result = run_cycle(engine, city="belgrade", output=tmp_path / "media", now=NOW,
        ingest=ingest_ok, process=process, newest_first=True, lifecycle_due=lambda: (retry, set()),
        preselect=lambda pool, n: (pool[:n], {}),
        first_attempt_deadlines=lambda: runtime.reconcile().first_attempt_deadlines,
        freshness_timezone="Europe/Belgrade")
    assert calls[:4] == [ids[1], ids[0], *retry]
    assert len(set(calls)) == len(calls) == 5
    assert result["first_attempts"]["media_30m"] == 2
    assert result["first_attempts"]["media_early"] == 4
    assert result["first_attempts"]["media_advanced_started"] == 0
    assert result["first_attempts"]["media_selected"] == 2
    assert result["first_attempts"]["media_started"] == 1
    assert result["first_attempts"]["media_30m_started"] == 1
    assert result["remaining_media_30m_count"] == 1
    assert result["quota_deferred_count"] == 4


@pytest.mark.parametrize("urgent_count,exposed,newer_local", [
    (4, 1, False), (10, 10, False), (13, 10, False), (10, 3, True),
])
def test_imminent_media_reach_model_beyond_first_thirty(
    queue, tmp_path, urgent_count, exposed, newer_local,
):
    engine, process = queue
    with Session(engine) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        rows = [RawItem(source_id=media.id, external_id=f"press-{i}", title=f"Rezultati {i}",
                        url=f"https://nova.rs/press/{i}/", body=f"Podaci iz izveštaja {i}",
                        published_at=NOW - timedelta(minutes=340 if i < urgent_count else 5),
                        published_at_precision="instant") for i in range(urgent_count + 35)]
        if newer_local:
            for row in rows[urgent_count:]:
                row.title += " u Beogradu"
        session.add_all(rows)
        session.flush()
        ids = [r.id for r in rows]
        session.commit()
    deadlines = {key: NOW + timedelta(minutes=20 if i < urgent_count else 350)
                 for i, key in enumerate(ids)}
    offered = []

    def order(pool, n):
        offered.extend(item["raw_item_id"] for item in pool)
        return pool[:n], {}

    result = run_cycle(engine, city="belgrade", output=tmp_path / "compare", now=NOW,
        ingest=ingest_ok, process=process, newest_first=True, preselect=order,
        locality_aliases=("Beograd",),
        first_attempt_deadlines=lambda: deadlines, freshness_timezone="Europe/Belgrade")
    protected = result["batch_preselection"]["protected_ids"]
    assert len(set(offered + protected)) == 30
    assert set(offered + protected).intersection(ids[:urgent_count]) == set(ids[:exposed])
    assert len(result["processed_raw_item_ids"]) == 5


@pytest.mark.parametrize("imminent,minutes,extra,expected", [
    (0, 35, False, 15), (0, 40, False, 15), (0, 41, False, 5),
    (7, 35, False, 8), (0, 35, True, 5),
])
def test_next_collection_media_remain_available_after_selection(
    queue, tmp_path, imminent, minutes, extra, expected,
):
    engine, process = queue
    with Session(engine) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        left = [20] * imminent + [minutes] * 18 + [350] * 40
        rows = [RawItem(source_id=media.id, external_id=f"early-{i}", title=f"Rezultati {i}",
                        url=f"https://nova.rs/early/{i}/", body=f"Rezultati sektora {i}",
                        published_at=NOW - timedelta(minutes=360 - value),
                        published_at_precision="instant") for i, value in enumerate(left)]
        session.add_all(rows)
        session.flush()
        ids = [row.id for row in rows]
        session.commit()
    deadlines = {key: NOW + timedelta(minutes=value)
                 for key, value in zip(ids, left, strict=True)}
    compared = []

    def order(pool, n):
        compared.extend(row["raw_item_id"] for row in pool)
        return pool[:n], {"status": "ranked", "submitted_count": len(pool),
                          "selected_ids": compared[:n], "deferred_ids": compared[n:]}

    result = run_cycle(engine, city="belgrade", output=tmp_path / "compare", now=NOW,
        ingest=lambda: {**ingest_ok(), "queue_only": extra}, process=process, limit=8,
        newest_first=True, close_window=not extra, preselect=order, extend_media=True,
        first_attempt_deadlines=lambda: deadlines, freshness_timezone="Europe/Belgrade")
    batch = result["batch_preselection"]
    visible = set(compared + batch["protected_ids"])
    assert len(visible) == 30
    assert set(ids[:imminent]) <= visible
    early = set(ids[imminent:imminent + 18])
    assert visible & early == set(ids[imminent:imminent + expected])
    assert result["first_attempts"]["media_30m"] == imminent
    assert len(batch["full_review_ids"]) <= 10
    if expected == 15:
        assert len(early.intersection(batch["deferred_ids"])) >= 5


def test_media_pressure_uses_only_confirmed_recent_gemini_failures():
    error = {"error_type": "GeminiWorkerError", "error_phase": "http_error_429"}

    def recent(minutes, errors):
        until = (NOW - timedelta(minutes=minutes)).isoformat()
        return _recent_gemini_failure({"window": {"until": until}, "processing_errors": errors},
                                      NOW)

    assert recent(60, [error])
    assert not any(recent(age, [error]) for age in (61, 0, -5))
    assert not recent(35, [dict(error, error_type="OtherError")])
    assert not recent(35, [None, {"phase": "http_error_429"}])
    assert not _recent_gemini_failure({"window": {"until": "invalid"}}, NOW)


@pytest.mark.parametrize("phase,quota,expected", [
    (None, 5, True), (None, 0, False), (None, True, False), (None, 6, False),
    ("http_error_429", 0, True), ("http_error_5xx", 0, True), ("http_error_4xx", 2, False),
])
def test_gemini_preselection_failure_with_no_material_error(phase, quota, expected):
    previous = {"window": {"until": (NOW - timedelta(minutes=37)).isoformat()},
                "processing_errors": [], "quota_deferred_count": quota,
                "batch_preselection": {"status": "fallback", "error_stage": "provider",
                                       "error_type": "GeminiWorkerError"}}
    if phase is not None:
        previous["batch_preselection"]["error_phase"] = phase
    assert _recent_gemini_failure(previous, NOW) is expected
    assert not _recent_gemini_failure(previous, NOW + timedelta(minutes=24))
    for override in ({"status": "ranked"}, {"error_stage": "response"},
                     {"error_type": "RuntimeError"}):
        assert not _recent_gemini_failure(
            {**previous, "batch_preselection": previous["batch_preselection"] | override}, NOW)


@pytest.mark.parametrize("minutes,previous,failed,quota,expected", [
    ([6, 8, 10, 12, 13, 52], None, False, True, True),
    ([6, 8, 10, 12, 13, 52], None, True, False, True),
    ([10, 44, 46, 48, 50, 55, 58], "http_error_429", False, False, True),
    ([10, 44, 46, 48, 50, 55, 58], "http_error_5xx", False, True, True),
    ([10, 44, 46, 48, 50, 55, 58], "preselection_21930", False, False, True),
    ([10, 44, 46, 48, 50, 55, 58], None, True, False, True),
    ([10, 44, 46, 48, 50, 55, 58], None, False, False, False),
    ([10, 44, 46, 48, 50, 55, 58], "other", False, False, False),
    ([10, 44, 46, 48], "http_error_429", False, False, False),
])
def test_media_pressure_before_retries_with_two_retry_slots(
    queue, tmp_path, minutes, previous, failed, quota, expected,
):
    engine, _ = queue
    with Session(engine) as session:
        if previous:
            earlier = begin_window(session, city="belgrade", now=NOW - timedelta(minutes=35))
            earlier.status = "partial"
            earlier.details = {**earlier.details, "processing_errors": [
                {"error_type": "GeminiWorkerError", "error_phase": previous},
            ]}
            if previous == "preselection_21930":
                earlier.details = {**earlier.details, "processing_errors": [],
                    "quota_deferred_count": 5, "batch_preselection": {
                        "status": "fallback", "error_stage": "provider",
                        "error_type": "GeminiWorkerError"}}
        due = list(session.scalars(select(RawItem.id).order_by(RawItem.id).limit(2)))
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        ids = []
        for i, left in enumerate(minutes + [355] * 35):
            stamp = NOW - timedelta(minutes=360 - left)
            row = RawItem(source_id=media.id, external_id=f"load-{i}", title=f"Rezultat {i}",
                          body=f"Podaci o temi {i}", url=f"https://nova.rs/load/{i}/",
                          published_at=stamp, ingested_at=stamp, published_at_precision="instant")
            session.add(row)
            session.flush()
            lifecycle_state(session, row.id, now=stamp)
            ids.append(row.id)
        session.commit()

    class Recent:
        def generate_json(self, **request):
            if failed:
                raise RuntimeError("Нет ответа")
            rows = json.loads(request["prompt"])["candidates"]
            return json.dumps({"ranking": [row["candidate_number"] for row in rows]})

    runtime = MaterialLifecycleRuntime(engine, "belgrade", None, now=NOW)
    seen = []

    def process(key):
        seen.append(key)
        if key in due:
            return {"status": "skipped"}
        if quota and len(seen) > 1:
            return {"status": "quota_deferred", "offer_fallback": True}
        return runtime.process(key, lambda _: {"status": "skipped"})

    result = run_cycle(engine, city="belgrade", output=tmp_path / "pressure", now=NOW,
        ingest=ingest_ok, process=process, newest_first=True, refresh_until=True,
        lifecycle_due=lambda: (due, set()), freshness_timezone="Europe/Belgrade",
        first_attempt_deadlines=lambda: runtime.reconcile().first_attempt_deadlines,
        preselect=lambda pool, n: preselect_candidates(
            pool, Recent(), profile=load_city_profile("belgrade"), limit=n, now=NOW))
    assert len(set(seen)) == len(seen) == 5 and set(due) <= set(seen)
    attempts = result["first_attempts"]
    if previous == "preselection_21930":
        assert result["recent_gemini_failure"] is True
    if not expected:
        assert "media_pressure_seconds" not in attempts
        assert seen[-1] in ids[len(minutes):]
        return
    assert seen[:2] == ids[:2] and seen[3:] == due
    assert seen[2] in ids[2:5] and attempts["media_selected"] == 3
    if failed:
        assert seen[2] == ids[2]
    assert attempts["media_pressure_seconds"] == minutes[ids.index(seen[2])] * 60
    assert attempts["media_pressure_started"] == int(not quota)
    assert attempts["media_pressure_offered"] == int(quota)
    if quota:
        assert result["quota_fallback_ids"] == seen[1:3]
        assert attempts["started"] == 1


@pytest.mark.parametrize("extra,count,minutes,retries,expected", [
    (True, 12, 42, 1, 1), (True, 5, 60, 1, 1), (False, 12, 42, 1, 1),
    (True, 4, 42, 1, 0), (True, 12, 61, 1, 1), (True, 12, 42, 2, 0),
    (False, 5, 90, 1, 1), (True, 6, 91, 1, 0), (False, 4, 70, 1, 0),
])
def test_queue_pass_with_longer_local_deadlines_gets_one_early_media_attempt(
    queue, tmp_path, extra, count, minutes, retries, expected,
):
    engine, _ = queue
    with Session(engine) as session:
        due = list(session.scalars(select(RawItem.id).order_by(RawItem.id).limit(retries)))
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        rows = []
        for i in range(count + 5 + 35):
            local = count <= i < count + 5
            age = 360 - minutes if i < count else 241 if local else 5
            stamp = NOW - timedelta(minutes=age)
            row = RawItem(source_id=media.id, external_id=f"later-{i}",
                          title=f"Rezultat {i}" + (" u Beogradu" if local else ""),
                          body=f"Podaci za temu {i}", url=f"https://nova.rs/later/{i}/",
                          ingested_at=stamp, published_at=stamp, published_at_precision="instant")
            session.add(row)
            session.flush()
            lifecycle_state(session, row.id, now=stamp)
            rows.append(row.id)
        session.commit()
    runtime = MaterialLifecycleRuntime(engine, "belgrade", None, now=NOW)
    seen = []

    def process(raw_id):
        seen.append(raw_id)
        if raw_id in due:
            return {"status": "skipped"}
        return runtime.process(raw_id, lambda _: {"status": "skipped"})

    result = run_cycle(engine, city="belgrade", output=tmp_path / "early", now=NOW,
        ingest=lambda: {**ingest_ok(), "queue_only": extra}, close_window=not extra,
        process=process, newest_first=True, lifecycle_due=lambda: (due, set()),
        locality_aliases=("Beograd",), preselect=lambda pool, n: (pool[:n], {}),
        first_attempt_deadlines=lambda: runtime.reconcile().first_attempt_deadlines,
        freshness_timezone="Europe/Belgrade")
    assert len(set(seen)) == 5 and set(due) <= set(seen)
    assert seen[:2] == rows[count:count + 2]
    assert result["first_attempts"]["media_started"] == (expected if minutes <= 60 else 0)
    assert result["first_attempts"]["media_early"] == (count if minutes <= 90 else 0)
    assert result["first_attempts"]["media_early_started"] == expected
    advanced = expected if not extra or minutes > 60 else 0
    assert result["first_attempts"]["media_advanced_started"] == advanced
    assert result["first_attempts"].get("media_advanced_seconds") == (
        minutes * 60 if advanced else None)
    assert result["first_attempts"]["media_30m_started"] == 0
    assert not result.get("rejection_audit_deferred")
    if expected:
        assert seen[2] == rows[0]


@pytest.mark.parametrize("minutes,retries,local,quota,second", [
    ([33] * 11, 1, False, False, True),
    ([32, 34, 36, 38, 40], 2, False, False, True),
    ([32, 34, 36, 38, 41], 1, False, False, False),
    ([32] * 4, 1, False, False, False),
    ([33] * 8, 2, True, False, False),
    ([33] * 8, 1, True, False, True),
    ([33] * 8, 2, False, True, True),
])
def test_second_early_media_when_group_may_expire_before_next_collection(
    queue, tmp_path, minutes, retries, local, quota, second,
):
    engine, _ = queue
    with Session(engine) as session:
        due = list(session.scalars(select(RawItem.id).order_by(RawItem.id).limit(retries)))
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        ids = []
        for i, left in enumerate(minutes + [355] * 35):
            stamp = NOW - timedelta(minutes=360 - left)
            suffix = " u Beogradu" if local and i == len(minutes) else ""
            row = RawItem(source_id=media.id, external_id=f"group-{i}",
                          title=f"Rezultat {i}" + suffix, body=f"Podaci za temu {i}",
                          url=f"https://nova.rs/group/{i}/", ingested_at=stamp,
                          published_at=stamp, published_at_precision="instant")
            session.add(row)
            session.flush()
            lifecycle_state(session, row.id, now=stamp)
            ids.append(row.id)
        session.commit()
    runtime = MaterialLifecycleRuntime(engine, "belgrade", None, now=NOW)
    seen = []

    def process(key):
        seen.append(key)
        if quota and len(seen) > 1:
            return {"status": "quota_deferred"}
        if key in due:
            return {"status": "skipped"}
        return runtime.process(key, lambda _: {"status": "skipped"})

    def select_recent(pool, slots):
        assert slots >= 1
        return pool[:slots], {}

    result = run_cycle(engine, city="belgrade", output=tmp_path / "group", now=NOW,
        ingest=ingest_ok, process=process, newest_first=True, lifecycle_due=lambda: (due, set()),
        locality_aliases=("Beograd",), preselect=select_recent,
        first_attempt_deadlines=lambda: runtime.reconcile().first_attempt_deadlines,
        freshness_timezone="Europe/Belgrade")
    assert len(set(seen)) == len(seen) == 5 and set(due) <= set(seen)
    assert not result.get("rejection_audit_deferred")
    if local:
        assert seen[0] == ids[len(minutes)]
    expected = ids[:1 + int(second)]
    assert seen[int(local):int(local) + len(expected)] == expected
    attempts = result["first_attempts"]
    assert attempts["media_early_started"] == (1 if quota else len(expected))
    assert attempts["media_advanced_started"] == int(second and not quota)
    assert attempts.get("media_advanced_seconds") == (
        minutes[1] * 60 if second and not quota else None)
    assert attempts["media_30m_started"] == 0
    if len(minutes) >= 5:
        assert attempts["media_early_route"] == ("second_reserved" if second else "protected")


@pytest.mark.parametrize("provider_fails", [False, True])
@pytest.mark.parametrize("mode", ["ordinary", "quota", "late_local", "utility"])
def test_two_passes_spread_early_media_behind_two_local_and_two_retries(
    queue, tmp_path, mode, provider_fails,
):
    engine, process = queue
    quota = mode == "quota"
    with Session(engine) as session:
        due = list(session.scalars(select(RawItem.id).order_by(RawItem.id).limit(2)))
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        ids = []
        for i, minutes in enumerate([76] * 7 + [119] * 4 + [355] * 35):
            stamp = NOW - timedelta(minutes=360 - minutes)
            suffix = " u Beogradu" if minutes == 119 else ""
            if i >= 43 and mode in ("late_local", "utility"):
                suffix = " u Beogradu" if mode == "late_local" else " bez vode u Beogradu"
            row = RawItem(source_id=media.id, external_id=f"wave-{i}",
                          title=f"Rezultat {i}" + suffix,
                          body=f"Detalji za vest {i}", url=f"https://nova.rs/wave/{i}/",
                          ingested_at=stamp, published_at=stamp, published_at_precision="instant")
            session.add(row)
            session.flush()
            lifecycle_state(session, row.id, now=stamp)
            ids.append(row.id)
        session.commit()

    class PreferRecent:
        def generate_json(self, **request):
            rows = json.loads(request["prompt"])["candidates"]
            assert request["task"] == "batch_preselect" and len(rows) == 28
            if provider_fails:
                raise RuntimeError("Сбой провайдера")
            return json.dumps({"ranking": [row["candidate_number"] for row in rows]})

    profile = load_city_profile("belgrade")
    advanced = set()

    def run_pass(turn):
        now = NOW + timedelta(minutes=15 * turn)
        runtime = MaterialLifecycleRuntime(engine, "belgrade", None, now=now)

        def handle(raw_id):
            if raw_id in due:
                return {"status": "skipped"}
            if quota and raw_id in ids[:7]:
                return {"status": "quota_deferred"}
            return runtime.process(raw_id, process)

        result = run_cycle(engine, city="belgrade", output=tmp_path / str(turn),
            now=now, refresh_until=True, close_window=not turn, newest_first=True,
            ingest=lambda: {**ingest_ok(), "queue_only": bool(turn)}, process=handle,
            lifecycle_due=lambda: (due, set()), locality_aliases=("Beograd",),
            first_attempt_deadlines=lambda: runtime.reconcile().first_attempt_deadlines,
            freshness_timezone=profile.timezone,
            preselect=lambda pool, n: preselect_candidates(
                pool, PreferRecent(), profile=profile, limit=n, now=now))
        chosen = result["batch_preselection"]["full_review_ids"]
        assert chosen[:4] == [*ids[7 + 2 * turn:9 + 2 * turn], *due]
        assert len(set(chosen)) == 5
        attempts = result["first_attempts"]
        assert attempts["media_early"] == 7 - (turn if mode == "ordinary" else 0)
        if mode == "utility" or mode == "late_local" and not turn:
            assert chosen[-1] in ids[-3:]
            assert attempts["media_early_route"] == "kept_selection"
            assert attempts["media_advanced_started"] == 0
            return
        assert chosen[-1] in ids[:7]
        advanced.add(chosen[-1])
        route = "after_miss" if mode == "late_local" else "advanced"
        assert attempts["media_early_route"] == ("fallback_" if provider_fails else "") + route
        if provider_fails:
            assert result["batch_preselection"]["status"] == "fallback"
            assert chosen[-1] == ids[turn if mode == "ordinary" else 0]
        assert attempts["media_early_started"] == int(not quota)
        assert attempts["media_advanced_started"] == int(not quota)
        assert attempts.get("media_advanced_seconds") == (
            None if quota else (76 - 15 * turn) * 60)
        assert attempts["media_started"] == attempts["media_30m_started"] == 0

    run_pass(0)
    run_pass(1)
    assert len(advanced) == {"ordinary": 2, "quota": 1, "late_local": 1, "utility": 0}[mode]


def test_early_media_require_real_previous_pressure_and_no_consecutive_deferral():
    previous = {"media_early": 5, "media_early_started": 0}
    assert _missed_early_media({"first_attempts": previous})
    for overrides in ({"media_early": 4}, {"media_early_started": False},
                      {"media_early_started": 1}, {"media_early_route": "after_miss"},
                      {"media_early_route": "fallback_after_miss"}):
        assert not _missed_early_media({"first_attempts": previous | overrides})
    assert not _missed_early_media(None)
    assert not _missed_early_media({"first_attempts": {"media_early": 8}})


def test_first_attempt_counter_uses_claim_even_on_failure_but_not_quota(queue, tmp_path):
    engine, _ = queue
    with Session(engine) as session:
        rows = list(session.scalars(select(RawItem).order_by(RawItem.id).limit(3)))
        for i, row in enumerate(rows):
            row.title = f"Beograd: obaveštenje za grupu {i}"
            row.published_at_precision = "instant"
            row.ingested_at = row.published_at = NOW - timedelta(hours=5, minutes=15-i)
            lifecycle_state(session, row.id, now=row.ingested_at)
        ids = [row.id for row in rows]
        session.commit()
    runtime = MaterialLifecycleRuntime(engine, "belgrade", None, now=NOW)
    deadlines = {}

    def reconcile():
        sweep = runtime.reconcile()
        deadlines.clear()
        deadlines.update(sweep.first_attempt_deadlines)
        return list(sweep.due_ids), set(sweep.excluded_ids)

    def fail(_):
        raise ValueError("Ошибка после начала попытки")

    def process(raw_id):
        if raw_id == ids[0]:
            return runtime.process(raw_id, fail)
        return {"status": "quota_deferred"}

    result = run_cycle(engine, city="belgrade", output=tmp_path / "claims", now=NOW,
        ingest=ingest_ok, process=process, continue_on_error=True, allowed_items=lambda: set(ids),
        lifecycle_due=reconcile, first_attempt_deadlines=lambda: deadlines,
        locality_aliases=("Beograd",), freshness_timezone="Europe/Belgrade",
        preselect=lambda pool, n: (pool[:n], {}))
    assert result["processed_raw_item_ids"] == []
    assert result["quota_deferred_count"] == 2
    assert result["first_attempts"] == {"selected": 3, "started": 1, "urgent_local": 3,
                                        "media_30m": 0, "media_selected": 0, "media_started": 0,
                                        "media_30m_started": 0,
                                        "urgent_city_source": 0,
                                        "urgent_media": 0, "min_seconds_at_window_end": 2700}
    assert result["remaining_local_deadline_count"] == 2


@pytest.mark.parametrize("restricted", ["high_risk", "manual", "outside", "late", "deferred"])
def test_urgent_media_respects_source_geography_and_deadline(queue, tmp_path, restricted):
    engine, process = queue
    with Session(engine) as session:
        media = load_source_file(Path("cities/belgrade/sources/media_n1_srbija.yaml"))
        sync_source(session, "belgrade", media)
        source = session.get(Source, media.id)
        if restricted == "high_risk":
            source.high_risk = True
        if restricted == "manual":
            source.auto_publish = False
        row = RawItem(source_id=media.id, external_id="old", url="https://n1info.rs/old/",
                      title="Radovi u Novom Sadu" if restricted == "outside" else "Nove mere",
                      body="Veza sa Beogradom" if restricted == "outside" else "Vest",
                      published_at=NOW - timedelta(hours=5), published_at_precision="instant")
        session.add(row)
        session.commit()
        key = row.id
    deadline = NOW + timedelta(seconds=3601 if restricted == "late" else 600)
    result = run_cycle(engine, city="belgrade", output=tmp_path / "skip", now=NOW,
        ingest=ingest_ok, process=process, newest_first=True,
        preselect=lambda pool, n: (pool[:n], {}),
        deferred_items=lambda session: {key} if restricted == "deferred" else set(),
        first_attempt_deadlines=lambda: {key: deadline}, freshness_timezone="Europe/Belgrade",
        locality_aliases=("Beograd",), outside_headline_phrases=("u Novom Sadu",))
    assert key not in result["processed_raw_item_ids"]
    assert result["first_attempts"]["media_early"] == int(restricted == "late")
    assert result["first_attempts"]["media_advanced_started"] == 0
    assert result["remaining_media_deadline_count"] == 0
    assert "first_attempt_rescue_id" not in result["batch_preselection"]


@pytest.mark.parametrize("deferred", [True, False])
def test_only_available_local_deadline_can_trigger_a_small_queue_pass(queue, tmp_path, deferred):
    engine, process = queue
    with Session(engine) as session:
        rows = list(session.scalars(select(RawItem).order_by(RawItem.id).limit(4)))
        for i, row in enumerate(rows):
            row.title = f"Beograd: vest {i}"
            row.published_at_precision = "instant"
        ids = [row.id for row in rows]
        session.commit()
    deadlines = {i: NOW + timedelta(minutes=30+i) for i in ids}
    report = run_cycle(engine, city="belgrade", output=tmp_path / "small", now=NOW,
        ingest=ingest_ok, process=process, limit=3, allowed_items=lambda: set(ids),
        lifecycle_due=lambda: ([], set()), first_attempt_deadlines=lambda: deadlines,
        deferred_items=lambda session: {ids[-1]} if deferred else set(),
        locality_aliases=("Beograd",), freshness_timezone="Europe/Belgrade",
        preselect=lambda pool, n: (pool[:n], {}))
    assert report["remaining_eligible_count"] == 1
    assert report["remaining_local_deadline_count"] == int(not deferred)
    (tmp_path / "small/server-report.json").write_text(json.dumps(report))
    assert _queue_decision(tmp_path / "small", calls=[]) == (
        (False, "insufficient_backlog") if deferred else (True, "local_deadline"))


def test_same_repair_cannot_displace_a_fresh_item_twice(queue, tmp_path):
    engine, process = queue
    with Session(engine) as session:
        held = session.scalar(select(RawItem.id).order_by(RawItem.id).limit(1))
        session.add(EditorialRun(raw_item_id=held, delivery_status="pending", evidence={},
            outcome={"status": "human_review", "reason": "selection_ungrounded_evidence"}))
        session.commit()
    seen = []

    def review(raw_id):
        seen.append(raw_id)
        return {"raw_item_id": raw_id} if raw_id == held else process(raw_id)

    report = run_cycle(engine, city="belgrade", output=tmp_path / "duplicate", now=NOW,
        ingest=ingest_ok, process=review, preselect=lambda pool, n: (pool[:n], {}),
        lifecycle_due=lambda: ([], set()) if seen else ([held], set()),
        reassessment_ids=lambda: ([held, held], [held]))
    assert seen[0] == held and len(seen) == len(set(seen)) == 5
    assert report["queue_selection"] == {"fresh": 4, "retries_and_audits": 1, "reassessments": 0}
    assert report["remaining_count"] == 7


@pytest.mark.parametrize("batch", [True, False])
def test_retry_tail_stays_out_of_first_attempts_and_counts_once(queue, tmp_path, batch):
    engine, process = queue
    with Session(engine) as session:
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
    done = []

    def handle(raw_id):
        done.append(raw_id)
        return process(raw_id)

    def due():
        return [i for i in ids[:5] if i not in done] + [ids[4]], {ids[1], ids[4]}

    report = run_cycle(engine, city="belgrade", output=tmp_path / "due", now=NOW,
        ingest=ingest_ok, process=handle, lifecycle_due=due,
        reassessment_ids=lambda: (ids[:3], ids[3:5]),
        preselect=(lambda pool, n: (pool[:n], {})) if batch else None)
    assert done == ids[:2] + ids[5:8]
    assert report["queue_selection"] == {"fresh": 3, "retries_and_audits": 2, "reassessments": 0}
    assert report["remaining_eligible_count"] == 4
    assert report["remaining_due_count"] == 3
    assert report["remaining_count"] == 7


@pytest.mark.parametrize(("extra", "fresh", "status", "spare"), [
    (False, 4, "ranked", 2), (True, 4, "not_needed", 2),
    (False, 0, "not_needed", 8), (True, 6, "ranked", 0),
    (True, 3, "fallback", 0),
])
def test_spare_slots_only_take_live_audits_after_regular_selection(
    queue, tmp_path, extra, fresh, status, spare,
):
    engine, process = queue
    with Session(engine) as session:
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
    due = ids[:len(ids) - fresh]
    audits = set(due) - {ids[0], ids[2]}
    seen = []

    def handle(raw_id):
        seen.append(raw_id)
        return process(raw_id)

    def reconcile():
        return [i for i in due if i not in seen], audits

    result = run_cycle(
        engine, city="belgrade", output=tmp_path / "audits", now=NOW,
        ingest=lambda: {**ingest_ok(), "queue_only": extra}, close_window=not extra,
        process=handle, limit=8, extend_media=True, lifecycle_due=reconcile,
        rejection_audits=lambda: audits | {ids[-1]},
        preselect=lambda pool, n: (pool[:n], {"status": status}),
    )
    assert seen[:2] == due[:2]
    assert set(seen[2:2 + fresh]) == set(ids[len(due):])
    assert seen[2 + fresh:] == due[3:3 + spare]
    assert result["batch_preselection"]["full_review_ids"] == seen
    assert result["queue_selection"] == {
        "fresh": fresh, "retries_and_audits": 2 + spare, "reassessments": 0}
    assert result.get("spare_audit_count", 0) == spare
    assert result["remaining_due_count"] == len(due) - len(seen) + fresh
    assert result["remaining_audit_count"] == len(audits) - 1 - spare


@pytest.mark.parametrize(("count", "fresh", "extra"), [
    (9, 6, 0), (10, 6, 2), (14, 5, 3), (14, 4, 4), (10, 2, 6), (9, 3, 3),
])
def test_audits_use_only_spare_space_at_end_of_mixed_pass(
    queue, tmp_path, count, fresh, extra,
):
    engine, process = queue
    with Session(engine) as session:
        for i in range(count + fresh - 12):
            session.add(RawItem(source_id="city_beograd_news", external_id=f"extra-{i}",
                                url=f"https://example.test/extra/{i}", title=f"Extra {i}",
                                body=f"Another story {i}", published_at=NOW-timedelta(hours=1)))
        session.commit()
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
    due = ids[:-fresh]
    seen = []

    def handle(key):
        seen.append(key)
        return process(key)

    result = run_cycle(
        engine, city="belgrade", output=tmp_path / "audits", now=NOW,
        ingest=ingest_ok, process=handle, limit=8, extend_media=True,
        lifecycle_due=lambda: ([k for k in due if k not in seen], set(due)),
        rejection_audits=lambda: set(due),
        preselect=lambda pool, n: (pool[:n], {"status": "ranked"}),
    )
    assert len(due) == count
    assert set(seen[2:2 + fresh]) == set(ids[-fresh:])
    assert seen[:2] == due[:2] and seen[2 + fresh:] == due[2:2 + extra]
    assert result.get("spare_audit_count", 0) == extra
    assert result["remaining_audit_count"] == count - 2 - extra
    assert len(seen) <= 10


@pytest.mark.parametrize("stop,expected", [
    ("none", 10), ("one_error", 10), ("two_errors", 7), ("time", 7), ("quota", 7),
])
def test_mixed_pass_fills_audit_backlog_without_claiming_stopped_tail(
    queue, tmp_path, monkeypatch, stop, expected,
):
    # №25056. Заняты два места повторов и два места СМИ. Остальные шесть
    # доступны только проверкам отказов и только пока хватает времени.
    engine, process = queue
    with Session(engine) as session:
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
    due, fresh = ids[:10], ids[10:]
    seen = []
    elapsed = [0]
    monkeypatch.setattr("relocant_media.ops.primary_cycle.monotonic", lambda: elapsed[0])

    def handle(key):
        seen.append(key)
        if stop == "time" and len(seen) == 7:
            elapsed[0] = 600
        if stop == "quota" and len(seen) == 7:
            return {"status": "quota_deferred"}
        if (stop == "one_error" and len(seen) == 5
                or stop == "two_errors" and len(seen) in (5, 6)):
            return {"status": "waiting_fallback", "reason": "rejection_audit_model_unavailable"}
        return process(key)

    result = run_cycle(
        engine, city="belgrade", output=tmp_path / "mixed", now=NOW,
        ingest=lambda: {**ingest_ok(), "queue_only": True}, close_window=False,
        process=handle, limit=8, extend_media=True,
        lifecycle_due=lambda: ([k for k in due if k not in seen], set(due)),
        rejection_audits=lambda: set(due),
        preselect=lambda pool, n: (pool[:n], {"status": "not_needed"}),
    )
    assert len(seen) == len(set(seen)) == expected
    assert seen[:2] == due[:2] and set(seen[2:4]) == set(fresh)
    assert seen[4:] == due[2:expected-2]
    assert result["spare_audit_count"] == 6
    assert result["remaining_audit_count"] == len(ids) - expected
    if expected < 10:
        assert result["extension_stop"] == ("errors" if stop == "two_errors" else stop)
        assert result["extension_deferred_count"] == 10 - expected
    else:
        assert "extension_stop" not in result


def test_correction_cannot_escape_allowed_scope(queue, tmp_path):
    engine, process = queue
    with Session(engine) as session:
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
    priority = set(ids[2:7])
    report = run_cycle(engine, city="belgrade", output=tmp_path / "priority", now=NOW,
        ingest=ingest_ok, process=process, allowed_items=lambda: priority,
        preselect=lambda pool, n: (pool[:n], {}),
        reassessment_ids=lambda: (ids[:2], []))
    assert set(report["processed_raw_item_ids"]) == priority
    assert report["queue_selection"]["reassessments"] == 0


def test_protected_work_keeps_all_slots_when_no_local_deadline_exists(queue, tmp_path):
    engine, process = queue
    with Session(engine) as session:
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
    priority = set(ids[:5])
    report = run_cycle(engine, city="belgrade", output=tmp_path / "full-priority", now=NOW,
        ingest=ingest_ok, process=process, priority_items=lambda: priority,
        preselect=lambda pool, n: (pool[:n], {}), reassessment_ids=lambda: ([ids[-1]], []))
    assert set(report["processed_raw_item_ids"]) == priority
    assert report["queue_selection"]["reassessments"] == 0


def test_deferred_ids_outside_remaining_queue_do_not_cancel_pass(queue, tmp_path):
    engine, process = queue
    with Session(engine) as session:
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
    output = tmp_path / "available"
    report = run_cycle(engine, city="belgrade", output=output, now=NOW, ingest=ingest_ok,
        process=process, allowed_items=lambda: set(ids[:10]),
        deferred_items=lambda session: set(ids[10:]))
    assert report["remaining_eligible_count"] == 5
    assert report["remaining_gpt_event_count"] == 0 and report["gpt_deferred_count"] == 2
    (output / "server-report.json").write_text(json.dumps(report))
    assert _queue_decision(output) == (True, "backlog")


@pytest.mark.parametrize(("held", "events"), [(1, 0), (2, 1)])
def test_reserve_only_removes_an_event_with_no_other_source(queue, tmp_path, held, events):
    engine, process = queue
    with Session(engine) as session:
        items = list(session.scalars(select(RawItem).order_by(RawItem.id)))
        items[1].url = items[0].url
        ids = [item.id for item in items]
        session.commit()
    report = run_cycle(engine, city="belgrade", output=tmp_path / "group", now=NOW,
        ingest=ingest_ok, process=process, limit=1, newest_first=True,
        deferred_items=lambda session: set(ids[:held]))
    assert report["processed_raw_item_ids"][0] not in ids[:2]
    assert report["remaining_eligible_count"] == 10
    assert report["gpt_deferred_count"] == held
    assert report["remaining_gpt_event_count"] == events


def test_twelve_candidates_are_drained_in_three_windows_without_losing_tail(queue, tmp_path):
    engine, process = queue
    reports = [run_cycle(engine, city="belgrade", output=tmp_path / str(i),
                         now=NOW + timedelta(hours=i * 3), ingest=ingest_ok, process=process)
               for i in range(3)]
    assert [r["status"] for r in reports] == ["PRIMARY_PARTIAL", "PRIMARY_PARTIAL", "PRIMARY_OK"]
    assert [r["remaining_count"] for r in reports] == [7, 2, 0]
    assert len({r["window"]["until"] for r in reports}) == 1
    processed = [raw for report in reports for raw in report["processed_raw_item_ids"]]
    assert len(processed) == len(set(processed)) == 12
    next_run = run_cycle(engine, city="belgrade", output=tmp_path / "next",
                         now=NOW + timedelta(hours=9), ingest=ingest_ok, process=process)
    assert next_run["window"]["since"] == (NOW - timedelta(minutes=10)).isoformat()
    assert next_run["status"] == "PRIMARY_OK"


def test_failed_batch_resumes_same_window_and_skips_already_committed_items(queue, tmp_path):
    engine, process = queue
    calls = []

    def interrupted(raw_id):
        calls.append(raw_id)
        if len(calls) == 3:
            raise RuntimeError("sensitive API text must not be logged")
        return process(raw_id)

    failed = run_cycle(engine, city="belgrade", output=tmp_path / "failed", now=NOW,
                       ingest=ingest_ok, process=interrupted)
    assert failed["status"] == "PRIMARY_FAILED"
    assert "sensitive" not in (tmp_path / "failed" / "heartbeat.json").read_text()
    next_run = run_cycle(engine, city="belgrade", output=tmp_path / "retry",
                         now=NOW + timedelta(hours=3), ingest=ingest_ok, process=process)
    assert next_run["window"] == failed["window"]
    assert not set(calls[:2]) & set(next_run["processed_raw_item_ids"])
    assert next_run["remaining_count"] == 5


def test_failed_ingestion_cannot_advance_checkpoint_or_call_ai(queue, tmp_path):
    engine, _ = queue

    def forbidden(raw_id):
        raise AssertionError("must not process a failed collection")

    report = run_cycle(engine, city="belgrade", output=tmp_path / "failed", now=NOW,
                       ingest=lambda: {"failures": 1, "collection_seconds": {"city_pages": 20},
                                       "source_counts": {"media_nova": {"media_failed": 1}}},
                       process=forbidden)
    assert report["status"] == "PRIMARY_FAILED" and not report["window_complete"]
    assert list(report["stage_seconds"]) == ["collection"]
    with Session(engine) as session:
        run = session.get(SchedulerRun, report["run_id"])
        assert run.details["collection_seconds"] == {"city_pages": 20}
        assert run.details["source_counts"] == {"media_nova": {"media_failed": 1}}
        retry = begin_window(session, city="belgrade", now=NOW + timedelta(hours=3))
        assert retry.details["window"] == report["window"]


@pytest.mark.parametrize("first,stop", [
    (True, None), (False, None), (True, "time"), (False, "time"),
    (True, "quota"), (False, "errors"),
])
def test_extended_pass_preserves_unstarted_items(queue, tmp_path, monkeypatch, first, stop):
    engine, process = queue
    with Session(engine) as session:
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
    limit = 10 if first else 8
    seen = []
    elapsed = [0]
    monkeypatch.setattr("relocant_media.ops.primary_cycle.monotonic", lambda: elapsed[0])

    def handle(raw_id):
        seen.append(raw_id)
        if stop == "quota":
            return {"status": "quota_deferred", "offer_fallback": True}
        if stop == "errors":
            raise RuntimeError("проверка ограничения")
        if stop == "time" and len(seen) == 5:
            elapsed[0] = 240 if first else 300
        return process(raw_id)

    result = run_cycle(engine, city="belgrade", output=tmp_path / "extended", now=NOW,
        ingest=lambda: {**ingest_ok(), "queue_only": first, "queue_first": first},
        process=handle, lifecycle_due=lambda: ([], set()), limit=limit, continue_on_error=True,
        first_attempt_deadlines=lambda: {i: NOW + timedelta(hours=4) for i in ids},
        preselect=lambda pool, n: (pool[:n], {"status": "ranked"}), close_window=not first)
    assert result["status"] == "PRIMARY_PARTIAL", result
    assert result["first_attempts"]["selected"] == limit
    assert len(set(seen)) == len(seen) == (5 if stop else limit)
    assert result.get("extension_stop") == stop
    assert result.get("extension_deferred_count", 0) == limit - len(seen)
    assert result["remaining_eligible_count"] == 12 - len(result["processed_raw_item_ids"])
    if stop == "quota":
        assert result["quota_fallback_ids"] == seen
    if stop:
        resumed = run_cycle(engine, city="belgrade", output=tmp_path / "resume",
            now=NOW + timedelta(minutes=30), ingest=ingest_ok, process=process, limit=10,
            deferred_items=lambda _: set(seen))
        assert set(resumed["processed_raw_item_ids"]) == set(ids) - set(seen)


def test_stage_measurements_are_saved_with_the_cycle(queue, tmp_path, monkeypatch):
    engine, process = queue
    ticks = iter((1, 3, 7, 8, 18, 23))
    monkeypatch.setattr("relocant_media.ops.primary_cycle.monotonic", lambda: next(ticks))
    report = run_cycle(
        engine, city="belgrade", output=tmp_path / "timed", now=NOW,
        ingest=ingest_ok, process=process, limit=2,
        preselect=lambda candidates, limit: (candidates[:limit], {}),
    )
    assert report["status"] == "PRIMARY_PARTIAL"
    assert report["stage_seconds"] == {"collection": 2, "candidate_selection": 4,
                                       "batch_preselection": 1, "material_review": 10,
                                       "remaining_scan": 5}
    with Session(engine) as session:
        assert session.get(SchedulerRun, report["run_id"]).details["stage_seconds"] == (
            report["stage_seconds"]
        )


def test_running_checkpoint_survives_worker_crash(queue):
    engine, _ = queue
    with Session(engine) as session:
        interrupted = begin_window(session, city="belgrade", now=NOW)
        interrupted_window = interrupted.details["window"]
    with Session(engine) as session:
        resumed = begin_window(session, city="belgrade", now=NOW + timedelta(hours=6))
        assert resumed.details["window"] == interrupted_window


def test_parallel_primary_cannot_process_same_queue(queue, tmp_path):
    engine, process = queue
    entered, proceed = Event(), Event()

    def paused_ingest():
        entered.set()
        assert proceed.wait(5)
        return ingest_ok()

    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(run_cycle, engine, city="belgrade", output=tmp_path / "first",
                             now=NOW, ingest=paused_ingest, process=process)
        assert entered.wait(5)
        busy = run_cycle(engine, city="belgrade", output=tmp_path / "second", now=NOW,
                         ingest=ingest_ok, process=process)
        assert busy["status"] == "PRIMARY_BUSY"
        proceed.set()
        assert active.result(timeout=5)["remaining_count"] == 7
    # The dedicated connection's session lock was released, not returned locked to the pool.
    assert run_cycle(engine, city="belgrade", output=tmp_path / "third",
                     now=NOW + timedelta(hours=3), ingest=ingest_ok,
                     process=process)["remaining_count"] == 2


def test_corrupted_checkpoint_does_not_restart_from_last_day(queue, tmp_path):
    engine, process = queue
    with Session(engine) as session:
        run = begin_window(session, city="belgrade", now=NOW)
        run.details = {}
        session.commit()
    with pytest.raises(KeyError):
        run_cycle(engine, city="belgrade", output=tmp_path / "corrupt", now=NOW,
                  ingest=ingest_ok, process=process)


def test_primary_cli_missing_database_stops_before_importing_ai(monkeypatch):
    import sys

    from relocant_media.ops.primary_cycle import main

    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(sys, "argv", ["primary", "--output", "unused"])
    with pytest.raises(SystemExit, match="1"):
        main()


def test_session_lock_survives_committed_candidate(queue, tmp_path):
    engine, process = queue

    def process_with_competitor(raw_id):
        result = process(raw_id)  # commits on a separate session
        busy = run_cycle(engine, city="belgrade", output=tmp_path / f"busy-{raw_id}",
                         now=NOW, ingest=ingest_ok, process=process)
        assert busy["status"] == "PRIMARY_BUSY"
        return result

    report = run_cycle(engine, city="belgrade", output=tmp_path / "active", now=NOW,
                       ingest=ingest_ok, process=process_with_competitor)
    assert report["remaining_count"] == 7


def test_late_discovered_old_article_reenters_after_success(queue, tmp_path):
    engine, process = queue
    for i in range(3):
        run_cycle(engine, city="belgrade", output=tmp_path / str(i),
                  now=NOW + timedelta(hours=i * 3), ingest=ingest_ok, process=process)
    with Session(engine) as session:
        original = session.scalar(select(RawItem))
        item = RawItem(source_id=original.source_id, external_id="late", title="Late discovery",
                       body="Old dated article discovered late", url="https://example.test/late",
                       published_at=NOW - timedelta(days=3))
        session.add(item)
        session.commit()
        raw_id = item.id
    report = run_cycle(engine, city="belgrade", output=tmp_path / "late",
                       now=NOW + timedelta(hours=9), ingest=ingest_ok, process=process)
    assert report["processed_raw_item_ids"] == [raw_id]
    assert report["status"] == "PRIMARY_OK"


def test_server_refreshes_until_and_prioritizes_fresh_news(queue, tmp_path):
    engine, process = queue
    run_cycle(engine, city="belgrade", output=tmp_path / "old", now=NOW,
              ingest=ingest_ok, process=process, limit=2)
    with Session(engine) as session:
        source_id = session.scalar(select(RawItem.source_id))
        fresh = RawItem(source_id=source_id, external_id="fresh",
            url="https://example.test/fresh", title="Fresh transit announcement",
            body="A new separate transport route announcement",
            published_at=NOW + timedelta(hours=1))
        session.add(fresh)
        session.commit()
        fresh_id = fresh.id
    report = run_cycle(engine, city="belgrade", output=tmp_path / "fresh",
        now=NOW + timedelta(hours=3), ingest=ingest_ok, process=process,
        limit=2, refresh_until=True, newest_first=True)
    assert report["window"]["until"] == (NOW + timedelta(hours=3)).isoformat()
    assert report["processed_raw_item_ids"][0] == fresh_id
    assert report["remaining_count"] == 9


def test_optional_source_failure_does_not_block_verified_other_sources(queue, tmp_path):
    engine, process = queue
    report = run_cycle(engine, city="belgrade", output=tmp_path / "degraded", now=NOW,
        ingest=lambda: {"failures": 1}, process=process, allow_partial_ingest=True)
    assert report["status"] == "PRIMARY_PARTIAL"
    assert report["collection_failures"] == 1
    assert len(report["processed_raw_item_ids"]) == 5


def test_server_isolates_failed_item_and_keeps_checkpoint_open(queue, tmp_path):
    engine, process = queue
    attempted = []
    def one_failure(raw_id):
        attempted.append(raw_id)
        if len(attempted) == 1:
            raise TimeoutError("Не сохранять сообщение исключения")
        return process(raw_id)
    report = run_cycle(engine, city="belgrade", output=tmp_path / "partial-ai", now=NOW,
        ingest=ingest_ok, process=one_failure, limit=2, continue_on_error=True)
    assert report["status"] == "PRIMARY_PARTIAL" and not report["window_complete"]
    failure = report["processing_errors"][0]
    assert failure["raw_item_id"] == attempted[0] and failure["error_type"] == "TimeoutError"
    assert failure["error_site"].startswith("test_primary_cycle.py:")
    assert "Не сохранять сообщение исключения" not in json.dumps(report, ensure_ascii=False)
    assert report["processed_raw_item_ids"] == attempted[1:]
    assert report["remaining_count"] == 11


def test_primary_records_exhausted_attempts_without_requesting_gpt_again(queue, tmp_path):
    from relocant_media.ai.gemini_process import GeminiWorkerError
    from relocant_media.ops.server_cycle import _fallback_required
    from relocant_media.services.material_lifecycle import after_error, after_result, before_attempt

    engine, _ = queue

    def fail_again(raw_id):
        with Session(engine) as worker:
            early = NOW - timedelta(minutes=10)
            assert before_attempt(worker, raw_id, now=early)
            after_error(worker, raw_id, "GeminiWorkerError", now=early)
            assert before_attempt(worker, raw_id, now=early, channel="fallback")
            worker.add(EditorialRun(raw_item_id=raw_id, delivery_status="pending",
                outcome={"status": "human_review", "reason": "selection_ungrounded_evidence"},
                evidence={}))
            worker.flush()
            after_result(worker, raw_id, now=early)
            assert before_attempt(worker, raw_id, now=NOW)
            after_error(worker, raw_id, "GeminiWorkerError", now=NOW)
            worker.commit()
        error = GeminiWorkerError("PRIVATE")
        error.phase = "http_error_5xx"
        raise error

    report = run_cycle(engine, city="belgrade", output=tmp_path / "spent", now=NOW,
        ingest=ingest_ok, process=fail_again, limit=1, continue_on_error=True,
        lifecycle_due=lambda: ([], set()))
    assert report["status"] == "PRIMARY_PARTIAL"
    error = report["processing_errors"][0]
    assert error["error_phase"] == "http_error_5xx"
    assert error["lifecycle_at_error"] == {
        "state": "blocked", "reason": "attempt_budget_exhausted",
        "attempts": 2, "fallback_attempts": 1, "audit_attempts": 0,
    }
    assert "PRIVATE" not in json.dumps(report)
    assert _fallback_required(report)
    report["hosted_gpt_fallback"] = {
        "status": "no_pending_candidates", "materials": [], "model_calls": 0,
    }
    assert not _fallback_required(report)
    for change in (
        {"fallback_required": True}, {"gpt_deferred_count": 1}, {"status": "PRIMARY_FAILED"},
        {"processing_errors": [error, {"raw_item_id": 999}]},
        {"hosted_gpt_fallback": {"status": "provider_unavailable"}},
    ):
        assert _fallback_required({**report, **change})


@pytest.mark.parametrize("quota,probe,ranked", [
    (False, False, False), (True, False, False), (True, True, False),
    (False, True, False), (False, True, True)])
def test_first_only_probe_excludes_previous_errors_and_quota_tail(
        queue, tmp_path, quota, probe, ranked):
    engine, process = queue
    with Session(engine) as session:
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
        prior = begin_window(session, city="belgrade", now=NOW - timedelta(minutes=10))
        prior.status = "partial"
        prior.finished_at = NOW - timedelta(minutes=8)
        prior.details = {**prior.details, "queue_first": True, "queue_only": True,
                         "processing_errors": [{"raw_item_id": i} for i in ids[:3]]}
        if quota:
            errors = [{"raw_item_id": ids[0], "scope": "material_format"},
                      {"raw_item_id": ids[1], "error_phase": "http_error_429"}]
            prior.details = {**prior.details, "queue_first": False, "queue_only": False,
                             "processing_errors": errors[1:] if probe else errors,
                             "quota_fallback_ids": [ids[2]],
                             "batch_preselection": {"full_review_ids": ids[:3]}}
        elif ranked:
            prior.details = {**prior.details, "queue_first": False, "queue_only": False,
                             "processing_errors": [{"raw_item_id": ids[1]}],
                             "batch_preselection": {"status": "ranked",
                                                    "full_review_ids": ids[:3]}}
        elif probe:
            prior.details = {**prior.details, "queue_first": False, "queue_only": False,
                             "processing_errors": [{"raw_item_id": ids[1]}],
                             "batch_preselection": {"status": "fallback",
                                                    "error_stage": "provider",
                                                    "error_type": "GeminiWorkerError",
                                                    "error_phase": "http_error_5xx",
                                                    "full_review_ids": ids[:3]}}
        session.commit()

    report = run_cycle(
        engine, city="belgrade", output=tmp_path / "probe", now=NOW, refresh_until=True,
        ingest=lambda: {**ingest_ok(), "queue_only": True,
                        "queue_first": True, "queue_check": True, "primary_probe": probe},
        process=process, lifecycle_due=lambda: ([], set()),
        first_attempt_deadlines=lambda: {i: NOW + timedelta(hours=3) for i in ids},
        preselect=lambda pool, n: (pool[:n], {"status": "ranked"}), close_window=False,
    )
    assert len(report["processed_raw_item_ids"]) == 5
    assert set(report["processed_raw_item_ids"]).isdisjoint(ids[:3])


@pytest.mark.parametrize(("check", "status", "slots"), [
    (False, "ranked", 5), (True, "ranked", 5), (True, "fallback", 0), (True, "not_needed", 0),
])
def test_fresh_queue_has_own_capacity_and_waits_for_confirmed_comparison(
        queue, tmp_path, check, status, slots):
    engine, process = queue
    with Session(engine) as session:
        ids = list(session.scalars(select(RawItem.id).order_by(RawItem.id)))
    retries = ids[:2]
    reserve = ids[2]
    fresh = set(ids[3:])

    def preselect(pool, count):
        return pool[:count], {"status": status}

    result = run_cycle(engine, city="belgrade", output=tmp_path / "fresh", now=NOW,
        ingest=lambda: {**ingest_ok(), "queue_only": True, "queue_first": True,
                        "queue_check": check},
        process=process, lifecycle_due=lambda: (retries, set()),
        first_attempt_deadlines=lambda: {i: NOW + timedelta(hours=4) for i in fresh | {reserve}},
        deferred_items=lambda session: {reserve},
        reassessment_ids=lambda: pytest.fail("Пересмотр занимает чужое место"),
        lifecycle_fallback_items=lambda: {reserve}, preselect=preselect, close_window=False)
    assert result["status"] == "PRIMARY_PARTIAL", result
    assert result["queue_selection"] == {
        "fresh": slots, "retries_and_audits": 0, "reassessments": 0}
    assert len(result["processed_raw_item_ids"]) == slots
    assert set(result["processed_raw_item_ids"]) <= fresh
    assert result["first_attempts"]["selected"] == slots
    assert result["remaining_due_count"] == 2
    assert not result.get("lifecycle_fallback_ids")
    assert bool(result.get("queue_recovery_paused")) is (slots == 0)
    assert not result["window_complete"]

    full = run_cycle(engine, city="belgrade", output=tmp_path / "next-full",
                     now=NOW + timedelta(minutes=30), refresh_until=True, ingest=ingest_ok,
                     process=process, lifecycle_due=lambda: (retries, set()))
    assert full["processed_raw_item_ids"][:2] == retries


@pytest.mark.parametrize("check,status,limit,extend,expected", [
    (True, "ranked", 8, False, 7), (False, "ranked", 10, False, 9),
    (True, "ranked", 8, True, 9),
    (True, "fallback", 8, True, 0), (True, "not_needed", 8, True, 0),
])
def test_extended_recovery_protects_nearest_media_but_requires_real_comparison(
        queue, tmp_path, check, status, limit, extend, expected):
    engine, process = queue
    with Session(engine) as session:
        other = list(session.scalars(select(RawItem.id)))
        media = load_source_file(Path("cities/belgrade/sources/media_nova.yaml"))
        sync_source(session, "belgrade", media)
        rows = [RawItem(source_id=media.id, external_id=f"pressure-{i}", title=f"Vest {i}",
                        url=f"https://nova.rs/pressure/{i}/", body=f"Podaci za sektor {i}",
                        published_at=NOW - timedelta(hours=5), published_at_precision="instant")
                for i in range(10)]
        session.add_all(rows)
        session.flush()
        urgent = [row.id for row in rows]
        session.commit()
    deadlines = {i: NOW + timedelta(hours=4) for i in other}
    deadlines.update({key: NOW + timedelta(minutes=10 + i) for i, key in enumerate(urgent)})

    def choose(pool, n):
        assert n == 1 and len(pool) > n
        choice = next(i for i in pool if i["raw_item_id"] in other)
        return [choice], {"status": status, "deferred_ids": [
            i["raw_item_id"] for i in pool if i is not choice]}

    result = run_cycle(engine, city="belgrade", output=tmp_path / "recovery", now=NOW,
        ingest=lambda: {**ingest_ok(), "queue_only": True, "queue_first": True,
                        "queue_check": check},
        process=process, limit=limit, newest_first=True, close_window=False,
        extend_media=extend,
        lifecycle_due=lambda: ([], set()), first_attempt_deadlines=lambda: deadlines,
        preselect=choose, freshness_timezone="Europe/Belgrade")
    assert result["status"] == "PRIMARY_PARTIAL", result
    chosen = result["processed_raw_item_ids"]
    assert len(chosen) == (expected + 1 if expected else 0)
    assert set(chosen).intersection(urgent) == set(urgent[:expected])
    assert bool(result.get("queue_recovery_paused")) is (expected == 0)


def test_recovery_pool_keeps_deadlines_roads_and_official_sources_in_order():
    rows = [{"raw_item_id": i, "source": {"ownership": "media"}} for i in range(30)]
    rows[15]["local_road_closure"] = True
    rows[25]["source"]["ownership"] = "official"
    rows[26]["media_pressure_order"] = 0
    rows[27]["early_media_order"] = 0
    rows[28]["urgent_media"] = True
    rows[29]["first_attempt_priority"] = 0
    assert _recovery_pool(rows) == [*rows[:4], rows[15], *rows[25:]]
    for row in rows:
        row["urgent_media"] = True
    assert _recovery_pool(rows) == rows


def test_only_the_next_queue_pass_skips_the_invalid_review(queue, tmp_path):
    engine, process = queue
    attempted = []

    class InvalidReview:
        def generate_json(self, **kwargs):
            return '{"score":"PRIVATE"}'

    def review(raw_id):
        attempted.append(raw_id)
        if len(attempted) == 1:
            _ask_review(InvalidReview(), "facts", "", {}, _FactsResponse)
        return process(raw_id)

    first = tmp_path / "full"
    report = run_cycle(engine, city="belgrade", output=first, now=NOW,
                       ingest=ingest_ok, process=review, continue_on_error=True)
    bad = attempted[0]
    assert len(attempted) == 5 and report["processed_raw_item_ids"] == attempted[1:]
    assert "PRIVATE" not in json.dumps(report)
    assert report["processing_errors"][0]["error_site"].startswith("independent_reviews.py:")
    (first / "server-report.json").write_text(json.dumps(report))
    assert _queue_decision(first) == (True, "isolated_format_error")
    # Обращения между двумя запусками используют собственное окно.
    with Session(engine) as session:
        begin_window(session, city="belgrade", now=NOW + timedelta(minutes=5),
                     submissions_only=True)
    extra = run_cycle(engine, city="belgrade", output=tmp_path / "extra",
                      now=NOW + timedelta(minutes=12), refresh_until=True, close_window=False,
                      ingest=lambda: {"queue_only": True, "failures": 0}, process=process,
                      lifecycle_due=lambda: ([bad], set()), priority_items=lambda: {bad},
                      reassessment_ids=lambda: ([bad], [bad]))
    assert len(extra["processed_raw_item_ids"]) == 5
    assert set(extra["processed_raw_item_ids"]).isdisjoint(attempted)
    assert not extra["window_complete"]
    full = run_cycle(engine, city="belgrade", output=tmp_path / "next",
                     now=NOW + timedelta(minutes=30), refresh_until=True,
                     ingest=ingest_ok, process=process, lifecycle_due=lambda: ([bad], set()))
    assert full["processed_raw_item_ids"][0] == bad


def test_changed_source_skips_primary_and_reserve_only_in_extra_pass(queue, tmp_path):
    from relocant_media.ai.diagnostics import ReviewEvidenceChanged

    engine, process = queue
    attempted = []

    def review(raw_id):
        attempted.append(raw_id)
        if len(attempted) == 1:
            raise ReviewEvidenceChanged("PRIVATE original document")
        return process(raw_id)

    first = tmp_path / "full"
    report = run_cycle(engine, city="belgrade", output=first, now=NOW,
                       ingest=ingest_ok, process=review, continue_on_error=True)
    bad = attempted[0]
    assert report["processing_errors"][0]["scope"] == "evidence_changed"
    assert "PRIVATE" not in json.dumps(report)
    (first / "server-report.json").write_text(json.dumps(report))
    assert _queue_decision(first) == (True, "isolated_material_error")
    extra = run_cycle(engine, city="belgrade", output=tmp_path / "extra",
                      now=NOW + timedelta(minutes=12), refresh_until=True, close_window=False,
                      ingest=lambda: {"queue_only": True, "failures": 0}, process=process,
                      lifecycle_due=lambda: ([bad], set()), priority_items=lambda: {bad},
                      reassessment_ids=lambda: ([bad], [bad]))
    assert extra["queue_isolated_raw_item_id"] == bad
    assert len(extra["processed_raw_item_ids"]) == 5
    assert set(extra["processed_raw_item_ids"]).isdisjoint(attempted)
    assert not extra["window_complete"]


def test_extra_pass_skips_the_5xx_item_even_if_retry_is_due(queue, tmp_path):
    from relocant_media.ai.gemini_process import GeminiWorkerError

    engine, process = queue
    attempted = []

    def review(raw_id):
        attempted.append(raw_id)
        if len(attempted) == 1:
            error = GeminiWorkerError("PRIVATE")
            error.phase = "http_error_5xx"
            error.call_started_at = NOW.isoformat()
            raise error
        return process(raw_id)

    report = run_cycle(engine, city="belgrade", output=tmp_path / "full", now=NOW,
                       ingest=ingest_ok, process=review, continue_on_error=True)
    assert report["processing_errors"][0]["scope"] == "gemini_5xx"
    assert "PRIVATE" not in json.dumps(report)
    bad = attempted[0]
    extra = run_cycle(engine, city="belgrade", output=tmp_path / "extra",
                      now=NOW + timedelta(minutes=12), refresh_until=True, close_window=False,
                      ingest=lambda: {"queue_only": True, "failures": 0}, process=process,
                      lifecycle_due=lambda: ([bad], set()), priority_items=lambda: {bad},
                      reassessment_ids=lambda: ([bad], [bad]))
    assert extra["queue_isolated_raw_item_id"] == bad
    assert len(extra["processed_raw_item_ids"]) == 5
    assert set(extra["processed_raw_item_ids"]).isdisjoint(attempted)


def test_incomplete_provider_response_is_not_a_local_validation_error(queue, tmp_path):
    engine, process = queue
    attempted = []

    def incomplete(raw_id):
        attempted.append(raw_id)
        if len(attempted) == 1:
            raise StructuredOutputError("incomplete")
        return process(raw_id)

    report = run_cycle(engine, city="belgrade", output=tmp_path / "provider", now=NOW,
                       ingest=ingest_ok, process=incomplete, continue_on_error=True)
    assert "scope" not in report["processing_errors"][0]
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert _queue_decision(tmp_path) == (False, "processing_error")


def test_cycle_keeps_gpt_deferred_item_pending_and_processes_other_candidates(queue, tmp_path):
    engine, process = queue
    with Session(engine) as session:
        reserved = session.scalar(select(RawItem.id).order_by(RawItem.id).limit(1))
    assert reserved is not None
    report = run_cycle(engine, city="belgrade", output=tmp_path / "deferred", now=NOW,
        ingest=ingest_ok, process=process, limit=2, deferred_items=lambda _session: {reserved})
    assert report["status"] == "PRIMARY_PARTIAL"
    assert len(report["processed_raw_item_ids"]) == 2
    assert reserved not in report["processed_raw_item_ids"]
    assert report["gpt_deferred_count"] == 1 and report["remaining_count"] == 10
    assert report["remaining_gpt_event_count"] == 1


def test_jev_shadow_annotates_manifest_without_changing_selection(
    queue, tmp_path, monkeypatch,
):
    from relocant_media.ops import primary_cycle

    engine, process = queue
    observed = []

    def fake_rank(candidates, *, city):
        observed.append((len(candidates), city))
        return {"status": "ok", "decision_effect": "none", "signals": []}

    monkeypatch.setattr(primary_cycle, "jev_enabled", lambda: True)
    monkeypatch.setattr(primary_cycle, "rank_shadow", fake_rank)
    result = run_cycle(engine, city="belgrade", output=tmp_path / "jev", now=NOW,
                       ingest=ingest_ok, process=process, limit=2)
    manifest = json.loads((tmp_path / "jev" / "manifest.json").read_text(encoding="utf-8"))

    assert result["processed_raw_item_ids"] == [
        row["raw_item_id"] for row in manifest["candidates"]
    ]
    assert observed == [(2, "belgrade")]
    assert manifest["jev_shadow"]["decision_effect"] == "none"


def test_jev_failure_cannot_block_primary_cycle_or_leak_error(
    queue, tmp_path, monkeypatch,
):
    from relocant_media.ops import primary_cycle

    engine, process = queue

    def failed_rank(candidates, *, city):
        raise RuntimeError("SECRET-UPSTREAM-ERROR")

    monkeypatch.setattr(primary_cycle, "jev_enabled", lambda: True)
    monkeypatch.setattr(primary_cycle, "rank_shadow", failed_rank)
    result = run_cycle(engine, city="belgrade", output=tmp_path / "jev-failed", now=NOW,
                       ingest=ingest_ok, process=process, limit=1)
    manifest_text = (tmp_path / "jev-failed" / "manifest.json").read_text(encoding="utf-8")
    assert result["processed_raw_item_ids"]
    assert json.loads(manifest_text)["jev_shadow"]["status"] == "unavailable"
    assert "SECRET-UPSTREAM-ERROR" not in manifest_text
