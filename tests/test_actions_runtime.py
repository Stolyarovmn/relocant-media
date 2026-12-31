import base64
import copy
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from relocant_media.ops import actions_runtime as runtime
from relocant_media.ops.belgrade_digests import (
    DIGEST_ATTEMPT_KEYS,
    MORNING_ATTEMPT,
    digest_delivery,
    due_slot,
    morning_delivery,
)
from relocant_media.ops.sqlite_backup_cli import create_snapshot
from relocant_media.ops.ssh_state_client import SSHStorageError
from relocant_media.storage.models import Submission
from relocant_media.storage.sqlite_schema import initialize_sqlite

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('exit_code', [0, 1])
def test_child_early_failure_emits_only_safe_coordinates(capsys, exit_code):
    report = {'status': 'SERVER_FAILED', 'error_type': 'ValueError',
              'error_site': 'server_cycle.py:800', 'message': 'PRIVATE-TIP-TOKEN'}
    program = ("import sys; print('PRIVATE-TIP-TOKEN' * 8000); "
               f"print({json.dumps(report)!r}); sys.exit({exit_code})")
    assert runtime.run_child([sys.executable, '-c', program], dict(os.environ)) == exit_code
    captured = capsys.readouterr()
    assert captured.out == ''
    assert 'PRIVATE-TIP-TOKEN' not in captured.err
    if exit_code:
        assert json.loads(captured.err)['runtime_failure'] == {
            'status': 'SERVER_FAILED', 'error_type': 'ValueError',
            'error_site': 'server_cycle.py:800',
        }
    else:
        assert captured.err == ''


def test_child_failure_without_json_keeps_raw_output_hidden(capsys):
    program = "import sys; print('PRIVATE-TIP-TOKEN'); sys.exit(1)"
    assert runtime.run_child([sys.executable, '-c', program], dict(os.environ)) == 1
    captured = capsys.readouterr()
    assert captured.out == captured.err == ''


class MemoryStore:
    def __init__(self, state):
        self.state = copy.deepcopy(state)
        self.sha = 'initial'
        self.fail_commit = False

    def read(self):
        return copy.deepcopy(self.state), self.sha

    def write(self, state, sha):
        if sha != self.sha or (self.fail_commit and state['status'] == 'ready'):
            raise ValueError('conflict')
        self.state = copy.deepcopy(state)
        self.sha += 'x'
        return self.sha


class MemoryDrive:
    def __init__(self, content):
        self.files = {'original_id': content}
        self.fail_upload = False

    def download(self, file_id):
        return self.files[file_id]

    def upload(self, path, folder):
        if self.fail_upload:
            raise ValueError('Drive unavailable')
        self.files['saved_id_1'] = path.read_bytes()
        return 'saved_id_1'


@pytest.fixture
def state(tmp_path):
    path = tmp_path / 'source.sqlite3'
    initialize_sqlite(path)
    manifest = create_snapshot(path, tmp_path / 'original')
    manifest['drive_file_id'] = 'original_id'
    return runtime.bootstrap_record(manifest, now=datetime.now(UTC))


@pytest.fixture
def context(state, tmp_path):
    return MemoryStore(state), MemoryDrive((tmp_path / 'original/editorial.sqlite3').read_bytes())


def execute(context, tmp_path, monkeypatch, **kwargs):
    monkeypatch.setattr(runtime, 'export_public', lambda *args: None)
    env = {'ACTIONS_CUTOVER_CONFIRMED': 'true', 'GITHUB_REPOSITORY': runtime.REPO,
           'GITHUB_REF': 'refs/heads/main', 'GH_STATE_TOKEN': 'SECRET',
           'GH_STATE_REPOSITORY': 'Owner/private-control',
           'DRIVE_CREDENTIALS_JSON': 'SECRET'}
    return runtime.execute(*context, work=tmp_path / 'work', output=tmp_path / 'public.json',
                           folder='folder_id_1', mode=kwargs.pop('mode', 'editorial'),
                           environment=kwargs.pop('environment', env), **kwargs)


def test_success_claims_before_side_effect_and_restores_receipts(
    context, tmp_path, monkeypatch, capsys,
):
    store, drive = context
    store.state['intake_state'] = {'signature': '1,2', 'attempts': 2, 'backup_pending': True}
    def child(command, env):
        assert store.state['status'] == 'busy'
        assert env['EDITORIAL_ACTIONS_CHECKPOINT'] == 'true'
        assert 'GH_STATE_TOKEN' not in env and 'DRIVE_CREDENTIALS_JSON' not in env
        assert 'GH_STATE_REPOSITORY' not in env
        database = Path(env['DATABASE_URL'].removeprefix('sqlite:///'))
        saved_budget = json.loads((database.parent / 'intake-batch-state.json').read_text())
        assert saved_budget['attempts'] == 2
        engine = create_engine(env['DATABASE_URL'])
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO source (id,city,name,url,source_type,trust,"
                "ownership,enabled,auto_publish,high_risk) VALUES "
                "('s','belgrade','Source','https://example.org','news',1,'official',1,0,0)"))
            for idx, status in enumerate(('sending', 'uncertain', 'sent'), 1):
                connection.execute(text("INSERT INTO raw_item "
                    "(id,source_id,external_id,url,title,body) "
                    "VALUES (:id,'s',:external,'https://example.org/a','Title','Body')"),
                    {'id': idx, 'external': str(idx)})
                connection.execute(text("INSERT INTO editorial_run "
                    "(raw_item_id,outcome,evidence,delivery_status) "
                    "VALUES (:id,'{}','{}',:status)"), {'id': idx, 'status': status})
            connection.execute(text("INSERT INTO telegram_update_receipt "
                "(update_id,kind,status) VALUES (9876,'message','processed')"))
        engine.dispose()
        return 0
    monkeypatch.setattr(runtime, 'run_child', child)
    assert execute(context, tmp_path, monkeypatch) == 0
    lines = capsys.readouterr().err.splitlines()
    phases = [json.loads(line).get('runtime_phase') for line in lines]
    assert 'lifecycle_before_unchanged' in phases
    assert 'lifecycle_after_changed' in phases
    assert 'snapshot_storage_written' in phases
    assert 'snapshot_storage_reused' not in phases
    assert store.state['status'] == 'ready'
    assert store.state['intake_state']['attempts'] == 2
    assert 'backup_pending' not in store.state['intake_state']
    digest = hashlib.sha256(drive.files[store.state['snapshot']['drive_file_id']]).hexdigest()
    assert store.state['snapshot']['sha256'] == digest
    recovery = tmp_path / 'verify-checkpoint'
    recovery.mkdir()
    database = runtime.restored(drive, store.state['snapshot'], recovery)
    engine = create_engine(f'sqlite:///{database}')
    with engine.connect() as connection:
        assert connection.execute(text('SELECT delivery_status FROM editorial_run '
            'ORDER BY raw_item_id')).scalars().all() == ['sending', 'uncertain', 'sent']
        offset = connection.execute(text('SELECT update_id FROM telegram_update_receipt')).scalar()
        assert offset == 9876
    engine.dispose()


@pytest.mark.parametrize(
    ("minutes", "due"), [(None, True), (-0.5, False), (10, False), (29, False), (31, True)],
)
def test_editorial_is_due_once_the_half_hour_interval_has_passed(minutes, due):
    now = datetime(2026, 10, 28, 12, tzinfo=UTC)
    state = {} if minutes is None else {
        'last_editorial_at': (now - timedelta(minutes=minutes)).isoformat()}
    assert runtime.editorial_due(state, now) is due


@pytest.mark.parametrize("timestamp", ["invalid", "2026-10-28T11:59:00", "2026-10-28T14:00:00Z"])
def test_bad_timestamp_does_not_block_scheduled_editorial(timestamp):
    now = datetime(2026, 10, 28, 12, tzinfo=UTC)
    assert runtime.editorial_due({"last_editorial_at": timestamp}, now)


def test_auto_mode_runs_editorial_when_due_then_intake_until_the_next_hour(
        context, tmp_path, monkeypatch):
    commands = []
    def child(command, env):
        commands.append(command[2].rsplit('.', 1)[-1])
        return 0
    monkeypatch.setattr(runtime, 'run_child', child)
    assert execute(context, tmp_path / 'one', monkeypatch, mode='auto') == 0
    recorded = context[0].state['last_editorial_at']
    assert execute(context, tmp_path / 'two', monkeypatch, mode='auto') == 0
    assert commands == ['server_runtime', 'intake_batch']
    assert context[0].state['last_editorial_at'] == recorded


def test_auto_draft_recheck_does_not_move_full_collection_or_start_reserve(
        context, tmp_path, monkeypatch):
    store, memory = context

    class PrivateSSH(runtime.SSHStateClient):
        def __init__(self):
            pass

        def download(self, file_id):
            return memory.download(file_id)

        def upload(self, path, folder):
            return memory.upload(path, folder)

        def checkpoint(self, state, expected_sha, path):
            return 'c' * 64

    now = datetime.now(UTC)
    full = (now - timedelta(minutes=10)).isoformat()
    store.state.update(last_editorial_at=full, queue_pass_pending=False, last_exit_code=0,
                       last_intake_ok_at=(now - timedelta(minutes=4)).isoformat(),
                       last_cycle={"ai_calls": []})

    def target(database, state, at):
        assert store.state["status"] == "busy"
        assert runtime._draft_window(state, at)
        return 23

    def run(command, env):
        assert command[-3:] == ["--queue-only", "--queue-draft", "23"]
        assert not any(k in env for k in ["OPENAI_API_KEY", "TYPESAFE_API_KEY"])
        assert env["EDITORIAL_GPT_FALLBACK_ENABLED"] == "false"
        return 0

    monkeypatch.setattr(runtime, "_draft_target", target)
    monkeypatch.setattr(runtime, "run_child", run)
    env = dict(ACTIONS_CUTOVER_CONFIRMED="true", GITHUB_REPOSITORY=runtime.REPO,
               GITHUB_REF="refs/heads/main", GITHUB_ACTIONS="true", GITHUB_RUN_ID="123",
               GITHUB_RUN_ATTEMPT="2", OPENAI_API_KEY="fake", TYPESAFE_API_KEY="fake")
    assert execute((store, PrivateSSH()), tmp_path, monkeypatch, mode="auto", environment=env) == 0
    assert store.state["draft_recheck_for"] == store.state["last_editorial_at"] == full
    assert not store.state["queue_pass_pending"]
    assert not runtime._draft_window(store.state, datetime.now(UTC))


def test_morning_reason_is_saved_with_the_normal_cycle(context, tmp_path, monkeypatch, capsys):
    store, memory = context
    drive = Mock(spec=runtime.SSHStateClient)
    drive.download.side_effect = memory.download
    drive.upload.side_effect = memory.upload
    drive.checkpoint.return_value = "c" * 64
    slot = due_slot(datetime(2026, 11, 22, 9, tzinfo=UTC))
    monkeypatch.setattr(runtime, "due_digest_slot", lambda _now: slot)
    weather = {"rhmz_forecast": "stale", "meteoalarm": "none_active"}
    digest = AsyncMock(return_value={
        "state": "insufficient_items", "items": 0, "weather_sources": weather,
    })
    monkeypatch.setattr(runtime, "run_digest", digest)
    monkeypatch.setattr(runtime, "run_child", lambda *args: 0)
    env = {
        "ACTIONS_CUTOVER_CONFIRMED": "true", "GITHUB_REPOSITORY": runtime.REPO,
        "GITHUB_REF": "refs/heads/main", "GITHUB_ACTIONS": "true",
        "EDITORIAL_SEND_ENABLED": "true", "EDITORIAL_CHANNEL_MODE": "public",
    }
    assert execute((store, drive), tmp_path, monkeypatch, mode="intake", environment=env) == 0
    digest.assert_awaited_once()
    assert store.sha == "initialxx"
    assert "digest_receipts" not in store.state
    assert store.state[MORNING_ATTEMPT] == {"slot": slot.key, "reason": "insufficient_items"}
    assert morning_delivery(store.state, slot.expires).reason == "insufficient_items"
    entries = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [row["weather_sources"] for row in entries if row.get("digest") == slot.key] == [weather]


def test_morning_watch_output_only_for_an_unconfirmed_public_issue(tmp_path):
    output = tmp_path / "actions-output"
    env = {"GITHUB_OUTPUT": str(output), "GITHUB_ACTIONS": "true",
           "EDITORIAL_SEND_ENABLED": "true", "EDITORIAL_CHANNEL_MODE": "public"}
    now = datetime(2026, 11, 22, 10, tzinfo=UTC)
    state = {"status": "ready", "digest_receipts": {
        "belgrade:2026-11-22:morning": {"state": "sent", "message_id": 152},
    }}
    runtime._write_digest_watch(state, env, now=now)
    state["digest_receipts"].clear()
    runtime._write_digest_watch(state, env, now=now - timedelta(seconds=1))
    runtime._write_digest_watch(state, {**env, "EDITORIAL_SEND_ENABLED": "false"}, now=now)
    assert not output.exists()
    runtime._write_digest_watch(state, env, now=now)
    assert output.read_text() == "morning_watch_date=2026-11-22\n"


@pytest.mark.parametrize(("hour", "kind", "reason"), [
    (9, "morning", "insufficient_items"),
    (20, "evening", "reminder_source_unconfirmed"),
])
def test_digest_only_saves_skip_reason_once_without_a_new_snapshot(
    context, tmp_path, monkeypatch, hour, kind, reason,
):
    store, memory = context
    snapshot = store.state["snapshot"]
    drive = Mock(spec=runtime.SSHStateClient)
    drive.download.side_effect = memory.download
    drive.checkpoint.return_value = "a" * 64
    slot = due_slot(datetime(2026, 11, 22, hour, tzinfo=UTC))
    assert slot is not None and slot.kind == kind
    monkeypatch.setattr(runtime, "due_digest_slot", lambda _now: slot)
    monkeypatch.setattr(runtime, "run_digest", AsyncMock(return_value={"state": reason}))
    monkeypatch.setattr(runtime, "run_child", Mock(side_effect=AssertionError("digest only")))
    env = {
        "ACTIONS_CUTOVER_CONFIRMED": "true", "GITHUB_REPOSITORY": runtime.REPO,
        "GITHUB_REF": "refs/heads/main", "GITHUB_ACTIONS": "true",
        "EDITORIAL_SEND_ENABLED": "true", "EDITORIAL_CHANNEL_MODE": "public",
    }
    for step in ("first", "repeat"):
        assert execute((store, drive), tmp_path / step, monkeypatch,
                       mode="digest", environment=env) == 0
        assert store.sha == "initialxx"
        assert store.state["status"] == "ready" and store.state["snapshot"] == snapshot
        assert store.state[DIGEST_ATTEMPT_KEYS[kind]] == {"slot": slot.key, "reason": reason}
        assert digest_delivery(store.state, slot.expires, kind).reason == reason
        assert "digest_receipts" not in store.state
    drive.checkpoint.assert_called_once()
    drive.upload.assert_not_called()


def test_evening_watch_reports_error_but_not_a_normal_skip(tmp_path):
    output = tmp_path / "actions-output"
    env = {"GITHUB_OUTPUT": str(output), "GITHUB_ACTIONS": "true",
           "EDITORIAL_SEND_ENABLED": "true", "EDITORIAL_CHANNEL_MODE": "public"}
    state = {
        "status": "ready", "digest_receipts": {
            "belgrade:2026-11-22:morning": {"state": "sent", "message_id": 152},
        },
        DIGEST_ATTEMPT_KEYS["evening"]: {
            "slot": "belgrade:2026-11-22:evening", "reason": "insufficient_items",
        },
    }
    now = datetime(2026, 11, 22, 20, 15, tzinfo=UTC)
    runtime._write_digest_watch(state, env, now=now)
    assert not output.exists()
    state[DIGEST_ATTEMPT_KEYS["evening"]]["reason"] = "reminder_source_unconfirmed"
    runtime._write_digest_watch(state, env, now=now)
    assert output.read_text() == "evening_watch_date=2026-11-22\n"


def test_editorial_child_receives_a_new_output_directory(context, tmp_path, monkeypatch):
    seen = []
    def child(command, env):
        output = Path(command[command.index('--output') + 1])
        seen.append(output.exists())
        output.mkdir()
        return 0
    monkeypatch.setattr(runtime, 'run_child', child)
    assert execute(context, tmp_path, monkeypatch) == 0
    assert seen == [False]


def test_editorial_failure_before_output_exists_still_checkpoints(
        context, tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, 'run_child', lambda command, env: 1)
    assert execute(context, tmp_path, monkeypatch) == 1
    assert context[0].state['status'] == 'ready'


def test_intake_summary_is_checkpointed_with_only_allowlisted_counters(
        context, tmp_path, monkeypatch):
    def child(command, env):
        database = Path(env['DATABASE_URL'].removeprefix('sqlite:///'))
        (database.parent / 'intake-batch-state.json').write_text(json.dumps({
            'signature': '1', 'attempts': 0,
            'last_result': {
                'status': 'ready', 'checked_at': 'x',
                'intake': {'received': 2, 'telegram_sends': 1, 'secret': 'TOKEN-1'},
                'owner_review': {
                    'status': 'ready',
                    'preparation': {'prepared': 1, 'blocked': 2, 'draft': 'PRIVATE TEXT',
                                    'details': [{'raw_item_id': 7, 'error_type': 'ValueError',
                                                 'reviews': [{'role': 'utility', 'verdict': 'hold',
                                                              'score': 44, 'flags': ['x'],
                                                              'text': 'PRIVATE'}]}]},
                    'queue': {'queued': 3, 'uncertain': 0},
                    'error_type': 'ValueError', 'trace': 'Traceback token=ABC',
                },
                'owner_review_exit_code': 0,
            },
        }), encoding='utf-8')
        return 0
    monkeypatch.setattr(runtime, 'run_child', child)
    assert execute(context, tmp_path, monkeypatch, mode='intake') == 0
    summary = context[0].state['last_intake']
    assert summary == {
        'status': 'ready', 'owner_review_exit_code': 0,
        'intake': {'received': 2, 'telegram_sends': 1},
        'owner_review': {'status': 'ready', 'error_type': 'ValueError',
                         'preparation': {'prepared': 1, 'blocked': 2, 'details': [
                             {'raw_item_id': 7, 'error_type': 'ValueError', 'reviews': [
                                 {'role': 'utility', 'verdict': 'hold', 'score': 44,
                                  'flags': ['x']}]}]},
                         'queue': {'queued': 3, 'uncertain': 0}},
    }
    assert 'TOKEN' not in json.dumps(summary) and 'PRIVATE' not in json.dumps(summary)


def test_editorial_cycle_does_not_erase_the_last_intake_summary(context, tmp_path, monkeypatch):
    context[0].state['last_intake'] = {'status': 'ready', 'owner_review': {'status': 'ready'}}
    monkeypatch.setattr(runtime, 'run_child', lambda command, env: 0)
    assert execute(context, tmp_path, monkeypatch, mode='editorial') == 0
    assert context[0].state['last_intake'] == {
        'status': 'ready', 'owner_review': {'status': 'ready'}}


def test_failed_child_reports_only_whitelisted_failure_coordinates(
        context, tmp_path, monkeypatch, capsys):
    def child(command, env):
        output = Path(command[command.index('--output') + 1])
        output.mkdir()
        report = output / 'server-report.json'
        report.write_text(json.dumps({'status': 'SERVER_FAILED', 'error_type': 'ValueError',
            'error_site': 'server_cycle.py:816', 'secret': 'TOKEN-123',
            'backup_error_type': 'bad value with spaces'}), encoding='utf-8')
        return 1
    monkeypatch.setattr(runtime, 'run_child', child)
    assert execute(context, tmp_path, monkeypatch) == 1
    err = capsys.readouterr().err
    failure = next(record['runtime_failure'] for line in err.strip().splitlines()
                   if 'runtime_failure' in (record := json.loads(line)))
    assert failure == {'status': 'SERVER_FAILED', 'error_type': 'ValueError',
                       'error_site': 'server_cycle.py:816'}
    assert 'TOKEN-123' not in err


@pytest.mark.parametrize("pipeline_started", [True, False])
def test_intake_pipeline_logs_failure_only_for_current_attempt(
        context, tmp_path, monkeypatch, capsys, pipeline_started):
    def child(command, env):
        directory = Path(env["DATABASE_URL"].removeprefix("sqlite:///")).parent
        (directory / "intake-batch-state.json").write_text(json.dumps({
            "last_result": {"status": "pipeline_failed", "pipeline_started": pipeline_started,
                            "pipeline_exit_code": 1},
        }), encoding="utf-8")
        output = directory / "runs" / "20261117T081300Z"
        output.mkdir(parents=True)
        (output / "server-report.json").write_text(json.dumps({
            "status": "SERVER_FAILED", "error_type": "ValueError",
            "error_site": "server_cycle.py:816", "secret": "PRIVATE-PROPOSAL-TEXT",
        }), encoding="utf-8")
        return 1

    monkeypatch.setattr(runtime, "run_child", child)
    assert execute(context, tmp_path, monkeypatch, mode="intake") == 1
    assert context[0].state["status"] == "ready"
    error = capsys.readouterr().err
    reports = [record["runtime_failure"] for line in error.strip().splitlines()
               if "runtime_failure" in (record := json.loads(line))]
    assert reports == ([{
        "status": "SERVER_FAILED", "error_type": "ValueError", "error_site": "server_cycle.py:816",
    }] if pipeline_started else [])
    assert "PRIVATE-PROPOSAL-TEXT" not in error


@pytest.mark.parametrize('failure', ['crash', 'upload', 'commit'])
def test_uncertain_attempt_stays_busy_and_blocks_next(context, tmp_path, monkeypatch, failure):
    store, drive = context
    calls = []
    def child(*args):
        calls.append('telegram_accepted')
        if failure == 'crash':
            raise TimeoutError('after Telegram accepted, before receipt')
        engine = create_engine(args[1]['DATABASE_URL'])
        with engine.begin() as conn:
            conn.exec_driver_sql('CREATE TABLE simulated_effect (receipt TEXT)')
        engine.dispose()
        return 0
    monkeypatch.setattr(runtime, 'run_child', child)
    drive.fail_upload = failure == 'upload'
    store.fail_commit = failure == 'commit'
    with pytest.raises((TimeoutError, ValueError)):
        execute(context, tmp_path, monkeypatch)
    assert store.state['status'] == 'busy'
    with pytest.raises(ValueError, match='not ready'):
        execute(context, tmp_path / 'next-attempt', monkeypatch)
    assert calls == ['telegram_accepted']


def test_conflicting_claim_never_runs_worker(context, tmp_path, monkeypatch):
    store, _ = context
    def loser(*args):
        raise ValueError('concurrent CAS won elsewhere')
    monkeypatch.setattr(store, 'write', loser)
    monkeypatch.setattr(runtime, 'run_child', lambda *a: pytest.fail('must not call Telegram'))
    with pytest.raises(ValueError, match='concurrent'):
        execute(context, tmp_path, monkeypatch)


@pytest.mark.parametrize('which', ['corrupt', 'cutover', 'branch'])
def test_bad_input_blocks_before_claim_or_worker(context, tmp_path, monkeypatch, which):
    store, drive = context
    if which == 'corrupt':
        drive.files['original_id'] = b'corrupt'
    if which == 'cutover':
        store.state['cutover']['server_fenced'] = False
    env = {'GITHUB_REF': 'refs/heads/feature'}
    monkeypatch.setattr(runtime, 'run_child', lambda *a: pytest.fail('side effects'))
    with pytest.raises(ValueError):
        options = {'environment': env} if which == 'branch' else {}
        execute(context, tmp_path, monkeypatch, **options)
    assert store.state['status'] == 'ready'


def test_preview_keeps_observation_timestamp_and_does_not_claim(context, tmp_path, monkeypatch):
    store, _ = context
    expected = store.state['snapshot']['created_at']
    calls = []
    monkeypatch.setattr(runtime, 'run_child', lambda *a: pytest.fail('preview is read-only'))
    # execute helper installs export fake; invoke runtime directly here.
    monkeypatch.setattr(runtime, 'export_public', lambda *a: calls.append(a))
    assert runtime.execute(*context, work=tmp_path / 'preview', output=tmp_path / 'public.json',
                           folder='', mode='preview', environment={}) == 0
    assert calls[0][2] == expected
    assert store.sha == 'initial'


def test_map_backfill_is_manual_and_does_not_claim_state(context, tmp_path, monkeypatch):
    store, _ = context
    calls = []
    event = 'event_' + 'a' * 20

    async def edit(database, targets, telegram_app, token):
        assert database.is_file()
        calls.append((targets, telegram_app, token))

    monkeypatch.setattr(runtime, 'apply_map_buttons', edit)
    monkeypatch.setattr(runtime, 'run_child', lambda *a: pytest.fail('worker must not run'))
    env = {
        'ACTIONS_CUTOVER_CONFIRMED': 'true', 'GITHUB_REPOSITORY': runtime.REPO,
        'GITHUB_REF': 'refs/heads/main', 'EDITORIAL_SEND_ENABLED': 'true',
        'GITHUB_EVENT_NAME': 'workflow_dispatch', 'MAP_BACKFILL_TARGETS': f'96:{event}',
        'RELOCANT_MAP_TELEGRAM_APP': 'https://t.me/relocant_media_belgrade_bot',
        'TELEGRAM_BOT_TOKEN': 'fixture-token',
    }
    options = {'output': tmp_path / 'public.json', 'folder': '', 'mode': 'map-backfill'}
    assert runtime.execute(*context, work=tmp_path / 'allowed', environment=env, **options) == 0
    assert calls == [({96: event}, env['RELOCANT_MAP_TELEGRAM_APP'], 'fixture-token')]
    assert store.sha == 'initial'
    with pytest.raises(ValueError, match='manual editorial delivery'):
        runtime.execute(*context, work=tmp_path / 'blocked',
                        environment={**env, 'GITHUB_EVENT_NAME': 'schedule'}, **options)
    assert len(calls) == 1


def test_map_republish_requires_explicit_hosted_dispatch(context, tmp_path, monkeypatch):
    calls = []
    event = "event_" + "a" * 20
    env = {
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "ACTIONS_CUTOVER_CONFIRMED": "true", "GITHUB_REPOSITORY": runtime.REPO,
        "GITHUB_REF": "refs/heads/main", "EDITORIAL_SEND_ENABLED": "true",
        "MAP_REPUBLICATION_REQUEST": json.dumps({"message_id": 97, "event_id": event}),
    }
    monkeypatch.setattr(runtime, "apply_map_republication", lambda *args: calls.append(args))
    options = {"output": tmp_path / "public.json", "folder": "", "mode": "map-republish"}
    with pytest.raises(ValueError, match="explicit hosted"):
        runtime.execute(*context, work=tmp_path / "blocked",
                        environment={**env, "GITHUB_EVENT_NAME": "schedule"}, **options)
    assert not calls
    assert runtime.execute(*context, work=tmp_path / "allowed", environment=env, **options) == 0
    assert calls[0][1].message_id == 97 and calls[0][1].event_id == event


def test_map_republish_review_exports_privately_without_a_state_write(
    context, tmp_path, monkeypatch, capsys,
):
    store, drive = context
    ssh = runtime.SSHStateClient(None)
    blobs = {}

    def upload(path, folder):
        content = path.read_bytes()
        sha = hashlib.sha256(content).hexdigest()
        blobs[sha] = json.loads(content)
        return sha

    scope = {"package": {"draft": "private review draft"}}
    monkeypatch.setattr(ssh, "download", drive.download)
    monkeypatch.setattr(ssh, "upload", upload)
    monkeypatch.setattr(runtime, "map_review_request", lambda database, request, previous: scope)
    env = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
           "ACTIONS_CUTOVER_CONFIRMED": "true", "GITHUB_REPOSITORY": runtime.REPO,
           "GITHUB_REF": "refs/heads/main", "EDITORIAL_STORAGE_BACKEND": "ssh",
           "MAP_REPUBLICATION_REQUEST": json.dumps(
               {"message_id": 97, "event_id": "event_" + "a" * 20},
           )}
    assert runtime.execute(store, ssh, work=tmp_path / "review", folder="",
                           output=tmp_path / "output.json", mode="map-republish-review",
                           environment=env) == 0
    output = json.loads(capsys.readouterr().out)
    assert set(output) == {"map_republication_review_sha256"}
    assert blobs[output["map_republication_review_sha256"]] == scope
    assert store.sha == "initial"


def test_stale_bootstrap_is_rejected(state):
    with pytest.raises(ValueError, match='fresh final snapshot'):
        runtime.bootstrap_record(state['snapshot'], now=datetime.now(UTC) + timedelta(days=1))


def test_discovery_claims_then_enters_existing_queue_and_checkpoints_receipt(
    context, tmp_path, monkeypatch,
):
    store, drive = context
    batch = json.dumps({'version': 1, 'city': 'belgrade',
                        'urls': ['https://www.beograd.rs/cir/beoinfo-vesti/a116374/work.html']})
    env = {'ACTIONS_CUTOVER_CONFIRMED': 'true', 'GITHUB_REPOSITORY': runtime.REPO,
           'GITHUB_REF': 'refs/heads/main', 'CLOUD_DISCOVERY_BATCH': batch}
    calls = []
    def child(command, environment):
        assert store.state['status'] == 'busy'
        assert command[-1] == '--submissions-only'
        assert environment['EDITORIAL_INTAKE_MODE'] == 'batch'
        assert environment['EDITORIAL_PRIVATE_FEEDBACK_ENABLED'] == 'false'
        assert 'CLOUD_DISCOVERY_BATCH' not in environment
        engine = create_engine(environment['DATABASE_URL'])
        with Session(engine) as session:
            row = session.get(Submission, 1)
            assert row.payload['publication_evidence'] is False and row.status == 'new'
        engine.dispose()
        calls.append(command)
        return 1  # A failed worker still checkpoints accepted candidates for the next cycle.
    monkeypatch.setattr(runtime, 'run_child', child)
    assert execute(context, tmp_path, monkeypatch, mode='discovery', environment=env) == 1
    assert store.state['status'] == 'ready'
    receipt = store.state['last_discovery']
    assert receipt['created'] == 1 and receipt['runtime_exit_code'] == 1
    assert len(receipt['batch_sha256']) == 64
    assert receipt['candidates'][0]['intake_status'] == 'new'
    assert receipt['candidates'][0]['deliveries'] == []
    # A replay restores the committed DB, observes the same candidate and calls no worker.
    (tmp_path / 'again').mkdir()
    assert execute(context, tmp_path / 'again', monkeypatch,
                   mode='discovery', environment=env) == 0
    assert len(calls) == 1
    assert store.state['last_discovery']['created'] == 0
    assert store.state['last_discovery']['candidates'][0]['submission_id'] == 1
    assert len(drive.files) == 2


@pytest.mark.parametrize('mode,batch', [
    ('discovery', '{"version":1,"city":"belgrade","urls":[],"ready":true}'),
    ('discovery', ''), ('preview', '{"version":1}'), ('editorial', '{"version":1}'),
    ('invalid', ''),
])
def test_invalid_discovery_never_claims_or_runs(context, tmp_path, monkeypatch, mode, batch):
    store, _ = context
    monkeypatch.setattr(runtime, 'run_child', lambda *a: pytest.fail('side effects'))
    with pytest.raises(ValueError):
        execute(context, tmp_path, monkeypatch, mode=mode,
                environment={'CLOUD_DISCOVERY_BATCH': batch})
    assert store.sha == 'initial'


@pytest.mark.parametrize('failure', ['claim', 'upload', 'commit', 'cutover'])
def test_discovery_requires_canonical_claim_and_durable_checkpoint(
    context, tmp_path, monkeypatch, failure,
):
    store, drive = context
    env = {'ACTIONS_CUTOVER_CONFIRMED': 'true', 'GITHUB_REPOSITORY': runtime.REPO,
           'GITHUB_REF': 'refs/heads/main', 'CLOUD_DISCOVERY_BATCH': json.dumps({
               'version': 1, 'city': 'belgrade', 'urls': ['https://www.beograd.rs/example']})}
    calls = []
    monkeypatch.setattr(runtime, 'run_child', lambda *a: calls.append(a) or 0)
    if failure == 'claim':
        monkeypatch.setattr(store, 'write', lambda *a: (_ for _ in ()).throw(ValueError('CAS')))
    if failure == 'cutover':
        env['ACTIONS_CUTOVER_CONFIRMED'] = 'false'
    store.fail_commit = failure == 'commit'
    drive.fail_upload = failure == 'upload'
    with pytest.raises(ValueError):
        execute(context, tmp_path, monkeypatch, mode='discovery', environment=env)
    assert 'last_discovery' not in store.state
    if failure in {'claim', 'cutover'}:
        assert not calls and store.state['status'] == 'ready'
    else:
        assert len(calls) == 1 and store.state['status'] == 'busy'


def test_github_control_updates_have_sha_precondition():
    requests = []
    def handle(request):
        requests.append(request)
        if request.method == 'GET':
            return httpx.Response(200, json={'full_name': runtime.REPO, 'private': True})
        return httpx.Response(409, json={'message': 'conflict'})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        store = runtime.StateStore(client, 'secret')
        with pytest.raises(httpx.HTTPStatusError):
            store.write({'status': 'busy'}, 'known-sha')
    assert json.loads(requests[1].content)['sha'] == 'known-sha'
    assert json.loads(requests[1].content)['branch'] == 'editorial-state'


@pytest.mark.parametrize('metadata', [
    {'full_name': runtime.REPO, 'private': False},
    {'full_name': runtime.REPO, 'private': 'true'},
    {'full_name': runtime.REPO}, {'full_name': 'other/repository', 'private': True},
])
@pytest.mark.parametrize('operation', ['read', 'write'])
def test_public_or_unknown_repository_never_exposes_state(metadata, operation):
    requests = []
    def handle(request):
        requests.append(request)
        assert request.method == 'GET'
        assert request.url.path == f'/repos/{runtime.REPO}'
        return httpx.Response(200, json=metadata)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        store = runtime.StateStore(client, 'secret')
        with pytest.raises(ValueError, match='private repository required'):
            store.read() if operation == 'read' else store.write({'private': 'data'}, 'sha')
    assert len(requests) == 1


def test_privacy_is_rechecked_before_each_state_write():
    checks = []
    writes = []
    def handle(request):
        if request.method == 'GET':
            checks.append(request)
            return httpx.Response(200, json={
                'full_name': runtime.REPO, 'private': len(checks) == 1})
        writes.append(request)
        return httpx.Response(200, json={'content': {'sha': 'claimed'}})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        store = runtime.StateStore(client, 'secret')
        assert store.write({'status': 'busy'}, 'initial') == 'claimed'
        with pytest.raises(ValueError, match='private repository required'):
            store.write({'status': 'ready'}, 'claimed')
    assert len(checks) == 2 and len(writes) == 1


