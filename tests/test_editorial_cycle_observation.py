import hashlib
import json
import sqlite3
from datetime import UTC, datetime

import pytest

from relocant_media.ops import editorial_cycle_observation as observation
from relocant_media.ops.editorial_cycle_observation import observe_cycle, observe_day


@pytest.mark.parametrize("modified_field", [None, "run_id", "run_attempt", "snapshot_sha256"])
def test_committed_receipt_reads_only_the_matching_local_snapshot(
    tmp_path, monkeypatch, capsys, modified_field,
):
    snapshot = tmp_path / "editorial.sqlite3"
    snapshot.write_bytes(b"saved")
    receipt = tmp_path / "observation-receipt.json"
    started_at = "2026-11-24T18:00:00+00:00"
    proof = {
        "run_id": "123",
        "run_attempt": "2",
        "snapshot_sha256": hashlib.sha256(b"saved").hexdigest(),
        "started_at": started_at,
    }
    if modified_field:
        proof[modified_field] = "1"
    receipt.write_text(json.dumps(proof), encoding="utf-8")
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setattr("sys.argv", [
        "editorial_cycle_observation", "--snapshot", str(snapshot), "--receipt", str(receipt),
    ])

    def unexpected_ssh(*args):
        pytest.fail("The local receipt must not use SSH")

    monkeypatch.setattr(observation, "SSHStateClient", unexpected_ssh)

    def load_cycle(path, lower_bound):
        assert path == snapshot and lower_bound == started_at
        return {"status": "success"}

    monkeypatch.setattr(observation, "observe_cycle", load_cycle)
    day = {"standalone_published_count": 1}
    monkeypatch.setattr(observation, "observe_day", lambda path, now: day)
    if modified_field:
        with pytest.raises(SystemExit) as error:
            observation.main()
        assert error.value.code == 1
        assert json.loads(capsys.readouterr().out) == {"cycle_observation_error_type": "ValueError"}
    else:
        observation.main()
        assert json.loads(capsys.readouterr().out) == {
            "editorial_cycle_observation": {"status": "success"},
            "editorial_day_observation": day,
        }


def test_media_approval_stops_do_not_label_every_failed_draft_sensitive():
    from relocant_media.ops.editorial_cycle_observation import _approval_stop

    facts = {"role": "facts", "verdict": "approve",
             "facts_check": {"publication_scope": "ordinary_local"}}
    utility = {"role": "utility", "verdict": "reject", "flags": ["PRIVATE"]}
    outcome = {"_package": {"reviews": [utility, facts]}}
    assert _approval_stop({}) == "category_or_source"
    assert _approval_stop(outcome) == "review_blocked"
    assert _approval_stop({**outcome, "ranking": {"category": "health"}}) == "category_or_source"
    facts["facts_check"]["publication_scope"] = "uncertain"
    assert _approval_stop(outcome) == "uncertain"
    facts["facts_check"]["publication_scope"] = "sensitive_substance"
    assert _approval_stop(outcome) == "sensitive"
    assert _approval_stop({**outcome, "_lifecycle_block": {
        "previous_reason": "draft_coverage_unsupported"}}) == "coverage"


