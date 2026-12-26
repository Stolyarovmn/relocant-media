"""Проверки очереди на границе независимых проходов."""

from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from test_jev_queue import NOW, article, source

from relocant_media.ai import jev_media
from relocant_media.domain.media_copies import article_text, reviewed_wire_copy, same_media_copy
from relocant_media.domain.media_triage import MediaItem
from relocant_media.ops import jev_queue
from relocant_media.ops.candidates_cli import select_candidates
from relocant_media.ops.editorial_cycle_observation import _triage_counts
from relocant_media.ops.jev_queue import MediaPanel
from relocant_media.ops.primary_cycle import run_cycle
from relocant_media.services import material_lifecycle as life
from relocant_media.services.editorial import _candidate, _event_items
from relocant_media.storage.models import EditorialRun, RawItem, Source
from relocant_media.storage.sqlite_schema import initialize_sqlite

TITLE = "Predstavljena nova knjiga o istoriji gradskog muzeja"
LEAD = "Pisci su razgovarali sa brojnim posetiocima na promociji knjige u gradskoj biblioteci."


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "queue.sqlite"
    initialize_sqlite(path)
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    with Session(engine) as session:
        other = source()
        other.id, other.url = "media_danas", "https://danas.rs/"
        session.add_all([source(), other])
        session.commit()
        yield session
    engine.dispose()


def news(i, title=TITLE, body=LEAD):
    raw = article(i)
    raw.title, raw.body = title, body
    if i % 2:
        raw.source_id, raw.url = "media_danas", f"https://danas.rs/topic/{i}"
    return raw


def sweep(db, now=NOW):
    db.commit()
    result = life.sweep_materials(db, city="belgrade", now=now)
    db.commit()
    return result


def wire_pair():
    title = "Petrović: Posetioci mogu obići novu izložbu u gradskoj biblioteci"
    lead = ("Direktor Marko Petrović je rekao da posetioci mogu obići novu izložbu "
            "u gradskoj biblioteci. U velikoj čitaonici deca mogu videti izdanja starih "
            "knjiga, rukopise i crteže iz privatnih zbirki, uključujući i zbirku muzeja. ")
    tail = ("Organizatori su pripremili poseban program za najmlađe članove biblioteke. "
            "Na ulazu u galeriju ljudi mogu dobiti uputstva za obilazak postavke. "
            "Tokom otvaranja učestvuju učenici srednjih škola i studenti, a o književnosti "
            "razgovaraju sa gostima poznati novinari i pisci iz raznih gradova.")
    old = news(2, "Knjige u gradu i radionice za školarce",
               lead + "Pročitajte još: Najbolje knjige ove godine Kultura 8 "
               "Najbolji strelci u ligi Fudbal 0 "
               + tail.replace("ljudi", "ljuidi").replace("uputstva", "uputsva")
               + " biblioteka pisci")
    return news(1, title + " - Društvo - Dnevni", lead + tail), old


@pytest.mark.parametrize("change", [
    "extra", "time", "number", "negative", "new_title", "different", "revision",
    "new_day", "short", "missing_time", "wrong_host", "same_source", "question",
])
def test_wire_copy_preserves_new_conditions_and_requires_whole_article(change):
    new, old = wire_pair()
    if change == "extra":
        new.body += " Ulaz je besplatan."
    elif change == "time":
        new.title = "Sutra: " + new.title
    elif change == "number":
        new.body = new.body.replace("galeriju", "galeriju 2")
    elif change == "negative":
        new.body = new.body.replace("ljudi mogu", "ljudi ne mogu")
    elif change == "new_title":
        new.title = "Posetioci mogu obići novu izložbu u gradskoj biblioteci do petka"
    elif change == "different":
        new.body = new.body.replace("učenici", "roditelji")
    elif change == "revision":
        new.url += "?__source_revision=2"
    elif change == "new_day":
        new.published_at += timedelta(days=1)
    elif change == "short":
        old.body = new.body = new.body[:200]
    elif change == "missing_time":
        new.published_at = None
    elif change == "wrong_host":
        new.url = "https://private.example/article"
    elif change == "same_source":
        old.source_id, old.url = new.source_id, new.url
    elif change == "question":
        new.title = new.title.partition(" - ")[0] + "?"
    assert not reviewed_wire_copy(_candidate(new), _candidate(old))