def test_bootstrap_public_repository_is_blocked_before_drive_or_branch_creation(
    state, tmp_path, monkeypatch,
):
    import sys

    from relocant_media.ops import actions_bootstrap

    manifest = tmp_path / 'final.json'
    manifest.write_text(json.dumps(state['snapshot']))
    intake = tmp_path / 'intake.json'
    intake.write_text('{}')
    monkeypatch.setenv('GH_STATE_TOKEN', 'secret')
    monkeypatch.setattr(sys, 'argv', ['bootstrap', '--final-manifest', str(manifest),
        '--intake-state', str(intake), '--work', str(tmp_path / 'work'),
        '--confirm-all-former-writers-fenced'])
    requests = []
    def handle(request):
        requests.append(request)
        assert request.method == 'GET' and request.url.path == f'/repos/{runtime.REPO}'
        return httpx.Response(200, json={'full_name': runtime.REPO, 'private': False})
    client = httpx.Client(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(actions_bootstrap.httpx, 'Client', lambda **kwargs: client)
    monkeypatch.setattr(actions_bootstrap, 'Drive', lambda *args: pytest.fail('Drive access'))
    with pytest.raises(SystemExit) as error:
        actions_bootstrap.main()
    assert error.value.code == 1 and len(requests) == 1


def test_unknown_repository_privacy_blocks_state_network_operations():
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(403, json={'message': 'metadata unavailable'})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            runtime.StateStore(client, 'secret').write({'sensitive': 'state'}, 'sha')
    assert len(requests) == 1 and requests[0].method == 'GET'


@pytest.mark.parametrize('repository', [
    'https://github.com/Owner/state', 'Owner/state/extra', '../state', 'Owner/..',
    'Owner/state?token=secret', 'Owner/state#fragment', 'Owner\\state', '/Owner/state',
    ' Owner/state', 'Owner/state ', 'Owner/', '',
])
def test_state_repository_rejects_paths_urls_and_invalid_names(repository):
    with httpx.Client(transport=httpx.MockTransport(
        lambda request: pytest.fail('invalid repository must not reach network'),
    )) as client:
        with pytest.raises(ValueError, match='owner/name'):
            runtime.StateStore(client, 'secret', repository=repository)


def test_public_code_repository_uses_one_private_control_checkpoint(state, tmp_path, monkeypatch):
    control = 'Owner/private-control'
    checkpoint = copy.deepcopy(state)
    sha = 'initial'
    requests = []
    def handle(request):
        nonlocal checkpoint, sha
        requests.append(request)
        assert request.url.host == 'api.github.com'
        assert request.url.path.startswith(f'/repos/{control}')
        assert request.headers['Authorization'] == 'Bearer scoped-state-secret'
        if request.url.path == f'/repos/{control}':
            return httpx.Response(200, json={'full_name': control, 'private': True})
        assert request.url.path == f'/repos/{control}/contents/state/current.json'
        if request.method == 'GET':
            return httpx.Response(200, json={
                'content': base64.b64encode(json.dumps(checkpoint).encode()).decode(),
                'sha': sha,
            })
        body = json.loads(request.content)
        assert body['sha'] == sha and body['branch'] == 'editorial-state'
        checkpoint = json.loads(base64.b64decode(body['content']))
        sha += 'x'
        return httpx.Response(200, json={'content': {'sha': sha}})
    def child(command, env):
        assert checkpoint['status'] == 'busy'
        assert env['GITHUB_REPOSITORY'] == runtime.REPO
        assert 'GH_STATE_TOKEN' not in env and 'GH_STATE_REPOSITORY' not in env
        return 0
    monkeypatch.setattr(runtime, 'run_child', child)
    monkeypatch.setattr(runtime, 'export_public', lambda *args: None)
    drive = MemoryDrive((tmp_path / 'original/editorial.sqlite3').read_bytes())
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        store = runtime.StateStore(client, 'scoped-state-secret', repository=control)
        assert runtime.execute(store, drive, work=tmp_path / 'private-work',
            output=tmp_path / 'public.json', folder='folder_id_1', mode='editorial', environment={
                'ACTIONS_CUTOVER_CONFIRMED': 'true', 'GITHUB_REPOSITORY': runtime.REPO,
                'GITHUB_REF': 'refs/heads/main', 'GH_STATE_REPOSITORY': control,
                'GH_STATE_TOKEN': 'scoped-state-secret'}) == 0
    assert checkpoint['status'] == 'ready' and sha == 'initialxx'
    assert len([r for r in requests if r.method == 'PUT']) == 2


@pytest.mark.parametrize('metadata', [
    {'full_name': 'Owner/private-control', 'private': False},
    {'full_name': 'Owner/other', 'private': True},
    {'full_name': runtime.REPO, 'private': True},
])
def test_selected_control_repository_requires_its_own_verified_privacy(metadata):
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, json=metadata)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ValueError, match='private repository required'):
            runtime.StateStore(client, 'secret', repository='Owner/private-control').read()
    assert len(requests) == 1


def test_bootstrap_targets_private_repository_and_its_default_branch(state, tmp_path, monkeypatch):
    import base64
    import sys

    from relocant_media.ops import actions_bootstrap

    control = 'Owner/private-control'
    manifest = tmp_path / 'final.json'
    manifest.write_text(json.dumps(state['snapshot']))
    intake = tmp_path / 'intake.json'
    intake.write_text('{"attempts":2}')
    monkeypatch.setenv('GH_STATE_REPOSITORY', control)
    monkeypatch.setenv('GH_STATE_TOKEN', 'scoped-state-secret')
    monkeypatch.setattr(sys, 'argv', ['bootstrap', '--final-manifest', str(manifest),
        '--intake-state', str(intake), '--work', str(tmp_path / 'work'),
        '--confirm-all-former-writers-fenced'])
    requests, saved = [], []
    def handle(request):
        requests.append(request)
        assert request.url.path.startswith(f'/repos/{control}')
        if request.url.path == f'/repos/{control}':
            return httpx.Response(200, json={'full_name': control, 'private': True,
                                           'default_branch': 'control/trunk'})
        if request.url.path.endswith('/contents/state/current.json'):
            if request.method == 'GET':
                return httpx.Response(200, json={'content': base64.b64encode(
                    json.dumps(saved[0]).encode()).decode(), 'sha': 'created'}) if saved else (
                        httpx.Response(404))
            saved.append(json.loads(base64.b64decode(json.loads(request.content)['content'])))
            return httpx.Response(201, json={})
        if request.url.path.endswith('/git/ref/heads/editorial-state'):
            return httpx.Response(404)
        if request.method == 'GET':
            assert request.url.raw_path.endswith(b'/git/ref/heads/control%2Ftrunk')
            return httpx.Response(200, json={'object': {'sha': 'private-default-head'}})
        assert request.url.path.endswith('/git/refs')
        assert json.loads(request.content) == {
            'ref': 'refs/heads/editorial-state', 'sha': 'private-default-head'}
        return httpx.Response(201, json={})
    client = httpx.Client(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(actions_bootstrap.httpx, 'Client', lambda **kwargs: client)
    monkeypatch.setattr(actions_bootstrap, 'Drive', lambda *args: object())
    restores = []
    monkeypatch.setattr(actions_bootstrap, 'restored', lambda *args: restores.append(args))
    actions_bootstrap.main()
    assert saved[0]['status'] == 'ready' and saved[0]['intake_state']['attempts'] == 2
    assert len(restores) == 1
    assert len([r for r in requests if r.method == 'POST']) == 1


@pytest.mark.parametrize('failure', ['commit', 'termination'])
def test_projection_is_not_publishable_before_ready_checkpoint(
    context, tmp_path, monkeypatch, failure,
):
    from relocant_media.ops.newsroom_export import snapshot
    store, _ = context
    output = tmp_path / '_site/data.json'
    def exported(database, provisional, observed_at, run_dir):
        assert provisional.parent == tmp_path / 'work'
        assert not output.exists()
        provisional.write_text(json.dumps(snapshot(ROOT)))
    original_write = store.write
    def checked_write(state, sha):
        assert not output.exists()
        if state['status'] == 'ready' and failure == 'termination':
            raise KeyboardInterrupt('simulated termination before checkpoint')
        return original_write(state, sha)
    monkeypatch.setattr(store, 'write', checked_write)
    store.fail_commit = failure == 'commit'
    monkeypatch.setattr(runtime, 'export_public', exported)
    monkeypatch.setattr(runtime, 'run_child', lambda *args: 0)
    with pytest.raises((ValueError, KeyboardInterrupt)):
        runtime.execute(*context, work=tmp_path / 'work', output=output,
                        folder='folder_id_1', mode='editorial', environment={
                            'ACTIONS_CUTOVER_CONFIRMED': 'true',
                            'GITHUB_REPOSITORY': runtime.REPO, 'GITHUB_REF': 'refs/heads/main'})
    assert not output.exists()
    assert store.state['status'] == 'busy'
    assert not (tmp_path / 'work/public-projection.json').exists()


def test_workflow_never_uploads_private_database_or_runs_on_pr():
    import yaml
    document = yaml.safe_load((ROOT / '.github/workflows/editorial-actions.yml').read_text())
    triggers = document.get('on', document.get(True))
    assert 'pull_request' not in triggers and 'push' not in triggers
    assert document['jobs']['cycle']['concurrency'] == {
        'group': 'canonical-editorial-state', 'cancel-in-progress': False, 'queue': 'max'}
    steps = document['jobs']['cycle']['steps']
    uploads = [s for s in steps if s.get('uses', '').startswith('actions/upload-')]
    assert len(uploads) == 1 and uploads[0]['with']['path'] == '_site'
    assert 'ACTIONS_EDITORIAL_ENABLED' in document['jobs']['cycle']['if']
    worker = next(step for step in steps if step.get('id') == 'runtime')
    assert worker['env']['GH_STATE_REPOSITORY'] == '${{ vars.EDITORIAL_STATE_REPOSITORY }}'
    assert worker['env']['GH_STATE_TOKEN'] == '${{ secrets.EDITORIAL_STATE_TOKEN || github.token }}'


@pytest.mark.parametrize(("kind", "heading"), [("morning", "Утренняя"), ("evening", "Вечерняя")])
@pytest.mark.parametrize(("status", "result", "dispatch"), [
    ("in_progress", None, False),
    ("completed", "success", False),
    ("completed", "failure", True),
])
def test_chain_can_check_a_missed_issue_without_waiting_for_cron(
    monkeypatch, kind, heading, status, result, dispatch,
):
    import yaml

    workflow = ROOT / ".github/workflows/editorial-actions.yml"
    jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
    field = f"{kind}_watch_date"
    assert jobs["cycle"]["outputs"][field] == ("${{ steps.runtime.outputs." + field + " }}")
    step = jobs["chain"]["steps"][1]
    assert step["continue-on-error"] is True
    assert field in step["if"]
    monkeypatch.setenv("GH_REPO", runtime.REPO)
    monkeypatch.setenv(f"{kind.upper()}_DATE", "2026-11-22")
    monkeypatch.setattr(subprocess, "check_output", lambda *_args, **_options: json.dumps([
        {"displayTitle": f"{heading} сводка · 2026-11-22", "status": status, "conclusion": result},
    ]))
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    exec(compile(step["run"], str(workflow), "exec"), {})
    if dispatch:
        run.assert_called_once()
        assert run.call_args.args[0][-4:] == [
            "-f", "dry_run=false", "-f", f"{kind}_date=2026-11-22",
        ]
    else:
        run.assert_not_called()


def test_drive_upload_requires_full_readback_hash(tmp_path, monkeypatch):
    calls = []
    def handle(request):
        calls.append(request)
        if request.method == 'POST':
            return httpx.Response(200, json={'id': 'saved_id_1'})
        return httpx.Response(200, content=b'wrong bytes')
    path = tmp_path / 'snapshot'
    path.write_bytes(b'original bytes')
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        drive = object.__new__(runtime.Drive)
        drive.client = client
        monkeypatch.setattr(drive, 'headers', lambda: {'Authorization': 'Bearer private'})
        with pytest.raises(ValueError, match='readback differs'):
            drive.upload(path, 'folder_id_1')
    assert len(calls) == 2
    assert calls[1].url.params['alt'] == 'media'


def test_intake_preserves_last_editorial_models(context, tmp_path, monkeypatch):
    from relocant_media.ops.newsroom_export import snapshot
    store, _ = context
    old = {'status': 'PRIMARY_OK', 'observed_at': '2026-10-25T00:00:00+00:00',
           'ai_calls': [{'provider': 'gemini', 'model': 'verified-model', 'task': 'facts'}]}
    store.state['last_cycle'] = old
    def exported(database, output, observed_at, run_dir):
        assert run_dir is None
        output.write_text(json.dumps(snapshot(ROOT)))
    monkeypatch.setattr(runtime, 'export_public', exported)
    monkeypatch.setattr(runtime, 'run_child', lambda *args: 0)
    output = tmp_path / 'public.json'
    runtime.execute(*context, work=tmp_path / 'work', output=output,
                    folder='folder_id_1', mode='intake', environment={
                        'ACTIONS_CUTOVER_CONFIRMED': 'true', 'GITHUB_REPOSITORY': runtime.REPO,
                        'GITHUB_REF': 'refs/heads/main'})
    city = json.loads(output.read_text())['cities'][0]
    assert city['last_cycle']['observed_at'] == old['observed_at']
    assert city['last_cycle']['ai_calls'][0]['model'] == 'verified-model'


def test_intake_projection_reports_only_public_digest_receipts(context, tmp_path, monkeypatch):
    from relocant_media.ops.newsroom_export import snapshot

    observed = '2026-11-23T21:00:00+00:00'
    store, _ = context
    store.state['digest_receipts'] = {
        'belgrade:2026-11-23:morning': {
            'state': 'sent', 'message_id': 163, 'html_sha256': 'PRIVATE',
        },
        'belgrade:2026-11-23:evening': {'state': 'uncertain', 'token': 'PRIVATE'},
    }

    def archived(database, output):
        return {**create_snapshot(database, output), 'created_at': observed}

    def exported(database, output, observed_at, run_dir):
        payload = snapshot(ROOT)
        payload['cities'][0].update(
            runtime_source_count=1, runtime_status='available', observed_at=observed_at,
            daily_brief={'timezone': 'Europe/Belgrade', 'days': [{
                'local_date': '2026-11-23', 'post_count': 0, 'message_ids': [],
                'views': None, 'measured_posts': 0,
            }]},
        )
        output.write_text(json.dumps(payload))

    monkeypatch.setattr(runtime, 'create_snapshot', archived)
    monkeypatch.setattr(runtime, 'export_public', exported)
    monkeypatch.setattr(runtime, 'run_child', lambda *args: 0)
    monkeypatch.setattr(runtime, 'due_digest_slot', lambda *_: None)
    output = tmp_path / 'public.json'
    runtime.execute(*context, work=tmp_path / 'work', output=output,
                    folder='folder_id_1', mode='intake', environment={
                        'ACTIONS_CUTOVER_CONFIRMED': 'true', 'GITHUB_REPOSITORY': runtime.REPO,
                        'GITHUB_REF': 'refs/heads/main'})
    saved = output.read_text(encoding='utf-8')
    day, = json.loads(saved)['cities'][0]['daily_brief']['days']
    assert day['morning'] == {'status': 'sent', 'message_id': 163}
    assert day['evening'] == {'status': 'unconfirmed'}
    assert 'PRIVATE' not in saved


def test_capacity_guard_blocks_before_claim_or_child(context, tmp_path, monkeypatch):
    before = context[0].read()
    monkeypatch.setattr(runtime, 'MAX_BYTES', 16 * 1024 * 1024)
    monkeypatch.setattr(runtime, 'run_child', lambda *args: pytest.fail('must not run child'))
    with pytest.raises(runtime.SnapshotCapacityError):
        execute(context, tmp_path, monkeypatch)
    assert context[0].read() == before


def test_capacity_reserve_boundary(tmp_path, monkeypatch):
    database = tmp_path / 'snapshot'
    monkeypatch.setattr(runtime, 'MAX_BYTES', 100)
    monkeypatch.setattr(runtime, 'SNAPSHOT_GROWTH_RESERVE', 20)
    database.write_bytes(b'x' * 80)
    runtime.require_snapshot_capacity(database)
    database.write_bytes(b'x' * 81)
    with pytest.raises(runtime.SnapshotCapacityError):
        runtime.require_snapshot_capacity(database)


@pytest.mark.skipif(sys.platform == "win32", reason="storage helper requires fcntl")
def test_storage_bounds_agree():
    from relocant_media.ops import ssh_state_client, ssh_state_storage
    assert runtime.MAX_BYTES == ssh_state_client.MAX_BLOB == ssh_state_storage.MAX_BLOB
    assert runtime.MAX_BYTES == 256 * 1024 * 1024


def test_projection_failure_commits_receipts_without_public_artifact(
        context, tmp_path, monkeypatch):
    store, drive = context
    monkeypatch.setattr(runtime, 'run_child', lambda *args: 0)
    def broken_projection(database, output, *args):
        output.write_text('PRIVATE partial output')
        raise ValueError('PRIVATE diagnostic')
    monkeypatch.setattr(runtime, 'export_public', broken_projection)
    env = {'ACTIONS_CUTOVER_CONFIRMED': 'true', 'GITHUB_REPOSITORY': runtime.REPO,
           'GITHUB_REF': 'refs/heads/main'}
    assert runtime.execute(store, drive, work=tmp_path / 'work',
        output=tmp_path / 'public.json', folder='folder_id_1', mode='editorial',
        environment=env) == 1
    assert store.state['status'] == 'ready'
    assert store.state['last_exit_code'] == 0
    assert not (tmp_path / 'public.json').exists()
    assert not (tmp_path / 'work/public-projection.json').exists()


@pytest.mark.parametrize("fail_commit", [False, True])
def test_private_checkpoint_precedes_projection_and_receipt_requires_committed_state(
        context, tmp_path, monkeypatch, fail_commit):
    from relocant_media.ops.newsroom_export import snapshot

    store, memory = context
    checkpoints = []
    class PrivateSSH(runtime.SSHStateClient):
        def __init__(self):
            pass
        def download(self, file_id):
            return memory.download(file_id)
        def upload(self, path, folder):
            return memory.upload(path, folder)
        def checkpoint(self, state, expected_sha, path):
            checkpoints.append(copy.deepcopy({'state': state, 'sha': expected_sha}))
            return 'c' * 64
    monkeypatch.setattr(runtime, 'run_child', lambda *args: 0)
    work = tmp_path / 'work'
    receipt = work / 'observation-receipt.json'
    def projection(database, destination, *args):
        assert len(checkpoints) == 1
        assert store.state['status'] == 'ready'
        assert checkpoints[0]['state'] == store.state
        assert checkpoints[0]['sha'] != store.sha
        assert checkpoints[0]['state']['intake_state'] == {'attempts': 2}
        assert checkpoints[0]['state']['last_exit_code'] == 0
        assert not receipt.exists()
        destination.write_text(json.dumps(snapshot(ROOT)), encoding="utf-8")
    monkeypatch.setattr(runtime, 'export_public', projection)
    store.state['intake_state'] = {'attempts': 2}
    store.fail_commit = fail_commit
    def execute():
        return runtime.execute(store, PrivateSSH(), work=work, output=tmp_path / 'public.json',
            folder='folder_id_1', mode='editorial', environment={
                'ACTIONS_CUTOVER_CONFIRMED': 'true', 'GITHUB_REPOSITORY': runtime.REPO,
                'GITHUB_REF': 'refs/heads/main', 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2',
            })
    if fail_commit:
        with pytest.raises(ValueError, match='conflict'):
            execute()
        assert store.state['status'] == 'busy'
        assert not (tmp_path / 'public.json').exists()
        assert not receipt.exists()
    else:
        assert execute() == 0
        assert store.state['status'] == 'ready'
        assert json.loads(receipt.read_text(encoding="utf-8")) == {
            'run_id': '123', 'run_attempt': '2', 'started_at': store.state['started_at'],
            'snapshot_sha256': store.state['snapshot']['sha256'],
        }
    assert checkpoints[0]['state']['snapshot']['sha256']


def test_verified_intent_survives_snapshot_upload_lost_reply(
    context, tmp_path, monkeypatch, capsys,
):
    store, memory = context
    checkpoint = {}
    saved_blobs = {}

    class PrivateSSH(runtime.SSHStateClient):
        def __init__(self):
            pass

        def download(self, file_id):
            return memory.download(file_id)

        def upload(self, path, folder):
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            assert checkpoint["state"]["snapshot"]["drive_file_id"] == digest
            saved_blobs[digest] = data
            raise SSHStorageError("storage_error", "ssh_no_response")

        def checkpoint(self, state, expected_sha, path):
            checkpoint.update(state=copy.deepcopy(state), sha=expected_sha)
            return "c" * 64

    def child(command, env):
        engine = create_engine(env["DATABASE_URL"])
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE recovery_example (id INTEGER PRIMARY KEY)"))
        engine.dispose()
        return 0

    monkeypatch.setattr(runtime, "run_child", child)
    with pytest.raises(SSHStorageError, match="ssh_no_response"):
        execute((store, PrivateSSH()), tmp_path, monkeypatch)
    assert store.state["status"] == "busy"
    assert checkpoint["sha"] == store.sha
    assert checkpoint["state"]["last_exit_code"] == 0
    assert checkpoint["state"]["snapshot"]["sha256"] in saved_blobs
    assert '"recovery_checkpoint_sha256"' in capsys.readouterr().err
    assert not (tmp_path / "public.json").exists()


@pytest.mark.parametrize('invalid', [None, {}, 'PRIVATE-TIP-TOKEN'])
def test_failure_processing_errors_ignore_non_lists(capsys, invalid):
    runtime.print_failure_coordinates({'status': 'PRIMARY_FAILED', 'processing_errors': invalid})
    assert json.loads(capsys.readouterr().err) == {
        'runtime_failure': {'status': 'PRIMARY_FAILED'},
    }


def test_failure_processing_coordinates_are_bounded_and_keep_private_fields_hidden(capsys):
    error = {'stage': 'reject', 'error_type': 'ValueError',
             'error_site': 'gpt_fallback.py:123', 'raw_item_id': 123456,
             'message': 'PRIVATE-TIP-TOKEN', 'url': 'https://private.invalid/secret'}
    runtime.print_failure_coordinates({
        'status': 'PRIMARY_FAILED',
        'processing_errors': [None, {'stage': 'PRIVATE TOKEN',
                                    'error_type': 'https://private.invalid/secret'},
                              error, error, error, error, error],
    })
    captured = capsys.readouterr()
    assert captured.out == ''
    assert 'PRIVATE' not in captured.err and 'private.invalid' not in captured.err
    assert 'raw_item_id' not in captured.err
    assert json.loads(captured.err)['runtime_failure'] == {
        'status': 'PRIMARY_FAILED',
        'processing_errors': [{'stage': 'reject', 'error_type': 'ValueError',
                               'error_site': 'gpt_fallback.py:123'}] * 3,
    }


@pytest.mark.parametrize(("minutes", "due"), [
    (9, False), (10, True), (19, True), (20, False), (30, False),
])
def test_queue_pass_requires_intake_and_time_for_next_collection(minutes, due):
    now = datetime.now(UTC)
    state = {"last_editorial_at": (now - timedelta(minutes=minutes)).isoformat(),
             "queue_pass_pending": True}
    assert not runtime.queue_pass_due(state, now)
    state["last_intake_ok_at"] = (now - timedelta(minutes=40)).isoformat()
    assert not runtime.queue_pass_due(state, now)
    state["last_intake_ok_at"] = (now - timedelta(minutes=2)).isoformat()
    assert runtime.queue_pass_due(state, now) is due


@pytest.mark.parametrize(("updates", "pending"), [
    ({}, True),
    ({"remaining_eligible_count": 5}, False),
    ({"remaining_eligible_count": True}, False),
    ({"remaining_eligible_count": 5, "remaining_gpt_event_count": 0}, True),
    ({"remaining_eligible_count": 5, "remaining_gpt_event_count": 1}, False),
    ({"remaining_gpt_event_count": False}, False),
    ({"remaining_gpt_event_count": 2}, False),
    ({"processing_errors": [{"error_type": "GeminiQuotaCooldown"}]}, False),
    ({"quota_deferred_count": 2}, False),
    ({"hosted_gpt_fallback": {"status": "budget_or_provider_unavailable"}}, False),
    ({"queue_only": True}, False),
])
def test_queue_pressure_excludes_deferred_work_and_model_errors(tmp_path, updates, pending):
    report = {"status": "PRIMARY_PARTIAL", "processing_errors": [],
              "remaining_eligible_count": 6, "gpt_deferred_count": 1, **updates}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert runtime._queue_decision(tmp_path)[0] is pending


_LOCAL_ERROR = {"raw_item_id": 7, "error_type": "StructuredOutputError",
                "scope": "material_format"}


@pytest.mark.parametrize(("updates", "pending"), [
    ({}, True),
    ({"remaining_eligible_count": 5}, False),
    ({"remaining_eligible_count": 5, "processing_errors": [
        {**_LOCAL_ERROR, "excluded_from_queue": True}]}, True),
    ({"processed_raw_item_ids": []}, False),
    ({"processed_raw_item_ids": [7, 8]}, False),
    ({"processed_raw_item_ids": [True]}, False),
    ({"processing_errors": [None]}, False),
    ({"processing_errors": [_LOCAL_ERROR, {**_LOCAL_ERROR, "raw_item_id": 9}]}, False),
    ({"processing_errors": [_LOCAL_ERROR, {"error_type": "TimeoutError"}]}, False),
    ({"processing_errors": [{**_LOCAL_ERROR, "raw_item_id": True}]}, False),
    ({"processing_errors": [{**_LOCAL_ERROR, "error_type": "GeminiWorkerError"}]}, False),
    ({"processing_errors": [{**_LOCAL_ERROR, "scope": None}]}, False),
    ({"hosted_gpt_fallback": {"status": "provider_quota_exceeded"}}, False),
    ({"hosted_gpt_fallback": {"status": "processed", "materials": [{"status": "failed"}]}},
     False),
    ({"batch_preselection": {"status": "fallback", "error_stage": "provider"}}, False),
    ({"queue_only": True}, False),
])
def test_only_one_verified_format_error_allows_unrelated_work(tmp_path, updates, pending):
    report = {"status": "PRIMARY_PARTIAL", "processing_errors": [_LOCAL_ERROR],
              "processed_raw_item_ids": [8], "remaining_eligible_count": 6,
              "gpt_deferred_count": 0, **updates}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert runtime._queue_decision(tmp_path)[0] is pending


@pytest.mark.parametrize(("changes", "expected"), [
    ({}, True), ({"remaining_local_deadline_count": 0}, False),
    ({"remaining_local_deadline_count": True}, False),
    ({"remaining_local_deadline_count": 2}, False),
    ({"remaining_gpt_event_count": 2}, False),
    ({"queue_only": True}, False), ({"scope_limited": True}, False),
    ({"submissions_only": True}, False), ({"quota_deferred_count": 1}, False),
    ({"processing_errors": [_LOCAL_ERROR], "processed_raw_item_ids": [8]}, False),
    ({"hosted_gpt_fallback": {"status": "budget_or_provider_unavailable"}}, False),
])
def test_small_queue_pass_requires_a_confirmed_local_deadline(tmp_path, changes, expected):
    report = {"status": "PRIMARY_PARTIAL", "processing_errors": [],
              "remaining_eligible_count": 2, "remaining_gpt_event_count": 1,
              "gpt_deferred_count": 2, "remaining_local_deadline_count": 1, **changes}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert runtime._queue_decision(tmp_path, calls=[])[0] is expected
    assert not runtime._queue_decision(tmp_path, calls=[{"status": "failed"}])[0]


@pytest.mark.parametrize(("change", "expected"), [
    ({}, True), ({"remaining_eligible_count": 0, "remaining_audit_count": 5,
                  "batch_preselection": {"status": "not_needed"}}, True),
    ({"remaining_audit_count": 4}, False), ({"remaining_due_count": 18}, False),
    ({"remaining_audit_count": True}, False), ({"remaining_due_count": "19"}, False),
    ({"remaining_eligible_count": -1}, False), ({"quota_deferred_count": 1}, False),
    ({"gpt_deferred_count": 1}, False), ({"fallback_required": True}, False),
    ({"queue_only": True}, False), ({"scope_limited": True}, False),
    ({"submissions_only": True}, False), ({"processed_raw_item_ids": [False]}, False),
    ({"processing_errors": [_LOCAL_ERROR]}, False),
    ({"hosted_gpt_fallback": {"status": "processed"}}, False),
    ({"batch_preselection": {"status": "fallback"}}, False),
])
def test_small_queue_with_audits_gets_one_mixed_pass_after_clean_full_cycle(
    tmp_path, change, expected,
):
    report = {"status": "PRIMARY_PARTIAL", "processing_errors": [],
              "processed_raw_item_ids": [1, 2, 3, 4, 5, 6, 7, 8],
              "remaining_eligible_count": 4, "remaining_audit_count": 19,
              "remaining_due_count": 19, "gpt_deferred_count": 0,
              "batch_preselection": {"status": "ranked"},
              "hosted_gpt_fallback": {"status": "no_pending_candidates"}, **change}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    calls = [{"provider": "gemini", "status": "completed"}]
    ready = {}
    decision = runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls, quota=None)
    assert decision[0] is expected
    assert "queue_series" not in ready
    if expected:
        assert decision[1] == "rejection_audit_backlog"
        assert not runtime._schedule_queue(
            {}, tmp_path, queue_only=True, calls=calls, quota=None)[0]
        assert not runtime._schedule_queue({}, tmp_path, queue_only=False, calls=calls, quota={})[0]
        for bad in ([], [{"provider": "gemini", "status": "failed"}],
                    [{"provider": "openai", "status": "completed"}]):
            assert not runtime._queue_decision(tmp_path, calls=bad)[0]


def test_mixed_pass_after_successful_audits_with_closed_rank_reserve(tmp_path):
    done = list(range(1, 10))
    batch = dict(status="ranked", submitted_count=6, full_review_ids=done,
                 protected_ids=[3], selected_ids=done[3:8], media_extension_ids=[9],
                 deferred_ids=[])
    row = dict(raw_item_id=1, status="human_review", reason="selection_ungrounded_evidence",
               lifecycle_state="blocked", lifecycle_reason="attempt_budget_exhausted",
               call_offset=0, call_count=2, settled_for_queue=True)
    hosted = dict(status="processed", materials=[row], model_calls=2, packet_sizes=[1])
    report = dict(status="PRIMARY_PARTIAL", processing_errors=[], processed_raw_item_ids=done,
                  remaining_eligible_count=0, remaining_audit_count=20, remaining_due_count=20,
                  gpt_deferred_count=0, fallback_required=True, lifecycle_fallback_ids=[1],
                  first_attempts={"started": 7}, hosted_gpt_fallback=hosted,
                  batch_preselection=batch)
    rank = dict(provider="gemini", task="rank", status="completed")
    calls = [dict(rank, task="batch_preselect"), *[dict(rank, task="audit_rejection")] * 2,
             *[rank] * 9, *[dict(rank, provider="openai")] * 2]

    def schedule(data=report, log=calls, quota=None):
        (tmp_path / "server-report.json").write_text(json.dumps(data))
        ready = {}
        result = runtime._schedule_queue(
            ready, tmp_path, queue_only=False, calls=log, quota=quota)
        assert "queue_series" not in ready
        return result

    assert schedule() == (True, "rejection_audit_backlog")
    assert schedule(dict(report, remaining_eligible_count=1, batch_preselection=dict(
        batch, submitted_count=7, deferred_ids=[10]))) == (True, "rejection_audit_backlog")
    assert not schedule(quota={"retry_after_seconds": 30})[0]
    for change in (
        {"remaining_audit_count": 4}, {"remaining_due_count": 19}, {"remaining_eligible_count": 1},
        {"first_attempts": {"started": 6}}, {"processed_raw_item_ids": done[:-1]},
        {"lifecycle_fallback_ids": [2]}, {"deferred_audit_ids": [2]},
        {"scheduled_audit_retry_ids": [2]}, {"extension_stop": "time"}, {"queue_only": True},
        {"batch_preselection": dict(batch, protected_ids=[1])},
        {"batch_preselection": dict(batch, deferred_ids=None)},
        {"batch_preselection": dict(batch, submitted_count=7)},
    ):
        assert not schedule({**report, **change})[0], change
    for bad in ({"settled_for_queue": False}, {"lifecycle_state": "waiting"}, {"raw_item_id": 4},
                {"call_count": 1}, {"reason": "selection_brief_missing"}):
        assert not schedule(dict(report, hosted_gpt_fallback=dict(
            hosted, materials=[dict(row, **bad)])))[0]
    stopped = dict(hosted, stop_reason="call_budget")
    assert not schedule(dict(report, hosted_gpt_fallback=stopped))[0]
    assert not schedule(log=calls[:1]+calls[2:])[0]
    assert not schedule(log=calls[:-1]+[dict(calls[-1], task="claims")])[0]


def test_closed_audit_handoff_with_interleaved_ranking_leaves_fresh_counts_intact(tmp_path):
    # №25089. После первой проверки повторили оценку, вторую завершил GPT.
    full = list(range(1, 11))
    batch = dict(status="ranked", submitted_count=7, full_review_ids=full,
                 protected_ids=[3], selected_ids=full[3:8], media_extension_ids=[9, 10],
                 deferred_ids=[])
    row = dict(raw_item_id=2, status="skipped", reason="ranking_rejected",
               lifecycle_state="blocked", lifecycle_reason="fallback_editorial_rejection",
               call_offset=0, call_count=1, settled_for_queue=True)
    hosted = dict(status="processed", materials=[row], model_calls=1, packet_sizes=[1])
    report = dict(status="PRIMARY_PARTIAL", processing_errors=[], processed_raw_item_ids=full,
                  remaining_eligible_count=0, remaining_audit_count=26, remaining_due_count=26,
                  gpt_deferred_count=0, fallback_required=True, lifecycle_fallback_ids=[2],
                  deferred_audit_ids=[2], first_attempts={"started": 8},
                  hosted_gpt_fallback=hosted, batch_preselection=batch)
    rank = dict(provider="gemini", task="rank", status="completed")
    check = dict(rank, task="audit_rejection")
    gpt = dict(rank, provider="openai")

    def schedule(data=report, middle=(rank,), fresh=10, quota=None, tail=gpt):
        (tmp_path / "server-report.json").write_text(json.dumps(data))
        ready = {}
        calls = [dict(rank, task="batch_preselect"), check, *middle, check, *[rank] * fresh, tail]
        result = runtime._schedule_queue(
            ready, tmp_path, queue_only=False, calls=calls, quota=quota)
        assert "queue_series" not in ready
        return result

    for middle in [(), (rank,), (rank, rank)]:
        assert schedule(middle=middle) == (True, "rejection_audit_backlog")
        assert not schedule(middle=middle, fresh=7)[0]
    for ids in ([1], [2, 2], [1, 2], [True], [2.0], "2", None):
        assert not schedule(dict(report, deferred_audit_ids=ids))[0]
    for change in ({"settled_for_queue": False}, {"lifecycle_state": "waiting"},
                   {"lifecycle_reason": "processing_error"}, {"call_offset": 1}):
        assert not schedule(dict(report, hosted_gpt_fallback=dict(
            hosted, materials=[dict(row, **change)])))[0]
    assert not schedule(dict(report, scheduled_audit_retry_ids=[2]))[0]
    assert not schedule(middle=(rank, rank, rank))[0]
    assert not schedule(middle=(dict(rank, task="claims"),))[0]
    assert not schedule(middle=(dict(rank, status="failed"),))[0]
    assert not schedule(quota={"retry_after_seconds": 60})[0]
    assert not schedule(tail=dict(gpt, status="failed"))[0]


def test_audits_after_outage_require_all_reserve_decisions_and_live_ranking(tmp_path):
    report, (failed, good, gpt) = _recovered_http_report()
    report["processing_errors"][0]["excluded_from_queue"] = True
    full = [1, 2, 3, 4, 7, 5, 6, 8]
    batch = dict(status="fallback", error_stage="provider", error_type="GeminiWorkerError",
                 error_phase="http_error_5xx", submitted_count=7, full_review_ids=full,
                 protected_ids=[3], selected_ids=full[3:], deferred_ids=[9, 10])
    hosted = report["hosted_gpt_fallback"]
    row = hosted["materials"][0]
    row.update(call_offset=1, call_count=2, settled_for_queue=True,
               reason="selection_brief_missing")
    audit = dict(row, raw_item_id=1, call_offset=0, call_count=1,
                 status="skipped", reason="ranking_rejected")
    hosted.update(materials=[audit, row], packet_sizes=[2], model_calls=3)
    report.update(processed_raw_item_ids=[i for i in full if i != 7], first_attempts={"started": 6},
                  remaining_eligible_count=2, remaining_audit_count=22, remaining_due_count=22,
                  fallback_required=True, lifecycle_fallback_ids=[1], batch_preselection=batch)
    order = dict(failed, task="batch_preselect", occurred_at="2026-12-13T09:20:55+00:00")
    before = [order, dict(good, task="audit_rejection"), dict(good, task="audit_rejection")]
    claims = dict(failed, task="claims")
    calls = [*before, good, good, good, claims, good, good, good, gpt, gpt, gpt]

    def schedule(data=report, log=calls, quota=None):
        (tmp_path / "server-report.json").write_text(json.dumps(data))
        ready = {}
        decision = runtime._schedule_queue(
            ready, tmp_path, queue_only=False, calls=log, quota=quota)
        assert "queue_series" not in ready
        return decision

    assert schedule() == (True, "recovered_audit_backlog")
    assert not schedule(quota={"retry_after_seconds": 30})[0]
    for change in (
        {"remaining_eligible_count": 3}, {"remaining_audit_count": 4}, {"remaining_due_count": 21},
        {"processed_raw_item_ids": full}, {"lifecycle_fallback_ids": [2]},
        {"deferred_audit_ids": [1]}, {"scheduled_audit_retry_ids": [1]}, {"gpt_deferred_count": 1},
        {"scope_limited": True}, {"queue_only": True}, {"extension_stop": "errors"},
        {"processing_errors": [dict(report["processing_errors"][0], excluded_from_queue=False)]},
        {"batch_preselection": dict(batch, retry_block="server_delay")},
        {"batch_preselection": dict(batch, error_phase="http_error_429")},
        {"batch_preselection": dict(batch, protected_ids=[1])},
        {"hosted_gpt_fallback": dict(hosted, stop_reason="call_budget")},
        {"hosted_gpt_fallback": dict(
            hosted, materials=[audit, dict(row, settled_for_queue=False)])},
        {"hosted_gpt_fallback": dict(hosted, materials=[dict(audit, call_offset=1), row])},
    ):
        assert not schedule({**report, **change})[0], change
    for log in (calls[:-1], [*before, *[good]*6, claims, gpt, gpt, gpt],
                [*calls[:6], dict(claims, occurred_at="другая попытка"), *calls[7:]],
                [*calls[:5], failed, *calls[6:]], [*calls[:-1], dict(gpt, task="verify")]):
        assert not schedule(log=log)[0]