def test_media_first_attempts_keep_only_known_reasons_and_recent_windows():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE scheduler_run(id, task_key, status, details, started_at, city, task_type);
            CREATE TABLE source(id, city, ownership, source_type);
            CREATE TABLE raw_item(id, source_id);
            INSERT INTO source VALUES ('a', 'belgrade', 'media', 'news_media'),
                                      ('b', 'belgrade', 'official', 'news_media');
            INSERT INTO scheduler_run VALUES
                (100, 'editorial-primary:belgrade', 'partial', '{}', '2026-12-15T08:00:00Z',
                 'belgrade', 'editorial_primary'),
                (101, 'editorial-primary:belgrade', 'partial', '{}', '2026-12-15T09:00:00Z',
                 'belgrade', 'editorial_primary');
        """)
        start, end = "2026-12-15T07:00:00Z", "2026-12-15T10:00:00Z"
        for ident, change in enumerate((
            {}, {"updated_at": "2026-12-15T08:15:00Z", "reason": "event_duplicate_confirmed"},
            {"reason": "PRIVATE"}, {"fallback_attempts": 1}, {"attempts": 1},
            {"first_seen_at": end}, {"lifecycle_root_raw_id": 1}, {"replacement_raw_item_id": 2},
            {"status": "waiting", "reason": "primary_quota_cooldown"},
            {"status": "waiting", "deadline_at": "2026-12-15T11:31:00Z"},
            {"source": "b"}, {"updated_at": "2026-12-15T11:45:00Z"}, {"audit_attempts": 1},
            {"first_seen_at": end, "reason": "media_story_grouped"},
            {"reason": "jev_repeat"}, {"reason": "jev_politics"}, {"reason": "jev_noise"},
        ), 1):
            db.execute("INSERT INTO raw_item VALUES (?, ?)", (ident, change.pop("source", "a")))
            status = change.pop("status", "blocked")
            data = {"raw_item_id": ident, "first_seen_at": start, "updated_at": end,
                    "attempts": 0, "fallback_attempts": 0, "audit_attempts": 0,
                    "delivery_attempts": 0, "reason": "source_or_evidence_changed",
                    "deadline_at": "2026-12-15T11:29:00Z", **change}
            db.execute("""INSERT INTO scheduler_run VALUES
                (?, 'lifecycle', ?, ?, ?, 'belgrade', 'material_lifecycle')""",
                       (ident, status, json.dumps(data), start))
        report = observation._media_first_attempts(db, (start, end))
    assert report == {
        "waiting": 2, "quota_waiting": 1, "within_90m": 1,
        "closed_today": {"event_duplicate_confirmed": 1, "source_or_evidence_changed": 1,
                         "media_story_grouped": 1, "jev_politics": 1, "jev_noise": 1,
                         "jev_repeat": 1, "other": 1},
        "closed_by_window": [
            {"since_run_id": 101, "counts": {
                "source_or_evidence_changed": 1, "other": 1, "media_story_grouped": 1,
                "jev_politics": 1, "jev_noise": 1, "jev_repeat": 1}},
            {"since_run_id": 100, "counts": {"event_duplicate_confirmed": 1}},
        ],
    }


def test_media_owner_backlog_separates_waiting_and_exhausted_across_midnight():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE scheduler_run(city, task_type, status, details);
            CREATE TABLE raw_item(id, source_id);
            CREATE TABLE source(id, city, ownership, source_type);
            INSERT INTO source VALUES ('a', 'belgrade', 'media', 'news_media');
            INSERT INTO source VALUES ('b', 'belgrade', 'reader', 'news_media');
        """)
        now, later = "2026-12-21T01:00:00Z", "2026-12-21T02:00:00Z"
        base = {"state": "waiting", "next_action": "owner_prepare", "deadline_at": later,
                "first_seen_at": "2026-12-20T23:59:00Z"}
        for key, change in enumerate((
            {}, {"owner_prepare_attempts": 2}, {"next_action": "owner_approval"},
            {"deadline_at": now}, {"owner_prepare_after": later},
            {"owner_prepare_attempts": 2, "owner_prepare_interrupted": "http_error_5xx",
             "owner_prepare_after": later, "owner_gemini_until": later},
            {"owner_prepare_attempts": 2, "owner_gemini_until": later},
            {"owner_prepare_attempts": 2, "owner_gemini_until": now},
            {"owner_prepare_attempts": 3, "owner_prepare_interrupted": "http_error_5xx"},
            {"lifecycle_root_raw_id": 1}, {"next_action": "prepare"}, {"private": True},
        ), start=1):
            db.execute("INSERT INTO raw_item VALUES (?, ?)", (key, "b" if "private" in change
                                                              else "a"))
            row = {**base, **change, "raw_item_id": key}
            db.execute("INSERT INTO scheduler_run VALUES ('belgrade','material_lifecycle',?,?)",
                       (row["state"], json.dumps(row)))
        assert observation._media_owner_backlog(db, now) == {
            "past_deadline": 1, "attempts_exhausted": 3, "owner_approval": 1,
            "gemini_paused": 2, "retry_later": 1, "awaiting_check": 1,
        }