@pytest.mark.parametrize("state", [
    "sent", "pending", "stale", "unverified", "uncertain", "not_sent", "other_version",
    "different_post", "tampered", "review_uncertain",
])
def test_wire_copy_requires_saved_event_proof_before_first_attempt(db, state):
    import hashlib

    from test_material_duplicate_review import outcome

    from relocant_media.ai.package import canonical_json
    from relocant_media.services.editorial import _document, _snapshot_member, reviewed_event_proof
    from relocant_media.storage.models import Post, Submission

    new, old = wire_pair()
    assert reviewed_wire_copy(_candidate(new), _candidate(old))
    assert not reviewed_wire_copy(_candidate(old), _candidate(new))
    db.add_all([new, old])
    db.flush()
    source = db.get(Source, old.source_id)
    snapshot = _snapshot_member(old, source)
    result = outcome(_document(old))
    post = Post(city="belgrade", category="transport", status="human_review",
                title=result.draft.title, body=result.draft.body, confidence=.95,
                telegram_message_id=123 if state == "sent" else None)
    db.add(post)
    db.flush()
    payload = result.model_dump(mode="json")
    payload.update(status="human_review", reason="policy_requires_human_review")
    if state == "unverified":
        payload["verification"]["claims"][0]["supported"] = False
    package = {"raw_item_id": old.id, "outcome": dict(payload)}
    digest = hashlib.sha256(canonical_json(package).encode()).hexdigest()
    payload.update(_package=package, _package_sha256=digest)
    if state == "tampered":
        package["version"] = 3
    if state != "not_sent":
        reviewed_digest = "0" * 64 if state == "other_version" else digest
        db.add(Submission(kind="owner_editorial_review", status="pending",
                          telegram_message_id=None if state == "review_uncertain" else 12,
                          payload={"raw_item_id": old.id,
                                   "post_id": post.id + int(state == "different_post"),
                                   "package_sha256": reviewed_digest}))
    db.add(EditorialRun(raw_item_id=old.id, post_id=post.id, created_at=NOW,
                        delivery_status=state if state in {"sent", "uncertain"} else "pending",
                        outcome=payload, evidence={**snapshot, "city": "belgrade",
                                                   "documents": [snapshot]}))
    if state == "stale":
        old.body += " Изменение источника."
    db.flush()
    proof = reviewed_event_proof(db, anchor=new, anchor_source=db.get(Source, new.source_id),
                                 target=old, now=NOW)
    if state in {"pending", "sent"}:
        assert proof and proof.kind == ("reviewed" if state == "pending" else "published")
        data = life.lifecycle_state(db, new.id, now=NOW)
        assert data["reason"] == "event_duplicate_confirmed" and data["attempts"] == 0
        assert data["rejection_review"]["duplicate_of_raw_item"] == old.id
    else:
        assert proof is None


def test_one_queue_slot_and_two_sources_across_retries(db):
    db.add_all([news(1), news(2), news(3, body=LEAD + " Promocija je otkazana.")])
    initial = sweep(db)
    assert set(initial.first_attempt_deadlines) == {1, 3}
    assert 2 in initial.excluded_ids and 2 not in initial.due_ids
    assert life._read_record(db, 2).details["media_leader_raw_id"] == 1
    assert not life.before_attempt(db, 2, now=NOW)
    assert life.before_attempt(db, 1, now=NOW)
    life.after_error(db, 1, "GatewayError", now=NOW)
    followup = sweep(db, NOW + timedelta(minutes=5))
    assert 2 in followup.excluded_ids and 2 not in followup.first_attempt_deadlines
    sources = _event_items(db, anchor=db.get(RawItem, 1),
                           anchor_source=db.get(Source, "media_danas"))
    assert [raw.id for raw, _ in sources] == [1, 2]


@pytest.mark.parametrize("change", ["detail", "date", "street", "negation", "sum"])
def test_shared_full_story_with_extra_detail_or_material_change(db, change):
    title = "Obnova mosta i novi režim za putnike"
    body = ("U Zemunu počinje obnova starog mosta preko reke, uz izmenjen režim saobraćaja. "
            "Putnici tokom radova mogu da koriste redovne autobuse preko susednog mosta. "
            "Radnici će proveriti nosače, zaštitnu ogradu i betonsku konstrukciju. "
            "Gradski sekretarijat je saopštio da će se pešaci kretati obeleženim prolazom "
            "kroz park pored obale, dok će biciklisti morati da koriste put nizvodno. "
            "Radovi počinju 17. januara i koštaju 120 miliona dinara.")
    other = body + " Dežurne ekipe rade u 3 smene."
    if change == "date":
        other = other.replace("17. januara", "18. januara")
    if change == "street":
        other = other.replace("U Zemunu", "U Rakovici")
    if change == "negation":
        other = other.replace("mogu da", "ne mogu da")
    if change == "sum":
        other = other.replace("120", "121")
    a = news(1, title, body)
    b = news(2, title + " u glavnom gradu", other)
    db.add_all([a, b])
    result = sweep(db)
    if change != "detail":
        assert set(result.first_attempt_deadlines) == {1, 2}
        return
    assert len(result.first_attempt_deadlines) == 1
    leader = db.get(RawItem, next(iter(result.first_attempt_deadlines)))
    rows = _event_items(db, anchor=leader, anchor_source=db.get(Source, leader.source_id))
    assert {raw.body for raw, _ in rows} == {body, other}