def test_audit_pass_after_recovered_5xx_requires_same_task_and_closed_reserve(tmp_path):
    done = list(range(1, 9))
    row = dict(raw_item_id=1, status="skipped", reason="ranking_rejected",
               lifecycle_state="blocked", lifecycle_reason="fallback_editorial_rejection",
               settled_for_queue=True, call_offset=0, call_count=1)
    hosted = dict(status="processed", materials=[row], model_calls=1, packet_sizes=[1])
    report = dict(status="PRIMARY_PARTIAL", processing_errors=[], processed_raw_item_ids=done,
                  remaining_eligible_count=0, remaining_audit_count=20, remaining_due_count=20,
                  gpt_deferred_count=0, fallback_required=True, lifecycle_fallback_ids=[1],
                  deferred_audit_ids=[1], hosted_gpt_fallback=hosted,
                  batch_preselection={"status": "not_needed", "full_review_ids": done})
    audit = dict(provider="gemini", task="audit_rejection", status="completed")
    failed = dict(audit, status="failed", error_phase="http_error_5xx")
    rank = dict(audit, task="rank")
    reserve = dict(rank, provider="openai")
    calls = [failed, audit, *[rank] * 6, audit, rank, reserve]

    def schedule(data=report, log=calls, quota=None, extra=False):
        (tmp_path / "server-report.json").write_text(json.dumps(data))
        ready = {}
        result = runtime._schedule_queue(ready, tmp_path, queue_only=extra, calls=log, quota=quota)
        assert "queue_series" not in ready
        return result

    assert schedule() == (True, "recovered_audit_backlog")
    assert not schedule(quota={"retry_after_seconds": 60})[0]
    assert not schedule(dict(report, queue_only=True), extra=True)[0]
    for change in (
        {"remaining_audit_count": 4}, {"remaining_due_count": 19},
        {"remaining_eligible_count": 5}, {"remaining_local_deadline_count": 1,
                                         "remaining_eligible_count": 1, "remaining_audit_count": 0},
        {"deferred_audit_ids": [2]}, {"lifecycle_fallback_ids": [1, 2]},
        {"scheduled_audit_retry_ids": [3]}, {"processing_errors": [_LOCAL_ERROR]},
        {"processed_raw_item_ids": done[:-1]}, {"extension_stop": "time"},
        {"scope_limited": True}, {"submissions_only": True}, {"quota_deferred_count": 1},
    ):
        assert not schedule({**report, **change})[0], change
    for log in (
        [failed, rank, reserve], [audit, failed, rank, reserve], [failed, failed, audit, reserve],
        [dict(failed, error_phase="http_error_429"), audit, reserve],
        [dict(failed, task="rank"), audit, reserve], [failed, audit, dict(reserve, task="claims")],
        [failed, audit], [failed, audit, dict(reserve, status="failed")],
    ):
        assert not schedule(log=log)[0]
    for changes in (
        {"materials": [dict(row, raw_item_id=2)]}, {"materials": [dict(row, call_offset=1)]},
        {"materials": [dict(row, settled_for_queue=False)]}, {"materials": [None]},
        {"materials": [dict(row, lifecycle_state="waiting")]}, {"stop_reason": "call_budget"},
        {"omitted": {"2": "deadline"}}, {"packet_sizes": [2]},
    ):
        assert not schedule(dict(report, hosted_gpt_fallback={**hosted, **changes}))[0]


def _isolated_worker_report():
    stamp = "2026-12-13T09:21:01+00:00"
    primary = {"raw_item_id": 7, "scope": "gemini_response", "error_type": "GeminiWorkerError",
               "error_phase": "http_body_received", "call_started_at": stamp}
    fallback = {"raw_item_id": 7, "status": "failed", "error_type": "ReviewEvidenceChanged",
                "scope": "evidence_changed", "lifecycle_state": "blocked",
                "lifecycle_reason": "fallback_attempt_failed", "failure_step": "prepare"}
    report = {"status": "PRIMARY_PARTIAL", "processing_errors": [primary], "run_id": 311,
              "processed_raw_item_ids": [8, 9, 10, 11], "remaining_eligible_count": 42,
              "gpt_deferred_count": 0,
              "hosted_gpt_fallback": {"status": "processed", "materials": [fallback]}}
    calls = [
        {"provider": "gemini", "model": "test", "status": "failed", "occurred_at": stamp,
         "error_phase": "http_body_received"},
        {"provider": "gemini", "model": "test", "status": "completed",
         "occurred_at": "2026-12-13T09:21:05+00:00"},
    ]
    return report, calls


def _recovered_http_report():
    report, calls = _isolated_worker_report()
    report["processing_errors"][0].update(scope="gemini_5xx", error_phase="http_error_5xx")
    calls[0].update(task="rank", duration_seconds=2.004, error_phase="http_error_5xx")
    calls[1].update(task="rank")
    calls.append({"provider": "openai", "model": "reserve", "status": "completed",
                  "task": "rank", "occurred_at": "2026-12-13T09:21:09+00:00"})
    report["hosted_gpt_fallback"].update(model_calls=1, materials=[{
        "raw_item_id": 7, "status": "human_review", "reason": "policy_requires_human_review",
        "lifecycle_state": "blocked", "lifecycle_reason": "separate_publication_approval_required",
    }])
    return report, calls


def _owner_drafts_report():
    report, calls = _recovered_http_report()
    report.update(processed_raw_item_ids=[1, 2, 3, 4, 5, 6, 8, 9, 10],
                  batch_preselection={"status": "ranked", "full_review_ids": list(range(1, 11))},
                  lifecycle_fallback_ids=[1], first_attempts={"started": 8},
                  remaining_eligible_count=7, remaining_audit_count=3, remaining_due_count=3,
                  remaining_gpt_event_count=0, fallback_required=True)
    report["processing_errors"][0]["excluded_from_queue"] = True
    reserve = calls.pop()
    tasks = ["rank", "claims", "verify", "draft"]
    calls.extend({**reserve, "task": task, "occurred_at": f"2026-12-13T09:21:{i}+00:00"}
                 for i, task in enumerate(["rank", *tasks, *tasks], 10))
    draft = dict(status="human_review", lifecycle_state="waiting", settled_for_queue=True,
                 lifecycle_reason="waiting_for_owner_review_preparation")
    report["hosted_gpt_fallback"].update(model_calls=9, packet_sizes=[2], materials=[
        dict(draft, raw_item_id=1, call_offset=0, call_count=5,
             reason="policy_requires_human_review"),
        dict(draft, raw_item_id=7, call_offset=5, call_count=4,
             reason="sensitive_topic_requires_human_review"),
    ])
    return report, calls


@pytest.mark.parametrize("remaining", [5, 7, 18])
def test_owner_drafts_allow_only_one_mixed_pass_after_recovery(tmp_path, remaining):
    report, calls = _owner_drafts_report()
    report["remaining_eligible_count"] = remaining
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls, quota=None) == (
        True, "recovered_owner_drafts")
    assert "queue_series" not in ready
    assert not runtime._schedule_queue({}, tmp_path, queue_only=False, calls=calls, quota={})[0]
    assert not runtime._queue_eligibility(report, calls=calls, series=True)[0]


@pytest.mark.parametrize("problem", [
    "small", "audit_missing", "duplicate", "unrelated", "incomplete", "wrong_order",
    "stale", "wrong_action", "other_hold", "wrong_step", "no_draft", "overlap",
    "quota", "stop", "omitted", "partial", "retry", "not_excluded", "second_failure",
    "unrecovered", "limited", "no_start", "missing_row",
])
def test_owner_drafts_require_confirmed_decisions_for_whole_group(tmp_path, problem):
    report, calls = _owner_drafts_report()
    hosted = report["hosted_gpt_fallback"]
    audit, failed = hosted["materials"]
    if problem == "small":
        report["remaining_eligible_count"] = 4
    elif problem == "audit_missing":
        report["lifecycle_fallback_ids"] = []
    elif problem == "duplicate":
        report["lifecycle_fallback_ids"].append(1)
    elif problem == "unrelated":
        audit["raw_item_id"] = 22
    elif problem == "incomplete":
        report["batch_preselection"]["full_review_ids"].pop()
    elif problem == "wrong_order":
        report["processed_raw_item_ids"].reverse()
    elif problem == "stale":
        del audit["settled_for_queue"]
    elif problem == "wrong_action":
        failed["lifecycle_reason"] = "processing_error"
    elif problem == "other_hold":
        failed["reason"] = "unknown"
    elif problem == "wrong_step":
        calls[-2]["task"] = "rank"
    elif problem == "no_draft":
        calls.pop()
    elif problem == "overlap":
        failed["call_offset"] = 4
    elif problem == "quota":
        calls[0]["quota"] = True
    elif problem == "stop":
        hosted["stop_reason"] = "limit"
    elif problem == "omitted":
        hosted["omitted"] = {"8": "deadline"}
    elif problem == "partial":
        hosted["packet_sizes"] = [1]
    elif problem == "retry":
        report["deferred_audit_ids"] = [9]
    elif problem == "not_excluded":
        report["processing_errors"][0]["excluded_from_queue"] = False
    elif problem == "second_failure":
        calls[-1]["status"] = "failed"
    elif problem == "unrecovered":
        calls[1]["model"] = "other"
    elif problem == "limited":
        report["scope_limited"] = True
    elif problem == "no_start":
        report["first_attempts"]["started"] = 0
    elif problem == "missing_row":
        hosted["materials"].pop()
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert not runtime._schedule_queue({}, tmp_path, queue_only=False, calls=calls, quota=None)[0]


def _closed_citations_report():
    report, calls = _recovered_http_report()
    hosted = report["hosted_gpt_fallback"]
    hosted.update(model_calls=6, materials=[
        dict(raw_item_id=key, status="blocked", reason="ungrounded_citation",
             lifecycle_state="blocked", lifecycle_reason="separate_publication_approval_required")
        for key in (8, 7)
    ])
    reserve = calls.pop()
    for second, task in enumerate(["rank", "claims", "claims"] * 2, start=10):
        calls.append({**reserve, "task": task,
                      "occurred_at": f"2026-12-13T09:21:{second}+00:00"})
    return report, calls


@pytest.mark.parametrize("problem", [
    "missing_card", "duplicate", "mixed", "other_reason", "other_block", "uncommitted",
    "wrong_task", "missing_call", "wrong_order", "other_model", "before_failure",
    "not_recovered", "quota", "reserve_error", "missing_stamp", "incomplete_group",
])
def test_closed_citations_require_all_receipts_and_consistent_audit(tmp_path, problem):
    report, calls = _closed_citations_report()
    hosted = report["hosted_gpt_fallback"]
    other, failed = hosted["materials"]
    if problem == "missing_card":
        failed["raw_item_id"] = 42
    elif problem == "duplicate":
        other["raw_item_id"] = 7
    elif problem == "mixed":
        other.update(status="skipped", reason="ranking_rejected")
    elif problem == "other_reason":
        failed["reason"] = "draft_coverage_ungrounded"
    elif problem == "other_block":
        failed["lifecycle_reason"] = "delivery_reconciliation_required"
    elif problem == "uncommitted":
        other["lifecycle_state"] = "waiting"
    elif problem == "wrong_task":
        calls[-1]["task"] = "draft"
    elif problem == "missing_call":
        calls.pop()
    elif problem == "wrong_order":
        calls[-1], calls[-2] = calls[-2], calls[-1]
    elif problem == "other_model":
        calls[-1]["model"] = "other"
    elif problem == "before_failure":
        calls[2]["occurred_at"] = calls[0]["occurred_at"]
    elif problem == "not_recovered":
        calls.pop(1)
    elif problem == "quota":
        calls[0]["error_phase"] = "http_error_429"
    elif problem == "reserve_error":
        calls[-1]["status"] = "failed"
    elif problem == "missing_stamp":
        calls[-1].pop("occurred_at")
    elif problem == "incomplete_group":
        hosted["model_calls"] -= 1
        calls.pop()
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert not runtime._queue_decision(tmp_path, calls=calls)[0]


def _closed_ranking_report():
    report, calls = _recovered_http_report()
    report["hosted_gpt_fallback"]["materials"][0].update(
        status="skipped", reason="ranking_rejected", lifecycle_state="blocked",
        lifecycle_reason="separate_publication_approval_required")
    return report, calls


@pytest.mark.parametrize("reason", ["selection_brief_missing", "selection_rubric_mismatch"])
def test_separate_selection_repair_leaves_one_mixed_pass_for_other_items(tmp_path, reason):
    report, (failed, success, reserve) = _recovered_http_report()
    report["processing_errors"][0]["excluded_from_queue"] = True
    full = [1, 2, 3, 4, 5, 6, 8, 9, 7, 10]
    report.update(remaining_eligible_count=2, remaining_audit_count=18, remaining_due_count=18,
                  processed_raw_item_ids=full[:8] + [10], first_attempts={"started": 8},
                  batch_preselection={"status": "ranked", "full_review_ids": full})
    hosted = report["hosted_gpt_fallback"]
    hosted.update(packet_sizes=[1], model_calls=2)
    row = hosted["materials"][0]
    row.update(call_offset=0, call_count=2, settled_for_queue=True, lifecycle_state="waiting",
               reason=reason, lifecycle_reason=reason)
    calls = [failed, success, reserve, dict(reserve, occurred_at="2026-12-13T09:21:15+00:00")]

    def schedule(data=report, log=calls, quota=None, extra=False):
        (tmp_path / "server-report.json").write_text(json.dumps(data))
        ready = {}
        decision = runtime._schedule_queue(
            ready, tmp_path, queue_only=extra, calls=log, quota=quota)
        assert "queue_series" not in ready
        return decision

    assert schedule() == (True, "recovered_audit_backlog")
    assert not schedule(quota={"reports": [{}]})[0]
    assert not schedule(dict(report, queue_only=True), extra=True)[0]
    for changes in (
        {"remaining_audit_count": 4}, {"remaining_due_count": 17},
        {"first_attempts": {"started": 0}}, {"processed_raw_item_ids": full},
        {"deferred_audit_ids": [7]}, {"lifecycle_fallback_ids": [7]},
        {"processing_errors": [dict(report["processing_errors"][0], excluded_from_queue=False)]},
        {"batch_preselection": {"status": "not_needed", "full_review_ids": full}},
        {"batch_preselection": {"status": "ranked", "full_review_ids": full[:-1]}},
    ):
        assert not schedule({**report, **changes})[0], changes
    for changes in ({"settled_for_queue": False}, {"raw_item_id": 11}, {"call_count": 1},
                    {"lifecycle_reason": "waiting_for_owner_approval"}, {"reason": "unknown"},
                    {"lifecycle_state": "blocked"}):
        assert not schedule(dict(report, hosted_gpt_fallback={
            **hosted, "materials": [{**row, **changes}]}))[0]
    for changes in ({"stop_reason": "call_budget"}, {"packet_sizes": [2]}, {"model_calls": 1}):
        assert not schedule(dict(report, hosted_gpt_fallback={**hosted, **changes}))[0]
    for log in (
        [failed, reserve, reserve], [failed, success, reserve, dict(reserve, task="claims")],
        [dict(failed, task="claims"), dict(success, task="claims"), reserve, reserve],
    ):
        assert not schedule(log=log)[0]


def test_recovered_primary_rank_keeps_audits_moving_with_no_fresh_backlog(tmp_path):
    report, calls = _closed_ranking_report()
    selected = [8, 9, 7, 10, 11, 12, 13, 14]
    report.update(remaining_eligible_count=0, remaining_audit_count=20, remaining_due_count=20,
                  processed_raw_item_ids=[8, 9, 10, 11, 12, 13, 14], fallback_required=True,
                  batch_preselection={"status": "not_needed", "full_review_ids": selected})
    hosted = report["hosted_gpt_fallback"]
    hosted["packet_sizes"] = [1]
    row = hosted["materials"][0]
    row.update(call_offset=0, call_count=1, settled_for_queue=True)
    audit = dict(calls[1], task="audit_rejection")
    failed, success, reserve = calls
    calls = [audit, audit, failed, *[success] * 4, audit, reserve]

    def schedule(data=report, log=calls, quota=None):
        (tmp_path / "server-report.json").write_text(json.dumps(data))
        ready = {}
        decision = runtime._schedule_queue(
            ready, tmp_path, queue_only=False, calls=log, quota=quota)
        assert "queue_series" not in ready
        return decision

    assert schedule() == (True, "recovered_audit_backlog")
    report["processing_errors"][0]["excluded_from_queue"] = True
    assert schedule() == (True, "recovered_audit_backlog")
    assert not schedule(quota={"reports": [{}]})[0]
    assert not schedule(log=[failed, audit, reserve])[0]
    assert not schedule(log=[failed, failed, success, reserve])[0]
    for changes in (
        {"remaining_audit_count": 4}, {"remaining_due_count": 1},
        {"processed_raw_item_ids": selected}, {"deferred_audit_ids": [7]},
        {"lifecycle_fallback_ids": [11]}, {"scope_limited": True},
        {"scheduled_audit_retry_ids": [8]}, {"extension_stop": "quota"},
        {"batch_preselection": {"status": "not_needed", "full_review_ids": selected[:-1]}},
        {"batch_preselection": {"status": "not_needed", "full_review_ids": selected + [7]}},
    ):
        assert not schedule({**report, **changes})[0], changes
    for changes in ({"settled_for_queue": False}, {"raw_item_id": 11}, {"call_count": 2},
                    {"lifecycle_state": "waiting"}):
        assert not schedule(dict(report, hosted_gpt_fallback={
            **hosted, "materials": [{**row, **changes}]}))[0]


@pytest.mark.parametrize("problem", [
    "other_reason", "waiting", "pending_preparation", "no_rank", "no_recovery",
    "repeated_failure", "other_card", "delivery", "no_decision", "different_task",
    "overlap", "multiple_candidates", "extra_call", "wrong_failure_task",
])
def test_closed_ranking_requires_matching_recovered_model_and_final_block(tmp_path, problem):
    report, calls = _closed_ranking_report()
    decision = report["hosted_gpt_fallback"]["materials"][0]
    if problem == "other_reason":
        decision["reason"] = "event_already_reviewed"
    elif problem == "waiting":
        decision["lifecycle_state"] = "waiting"
    elif problem == "pending_preparation":
        decision.update(status="human_review", reason="policy_requires_human_review",
                        lifecycle_state="waiting",
                        lifecycle_reason="waiting_for_owner_review_preparation")
    elif problem == "no_rank":
        calls[-1]["task"] = "verify"
    elif problem == "no_recovery":
        calls.pop(1)
    elif problem == "repeated_failure":
        calls.append(calls[0])
    elif problem == "other_card":
        decision["raw_item_id"] = 99
    elif problem == "delivery":
        decision["lifecycle_reason"] = "delivery_reconciliation_required"
    elif problem == "no_decision":
        decision.pop("reason")
    elif problem == "overlap":
        calls[-1]["occurred_at"] = calls[0]["occurred_at"]
    elif problem == "multiple_candidates":
        report["hosted_gpt_fallback"]["materials"].append({**decision, "raw_item_id": 20})
    elif problem == "extra_call":
        report["hosted_gpt_fallback"]["model_calls"] = 2
        calls.append(calls[-1])
    elif problem == "wrong_failure_task":
        calls[0]["task"] = calls[1]["task"] = "claims"
    else:
        calls[1]["task"] = "draft"
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert not runtime._queue_decision(tmp_path, calls=calls)[0]


@pytest.mark.parametrize("problem", [
    "other_task", "other_model", "overlap", "missing_time", "mismatched_stamp", "quota",
    "second_failure", "no_gemini_recovery", "unrelated_fallback", "missing_fallback",
    "unresolved", "duplicate", "incomplete_audit", "fallback_failure", "budget", "small_queue",
])
def test_http_recovery_requires_model_and_completed_reserve(tmp_path, problem):
    report, calls = _recovered_http_report()
    hosted = report["hosted_gpt_fallback"]
    fallback = hosted["materials"][0]
    if problem == "other_task":
        calls[1]["task"] = "draft"
    elif problem == "other_model":
        calls[1]["model"] = "other"
    elif problem == "overlap":
        calls[0]["duration_seconds"] = 5
    elif problem == "missing_time":
        calls[1].pop("occurred_at")
    elif problem == "mismatched_stamp":
        calls[0]["occurred_at"] = calls[1]["occurred_at"]
    elif problem == "quota":
        calls[0]["error_phase"] = "http_error_429"
    elif problem == "second_failure":
        calls.append(calls[0])
    elif problem == "no_gemini_recovery":
        calls.pop(1)
    elif problem == "unrelated_fallback":
        fallback["raw_item_id"] = 12
    elif problem == "missing_fallback":
        report.pop("hosted_gpt_fallback")
    elif problem == "unresolved":
        fallback.update(lifecycle_state="waiting", lifecycle_reason="technical_review_hold")
    elif problem == "duplicate":
        hosted["materials"].append(fallback)
    elif problem == "incomplete_audit":
        calls.pop()
    elif problem == "fallback_failure":
        hosted["materials"].append({"raw_item_id": 12, "status": "failed"})
    elif problem == "budget":
        hosted["status"] = "budget_or_provider_unavailable"
    else:
        report["remaining_eligible_count"] = 5
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert not runtime._queue_decision(tmp_path, calls=calls)[0]


@pytest.mark.parametrize(("scenario", "reason"), [
    (_isolated_worker_report, "isolated_fallback_error"),
    (_recovered_http_report, "recovered_gemini_5xx"),
    (_closed_ranking_report, "recovered_gemini_5xx"),
    (_closed_citations_report, "recovered_gemini_5xx"),
])
def test_auto_resumes_for_other_material_after_confirmed_recovery(
        context, tmp_path, monkeypatch, capsys, scenario, reason):
    store, _ = context
    report, calls = scenario()

    def child(command, env):
        path = Path(command[command.index("--output") + 1])
        path.mkdir()
        (path / "server-report.json").write_text(json.dumps(report))
        (path / "ai-calls.jsonl").write_text("\n".join(map(json.dumps, calls)))
        return 0

    monkeypatch.setattr(runtime, "run_child", child)
    assert execute(context, tmp_path / "full", monkeypatch, mode="auto") == 0
    assert store.state["queue_pass_pending"] is True
    assert reason in capsys.readouterr().out


@pytest.mark.parametrize("problem", [
    "quota", "timeout", "http_error", "unknown", "wrong_call", "no_recovery", "other_model",
    "other_provider", "second_failure", "multiple_materials", "fallback_other_item",
    "fallback_unknown", "fallback_lease_lost", "fallback_commit", "reversed", "truncated",
    "invalid_call", "no_progress", "already_extra",
])
def test_unconfirmed_isolation_never_schedules_extra_work(tmp_path, problem):
    report, calls = _isolated_worker_report()
    primary = report["processing_errors"][0]
    fallback = report["hosted_gpt_fallback"]["materials"][0]
    if problem == "quota":
        calls[0]["error_phase"] = "http_error_429"
    elif problem == "timeout":
        primary["error_type"] = "GeminiCallTimeout"
    elif problem == "http_error":
        calls[0]["error_phase"] = "http_error_5xx"
    elif problem == "unknown":
        primary.pop("scope")
    elif problem == "wrong_call":
        calls[0]["occurred_at"] = "different"
    elif problem == "no_recovery":
        calls.pop()
    elif problem == "other_model":
        calls[1]["model"] = "other"
    elif problem == "other_provider":
        calls[1]["provider"] = "openai"
    elif problem == "second_failure":
        calls.append(calls[0])
    elif problem == "multiple_materials":
        report["processing_errors"].append({**primary, "raw_item_id": 12})
    elif problem == "fallback_other_item":
        fallback["raw_item_id"] = 12
    elif problem == "fallback_unknown":
        fallback["error_type"] = "ValueError"
    elif problem == "fallback_lease_lost":
        fallback.pop("lifecycle_reason")
    elif problem == "fallback_commit":
        fallback["failure_step"] = "commit"
    elif problem == "reversed":
        calls.reverse()
    elif problem == "truncated":
        calls.extend([calls[1]] * 198)
    elif problem == "invalid_call":
        calls.append({})
    elif problem == "no_progress":
        report["processed_raw_item_ids"] = []
    else:
        report["queue_only"] = True
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert runtime._queue_decision(tmp_path, calls=calls)[0] is False


@pytest.mark.parametrize("available", [5, 6])
def test_single_closed_reserve_error_from_an_earlier_cycle(tmp_path, available):
    report, _ = _isolated_worker_report()
    report.update(processing_errors=[], remaining_eligible_count=available)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert runtime._queue_decision(tmp_path, calls=[])[0] is (available == 6)


def test_worker_error_is_bound_to_its_audited_http_phase(tmp_path, monkeypatch):
    from relocant_media.ai.gemini_process import GeminiWorkerError, IsolatedGeminiProvider
    from relocant_media.ops.material_errors import material_failure
    from relocant_media.ops.server_cycle import ServerAI

    output = tmp_path / "ai-calls.jsonl"
    provider = ServerAI(IsolatedGeminiProvider("test", model="test"), audit_path=output,
                        provider_name="gemini", model_id="test")
    for phase, kind, scope in [
        ("http_body_received", "StructuredOutputError", "gemini_response"),
        ("http_body_received", "ValueError", None),
        ("http_error_429", "StructuredOutputError", None),
        ("http_error_5xx", "GeminiHTTPRejected", "gemini_5xx"),
    ]:
        response = subprocess.CompletedProcess([], 1, json.dumps({"error_type": kind}),
                                               json.dumps({"phase": phase}))
        monkeypatch.setattr(subprocess, "run", Mock(return_value=response))
        with pytest.raises(GeminiWorkerError) as caught:
            provider.generate_json(task="verify", system_instruction="", prompt="PRIVATE",
                                   response_schema={})
        row = material_failure(caught.value)
        assert row.get("scope") == scope
        assert row["error_phase"] == phase
        if scope:
            call = json.loads(output.read_text().splitlines()[-1])
            assert row["call_started_at"] == call["occurred_at"]
            assert row["error_phase"] == call["error_phase"]
        assert "PRIVATE" not in output.read_text() + json.dumps(row)


@pytest.mark.parametrize("phase", ["http_error_429", "http_error_503", None])
def test_auto_queue_pass_is_bounded_and_does_not_move_full_collection(
        context, tmp_path, monkeypatch, phase, capsys):
    store, _ = context
    commands = []

    def child(command, env):
        commands.append((command[2].rsplit(".", 1)[-1], "--queue-only" in command))
        if "--output" in command:
            path = Path(command[command.index("--output") + 1])
            path.mkdir()
            (path / "server-report.json").write_text(json.dumps({
                "status": "PRIMARY_PARTIAL", "processing_errors": [_LOCAL_ERROR], "run_id": 213,
                "processed_raw_item_ids": [8, 9, 10, 11],
                "hosted_gpt_fallback": {"status": "processed",
                                        "materials": [{"status": "blocked"}]},
                "remaining_eligible_count": 10, "gpt_deferred_count": 0,
                "private_body": "DO_NOT_EXPORT",
            }))
            if phase:
                (path / "ai-calls.jsonl").write_text(json.dumps({
                    "status": "failed" if phase == "http_error_503" else None,
                    "error_phase": phase}))
        return 0

    monkeypatch.setattr(runtime, "run_child", child)
    assert execute(context, tmp_path / "full", monkeypatch, mode="auto") == 0
    assert store.state["queue_pass_pending"] is (phase is None)
    log = capsys.readouterr().out
    assert ("isolated_format_error" in log) is (phase is None)
    assert "DO_NOT_EXPORT" not in log
    assert store.state["last_cycle"]["run_id"] == 213
    assert "DO_NOT_EXPORT" not in json.dumps(store.state)
    full = (datetime.now(UTC) - timedelta(minutes=12)).isoformat()
    store.state["last_editorial_at"] = full
    for step in ("intake", "queue", "again"):
        assert execute(context, tmp_path / step, monkeypatch, mode="auto") == 0
        assert store.state["last_editorial_at"] == full
    assert commands == [("server_runtime", False), ("intake_batch", False),
                        ("intake_batch", False) if phase else ("server_runtime", True),
                        ("intake_batch", False)]
    assert store.state["queue_pass_pending"] is False


def _busy_report(count=30):
    return {"status": "PRIMARY_PARTIAL", "processing_errors": [], "run_id": 213,
            "processed_raw_item_ids": [1, 2, 3, 4, 5], "first_attempts": {"started": 3},
            "remaining_eligible_count": count, "gpt_deferred_count": 0}


def _small_quota_group():
    # №24943. Два отказа проверены, один новый материал разобран. Формат
    # фактов и 429 на черновике, после них четыре решения GPT и три пропуска.
    report = _busy_report(4)
    batch = dict(status="ranked", full_review_ids=list(range(1, 11)),
                 selected_ids=[4, 5, 6, 7, 8], protected_ids=[3], media_extension_ids=[9, 10],
                 submitted_count=11, deferred_ids=[11, 12, 13, 14])
    errors = [dict(raw_item_id=4, error_type="StructuredOutputError", scope="material_format"),
              dict(raw_item_id=5, error_type="GeminiWorkerError", error_phase="http_error_429")]
    calls = [dict(provider="gemini", status="completed", task=task)
             for task in ("batch_preselect", "audit_rejection", "audit_rejection", "rank", "rank",
                          "claims", "verify", "draft", "independent_facts", "independent_facts",
                          "rank", "rank", "claims", "verify", "draft")]
    calls[-1].update(status="failed", error_phase="http_error_429")
    rows = []
    hosted = dict(status="budget_or_provider_unavailable", packet_sizes=[5, 2], model_calls=19,
                  stop_reason="call_budget", not_started_count=3,
                  omitted={str(i): "reserve_stopped" for i in (7, 8, 9)}, materials=rows)
    base = ["rank", "claims", "verify", "draft"]
    reviews = ["independent_facts", "independent_utility"]
    repair = ["repair_draft", *reviews]
    offset = 0
    for key, status, reason, state, why, tasks in (
        (4, "human_review", "package_requires_review", "waiting", "package_requires_review",
         base + repair * 2),
        (5, "ready", "package_independently_reviewed", "ready", "reviewed_ready", base + reviews),
        (6, "skipped", "ranking_rejected", "blocked", "fallback_editorial_rejection", ["rank"]),
        (10, "human_review", "selection_brief_missing", "blocked",
         "separate_publication_approval_required", ["rank", "rank"]),
    ):
        rows.append(dict(raw_item_id=key, status=status, reason=reason, lifecycle_state=state,
                         lifecycle_reason=why, call_count=len(tasks), call_offset=offset,
                         settled_for_queue=state != "ready"))
        offset += len(tasks)
        calls.extend(dict(provider="openai", status="completed", task=task) for task in tasks)
    report.update(batch_preselection=batch, processing_errors=errors,
                  processed_raw_item_ids=[1, 2, 3], extension_stop="quota",
                  quota_fallback_count=5, quota_deferred_count=5,
                  quota_fallback_ids=[6, 10, 8, 7, 9], hosted_gpt_fallback=hosted)
    return report, calls, {"reports": [{"retry_seconds": 56.0}]}


def test_probe_only_new_media_after_short_quota_and_call_limit(tmp_path):
    report, calls, quota = _small_quota_group()
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    now = datetime.now(UTC)
    ready = {"last_editorial_at": now.isoformat(), "finished_at": now.isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=quota) == (True, "primary_probe_after_decisions")
    series = ready["queue_series"]
    assert series == dict(kind="primary_probe", full=now.isoformat(), last=now.isoformat(),
                          done=0, isolated=False)
    intake = now + timedelta(minutes=5)
    due = runtime.queue_cadence.series_due
    assert not due(series, now, intake, now + timedelta(minutes=9))
    assert due(series, now, intake, now + timedelta(minutes=10))
    assert not due(series, now, intake, now + timedelta(minutes=22))
    assert not due({**series, "done": 1}, now, intake, now + timedelta(minutes=15))
    assert not runtime.queue_cadence.reserve_target(report, calls)


def test_probe_refuses_uncertain_quota_or_budget_or_unfinished_material():
    report, calls, quota = _small_quota_group()
    gate = runtime.queue_cadence.recheck_gate
    batch = report["batch_preselection"]
    hosted = report["hosted_gpt_fallback"]
    rows = hosted["materials"]
    for bad in (None, {}, {"reports": []}, {"reports": [{"retry_seconds": 601}]},
                {"reports": [{"retry_seconds": 1, "limits": [{"period": "day"}]}]}):
        assert gate(report, calls, bad) == "small_queue"
    for obj, key, value in (
        (report, "queue_only", True), (report, "remaining_eligible_count", 3),
        (report, "quota_fallback_ids", [6, 7, 8, 9, 9]), (report, "deferred_audit_ids", [2]),
        (batch, "deferred_ids", [10, 11, 12, 13]), (report, "processed_raw_item_ids", [1, 2, 4]),
        (hosted, "omitted", {"7": "reserve_stopped"}), (hosted, "not_started_count", 2),
        (hosted, "packet_sizes", [5, 1]), (hosted, "stop_reason", "time_budget"),
        (rows[0], "settled_for_queue", False), (rows[1], "lifecycle_reason", "processing_error"),
        (rows[1], "call_offset", 9), (rows[-1], "raw_item_id", 5),
        (calls[14], "task", "repair_draft"), (calls[14], "error_phase", "http_error_5xx"),
        (calls[-1], "status", "failed"), (calls[7], "status", "failed"),
        (report["processing_errors"][0], "scope", "other"),
    ):
        old = obj.get(key)
        obj[key] = value
        assert gate(report, calls, quota) != "quota_tail_settled", key
        obj[key] = old


def test_short_quota_only_accepts_accounted_unclaimed_positions():
    report, calls, quota = _small_quota_group()
    report["processing_errors"] = report["processing_errors"][1:]
    report["quota_fallback_ids"].append(4)
    report["quota_fallback_count"] = report["quota_deferred_count"] = 6
    assert runtime.queue_cadence.recheck_gate(report, calls, quota) == "quota_tail_settled"
    report["hosted_gpt_fallback"]["omitted"]["8"] = "candidate_invalid"
    assert runtime.queue_cadence.recheck_gate(report, calls, quota) == "small_queue"