def test_audit_backlog_counts_paused_older_topics_without_changing_due_count():
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE scheduler_run(city, task_type, status, details)")
        base = {"next_action": "audit_rejection", "reason": "primary_quota_cooldown",
                "state": "waiting", "first_seen_at": "2026-12-20T23:59:00Z",
                "deadline_at": "2026-12-21T03:00:00Z", "next_attempt_at": "2026-12-21T03:00:00Z"}
        for change in ({}, {"deadline_at": "2026-12-21T05:00:00Z"},
                       {"deadline_at": "2026-12-21T01:00:00Z", "reason": "untrusted"},
                       {"state": "blocked"}, {"next_action": "owner_prepare"},
                       {"lifecycle_root_raw_id": 5}):
            data = {**base, **change}
            db.execute("INSERT INTO scheduler_run VALUES ('belgrade','material_lifecycle',?,?)",
                       (data["state"], json.dumps(data)))
        assert observation._waiting_audits(db, "2026-12-21T02:00:00Z") == {
            "waiting": 3, "quota_until_deadline": 1, "within_60m": 1, "past_deadline": 1,
        }


def test_daily_audit_uses_belgrade_day_and_keeps_only_sanitized_public_status(tmp_path):
    snapshot = tmp_path / "snapshot.sqlite3"
    with sqlite3.connect(snapshot) as db:
        db.executescript("""
            CREATE TABLE post(id, city, telegram_message_id, category, published_at, title, body);
            CREATE TABLE source(id, city);
            CREATE TABLE raw_item(id, source_id);
            CREATE TABLE editorial_run(post_id, raw_item_id, delivery_status, outcome, created_at);
            CREATE TABLE scheduler_run(id, task_key, status, details, started_at, city, task_type);
            CREATE TABLE submission(id, kind, payload, status, created_at);
            INSERT INTO source VALUES ('a', 'belgrade');
            INSERT INTO source VALUES ('bgsaobracaj_notices', 'belgrade');
            INSERT INTO source VALUES ('eds_belgrade_outages_today', 'belgrade');
            INSERT INTO source VALUES ('beoelektrane_network_works', 'belgrade');
        """)
        reader = {"reader_intake": True, "text": "PRIVATE reader text",
                  "reader_publication": {"ownership": "own", "permission": "allow"}}
        for ident, payload, status in [
            (1, reader, "reader_review"),
            (2, reader, "reader_review"),
            (3, {**reader, "reader_resolution": {"outcome": "published"}}, "closed"),
            (4, {**reader, "test_only": True}, "reader_review"),
            (5, {"text": "PRIVATE channel tip"}, "waiting_primary"),
        ]:
            db.execute("INSERT INTO submission VALUES (?, 'news_tip', ?, ?, ?)",
                       (ident, json.dumps(payload), status, "2026-11-17T08:00:00+00:00"))
        # Полночь Белграда = 23:00 UTC накануне; вчерашний пост не входит.
        map_url = "https://t.me/relocant_media_belgrade_bot?startapp=places_event_0123456789abcdef0123"
        for number, published, category, title, body, outcome in [
            (125, "2026-11-16T22:59:00+00:00", "events", "Выставка", "", {}),
            (126, "2026-11-16T23:01:00+00:00", "transport", "Перекрытие", "", {"_package": {
                "presentation": {"source_map": {"url": "https://example.org/PRIVATE"}},
            }}),
            (128, "2026-11-17T10:36:00+00:00", "events",
             "Концерт", "Площадка: городской зал.", {"_rich_delivery": {
                 "map_url": map_url, "state": "sent", "message_ids": [128],
             }}),
            (130, "2026-11-18T00:00:00+00:00", "events", "Концерт", "", {}),
            (131, "2026-11-17T11:37:00+00:00", "events",
             "Как подключиться к ярмарке", "Участвовать можно онлайн.", {}),
            (132, "2026-11-17T12:38:00+00:00", "culture",
             "Выставка", "Где: городской музей.", {"_rich_delivery": {
                 "map_url": map_url, "state": "sent", "message_ids": [128],
             }}),
            (133, "2026-11-17T13:39:00+00:00", "utilities",
             "Отключение воды", "", {"_rich_delivery": {
                 "map_url": "https://example.org/unrelated", "state": "sent", "message_ids": [133],
             }}),
            (134, "2026-11-17T14:40:00+00:00", "transport",
             "Изменение движения", "", {"_rich_delivery": {
                 "map_url": map_url, "state": "uncertain", "message_ids": [134],
             }}),
            (135, "2026-11-17T15:01:00+00:00", "transport",
             "Пограничный переход у Бачки работает круглосуточно", "", {"_package": {
                 "presentation": {"source_map": {"url": "https://example.org/PRIVATE"}},
             }}),
            (136, "2026-11-17T15:02:00+00:00", "transport",
             "Air Montenegro скорректирует рейсы", "Это рейсы из Белграда в Тиват.", {}),
            (137, "2026-11-17T15:03:00+00:00", "transport",
             "В Белграде изменится график рейсов", "Подробности уточняются.", {}),
            (138, "2026-11-17T15:04:00+00:00", "city",
             "Городская история", "", {"_rich_delivery": {
                 "map_url": map_url, "state": "sent", "message_ids": [138],
             }}),
            (139, "2026-11-17T15:05:00+00:00", "transport",
             "В Белграде перекроют улицу Первомайскую", "", {}),
            (140, "2026-11-17T15:06:00+00:00", "utilities",
             "Изменения в работе коммунальной службы", "", {}),
            (141, "2026-11-17T15:07:00+00:00", "utilities",
             "В городе пройдут работы на тепловой сети", "", {}),
        ]:
            db.execute("INSERT INTO post VALUES (?, 'belgrade', ?, ?, ?, ?, ?)",
                       (number, number, category, published, title, body))
            source_id = {
                126: "bgsaobracaj_notices",
                133: "eds_belgrade_outages_today",
                141: "beoelektrane_network_works",
            }.get(number, "a")
            db.execute("INSERT INTO raw_item VALUES (?, ?)", (number, source_id))
            db.execute("INSERT INTO editorial_run VALUES (?, ?, 'sent', ?, ?)",
                       (number, number, json.dumps(outcome), published))
        db.execute("INSERT INTO raw_item VALUES (999, 'a')")
        db.execute("INSERT INTO editorial_run VALUES (NULL, 999, 'pending', ?, ?)", (
            json.dumps({"status": "human_review", "reason": "PRIVATE TOKEN:secret"}),
            "2026-11-17T08:00:00+00:00",
        ))
        rejected = {"status": "skipped", "reason": "ranking_rejected"}
        blocked = {
            "status": "blocked", "reason": "lifecycle_separate_publication_approval_required",
        }
        lifecycle_rejection = {**blocked, "_lifecycle_block": {
            "previous_status": "skipped", "previous_reason": "ranking_rejected",
        }}
        manual = {"status": "human_review", "reason": "policy_requires_human_review"}
        package = {**manual, "_package": {}, "_package_sha256": "a"*64}
        db.execute("INSERT INTO submission VALUES (6, 'owner_editorial_review', ?, 'pending', ?)",
                   (json.dumps({"raw_item_id": 606, "package_sha256": "a"*64}),
                    "2026-11-17T20:00:00Z"))
        db.execute("INSERT INTO submission VALUES (7, 'owner_editorial_review', ?, 'pending', ?)",
                   (json.dumps({"raw_item_id": 605, "package_sha256": "b"*64}),
                    "2026-11-17T20:00:00Z"))
        for item_id, post_id, decision in [
            (604, 604, manual), (605, 605, package), (606, 606, package),
            (607, 607, {"status": "blocked", "reason": "lifecycle_unsupported_repair",
                        "_lifecycle_block": {"previous_status": "human_review",
                                             "previous_reason": "policy_requires_human_review"}}),
            (608, None, {"status": "blocked", "reason": "lifecycle_material_deadline_exceeded",
                         "_lifecycle_block": {"previous_status": "human_review",
                                              "previous_reason": "PRIVATE"}}),
            (609, None, {"status": "blocked", "reason": "lifecycle_unsupported_repair",
                         "_lifecycle_block": {
                             "previous_status": "human_review",
                             "previous_reason": "source_changed_requires_review",
                         }}),
            (600, None, rejected),
            (601, None, lifecycle_rejection),
            (602, None, blocked),
            (603, 603, lifecycle_rejection),
        ]:
            db.execute("INSERT INTO raw_item VALUES (?, 'a')", (item_id,))
            if post_id is not None:
                db.execute(
                    "INSERT INTO post (id, city, category) VALUES (?, 'belgrade', 'health')",
                    (post_id,),
                )
            db.execute("INSERT INTO editorial_run VALUES (?, ?, 'pending', ?, ?)", (
                post_id, item_id, json.dumps(decision), "2026-11-17T19:59:00+00:00",
            ))
        db.execute("""
            INSERT INTO scheduler_run VALUES
            (1, 'editorial-primary:belgrade', ?, ?, ?, 'belgrade', 'editorial_primary')
        """, (
            "partial", json.dumps({"gpt_deferred_count": 6, "remaining_count": 100,
                                   "processed_raw_item_ids": [600, 601, 602, 603]}),
            "2026-11-17T20:00:00+00:00",
        ))
        for raw, day in [(610, 17), (611, 16)]:
            date = f"2026-11-{day}T08:00:00Z"
            db.execute("INSERT INTO raw_item VALUES (?, 'a')", (raw,))
            db.execute("INSERT INTO editorial_run VALUES (NULL, ?, 'pending', ?, ?)", (
                raw, json.dumps({"status": "human_review",
                                 "reason": "source_changed_requires_review"}), date,
            ))
            db.execute("""
                INSERT INTO scheduler_run VALUES
                (?, ?, 'blocked', ?, ?, 'belgrade', 'material_lifecycle')
            """, (raw, f"material-lifecycle:belgrade:{raw}", json.dumps({
                "raw_item_id": raw, "reason": "unsupported_repair", "updated_at": date,
                "closed_before_selection": True,
            }), date))
        for ident, raw, date, city, status, reason, replacement in [
            (2, 500, "2026-11-16T22:15:00Z", "belgrade", "delivered", "sent", 128),
            (3, 501, "2026-11-17T02:25:00Z", "belgrade", "blocked",
             "material_deadline_exceeded", None),
            (4, 999, "2026-11-17T06:59:59Z", "belgrade", "ready", "waiting", None),
            (5, 503, "2026-11-17T07:00:00Z", "belgrade", "ready", "waiting", None),
            (6, 504, "2026-11-17T01:57:00Z", "belgrade", "ready", "waiting", None),
            (7, 505, "2026-11-17T02:25:00Z", "novi_sad", "ready", "waiting", None),
            (8, 504, "2026-11-17T07:00:00Z", "belgrade", "ready", "waiting", None),
            (9, 506, "2026-11-16T21:59:59Z", "belgrade", "ready", "waiting", None),
        ]:
            db.execute("""
                INSERT INTO scheduler_run VALUES (?, ?, ?, ?, ?, ?, 'material_lifecycle')
            """, (ident, f"material-lifecycle:{city}:{raw}", status, json.dumps({
                "raw_item_id": raw, "reason": reason, "replacement_raw_item_id": replacement,
                "morning_hold": {"at": date, "private": "PRIVATE"},
            }), date, city))
        db.execute("ALTER TABLE source ADD COLUMN ownership")
        db.execute("ALTER TABLE source ADD COLUMN source_type")
        db.execute("ALTER TABLE raw_item ADD COLUMN ingested_at")
        db.execute("ALTER TABLE editorial_run ADD COLUMN staging_message_id")
        # Разрешена только более поздняя служебная отметка без проверок или доставки.
        marker = {"status": "skipped", "reason": "publication_outside_news_window",
                  "triage_version": "freshness-v1", "ai_calls": 0,
                  "checked_at": "2026-11-17T19:00:00Z", "autonomous_resolution": "rejected"}
        for raw, changes, staging_id in [
            (710, {}, None),
            (711, {"ai_calls": 1}, None),
            (712, {"checked_at": "2026-11-17T16:00:00Z"}, None),
            (713, {}, 14),
            (714, {"previous_decision": {"status": "human_review"}}, None),
        ]:
            db.execute("INSERT INTO editorial_run VALUES (NULL, ?, 'pending', ?, ?, ?)", (
                raw, json.dumps(marker | changes), "2026-11-17T19:00:00Z", staging_id,
            ))
        db.execute("UPDATE raw_item SET ingested_at='2026-11-16T23:01:00Z' WHERE id IN (600,601)")
        db.execute("UPDATE raw_item SET ingested_at='2026-11-16T22:59:00Z' WHERE id=602")
        db.execute("""
            INSERT INTO scheduler_run VALUES
            (0, 'editorial-primary:belgrade', 'partial', ?, ?, 'belgrade', 'editorial_primary')
        """, (json.dumps({"processed_raw_item_ids": [601, 610]}), "2026-11-17T08:00:00Z"))
        closed = "2026-11-17T16:00:00Z"
        for ident, change in [
            (700, {}), (701, {"reason": "event_expired"}),
            (702, {"first_seen_at": closed}), (703, {"attempts": 1}),
            (704, {"fallback_attempts": 1}), (705, {"reason": "event_duplicate_confirmed"}),
            (706, {"raw_item_id": 600}), (707, {"lifecycle_root_raw_id": 700}),
            (708, {"updated_at": "2026-11-17T22:00:00Z"}),
            *((i, {"reason": "event_expired"}) for i in range(710, 715)),
        ]:
            data = {"raw_item_id": ident, "state": "blocked", "attempts": 0,
                    "fallback_attempts": 0, "audit_attempts": 0, "delivery_attempts": 0,
                    "reason": "material_deadline_exceeded", "updated_at": closed,
                    "first_seen_at": "2026-11-17T10:00:00Z", **change}
            db.execute("""
                INSERT INTO scheduler_run VALUES
                (?, ?, 'blocked', ?, ?, 'belgrade', 'material_lifecycle')
            """, (ident, f"material-lifecycle:belgrade:{ident}", json.dumps(data), closed))
    report = observe_day(snapshot, datetime(2026, 11, 17, 21, tzinfo=UTC))
    assert report["media_first_attempts"] == {
        "waiting": 0, "quota_waiting": 0, "within_90m": 0,
        "closed_today": {}, "closed_by_window": [],
    }
    assert report["daily_queue_flow"] == {
        "raw_ingested": 2, "primary_processed": 6, "primary_processed_distinct": 5,
        "deadline_before_first_attempt": 1, "stale_before_first_attempt": 2,
    }
    assert report["local_date"] == "2026-11-17"
    assert report["standalone_published_count"] == 13
    assert report["published_message_ids"] == [
        126, 128, 131, 132, 133, 134, 135, 136, 137, 138, 139, 140, 141,
    ]
    assert report["map_button_delivery_unconfirmed"] == [126, 132, 133, 134, 139]
    assert report["map_button_unconfirmed_details"] == [
        {"message_id": 126, "category": "transport", "reason": "source_map_only_in_package"},
        {"message_id": 132, "category": "culture", "reason": "receipt_message_mismatch"},
        {"message_id": 133, "category": "utilities", "reason": "invalid_map_url"},
        {"message_id": 134, "category": "transport", "reason": "receipt_not_confirmed"},
        {"message_id": 139, "category": "transport", "reason": "receipt_not_recorded"},
    ]
    assert report["map_button_applicability_unknown"] == [
        {"message_id": 137, "category": "transport", "delivery_evidence": "receipt_not_recorded"},
        {"message_id": 140, "category": "utilities", "delivery_evidence": "receipt_not_recorded"},
    ]
    assert report["map_button_coverage"] == {
        "posts": 7, "confirmed_at_send": 2, "unconfirmed": 5, "confirmed_percent": 28.6,
        "unknown_applicability": 2,
        "by_category": {
            "transport": {"posts": 3, "confirmed_at_send": 0},
            "events": {"posts": 1, "confirmed_at_send": 1},
            "culture": {"posts": 1, "confirmed_at_send": 0},
            "utilities": {"posts": 1, "confirmed_at_send": 0},
            "city": {"posts": 1, "confirmed_at_send": 1},
        },
    }
    assert observe_day(snapshot, datetime(2026, 11, 16, 2, tzinfo=UTC))[
        "map_button_coverage"]["confirmed_percent"] is None
    assert report["gpt_deferred_count"] == 6
    assert report["unsupported_repair_closures"] == {
        "total": 1, "now_source_changed": 1, "before_selection": 1,
    }
    assert report["owner_review_flow"] == {
        "without_package": 1, "package_without_pending_review": 1, "pending_exact_version": 1,
    }
    assert report["blocked_after_human_review"] == [
        {"reason": "lifecycle_material_deadline_exceeded", "previous_reason": "other",
         "has_post": False, "count": 1},
        {"reason": "lifecycle_unsupported_repair",
         "previous_reason": "policy_requires_human_review",
         "has_post": True, "count": 1},
        {"reason": "lifecycle_unsupported_repair",
         "previous_reason": "source_changed_requires_review",
         "has_post": False, "count": 1},
    ]
    assert report["morning_hold"] == {
        "materials": 3, "published_message_ids": [128], "deadline_exceeded": 1,
    }
    before_dawn = observe_day(snapshot, datetime(2026, 11, 17, 1, tzinfo=UTC))
    assert before_dawn["morning_hold"] == {
        "materials": 1, "published_message_ids": [], "deadline_exceeded": 0,
    }
    assert "PRIVATE" not in json.dumps(report)
    assert report["reader_submissions_30d"] == [
        {"status": "reader_review", "ownership": "own", "permission": "allow",
         "outcome": None, "count": 2},
        {"status": "closed", "ownership": "own", "permission": "allow",
         "outcome": "published", "count": 1},
    ]
    assert {"status": "human_review", "reason": None, "count": 1} in report["decisions"]
    assert {"status": "skipped", "reason": "ranking_rejected", "count": 2} in report["decisions"]
    assert {"status": "blocked", "reason": "lifecycle_separate_publication_approval_required",
            "count": 2} in report["decisions"]
    cycle = observe_cycle(snapshot, "2026-11-17T20:00:00Z")
    assert cycle is not None
    assert [(row["status"], row["reason"]) for row in cycle["materials"]] == [
        ("skipped", "ranking_rejected"),
        ("skipped", "ranking_rejected"),
        ("blocked", "lifecycle_separate_publication_approval_required"),
        ("blocked", "lifecycle_separate_publication_approval_required"),
    ]
    with pytest.raises(ValueError, match="timezone"):
        observe_day(snapshot, datetime(2026, 11, 17))