def test_three_compatible_editions_have_one_slot_and_all_evidence(db):
    third = source()
    third.id, third.url = "media_rts", "https://www.rts.rs/"
    a = news(1, "Nove cene goriva na pumpama", "Cena evrodizela je 221 dinar, "
             "a benzina 181 dinar. Nove cene važe od petka.")
    b = news(2, "Pojeftinilo gorivo", "Litar evrodizela košta 221 dinar, a benzina 181 dinar. "
             "Prethodne nedelje benzin je koštao 184 dinara.")
    c = news(3, "Јефтиније гориво у Србији", "Евродизел кошта 221 динар, бензин 181 динар. "
             "На пумпама ће бити истакнуте нове цене.")
    c.source_id, c.url = third.id, third.url + "vest/3"
    db.add(third)
    db.flush()
    db.add_all([a, b, c])
    result = sweep(db)
    assert len(result.first_attempt_deadlines) == 1
    leader = db.get(RawItem, next(iter(result.first_attempt_deadlines)))
    sources = _event_items(db, anchor=leader, anchor_source=db.get(Source, leader.source_id))
    assert {raw.body for raw, _ in sources} == {a.body, b.body, c.body}
    assert all(life._read_record(db, raw.id).details["media_group_method"] == "story"
               for raw in (a, b, c) if raw != leader)


@pytest.mark.parametrize("change", ["price", "swapped", "correction", "tomorrow", "domain",
                                    "revision", "earlier", "direction", "other_day"])
def test_similar_prices_do_not_prove_identity(db, change):
    a = news(1, "Pojeftinilo gorivo", "Litar evrodizela je 222 dinara, a benzina 184 dinara.")
    b = news(2, "Jeftinije gorivo na pumpama", "Evrodizel košta 222 dinara, benzin 184 dinara.")
    if change == "domain":
        b.url = "https://nova.rs.example.org/vest"
    if change == "revision":
        b.url += "?__source_revision=2"
    if change == "other_day":
        b.published_at -= timedelta(days=1)
    if change == "direction":
        b.title = "Poskupelo gorivo"
    if change == "price":
        b.body = b.body.replace("222", "221")
    if change == "swapped":
        b.body = "Evrodizel košta 184 dinara, benzin 222 dinara."
    b.body = {"earlier": "Prethodne nedelje ", "tomorrow": "Sutra ",
              "correction": "Ispravka: "}.get(change, "") + b.body
    from relocant_media.domain.media_story import Story

    assert not Story(_candidate(a)).matches(Story(_candidate(b)))


def test_later_copy_is_released_if_leader_never_started(db):
    db.add_all([news(1), news(2)])
    sweep(db)
    leader = life._read_record(db, 1)
    life._set(leader, now=NOW, state="blocked", action=None, reason="source_or_evidence_changed")
    assert set(sweep(db).first_attempt_deadlines) == {2}
    assert life.before_attempt(db, 2, now=NOW)


@pytest.mark.parametrize("original,other", [
    ("Od 12. maja", "Od 13. maja"), ("Cena 100 dinara", "Cena 150 dinara"),
    ("", "Događaj je odložen."), ("Do kraja meseca", "Od kraja meseca"),
    ("Usvojeno", "Nije usvojeno"),
    ("Od petka", "Od ponedeljka"), ("Popust 5%", "Popust 5€"),
    ("U Užicu", "U Nišu"), ("Temperatura -5", "Temperatura +5"),
])
def test_change_is_not_a_copy_even_on_jev_signal(original, other):
    left = _candidate(news(1, body=LEAD + original))
    right = _candidate(news(2, body=LEAD + other))
    assert not same_media_copy(left, right, jev=True)


def test_different_alphabets_and_site_furniture(db):
    a = news(1, "Нова књига о Београду - Grad - Dnevni list Danas",
             "Foto: M. M. 3 komentara Писци су се састали у Београду. "
             "Pratite nas na našoj Facebook i Instagram stranici. 3 komentara")
    b = news(2, "Nova knjiga o Beogradu",
             "Foto: Arhiva autor: Beta Kultura 14. dec. 2026. 15:02 0 Podeli vest: "
             "Postavi Nova.rs za omiljeni Google izvor Više Pisci su se sastali u Beogradu.")
    db.add_all([a, b])
    assert len(sweep(db).first_attempt_deadlines) == 1
    assert article_text(b.source_id, b.body) == "Pisci su se sastali u Beogradu."
    assert "15:02" in b.body and "komentara" in a.body