def test_fresh_probe_after_format_and_short_quota_with_skipped_candidate(tmp_path):
    # №24745. Одна не взятая в резерв тема не отменяет проверку следующих двадцати.
    report = _busy_report(20)
    batch = dict(status="ranked", full_review_ids=list(range(1, 11)), selected_ids=[5, 6, 7, 8],
                 protected_ids=[1, 2], media_extension_ids=[9, 10],
                 submitted_count=26, deferred_ids=list(range(11, 31)))
    failed = [dict(raw_item_id=1, error_type="StructuredOutputError", scope="material_format"),
              dict(raw_item_id=5, error_type="GeminiWorkerError", error_phase="http_error_429")]
    calls = [dict(provider="gemini", status="completed", task=task)
             for task in ("batch_preselect", "rank", "claims", "claims", "verify", "draft",
                          "independent_facts", "independent_facts", "independent_facts", "rank",
                          "audit_rejection", "rank", "rank", "audit_rejection", "rank", "rank")]
    calls[-1].update(status="failed", error_phase="http_error_429")
    rows = []
    hosted = dict(status="processed", packet_sizes=[5, 1], model_calls=19,
                  omitted={"10": "candidate_invalid"}, materials=rows)
    offset = 0
    for key, reason, tasks in (
        (1, "policy_requires_human_review",
         ["rank", "claims", "claims", "verify", "draft", "draft"]),
        (5, "package_requires_review", ["rank", "claims", "verify", "draft", "independent_facts",
                                        "independent_utility", "repair_draft"]),
        (6, "selection_brief_missing", ["rank", "rank"]), (9, "ranking_rejected", ["rank"]),
        (8, "ranking_rejected", ["rank"]), (7, "selection_ungrounded_evidence", ["rank", "rank"]),
    ):
        waiting = key in (5, 7)
        state_reason = reason if waiting else "separate_publication_approval_required"
        rows.append(dict(raw_item_id=key, reason=reason, call_offset=offset, call_count=len(tasks),
                         status="skipped" if reason == "ranking_rejected" else "human_review",
                         settled_for_queue=True, lifecycle_reason=state_reason,
                         lifecycle_state="waiting" if waiting else "blocked"))
        calls.extend(dict(provider="openai", status="completed", task=t) for t in tasks)
        offset += len(tasks)
    report.update(batch_preselection=batch, processed_raw_item_ids=[2, 3, 4],
                  processing_errors=failed, extension_stop="quota", quota_deferred_count=5,
                  quota_fallback_count=5, quota_fallback_ids=[6, 9, 10, 8, 7],
                  hosted_gpt_fallback=hosted)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    now = datetime.now(UTC).isoformat()
    ready = {"last_editorial_at": now, "finished_at": now}
    quota = {"reports": [{"retry_seconds": 57.0}]}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=quota) == (True, "primary_probe_after_decisions")
    assert ready["queue_series"] == dict(kind="primary_probe", full=now, last=now,
                                          done=0, isolated=False)
    gate = runtime.queue_cadence.recheck_gate
    assert not runtime.queue_cadence.reserve_target(report, calls)
    for bad in [None, {}, {"reports": []}, {"reports": [{"retry_seconds": 601}]},
                {"reports": [{"retry_seconds": True}]},
                {"reports": [{"retry_seconds": 57, "limits": [{"period": "day"}]}]}]:
        assert gate(report, calls, bad) != "format_then_quota_settled"
    for obj, key, value in (
        (report, "quota_fallback_ids", [6, 9, 10, 8, 8]), (report, "deferred_audit_ids", [2]),
        (batch, "deferred_ids", list(range(10, 30))), (report, "processed_raw_item_ids", [2, 3]),
        (hosted, "omitted", {"10": "validation_or_claim"}), (hosted, "omitted", {}),
        (hosted, "stop_reason", "time_budget"), (hosted, "model_calls", 18),
        (rows[1], "settled_for_queue", False), (rows[2], "call_offset", 8),
        (rows[-1], "lifecycle_reason", "unconfirmed"), (rows[-1], "raw_item_id", 5),
        (calls[15], "task", "audit_rejection"), (calls[-1], "status", "failed"),
        (calls[7], "status", "failed"), (failed[0], "scope", "other"),
    ):
        original = obj.get(key)
        obj[key] = value
        assert gate(report, calls, quota) != "format_then_quota_settled", key
        obj[key] = original


def test_probe_after_only_rejection_audit_failed(tmp_path):
    # №24717. После 5xx перепроверки Gemini успешно оценил восемь новых тем.
    report = _busy_report(43)
    full = list(range(1, 11))
    batch = dict(status="ranked", full_review_ids=full, selected_ids=full[3:8],
                 protected_ids=[3], media_extension_ids=full[8:],
                 submitted_count=29, deferred_ids=list(range(11, 33)))
    rejected = dict(raw_item_id=1, call_offset=0, call_count=2, settled_for_queue=True,
                    status="skipped", reason="ranking_rejected", lifecycle_state="blocked",
                    lifecycle_reason="fallback_editorial_rejection")
    held = dict(raw_item_id=2, call_offset=2, call_count=2, settled_for_queue=True,
                status="human_review", reason="selection_ungrounded_evidence",
                lifecycle_state="blocked", lifecycle_reason="attempt_budget_exhausted")
    hosted = dict(status="processed", packet_sizes=[2], model_calls=4, materials=[rejected, held])
    report.update(batch_preselection=batch, processed_raw_item_ids=full,
                  first_attempts={"started": 8}, deferred_audit_ids=[2],
                  lifecycle_fallback_ids=[1, 2], hosted_gpt_fallback=hosted)
    calls = [dict(provider="gemini", status="completed", task=task)
             for task in ["batch_preselect", "audit_rejection", "audit_rejection"]
             + ["rank"] * 5 + ["claims", "verify", "draft"] + ["rank"] * 3]
    calls[2].update(status="failed", error_phase="http_error_5xx")
    calls.extend(dict(provider="openai", status="completed", task="rank") for _ in range(4))
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    now = datetime.now(UTC).isoformat()
    ready = {"last_editorial_at": now, "finished_at": now}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "primary_probe_after_decisions")
    assert ready["queue_series"] == dict(kind="primary_probe", full=now, last=now,
                                          done=0, isolated=False)
    gate = runtime.queue_cadence.recheck_gate
    assert not runtime.queue_cadence.can_recheck(report, calls, None)
    assert gate(report, calls, {"reports": []}) != "audit_settled"
    assert gate(report, calls[:-1], None) != "audit_settled"
    assert gate(report, calls[:2] + calls[3:14] + [calls[2]] + calls[14:], None) != "audit_settled"
    for obj, key, value in (
        (calls[2], "error_phase", "http_error_429"), (calls[2], "task", "rank"),
        (calls[4], "status", "failed"), (calls[5], "task", "verify"),
        (calls[13], "provider", "other"), (calls[-1], "task", "claims"),
        (report, "deferred_audit_ids", [3]), (report, "lifecycle_fallback_ids", [2, 2]),
        (report, "processed_raw_item_ids", full[:-1]), (report, "first_attempts", {"started": 1}),
        (report, "extension_stop", "errors"), (report, "quota_deferred_count", 1),
        (batch, "selected_ids", [1, 5, 6, 7, 8]), (batch, "submitted_count", 28),
        (held, "call_offset", 1), (held, "lifecycle_state", "waiting"),
        (held, "reason", "unknown"), (rejected, "settled_for_queue", False),
        (hosted, "packet_sizes", [1]), (hosted, "omitted", {"3": "deadline"}),
    ):
        previous = obj.get(key)
        obj[key] = value
        assert gate(report, calls, None) not in ("eligible", "audit_settled"), key
        obj[key] = previous


def test_recheck_other_topics_after_format_error_transferred_to_owner(tmp_path):
    # №23197. Два отказа 5xx и ошибка формата при независимой проверке фактов.
    report = _busy_report(53)
    errors = [{"raw_item_id": i, "error_type": "GeminiWorkerError", "scope": "gemini_5xx",
               "error_phase": "http_error_5xx"} for i in (1, 3)]
    errors.insert(1, {"raw_item_id": 2, "error_type": "StructuredOutputError",
                      "scope": "material_format"})
    rows = [{"raw_item_id": i, "status": "human_review", "reason": "policy_requires_human_review",
             "lifecycle_state": "waiting",
             "lifecycle_reason": "waiting_for_owner_review_preparation",
             "call_offset": pos * 4, "call_count": 4} for pos, i in enumerate((2, 1, 3))]
    rows[2].update(lifecycle_state="blocked",
                   lifecycle_reason="separate_publication_approval_required")
    rows.append({"raw_item_id": 4, "status": "skipped", "reason": "ranking_rejected",
                 "lifecycle_state": "blocked", "lifecycle_reason": "fallback_editorial_rejection",
                 "call_offset": 12, "call_count": 1})
    hosted = {"status": "processed", "packet_sizes": [4], "model_calls": 13, "materials": rows}
    report.update(batch_preselection={"status": "ranked", "submitted_count": 29},
                  processed_raw_item_ids=list(range(4, 11)), first_attempts={"started": 8},
                  hosted_gpt_fallback=hosted, processing_errors=errors)
    calls = [{"provider": "gemini", "task": task, "status": "completed"}
             for task in ("batch_preselect", "rank", "independent_facts", "claims", "rank")]
    for pos in (1, 3):
        calls[pos].update(status="failed", error_phase="http_error_5xx")
    calls.extend({"provider": "openai", "status": "completed", "task": task}
                 for task in ["rank", "claims", "verify", "draft"] * 3 + ["rank"])
    gate = runtime.queue_cadence.can_recheck
    assert gate(report, calls, None)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert ready["queue_series"]["kind"] == "recheck"
    assert not gate(report, calls, {"reports": []})
    assert not gate(report, calls[:-1], None)
    for change in ({"omitted": {"5": "reserve_stopped"}}, {"packet_sizes": [3]},
                   {"stop_reason": "time_budget"}, {"not_started_count": 1}):
        assert not gate({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls, None)
    for change in ({"raw_item_id": 12}, {"call_offset": 1}, {"reason": "selection_brief_missing"},
                   {"lifecycle_reason": "processing_error"}, {"lifecycle_state": "blocked"}):
        altered = {**hosted, "materials": [{**rows[0], **change}, *rows[1:]]}
        assert not gate({**report, "hosted_gpt_fallback": altered}, calls, None)
    other = {**rows[-1], "lifecycle_state": "waiting", "lifecycle_reason": "processing_error"}
    altered = {**hosted, "materials": [*rows[:-1], other]}
    assert not gate({**report, "hosted_gpt_fallback": altered}, calls, None)
    for pos in range(5, 9):
        altered_calls = calls.copy()
        altered_calls[pos] = {**calls[pos], "task": "repair_draft"}
        assert not gate(report, altered_calls, None)


def _queue_worker(monkeypatch, report, calls):
    commands = []

    def child(command, env):
        commands.append(command)
        if "--output" in command:
            path = Path(command[command.index("--output") + 1])
            path.mkdir()
            body = {**report, "queue_only": "--queue-only" in command}
            (path / "server-report.json").write_text(json.dumps(body))
            (path / "ai-calls.jsonl").write_text("\n".join(map(json.dumps, calls)))
        return 0

    monkeypatch.setattr(runtime, "run_child", child)
    return commands


@pytest.mark.parametrize(("remaining", "excluded", "started", "series"), [
    (97, True, 5, True), (11, False, 1, True), (10, True, 1, True),
    (10, False, 5, False), (9, True, 5, False), (97, True, 0, False),
])
def test_full_pass_with_proven_recovery_can_start_but_not_extend_a_series(
        tmp_path, remaining, excluded, started, series):
    report, calls = _recovered_http_report()
    report.update(remaining_eligible_count=remaining, first_attempts={"started": started})
    report["processing_errors"][0]["excluded_from_queue"] = excluded
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    full = datetime.now(UTC)
    ready = {"last_editorial_at": full.isoformat()}
    pending, reason = runtime._schedule_queue(ready, tmp_path, queue_only=False,
                                              calls=calls, quota=None)
    assert pending
    assert reason == ("queue_pressure_after_recovery" if series else "recovered_gemini_5xx")
    assert ("queue_series" in ready) is series
    if series:
        assert ready["queue_series"]["kind"] == "backlog"
        ready.update(queue_pass_pending=True,
                     last_intake_ok_at=(full + timedelta(minutes=2)).isoformat())
        assert runtime.queue_pass_due(ready, full + timedelta(minutes=4))
        report["queue_only"] = True
        (tmp_path / "server-report.json").write_text(json.dumps(report))
        assert not runtime._schedule_queue(ready, tmp_path, queue_only=True,
                                           calls=calls, quota=None)[0]
        assert "queue_series" not in ready


@pytest.mark.parametrize("flag", ["scope_limited", "submissions_only"])
def test_recovery_in_scoped_report_never_starts_a_series(tmp_path, flag):
    report, calls = _recovered_http_report()
    report.update(first_attempts={"started": 2})
    report[flag] = True
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls, quota=None)
    assert "queue_series" not in ready


def test_large_queue_alternates_with_intake_and_preserves_full_clock(
        context, tmp_path, monkeypatch):
    store, _ = context
    clock = [datetime.now(UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(runtime, "datetime", Clock)
    commands = _queue_worker(monkeypatch, _busy_report(), [
        {"provider": "gemini", "status": "completed", "task": "rank"}])
    start = clock[0]
    for minute, mode in [(0, "full"), (4, "intake"), (5, "fresh"), (9, "intake"),
                         (11, "mixed"), (15, "intake"), (18, "fresh"), (19, "intake"),
                         (22, "intake"), (30, "full")]:
        clock[0] = start + timedelta(minutes=minute)
        assert execute(context, tmp_path / str(minute), monkeypatch, mode="auto") == 0
        cmd = commands[-1]
        assert ("--queue-only" in cmd) == (mode in ("fresh", "mixed"))
        assert ("--queue-first" in cmd) == (mode == "fresh")
        assert cmd[2].endswith("intake_batch") == (mode == "intake")
        assert store.state["last_editorial_at"] == (clock[0] if minute == 30 else start).isoformat()
        if minute == 18:
            assert not store.state["queue_pass_pending"]


@pytest.mark.parametrize("isolated", [False, True])
def test_one_mixed_pass_after_productive_recheck(tmp_path, isolated):
    # №22559. Десять начатых попыток, одна ошибка формата закрыта резервом.
    full = datetime.now(UTC)
    finish = full + timedelta(minutes=13)
    report = _busy_report(14)
    report.update(queue_only=True, queue_first=True, scope_limited=True,
                  processed_raw_item_ids=list(range(1, 11)), first_attempts={"started": 10},
                  batch_preselection={"status": "ranked", "submitted_count": 10})
    calls = [{"provider": "gemini", "status": "completed", "task": task}
             for task in ["batch_preselect", *(["rank"] * 10)]]
    if isolated:
        report["processed_raw_item_ids"].pop()
        report["processing_errors"] = [{"raw_item_id": 10, "scope": "material_format",
                                        "error_type": "StructuredOutputError"}]
        report["hosted_gpt_fallback"] = {
            "status": "processed", "model_calls": 1, "materials": [{
                "raw_item_id": 10, "status": "skipped", "reason": "ranking_rejected",
                "lifecycle_state": "blocked", "call_offset": 0, "call_count": 1,
                "lifecycle_reason": "separate_publication_approval_required"}]}
        calls.append({"provider": "openai", "task": "rank", "status": "completed"})

    def schedule(state, body, trace, quota=None):
        (tmp_path / "server-report.json").write_text(json.dumps(body))
        return runtime._schedule_queue(state, tmp_path, queue_only=True, calls=trace, quota=quota)

    def state():
        return {"last_editorial_at": full.isoformat(), "finished_at": finish.isoformat(),
                "queue_series": {"kind": "recheck", "done": 0, "full": full.isoformat()}}

    ready = state()
    assert schedule(ready, report, calls) == (True, "queue_after_recovery")
    series = ready["queue_series"]
    assert series["kind"] == "after_recheck" and series["done"] == 1
    due = runtime.queue_cadence.series_due
    assert not due(series, full, finish, finish + timedelta(minutes=5))
    intake = finish + timedelta(minutes=2)
    assert not due(series, full, intake, finish + timedelta(minutes=3))
    assert due(series, full, intake, finish + timedelta(minutes=4))
    assert not due(series, full, intake, full + timedelta(minutes=22))
    assert schedule(ready, report, calls) == (False, "queue_pass_complete")
    late = {**state(), "finished_at": (full + timedelta(minutes=18)).isoformat()}
    assert schedule(late, report, calls) == (False, "queue_window_closed")
    assert not schedule(state(), report, calls, {"retry_seconds": 55})[0]
    assert not schedule(state(), report, [*calls, calls[0]])[0]
    assert not schedule(state(), report, [*calls, {"status": "failed"}])[0]
    for change in ({"first_attempts": {"started": 7}}, {"remaining_eligible_count": 9},
                   {"queue_first": False}, {"extension_stop": "time"},
                   {"processed_raw_item_ids": [1] * 10}, {"remaining_gpt_event_count": 14}):
        assert not schedule(state(), {**report, **change}, calls)[0]
    if isolated:
        report["hosted_gpt_fallback"]["materials"][0]["raw_item_id"] = 11
        assert not schedule(state(), report, calls)[0]


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("available", [0, 4, 8])
def test_mixed_pass_for_audits_after_small_recheck(tmp_path, failed, available):
    # №24937. После 5xx на первой теме завершены семь оценок и один отказ GPT.
    report, calls = _recovered_http_report()
    report.update(queue_only=True, queue_first=True, scope_limited=True,
                  processed_raw_item_ids=list(range(8 if failed else 7, 15)),
                  first_attempts={"started": 8}, remaining_eligible_count=available,
                  remaining_media_30m_count=0, remaining_due_count=14, remaining_audit_count=14,
                  batch_preselection={"status": "ranked", "full_review_ids": list(range(7, 15))})
    error, good, reserve = calls
    calls = [dict(provider="gemini", task="batch_preselect", status="completed"),
             error if failed else good, *([good] * 7)]
    if failed:
        report["processing_errors"][0]["excluded_from_queue"] = True
        report["hosted_gpt_fallback"].update(packet_sizes=[1])
        report["hosted_gpt_fallback"]["materials"][0].update(
            status="skipped", reason="ranking_rejected", settled_for_queue=True,
            call_count=1, call_offset=0)
        calls.append(reserve)
    else:
        report.update(processing_errors=[], hosted_gpt_fallback={"status": "no_pending_candidates"})
    full = datetime.now(UTC)
    finish = full + timedelta(minutes=14)
    state = {"last_editorial_at": full.isoformat(), "finished_at": finish.isoformat(),
             "queue_series": {"kind": "recheck", "done": 0, "full": full.isoformat()}}

    def schedule(ready, trace=calls, quota=None, **change):
        (tmp_path / "server-report.json").write_text(json.dumps({**report, **change}))
        return runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=trace, quota=quota)

    ready = dict(state)
    assert schedule(ready) == (True, "queue_after_recovery")
    assert ready["queue_series"]["kind"] == "after_recheck"
    assert not schedule(ready)[0]
    assert not schedule(dict(state), quota={"retry_seconds": 20})[0]
    assert not schedule(dict(state), trace=calls[:1])[0]
    # Девяти проверок недостаточно без новых тем или при сбое с резервом.
    assert schedule(dict(state), remaining_audit_count=9)[0] == (not failed and available > 0)
    for delta in ({"remaining_audit_count": 4}, {"remaining_due_count": 13},
                  {"remaining_audit_count": True}, {"remaining_media_30m_count": 1},
                  {"remaining_media_30m_count": None}, {"quota_deferred_count": 1},
                  {"extension_stop": "time"}, {"scheduled_audit_retry_ids": [1]},
                  {"batch_preselection": {"status": "ranked", "full_review_ids": [7]*8}},
                  {"first_attempts": {"started": 7}}, {"scope_limited": False}):
        assert not schedule(dict(state), **delta)[0]
    if failed:
        for key in ("settled_for_queue", "call_offset", "call_count"):
            hosted = copy.deepcopy(report["hosted_gpt_fallback"])
            del hosted["materials"][0][key]
            assert not schedule(dict(state), hosted_gpt_fallback=hosted)[0]
        assert not schedule(dict(state), trace=[calls[0], error, reserve])[0]


def test_clean_recheck_combines_disjoint_fresh_and_pending_audits(tmp_path):
    # №24978. Сравнены десять тем, запущены восемь, осталось 2 + 9.
    report, _ = _recovered_http_report()
    ids = list(range(1, 9))
    report.update(queue_only=True, queue_first=True, scope_limited=True,
                  processed_raw_item_ids=ids, processing_errors=[], fallback_required=False,
                  first_attempts={"started": 8}, remaining_eligible_count=2,
                  remaining_media_30m_count=0, remaining_due_count=9, remaining_audit_count=9,
                  hosted_gpt_fallback={"status": "no_pending_candidates", "model_calls": 0},
                  batch_preselection={"status": "ranked", "submitted_count": 10,
                                      "full_review_ids": ids})
    calls = [dict(provider="gemini", task=t, status="completed")
             for t in ["batch_preselect", *(["rank"] * 8)]]
    full = datetime.now(UTC)
    finish = full + timedelta(minutes=16)

    def schedule(*, trace=calls, end=finish, **changes):
        state = {"last_editorial_at": full.isoformat(), "finished_at": end.isoformat(),
                 "queue_series": {"kind": "recheck", "done": 0, "full": full.isoformat()}}
        (tmp_path / "server-report.json").write_text(json.dumps({**report, **changes}))
        result = runtime._schedule_queue(state, tmp_path, queue_only=True, calls=trace, quota=None)
        if result[0]:
            assert state["queue_series"]["kind"] == "after_recheck"
            assert not runtime._schedule_queue(
                state, tmp_path, queue_only=True, calls=trace, quota=None)[0]
        return result

    assert schedule() == (True, "queue_after_recovery")
    assert schedule(remaining_audit_count=8)[0]
    assert schedule(remaining_eligible_count=5, remaining_audit_count=5)[0]
    assert schedule(end=full + timedelta(minutes=18)) == (False, "queue_window_closed")
    for delta in ({"remaining_audit_count": 7}, {"remaining_due_count": 8},
                  {"remaining_eligible_count": 0}, {"remaining_eligible_count": True},
                  {"remaining_audit_count": 4, "remaining_eligible_count": 8},
                  {"remaining_media_30m_count": 1}, {"gpt_deferred_count": 1},
                  {"fallback_required": True}, {"hosted_gpt_fallback": {"status": "processed"}},
                  {"trace": calls[:-1]}, {"trace": [*calls, dict(calls[-1], provider="openai")]},
                  {"trace": [*calls[:-1], dict(calls[-1], quota={"retry_seconds": 60})]}):
        assert not schedule(**delta)[0]


def test_first_fresh_pass_can_finish_with_one_mixed_audit_pass(tmp_path):
    # №25035. Все десять новых тем получили попытку. Осталась одна и 16 проверок.
    ids = list(range(1, 11))
    report = dict(status="PRIMARY_PARTIAL", queue_only=True, queue_first=True, scope_limited=True,
                  processed_raw_item_ids=ids, processing_errors=[], fallback_required=False,
                  first_attempts={"started": 10}, remaining_eligible_count=1,
                  remaining_media_30m_count=0, remaining_due_count=16, remaining_audit_count=16,
                  gpt_deferred_count=0, remaining_gpt_event_count=0,
                  hosted_gpt_fallback={"status": "no_pending_candidates", "model_calls": 0},
                  batch_preselection={"status": "ranked", "submitted_count": 10,
                                      "full_review_ids": ids})
    calls = [dict(provider="gemini", task=t, status="completed")
             for t in ["batch_preselect", *(["rank"] * 10)]]
    full = datetime.now(UTC)
    finish = full + timedelta(minutes=9)
    series = dict(kind="backlog", done=0, full=full.isoformat(), last=full.isoformat())

    def schedule(*, trace=calls, end=finish, previous=series, quota=None, **changes):
        ready = dict(last_editorial_at=full.isoformat(), finished_at=end.isoformat(),
                     queue_series=previous)
        (tmp_path / "server-report.json").write_text(json.dumps({**report, **changes}))
        result = runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=trace, quota=quota)
        if result[0]:
            follow = ready["queue_series"]
            assert follow == dict(kind="after_recheck", full=full.isoformat(),
                                  last=end.isoformat(), done=1)
            due = end + timedelta(minutes=5)
            assert not runtime.queue_cadence.series_due(follow, full, end, due)
            assert runtime.queue_cadence.series_due(follow, full, end + timedelta(minutes=2), due)
            assert not runtime._schedule_queue(
                ready, tmp_path, queue_only=True, calls=trace, quota=None)[0]
        return result

    assert schedule() == (True, "rejection_audit_backlog")
    assert schedule(remaining_eligible_count=0, remaining_audit_count=10)[0]
    assert schedule(remaining_audit_count=9)[0]
    assert schedule(end=full + timedelta(minutes=18)) == (False, "queue_window_closed")
    for delta in ({"remaining_audit_count": 8}, {"remaining_due_count": 15},
                  {"remaining_media_30m_count": 1}, {"quota": {"retry_seconds": 60}},
                  {"first_attempts": {"started": 9}}, {"fallback_required": True},
                  {"processed_raw_item_ids": ids[::-1]}, {"processing_errors": [{}]},
                  {"queue_first": False}, {"scope_limited": False}, {"extension_stop": "time"},
                  {"hosted_gpt_fallback": {"status": "processed"}},
                  {"trace": calls[:-1]}, {"trace": [*calls, dict(calls[-1], status="failed")]},
                  {"previous": dict(series, isolated=True)}, {"previous": dict(series, done=1)},
                  {"previous": dict(series, last=finish.isoformat())}):
        assert not schedule(**delta)[0], delta


@pytest.mark.parametrize("reserve", [False, True])
@pytest.mark.parametrize("size", [5, 6, 9])
def test_small_media_probe_after_comparison_outage(tmp_path, reserve, size):
    # №24979. Два аудита, шесть первых попыток и ещё шесть вне разбора.
    report, (error, good, gpt) = _recovered_http_report()
    batch = {"status": "fallback", "error_stage": "provider", "error_type": "GeminiWorkerError",
             "error_phase": "http_error_5xx", "full_review_ids": list(range(5, 13)),
             "selected_ids": list(range(7, 13)), "submitted_count": 6 + size,
             "deferred_ids": list(range(13, 13 + size))}
    report.update(batch_preselection=batch, processed_raw_item_ids=batch["full_review_ids"],
                  remaining_eligible_count=size, remaining_due_count=8, remaining_audit_count=8,
                  first_attempts={"started": 6})
    calls = [dict(error, task="batch_preselect", occurred_at="2026-12-13T09:20:55+00:00"),
             *([dict(good, task="audit_rejection")] * 2)]
    if reserve:
        report["processed_raw_item_ids"] = [5, 6, 8, 9, 10, 11, 12]
        report["processing_errors"][0]["excluded_from_queue"] = True
        stages = ["rank", "rank", "claims", "verify", "draft", "repair_draft",
                  "independent_facts", "independent_utility", "repair_draft",
                  "independent_facts", "independent_utility"]
        hosted = report["hosted_gpt_fallback"]
        hosted.update(packet_sizes=[1], model_calls=len(stages))
        hosted["materials"][0].update(reason="draft_requires_russian_translation",
                                      lifecycle_reason="draft_coverage_incomplete",
                                      settled_for_queue=True, call_offset=0, call_count=len(stages))
        calls.extend([error, *([good] * 6), *(dict(gpt, task=t) for t in stages)])
    else:
        report.update(processing_errors=[], hosted_gpt_fallback={"status": "no_pending_candidates"})
        calls.extend([good] * 6)
    full = datetime.now(UTC).isoformat()
    state = {"last_editorial_at": full, "finished_at": full}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert runtime._schedule_queue(state, tmp_path, queue_only=False, calls=calls, quota=None) == (
        True, "primary_probe_after_decisions")
    assert state["queue_series"]["kind"] == "primary_probe"
    assert runtime.queue_cadence.previous_reserve_calls(state) is None
    assert not runtime._schedule_queue(state, tmp_path, queue_only=True, calls=calls, quota=None)[0]

    def rejected(trace=calls, **change):
        gate = runtime.queue_cadence.recheck_gate({**report, **change}, trace, None)
        assert gate == "small_queue"

    assert runtime.queue_cadence.recheck_gate(report, calls, {"retry_seconds": 60}) == "small_queue"
    for delta in ({"remaining_eligible_count": 4}, {"remaining_eligible_count": size - 1},
                  {"extension_stop": "time"}, {"quota_fallback_ids": [13]},
                  {"deferred_audit_ids": [5]}, {"gpt_deferred_count": 1},
                  {"processed_raw_item_ids": report["processed_raw_item_ids"][:-1]},
                  {"batch_preselection": dict(batch, submitted_count=42)},
                  {"batch_preselection": dict(batch, deferred_ids=[7, *range(14, 13 + size)])}):
        rejected(**delta)
    rejected(calls[1:])
    rejected(calls[:3] + calls[5:])
    rejected([dict(calls[0], quota={"retry_seconds": 10}), *calls[1:]])
    if reserve:
        rejected(calls[:-1])
        rejected(hosted_gpt_fallback=dict(hosted, stop_reason="call_budget"))
        for key in ("settled_for_queue", "call_count", "call_offset", "lifecycle_state"):
            changed = copy.deepcopy(hosted)
            del changed["materials"][0][key]
            rejected(hosted_gpt_fallback=changed)
        original = report["processing_errors"][0]
        rejected(processing_errors=[dict(original, excluded_from_queue=False)])
        rejected([*calls[:4], *[dict(good, model="other")] * 6, *calls[10:]])


@pytest.mark.parametrize("size", [5, 7, 9])
def test_small_ranked_tail_after_complete_reserve_and_further_ranking(tmp_path, size):
    # №25008. Оба прерванных материала дошли до подготовки к согласованию.
    report, (error, good, gpt) = _recovered_http_report()
    batch = {"status": "ranked", "full_review_ids": list(range(1, 11)),
             "selected_ids": [4, 5, 6, 7, 8], "media_extension_ids": [9, 10],
             "protected_ids": [3], "submitted_count": 7 + size,
             "deferred_ids": list(range(11, 11 + size))}
    draft = dict(status="human_review", reason="policy_requires_human_review",
                 lifecycle_state="waiting", lifecycle_reason="waiting_for_owner_review_preparation",
                 settled_for_queue=True)
    hosted = dict(status="processed", packet_sizes=[2], model_calls=9, materials=[
        dict(draft, raw_item_id=4, call_offset=0, call_count=5),
        dict(draft, raw_item_id=5, call_offset=5, call_count=4)])
    errors = [dict(report["processing_errors"][0], raw_item_id=i) for i in (4, 5)]
    report.update(batch_preselection=batch, processing_errors=errors, hosted_gpt_fallback=hosted,
                  processed_raw_item_ids=[1, 2, 3, 6, 7, 8, 9, 10],
                  remaining_eligible_count=size, remaining_gpt_event_count=0,
                  remaining_due_count=6, remaining_audit_count=6, first_attempts={"started": 8})
    stages = ["rank", "claims", "verify", "draft"]
    calls = [dict(good, task="batch_preselect"), *([dict(good, task="audit_rejection")] * 2),
             good, good, error, good, dict(good, task="claims"), dict(error, task="verify"),
             *([good] * 6), *(dict(gpt, task=t) for t in ["rank", *stages, *stages])]
    full = datetime.now(UTC).isoformat()
    state = {"last_editorial_at": full, "finished_at": full}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert runtime._schedule_queue(state, tmp_path, queue_only=False, calls=calls, quota=None) == (
        True, "primary_probe_after_decisions")
    assert state["queue_series"]["kind"] == "primary_probe"
    assert runtime.queue_cadence.previous_reserve_calls(state) is None
    assert not runtime._schedule_queue(state, tmp_path, queue_only=True, calls=calls, quota=None)[0]

    def rejected(trace=calls, **change):
        gate = runtime.queue_cadence.recheck_gate({**report, **change}, trace, None)
        assert gate == "small_queue"

    for delta in ({"remaining_eligible_count": 4}, {"processing_errors": errors[:1]},
                  {"processing_errors": [*errors[:1], None]}, {"processing_errors": errors[:1] * 2},
                  {"extension_stop": "time"}, {"quota_fallback_ids": [11]},
                  {"deferred_audit_ids": [1]}, {"first_attempts": {"started": 0}},
                  {"processed_raw_item_ids": list(range(1, 9))},
                  {"batch_preselection": dict(batch, submitted_count=42)},
                  {"batch_preselection": dict(batch, deferred_ids=[4, *range(12, 11 + size)])}):
        rejected(**delta)
    for field in ("settled_for_queue", "call_count", "call_offset", "lifecycle_state", "reason"):
        changed = copy.deepcopy(hosted)
        del changed["materials"][0][field]
        rejected(hosted_gpt_fallback=changed)
    for change in ({"stop_reason": "call_budget"}, {"omitted": {"2": "deadline"}},
                   {"packet_sizes": [1]}, {"materials": [None, None]}):
        rejected(hosted_gpt_fallback=dict(hosted, **change))
    rejected([*calls[:8], *calls[9:15], calls[8], *calls[15:]])
    rejected([*calls[:8], dict(error, error_phase="http_error_429"), *calls[9:]])
    rejected([dict(calls[0], quota={"retry_seconds": 5}), *calls[1:]])
    rejected([*calls[:8], *calls[9:]])
    rejected(calls[1:])
    rejected(calls[:-1])
    rejected([*calls[:-1], dict(gpt, task="verify")])
    assert runtime.queue_cadence.recheck_gate(report, calls, {"retry_seconds": 60}) == "small_queue"


def test_scheduled_audit_does_not_prevent_recheck_of_other_news(tmp_path):
    # №23051. Отказ по третьей статье остался на повторе, две другие ошибки закрыл GPT.
    from relocant_media.ops.primary_cycle import _scheduled_audit_retry

    ledger = {"raw_item_id": 3, "state": "waiting", "next_action": "audit_rejection",
              "reason": "rejection_audit_error", "audit_attempts": 1, "retry_authorized": False,
              "last_error_type": "GeminiWorkerError", "updated_at": "2026-12-16T08:04:47Z",
              "next_attempt_at": "2026-12-16T08:09:47Z", "deadline_at": "2026-12-16T12:46:54Z"}
    outcome = {"status": "waiting", "reason": "rejection_audit_error", "lifecycle": ledger}
    assert _scheduled_audit_retry(3, outcome)
    for field, value in (("raw_item_id", 9), ("state", "blocked"), ("next_action", "prepare"),
                         ("audit_attempts", 2), ("audit_attempts", True),
                         ("retry_authorized", True),
                         ("last_error_type", "ValueError"), ("next_attempt_at", None),
                         ("next_attempt_at", ledger["deadline_at"]), ("deadline_at", "invalid")):
        assert not _scheduled_audit_retry(3, {**outcome, "lifecycle": {**ledger, field: value}})
    calls = []
    for task in ("batch_preselect", "-audit_rejection", "rank", "rank", "-rank", "rank",
                 "rank", "claims", "-verify", "rank", "rank", "rank", "rank"):
        calls.append({"provider": "gemini", "status": "completed", "task": task.lstrip("-")})
        if task.startswith("-"):
            calls[-1].update(status="failed", error_phase="http_error_5xx")
    calls.extend({"provider": "openai", "status": "completed", "task": task}
                 for task in ("rank", "rank", "rank", "claims", "verify", "draft", "draft"))
    rows = [{"raw_item_id": key, "call_offset": offset, "call_count": size,
             "status": "human_review", "reason": reason, "lifecycle_state": "blocked",
             "lifecycle_reason": "separate_publication_approval_required"}
            for key, offset, size, reason in ((1, 0, 2, "selection_ungrounded_evidence"),
                                               (2, 2, 5, "policy_requires_human_review"))]
    hosted = {"status": "processed", "materials": rows, "model_calls": 7, "packet_sizes": [2]}
    report = _busy_report(20)
    report.update(processing_errors=[
        {"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
         "error_phase": "http_error_5xx"} for i in (1, 2)],
        first_attempts={"started": 9}, processed_raw_item_ids=list(range(3, 11)),
        batch_preselection={"status": "ranked", "submitted_count": 28},
        hosted_gpt_fallback=hosted)
    assert runtime.queue_cadence.recheck_gate(report, calls, None) == "audit_mismatch"
    report["scheduled_audit_retry_ids"] = [3]
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert ready["queue_series"]["kind"] == "recheck"
    gate = runtime.queue_cadence.can_recheck
    for ids in ([1], [3, 3], [3, 4], [11], [True], "3"):
        assert not gate({**report, "scheduled_audit_retry_ids": ids}, calls, None)
    for change in ({"lifecycle_fallback_ids": [3]}, {"deferred_audit_ids": [3]},
                   {"first_attempts": {"started": 0}}, {"quota_deferred_count": 1},
                   {"hosted_gpt_fallback": {**hosted, "materials": rows[:1]}}):
        assert not gate({**report, **change}, calls, None)
    assert not gate(report, calls, {"reports": []})
    assert not gate(report, calls[:-1], None)
    for index, change in ((1, {"error_phase": "http_error_429"}), (1, {"task": "rank"}),
                          (1, {"status": "completed"}), (-1, {"status": "failed"})):
        altered = calls.copy()
        altered[index] = {**calls[index], **change}
        assert not gate(report, altered, None)