@pytest.mark.parametrize("route", ["after_miss", "second_reserved"])
def test_cycle_observation_exposes_only_bounded_stage_measurements(tmp_path, route):
    snapshot = tmp_path / "snapshot.sqlite3"
    with sqlite3.connect(snapshot) as db:
        db.execute("CREATE TABLE scheduler_run(id, task_key, status, details, started_at)")
        start = "2026-11-17T12:00:00Z"
        db.execute("INSERT INTO scheduler_run VALUES (1, 'editorial-primary:belgrade', ?, ?, ?)", (
            "partial", json.dumps({"processing_errors": [
                {"raw_item_id": 7, "error_type": "GeminiWorkerError",
                 "review_format": {"stage": "PRIVATE", "code": "missing"},
                 "error_phase": "http_error_429", "scope": "PRIVATE", "message": "PRIVATE",
                 "lifecycle_at_error": {"state": "blocked", "reason": "attempt_budget_exhausted",
                                        "attempts": 2, "fallback_attempts": 1,
                                        "audit_attempts": True, "flight_review_attempts": 99,
                                        "history": "PRIVATE"}},
                {"raw_item_id": 8, "error_type": "ReviewEvidenceChanged",
                 "error_phase": "PRIVATE", "scope": "evidence_changed",
                 "lifecycle_at_error": {"state": "PRIVATE", "reason": "PRIVATE"}},
                {"raw_item_id": 9, "error_type": "StructuredOutputError",
                 "scope": "material_format", "review_format": {"stage": "independent_facts",
                 "code": "missing", "path": "PRIVATE", "input": "PRIVATE"}},
            ], "quota_deferred_count": 3, "quota_fallback_count": 2,
            "recent_gemini_failure": True,
            "queue_selection": {"fresh": 3, "retries_and_audits": 2,
                                "reassessments": True, "PRIVATE": 10},
            "remaining_due_count": 11, "remaining_gpt_event_count": 2,
            "remaining_eligible_count": 34, "remaining_local_deadline_count": 2,
            "batch_preselection": {"local_first_attempt_id": 7, "first_attempt_rescue_id": 91342,
                                   "status": "fallback", "error_type": "GeminiWorkerError",
                                   "error_stage": "provider", "error_phase": "http_error_429",
                                   "media_30m_submitted": 6,
                                   "first_attempt_rescue_scope": "city_source"},
            "first_attempts": {"selected": 10, "started": 8, "urgent_local": 4,
                               "urgent_city_source": 1,
                               "media_30m": 8, "media_selected": 2, "media_started": 11,
                               "media_30m_started": 1,
                               "media_early": 11, "media_early_started": 1,
                               "media_extra_selected": 2, "media_extra_started": 1,
                               "media_extra_early_started": 3,
                               "media_early_route": route,
                               "media_advanced_started": 1, "media_advanced_seconds": 4200,
                               "media_pressure_seconds": 1800, "media_pressure_started": 0,
                               "media_pressure_offered": 1, "pressure_media_id": 91342,
                               "urgent_media": True, "min_seconds_at_window_end": 120,
                               "PRIVATE": "PRIVATE"},
            "remaining_media_deadline_count": 5,
            "remaining_city_source_deadline_count": 0,
            "remaining_media_30m_count": 4,
            "rejection_audit_deferred": True,
            "telegram_discovery": {"checked": 98, "matched": 20, "linked_items": 12,
                                    "new_linked_items": 8, "new_from_previews": 4,
                                    "eligible": 3, "primary_started": True,
                                    "PRIVATE": [91342], "secret_url": "PRIVATE"},
            "quota_fallback_ids": [400, 401], "stage_seconds": {
                "collection": 12.7, "material_review": 0, "candidate_selection": -2,
                "batch_preselection": True, "remaining_scan": 100_000,
                "PRIVATE source": 3,
            }, "source_counts": {
                "media_nova": {"articles": 9, "article_errors": 2, "deferred": 0,
                               "beyond_limit": 4, "PRIVATE": "PRIVATE"},
                "city_beograd_news": {"removed_article": 1, "list_failed": True},
                "media_danas": {"media_failed": -1, "articles": "PRIVATE"},
                "PRIVATE": {"articles": 2},
            }, "collection_seconds": {
                "city_pages": 10.12345, "reader_links": None, "channel_previews": True,
                "persist_articles": 0.4321, "parallel_sources": 11.4567,
                "sports": 0.72346, "cited_tickets": 1.5,
                "transport_map": -1, "news_feeds": float("inf"), "media": "6",
                "https://example.org/private": 14,
            }}), start,
        ))
    report = observe_cycle(snapshot, start)
    assert report["quota_deferred_count"] == 3 and report["quota_fallback_count"] == 2
    assert report["preselection_phase"] == "http_error_429"
    assert report["recent_gemini_failure"] is True
    assert "quota_fallback_ids" not in report
    assert report["queue_selection"] == {"fresh": 3, "retries_and_audits": 2}
    assert report["remaining_due_count"] == 11 and report["remaining_gpt_event_count"] == 2
    assert report["remaining_eligible_count"] == 34
    assert report["remaining_local_deadline_count"] == 2
    assert report["local_first_attempt_completed"] is False
    assert report["remaining_media_deadline_count"] == 5
    assert report["remaining_city_source_deadline_count"] == 0
    assert report["remaining_media_30m_count"] == 4
    assert report["rejection_audit_deferred"] is True
    assert report["first_attempts"] == {"selected": 10, "started": 8, "urgent_local": 4,
                                        "urgent_city_source": 1,
                                        "media_30m": 8, "media_selected": 2,
                                        "media_30m_started": 1,
                                        "media_early": 11, "media_early_started": 1,
                                        "media_extra_selected": 2, "media_extra_started": 1,
                                        "media_early_route": route,
                                        "media_advanced_started": 1, "media_advanced_seconds": 4200,
                                        "media_pressure_seconds": 1800, "media_pressure_started": 0,
                                        "media_pressure_offered": 1,
                                        "media_30m_submitted": 6,
                                        "min_seconds_at_window_end": 120}
    assert report["first_attempt_rescue_scope"] == "city_source"
    assert "91342" not in json.dumps(report)
    assert report["errors"] == [
        {"raw_item_id": 7, "type": "GeminiWorkerError", "site": None, "phase": "http_error_429",
         "lifecycle_at_error": {"state": "blocked", "reason": "attempt_budget_exhausted",
                                "attempts": 2, "fallback_attempts": 1}},
        {"raw_item_id": 8, "type": "ReviewEvidenceChanged", "site": None,
         "scope": "evidence_changed"},
        {"raw_item_id": 9, "type": "StructuredOutputError", "site": None,
         "scope": "material_format",
         "review_format": {"stage": "independent_facts", "code": "missing"}},
    ]
    assert "PRIVATE" not in json.dumps(report)
    assert report["telegram_discovery"] == {
        "checked": 98, "matched": 20, "linked_items": 12, "new_linked_items": 8,
        "new_from_previews": 4, "eligible": 3,
    }
    assert report["stage_seconds"] == {"collection": 12.7, "material_review": 0}
    assert report["source_counts"] == {
        "media_nova": {"articles": 9, "article_errors": 2, "deferred": 0, "beyond_limit": 4},
        "city_beograd_news": {"removed_article": 1},
    }
    assert report["collection_seconds"] == {
        "parallel_sources": 11.457,
        "city_pages": 10.123, "sports": 0.723, "cited_tickets": 1.5, "persist_articles": 0.432,
    }