def test_same_title_different_body_and_restricted_sweep(db):
    db.add_all([news(1), news(2), news(4, body="Odluka suda je promenjena u ponedeljak.")])
    db.commit()
    scoped = life.sweep_materials(db, city="belgrade", raw_ids={1, 2}, now=NOW)
    assert set(scoped.first_attempt_deadlines) == {1, 2}
    assert set(sweep(db).first_attempt_deadlines) == {1, 4}


def test_real_selection_filters_once_even_outside_window(db, monkeypatch, tmp_path):
    monkeypatch.setenv("JEV_MEDIA_MODE", "assist")
    monkeypatch.setenv("JEV_ENABLED", "true")
    monkeypatch.setenv("RELOCANT_RUNTIME_PLATFORM", "github-actions")
    monkeypatch.setenv("EDITORIAL_ACTIONS_CHECKPOINT", "true")
    db.add_all(article(i) for i in range(1, 51))
    db.add_all([news(51), news(52)])
    initial = sweep(db)
    assert len(initial.first_attempt_deadlines) == 51
    ids, compared = [], []

    def evaluate(rows, **kwargs):
        ids.extend(int(row["title"].split()[1]) for row in rows
                   if row["title"].startswith("Naslov "))
        for i, row in enumerate(rows):
            if row["title"].startswith("Naslov "):
                kwargs["noise"].add(i)
        return {"status": "ok", "controls_passed": 18}, [False] * len(rows)

    def choose(pool, size):
        compared.extend(row["raw_item_id"] for row in pool)
        return pool[:size], {"status": "ranked", "selected_ids": compared[:size],
                             "deferred_ids": compared[size:]}

    monkeypatch.setattr(jev_queue, "evaluate", evaluate)
    report = run_cycle(
        db.get_bind(), city="belgrade", output=tmp_path / "cycle", now=NOW,
        ingest=lambda: {"queue_only": False, "failures": 0, "raw_items_written": 0},
        process=lambda key: {"status": "skipped"}, preselect=choose, limit=8,
        close_window=True, newest_first=True, freshness_timezone="Europe/Belgrade",
        first_attempt_deadlines=lambda: initial.first_attempt_deadlines,
        lifecycle_due=lambda: ([], set(initial.excluded_ids)),
    )
    db.expire_all()
    after = sweep(db, NOW + timedelta(minutes=3))
    closed = {i for i in ids if life._read_record(db, i).details["reason"] == "jev_noise"}
    assert len(closed) == report["jev_media"]["stats"]["noise_closed"] > 0
    assert len(closed) + len(compared) > 30
    assert not set(compared).intersection(closed | {52})
    assert not set(report["processed_raw_item_ids"]).intersection(closed | {52})
    assert closed | {52} <= after.excluded_ids
    assert len(after.first_attempt_deadlines) == 51 - len(closed)


def evaluated(db, raw):
    panel = MediaPanel(assist=True, cached_only=True)
    row = MediaItem(raw.id, raw.title, raw.body, NOW + timedelta(hours=5), False, True)
    panel.include(row, raw, db.get(Source, raw.source_id))
    digest = panel.items[raw.id][0]
    panel.confirmed[digest] = panel.fingerprints[raw.id]
    panel.flags[digest] = False
    panel.noise.add(digest)
    return panel


@pytest.mark.parametrize("tail", [
    "", " Menjaju se cene struje.", " Опрез због леда.", " Isporučeni su računi.",
    " Zatvoren je most.", " Sutra se primenjuju nova pravila.", " Poledica na putu.",
])
def test_jev_recognizes_rhetoric_before_full_guard(db, monkeypatch, tail):
    title = "Opozicija: politička cena kampanje"
    raw = news(2, title, "Računajući da dolaze izbori, pravili plan. " + LEAD * 8 + tail)
    db.add(raw)
    assert 2 in sweep(db).first_attempt_deadlines
    panel = MediaPanel(assist=True, cached_only=False)
    panel.include(MediaItem(2, title, raw.body[:500], NOW + timedelta(hours=5), False, True),
                  raw, db.get(Source, raw.source_id))

    def request(state, questions, *, model_id):
        yes = {"scope_positive", "change_positive", "detour", "repeat_test1", "update_test2",
               "noise_statement", "politics_statement", "city_concert"}
        scores = {k: 0.99 if k in yes else 0.01 for k in questions}
        scores.update(politics_0=0.87, noise_0=0.89)
        return {"status": "ok", "model": model_id, "probabilities": scores}

    monkeypatch.setattr(jev_media, "_request", request)
    panel.score([{"raw_item_id": 2}])
    assert panel.stats["politics_marked"] == 1
    assert panel.apply(db, now=NOW, protected=set()) == (set() if tail else {2})
    public = _triage_counts({"jev_media": panel.record}, [])["jev_media"]
    assert public["politics_full_guard"] == public["not_confirmed"] == int(bool(tail))
    assert (2 in sweep(db).first_attempt_deadlines) == bool(tail)