@pytest.mark.parametrize("reason", ["selection_rubric_mismatch", "selection_brief_missing"])
def test_completed_rank_corrections_leave_only_their_own_selection_on_hold(tmp_path, reason):
    # №23274. Сравнение и четыре первичных вызова вернули 5xx.
    report = _busy_report(86)
    errors = [{"raw_item_id": i, "error_type": "GeminiWorkerError", "scope": "gemini_5xx",
               "error_phase": "http_error_5xx"} for i in range(1, 5)]
    calls = [{"provider": "gemini", "task": task, "status": "failed" if fail else "completed",
              **({"error_phase": "http_error_5xx"} if fail else {})}
             for task, fail in [("batch_preselect", True), *[("rank", False)] * 3,
                                *[("rank", True)] * 3, *[("rank", False)] * 2, ("claims", True),
                                *[("rank", False)] * 2]]
    calls.extend({"provider": "openai", "task": task, "status": "completed"}
                 for task in ["rank", "rank", "claims", "verify", "draft", *(["rank"] * 6)])
    rows = [{"raw_item_id": 1, "call_offset": 0, "call_count": 5, "status": "human_review",
             "reason": "policy_requires_human_review", "lifecycle_state": "waiting",
             "lifecycle_reason": "waiting_for_owner_review_preparation"}]
    for i, block in ((2, "fallback_editorial_rejection"),
                     (3, "separate_publication_approval_required")):
        rows.append({"raw_item_id": i, "call_offset": 5 if i == 2 else 7, "call_count": 2,
                     "status": "skipped", "reason": "ranking_rejected",
                     "lifecycle_state": "blocked", "lifecycle_reason": block})
    rows.append({"raw_item_id": 4, "call_offset": 9, "call_count": 2, "status": "human_review",
                 "reason": reason, "lifecycle_state": "waiting", "lifecycle_reason": reason})
    hosted = {"status": "processed", "materials": rows, "model_calls": 11, "packet_sizes": [4]}
    batch = {"status": "fallback", "error_stage": "provider", "error_type": "GeminiWorkerError",
             "error_phase": "http_error_5xx", "submitted_count": 28, "selected_ids": [1, 2, 3, 4],
             "full_review_ids": [5, 6, 7, 8, 1, 2, 3, 4, 9, 10]}
    report.update(processing_errors=errors, batch_preselection=batch, hosted_gpt_fallback=hosted,
                  processed_raw_item_ids=list(range(5, 11)), first_attempts={"started": 8})
    before = json.dumps(report)
    (tmp_path / "server-report.json").write_text(before)
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert ready["queue_series"]["kind"] == "recheck" and "target" not in ready["queue_series"]
    gate = runtime.queue_cadence.can_recheck
    assert gate(report, calls, None) and json.dumps(report) == before
    assert not gate(report, calls[:-1], None)
    assert not gate(report, calls, {"reports": []})
    assert not gate(report, [*calls[:-1], {**calls[-1], "task": "claims"}], None)
    assert not gate({**report, "batch_preselection": {**batch, "full_review_ids": [1, 2, 3, 4]}},
                    calls, None)
    for change in ({"status": "skipped"}, {"lifecycle_state": "blocked"},
                   {"lifecycle_reason": "processing_error"}, {"call_offset": 8},
                   {"reason": "selection_profile_mismatch",
                    "lifecycle_reason": "selection_profile_mismatch"}):
        altered = [*rows[:-1], {**rows[-1], **change}]
        assert not gate({**report, "hosted_gpt_fallback": {**hosted, "materials": altered}},
                        calls, None)
    for change in ({"packet_sizes": [3]}, {"omitted": {"4": "not_pending"}},
                   {"not_started_count": 1}, {"stop_reason": "time_budget"}):
        assert not gate({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls, None)


def test_only_audit_too_late_for_reserve_does_not_stop_other_topics(tmp_path):
    # №23242. Проверке отказа осталось 4:02 при минимуме резерва в пять минут.
    report = _busy_report(74)
    errors = [{"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
               "error_phase": "http_error_5xx"} for i in (1, 3)]
    errors.insert(1, {"raw_item_id": 2, "scope": "material_format",
                      "error_type": "StructuredOutputError"})
    calls = [{"provider": "gemini", "task": task, "status": "completed"}
             for task in ("batch_preselect", "audit_rejection", "rank", "claims",
                          "independent_facts", "rank")]
    for pos in (1, 3, 5):
        calls[pos].update(status="failed", error_phase="http_error_5xx")
    draft = ["rank", "claims", "verify", "draft"]
    calls.extend({"provider": "openai", "task": task, "status": "completed"}
                 for task in [*draft, "rank", *draft, "rank"])
    rows = [{"raw_item_id": 1, "call_offset": 0, "call_count": 4, "status": "human_review",
             "reason": "policy_requires_human_review", "lifecycle_state": "waiting",
             "lifecycle_reason": "waiting_for_owner_review_preparation"},
            {"raw_item_id": 2, "call_offset": 4, "call_count": 5, "status": "human_review",
             "reason": "policy_requires_human_review", "lifecycle_state": "blocked",
             "lifecycle_reason": "separate_publication_approval_required"},
            {"raw_item_id": 3, "call_offset": 9, "call_count": 1, "status": "skipped",
             "reason": "ranking_rejected", "lifecycle_state": "blocked",
             "lifecycle_reason": "separate_publication_approval_required"}]
    hosted = {"status": "processed", "model_calls": 10, "materials": rows,
              "packet_sizes": [3], "omitted": {"4": "deadline"}}
    report.update(processing_errors=errors, first_attempts={"started": 8},
                  processed_raw_item_ids=list(range(4, 11)), deferred_audit_ids=[4],
                  lifecycle_fallback_ids=[4], hosted_gpt_fallback=hosted,
                  batch_preselection={"status": "ranked", "submitted_count": 29})
    before = json.dumps(report)
    (tmp_path / "server-report.json").write_text(before)
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert ready["queue_series"]["kind"] == "recheck"
    gate = runtime.queue_cadence.can_recheck
    assert gate(report, calls, None) and json.dumps(report) == before
    assert not gate(report, calls, {"reports": []})
    assert not gate(report, calls[:-1], None)
    for change in ({"deferred_audit_ids": [3]}, {"lifecycle_fallback_ids": [4, 5]},
                   {"processing_errors": errors[:-1]}, {"first_attempts": {"started": 0}},
                   {"processed_raw_item_ids": [4, 4]}, {"quota_fallback_ids": [4]},
                   {"deferred_audit_ids": ["4"]}, {"scheduled_audit_retry_ids": [4]},
                   {"lifecycle_fallback_ids": []}, {"lifecycle_fallback_ids": [4.0]}):
        assert not gate({**report, **change}, calls, None)
    for omitted in ({}, {"3": "deadline"}, {"4": "deadline", "5": "deadline"},
                    {"4": "not_pending"}, {"4": "capacity"}, {"4": "not_claimed"}):
        altered = {**hosted, "omitted": omitted}
        assert not gate({**report, "hosted_gpt_fallback": altered}, calls, None)
    for change in ({"packet_sizes": [4]}, {"stop_reason": "time_budget"},
                   {"not_started_count": 1}, {"materials": rows[1:]}):
        assert not gate({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls, None)


def test_late_audit_and_one_unstarted_tail_after_five_failures(tmp_path):
    # №23264. Одна перепроверка не прошла по времени до формирования пакетов.
    # Из девяти остальных тем восемь получили решения, одна не была захвачена.
    report = _busy_report(79)
    errors = [{"raw_item_id": i, "error_type": "GeminiWorkerError", "scope": "gemini_5xx",
               "error_phase": "http_error_5xx"} for i in range(1, 6)]
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"}]
    calls.extend({"provider": "gemini", "task": task, "status": "failed",
                  "error_phase": "http_error_5xx"}
                 for task in ("rank", "audit_rejection", "rank", "rank", "rank", "rank"))
    rows = []
    draft = ["rank", "claims", "verify", "draft"]
    for i, tasks in ((5, draft), (1, ["rank"]), (2, ["rank"]), (3, ["rank", "rank"]),
                     (4, draft), (7, ["rank", "rank"]), (8, draft),
                     (9, ["rank", "claims", *draft[1:]])):
        skipped, waiting = i in (1, 2), i in (5, 8, 9)
        reason = "selection_ungrounded_evidence" if i in (3, 7) else "policy_requires_human_review"
        rows.append({"raw_item_id": i, "call_offset": len(calls) - 7, "call_count": len(tasks),
                     "status": "skipped" if skipped else "human_review",
                     "reason": "ranking_rejected" if skipped else reason,
                     "lifecycle_state": "waiting" if waiting else "blocked",
                     "lifecycle_reason": ("waiting_for_owner_review_preparation" if waiting
                                          else "separate_publication_approval_required")})
        calls.extend({"provider": "openai", "task": task, "status": "completed"} for task in tasks)
    hosted = {"status": "budget_or_provider_unavailable", "model_calls": 23, "materials": rows,
              "packet_sizes": [5, 4], "omitted": {"6": "deadline", "10": "reserve_stopped"},
              "stop_reason": "call_budget", "not_started_count": 1}
    report.update(processing_errors=errors, first_attempts={"started": 4},
                  processed_raw_item_ids=[6], deferred_audit_ids=[6], extension_stop="errors",
                  lifecycle_fallback_ids=[6, 1, 7, 8, 9, 10], hosted_gpt_fallback=hosted,
                  error_media_tail_ids=[7, 8, 9, 10], error_media_tail_count=4,
                  batch_preselection={"status": "ranked", "submitted_count": 28,
                                      "full_review_ids": [1, 6, 2, 3, 4, 5, 9, 10, 7, 8]})
    before = json.dumps(report)
    (tmp_path / "server-report.json").write_text(before)
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert ready["queue_series"]["kind"] == "recheck" and "target" not in ready["queue_series"]
    gate = runtime.queue_cadence.can_recheck
    assert gate(report, calls, None) and json.dumps(report) == before
    assert not gate(report, calls, {"reports": []})
    assert not gate(report, calls[:-1], None)
    for change in ({"deferred_audit_ids": [1]}, {"processed_raw_item_ids": [5]},
                   {"error_media_tail_ids": [6, 7, 8, 9]}, {"quota_fallback_ids": [9]},
                   {"lifecycle_fallback_ids": [1, 7, 8, 9, 10]}, {"scheduled_audit_retry_ids": [6]},
                   {"error_media_tail_count": 3}, {"extension_stop": "time"}):
        assert not gate({**report, **change}, calls, None)
    for change in ({"stop_reason": "time_budget"}, {"packet_sizes": [5, 5]},
                   {"packet_sizes": [4, 5]}, {"not_started_count": 2},
                   {"omitted": {"6": "not_pending", "10": "reserve_stopped"}},
                   {"omitted": {"6": "reserve_stopped", "10": "deadline"}},
                   {"omitted": {"6": "deadline", "11": "reserve_stopped"}},
                   {"omitted": {"6": "deadline"}}, {"materials": rows[:-1]}):
        assert not gate({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls, None)


def test_audit_held_without_selection_brief_keeps_other_first_attempts(tmp_path):
    # №22901. Два первичных отказа провайдера и один сбой проверки отказа.
    report = _busy_report(152)
    errors = [{"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
               "error_phase": "http_error_5xx"} for i in (1, 2)]
    calls = [{"provider": "gemini", "status": "completed", "task": "batch_preselect"}]
    calls.extend({"provider": "gemini", "status": "failed", "error_phase": "http_error_5xx",
                  "task": task} for task in ("rank", "audit_rejection", "rank"))
    calls.extend({"provider": "gemini", "status": "completed", "task": "rank"} for _ in range(7))
    calls.extend({"provider": "openai", "status": "completed", "task": "rank"} for _ in range(4))
    rows = [{"raw_item_id": i, "call_offset": i-1, "call_count": 1, "status": "skipped",
             "reason": "ranking_rejected", "lifecycle_state": "blocked",
             "lifecycle_reason": "separate_publication_approval_required"} for i in (1, 2)]
    rows.append({"raw_item_id": 3, "call_offset": 2, "call_count": 2, "status": "human_review",
                 "reason": "selection_brief_missing", "lifecycle_state": "waiting",
                 "lifecycle_reason": "selection_brief_missing"})
    hosted = {"materials": rows, "status": "processed", "model_calls": 4, "packet_sizes": [3]}
    report.update(processing_errors=errors, first_attempts={"started": 9},
                  processed_raw_item_ids=list(range(3, 11)), deferred_audit_ids=[3],
                  lifecycle_fallback_ids=[3], hosted_gpt_fallback=hosted,
                  batch_preselection={"status": "ranked", "submitted_count": 24})
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert ready["queue_series"]["kind"] == "recheck"
    gate = runtime.queue_cadence.can_recheck
    assert not gate(report, calls[:-1], None)
    assert not gate(report, calls, {"reports": []})
    assert not gate({**report, "lifecycle_fallback_ids": []}, calls, None)
    for target, field, wrong in (
        (hosted, "packet_sizes", [2]), (rows[0], "raw_item_id", 11),
        (rows[2], "status", "failed"), (rows[2], "call_offset", 1),
        (rows[2], "lifecycle_state", "processing"), (rows[2], "reason", "other"),
        (rows[2], "lifecycle_reason", "other"), (calls[-1], "task", "draft"),
        (calls[-2], "status", "failed"),
    ):
        previous = target[field]
        target[field] = wrong
        assert not gate(report, calls, None)
        target[field] = previous


def _owner_handoff_after_recheck():
    # №22900. После одного 5xx та же модель продолжила оценку других новостей.
    report, calls = _recovered_http_report()
    report.update(queue_only=True, queue_first=True, scope_limited=True,
                  processed_raw_item_ids=list(range(8, 17)), first_attempts={"started": 10},
                  remaining_eligible_count=148, remaining_media_30m_count=6,
                  batch_preselection={"status": "ranked", "submitted_count": 10})
    hosted = report["hosted_gpt_fallback"]
    hosted.update(packet_sizes=[1], model_calls=4)
    hosted["materials"][0].update(call_offset=0, call_count=4, lifecycle_state="waiting",
                                 lifecycle_reason="waiting_for_owner_review_preparation")
    failed, success, reserve = calls
    trace = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"},
             failed, *[dict(success) for _ in range(10)]]
    trace.extend({**reserve, "task": task} for task in ("rank", "claims", "verify", "draft"))
    return report, trace


def test_urgent_first_attempts_after_owner_handoff(context, tmp_path, monkeypatch):
    store, _ = context
    full = datetime.now(UTC) - timedelta(minutes=24)
    finish = full + timedelta(minutes=13, seconds=25)
    report, calls = _owner_handoff_after_recheck()
    state = {"last_editorial_at": full.isoformat(), "finished_at": finish.isoformat(),
             "queue_series": {"kind": "recheck", "done": 0, "full": full.isoformat()}}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert runtime._schedule_queue(state, tmp_path, queue_only=True, calls=calls, quota=None) == (
        True, "urgent_after_recovery")
    series = state["queue_series"]
    assert series["kind"] == "urgent_after_recheck" and series["done"] == 1
    due = runtime.queue_cadence.series_due
    intake = full + timedelta(minutes=19)
    assert not due(series, full, finish, full + timedelta(minutes=24))
    assert not due(series, full, finish + timedelta(minutes=1), finish + timedelta(minutes=3))
    assert due(series, full, intake, full + timedelta(minutes=24, seconds=59))
    assert not due(series, full, intake, full + timedelta(minutes=25))
    for change in ({"done": 0}, {"done": 2}, {"last": full.isoformat()},
                   {"last": (full + timedelta(minutes=18)).isoformat()}):
        assert not due({**series, **change}, full, intake, full + timedelta(minutes=24))
    store.state.update(**state, queue_pass_pending=True, last_intake_ok_at=intake.isoformat())
    commands = _queue_worker(monkeypatch, _busy_report(), [
        {"provider": "gemini", "status": "completed", "task": "rank"}])
    assert execute(context, tmp_path / "extra", monkeypatch, mode="auto") == 0
    cmd = commands[-1]
    assert cmd[cmd.index("--queue-only"):] == ["--queue-only", "--queue-first"]
    assert not store.state["queue_pass_pending"] and "queue_series" not in store.state
    assert store.state["last_editorial_at"] == full.isoformat()


def test_busy_mixed_recheck_still_fits_after_intake(context, tmp_path, monkeypatch):
    # №23196. Проверка десяти тем, один сбой оценки с подтверждённым решением GPT.
    store, _ = context
    report, calls = _owner_handoff_after_recheck()
    report.update(remaining_eligible_count=42, remaining_media_30m_count=0,
                  remaining_gpt_event_count=0, gpt_deferred_count=0)
    hosted = report["hosted_gpt_fallback"]
    hosted.update(model_calls=1)
    hosted["materials"][0].update(status="skipped", reason="ranking_rejected",
        lifecycle_state="blocked", lifecycle_reason="fallback_editorial_rejection", call_count=1)
    calls = calls[:-3]
    full = datetime.now(UTC) - timedelta(minutes=23, seconds=36)
    finish = full + timedelta(minutes=14, seconds=49)
    intake = full + timedelta(minutes=19, seconds=37)

    def scheduled(**change):
        state = {"last_editorial_at": full.isoformat(), "finished_at": finish.isoformat(),
                 "queue_series": {"kind": "recheck", "done": 0, "full": full.isoformat()}}
        (tmp_path / "server-report.json").write_text(json.dumps({**report, **change}))
        assert runtime._schedule_queue(state, tmp_path, queue_only=True, calls=calls,
                                       quota=None) == (True, "queue_after_recovery")
        return state

    state = scheduled()
    due = runtime.queue_cadence.series_due
    series = state["queue_series"]
    assert due(series, full, intake, full + timedelta(minutes=24, seconds=59))
    threshold = scheduled(remaining_eligible_count=20, remaining_media_30m_count=4)
    assert due(threshold["queue_series"], full, intake, full + timedelta(minutes=24))
    assert not due(series, full, intake, full + timedelta(minutes=25))
    assert not due(series, full, finish, full + timedelta(minutes=24))
    assert not due(series, full, finish + timedelta(minutes=1), finish + timedelta(minutes=3))
    for change in ({"done": 0}, {"done": 2}, {"last": full.isoformat()},
                   {"last": (full + timedelta(minutes=18)).isoformat()}):
        assert not due({**series, **change}, full, intake, full + timedelta(minutes=24))
    for change in ({"remaining_eligible_count": 19},
                   {"remaining_eligible_count": 20, "gpt_deferred_count": 1,
                    "remaining_gpt_event_count": 1}, {"remaining_media_30m_count": None}):
        normal = scheduled(**change)["queue_series"]
        assert not due(normal, full, intake, full + timedelta(minutes=22))
    store.state.update(**state, queue_pass_pending=True, last_intake_ok_at=intake.isoformat())
    commands = _queue_worker(monkeypatch, _busy_report(), [
        {"provider": "gemini", "status": "completed", "task": "rank"}])
    assert execute(context, tmp_path / "extra", monkeypatch, mode="auto") == 0
    cmd = commands[-1]
    assert cmd[cmd.index("--queue-only"):] == ["--queue-only"]
    assert not store.state["queue_pass_pending"] and "queue_series" not in store.state
    assert store.state["last_editorial_at"] == full.isoformat()


def test_recheck_owner_handoff_needs_one_complete_decision(tmp_path):
    full = datetime.now(UTC)
    report, calls = _owner_handoff_after_recheck()

    def check(body, trace, quota=None):
        state = {"last_editorial_at": full.isoformat(),
                 "finished_at": (full + timedelta(minutes=14)).isoformat(),
                 "queue_series": {"kind": "recheck", "done": 0, "full": full.isoformat()}}
        (tmp_path / "server-report.json").write_text(json.dumps(body))
        return runtime._schedule_queue(state, tmp_path, queue_only=True, calls=trace, quota=quota)

    for count in (4, True, 149, None):
        assert check({**report, "remaining_media_30m_count": count}, calls) == (
            True, "queue_after_recovery")
    assert not check(report, calls, {"reports": []})[0]
    assert not check(report, calls[:-1])[0]
    assert not check(report, [*calls[:-1], {**calls[-1], "task": "verify"}])[0]
    assert not check(report, [*calls[:3], calls[1], *calls[3:]])[0]
    assert not check(report, [*calls[:2], *calls[-4:]])[0]
    assert not runtime._queue_eligibility(report, calls=calls, series=True)[0]
    hosted = report["hosted_gpt_fallback"]
    for change in ({"packet_sizes": [2]}, {"omitted": {"8": "not_pending"}},
                   {"model_calls": 3}, {"stop_reason": "call_budget"}):
        assert not check({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls)[0]
    for change in ({"raw_item_id": 8}, {"call_count": 1}, {"call_offset": 1},
                   {"reason": "unverified"}, {"lifecycle_state": "processing"}):
        bad = {**hosted, "materials": [{**hosted["materials"][0], **change}]}
        assert not check({**report, "hosted_gpt_fallback": bad}, calls)[0]


def test_recheck_shares_only_confirmed_reserve_for_same_full_pass(tmp_path):
    report = _busy_report(109)
    errors = [{"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
               "error_phase": "http_error_5xx"} for i in [6, 7]]
    rows = [{"raw_item_id": 6, "status": "human_review", "reason": "policy_requires_human_review",
             "lifecycle_state": "waiting",
             "lifecycle_reason": "waiting_for_owner_review_preparation",
             "call_offset": 0, "call_count": 6},
            {"raw_item_id": 7, "status": "skipped", "reason": "ranking_rejected",
             "lifecycle_state": "blocked", "lifecycle_reason": "fallback_editorial_rejection",
             "call_offset": 6, "call_count": 1}]
    hosted = {"status": "processed", "model_calls": 7, "materials": rows}
    report.update(processing_errors=errors, hosted_gpt_fallback=hosted,
                  batch_preselection={"status": "ranked", "submitted_count": 28})
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"}]
    calls.extend({"provider": "gemini", "status": "failed", "error_phase": "http_error_5xx",
                  "task": "rank"} for _ in errors)
    calls.extend({"provider": "openai", "task": task, "status": "completed"} for task in
                 ("rank", "claims", "claims", "verify", "draft", "draft", "rank"))
    last = {"run_id": 213, "hosted_gpt_fallback": {"status": "processed", "model_calls": 7}}
    ready = {"last_editorial_at": datetime.now(UTC).isoformat(), "last_cycle": last}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    previous = runtime.queue_cadence.previous_reserve_calls
    assert previous(ready) == 7
    series = ready["queue_series"]
    for change in ({"done": 1}, {"full": "other"}, {"kind": "backlog"},
                   {"settled_reserve": [212, 7]}, {"settled_reserve": [213, 6]},
                   {"settled_reserve": [213, True]}, {"settled_reserve": [213, 0]}):
        assert previous({**ready, "queue_series": {**series, **change}}) is None
    settled = runtime.queue_cadence.settled_reserve
    assert not settled(report, calls[:-1])
    assert not settled({**report, "queue_only": True}, calls)
    rows[1]["call_offset"] = 5
    assert not settled(report, calls)


def test_recheck_after_last_attempt_closed_by_reserve(tmp_path):
    # №22682. Пять сбоев, из них один повтор. Одиннадцать успешных вызовов GPT.
    report = _busy_report(94)
    before = {"attempts": 2, "fallback_attempts": 0, "state": "waiting_fallback",
              "reason": "primary_attempt_budget_exhausted"}
    errors = [{"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
               "error_phase": "http_error_5xx"} for i in (2, 3, 4, 1, 5)]
    errors[3]["lifecycle_at_error"] = before
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"}]
    calls.extend({"provider": "gemini", "status": "failed", "error_phase": "http_error_5xx",
                  "task": task} for task in ("claims", "rank", "rank", "rank", "rank"))
    rows = [{"raw_item_id": 1, "status": "human_review", "reason": "selection_ungrounded_evidence",
             "lifecycle_state": "blocked", "lifecycle_reason": "attempt_budget_exhausted",
             "call_offset": 0, "call_count": 2}]
    rows.extend({"raw_item_id": key, "status": "skipped", "reason": "ranking_rejected",
                 "lifecycle_state": "blocked", "lifecycle_reason": "fallback_editorial_rejection",
                 "call_offset": key, "call_count": 1} for key in (2, 3, 4))
    rows.append({"raw_item_id": 5, "status": "human_review",
                 "reason": "policy_requires_human_review", "lifecycle_state": "waiting",
                 "lifecycle_reason": "waiting_for_owner_review_preparation",
                 "call_offset": 5, "call_count": 6})
    calls.extend({"provider": "openai", "task": task, "status": "completed"} for task in
                 [*(["rank"] * 6), "claims", "claims", "verify", "draft", "draft"])
    report.update(processing_errors=errors, processed_raw_item_ids=[6, 7],
                  first_attempts={"started": 5}, extension_stop="errors",
                  batch_preselection={"status": "ranked", "submitted_count": 26},
                  hosted_gpt_fallback={"status": "processed", "model_calls": 11,
                                       "packet_sizes": [5], "materials": rows})
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert ready["queue_series"]["kind"] == "recheck"
    gate = runtime.queue_cadence.can_recheck
    assert not gate(report, calls[:-1], None)
    for target, key, wrong in (
        (before, "state", "waiting"), (before, "attempts", 1), (before, "fallback_attempts", 1),
        (rows[0], "lifecycle_state", "waiting"), (rows[0], "status", "failed"),
        (rows[0], "reason", "unknown"), (rows[0], "raw_item_id", 9),
        (rows[0], "call_offset", 1), (calls[6], "task", "verify"), (calls[6], "status", "failed"),
    ):
        original = target[key]
        target[key] = wrong
        assert not gate(report, calls, None)
        target[key] = original


def test_failed_comparison_and_only_the_verified_media_tail_unclaimed(tmp_path):
    # №22848. Одна тема ждёт проверки доказательств, три темы ещё не захватывались.
    report = _busy_report(170)
    report["queue_only"] = False
    errors = [{"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
               "error_phase": "http_error_5xx"} for i in range(1, 6)]
    calls = [{"provider": "gemini", "task": task, "status": "failed",
              "error_phase": "http_error_5xx"} for task in ["batch_preselect"] + ["rank"] * 5]
    calls[4:4] = [{"provider": "gemini", "task": "audit_rejection", "status": "completed"}] * 2
    review = ["rank", "claims", "verify", "draft"]
    approval = "separate_publication_approval_required"
    held = "selection_ungrounded_evidence"
    policy = "policy_requires_human_review"
    owner = "waiting_for_owner_review_preparation"
    reject = "fallback_editorial_rejection"
    rows = []
    offset = 0
    for key, status, reason, state, why, tasks in [
        (7, "human_review", held, "waiting", held, ["rank", "rank"]),
        (1, "skipped", "ranking_rejected", "blocked", approval, ["rank"]),
        (2, "human_review", policy, "blocked", approval, review),
        (3, "skipped", "ranking_rejected", "blocked", reject, ["rank"]),
        (4, "skipped", "ranking_rejected", "blocked", reject, ["rank"]),
        (5, "human_review", policy, "waiting", owner, ["rank", *review]),
        (6, "human_review", policy, "waiting", owner, [*review, "draft"]),
    ]:
        rows.append({"raw_item_id": key, "status": status, "reason": reason,
                     "lifecycle_state": state, "lifecycle_reason": why,
                     "call_offset": offset, "call_count": len(tasks)})
        calls.extend({"provider": "openai", "task": task, "status": "completed"} for task in tasks)
        offset += len(tasks)
    assert offset == 19
    reserve = {"status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
               "materials": rows, "model_calls": 19, "not_started_count": 3,
               "packet_sizes": [5, 5], "omitted": {str(i): "reserve_stopped" for i in (8, 9, 10)}}
    batch = {"status": "fallback", "error_stage": "provider", "error_type": "GeminiWorkerError",
             "error_phase": "http_error_5xx", "submitted_count": 27,
             "full_review_ids": [1, 2, 3, 6, 7, 4, 5, 8, 9, 10]}
    report.update(processing_errors=errors, processed_raw_item_ids=[6, 7],
                  first_attempts={"started": 5}, lifecycle_fallback_ids=[6, 7, 8, 9, 10],
                  error_media_tail_ids=[8, 9, 10], error_media_tail_count=3,
                  extension_stop="errors", hosted_gpt_fallback=reserve, batch_preselection=batch)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert "settled_reserve" not in ready["queue_series"]
    gate = runtime.queue_cadence.can_recheck
    assert not gate(report, calls[1:], None)
    assert not gate(report, calls, {"reports": []})
    for target, key, wrong in (
        (batch, "error_phase", "http_error_429"), (batch, "error_stage", "response"),
        (batch, "full_review_ids", list(range(1, 10))), (rows[0], "reason", "other"),
        (rows[0], "lifecycle_state", "processing"), (rows[0], "call_offset", 1),
        (calls[8], "task", "verify"), (calls[-1], "status", "failed"),
        (reserve, "stop_reason", "time_budget"), (reserve, "omitted", {}),
        (report, "error_media_tail_ids", [8, 9, 11]), (report, "queue_only", True),
    ):
        original = target[key]
        target[key] = wrong
        assert not gate(report, calls, None)
        target[key] = original


@pytest.mark.parametrize("retried", [1, 4])
def test_closed_rank_retry_in_reserve_with_audited_item(tmp_path, retried):
    # №23843. Для открытого журнала обе разбивки дают те же 16 вызовов.
    # На раннере у каждой новости есть точные смещения, их проверяем отдельно.
    approval = "separate_publication_approval_required"
    reject = "fallback_editorial_rejection"
    failed = {"status": "failed", "error_phase": "http_error_5xx"}
    calls = [dict(provider="gemini", task=task,
                  **(failed if i in (4, 5, 6, 7, 8) else {"status": "completed"}))
             for i, task in enumerate(["batch_preselect", *(["rank"] * 6),
                                       "audit_rejection", "rank", "rank", "rank"])]
    rows = []
    offset = 0
    for key, (status, reason, why, tasks) in enumerate((
        ("skipped", "ranking_rejected", approval, ["rank"]),
        ("skipped", "ranking_rejected", reject, ["rank"]),
        ("skipped", "ranking_rejected", reject, ["rank"]),
        ("blocked", "ungrounded_citation", approval, ["rank", "claims", "claims"]),
        ("human_review", "package_requires_review", approval, [
            "rank", "claims", "verify", "draft", "independent_facts", "independent_utility",
            "repair_draft", "independent_facts", "independent_utility"]),
    ), 1):
        if key == retried:
            tasks.insert(0, "rank")
        rows.append(dict(raw_item_id=key, status=status, reason=reason,
                         lifecycle_state="blocked", lifecycle_reason=why,
                         call_offset=offset, call_count=len(tasks)))
        calls.extend(dict(provider="openai", status="completed", task=t) for t in tasks)
        offset += len(tasks)
    assert offset == 16
    hosted = dict(status="processed", model_calls=offset, packet_sizes=[5], materials=rows)
    batch = dict(status="ranked", submitted_count=25, full_review_ids=list(range(1, 11)))
    report = _busy_report(135)
    report.update(processing_errors=[dict(raw_item_id=k, scope="gemini_5xx",
        error_type="GeminiWorkerError", error_phase="http_error_5xx") for k in (1, 2, 4, 5)],
        first_attempts={"started": 8}, processed_raw_item_ids=[3, 6, 7, 8, 9, 10],
        deferred_audit_ids=[3], lifecycle_fallback_ids=[1, 3], hosted_gpt_fallback=hosted,
        batch_preselection=batch)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False,
                                   calls=calls, quota=None) == (True, "gemini_recheck")
    assert "settled_reserve" not in ready["queue_series"]
    gate = runtime.queue_cadence.can_recheck
    assert not gate(report, calls, {"reports": []})
    for target, key, wrong in (
        (rows[retried - 1], "lifecycle_state", "waiting"),
        (rows[retried - 1], "reason", "other"), (rows[2], "call_offset", 42),
        (calls[11], "status", "failed"), (calls[16], "task", "rank"),
        (hosted, "packet_sizes", [4]), (batch, "full_review_ids", list(range(1, 10))),
        (report, "lifecycle_fallback_ids", [3, 7]), (report, "deferred_audit_ids", [2]),
    ):
        original = target[key]
        target[key] = wrong
        assert not gate(report, calls, None)
        target[key] = original


def test_confirm_blocked_citation_inside_a_mixed_reserve_packet(tmp_path):
    # №22831. Сравнение, пять карточек и один аудит получили HTTP 5xx.
    report = _busy_report(169)
    errors = [{"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
               "error_phase": "http_error_5xx"} for i in range(1, 6)]
    calls = [{"provider": "gemini", "status": "failed", "error_phase": "http_error_5xx",
              "task": task} for task in (
                  "batch_preselect", "rank", "rank", "rank", "audit_rejection", "rank", "rank")]
    calls.insert(4, {"provider": "gemini", "task": "audit_rejection", "status": "completed"})
    approval = "separate_publication_approval_required"
    skipped = ("skipped", "ranking_rejected", "blocked", approval, ["rank"])
    evidence = "selection_ungrounded_evidence"
    rows = []
    offset = 0
    for key, (status, reason, state, why, tasks) in enumerate([
        skipped,
        ("blocked", "ungrounded_citation", "blocked", approval, ["rank", "claims", "claims"]),
        skipped,
        ("human_review", "policy_requires_human_review", "waiting",
         "waiting_for_owner_review_preparation", ["rank", "rank", "claims", "verify", "draft"]),
        ("skipped", "ranking_rejected", "blocked", "fallback_editorial_rejection", ["rank"]),
        ("human_review", evidence, "waiting", evidence, ["rank"] * 3),
    ], 1):
        rows.append({"raw_item_id": key, "status": status, "reason": reason,
                     "lifecycle_state": state, "lifecycle_reason": why,
                     "call_offset": offset, "call_count": len(tasks)})
        calls.extend({"provider": "openai", "task": task, "status": "completed"} for task in tasks)
        offset += len(tasks)
    assert offset == 14
    reserve = {"status": "processed", "model_calls": offset, "packet_sizes": [5, 1],
               "materials": rows}
    report.update(processing_errors=errors, processed_raw_item_ids=[6, 7],
                  lifecycle_fallback_ids=[6], deferred_audit_ids=[6], hosted_gpt_fallback=reserve,
                  batch_preselection={"status": "fallback", "error_stage": "provider",
                                      "error_type": "GeminiWorkerError",
                                      "error_phase": "http_error_5xx", "submitted_count": 27})
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert "settled_reserve" not in ready["queue_series"]
    gate = runtime.queue_cadence.can_recheck
    for target, key, wrong in (
        (rows[1], "reason", "other"), (rows[1], "lifecycle_state", "waiting"),
        (rows[1], "call_offset", 2), (calls[10], "task", "verify"),
        (calls[11], "status", "failed"), (reserve, "packet_sizes", [5]),
    ):
        original = target[key]
        target[key] = wrong
        assert not gate(report, calls, None)
        target[key] = original


@pytest.mark.parametrize("cycle", [22763, 22786, 22808])
def test_recheck_keeps_closed_and_held_items_out_of_first_attempts(tmp_path, cycle):
    report = _busy_report(152)
    errors = [{"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
               "error_phase": "http_error_5xx"} for i in range(1, 6)]
    failed = {"provider": "gemini", "status": "failed", "error_phase": "http_error_5xx"}
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"}]
    calls.extend({**failed, "task": "rank"} for _ in range(5))
    reserve = {"status": "processed"}
    batch = {"status": "ranked", "submitted_count": 25}
    report.update(processing_errors=errors, processed_raw_item_ids=[6, 7],
                  first_attempts={"started": 6}, batch_preselection=batch,
                  extension_stop="errors", hosted_gpt_fallback=reserve)
    rank = ["rank"]
    review = ["rank", "claims", "verify", "draft"]
    approval = "separate_publication_approval_required"
    skipped = ("skipped", "ranking_rejected", "blocked", approval, rank)
    policy = ("human_review", "policy_requires_human_review", "blocked", approval, review)
    evidence = "selection_ungrounded_evidence"
    if cycle == 22763:
        errors[-1]["lifecycle_at_error"] = {
            "state": "blocked", "reason": "fallback_deadline_exceeded",
            "attempts": 2, "fallback_attempts": 0}
        reserve.update(omitted={"5": "not_pending"})
        keys, cases = [1, 2, 3, 4, 8, 9], [skipped] * 6
        report.update(lifecycle_fallback_ids=[8, 9])
    elif cycle == 22786:
        batch.update(status="fallback", error_stage="provider", error_type="GeminiWorkerError",
                     error_phase="http_error_5xx")
        calls[0].update(failed)
        calls.extend({**failed, "task": "audit_rejection"} for _ in range(2))
        report.update(deferred_audit_ids=[6, 7], lifecycle_fallback_ids=[6, 7])
        keys = list(range(1, 8))
        cases = [skipped, policy, skipped, skipped,
                 ("human_review", evidence, "waiting", evidence, rank + rank),
                 ("blocked", "ungrounded_citation", "blocked", "fallback_editorial_rejection",
                  ["rank", "rank", "claims", "claims"]),
                 ("human_review", evidence, "waiting", evidence, rank + rank)]
    else:
        report.update(processed_raw_item_ids=[], first_attempts={"started": 5},
                      lifecycle_fallback_ids=[8, 9, 10], error_media_tail_ids=[8, 9, 10],
                      error_media_tail_count=3)
        batch["full_review_ids"] = list(range(1, 11))
        reserve.update(status="budget_or_provider_unavailable", stop_reason="call_budget",
                       omitted={"10": "reserve_stopped"}, not_started_count=1)
        keys = [1, 2, 3, 4, 5, 8, 9]
        cases = [skipped, policy,
                 ("human_review", "selection_brief_missing", "blocked", approval, rank + rank),
                 ("blocked", "unsupported_material_claim", "blocked", approval,
                  ["rank", "claims", "claims", "verify"]), skipped, skipped,
                 ("human_review", "policy_requires_human_review", "blocked", approval,
                  ["rank", "rank", "claims", "claims", "verify", "draft", "draft"])]
    rows = []
    offset = 0
    for key, (status, reason, state, why, sequence) in zip(keys, cases, strict=True):
        rows.append({"raw_item_id": key, "status": status, "reason": reason,
                     "lifecycle_state": state, "lifecycle_reason": why,
                     "call_offset": offset, "call_count": len(sequence)})
        calls.extend({"provider": "openai", "task": task, "status": "completed"}
                     for task in sequence)
        offset += len(sequence)
    reserve.update(model_calls=offset, packet_sizes=[5, 3 if cycle == 22808 else len(rows)-5],
                   materials=rows)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    gate = runtime.queue_cadence.can_recheck
    assert gate(report, calls, None), runtime.queue_cadence.recheck_gate(report, calls, None)
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert not gate(report, calls[:-1], None)
    assert not gate(report, [*calls[:-1], {**calls[-1], "status": "failed"}], None)
    assert not gate({**report, "queue_only": True}, calls, None)
    if cycle == 22763:
        for change in ({"state": "waiting"}, {"attempts": 1}, {"reason": "unknown"},
                       {"fallback_attempts": 1}):
            item = {**errors[-1], "lifecycle_at_error": {
                **errors[-1]["lifecycle_at_error"], **change}}
            assert not gate({**report, "processing_errors": [*errors[:-1], item]}, calls, None)
        reserve["omitted"] = {"5": "reserve_stopped"}
    elif cycle == 22786:
        rows[4]["lifecycle_state"] = "processing"
        assert not gate(report, calls, None)
        rows[4]["lifecycle_state"] = "waiting"
        rows[6]["reason"] = "unknown"
    else:
        assert not gate({**report, "first_attempts": {"started": 4}}, calls, None)
        assert not gate({**report, "error_media_tail_ids": [8, 9, 11]}, calls, None)
        rows[3]["lifecycle_reason"] = "unknown"
    assert not gate(report, calls, None)


def test_complete_reserve_with_a_translation_hold_can_check_other_topics(tmp_path):
    # №22746. Пять сбоев на материалах и один на аудите, два пакета, 22 вызова.
    report = _busy_report(129)
    errors = [{"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
               "error_phase": "http_error_5xx"} for i in range(1, 6)]
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"}]
    calls.extend({"provider": "gemini", "status": "failed", "error_phase": "http_error_5xx",
                  "task": task} for task in (
                      "claims", "rank", "rank", "audit_rejection", "rank", "rank"))
    review = ["rank", "claims", "verify", "draft"]
    translation = "draft_requires_russian_translation"
    approval = "separate_publication_approval_required"
    skipped = ("skipped", "ranking_rejected", "blocked", approval, ["rank"])
    policy = "policy_requires_human_review"
    cases = [
        ("human_review", translation, "waiting", translation, [
            *review, "draft", "independent_facts", "independent_utility", "repair_draft"]),
        ("skipped", "ranking_rejected", "blocked", "fallback_editorial_rejection", ["rank"]),
        skipped,
        ("human_review", "selection_brief_missing", "blocked", approval, ["rank", "rank"]),
        ("human_review", policy, "blocked", approval, review),
        skipped, skipped,
        ("human_review", policy, "waiting", "waiting_for_owner_review_preparation", review),
    ]
    rows = []
    offset = 0
    for key, (status, reason, state, why, tasks) in enumerate(cases, 1):
        rows.append({"raw_item_id": key, "status": status, "reason": reason,
                     "lifecycle_state": state, "lifecycle_reason": why,
                     "call_offset": offset, "call_count": len(tasks)})
        calls.extend({"provider": "openai", "task": task, "status": "completed"} for task in tasks)
        offset += len(tasks)
    assert offset == 22
    reserve = {"status": "processed", "materials": rows, "model_calls": 22, "packet_sizes": [5, 3]}
    report.update(processing_errors=errors, processed_raw_item_ids=[6, 9, 10],
                  batch_preselection={"status": "ranked", "submitted_count": 26},
                  lifecycle_fallback_ids=[6, 7, 8], deferred_audit_ids=[6],
                  extension_stop="errors", hosted_gpt_fallback=reserve)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert "settled_reserve" not in ready["queue_series"]
    gate = runtime.queue_cadence.can_recheck
    for target, key, wrong in (
        (rows[0], "lifecycle_reason", "other"), (rows[0], "reason", "other"),
        (rows[0], "status", "waiting"), (rows[0], "lifecycle_state", "processing"),
        (rows[0], "raw_item_id", 9), (rows[1], "call_offset", 7),
        (calls[12], "task", "rank"), (calls[13], "task", "rank"),
        (calls[-1], "status", "failed"), (reserve, "packet_sizes", [5, 2]),
    ):
        original = target[key]
        target[key] = wrong
        assert not gate(report, calls, None)
        target[key] = original
    reserve["omitted"] = {"8": "reserve_stopped"}
    assert not gate(report, calls, None)


@pytest.mark.parametrize("translation_blocked", [False, True])
def test_only_local_budget_stop_with_released_primary_retry_allows_other_topics(
    tmp_path, translation_blocked,
):
    # №22724. Вызов №25 остановлен до отправки, одна карточка требует перевода.
    report = _busy_report(119)
    errors = [{"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
               "error_phase": "http_error_5xx", "lifecycle_at_error": {
                   "attempts": 1, "fallback_attempts": 0, "state": "waiting",
                   "reason": "processing_error"}} for i in range(1, 6)]
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"}]
    calls.extend({"provider": "gemini", "status": "failed", "error_phase": "http_error_5xx",
                  "task": task} for task in (
                      "audit_rejection", "rank", "independent_facts", "rank", "rank", "rank"))
    review = ["independent_facts", "independent_facts", "independent_utility"]
    tasks = ["rank", "rank", "rank", "claims", "verify", "draft", "draft",
             *review, "repair_draft", *review, "repair_draft", *review,
             "rank", "rank", "claims", "claims", "verify", "draft"]
    assert len(tasks) == 24
    calls.extend({"provider": "openai", "task": task, "status": "completed"} for task in tasks)
    calls.append({"provider": "openai", "task": "independent_facts", "status": "failed"})
    held = "draft_requires_russian_translation"
    rows = [{"raw_item_id": 1, "status": "skipped", "reason": "ranking_rejected",
             "lifecycle_state": "blocked", "lifecycle_reason": "fallback_editorial_rejection",
             "call_offset": 0, "call_count": 1},
            {"raw_item_id": 2, "status": "human_review", "reason": held,
             "lifecycle_state": "waiting", "lifecycle_reason": held,
             "call_offset": 1, "call_count": 17},
            {"raw_item_id": 3, "status": "waiting", "reason": "cycle_budget_exhausted",
             "lifecycle_state": "waiting", "lifecycle_reason": "processing_error",
             "call_offset": 18, "call_count": 6, "retry_released": True}]
    if translation_blocked:
        # №23113. Прежнее решение о переводе уже закрыто контролем текста.
        rows[1].update(lifecycle_state="blocked", lifecycle_reason="draft_coverage_unsupported")
    reserve = {"status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
               "materials": rows, "model_calls": 24, "not_started_count": 6,
               "packet_sizes": [5, 4], "omitted": {
                   str(i): "reserve_stopped" for i in (4, 5, 6, 8, 9, 10)}}
    report.update(processing_errors=errors, processed_raw_item_ids=[6, 7],
                  batch_preselection={"status": "ranked", "submitted_count": 29},
                  lifecycle_fallback_ids=[1, 6, 8, 9, 10], deferred_audit_ids=[6],
                  extension_stop="errors", hosted_gpt_fallback=reserve)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert "settled_reserve" not in ready["queue_series"]
    gate = runtime.queue_cadence.can_recheck
    assert len(calls) == 32 and calls[-1]["status"] == "failed"
    assert not gate(report, calls[:-1], None)
    assert not gate(report, calls, {"reports": []})
    for target, key, wrong in (
        (rows[-1], "retry_released", False), (rows[-1], "lifecycle_state", "processing"),
        (rows[-1], "call_offset", 17), (rows[-1], "raw_item_id", 9),
        (rows[1], "reason", "other"), (calls[-1], "status", "completed"),
        (rows[1], "lifecycle_reason", "unconfirmed"), (rows[1], "lifecycle_state", "processing"),
        (calls[-1], "provider", "gemini"), (calls[-2], "status", "failed"),
        (reserve, "model_calls", 23), (reserve, "stop_reason", "time_budget"),
        (reserve, "omitted", {}), (errors[2]["lifecycle_at_error"], "fallback_attempts", 1),
    ):
        original = target[key]
        target[key] = wrong
        assert not gate(report, calls, None)
        target[key] = original
    assert not gate(report, [*calls[:-1], {**calls[-1], "error_phase": "http_error_5xx"}], None)


def test_budget_ends_after_errors_before_fresh_media():
    report = _busy_report(60)
    failures = [{"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
                 "error_phase": "http_error_5xx"} for i in range(1, 6)]
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"}]
    calls.extend({"provider": "gemini", "status": "failed", "task": "rank",
                  "error_phase": "http_error_5xx"} for _ in failures)
    rows = []
    for key in range(1, 6):
        rows.append({"raw_item_id": key, "call_count": 4, "call_offset": (key - 1) * 4,
                     "status": "human_review", "reason": "policy_requires_human_review",
                     "lifecycle_state": "blocked",
                     "lifecycle_reason": "separate_publication_approval_required"})
        calls.extend({"provider": "openai", "status": "completed", "task": task} for task in
                     ("rank", "claims", "verify", "draft"))
    reserve = {"status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
               "materials": rows, "model_calls": 20, "not_started_count": 3,
               "packet_sizes": [5, 3], "omitted": {str(i): "reserve_stopped" for i in (8, 9, 10)}}
    batch = {"status": "ranked", "submitted_count": 26, "full_review_ids": list(range(1, 11))}
    report.update(processing_errors=failures, processed_raw_item_ids=[6, 7],
                  batch_preselection=batch, lifecycle_fallback_ids=[8, 9, 10],
                  extension_stop="errors", error_media_tail_ids=[8, 9, 10],
                  error_media_tail_count=3, hosted_gpt_fallback=reserve)
    gate = runtime.queue_cadence.can_recheck
    assert gate(report, calls, None)
    for change in ({"error_media_tail_ids": [7, 9, 10]}, {"error_media_tail_count": 2},
                   {"batch_preselection": {**batch, "full_review_ids": list(range(2, 12))}},
                   {"extension_stop": "quota"}, {"processed_raw_item_ids": [1, 6]}):
        assert not gate({**report, **change}, calls, None)
    assert not gate(report, calls[:-1], None)


@pytest.mark.parametrize("failed_order", [True, False])
def test_recheck_for_other_topics_after_call_budget(tmp_path, failed_order):
    # №22580 и №22600. По пять первичных ошибок и 19 либо 21 успешный вызов GPT.
    report = _busy_report(60)
    failures = [{"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
                 "error_phase": "http_error_5xx", "lifecycle_at_error": {
                     "attempts": 1, "fallback_attempts": 0, "state": "waiting",
                     "reason": "processing_error"}} for i in range(1, 6)]
    batch = {"status": "ranked", "submitted_count": 29}
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"}]
    if failed_order:
        batch.update(status="fallback", error_stage="provider", error_type="GeminiWorkerError",
                     error_phase="http_error_5xx")
        calls[0].update(status="failed", error_phase="http_error_5xx")
    else:
        report["deferred_audit_ids"] = [6]
        calls.append({"provider": "gemini", "status": "failed", "task": "audit_rejection",
                      "error_phase": "http_error_5xx"})
    calls.append({"provider": "gemini", "status": "completed", "task": "rank"})
    calls.extend({"provider": "gemini", "status": "failed", "task": "rank",
                  "error_phase": "http_error_5xx"} for _ in failures)
    sizes = [10, 9] if failed_order else [7, 7, 7]
    left = [3, 4, 5, 6, 9] if failed_order else [4, 5, 6]
    rows = []
    for key, size in enumerate(sizes, 1):
        rows.append({"raw_item_id": key, "call_count": size, "call_offset": sum(sizes[:key-1]),
                     "status": "human_review", "reason": "policy_requires_human_review",
                     "lifecycle_state": "blocked",
                     "lifecycle_reason": "separate_publication_approval_required"})
        calls.extend({"provider": "openai", "status": "completed", "task": task} for task in
                     ["rank", "claims", "verify", "draft"] + ["independent_facts"] * (size - 4))
    reserve = {"status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
               "materials": rows, "model_calls": sum(sizes), "not_started_count": len(left),
               "packet_sizes": [5, 2 if failed_order else 1],
               "omitted": {str(i): "reserve_stopped" for i in left}}
    report.update(processing_errors=failures, processed_raw_item_ids=[6, 7, 8],
                  batch_preselection=batch, lifecycle_fallback_ids=[6, 9] if failed_order else [6],
                  hosted_gpt_fallback=reserve)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert ready["queue_series"]["kind"] == "recheck"
    assert not runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=calls,
                                       quota=None)[0]
    gate = runtime.queue_cadence.can_recheck
    for change in ({"stop_reason": "time_budget"}, {"stop_reason": "provider_unavailable"},
                   {"omitted": {**reserve["omitted"], "4": "validation_or_claim"}},
                   {"omitted": {**reserve["omitted"], "1": "reserve_stopped"}},
                   {"packet_sizes": [5]}, {"not_started_count": 2}, {"not_started_count": True}):
        assert not gate({**report, "hosted_gpt_fallback": {**reserve, **change}}, calls, None)
    for change in ({"quota_deferred_count": 1}, {"deferred_audit_ids": [7]},
                   {"lifecycle_fallback_ids": [7]}, {"processed_raw_item_ids": [4]},
                   {"first_attempts": {"started": 0}}, {"processing_errors": failures[:-1]}):
        assert not gate({**report, **change}, calls, None)
    assert not gate(report, calls[:-1], None)
    assert not gate(report, [*calls[:-1], {**calls[-1], "status": "failed"}], None)
    assert not gate(report, [{**calls[0], "error_phase": "http_error_429"}, *calls[1:]], None)
    rows[0]["call_offset"] = 1
    assert not gate(report, calls, None)
    rows[0]["call_offset"] = 0
    failures[-1]["lifecycle_at_error"]["state"] = "processing"
    assert not gate(report, calls, None)


@pytest.mark.parametrize("stage", ["batch_preselect", "rank", "reserve"])
def test_continue_after_one_proven_recheck_recovery(tmp_path, stage):
    full = datetime.now(UTC)
    started = full + timedelta(minutes=11)
    report = _busy_report(25)
    report.update(queue_only=True, queue_first=True, scope_limited=True,
                  processed_raw_item_ids=list(range(1, 9)), first_attempts={"started": 8},
                  batch_preselection={"status": "ranked", "submitted_count": 10})
    calls = [{"provider": "gemini", "status": "completed", "model": "same", "task": task}
             for task in ["batch_preselect", *(["rank"] * 8)]]
    index = 0 if stage == "batch_preselect" else 1
    failure = {**calls[index], "status": "failed", "error_phase": "http_error_5xx",
               "duration_seconds": 1.0, "occurred_at": started.isoformat()}
    success = calls[index]
    success["occurred_at"] = (started + timedelta(seconds=2)).isoformat()
    calls.insert(index, failure)
    if stage == "batch_preselect":
        report["batch_preselection"]["retry_reason"] = "http_error_5xx"
    elif stage == "rank":
        report["recovered_rank_at"] = started.isoformat()
    else:
        report["processed_raw_item_ids"].remove(1)
        report["processing_errors"] = [{"raw_item_id": 1, "scope": "gemini_5xx",
            "error_type": "GeminiWorkerError", "error_phase": "http_error_5xx",
            "call_started_at": started.isoformat()}]
        report["hosted_gpt_fallback"] = {
            "status": "processed", "model_calls": 1, "materials": [{
                "raw_item_id": 1, "status": "skipped", "reason": "ranking_rejected",
                "lifecycle_state": "blocked", "call_offset": 0, "call_count": 1,
                "lifecycle_reason": "fallback_editorial_rejection"}]}
        calls.pop()
        calls.append({"provider": "openai", "task": "rank", "status": "completed"})

    def schedule(trace):
        ready = {"last_editorial_at": full.isoformat(),
                 "finished_at": (full + timedelta(minutes=14)).isoformat(),
                 "queue_series": {"kind": "recheck", "done": 0, "full": full.isoformat()}}
        (tmp_path / "server-report.json").write_text(json.dumps(report))
        return runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=trace, quota=None)

    assert schedule(calls) == (True, "queue_after_recovery")
    assert calls[index] == failure and failure["status"] == "failed"
    assert not schedule([*calls, failure])[0]
    for target, key, wrong in ((failure, "error_phase", "http_error_429"),
                               (success, "model", "different"), (success, "task", "draft"),
                               (success, "occurred_at", started.isoformat())):
        previous = target[key]
        target[key] = wrong
        assert not schedule(calls)[0]
        target[key] = previous
    if stage == "batch_preselect":
        report["batch_preselection"].pop("retry_reason")
    elif stage == "rank":
        report.pop("recovered_rank_at")
    else:
        report["hosted_gpt_fallback"]["materials"][0]["raw_item_id"] = 2
    assert not schedule(calls)[0]


def _reserve_stop():
    # №22491. Десять предложений, четыре решения, для пятого не хватает вызовов.
    calls = [{"provider": "gemini", "status": "failed", "error_phase": "http_error_429",
              "task": "batch_preselect", "quota": {"retry_seconds": 55}}]
    rows = []
    for i, size in enumerate((1, 4, 13, 1), 1):
        rows.append({"raw_item_id": i, "status": "human_review", "lifecycle_state": "blocked",
                     "lifecycle_reason": "separate_publication_approval_required",
                     "call_offset": len(calls) - 1, "call_count": size})
        calls.extend({"provider": "openai", "status": "completed", "task": task}
                     for task in ["rank", *(["claims"] * (size - 1))])
    rows[-1].update(status="skipped", reason="ranking_rejected",
                    lifecycle_reason="fallback_editorial_rejection")
    report = _busy_report(2)
    report.update(processed_raw_item_ids=[], quota_deferred_count=10, quota_fallback_count=10,
                  quota_fallback_ids=list(range(1, 11)), first_attempts={"started": 0},
                  batch_preselection={"status": "fallback", "error_phase": "http_error_429",
                                      "error_type": "GeminiWorkerError", "error_stage": "provider"},
                  hosted_gpt_fallback={
                      "status": "budget_or_provider_unavailable", "model_calls": 19,
                      "stop_reason": "call_budget", "materials": rows,
                      "packet_sizes": [5, 5], "not_started_count": 6,
                      "omitted": {str(i): "reserve_stopped" for i in range(5, 11)}})
    return report, calls


def test_separate_reserve_once_after_intake(context, tmp_path, monkeypatch, capsys):
    store, _ = context
    clock = [datetime.now(UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(runtime, "datetime", Clock)
    report, calls = _reserve_stop()
    commands = _queue_worker(monkeypatch, report, calls)
    assert execute(context, tmp_path / "full", monkeypatch, mode="auto") == 0
    assert store.state["queue_series"]["kind"] == "reserve"
    clock[0] += timedelta(minutes=5)
    assert execute(context, tmp_path / "intake", monkeypatch, mode="auto") == 0
    assert commands[-1][2].endswith("intake_batch")
    clock[0] += timedelta(minutes=5)
    assert execute(context, tmp_path / "reserve", monkeypatch, mode="auto") == 0
    cmd = commands[-1]
    assert cmd[cmd.index("--queue-only"):] == [
        "--queue-only", "--queue-reserve", "213", "5", "6", "7", "8", "9", "10"]
    assert not store.state["queue_pass_pending"] and "queue_series" not in store.state
    assert '"reserve_only_count": 6' in capsys.readouterr().out


def test_recheck_with_closed_citation_failures_moves_to_other_media(tmp_path):
    # №23157. Из десяти тем три прерваны на разных этапах. Все три закрыты
    # резервом после повторной проверки цитат. Следующая десятка не пересекается.
    full = datetime.now(UTC)
    report = _busy_report(41)
    errors = [{"raw_item_id": i, "scope": "gemini_5xx", "error_type": "GeminiWorkerError",
               "error_phase": "http_error_5xx"} for i in (1, 3, 8)]
    rows = [{"raw_item_id": e["raw_item_id"], "status": "blocked",
             "reason": "ungrounded_citation", "lifecycle_state": "blocked",
             "lifecycle_reason": "fallback_editorial_rejection",
             "call_offset": i * 3, "call_count": 3} for i, e in enumerate(errors)]
    report.update(queue_only=True, queue_first=True, scope_limited=True, recheck_source_id=212,
        recheck_spare_ids=list(range(11, 21)), first_attempts={"started": 10},
        batch_preselection={"status": "ranked", "full_review_ids": list(range(1, 11))},
        processed_raw_item_ids=[2, 4, 5, 6, 7, 9, 10], processing_errors=errors,
        hosted_gpt_fallback={"status": "processed", "packet_sizes": [3], "model_calls": 9,
                             "materials": rows})
    tasks = ("batch_preselect rank claims! rank claims verify draft rank claims verify draft "
             "independent_facts! rank rank rank rank rank! rank rank").split()
    calls = [{"provider": "gemini", "task": task.rstrip("!"), **(
        {"status": "failed", "error_phase": "http_error_5xx"} if task.endswith("!")
        else {"status": "completed"})} for task in tasks]
    calls.extend({"provider": "openai", "task": task, "status": "completed"}
                 for task in ["rank", "claims", "claims"] * 3)
    state = {"last_editorial_at": full.isoformat(),
             "finished_at": (full + timedelta(minutes=15)).isoformat(),
             "queue_series": {"kind": "recheck", "done": 0, "full": full.isoformat()}}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert runtime._schedule_queue(state, tmp_path, queue_only=True, calls=calls, quota=None) == (
        True, "reserve_after_recheck")
    assert state["queue_series"]["target"] == [213, *range(11, 21)]
    for obj, key, wrong in (
        (calls[2], "error_phase", "http_error_429"), (calls[11], "task", "audit_rejection"),
        (calls[-1], "task", "verify"), (calls[-1], "status", "failed"),
        (rows[0], "lifecycle_state", "waiting"), (rows[1], "reason", "other"),
        (rows[2], "lifecycle_reason", "attempt_budget_exhausted"),
        (rows[1], "call_offset", 2), (rows[1], "raw_item_id", 11),
    ):
        original = obj[key]
        obj[key] = wrong
        assert not runtime.queue_cadence.verified_recheck_spares(report, calls)
        obj[key] = original


def test_last_reserve_handles_late_actions_start_after_timely_intake():
    # №24731. Приём прошёл на 22-й минуте, следующее задание опоздало на 25 секунд.
    full = datetime(2026, 12, 19, 18, 15, 7, tzinfo=UTC)
    series = dict(kind="reserve_after_recheck", done=1, full=full.isoformat(),
                  last=(full + timedelta(minutes=16, seconds=9)).isoformat(),
                  target=[24731, *range(1, 11)])
    intake = full + timedelta(minutes=21, seconds=45)
    now = full + timedelta(minutes=25, seconds=25)
    due = runtime.queue_cadence.series_due
    assert due(series, full, intake, now)
    recent = full + timedelta(minutes=22)
    assert due(series, full, recent, full + timedelta(minutes=26) - timedelta(microseconds=1))
    assert not due(series, full, recent, full + timedelta(minutes=26))
    assert due(series, full, now - timedelta(minutes=4), now)
    assert not due(series, full, now - timedelta(minutes=4, seconds=1), now)
    assert not due(series, full, full + timedelta(minutes=25), now)
    assert not due(series, full, full + timedelta(minutes=15), now)
    for change in (dict(kind="urgent_after_recheck"), dict(kind="large_after_recheck"),
                   dict(kind="reserve", done=0), dict(kind="after_recheck"), dict(done=2),
                   dict(target=[24731, 1, 1]), dict(target=[]), dict(last=intake.isoformat()),
                   dict(last=(full + timedelta(minutes=18)).isoformat())):
        assert not due({**series, **change}, full, intake, now)


@pytest.mark.parametrize("elapsed", [timedelta(minutes=23), timedelta(minutes=25, seconds=25)])
def test_reserve_after_recheck_never_runs_another_probe(context, tmp_path, monkeypatch, elapsed):
    store, _ = context
    now = datetime.now(UTC)
    full = (now - elapsed).isoformat()
    series = {"kind": "reserve_after_recheck", "done": 1, "full": full,
              "last": (now - timedelta(minutes=8)).isoformat(), "target": [301, 71, 74]}
    store.state.update(last_editorial_at=full, queue_series=series, queue_pass_pending=True,
                       last_intake_ok_at=(now - timedelta(minutes=3)).isoformat())
    report, calls = _reserve_stop()
    commands = _queue_worker(monkeypatch, report, calls)
    assert execute(context, tmp_path / "reserve", monkeypatch, mode="auto") == 0
    cmd = commands[-1]
    assert cmd[cmd.index("--queue-only"):] == [
        "--queue-only", "--queue-reserve", "301", "71", "74"]
    assert not store.state["queue_pass_pending"] and "queue_series" not in store.state
    assert store.state["last_editorial_at"] == full


def test_completed_quota_group_can_drain_one_older_group(tmp_path):
    # №22513. Весь новый пакет обработан. Работать можно только со старыми темами.
    report, calls = _reserve_stop()
    report.update(quota_fallback_ids=[1, 2, 3, 4], quota_fallback_count=4,
                  quota_deferred_count=4, prior_quota_media_ids=[13, 11, 12])
    hosted = report["hosted_gpt_fallback"]
    hosted.update(status="processed", packet_sizes=[4])
    for key in ("stop_reason", "omitted", "not_started_count"):
        del hosted[key]
    held = hosted["materials"][0]
    held.update(reason="selection_ungrounded_evidence", lifecycle_state="waiting",
                lifecycle_reason="selection_ungrounded_evidence")
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "reserve_prior_media")
    assert ready["queue_series"]["target"] == [213, 13, 11, 12]
    target = runtime.queue_cadence.reserve_target
    for prior in ([], [1], [True], [11, 11], [13, 4], list(range(20, 31))):
        assert target({**report, "prior_quota_media_ids": prior}, calls) is None
    for change in ({"stop_reason": "time_budget"}, {"omitted": {"1": "not_claimed"}},
                   {"status": "provider_quota_exceeded"}, {"not_started_count": 1}):
        assert target({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls) is None
    held["status"] = "failed"
    assert target(report, calls) is None


def test_stop_after_first_rank_requires_decision_on_failed_material(tmp_path):
    # №22499. Оценка первой темы после успешного сравнения, пять других решений.
    report, _ = _reserve_stop()
    error = {"raw_item_id": 1, "error_type": "GeminiWorkerError",
             "error_phase": "http_error_429", "lifecycle_at_error": {
                 "attempts": 1, "fallback_attempts": 0, "audit_attempts": 0,
                 "state": "waiting", "reason": "processing_error"}}
    report.update(processing_errors=[error], quota_fallback_ids=list(range(2, 11)),
                  quota_deferred_count=9, quota_fallback_count=9, first_attempts={"started": 1},
                  batch_preselection={"status": "ranked", "submitted_count": 14})
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"},
             {"provider": "gemini", "task": "rank", "status": "failed",
              "error_phase": "http_error_429"}]
    rows = []
    for i, size in enumerate((4, 4, 1, 5, 4, 1), 1):
        row = {"raw_item_id": i, "call_count": size, "call_offset": len(calls) - 2,
               "status": "human_review", "reason": "policy_requires_human_review",
               "lifecycle_state": "waiting",
               "lifecycle_reason": "waiting_for_owner_review_preparation"}
        if i == 1:
            row.update(lifecycle_state="blocked",
                       lifecycle_reason="separate_publication_approval_required")
        if size == 1:
            row.update(status="skipped", reason="ranking_rejected", lifecycle_state="blocked",
                       lifecycle_reason="fallback_editorial_rejection")
        rows.append(row)
        tasks = ["rank"] if size == 1 else ["rank", *(["claims"] * (size - 3)), "verify", "draft"]
        calls.extend({"provider": "openai", "task": t, "status": "completed"} for t in tasks)
    report["hosted_gpt_fallback"].update(materials=rows, not_started_count=4,
        omitted={str(i): "reserve_stopped" for i in range(7, 11)})
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota={"retry_seconds": 55}) == (True, "reserve_call_budget")
    assert ready["queue_series"]["target"] == [213, 7, 8, 9, 10]
    target = runtime.queue_cadence.reserve_target
    for change in ({"raw_item_id": 11}, {"raw_item_id": 2}, {"error_phase": "http_error_5xx"},
                   {"lifecycle_at_error": {**error["lifecycle_at_error"], "attempts": 2}}):
        assert target({**report, "processing_errors": [{**error, **change}]}, calls) is None
    assert target(report, [calls[0], {**calls[1], "task": "claims"}, *calls[2:]]) is None
    assert target(report, [calls[0], *calls]) is None
    rows[0]["status"] = "waiting"
    assert target(report, calls) is None


def test_one_late_reserve_item_allows_only_new_media_after_5xx(tmp_path):
    # №24114. Семь первичных решений, два ответа резерва, один пропуск до захвата.
    report = _busy_report(33)
    batch = dict(status="ranked", full_review_ids=list(range(1, 11)),
                 selected_ids=list(range(2, 11)), deferred_ids=list(range(11, 31)),
                 submitted_count=29)
    before = dict(attempts=1, fallback_attempts=0, audit_attempts=0,
                  state="waiting", reason="processing_error")
    errors = [dict(raw_item_id=i, scope="gemini_5xx", error_type="GeminiWorkerError",
                   error_phase="http_error_5xx", lifecycle_at_error=before) for i in range(1, 4)]
    rows = [
        dict(raw_item_id=2, status="ready", reason="package_independently_reviewed",
             lifecycle_state="ready", lifecycle_reason="reviewed_ready",
             call_offset=0, call_count=6),
        dict(raw_item_id=3, status="human_review", reason="package_requires_review",
             lifecycle_state="blocked", lifecycle_reason="separate_publication_approval_required",
             call_offset=6, call_count=6),
    ]
    hosted = dict(status="processed", model_calls=12, materials=rows, packet_sizes=[2],
                  omitted={"1": "deadline"})
    report.update(processing_errors=errors, processed_raw_item_ids=list(range(4, 11)),
                  batch_preselection=batch, first_attempts={"started": 10},
                  hosted_gpt_fallback=hosted)
    calls = [dict(provider="gemini", task="batch_preselect", status="completed")]
    calls.extend(dict(provider="gemini", task="rank", status="failed", error_phase="http_error_5xx")
                 for _ in errors)
    calls.extend(dict(provider="gemini", task="rank", status="completed") for _ in range(7))
    calls.extend(dict(provider="openai", task=task, status="completed") for task in (
        "rank", "claims", "verify", "draft", "independent_facts", "independent_utility") * 2)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    state = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(state, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "primary_probe_after_reserve_stop")
    assert state["queue_series"]["kind"] == "primary_probe"
    assert not runtime._schedule_queue({}, tmp_path, queue_only=False, calls=calls, quota={})[0]
    for obj, key, wrong in (
        (before, "attempts", 2), (before, "state", "blocked"), (hosted, "packet_sizes", [3]),
        (hosted, "omitted", {"2": "deadline"}), (hosted, "omitted", {"1": "not_pending"}),
        (hosted, "omitted", {"1": "deadline", "4": "deadline"}), (rows[1], "call_offset", 5),
        (rows[0], "lifecycle_state", "waiting"), (batch, "deferred_ids", [1] + list(range(12, 31))),
        (calls[-1], "status", "failed"), (calls[1], "error_phase", "http_error_429"),
    ):
        original = obj[key]
        obj[key] = wrong
        assert not runtime.queue_cadence.primary_probe_after_stop(report, calls)
        obj[key] = original