@pytest.mark.parametrize("hazard", [
    "Ljudi padaju zbog leda u Beogradu", "Клизави тротоари", "Залеђене улице",
    "Poledica na putu", "Zaleđen kolovoz",
])
def test_jev_does_not_drop_ice_alert_in_lifestyle_section(db, hazard):
    raw = news(2, "Saveti za šetnju", LEAD * 8 + " " + hazard)
    raw.url = "https://nova.rs/magazin/lifestyle/test/"
    db.add(raw)
    assert 2 in sweep(db).first_attempt_deadlines
    panel = evaluated(db, raw)
    assert not panel.decisions(set())
    assert not panel.apply(db, now=NOW, protected=set())
    assert 2 in sweep(db).first_attempt_deadlines


@pytest.mark.parametrize(("lead", "protected"), [
    ("Centar je objavio rezultate.", False), ("Покрет је најавио промену.", False),
    ("Urednik je predstavio nalaze.", False), ("Nove avio-karte.", True),
    ("Објавио је цене авио карата.", True), ("Objavio je da avion kasni.", True),
    ("Sleteo je hidroavion.", True), ("Хидроавион је полетео.", True),
    ("Aleksej Kišjuhas piše.", False), ("Кишјухас, колумниста.", False),
    ("Omiljeni slatkiš.", False), ("Деца воле слаткише.", False),
    ("Kiša u svim krajevima.", True), ("Кишовито јутро.", True),
    ("Prokišnjava krov.", True), ("Прокишњавање крова.", True),
    ("Kišjuhas piše o kiši.", True), ("Кишјухас о кишним данима.", True),
])
def test_practical_air_and_weather_context(db, lead, protected):
    raw = news(2, "Istraživanje: kome građani veruju", lead)
    db.add(raw)
    state = sweep(db)
    panel = MediaPanel(assist=True, cached_only=True)
    select_candidates(db, city="belgrade", since=NOW-timedelta(days=1), until=NOW,
                      limit=30, newest_first=True, prioritize_expiring=True, expanded_pass=True,
                      freshness_timezone="Europe/Belgrade", media_panel=panel,
                      first_attempt_deadlines=state.first_attempt_deadlines)
    assert 2 in panel.items
    assert (2 not in panel.movable) == protected


@pytest.mark.parametrize("tail", [
    "", " Pokrenuta je evakuacija.", " Danas je objavljena pretnja.",
    " Полиција је упозорила грађане.", " Hitno saopštenje.", " Menja se red vožnje.",
    " Na snazi su nove mere.", " Došlo je do napada.", " Vazdušna opasnost.",
    " Promenjena je bezbednosna situacija.", " Prekid snabdevanja.",
])
def test_jev_checks_entire_trust_poll_and_requires_noise_signal(db, tail):
    title = "Истраживање: Коме грађани верују у безбедносним институцијама"
    lead = ("Najviše poverenja imaju u bezbednosne institucije. Rezultati bezbednosnog "
            "barometra. Centar za bezbednosne studije. Bezbednosne snage i policija su "
            "na vrhu liste. Percepcije ukupne bezbednosne situacije pre godinu dana. "
            "Među pretnjama koje ih najviše brinu ispitanici navode korupciju. " + LEAD * 6)
    raw = news(2, title, lead + tail)
    db.add(raw)
    assert 2 in sweep(db).first_attempt_deadlines
    panel = MediaPanel(assist=True, cached_only=True)
    panel.include(MediaItem(2, title, lead[:500], NOW + timedelta(hours=4), False, True),
                  raw, db.get(Source, raw.source_id))
    digest = panel.items[2][0]
    panel.confirmed[digest] = panel.fingerprints[2]
    panel.flags[digest] = False
    panel.screening[digest] = None
    assert not panel.decisions(set())
    panel.screening.clear()
    panel.noise.add(digest)
    assert not panel.decisions({2})
    assert panel.decisions(set()) == {2: ("jev_noise", None, False)}
    assert panel.apply(db, now=NOW, protected=set()) == (set() if tail else {2})
    assert (2 in sweep(db).first_attempt_deadlines) == bool(tail)