def test_quota_budget_mid_item_resumes_only_verified_untouched_tail(tmp_path):
    # №24097. Третья тема уже возвращена в ожидание. Допустимы только остальные семь.
    report, _ = _reserve_stop()
    error = {"raw_item_id": 1, "error_type": "GeminiWorkerError",
             "error_phase": "http_error_429", "lifecycle_at_error": {
                 "attempts": 1, "fallback_attempts": 0, "audit_attempts": 0,
                 "state": "waiting", "reason": "processing_error"}}
    report.update(processing_errors=[error], quota_fallback_ids=list(range(2, 11)),
                  quota_deferred_count=9, quota_fallback_count=9, first_attempts={"started": 1},
                  batch_preselection={"status": "ranked", "submitted_count": 19})
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"},
             {"provider": "gemini", "task": "rank", "status": "failed",
              "error_phase": "http_error_429"}]
    rows = [
        dict(status="ready", reason="package_independently_reviewed", lifecycle_state="ready",
             lifecycle_reason="reviewed_ready"),
        dict(status="human_review", reason="policy_requires_human_review",
             lifecycle_state="blocked", lifecycle_reason="separate_publication_approval_required"),
        dict(status="waiting", reason="cycle_budget_exhausted", lifecycle_state="waiting",
             lifecycle_reason="primary_quota_cooldown", retry_released=True),
    ]
    for key, row in enumerate(rows, 1):
        row.update(raw_item_id=key, call_count=8, call_offset=(key-1)*8)
        calls.extend({"provider": "openai", "task": task, "status": "completed"} for task in (
            "rank", "claims", "verify", "draft", "independent_facts", "independent_utility",
            "repair_draft", "independent_facts"))
    calls.append({"provider": "openai", "task": "independent_utility", "status": "failed"})
    hosted = report["hosted_gpt_fallback"]
    hosted.update(model_calls=24, materials=rows, not_started_count=7,
                  omitted={str(i): "reserve_stopped" for i in range(4, 11)})
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    state = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(state, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "reserve_call_budget")
    assert state["queue_series"]["target"] == [report["run_id"], *range(4, 11)]
    target = runtime.queue_cadence.reserve_target
    for change in ({"retry_released": False}, {"call_offset": 0}, {"raw_item_id": 1},
                   {"lifecycle_reason": "processing_error"}, {"lifecycle_state": "blocked"}):
        altered = {**hosted, "materials": [*rows[:2], {**rows[-1], **change}]}
        assert target({**report, "hosted_gpt_fallback": altered}, calls) is None
    for change in ({"task": "rank"}, {"error_phase": "http_error_429"}, {"status": "completed"}):
        assert not target(report, [*calls[:-1], {**calls[-1], **change}])
    for change in ({"queue_only": True}, {"quota_deferred_count": 8},
                   {"lifecycle_fallback_ids": [1]}):
        assert not target({**report, **change}, calls)
    for change in ({"packet_sizes": [5, 4]}, {"omitted": {}}, {"stop_reason": "time_budget"}):
        assert not target({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls)
    assert not target(report, calls[:-1])


def test_quota_budget_resumes_only_open_tail_after_deadline(tmp_path, capsys):
    # №23000. Сравнение и 429 на оценке. Шесть ответов, два близких срока
    # в ходе работы и две темы, до которых не дошли из-за лимита.
    report, _ = _reserve_stop()
    error = {"raw_item_id": 1, "error_type": "GeminiWorkerError",
             "error_phase": "http_error_429", "lifecycle_at_error": {
                 "attempts": 1, "fallback_attempts": 0, "audit_attempts": 0,
                 "state": "waiting", "reason": "processing_error"}}
    report.update(processing_errors=[error], quota_fallback_ids=list(range(2, 11)),
                  quota_deferred_count=9, quota_fallback_count=9, first_attempts={"started": 1},
                  batch_preselection={"status": "ranked", "submitted_count": 22})
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"},
             {"provider": "gemini", "task": "rank", "status": "failed",
              "error_phase": "http_error_429"}]
    rows = []
    for key, tasks in (
        (1, ["rank"]), (2, ["rank"]),
        (3, ["rank", "rank", "claims", "claims", "verify", "draft", "draft",
             "independent_facts", "independent_utility", "repair_draft",
             "independent_facts", "independent_utility"]),
        (6, ["rank"]), (7, ["rank"]), (8, ["rank", "rank", "claims", "verify", "draft"]),
    ):
        row = {"raw_item_id": key, "call_offset": len(calls) - 2, "call_count": len(tasks),
               "status": "skipped", "reason": "ranking_rejected", "lifecycle_state": "blocked",
               "lifecycle_reason": "fallback_editorial_rejection"}
        if key == 3:
            row.update(status="ready", reason="package_independently_reviewed",
                       lifecycle_state="ready", lifecycle_reason="reviewed_ready")
        elif key == 8:
            row.update(status="human_review", reason="policy_requires_human_review",
                       lifecycle_state="waiting",
                       lifecycle_reason="waiting_for_owner_review_preparation")
        rows.append(row)
        calls.extend({"provider": "openai", "task": task, "status": "completed"} for task in tasks)
    skipped = {"4": "deadline", "5": "deadline", "9": "reserve_stopped", "10": "reserve_stopped"}
    hosted = report["hosted_gpt_fallback"]
    hosted.update(materials=rows, model_calls=21, not_started_count=2, omitted=skipped)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota={"retry_seconds": 55}) == (True, "reserve_call_budget")
    assert ready["queue_series"]["target"] == [213, 9, 10]
    runtime._report_hosted_gpt(tmp_path)
    summary = json.loads(capsys.readouterr().out)["hosted_gpt_fallback"]
    assert summary["quota_omitted_counts"] == {"deadline": 2, "reserve_stopped": 2}
    assert summary["quota_matched_count"] == 5
    target = runtime.queue_cadence.reserve_target
    for change in ({"not_started_count": 4}, {"packet_sizes": [5, 3]},
                   {"omitted": {**skipped, "11": "deadline"}},
                   {"omitted": {**skipped, "1": "deadline"}},
                   {"omitted": {**skipped, "4": "validation_or_claim"}},
                   {"omitted": {**skipped, "4": "not_claimed"}},
                   {"omitted": {**skipped, "4": "reserve_stopped"}},
                   {"stop_reason": "time_budget"}):
        assert target({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls) is None
    assert target(report, calls[:-1]) is None
    assert target({**report, "quota_deferred_count": 8}, calls) is None
    assert target({**report, "queue_only": True}, calls) is None


def test_quota_omission_counters_hide_unknown_codes_and_unrelated_items(tmp_path, capsys):
    (tmp_path / "server-report.json").write_text(json.dumps({
        "quota_fallback_ids": [12111, 12112, 12113],
        "hosted_gpt_fallback": {
            "status": "processed", "materials": [],
            "omitted": {"12111": "PRIVATE", "12112": "validation_or_claim",
                        "12113": "deadline", "12114": "deadline"},
        },
    }))
    runtime._report_hosted_gpt(tmp_path)
    summary = json.loads(capsys.readouterr().out)["hosted_gpt_fallback"]
    assert summary["quota_omitted_counts"] == {"validation_or_claim": 1, "deadline": 1}
    assert "PRIVATE" not in str(summary) and "1211" not in str(summary)


def test_reserve_requires_complete_call_and_outcome_evidence():
    report, calls = _reserve_stop()
    target = runtime.queue_cadence.reserve_target
    assert target(report, calls) == [213, 5, 6, 7, 8, 9, 10]
    hosted = report["hosted_gpt_fallback"]
    rows = hosted["materials"]
    for change in ({"stop_reason": "time_budget"}, {"status": "provider_unavailable"},
                   {"model_calls": 18}, {"not_started_count": 5}, {"omitted": {}},
                   {"omitted": {**hosted["omitted"], "6": "validation_or_claim"}},
                   {"materials": [*rows[:-1], {**rows[-1], "status": "waiting"}]},
                   {"materials": [*rows[:-1], {**rows[-1], "call_offset": 0}]}):
        assert target({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls) is None
    for change in ({"queue_only": True}, {"scope_limited": True}, {"processing_errors": [{}]},
                   {"quota_fallback_ids": [1] * 10}, {"run_id": False}):
        assert target({**report, **change}, calls) is None
    assert target(report, calls[1:]) is None
    assert target(report, [*calls[:-1], {**calls[-1], "status": "failed"}]) is None


def _fresh_reserve_result():
    # №23826. Шесть отказов, два согласования, одно изменение источника.
    # На десятую тему в бюджете не хватило вызовов. Порядок взят из журнала.
    full = datetime.now(UTC)
    series = {"kind": "reserve", "done": 0, "last": full.isoformat(), "full": full.isoformat(),
              "large_outage": True, "target": [100, *range(1, 11)]}
    calls = []
    rows = []
    for i, size in enumerate([1, 5, 1, 1, 1, 1, 2, 4, 5], 1):
        row = {"raw_item_id": i, "call_count": size, "call_offset": len(calls)}
        if i in (2, 8):
            tasks = ["rank", "claims", "verify", "draft"] + ["draft"] * (size - 4)
            row.update(status="human_review", reason="policy_requires_human_review",
                       lifecycle_state="waiting",
                       lifecycle_reason="waiting_for_owner_review_preparation")
        elif i == 9:
            tasks = ["rank", "claims", "claims", "verify", "draft"]
            row.update(status="failed", failure_step="prepare", error_type="ReviewEvidenceChanged",
                       lifecycle_state="blocked", lifecycle_reason="fallback_attempt_failed")
        else:
            tasks = ["rank"] * size
            row.update(status="skipped", reason="ranking_rejected", lifecycle_state="blocked",
                       lifecycle_reason="fallback_editorial_rejection")
        rows.append(row)
        calls.extend({"provider": "openai", "task": task, "status": "completed"} for task in tasks)
    packet = {"status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
              "packet_sizes": [5, 5], "materials": rows, "model_calls": 21,
              "not_started_count": 1, "omitted": {"10": "reserve_stopped"}}
    report = {"run_id": 110, "status": "PRIMARY_PARTIAL", "queue_only": True,
              "reserve_from_outage": True, "processing_errors": [], "processed_raw_item_ids": [],
              "lifecycle_fallback_ids": list(range(1, 11)), "hosted_gpt_fallback": packet}
    return full, series, report, calls


def test_probe_after_recovered_gemini_and_local_checks(tmp_path):
    # №24697. По журналу воспроизводим исходы, интервалы вызовов моделируем.
    full = datetime.now(UTC)
    series = dict(kind="backlog", done=0, last=full.isoformat(), full=full.isoformat())
    snapshot = dict(attempts=1, fallback_attempts=0, audit_attempts=0,
                    state="waiting", reason="processing_error")
    errors = [
        dict(raw_item_id=2, error_type="StructuredOutputError", scope="material_format"),
        dict(raw_item_id=6, error_type="GeminiWorkerError", scope="gemini_5xx",
             error_phase="http_error_5xx", call_started_at=full.isoformat()),
        dict(raw_item_id=9, error_type="ReviewEvidenceChanged", scope="evidence_changed"),
    ]
    rows = [{**errors[0], "call_offset": 0, "call_count": 3, "error_stage": "verify"},
            {**errors[2], "raw_item_id": 6, "call_offset": 3, "call_count": 5}]
    for row in rows:
        row.update(status="failed", failure_step="prepare", lifecycle_state="blocked",
                   lifecycle_reason="fallback_attempt_failed")
    for error in errors:
        error["lifecycle_at_error"] = dict(snapshot)
    report = _busy_report(70)
    report.update(queue_first=True, queue_only=True, processing_errors=errors,
                  first_attempts={"started": 10}, processed_raw_item_ids=[1, 3, 4, 5, 7, 8, 10],
                  batch_preselection=dict(status="ranked", submitted_count=29, protected_ids=[1],
                      full_review_ids=list(range(1, 11)), selected_ids=list(range(2, 11)),
                      deferred_ids=list(range(11, 31))),
                  hosted_gpt_fallback=dict(status="processed", packet_sizes=[2],
                                           model_calls=8, materials=rows))
    ok = dict(provider="gemini", model="test", status="completed", task="rank")
    calls = [{**ok, "task": "batch_preselect"}, *[ok] * 5,
             {**ok, "status": "failed", "duration_seconds": 1.5,
              "occurred_at": full.isoformat(), "error_phase": "http_error_5xx"},
             {**ok, "occurred_at": (full + timedelta(seconds=2)).isoformat()}, *[ok] * 3]
    calls.extend(dict(task=t, provider="openai", status="completed") for t in
                 ("rank", "claims", "verify", "rank", "claims", "claims", "verify", "draft"))

    def schedule(data=report, timeline=calls, quota=None, state=series, elapsed=12):
        ready = {"last_editorial_at": full.isoformat(), "queue_series": state,
                 "finished_at": (full + timedelta(minutes=elapsed)).isoformat()}
        (tmp_path / "server-report.json").write_text(json.dumps(data))
        pending, why = runtime._schedule_queue(ready, tmp_path, queue_only=True,
                                               calls=timeline, quota=quota)
        if pending:
            assert why == "primary_probe_after_validation"
            assert ready["queue_series"] == dict(kind="probe_after_reserve", done=1,
                                                 full=series["full"], last=ready["finished_at"])
            assert not schedule(state=ready["queue_series"])
        return pending

    assert schedule()
    assert not schedule(quota={"cooldown": 4})
    assert not schedule(elapsed=18)
    assert not schedule(state={**series, "isolated": True})
    assert not schedule(state={**series, "done": 1})
    for change in ({"queue_first": False}, {"remaining_eligible_count": 19},
                   {"processed_raw_item_ids": [1, 2, 4, 5, 7, 8, 10]}, {"quota_deferred_count": 1}):
        assert not schedule(data={**report, **change})
    for i, change in ((7, {"task": "verify"}), (7, {"occurred_at": full.isoformat()}),
                      (3, {"status": "failed"}), (-1, {"status": "failed"}),
                      (-1, {"task": "verify"})):
        modified = copy.deepcopy(calls)
        modified[i] = {**modified[i], **change}
        assert not schedule(timeline=modified)
    for change in ({"call_offset": 1}, {"failure_step": "commit"}, {"error_stage": "draft"},
                   {"lifecycle_reason": "claim_lost"}, {"raw_item_id": 8},
                   {"lifecycle_state": "waiting"}, {"error_type": "OpenAIReserveError"}):
        modified_report = copy.deepcopy(report)
        modified_report["hosted_gpt_fallback"]["materials"][0].update(change)
        assert not schedule(data=modified_report)
    errors[2]["lifecycle_at_error"]["attempts"] = 2
    assert not schedule()


def test_large_queue_returns_to_gemini_after_fresh_reserve(context, tmp_path, monkeypatch):
    full, series, report, calls = _fresh_reserve_result()
    store, _ = context
    ready = {"last_editorial_at": full.isoformat(), "queue_series": series,
             "finished_at": (full + timedelta(minutes=9)).isoformat()}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    for changed, quota in (({"finished_at": (full + timedelta(minutes=18)).isoformat()}, None),
                           ({}, {"cooldown": 10})):
        assert not runtime._schedule_queue({**ready, **changed}, tmp_path, queue_only=True,
                                           calls=calls, quota=quota)[0]
    assert runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=calls, quota=None) == (
        True, "primary_probe_after_fresh_reserve")
    store.state.update(ready, queue_pass_pending=True)
    current = full + timedelta(minutes=14)
    assert not runtime.queue_pass_due(store.state, current)
    store.state["last_intake_ok_at"] = (full + timedelta(minutes=11)).isoformat()
    assert not runtime.queue_pass_due(store.state, full + timedelta(minutes=12))
    assert not runtime.queue_pass_due(store.state, full + timedelta(minutes=22))
    assert runtime.queue_pass_due(store.state, current)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current

    monkeypatch.setattr(runtime, "datetime", Clock)
    commands = _queue_worker(monkeypatch, _busy_report(60), [])
    child = runtime.run_child

    def observe(command, environment):
        assert "OPENAI_API_KEY" not in environment
        return child(command, environment)

    monkeypatch.setattr(runtime, "run_child", observe)
    env = {"ACTIONS_CUTOVER_CONFIRMED": "true", "GITHUB_REPOSITORY": runtime.REPO,
           "GITHUB_REF": "refs/heads/main", "GH_STATE_TOKEN": "SECRET", "OPENAI_API_KEY": "fake"}
    assert execute(context, tmp_path / "probe", monkeypatch, mode="auto", environment=env) == 0
    assert {"--queue-only", "--queue-first", "--queue-check"} <= set(commands[-1])
    assert "--queue-reserve" not in commands[-1] and "--queue-prior-calls" not in commands[-1]
    assert not store.state["queue_pass_pending"] and "queue_series" not in store.state


def test_fresh_reserve_keeps_evidence_review_and_continues_other_media(tmp_path):
    # №24690. Реконструкция по девяти исходам, 22 вызова, один остаток.
    full, series, report, _ = _fresh_reserve_result()
    packet = report["hosted_gpt_fallback"]
    rows = packet["materials"]
    calls = []
    for i, size in enumerate([1, 1, 2, 5, 1, 4, 1, 2, 5]):
        row = {"raw_item_id": i + 1, "call_count": size, "call_offset": len(calls)}
        if i in (3, 5, 8):
            tasks = ["rank", "claims", "verify", "draft"] + ["draft"] * (size - 4)
            row.update(status="human_review", reason="policy_requires_human_review",
                       lifecycle_state="waiting",
                       lifecycle_reason="waiting_for_owner_review_preparation")
        elif i == 7:
            tasks = ["rank"] * size
            row.update(status="human_review", reason="selection_ungrounded_evidence",
                       lifecycle_state="waiting", lifecycle_reason="selection_ungrounded_evidence")
        else:
            tasks = ["rank"] * size
            row.update(status="skipped", reason="ranking_rejected", lifecycle_state="blocked",
                       lifecycle_reason="fallback_editorial_rejection")
        if i in (1, 2, 3):
            row.update(lifecycle_state="blocked",
                       lifecycle_reason="separate_publication_approval_required")
        rows[i] = row
        calls.extend({"provider": "openai", "task": task, "status": "completed"} for task in tasks)
    packet["model_calls"] = len(calls)
    ready = {"last_editorial_at": full.isoformat(), "queue_series": series,
             "finished_at": (full + timedelta(minutes=11)).isoformat()}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=calls, quota=None) == (
        True, "primary_probe_after_fresh_reserve")
    assert ready["queue_series"]["kind"] == "probe_after_reserve"
    assert "target" not in ready["queue_series"]
    check = runtime.queue_cadence.verified_fresh_reserve
    held = rows[7]
    for change in ({"lifecycle_state": "processing"}, {"reason": "other"},
                   {"lifecycle_reason": "claim_lost"}, {"error_type": "OpenAIReserveError"},
                   {"failure_step": "prepare"}, {"call_count": 1}):
        rows[7] = {**held, **change}
        assert not check(series, report, calls)
    rows[7] = held
    calls[held["call_offset"] + 1]["task"] = "claims"
    assert not check(series, report, calls)


def test_unconfirmed_reserve_never_starts_an_extra_probe():
    _, series, report, calls = _fresh_reserve_result()
    check = runtime.queue_cadence.verified_fresh_reserve
    assert check(series, report, calls)
    for change in ({"large_outage": False}, {"done": 1}, {"target": [100, 1]},
                   {"kind": "reserve_after_recheck"}):
        assert not check({**series, **change}, report, calls)
    for change in ({"run_id": 100}, {"reserve_from_ranked": True}, {"queue_only": False},
                   {"processed_raw_item_ids": [1]}, {"lifecycle_fallback_ids": [1]}):
        assert not check(series, {**report, **change}, calls)
    packet = report["hosted_gpt_fallback"]
    for change in ({"not_started_count": 0}, {"packet_sizes": [5, 4]}, {"model_calls": 20},
                   {"omitted": {"1": "reserve_stopped"}}, {"stop_reason": "time_budget"}):
        altered = {**report, "hosted_gpt_fallback": {**packet, **change}}
        assert not check(series, altered, calls)
    for change in ({"failure_step": "commit"}, {"lifecycle_reason": "claim_lost"},
                   {"call_offset": 1}, {"error_type": "OpenAIReserveError"}):
        rows = [*packet["materials"][:-1], {**packet["materials"][-1], **change}]
        altered = {**report, "hosted_gpt_fallback": {**packet, "materials": rows}}
        assert not check(series, altered, calls)
    assert not check(series, report, [*calls[:-1], {**calls[-1], "status": "failed"}])


def _interrupted_reserve():
    # №23676. После частичного успеха Gemini на первой карточке резерва
    # прервалась подготовка. Оставшиеся шесть GPT ещё не захватывал.
    report = _busy_report(65)
    report.update(extension_stop="errors", first_attempts={"started": 7},
                  processed_raw_item_ids=[1, 2, 3, 4], lifecycle_fallback_ids=[1, 10],
                  deferred_audit_ids=[1], error_media_tail_ids=[10],
                  processing_errors=[{"raw_item_id": key, "error_type": "GeminiWorkerError",
                                      "scope": "gemini_5xx", "error_phase": "http_error_5xx"}
                                     for key in range(5, 10)],
                  batch_preselection={"status": "fallback", "error_stage": "provider",
                      "error_type": "GeminiWorkerError", "error_phase": "http_error_5xx",
                      "submitted_count": 29, "selected_ids": list(range(4, 9)),
                      "media_extension_ids": [9, 10], "full_review_ids": list(range(1, 11)),
                      "deferred_ids": list(range(11, 33))})
    report["hosted_gpt_fallback"] = {
        "status": "budget_or_provider_unavailable", "stop_reason": "provider_unavailable",
        "model_calls": 4, "packet_sizes": [5, 2], "not_started_count": 6,
        "omitted": {str(key): "reserve_stopped" for key in (1, 6, 7, 8, 9, 10)},
        "materials": [{"raw_item_id": 5, "status": "failed", "error_type": "OpenAIReserveError",
                       "failure_step": "prepare", "lifecycle_state": "blocked",
                       "lifecycle_reason": "fallback_attempt_failed"}],
    }
    calls = []
    for task in ("-batch_preselect", "-audit_rejection", "rank", "rank", "rank",
                 "-rank", "-rank", "-rank", "-rank", "-rank"):
        calls.append({"provider": "gemini", "task": task.lstrip("-"), "status": "completed"})
        if task.startswith("-"):
            calls[-1].update(status="failed", error_phase="http_error_5xx")
    calls.extend({"provider": "openai", "task": task, "status": "completed"}
                 for task in ("rank", "claims", "verify", "draft"))
    calls[-1].update(status="failed")
    return report, calls


@pytest.mark.parametrize("paused", [True, False])
def test_closed_reserve_failure_allows_one_primary_probe_after_intake(
        context, tmp_path, monkeypatch, paused, capsys):
    store, _ = context
    report, calls = _interrupted_reserve()
    commands = _queue_worker(monkeypatch, report, calls)
    env = {"ACTIONS_CUTOVER_CONFIRMED": "true", "GITHUB_REPOSITORY": runtime.REPO,
           "GITHUB_REF": "refs/heads/main", "GH_STATE_TOKEN": "SECRET", "OPENAI_API_KEY": "fake"}
    keys, child = [], runtime.run_child

    def observe(command, environment):
        keys.append("OPENAI_API_KEY" in environment)
        return child(command, environment)

    monkeypatch.setattr(runtime, "run_child", observe)
    assert execute(context, tmp_path / "full", monkeypatch, mode="auto", environment=env) == 0
    assert keys == [True] and store.state["queue_pass_pending"]
    assert store.state["queue_series"]["kind"] == "primary_probe"
    full = datetime.fromisoformat(store.state["last_editorial_at"])
    assert not runtime.queue_pass_due(store.state, full + timedelta(minutes=11))
    clock = [full + timedelta(minutes=6)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(runtime, "datetime", Clock)
    assert execute(context, tmp_path / "intake", monkeypatch, mode="auto", environment=env) == 0
    assert commands[-1][2].endswith("intake_batch")
    assert not runtime.queue_pass_due(store.state, full + timedelta(minutes=9))
    assert not runtime.queue_pass_due(store.state, full + timedelta(minutes=22))
    clock[0] += timedelta(minutes=5)
    report["queue_recovery_paused"] = paused
    assert execute(context, tmp_path / "check", monkeypatch, mode="auto", environment=env) == 0
    assert {"--queue-only", "--queue-first", "--queue-check"} <= set(commands[-1])
    assert "--queue-prior-calls" not in commands[-1] and "--queue-reserve" not in commands[-1]
    assert not keys[-1] and env["OPENAI_API_KEY"] == "fake"
    assert store.state["last_editorial_at"] == full.isoformat()
    assert not store.state["queue_pass_pending"] and "queue_series" not in store.state
    expected = "gemini_recheck_paused" if paused else "primary_probe_complete"
    assert expected in capsys.readouterr().out


@pytest.mark.parametrize(("stop", "sizes", "allowed"), [
    ("provider_unavailable", [4], True),
    ("call_budget", [7, 6, 6], True),
    ("call_budget", [6, 6, 6], False),
])
def test_primary_probe_verifies_each_preceding_decision_and_limit(stop, sizes, allowed):
    report, calls = _interrupted_reserve()
    probe = runtime.queue_cadence.primary_probe_after_stop
    hosted = report["hosted_gpt_fallback"]
    unavailable = stop == "provider_unavailable"
    if not unavailable:
        del calls[-4:]
        hosted.update(stop_reason=stop, model_calls=0, materials=[])
    for key, size in enumerate(sizes, 6):
        row = {"raw_item_id": key, "call_offset": hosted["model_calls"] - (4 if unavailable else 0),
               "call_count": size, "status": "human_review",
               "reason": "policy_requires_human_review", "lifecycle_state": "waiting",
               "lifecycle_reason": "waiting_for_owner_review_preparation"}
        tasks = ["rank", "claims", "verify"] + ["draft"] * (size - 3)
        position = len(calls) - (4 if unavailable else 0)
        calls[position:position] = [{"provider": "openai", "task": task, "status": "completed"}
                                    for task in tasks]
        hosted["materials"].insert(len(hosted["materials"]) - int(unavailable), row)
        hosted["model_calls"] += size
        del hosted["omitted"][str(key)]
    if not unavailable:
        hosted["omitted"]["5"] = "reserve_stopped"
    hosted["not_started_count"] = len(hosted["omitted"])
    assert probe(report, calls) is allowed
    row["call_offset"] += 1
    assert not probe(report, calls)


@pytest.mark.parametrize("comparison_error", [True, False])
def test_repair_is_independent_of_fresh_media_probe(tmp_path, comparison_error):
    # №24133 и №24149. Ожидание исправления, согласования и закрытие в одном пакете.
    from relocant_media.ops.hosted_gpt_fallback import _settled_for_queue

    report, _ = _interrupted_reserve()
    for field in ("extension_stop", "error_media_tail_ids"):
        del report[field]
    batch = report["batch_preselection"]
    comparison = dict(provider="gemini", task="batch_preselect", status="completed")
    audit = [1] if comparison_error else []
    if comparison_error:
        comparison.update(status="failed", error_phase="http_error_5xx")
    else:
        batch["status"] = "ranked"
        for field in ("error_type", "error_phase", "error_stage"):
            del batch[field]
    errors = report["processing_errors"][:4 if comparison_error else 3]
    failed = [e["raw_item_id"] for e in errors]
    report.update(processing_errors=errors, deferred_audit_ids=audit, lifecycle_fallback_ids=audit,
                  first_attempts={"started": 8},
                  processed_raw_item_ids=[key for key in range(1, 11) if key not in failed])
    calls = [comparison]
    for i in range(1, 11):
        call = dict(provider="gemini", task="audit_rejection" if i in audit else "rank",
                    status="completed")
        if i in failed + audit:
            call.update(status="failed", error_phase="http_error_5xx")
        calls.append(call)
    rows = []
    for key in failed + audit:
        reason = {5: "event_place_requires_verification", 6: "selection_ungrounded_evidence",
                  7: "package_requires_review", 8: "selection_brief_missing"}.get(
                      key, "policy_requires_human_review")
        action = None if key == 7 else "owner_prepare" if key in audit else "repair"
        state = dict(raw_item_id=key, state="waiting" if action else "blocked",
                     next_action=action, next_attempt_at=datetime.now(UTC).isoformat(),
                     delivery_attempts=0, retry_authorized=False, reason=reason)
        row = dict(raw_item_id=key, status="human_review", lifecycle_state=state["state"],
                   lifecycle_reason=reason, reason=reason, call_offset=len(calls)-11, call_count=4)
        assert _settled_for_queue(key, row, state)
        if action == "repair":
            for change in (dict(next_attempt_at=None), dict(next_action="retry_prepare"),
                           dict(reason="other"), dict(delivery_attempts=1),
                           dict(retry_authorized=True), dict(replacement_raw_item_id=99)):
                assert not _settled_for_queue(key, row, {**state, **change})
        row["settled_for_queue"] = True
        rows.append(row)
        calls.extend(dict(provider="openai", task=t, status="completed")
                     for t in ("rank", "claims", "verify", "draft"))
    report["hosted_gpt_fallback"] = dict(status="processed", materials=rows,
        packet_sizes=[len(rows)], model_calls=len(calls)-11)
    before = json.dumps(report)
    (tmp_path / "server-report.json").write_text(before)
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls, quota=None) == (
        True, "primary_probe_after_decisions")
    assert ready["queue_series"]["kind"] == "primary_probe"
    assert "settled_reserve" not in ready["queue_series"]
    assert json.dumps(report) == before
    probe = runtime.queue_cadence.primary_probe_after_stop
    assert not probe(report, calls[:-1], settled_only=True)
    assert not probe({**report, "remaining_eligible_count": 19}, calls, settled_only=True)
    assert not probe({**report, "queue_only": True}, calls, settled_only=True)
    if comparison_error:
        assert not probe(report, [{**comparison, "error_phase": "http_error_429"}, *calls[1:]],
                         settled_only=True)
    rows[0]["settled_for_queue"] = False
    assert not probe(report, calls, settled_only=True)


@pytest.mark.parametrize("with_retry", [False, True])
def test_closed_before_reserve_allows_one_fresh_probe_only_with_receipts(tmp_path, with_retry):
    # №24191 и №24219. Один пропуск до захвата, иногда с проверенным повтором.
    report, _ = _interrupted_reserve()
    for field in ("extension_stop", "error_media_tail_ids", "deferred_audit_ids",
                  "lifecycle_fallback_ids"):
        del report[field]
    batch = report["batch_preselection"]
    batch["status"] = "ranked"
    for field in ("error_type", "error_phase", "error_stage"):
        del batch[field]
    errors = report["processing_errors"][:5 if with_retry else 3]
    before = dict(state="blocked", reason="attempt_budget_exhausted", attempts=2,
                  fallback_attempts=1, audit_attempts=0)
    errors[0]["lifecycle_at_error"] = before
    failed = [e["raw_item_id"] for e in errors]
    pending = [1] if with_retry else []
    report.update(processing_errors=errors, first_attempts={"started": 8},
                  lifecycle_fallback_ids=pending,
                  processed_raw_item_ids=[i for i in range(1, 11) if i not in failed])
    calls = [dict(provider="gemini", task="batch_preselect", status="completed")]
    for i in range(1, 11):
        call = dict(provider="gemini", task="rank", status="completed")
        if i in failed:
            call.update(status="failed", error_phase="http_error_5xx")
        calls.append(call)
    rows = []
    for key in failed[1:] + pending:
        tasks = ["rank", "claims", "verify", "draft"] + (["draft"] if key == 7 else [])
        if with_retry and key != 7:
            tasks = ["rank"]
        rows.append(dict(raw_item_id=key, status="human_review", lifecycle_state="waiting",
                         reason="policy_requires_human_review", settled_for_queue=True,
                         lifecycle_reason="waiting_for_owner_review_preparation",
                         call_offset=len(calls)-11, call_count=len(tasks)))
        if len(tasks) == 1:
            rows[-1].update(status="skipped", lifecycle_state="blocked", reason="ranking_rejected",
                            lifecycle_reason="fallback_editorial_rejection")
        calls.extend(dict(provider="openai", task=t, status="completed") for t in tasks)
    hosted = dict(status="processed", materials=rows, packet_sizes=[len(rows)],
                  model_calls=len(calls)-11,
                  omitted={"5": "not_pending"})
    report["hosted_gpt_fallback"] = hosted
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    state = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(state, tmp_path, queue_only=False, calls=calls, quota=None) == (
        True, "primary_probe_after_decisions")
    assert state["queue_series"]["kind"] == "primary_probe"
    for obj, key, wrong in (
        (before, "state", "waiting"), (before, "reason", "other"), (before, "attempts", 1),
        (before, "fallback_attempts", 0), (before, "fallback_attempts", True),
        (hosted, "omitted", {}), (hosted, "omitted", {"5": "deadline"}),
        (hosted, "omitted", {"6": "not_pending"}), (hosted, "packet_sizes", [3]),
        (rows[-1], "settled_for_queue", False), (rows[0], "call_count", 2),
        (report, "lifecycle_fallback_ids", [12]),
        (calls[-1], "status", "failed"), (report, "remaining_eligible_count", 19),
    ):
        original = obj[key]
        obj[key] = wrong
        assert not runtime.queue_cadence.primary_probe_after_stop(report, calls, settled_only=True)
        obj[key] = original


@pytest.mark.parametrize("with_format", [True, False])
def test_only_new_topics_after_committed_reserve_decisions(tmp_path, with_format):
    # Варианты №23929 и №23965. В одном случае формат сломан только у одной темы.
    from relocant_media.ops.hosted_gpt_fallback import _settled_for_queue

    report, _ = _interrupted_reserve()
    for key in ("extension_stop", "deferred_audit_ids", "error_media_tail_ids"):
        del report[key]
    batch = report["batch_preselection"]
    for key in ("error_type", "error_stage", "error_phase"):
        del batch[key]
    batch["status"] = "ranked"
    report["lifecycle_fallback_ids"] = []
    errors = report["processing_errors"]
    if with_format:
        errors[3] = dict(raw_item_id=8, error_type="StructuredOutputError", scope="material_format")
    else:
        del errors[3:]
    reserved = [e["raw_item_id"] for e in errors]
    done = [i for i in range(1, 11) if i not in reserved]
    report.update(processed_raw_item_ids=done, first_attempts={"started": 8})
    calls = [dict(provider="gemini", task="batch_preselect", status="completed")]
    for i in range(1, 11):
        call = dict(provider="gemini", task="rank", status="completed")
        if i in reserved and i != 8:
            call.update(status="failed", error_phase="http_error_5xx")
        calls.append(call)
    rows = []
    for key in reserved:
        status = {5: "human_review", 6: "blocked", 8: "human_review"}.get(key, "skipped")
        state = dict(raw_item_id=key, state="waiting" if key == 8 else "blocked",
                     next_action="owner_prepare" if key == 8 else None, delivery_attempts=0)
        tasks = ["rank", "claims", "verify", "draft"] if key in (5, 8) else ["rank"]
        if key == 6:
            tasks += ["claims", "claims"]
        row = dict(raw_item_id=key, status=status, lifecycle_state=state["state"],
                   lifecycle_reason="draft_coverage_unsupported" if key == 5 else "held",
                   reason="policy_requires_human_review" if key == 8 else "held",
                   call_offset=len(calls)-11, call_count=len(tasks))
        assert _settled_for_queue(key, row, state)
        row["settled_for_queue"] = True
        rows.append(row)
        calls.extend(dict(provider="openai", task=t, status="completed") for t in tasks)
    hosted = dict(status="processed", materials=rows, model_calls=len(calls)-11,
                  packet_sizes=[len(rows)])
    report["hosted_gpt_fallback"] = hosted
    before = json.dumps([report, calls])
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls, quota=None) == (
        True, "primary_probe_after_decisions")
    assert ready["queue_series"]["kind"] == "primary_probe"
    assert "settled_reserve" not in ready["queue_series"]
    assert not runtime._schedule_queue({}, tmp_path, queue_only=False, calls=calls, quota={})[0]
    assert json.dumps([report, calls]) == before
    for item, field, wrong in (
        (rows[-1], "settled_for_queue", False), (rows[0], "call_offset", 3),
        (rows[0], "status", "sending"), (rows[0], "lifecycle_state", "processing"),
        (calls[-1], "status", "failed"), (calls[5], "error_phase", "http_error_429"),
        (report, "remaining_eligible_count", 19), (report, "lifecycle_fallback_ids", [2]),
        (hosted, "packet_sizes", [9]), (batch, "full_review_ids", done),
        (errors[0], "scope", "other"), (report, "processed_raw_item_ids", done[:-1]),
    ):
        original = item[field]
        item[field] = wrong
        assert not runtime.queue_cadence.primary_probe_after_stop(report, calls, settled_only=True)
        item[field] = original


def test_only_committed_decisions_without_delivery_can_isolate_the_previous_group():
    from relocant_media.ops.hosted_gpt_fallback import _settled_for_queue

    row = dict(raw_item_id=1, status="human_review")
    state = dict(raw_item_id=1, delivery_attempts=0, state="waiting", next_action="owner_approval")
    assert _settled_for_queue(1, row, state)
    for changes in ({"raw_item_id": 2}, {"status": "failed"}, {"status": "ready"}):
        assert not _settled_for_queue(1, {**row, **changes}, state)
    for changes in ({"delivery_attempts": 1}, {"delivery_attempts": False},
                    {"replacement_raw_item_id": 2}, {"lifecycle_root_raw_id": 2},
                    {"next_action": "retry_prepare"}, {"next_action": "owner_delivery"},
                    {"state": "processing"}, {"state": "uncertain"}, {"raw_item_id": 2}):
        assert not _settled_for_queue(1, row, {**state, **changes})


def test_interrupted_reserve_requires_a_closed_attempt_and_complete_evidence(tmp_path):
    report, calls = _interrupted_reserve()
    probe = runtime.queue_cadence.primary_probe_after_stop
    assert probe(report, calls)
    hosted = report["hosted_gpt_fallback"]
    row = hosted["materials"][0]
    for change in ({"failure_step": "commit"}, {"error_type": "OpenAIQuotaUnavailable"},
                   {"lifecycle_state": "processing"}, {"lifecycle_reason": "claim_lost"}):
        changed = {**hosted, "materials": [{**row, **change}]}
        assert not probe({**report, "hosted_gpt_fallback": changed}, calls)
    for change in ({"model_calls": True}, {"stop_reason": "time_budget"}, {"omitted": {}},
                   {"not_started_count": 5}, {"packet_sizes": [5, 1]}, {"model_calls": 25}):
        assert not probe({**report, "hosted_gpt_fallback": {**hosted, **change}}, calls)
    for change in ({"queue_only": True}, {"submissions_only": True}, {"scope_limited": True},
                   {"processed_raw_item_ids": []}, {"remaining_eligible_count": 9},
                   {"quota_deferred_count": 1}, {"first_attempts": {"started": 0}},
                   {"lifecycle_fallback_ids": [1, 11]}, {"deferred_audit_ids": []},
                   {"deferred_audit_ids": [2]}):
        assert not probe({**report, **change}, calls)
    for index, change in ((0, {"status": "completed"}), (5, {"error_phase": "http_error_429"}),
                          (-1, {"status": "completed"}), (-2, {"status": "failed"}),
                          (-3, {"provider": "gemini"})):
        changed = calls.copy()
        changed[index] = {**calls[index], **change}
        assert not probe(report, changed)
    assert not probe(report, calls[:-1])
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert not runtime._schedule_queue({}, tmp_path, queue_only=False, calls=calls,
                                       quota={"reports": []})[0]


def _finished_packet_with_one_error(position):
    # №23747. Проверка отказа, две ошибки Gemini и одна ошибка подготовки GPT.
    report, _ = _interrupted_reserve()
    report.pop("extension_stop")
    report.pop("error_media_tail_ids")
    report.update(processed_raw_item_ids=[1, 2, 3, 4, 7, 8, 9, 10], lifecycle_fallback_ids=[1],
                  first_attempts={"started": 8})
    report["processing_errors"] = report["processing_errors"][:2]
    batch = report["batch_preselection"]
    for key in ("error_type", "error_stage", "error_phase"):
        del batch[key]
    batch["status"] = "ranked"
    calls = []
    for task in ("batch_preselect", "rank", "-audit_rejection", "rank", "rank", "claims",
                 "-claims", "-rank", "rank", "rank", "rank", "rank", "rank"):
        calls.append({"provider": "gemini", "task": task.lstrip("-"), "status": "completed"})
        if task.startswith("-"):
            calls[-1].update(status="failed", error_phase="http_error_5xx")
    gpt = []
    skipped = {"raw_item_id": 1, "status": "skipped", "reason": "ranking_rejected",
               "lifecycle_state": "blocked", "lifecycle_reason": "fallback_editorial_rejection"}
    held = {"raw_item_id": 5, "status": "human_review", "reason": "draft_coverage_unsupported",
            "lifecycle_state": "blocked", "lifecycle_reason": "draft_coverage_unsupported"}
    failed = report["hosted_gpt_fallback"]["materials"][0]
    failed["raw_item_id"] = 6
    pair = ["independent_facts", "independent_utility", "repair_draft"]
    cases = [(skipped, ["rank", "rank"]),
             (held, ["rank", "claims", "claims", "verify", "draft", *pair, *pair])]
    cases.insert(position, (failed, ["rank", "claims"]))
    for row, tasks in cases:
        if row is not failed:
            row.update(call_offset=len(gpt), call_count=len(tasks))
        gpt.extend({"provider": "openai", "task": task, "status": "completed"} for task in tasks)
        if row is failed:
            gpt[-1]["status"] = "failed"
    assert len(gpt) == 15
    report["hosted_gpt_fallback"] = {
        "status": "processed", "materials": [row for row, _ in cases], "model_calls": len(gpt),
        "packet_sizes": [3],
    }
    return report, calls + gpt


@pytest.mark.parametrize("position", [0, 1, 2])
def test_closed_item_in_finished_packet_keeps_other_first_attempts(tmp_path, position):
    report, calls = _finished_packet_with_one_error(position)
    before = json.dumps([report, calls])
    probe = runtime.queue_cadence.primary_probe_after_stop
    assert probe(report, calls)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls, quota=None) == (
        True, "primary_probe_after_reserve_stop")
    assert ready["queue_series"]["kind"] == "primary_probe"
    assert before == json.dumps([report, calls])
    assert not runtime._schedule_queue({}, tmp_path, queue_only=False, calls=calls, quota={})[0]
    packet = report["hosted_gpt_fallback"]
    for change in ({"model_calls": 14}, {"stop_reason": "time_budget"},
                   {"omitted": {"1": "deadline"}}, {"not_started_count": 1},
                   {"packet_sizes": [2]}):
        assert not probe({**report, "hosted_gpt_fallback": {**packet, **change}}, calls)
    for row in packet["materials"]:
        bad = ({"failure_step": "commit"}, {"status": "sending"}, {"call_offset": 1},
               {"lifecycle_reason": "claim_lost"}) if row["status"] == "failed" else (
                   {"call_offset": -1}, {"call_count": 0}, {"status": "failed"})
        for change in bad:
            rows = [{**r, **change} if r is row else r for r in packet["materials"]]
            changed_packet = {**packet, "materials": rows}
            assert not probe({**report, "hosted_gpt_fallback": changed_packet}, calls)
    for i, call in enumerate(calls):
        if call["provider"] == "openai":
            changed = calls.copy()
            changed[i] = {**call, "status": "completed" if call["status"] == "failed" else "failed"}
            assert not probe(report, changed)


@pytest.mark.parametrize("phase", ["http_error_429", "http_error_5xx"])
def test_recheck_only_after_pause_and_intake(context, tmp_path, monkeypatch, phase, capsys):
    store, _ = context
    clock = [datetime.now(UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(runtime, "datetime", Clock)
    report = _busy_report()
    report.update(processed_raw_item_ids=[], quota_deferred_count=5 if phase.endswith("429") else 0,
                  batch_preselection={"status": "fallback", "error_phase": phase,
                                      "error_type": "GeminiWorkerError", "error_stage": "provider"})
    calls = [{"provider": "gemini", "status": "failed", "error_phase": phase,
              "quota": {"retry_seconds": 55}, "task": "batch_preselect"}]
    commands = _queue_worker(monkeypatch, report, calls)
    assert execute(context, tmp_path / "full", monkeypatch, mode="auto") == 0
    assert store.state["queue_pass_pending"]
    clock[0] += timedelta(minutes=8)
    assert execute(context, tmp_path / "intake", monkeypatch, mode="auto") == 0
    assert commands[-1][2].endswith("intake_batch")
    clock[0] += timedelta(minutes=3)
    report["queue_recovery_paused"] = True
    assert execute(context, tmp_path / "check", monkeypatch, mode="auto") == 0
    assert {"--queue-only", "--queue-first", "--queue-check"} <= set(commands[-1])
    assert not store.state["queue_pass_pending"]
    assert "gemini_recheck_paused" in capsys.readouterr().out


@pytest.mark.parametrize(("problem", "expected"), [
    ("none", True), ("quota_day", False), ("quota_unknown", False), ("long_wait", False),
    ("no_delay", False), ("short_queue", False), ("mixed", False), ("failed_reserve", False),
    ("different_task", False), ("truncated", False), ("no_quota", False),
])
def test_queue_recheck_requires_evidence_of_a_temporary_failure(problem, expected):
    report = _busy_report()
    report.update(batch_preselection={"status": "fallback", "error_stage": "provider",
        "error_type": "GeminiWorkerError", "error_phase": "http_error_429"})
    calls = [{"status": "failed", "error_phase": "http_error_429", "provider": "gemini",
              "task": "batch_preselect"}]
    quota = {"reports": [{"retry_seconds": 55, "limits": [{"period": "minute"}]}]}
    if problem.startswith("quota_"):
        quota["reports"][0]["limits"][0]["period"] = problem.removeprefix("quota_")
    elif problem == "long_wait":
        quota["reports"][0]["retry_seconds"] = 601
    elif problem == "no_delay":
        del quota["reports"][0]["retry_seconds"]
    elif problem == "short_queue":
        report.update(remaining_eligible_count=10, gpt_deferred_count=1)
    elif problem == "mixed":
        calls.append({"status": "failed", "provider": "openai"})
    elif problem == "failed_reserve":
        report["hosted_gpt_fallback"] = {"status": "budget_or_provider_unavailable"}
    elif problem == "different_task":
        calls[0]["task"] = "rank"
    elif problem == "truncated":
        calls *= 200
    elif problem == "no_quota":
        quota = None
    assert runtime.queue_cadence.can_recheck(report, calls, quota) is expected


@pytest.mark.parametrize("problem", ["none", "wrong_id", "not_deferred", "other_task",
                                      "duplicate", "pending", "no_audit_call", "other_phase"])
def test_fallback_for_rejection_review_is_separate_from_primary_errors(problem):
    report = _busy_report(57)
    report.update(processing_errors=[{"raw_item_id": i, "error_type": "GeminiWorkerError",
        "error_phase": "http_error_5xx"} for i in [6, 7]], lifecycle_fallback_ids=[1, 2],
        deferred_audit_ids=[1])
    audit = {"raw_item_id": 1, "status": "blocked", "lifecycle_state": "blocked"}
    report["hosted_gpt_fallback"] = {"status": "processed", "materials": [audit]}
    calls = [{"status": "failed", "provider": "gemini", "task": task,
              "error_phase": "http_error_5xx"} for task in ["audit_rejection", "rank", "rank"]]
    if problem == "wrong_id":
        audit["raw_item_id"] = 2
    elif problem == "not_deferred":
        report["lifecycle_fallback_ids"] = [2]
    elif problem == "other_task":
        calls[0]["task"] = "rank"
    elif problem == "duplicate":
        calls.insert(0, calls[0])
    elif problem == "pending":
        audit["lifecycle_state"] = "waiting"
    elif problem == "no_audit_call":
        calls.pop(0)
    elif problem == "other_phase":
        calls[0]["error_phase"] = "http_error_429"
    assert runtime.queue_cadence.can_recheck(report, calls, None) is (problem == "none")


@pytest.mark.parametrize(("stage", "detail", "allowed"), [
    ("response", "invalid_permutation", True), ("response", "invalid_schema", True),
    ("response", "invalid_json", True), ("response", "invalid_size", False),
    ("provider", "invalid_permutation", False), ("response", "private", False),
])
def test_recheck_after_invalid_order_and_rank_outage(tmp_path, stage, detail, allowed):
    report = _busy_report(67)
    report.update(batch_preselection={"status": "fallback", "error_stage": stage,
        "error_detail": detail, "submitted_count": 30},
        processing_errors=[{"raw_item_id": 6, "error_type": "GeminiWorkerError",
                            "error_phase": "http_error_5xx", "scope": "gemini_5xx"}])
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"},
             {"provider": "gemini", "task": "rank", "status": "failed",
              "error_phase": "http_error_5xx"}]
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    diagnostics = {}
    pending, reason = runtime._schedule_queue(ready, tmp_path, queue_only=False,
                                              calls=calls, quota=None, diagnostics=diagnostics)
    assert pending is allowed
    assert diagnostics == {"ranking": detail if allowed else "unknown", "compared": 30,
                           "recheck_gate": "eligible" if allowed else "invalid_batch"}
    if allowed:
        assert reason == "gemini_recheck"
    assert not runtime.queue_cadence.can_recheck(report, calls[1:], None)
    assert not runtime.queue_cadence.can_recheck(report, [*calls, calls[0]], None)


def test_verify_batch_error_separately_from_two_rank_outages():
    report = _busy_report(55)
    report.update(batch_preselection={"status": "fallback", "error_stage": "provider",
        "error_phase": "http_error_5xx", "error_type": "GeminiWorkerError"},
        processing_errors=[{"raw_item_id": i, "error_type": "GeminiWorkerError",
                            "error_phase": "http_error_5xx"} for i in [6, 7]])
    calls = [{"provider": "gemini", "status": "failed", "error_phase": "http_error_5xx",
              "task": task} for task in ["batch_preselect", "rank", "rank"]]
    assert runtime.queue_cadence.can_recheck(report, calls, None)
    assert not runtime.queue_cadence.can_recheck(report, calls[1:], None)
    assert not runtime.queue_cadence.can_recheck(report, calls[::-1], None)
    assert not runtime.queue_cadence.can_recheck(report, calls + calls[:1], None)
    report["processing_errors"].append({"raw_item_id": 8, "error_type": "GeminiWorkerError",
                                        "error_phase": "http_error_5xx"})
    assert not runtime.queue_cadence.can_recheck(report, calls + calls[1:2], None)


@pytest.mark.parametrize("count", [3, 4, 5])
def test_recheck_after_confirmed_reserve_decisions(tmp_path, count):
    # №22043. Успешное сравнение, сбои на трёх разных стадиях, все решения записаны.
    report = _busy_report(84)
    tasks = ["rank", "draft", "claims", "rank", "rank"][:count]
    errors = [{"raw_item_id": i, "error_type": "GeminiWorkerError",
               "scope": "gemini_5xx", "error_phase": "http_error_5xx"} for i in range(1, count+1)]
    materials = [{"raw_item_id": i, "lifecycle_state": "blocked",
                  "status": "skipped" if i == 1 else "human_review",
                  "lifecycle_reason": "fallback_editorial_rejection" if i == 1
                  else "separate_publication_approval_required"} for i in range(1, count+1)]
    hosted = {"status": "processed", "model_calls": 12, "materials": materials}
    report.update(processing_errors=errors, processed_raw_item_ids=list(range(count+1, 6)),
                  batch_preselection={"status": "ranked", "submitted_count": 29},
                  first_attempts={"started": 4}, hosted_gpt_fallback=hosted)
    calls = [{"status": "completed", "provider": "gemini", "task": "batch_preselect"}]
    calls.extend({"status": "failed", "provider": "gemini", "error_phase": "http_error_5xx",
                  "task": task} for task in tasks)
    calls.extend([{"provider": "openai", "status": "completed"}] * 12)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert not runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=calls,
                                       quota=None)[0]
    gate = runtime.queue_cadence.recheck_gate
    for bad in (materials[:-1], materials + materials[:1],
                [*materials[1:], {**materials[0], "raw_item_id": True}],
                [*materials[1:], {**materials[0], "lifecycle_state": "waiting"}]):
        assert gate({**report, "hosted_gpt_fallback": {**hosted, "materials": bad}},
                    calls, None) == "reserve_unconfirmed"
    assert gate(report, calls[:-1], None) == "reserve_unconfirmed"
    assert gate({**report, "processed_raw_item_ids": [1]}, calls, None) == "reserve_unconfirmed"
    assert gate({**report, "quota_deferred_count": 1}, calls, None) == "quota_conflict"
    assert gate({**report, "processing_errors": errors[1:] + errors[1:2]},
                calls, None) == "reserve_unconfirmed"
    hosted["status"] = "budget_or_provider_unavailable"
    assert gate(report, calls, None) == "reserve_status"


@pytest.mark.parametrize("problem", [
    "none", "wrong_offset", "no_cost", "uncounted", "not_rank", "missing", "double",
    "wrong_wait", "wrong_status", "foreign", "failed", "quota", "audit_missing",
    "two_audits", "duplicate_audit", "audit_overlap", "audit_unconfirmed",
])
def test_multiple_errors_need_disjoint_reserve_calls_and_matching_decisions(problem):
    # Как в №22240, есть сбой сравнения, четыре сбоя оценки и один сбой проверки отказа.
    report = _busy_report(169)
    report.update(processing_errors=[{"raw_item_id": i, "error_type": "GeminiWorkerError",
        "scope": "gemini_5xx", "error_phase": "http_error_5xx"} for i in range(1, 5)],
        processed_raw_item_ids=[5, 6, 7, 8], deferred_audit_ids=[5], lifecycle_fallback_ids=[5, 6],
        batch_preselection={"status": "fallback", "error_stage": "provider",
                            "error_phase": "http_error_5xx", "error_type": "GeminiWorkerError"})
    calls = [{"provider": "gemini", "status": "failed", "task": task,
              "error_phase": "http_error_5xx"} for task in (
                  "batch_preselect", "rank", "rank", "rank", "audit_rejection", "rank")]
    materials = []
    offset = 0
    for key in range(1, 7):
        manual = key in (1, 5)
        tasks = ["rank", "claims", "verify", "draft"] if manual else ["rank"]
        materials.append({"raw_item_id": key, "call_offset": offset, "call_count": len(tasks),
                          "status": "human_review" if manual else "skipped",
                          "reason": ("policy_requires_human_review" if manual
                                     else "ranking_rejected"),
                          "lifecycle_state": "waiting" if manual else "blocked",
                          "lifecycle_reason": "waiting_for_owner_review_preparation" if manual
                          else "separate_publication_approval_required"})
        calls.extend({"provider": "openai", "status": "completed", "task": t} for t in tasks)
        offset += len(tasks)
    report["hosted_gpt_fallback"] = {"status": "processed", "materials": materials,
                                      "model_calls": offset}
    if problem == "wrong_offset":
        materials[1]["call_offset"] = 0
    elif problem == "no_cost":
        materials[1]["call_count"] = 0
    elif problem == "uncounted":
        calls.pop()
    elif problem == "not_rank":
        calls[10]["task"] = "draft"
    elif problem == "missing":
        materials.pop(3)
    elif problem == "double":
        materials[2]["raw_item_id"] = 1
    elif problem == "wrong_wait":
        materials[4]["lifecycle_reason"] = "technical_review_hold"
    elif problem == "wrong_status":
        materials[0]["status"] = "waiting"
    elif problem == "foreign":
        materials[3]["raw_item_id"] = 11
    elif problem == "failed":
        calls[-1]["status"] = "failed"
    elif problem == "quota":
        report["quota_deferred_count"] = 1
    elif problem == "audit_missing":
        report["lifecycle_fallback_ids"] = [6]
    elif problem in ("two_audits", "duplicate_audit", "audit_overlap", "audit_unconfirmed"):
        calls.insert(5, dict(calls[4]))
        report["deferred_audit_ids"] = [5, 6]
        if problem == "duplicate_audit":
            report["deferred_audit_ids"] = [5, 5]
        elif problem == "audit_overlap":
            report["processed_raw_item_ids"] = [5, 6, 1, 8]
        elif problem == "audit_unconfirmed":
            materials[-1]["lifecycle_state"] = "waiting"
    expected = problem in ("none", "two_audits")
    assert runtime.queue_cadence.can_recheck(report, calls, None) is expected
    assert not runtime.queue_cadence.can_recheck({**report, "queue_only": True}, calls, None)


@pytest.mark.parametrize("limited", [True, False])
@pytest.mark.parametrize("problem", [
    "none", "no_progress", "no_order", "bad_order", "bad_model", "missing_call",
    "missing_decision", "wrong_id", "quota", "other_error", "unfinished", "another_failure",
    "extra_order",
])
def test_probe_only_when_primary_decisions_are_saved(tmp_path, limited, problem):
    # Два варианта остановки полных сборов №22284 и №22306.
    report = _busy_report()
    failures = [{"error_type": "GeminiWorkerError", "scope": "gemini_5xx",
                 "error_phase": "http_error_5xx", "raw_item_id": i} for i in (1, 2, 3)]
    report.update(processed_raw_item_ids=[4, 5, 6, 7, 8], processing_errors=failures,
                  batch_preselection={"status": "ranked", "submitted_count": 20})
    calls = [{"provider": "gemini", "task": "batch_preselect", "status": "completed"}]
    calls.extend({"provider": "gemini", "task": "rank", "status": "failed",
                  "error_phase": "http_error_5xx"} for _ in range(3 if limited else 2))
    rows = []
    reserve = {"status": "processed", "packet_sizes": [3], "materials": rows}
    report["hosted_gpt_fallback"] = reserve
    sequences = [["rank"], ["rank"], ["rank", "claims", "verify", "draft",
                                        "independent_facts", "independent_utility"]]
    if limited:
        report.update(lifecycle_fallback_ids=[4, 5], deferred_audit_ids=[4])
        calls.append({"provider": "gemini", "task": "audit_rejection", "status": "failed",
                      "error_phase": "http_error_5xx"})
        reserve.update(status="budget_or_provider_unavailable", stop_reason="call_budget",
                       packet_sizes=[5], not_started_count=1, omitted={"5": "reserve_stopped"})
        sequences[2].extend(["repair_draft", "independent_facts"] * 4)
        sequences.append(["rank", "claims", "verify", "draft"])
    else:
        failures[2] = {"raw_item_id": 3, "error_type": "StructuredOutputError",
                       "scope": "material_format"}
    offset = 0
    for i, sequence in enumerate(sequences, 1):
        rows.append({"raw_item_id": i, "call_offset": offset, "call_count": len(sequence),
                     "status": "skipped" if i < 3 else "human_review",
                     "reason": "ranking_rejected" if i < 3 else "policy_requires_human_review",
                     "lifecycle_state": "waiting" if i == 4 else "blocked",
                     "lifecycle_reason": ("waiting_for_owner_review_preparation" if i == 4
                                          else "separate_publication_approval_required")})
        calls.extend({"provider": "openai", "status": "completed", "task": t} for t in sequence)
        offset += len(sequence)
    reserve["model_calls"] = offset
    if problem == "no_progress":
        report["first_attempts"]["started"] = 0
    elif problem == "no_order":
        calls.pop(0)
    elif problem == "extra_order":
        calls.insert(0, dict(calls[0]))
    elif problem == "bad_order":
        report["batch_preselection"]["status"] = "not_needed"
    elif problem == "bad_model":
        calls[-1]["status"] = "failed"
    elif problem == "missing_call":
        rows[1]["call_offset"] = 0
    elif problem == "missing_decision":
        rows.pop(0)
    elif problem == "wrong_id":
        rows[0]["raw_item_id"] = 9
    elif problem == "quota":
        report["quota_deferred_count"] = 1
    elif problem == "other_error":
        failures[2]["error_type"] = "ValueError"
    elif problem == "unfinished":
        rows[2]["lifecycle_state"] = "waiting"
    elif problem == "another_failure":
        failures.append({"raw_item_id": 9, "error_type": "StructuredOutputError",
                         "scope": "material_format"})
    gate = runtime.queue_cadence.can_recheck
    assert gate(report, calls, None) is (problem == "none")
    if problem != "none":
        return
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert not runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=calls,
                                       quota=None)[0]
    if limited:
        for change in ({"stop_reason": "time_budget"}, {"stop_reason": "provider_unavailable"},
                       {"not_started_count": True}, {"packet_sizes": [4]}, {"omitted": {}},
                       {"omitted": {"1": "reserve_stopped"}}, {"omitted": {"9": "reserve_stopped"}},
                       {"omitted": {"5": "not_claimed"}}):
            assert not gate({**report, "hosted_gpt_fallback": {**reserve, **change}}, calls, None)
        assert not gate({**report, "deferred_audit_ids": [5]}, calls, None)
        rows[2]["call_count"] -= 2
        rows[3]["call_offset"] -= 2
        reserve["model_calls"] -= 2
        assert not gate(report, calls[:-6] + calls[-4:], None)


@pytest.mark.parametrize("case", [
    "provider_quota", "no_access", "short_quota", "day", "bad_scope", "unreported",
    "completed", "overlap", "budget", "bad_response", "small", "partial", "stopped",
    "unavailable", "preselection", "deferred_audit",
])
def test_probe_for_unstarted_topics_when_gpt_and_gemini_fail(tmp_path, case):
    report = _busy_report(54)
    error = dict(raw_item_id=6, error_type="GeminiWorkerError",
                 error_phase="http_error_5xx", scope="gemini_5xx")
    batch = dict(status="ranked", selected_ids=[3, 4, 5, 6], deferred_ids=list(range(7, 27)),
                 full_review_ids=list(range(1, 7)), submitted_count=24)
    hosted = dict(status="provider_quota_exceeded", materials=[], model_calls=1, decisions={})
    report.update(batch_preselection=batch, processing_errors=[error], hosted_gpt_fallback=hosted)
    calls = [dict(provider="gemini", task="batch_preselect", status="completed"),
             dict(provider="gemini", task="rank", status="completed"),
             dict(provider="gemini", task="rank", status="failed", error_phase="http_error_5xx"),
             dict(provider="openai", task="rank", status="failed")]
    quota = None
    if case == "no_access":
        calls.pop()
        hosted["model_calls"] = 0
    if case == "unavailable":
        hosted.update(status="budget_or_provider_unavailable", stop_reason="provider_unavailable")
    if case == "preselection":
        batch.update(status="fallback", error_phase="http_error_5xx", error_stage="provider",
                     error_type="GeminiWorkerError")
        calls[0].update(status="failed", error_phase="http_error_5xx")
    if case == "deferred_audit":
        report["deferred_audit_ids"] = [1]
        calls.insert(1, dict(provider="gemini", status="failed", task="audit_rejection",
                             error_phase="http_error_5xx"))
    if case in ("short_quota", "day"):
        error.update(error_phase="http_error_429", scope="gemini_quota")
        calls[2]["error_phase"] = "http_error_429"
        quota = {"reports": [{"retry_seconds": 60 if case == "short_quota" else 86400}]}
    if case == "bad_scope":
        report["scope_limited"] = True
    if case == "unreported":
        calls.pop(2)
    if case == "completed":
        calls[-1]["status"] = "completed"
    if case == "overlap":
        batch["deferred_ids"][0] = 6
    if case == "budget":
        hosted["model_calls"] = 24
    if case == "bad_response":
        error.update(scope="material_format", error_type="StructuredOutputError")
    if case == "small":
        report["remaining_eligible_count"] = 3
    if case == "partial":
        hosted["materials"] = [{"raw_item_id": 5, "status": "failed"}]
    if case == "stopped":
        hosted["stop_reason"] = "call_budget"
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    now = datetime.now(UTC)
    ready = {"last_editorial_at": now.isoformat(), "finished_at": now.isoformat()}
    pending, reason = runtime._schedule_queue(
        ready, tmp_path, queue_only=False, calls=calls, quota=quota)
    if case not in ("no_access", "provider_quota", "short_quota", "unavailable",
                    "preselection", "deferred_audit"):
        assert not pending and "queue_series" not in ready
        return
    assert pending and reason == "primary_probe_after_provider_outage"
    assert ready["queue_series"]["kind"] == "primary_probe"
    ready["queue_pass_pending"] = True
    assert not runtime.queue_pass_due(ready, now+timedelta(minutes=11))
    ready["last_intake_ok_at"] = (now+timedelta(minutes=5)).isoformat()
    assert not runtime.queue_pass_due(ready, now+timedelta(minutes=9))
    assert runtime.queue_pass_due(ready, now+timedelta(minutes=11))
    assert not runtime._schedule_queue(
        ready, tmp_path, queue_only=True, calls=calls, quota=quota)[0]


def test_two_gemini_5xx_only_allow_one_gated_comparison(tmp_path):
    report = _busy_report(47)
    report["processing_errors"] = [{"raw_item_id": i, "error_type": "GeminiWorkerError",
        "error_phase": "http_error_5xx", "scope": "gemini_5xx"} for i in [6, 7]]
    report["hosted_gpt_fallback"] = {"status": "processed", "materials": [
        {"raw_item_id": 6, "status": "human_review"}, {"raw_item_id": 7, "status": "blocked"}]}
    calls = [{"status": "failed", "provider": "gemini", "task": "rank",
              "error_phase": "http_error_5xx"}] * 2
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    assert not runtime._queue_decision(tmp_path, calls=calls)[0]
    ready = {"last_editorial_at": datetime.now(UTC).isoformat()}
    assert runtime._schedule_queue(ready, tmp_path, queue_only=False, calls=calls,
                                   quota=None) == (True, "gemini_recheck")
    assert not runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=calls,
                                       quota=None)[0]
    assert not runtime.queue_cadence.can_recheck(report, calls[1:], None)


@pytest.mark.parametrize("change", ["no_progress", "small", "missing", "no_provider", "quota"])
def test_series_stops_when_extra_pass_cannot_continue(tmp_path, change):
    report = {**_busy_report(), "queue_only": True}
    calls = [{"provider": "gemini", "task": "rank", "status": "completed"}]
    if change == "no_progress":
        report["first_attempts"]["started"] = 0
    elif change == "small":
        report["remaining_eligible_count"] = 4
    elif change == "missing":
        del report["queue_only"]
    elif change == "no_provider":
        calls.clear()
    elif change == "quota":
        report["quota_deferred_count"] = 1
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    ready = {"queue_series": {"kind": "backlog", "done": 0}}
    assert not runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=calls,
                                       quota=None)[0]
    assert "queue_series" not in ready


@pytest.mark.parametrize("reason", ["isolated_format_error", "recovered_gemini_5xx"])
def test_one_confirmed_incident_does_not_cancel_other_first_attempts(tmp_path, reason):
    full = datetime.now(UTC)
    ready = {"last_editorial_at": full.isoformat(),
             "finished_at": (full + timedelta(minutes=9)).isoformat(),
             "queue_series": {"kind": "backlog", "done": 0}}
    report, calls = _recovered_http_report()
    report.update(queue_only=True, scope_limited=True, first_attempts={"started": 10},
                  processed_raw_item_ids=list(range(8, 17)))
    if reason == "isolated_format_error":
        # Отдельная карточка ждёт ручной проверки, работа по ней не возобновляется.
        report["processing_errors"] = [{"raw_item_id": 7, "error_type": "StructuredOutputError",
                                         "scope": "material_format"}]
        report["hosted_gpt_fallback"]["materials"][0].update(
            lifecycle_state="waiting", lifecycle_reason="waiting_for_owner_review_preparation")
        calls.pop(0)
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    pending, why = runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=calls,
                                           quota=None)
    assert pending and why.startswith("queue_pressure_after_")
    assert ready["queue_series"]["isolated"] is True
    ready["finished_at"] = (full + timedelta(minutes=15)).isoformat()
    assert not runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=calls, quota=None)[0]
    assert "queue_series" not in ready


@pytest.mark.parametrize("seconds,allowed", [(1079, True), (1080, False), (1341, False)])
def test_next_pass_needs_room_for_the_pause(tmp_path, seconds, allowed):
    full = datetime.now(UTC)
    ready = {"last_editorial_at": full.isoformat(),
             "finished_at": (full + timedelta(seconds=seconds)).isoformat(),
             "queue_series": {"kind": "backlog", "done": 1}}
    (tmp_path / "server-report.json").write_text(json.dumps({**_busy_report(), "queue_only": True}))
    calls = [{"provider": "gemini", "status": "completed", "task": "rank"}]
    pending, reason = runtime._schedule_queue(ready, tmp_path, queue_only=True, calls=calls,
                                              quota=None)
    assert pending is allowed
    assert reason == ("queue_pressure" if allowed else "queue_window_closed")


def test_queue_series_rejects_stale_or_malformed_state():
    now = datetime.now(UTC)
    full = now - timedelta(minutes=15)
    last = now - timedelta(minutes=5)
    series = {"full": full.isoformat(), "last": last.isoformat(), "done": 1, "kind": "backlog"}
    state = {"last_editorial_at": full.isoformat(), "queue_series": series,
             "last_intake_ok_at": now.isoformat(), "queue_pass_pending": True}
    assert runtime.queue_pass_due(state, now)
    assert not runtime.queue_pass_due(state, now + timedelta(minutes=7))
    for update in ({"full": "stale"}, {"last": None}, {"done": False}, {"done": 3},
                   {"kind": "recheck"}, {"last": now.isoformat()}, {"last": "invalid"}):
        state["queue_series"] = {**series, **update}
        assert not runtime.queue_pass_due(state, now)


def test_intake_quota_cancels_already_pending_pass(context, tmp_path, monkeypatch):
    store, _ = context
    store.state.update(queue_pass_pending=True,
                       last_editorial_at=(datetime.now(UTC) - timedelta(minutes=12)).isoformat())

    def child(command, env):
        directory = Path(env["DATABASE_URL"].removeprefix("sqlite:///")).parent
        output = directory / "runs" / "intake"
        output.mkdir(parents=True)
        (output / "server-report.json").write_text('{"status":"PRIMARY_PARTIAL"}')
        (output / "ai-calls.jsonl").write_text('{"error_phase":"http_error_429"}')
        return 0

    monkeypatch.setattr(runtime, "run_child", child)
    assert execute(context, tmp_path, monkeypatch, mode="auto") == 0
    assert store.state["last_intake_ok_at"]
    assert store.state["queue_pass_pending"] is False


def test_interrupted_projection_has_already_released_writer(context, tmp_path, monkeypatch):
    def stop(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(runtime, "run_child", lambda *args: 0)
    monkeypatch.setattr(runtime, "export_public", stop)
    with pytest.raises(KeyboardInterrupt):
        runtime.execute(*context, work=tmp_path / "work", output=tmp_path / "public.json",
                        folder="folder_id_1", mode="intake", environment={
                            "ACTIONS_CUTOVER_CONFIRMED": "true", "GITHUB_REPOSITORY": runtime.REPO,
                            "GITHUB_REF": "refs/heads/main"})
    assert context[0].state["status"] == "ready"
    assert context[0].state["generation"] == context[0].state["attempt"]
    assert not (tmp_path / "public.json").exists()


@pytest.mark.parametrize("offered,chosen,matched,decision", [
    ([12, 13], 12, 1, "skipped"), ([13], 13, 0, None), ([11, 12], 11, 2, "blocked"),
    ([True, 13], False, None, None), ([13, 13], "12", None, None),
    (list(range(3, 13)), 12, 2, "skipped"), (list(range(2, 13)), 12, None, "skipped"),
])
def test_hosted_gpt_matches_quota_without_exporting_waiting_ids(
    tmp_path, capsys, offered, chosen, matched, decision,
):
    (tmp_path / "server-report.json").write_text(json.dumps({
        "quota_fallback_ids": offered, "batch_preselection": {"pressure_media_id": chosen},
        "first_attempts": {"media_pressure_seconds": 500},
        "hosted_gpt_fallback": {"status": "processed", "materials": [
            {"raw_item_id": 11, "status": "blocked"},
            {"raw_item_id": 12, "status": "skipped"},
            {"raw_item_id": 13, "status": "PRIVATE"},
        ]},
    }))
    runtime._report_hosted_gpt(tmp_path)
    summary = json.loads(capsys.readouterr().out)["hosted_gpt_fallback"]
    assert summary.get("quota_matched_count") == matched
    assert summary.get("media_pressure_status") == decision
    assert "PRIVATE" not in str(summary) and "13" not in str(summary)


def test_quota_tail_counts_only_decisions_and_hides_unclaimed_ids(tmp_path, capsys):
    (tmp_path / "server-report.json").write_text(json.dumps({
        "quota_fallback_ids": [11, 12, 13, 14, 15],
        "quota_media_tail_ids": [12, 13, 14, 15],
        "hosted_gpt_fallback": {"status": "budget_or_provider_unavailable", "materials": [
            {"raw_item_id": 11, "status": "ready"},
            {"raw_item_id": 12, "status": "skipped"},
            {"raw_item_id": 13, "status": "waiting"},
            {"raw_item_id": 14, "status": "failed"},
        ]},
    }))
    runtime._report_hosted_gpt(tmp_path)
    summary = json.loads(capsys.readouterr().out)["hosted_gpt_fallback"]
    assert summary["quota_matched_count"] == 4
    assert summary["quota_tail_offered"] == 4 and summary["quota_tail_decided"] == 1
    assert "15" not in str(summary)


def test_hosted_gpt_reports_both_packets_and_only_public_primary_omissions(tmp_path, capsys):
    (tmp_path / "server-report.json").write_text(json.dumps({
        "processing_errors": [{"raw_item_id": 11}, {"raw_item_id": 12}],
        "hosted_gpt_fallback": {
            "status": "processed", "packet_sizes": [5, 5],
            "materials": [{"raw_item_id": k, "status": "skipped", "call_offset": k}
                          for k in range(1, 11)],
            "omitted": {"11": "deadline", "12": "PRIVATE", "13": "not_pending"},
        },
    }))
    runtime._report_hosted_gpt(tmp_path)
    result = json.loads(capsys.readouterr().out)["hosted_gpt_fallback"]
    assert len(result["materials"]) == 10 and result["packet_sizes"] == [5, 5]
    assert result["primary_omitted"] == [{"raw_item_id": 11, "reason": "deadline"}]
    assert "PRIVATE" not in str(result) and "call_offset" not in str(result)


def test_hosted_gpt_audit_omissions_only_count_known_reasons(tmp_path, capsys):
    (tmp_path / "server-report.json").write_text(json.dumps({
        "deferred_audit_ids": [101, 102, 103],
        "lifecycle_fallback_ids": [102, 103, 105],
        "quota_fallback_ids": [104],
        "hosted_gpt_fallback": {
            "status": "processed", "materials": [{"raw_item_id": 103, "status": "skipped"}],
            "omitted": {"101": "deadline", "102": "PRIVATE", "103": "capacity",
                        "104": "not_pending", "105": "deadline"},
        },
    }))
    runtime._report_hosted_gpt(tmp_path)
    result = json.loads(capsys.readouterr().out)["hosted_gpt_fallback"]
    assert result["audit_omitted_counts"] == {"deadline": 1}
    assert result["lifecycle_omitted_counts"] == {"deadline": 1}
    assert result["quota_omitted_counts"] == {"not_pending": 1}
    assert not any(s in str(result) for s in ("101", "102", "104", "105", "PRIVATE"))


def test_hosted_gpt_stop_coordinates_do_not_export_provider_data(tmp_path, capsys):
    (tmp_path / "server-report.json").write_text(json.dumps({"hosted_gpt_fallback": {
        "status": "budget_or_provider_unavailable", "stop_reason": "call_budget",
        "not_started_count": 2, "model_calls": 22, "details": "PRIVATE",
    }}))
    runtime._report_hosted_gpt(tmp_path)
    result = json.loads(capsys.readouterr().out)["hosted_gpt_fallback"]
    assert result["stop_reason"] == "call_budget"
    assert result["not_started_count"] == 2
    assert "PRIVATE" not in str(result)