@pytest.mark.parametrize("tail", [
    "", " Zatvorena ulica.", " Затворена пијаца.", " Povlačenje proizvoda.",
    " Kontaminacija hrane.", " Otkriven je alergen.", " Trovanje hranom.",
    " Povećan rizik.", " Ministarstvo upozorava.", " Lek se izdaje na recept.",
    " Повучена серија.", " Не ради продавница.", " Nestašica vode.",
    " Koncert je otkazan.", " Nove dozvole za rad.", " Potvrđena salmonela.",
])
def test_jev_cooking_phrases_only_for_noise_and_not_alerts(db, tail):
    title = "Recept dana za čorbu od povrća"
    lead = "Sipajte u šerpu i nemojte dozvoliti da provri. " + LEAD * 8
    raw = news(2, title, lead + " Чувајте два дана у добро затвореној посуди." + tail)
    db.add(raw)
    assert 2 in sweep(db).first_attempt_deadlines
    panel = MediaPanel(assist=True, cached_only=True)
    panel.include(MediaItem(2, title, lead[:500], NOW + timedelta(hours=4), False, True),
                  raw, db.get(Source, raw.source_id))
    digest = panel.items[2][0]
    panel.confirmed[digest] = panel.fingerprints[2]
    panel.flags[digest] = False
    panel.screening[digest] = None
    assert not panel.decisions(set())
    panel.screening.clear()
    panel.noise.add(digest)
    assert not panel.decisions({2})
    assert panel.decisions(set()) == {2: ("jev_noise", None, False)}
    assert panel.apply(db, now=NOW, protected=set()) == (set() if tail else {2})
    assert (2 in sweep(db).first_attempt_deadlines) == bool(tail)


@pytest.mark.parametrize(("title", "lead"), [
    ("Kako soliti meso", "Kada se vodi rasprava o tome kako kotleti da zadrže više vode, "
     "pravilno soljenje neće pomoći ako kotlete dugo pečete."),
    ("Glumac o ulozi u filmu", "U hororu Strava u ulici Brestova odluku koja mu je otvorila "
     "vrata nije doneo samo reditelj."),
    ("Studio snima dokumentarac o glumcu", "Reditelj najavljuje dokumentarni serijal."),
])
@pytest.mark.parametrize("tail", [
    "", " Ulica u centru je zatvorena.", " Прекид снабдевања водом.",
    " Nova pravila za dokumenta.", " Izmena saobraćaja.", " Napad na građane.",
    " Otkrivena opasnost.", " Festival počinje sutra.", " Bez struje.",
])
def test_jev_entertainment_and_cooking_check_full_story(db, title, lead, tail):
    raw = news(2, title, lead + " " + LEAD * 8 + tail)
    db.add(raw)
    assert 2 in sweep(db).first_attempt_deadlines
    panel = MediaPanel(assist=True, cached_only=True)
    panel.include(MediaItem(2, title, raw.body[:500], NOW + timedelta(hours=4), False, True),
                  raw, db.get(Source, raw.source_id))
    digest = panel.items[2][0]
    panel.confirmed[digest] = panel.fingerprints[2]
    panel.flags[digest] = False
    panel.screening[digest] = None
    assert not panel.decisions(set())
    panel.screening.clear()
    panel.noise.add(digest)
    assert panel.decisions(set()) == {2: ("jev_noise", None, False)}
    assert not panel.decisions({2})
    assert panel.apply(db, now=NOW, protected=set()) == (set() if tail else {2})
    assert (2 in sweep(db).first_attempt_deadlines) == bool(tail)


@pytest.mark.parametrize("tail", ["", " Ulica ostaje zatvorena.", " Nema vode u gradu."])
def test_jev_noise_checks_complete_word_across_lead_boundary(db, tail):
    prefix = "Kako soliti kotlete. "
    phrase = "se vodi rasp"
    lead = prefix + " " * (500 - len(prefix) - len(phrase)) + phrase
    raw = news(2, "Kako soliti meso",
               lead + "rava. Ne možemo da utičemo na količinu tečnosti." + tail)
    db.add(raw)
    assert 2 in sweep(db).first_attempt_deadlines
    panel = MediaPanel(assist=True, cached_only=True)
    panel.include(MediaItem(2, raw.title, lead, NOW + timedelta(hours=4), False, True),
                  raw, db.get(Source, raw.source_id))
    digest = panel.items[2][0]
    assert 2 in panel.noise_only and 2 not in panel.deferrable
    panel.confirmed[digest] = panel.fingerprints[2]
    panel.flags[digest] = False
    panel.noise.add(digest)
    assert panel.apply(db, now=NOW, protected=set()) == (set() if tail else {2})


@pytest.mark.parametrize("detail", [
    "Premijera filma.", "Бесплатна пројекција.", "Nasilje nad ženama.",
    "Ulaznice za bioskop.", "Glumac stiže u Beograd.", "U ulici Brestova.",
    "Ponesite dokument.", "Novi termin prikazivanja.", "Radno vreme blagajne.",
])
def test_jev_preserves_screenings_documents_and_alerts(detail):
    from relocant_media.domain.media_triage import can_defer_media

    item = MediaItem(1, "Studio snima dokumentarac", "Reditelj govori. " + detail,
                     NOW + timedelta(hours=4), False, True)
    assert not can_defer_media(item, noise=True)


@pytest.mark.parametrize(("title", "body"), [
    ("Recept na papiru", "Držati u zatvorenoj tegli."),
    ("Uputstvo za stanare", "Vodu iz šerpe držati u zatvorenoj posudi."),
    ("Recept za ručak", "Rerna je vruća. Ulaz je zatvoren."),
])
def test_jev_does_not_assume_a_recipe_from_one_word(db, title, body):
    raw = news(2, title, body + " " + LEAD)
    db.add(raw)
    assert 2 in sweep(db).first_attempt_deadlines
    assert not evaluated(db, raw).decisions(set())


def test_jev_removed_for_all_passes_and_record_preserved(db):
    raw = news(2)
    db.add(raw)
    assert 2 in sweep(db).first_attempt_deadlines
    panel = evaluated(db, raw)
    assert panel.apply(db, now=NOW, protected=set()) == {2}
    assert panel.stats["noise_closed"] == 1
    for minutes in (1, 5, 65):
        later = NOW + timedelta(minutes=minutes)
        current = sweep(db, later)
        assert 2 in current.excluded_ids and 2 not in current.first_attempt_deadlines
        assert not life.before_attempt(db, 2, now=later, channel="fallback")
        assert not life.before_attempt(db, 2, now=later)
        data = life._read_record(db, 2).details
        assert data["reason"] == "jev_noise" and data["attempts"] == 0


@pytest.mark.parametrize("tail", [
    "", " Pregled u klinici.", " Pomoć za porodice.", " Nova radna dozvola.",
    " Obustavljen saobraćaj.", " Упозорење на опасност.", " Zdravlje pacijenata.",
])
def test_jev_advice_uses_context_only_for_noise_and_checks_whole_article(db, tail):
    raw = news(2, "Pet navika srećnih ljudi",
               "Može vam pomoći da sebi dozvolite da uživate. "
               "To je povezano sa zdravljem mozga. " + LEAD * 8 + tail)
    db.add(raw)
    assert 2 in sweep(db).first_attempt_deadlines
    panel = evaluated(db, raw)
    digest = panel.items[2][0]
    panel.noise.clear()
    panel.screening[digest] = None
    assert not panel.decisions(set())
    panel.screening.clear()
    panel.noise.add(digest)
    assert panel.apply(db, now=NOW, protected=set()) == (set() if tail else {2})
    assert (2 in sweep(db).first_attempt_deadlines) == bool(tail)


@pytest.mark.parametrize("tail", [
    "", " Tokom boravka u Srbiji.", " Privremeni boravak u Skoplju.",
    " Otvoreni su dosijei.", " Pretnja građanima.", " Rok za registraciju.",
    " Strancima je potreban pasoš.", " Promena zakona.", " Нове дозволе.",
    " Kvar bezbednosnog sistema.", " Otvoren je šalter.", " Tokom boravka u inostranstvu.",
])
def test_jev_visit_is_not_a_residency_change(db, tail):
    raw = news(2, "Opozicija o radu parlamenta",
               "Tokom boravka u Skoplju kritikovao je bezbednosne službe. "
               "Govorio je o zakonskoj i ustavnoj ulozi. " + LEAD * 8 + tail)
    db.add(raw)
    assert 2 in sweep(db).first_attempt_deadlines
    panel = evaluated(db, raw)
    assert not panel.decisions(set())
    panel.noise.clear()
    panel.screening[panel.items[2][0]] = None
    assert panel.apply(db, now=NOW, protected=set()) == (set() if tail else {2})
    assert (2 in sweep(db).first_attempt_deadlines) == bool(tail)


@pytest.mark.parametrize("tail", ["", " Bez vode u petak.", " Rastu cene karata.",
                                  " Odluka o boravku stranaca.", " Prevoz ne radi.",
                                  " Отказан је скуп.", " Rok za prijavu je sutra."])
def test_political_idiom_does_not_mask_literal_impact_in_full_text(db, tail):
    title = "Premijer o tome kako se vodi država"
    lead = "Платио је политичку цену." + LEAD * 8
    raw = news(2, title, lead + tail)
    db.add(raw)
    sweep(db)
    panel = MediaPanel(assist=True, cached_only=True)
    panel.include(MediaItem(2, title, lead[:280], NOW + timedelta(hours=4), False, True),
                  raw, db.get(Source, raw.source_id))
    digest = panel.items[2][0]
    panel.confirmed[digest] = panel.fingerprints[2]
    panel.flags[digest] = False
    panel.noise.add(digest)
    assert not panel.decisions(set())
    panel.noise.clear()
    panel.screening[digest] = None
    assert panel.decisions(set()) == {2: ("jev_politics", None, False)}
    assert panel.apply(db, now=NOW, protected=set()) == (set() if tail else {2})
    assert (2 in sweep(db).first_attempt_deadlines) == bool(tail)


@pytest.mark.parametrize(("politics", "title", "detail", "literal"), [
    (True, "Predsednik kao most političkih promena",
     "Donosio odluke u teškim situacijama.", " Most na reci je neprohodan."),
    (False, "Празнична литургија у храму",
     "Породица је школа вере. Темељи здравог друштва. Наредне недеље.", " Школски час."),
])
@pytest.mark.parametrize("tail", ["", "literal", " Pozivaju građane.", " Incident u gradu.",
                                  " Lekar upozorava.", " U Beogradu.", " Rok ističe sutra.",
                                  " Nova naredba.", " Prevoz ne radi.", " Otkazan je let."])
def test_jev_context_requires_matching_label_and_checks_full_text(
        db, politics, title, detail, literal, tail):
    raw = news(2, title, detail + " " + LEAD * 9 + (literal if tail == "literal" else tail))
    db.add(raw)
    assert 2 in sweep(db).first_attempt_deadlines
    panel = MediaPanel(assist=True, cached_only=True)
    panel.include(MediaItem(2, title, raw.body[:500], NOW + timedelta(hours=5), False, True),
                  raw, db.get(Source, raw.source_id))
    digest = panel.items[2][0]
    panel.confirmed[digest] = panel.fingerprints[2]
    panel.flags[digest] = False
    assert 2 not in panel.deferrable
    if politics:
        assert 2 not in panel.noise_only
        panel.screening[digest] = None
    else:
        assert 2 not in panel.politics_only
        panel.noise.add(digest)
    assert not panel.decisions({2})
    assert panel.decisions(set())
    assert panel.apply(db, now=NOW, protected=set()) == (set() if tail else {2})
    assert (2 in sweep(db).first_attempt_deadlines) == bool(tail)


def test_real_impact_beyond_excerpt_overrides_model(db):
    raw = news(2, body=LEAD * 10 + " Važna izmena saobraćaja.")
    db.add(raw)
    sweep(db)
    panel = evaluated(db, raw)
    panel.deferrable.add(2)
    assert panel.decisions(set())
    assert not panel.apply(db, now=NOW, protected=set())
    assert 2 in sweep(db).first_attempt_deadlines


@pytest.mark.parametrize("kind", ["active", "sent", "skipped", "update"])
def test_jev_repeat_needs_working_leader_or_confirmed_history(db, kind):
    a = news(1)
    b = news(2, body=LEAD + (" Promocija je odložena." if kind == "update"
                             else " Stigli su gosti."))
    db.add_all([a, b])
    assert len(sweep(db).first_attempt_deadlines) == 2
    panel = evaluated(db, b)
    digest = panel.items[2][0]
    panel.noise.clear()
    if kind == "active":
        panel.include(MediaItem(1, a.title, a.body, NOW + timedelta(hours=4), False, True),
                      a, db.get(Source, a.source_id))
        peer = panel.items[1][0]
        panel.confirmed[peer] = panel.fingerprints[1]
    else:
        db.add(EditorialRun(raw_item_id=1, outcome={"status": "skipped",
                                                    "reason": "ranking_rejected"},
                            delivery_status="sent" if kind != "skipped" else None, evidence={}))
        db.commit()
        panel.restore([], session=db, now=NOW)
        peer = next(iter(panel.past))
    panel.screening[digest] = peer
    closed = panel.apply(db, now=NOW, protected=set())
    if kind in {"skipped", "update"}:
        assert not closed
    else:
        assert closed == {2}
        data = life._read_record(db, 2).details
        assert data["reason"] == ("media_story_grouped" if kind == "active" else "jev_repeat")
        assert data["media_leader_raw_id"] == 1
        assert panel.stats["repeat_closed"] == 1


@pytest.mark.parametrize("case", ["changed", "protected", "old_cache", "observe", "failed",
                                  "review", "quality", "started"])
def test_jev_cannot_close_on_stale_or_unsafe_decision(db, case):
    raw = news(2)
    db.add(raw)
    sweep(db)
    panel = evaluated(db, raw)
    if case == "changed":
        raw.body += " Dodatak."
        db.commit()
    if case == "old_cache":
        panel.confirmed.clear()
    if case == "observe":
        panel.assist = False
    if case == "failed":
        panel.stats["status"] = "unavailable"
    if case == "review":
        panel.flags[panel.items[2][0]] = True
    if case == "quality":
        panel.stats["useful_marked"] = 1
    if case == "started":
        assert life.before_attempt(db, 2, now=NOW)
    assert not panel.apply(db, now=NOW, protected={2} if case == "protected" else set())
    assert life._read_record(db, 2).status != "blocked"
