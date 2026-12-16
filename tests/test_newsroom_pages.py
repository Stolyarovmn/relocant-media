import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from relocant_media.ops.newsroom_export import snapshot
from relocant_media.ops.newsroom_merge import merge
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.storage.models import (
    Base,
    EditorialRun,
    Post,
    PostSnapshot,
    RawItem,
    Source,
    Submission,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("workflow,sha", [
    ("newsroom-pages.yml", "${{ needs.build.outputs.revision }}"),
    ("editorial-actions.yml", "${{ github.sha }}"),
])
def test_pages_deploy_requires_current_code_after_acquiring_its_slot(workflow, sha):
    path = ROOT / ".github/workflows" / workflow
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    job = data["jobs"]["deploy"]
    guard, deploy, *_cloudflare = job["steps"]
    assert guard["env"]["EXPECTED_SHA"] == sha
    assert "git/ref/heads/main" in guard["run"]
    assert deploy["if"] == "steps.current.outputs.deploy == 'true'"
    assert (job.get("concurrency") or data["concurrency"])["group"] == "newsroom-pages"


@pytest.mark.parametrize("workflow,sha", [
    ("newsroom-pages.yml", "${{ needs.build.outputs.revision }}"),
    ("editorial-actions.yml", "${{ github.sha }}"),
])
def test_cloudflare_copy_follows_the_same_guarded_pages_artifact(workflow, sha):
    path = ROOT / ".github/workflows" / workflow
    job = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["deploy"]
    steps = job["steps"]
    check, download, upload, readback = steps[2:]
    assert job["env"]["EXPECTED_SHA"] == sha
    assert check["if"] == "steps.current.outputs.deploy == 'true'"
    guarded = "steps.current.outputs.deploy == 'true' && steps.cloudflare.outputs.ready == 'true'"
    assert download["if"] == guarded and upload["if"] == guarded
    assert download["with"]["name"] == steps[1]["with"]["artifact_name"]
    # The token reaches only the two steps that need it, never the main-ref guard.
    assert "CLOUDFLARE_API_TOKEN" not in job["env"]
    assert "CLOUDFLARE_API_TOKEN" not in steps[0].get("env", {})
    assert upload["env"]["CLOUDFLARE_API_TOKEN"] == "${{ secrets.CLOUDFLARE_API_TOKEN }}"
    assert int(job["env"]["CLOUDFLARE_MAX_FILE_BYTES"]) == 25 * 1024 * 1024
    assert '-size +"$CLOUDFLARE_MAX_FILE_BYTES"c' in upload["run"]
    assert job["env"]["WRANGLER_VERSION"].count(".") == 2
    assert '"wrangler@$WRANGLER_VERSION" pages deploy' in upload["run"]
    assert upload["id"] == "cloudflare_publish"
    assert readback["if"] == "steps.cloudflare_publish.outcome == 'success'"
    assert readback["continue-on-error"]
    assert "CLOUDFLARE_API_TOKEN" not in readback["env"]
    assert "map/incidents.json map/events.json" in readback["run"]
    assert 'cmp -s "$SITE_DIR/$file" "$observed"' in readback["run"]


def test_largest_public_file_fits_cloudflare_pages_limit(tmp_path: Path) -> None:
    from relocant_media.ops.pages_assets import copy_assets

    copy_assets(ROOT, tmp_path)
    largest = max(path.stat().st_size for path in tmp_path.rglob("*") if path.is_file())
    assert largest <= 25 * 1024 * 1024


def test_catalog_separates_cities_and_unknown_runtime() -> None:
    result = snapshot(ROOT)
    bg, ns = result["cities"]
    assert bg["id"] == "belgrade" and ns["id"] == "novi_sad"
    assert bg["items"] is None and bg["counts"] is None
    assert ns["items"] is None and ns["counts"] is None
    assert len([s for s in bg["sources"] if s["platform"] == "telegram"]) >= 14
    assert all(s["runtime_enabled"] is None for s in bg["sources"])
    assert not any(s["url"] == "https://t.me/s/afisha_rs" for s in ns["sources"])
    viber = [s for s in bg["sources"] if s["platform"] == "viber"]
    assert viber and all(s["configured_status"] == "catalog_only" for s in viber)


def test_public_projection_is_read_only_and_does_not_leak_private_material() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for sid, ownership in [("official", "official"), ("private", "unknown")]:
            session.add(Source(id=sid, city="belgrade", name=sid, url="https://example.org/",
                               source_type="news", trust=Decimal("1"), ownership=ownership))
        session.flush()
        for sid, title in [("official", "Public transport notice"), ("private", "PRIVATE_NAME")]:
            raw = RawItem(source_id=sid, external_id=sid, url=f"https://example.org/{sid}",
                          title=title, body="PRIVATE_BODY", published_at=datetime.now(UTC))
            session.add(raw)
            session.flush()
            session.add(EditorialRun(raw_item_id=raw.id,
                outcome={"status": "human_review", "reason": "PRIVATE_NAME / token=SECRET",
                         "_delivery_failure": "timeout" if sid == "official" else "SECRET",
                         "draft": {"body": "PRIVATE_DRAFT"},
                         "_package": {"reviews": [{"role": "facts", "verdict": "hold",
                             "score": 40, "reviewer_id": "SECRET", "flags": ["PRIVATE_NAME"]}]}},
                evidence={"secret": "SECRET"}, delivery_status="uncertain"))
        session.add(Submission(kind="tip", payload={"city": "belgrade", "text": "PRIVATE_TIP"}))
        session.commit()
        before = [(r.raw_item_id, r.delivery_status, r.outcome)
                  for r in session.scalars(select(EditorialRun))]
        result = snapshot(ROOT, session)
        serialized = json.dumps(result)
        for secret in ("PRIVATE_NAME", "PRIVATE_BODY", "PRIVATE_DRAFT", "PRIVATE_TIP", "SECRET"):
            assert secret not in serialized
        assert "Public transport notice" in serialized
        bg = result["cities"][0]
        assert bg["counts"] == {"uncertain": 2}
        assert bg["delivery_checks"]["uncertain_send"] == 2
        assert [item.get("delivery_failure") for item in bg["items"]
                if item["source_id"] == "official"] == ["timeout"]
        assert all(item["discovered_by"] is None for item in bg["items"])
        assert all(item["reviews"][0]["verdict"] == "hold" for item in bg["items"])
        assert any(item['url'] == 'https://example.org/official' for item in bg['items'])
        assert all(item['url'] is None for item in bg['items'] if item['source_id'] == 'private')
        assert not session.dirty and not session.new and not session.deleted
        after = [(r.raw_item_id, r.delivery_status, r.outcome)
                 for r in session.scalars(select(EditorialRun))]
        assert before == after


def test_projection_reads_anchors_in_one_batch_even_without_editorial_run() -> None:
    def measured(count: int) -> int:
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            session.add(Source(id="official", city="belgrade", name="official",
                               url="https://example.org/", source_type="news",
                               trust=Decimal("1"), ownership="official"))
            session.flush()
            for number in range(count):
                session.add(RawItem(source_id="official", external_id=str(number),
                    url=f"https://example.org/{number}", title=f"Notice {number}",
                    body=f"PRIVATE_BODY {number}", published_at=datetime.now(UTC)))
            session.commit()
        reads = []

        @event.listens_for(engine, "before_cursor_execute")
        def record(conn, cursor, statement, params, context, many):
            if statement.lstrip().startswith("SELECT"):
                reads.append(statement)

        try:
            with Session(engine) as session:
                result = snapshot(ROOT, session)
                items = result["cities"][0]["items"]
                assert len(items) == count
                assert {row["title"] for row in items} == {f"Notice {n}" for n in range(count)}
                assert all(row["reviews"] == [] for row in items)
                assert "PRIVATE_BODY" not in json.dumps(result)
                return len(reads)
        finally:
            engine.dispose()

    assert measured(1) == measured(50)


def test_cli_missing_database_does_not_create_queue(tmp_path: Path) -> None:
    database = tmp_path / "does-not-exist.sqlite"
    result = subprocess.run([sys.executable, "-m", "relocant_media.ops.newsroom_export",
                             "--database", str(database), "--output", str(tmp_path / "data.json")],
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert not database.exists()
    assert not (tmp_path / "data.json").exists()


def test_daily_brief_uses_unique_sends_and_only_latest_confirmed_view_measurements():
    observed = datetime(2026, 11, 23, 22, tzinfo=UTC)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Source(id="reader", city="belgrade", name="reader", url="https://example.org",
                           source_type="reader_report", trust=Decimal("1"), ownership="unknown"))
        session.flush()

        def add_publication(message, sent_at, delivery):
            post = Post(city="belgrade", status="sent", category="city",
                        title="PRIVATE_TITLE", body="PRIVATE_BODY", confidence=Decimal("1"),
                        telegram_message_id=message, published_at=sent_at)
            session.add(post)
            session.flush()
            if delivery:
                raw = RawItem(source_id="reader", external_id=str(post.id),
                              url=f"https://example.org/{post.id}", title="PRIVATE_TITLE",
                              body="PRIVATE_BODY")
                session.add(raw)
                session.flush()
                session.add(EditorialRun(raw_item_id=raw.id, post_id=post.id,
                                         evidence={}, outcome={"reason": "approved"},
                                         delivery_status=delivery))
            return post

        first = add_publication(101, observed - timedelta(hours=4), "sent")
        add_publication(101, observed - timedelta(hours=3), "sent")
        add_publication(102, observed, "sent")
        add_publication(100, observed - timedelta(hours=24), "sent")
        add_publication(103, observed, "uncertain")
        add_publication(104, observed, None)
        add_publication(105, observed + timedelta(seconds=1), "sent")
        session.add_all([
            PostSnapshot(post_id=first.id, captured_at=observed - timedelta(hours=5), views=100),
            PostSnapshot(post_id=first.id, captured_at=observed - timedelta(hours=1), views=10),
            PostSnapshot(post_id=first.id, captured_at=observed, views=12),
            PostSnapshot(post_id=first.id, captured_at=observed + timedelta(seconds=1), views=200),
        ])
        session.commit()
        result = snapshot(ROOT, session, observed_at=observed)
        brief = result["cities"][0]["daily_brief"]
        assert brief == {"timezone": "Europe/Belgrade", "days": [
            {"local_date": "2026-11-22", "post_count": 1, "message_ids": [100],
             "composition": {"standalone": 1, "roundups": 0, "materials": 1, "unclassified": 0},
             "primary_cycles": None,
             "views": None, "measured_posts": 0},
            {"local_date": "2026-11-23", "post_count": 2, "message_ids": [101, 102],
             "composition": {"standalone": 1, "roundups": 0, "materials": 1, "unclassified": 1},
             "primary_cycles": None,
             "views": 12, "measured_posts": 1},
        ]}
        brief["days"][0]["private_title"] = "SECRET"
        result["cities"][0]["delivery_checks"]["private_token"] = "SECRET"
        projected = merge(snapshot(ROOT), result)["cities"][0]
        safe = json.dumps([projected["daily_brief"], projected["delivery_checks"]])
        assert "SECRET" not in safe and "PRIVATE" not in safe
        assert not session.dirty and not session.new


def test_daily_cycles_use_local_start_time_and_all_primary_attempts_only():
    observed = datetime(2026, 11, 23, 22, tzinfo=UTC)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Source(id="reader", city="belgrade", name="reader", url="https://example.org",
                           source_type="reader_report", trust=Decimal("1"), ownership="unknown"))

        def run(number, hours, status, count, *, key="editorial-primary:belgrade"):
            start = observed - timedelta(hours=hours)
            errors = [{"raw_item_id": 1, "private": "SECRET"}] * (count or 0)
            session.add(SchedulerRun(
                id=number, task_key=key, task_type="editorial_primary", city="belgrade",
                status=status, started_at=start, finished_at=start + timedelta(minutes=1),
                scheduled_for=start, details={"processing_errors": errors} if count is not None
                else {"error_type": "SECRET"},
            ))

        run(1, 24, "partial", 1)
        run(2, 23, "partial", 3)  # Полночь в Белграде.
        run(3, 9, "partial", 1)
        run(4, 8, "failed", None)
        run(5, 6, "success", 0)
        run(6, 4, "partial", 8, key="editorial-primary:belgrade:submissions")
        run(7, -1, "partial", 9)
        session.commit()
        result = snapshot(ROOT, session, observed_at=observed)
        brief = merge(snapshot(ROOT), result)["cities"][0]["daily_brief"]
        assert "SECRET" not in json.dumps(brief)
        yesterday, today = brief["days"]
        assert yesterday["primary_cycles"]["processing_errors"] == 1
        assert today["primary_cycles"] == {
            "runs": 4, "runs_with_errors": 2, "processing_errors": 4, "missing_counts": 1,
            "failed_runs": 1, "last_run_id": 5, "last_errors": 0,
        }


def test_build_does_not_retimestamp_runtime_or_cross_city() -> None:
    catalog = snapshot(ROOT)
    old = "2026-10-20T10:00:00+00:00"
    runtime = {"schema_version": 1, "mode": "public_read_only", "secret": "SECRET",
               "cities": [{"id": "belgrade", "observed_at": old, "runtime_status": "available",
                           "runtime_source_count": 1, "items": [], "counts": {},
                           "total_events": 0, "secret": "SECRET"}]}
    result = merge(catalog, runtime)
    assert result["cities"][0]["observed_at"] == old
    assert result["cities"][1]["items"] is None
    assert "SECRET" not in json.dumps(result)


def test_after_cycle_records_missing_credential_without_network(
    tmp_path: Path, monkeypatch,
) -> None:
    from relocant_media.ops import newsroom_after_cycle

    monkeypatch.setenv("DATABASE_URL", "sqlite:////canonical.sqlite")
    monkeypatch.delenv("NEWSROOM_GITHUB_TOKEN", raising=False)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(sys, "argv", ["after-cycle", "--output", str(tmp_path)])
    import pytest
    with pytest.raises(SystemExit):
        newsroom_after_cycle.main()
    status = json.loads((tmp_path / "newsroom-refresh.json").read_text())
    assert status["export"] == "completed"
    assert status["upload"] == "credential_not_configured"
    assert len(calls) == 1


def test_runtime_merge_drops_nested_unapproved_fields() -> None:
    runtime = snapshot(ROOT)
    runtime["cities"][0].update(items=[{
        "raw_item_ids": [1], "state": "review", "secret": "SECRET",
        "reviews": [{"role": "facts", "verdict": "hold", "prompt": "SECRET"}],
    }], last_cycle={"status": "FAILED", "payload": "SECRET", "jev": {
        "mode": "shadow_only", "token": "SECRET", "signals": [{
            "raw_item_id": 1, "prompt": "SECRET", "practical_value_probability": 0.2,
        }],
    }})
    result = merge(snapshot(ROOT), runtime)
    assert "SECRET" not in json.dumps(result)
    assert result["cities"][0]["items"][0]["reviews"][0]["verdict"] == "hold"


def test_upload_uses_sha_and_allowlist_without_transmitting_private_fields(
    tmp_path: Path, monkeypatch,
) -> None:
    import httpx

    from relocant_media.ops import newsroom_publish

    payload = snapshot(ROOT)
    payload["private_payload"] = "PRIVATE_SECRET"
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(payload))
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "/git/ref/" in request.url.path:
            return httpx.Response(200, json={"object": {"sha": "main-sha"}})
        if request.method == "GET":
            return httpx.Response(200, json={"sha": "old-sha"})
        return httpx.Response(200, json={})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(handler)))
    newsroom_publish.publish(path, "test-only-token")
    sent = json.loads(requests[-1].content)
    import base64
    assert sent["sha"] == "old-sha" and sent["branch"] == "newsroom-data"
    assert b"PRIVATE_SECRET" not in base64.b64decode(sent["content"])


def test_server_cycle_hook_remains_executable() -> None:
    assert (ROOT / "deploy/server/run-cycle.sh").stat().st_mode & 0o111


def test_pages_workflows_use_matching_artifacts_unique_per_run_and_attempt() -> None:
    import yaml

    for filename in ("newsroom-pages.yml", "editorial-actions.yml"):
        workflow = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())
        steps = [step for job in workflow["jobs"].values() for step in job["steps"]]
        upload = next(step for step in steps
                      if step.get("uses", "").startswith("actions/upload-pages-artifact@"))
        deploy = next(step for step in steps
                      if step.get("uses", "").startswith("actions/deploy-pages@"))
        name = upload["with"]["name"]
        assert "${{ github.run_id }}" in name
        assert "${{ github.run_attempt }}" in name
        assert deploy["with"]["artifact_name"] == name


def test_archive_export_does_not_refresh_observation_time(tmp_path: Path) -> None:
    from relocant_media.storage.sqlite_schema import initialize_sqlite
    database = tmp_path / 'archive.sqlite3'
    initialize_sqlite(database)
    engine = create_engine(f'sqlite:///{database}')
    with Session(engine) as session:
        session.add(Source(id='official', city='belgrade', name='Official',
                           url='https://example.org', source_type='news', trust=Decimal('1')))
        session.commit()
    engine.dispose()
    output = tmp_path / 'public.json'
    observed = '2026-01-01T23:30:00+00:00'
    result = subprocess.run([sys.executable, '-m', 'relocant_media.ops.newsroom_export',
        '--database', str(database), '--output', str(output), '--observed-at', observed],
        capture_output=True, text=True)
    assert result.returncode == 0
    bg, ns = json.loads(output.read_text(encoding='utf-8'))['cities']
    assert bg['observed_at'] == observed
    flow = bg['editorial_flow']
    assert datetime.fromisoformat(flow['observed_at']) == datetime.fromisoformat(observed)
    assert flow['timezone'] == 'Europe/Belgrade'
    assert flow['days'][-1]['local_date'] == '2026-01-02'
    assert ns['observed_at'] is None and ns['runtime_status'] == 'unavailable'


def test_legacy_empty_city_is_not_a_running_newsroom() -> None:
    runtime = snapshot(ROOT)
    runtime['cities'][1].update(runtime_status='available', counts={}, total_events=0,
                                items=[], observed_at='2026-10-24T09:24:05+00:00')
    city = merge(snapshot(ROOT), runtime)['cities'][1]
    assert city['runtime_status'] == 'unavailable'
    assert city['observed_at'] is None and city['counts'] is None


def test_coverage_is_allowlisted_city_scoped_and_survives_rebuild() -> None:
    from relocant_media.ops.public_observations import public_coverage

    runtime = snapshot(ROOT)
    bg = runtime['cities'][0]
    bg.update(runtime_status='available', runtime_source_count=1)
    audit = {'city': 'belgrade', 'observed_at': '2026-10-26T12:00:00+00:00',
             'scope': 'editorial_discovery', 'private': 'PRIVATE_TEXT', 'sources': [
                 {'channel': 'Serbia', 'status': 'dated_messages', 'leads': 2,
                  'body': 'PRIVATE_TEXT', 'url': 'https://private.example/SECRET'},
                 {'channel': 'SECRET', 'status': 'access_error'},
             ]}
    bg['last_cycle'] = {'messenger_coverage': public_coverage(audit, bg['sources'])}
    result = merge(snapshot(ROOT), runtime)
    coverage = result['cities'][0]['last_cycle']['messenger_coverage']
    assert coverage['interval_coverage'] == 'partial'
    assert coverage['sources'][0]['leads'] == 2
    assert len(coverage['sources']) == 1
    assert 'PRIVATE_TEXT' not in json.dumps(result) and 'SECRET' not in json.dumps(result)
    assert 'last_cycle' not in result['cities'][1]
    audit['scope'] = 'submissions_only'
    safe = public_coverage(audit, bg['sources'])
    assert public_coverage(safe, bg['sources'])['interval_coverage'] == 'not_checked'


def test_malformed_coverage_does_not_abort_checkpoint_projection() -> None:
    from relocant_media.ops.public_observations import public_coverage

    sources = snapshot(ROOT)['cities'][0]['sources']
    for rows in (None, 123, {'channel': 'Serbia'}):
        assert public_coverage({'city': 'belgrade', 'sources': rows}, sources) is None
    safe = public_coverage({'city': 'belgrade', 'sources': [
        {'channel': 'Serbia', 'status': [], 'leads': 'PRIVATE_TEXT'},
        {'source_id': ['SECRET'], 'status': 'access_error'},
    ]}, sources)
    assert len(safe['sources']) == 1
    assert safe['sources'][0]['status'] == 'not_checked'
    assert safe['sources'][0]['leads'] is None


@pytest.mark.parametrize("errors,fallback", [
    ([{"raw_item_id": 1, "error_type": "ValueError", "private": "PRIVATE_ERROR"}], True),
    ([], False),
])
def test_partial_cycle_health_survives_export_and_merge(tmp_path, monkeypatch, errors, fallback):
    from relocant_media.ops import newsroom_export

    report = {"status": "PRIMARY_PARTIAL", "processing_errors": errors,
              "fallback_required": fallback}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    output = tmp_path / "public.json"
    monkeypatch.setattr(sys, "argv", ["export", "--root", str(ROOT), "--output", str(output),
                                      "--run-directory", str(tmp_path)])
    newsroom_export.main()
    exported = json.loads(output.read_text())
    result = merge(snapshot(ROOT), exported)
    for payload in (exported, result):
        cycle = payload["cities"][0]["last_cycle"]
        assert cycle["processing_error_count"] == len(errors)
        assert cycle["fallback_required"] is fallback
        assert "PRIVATE_ERROR" not in json.dumps(payload)
    assert "last_cycle" not in result["cities"][1]


def test_hosted_gpt_projection_only_keeps_known_status_and_counts(tmp_path):
    from relocant_media.ops.newsroom_export import public_cycle

    report = {"status": "PRIMARY_PARTIAL", "run_id": 17, "fallback_required": True,
              "hosted_gpt_fallback": {
                  "status": "budget_or_provider_unavailable", "stop_reason": "time_budget",
                  "model_calls": 3, "not_started_count": 2, "reason": "SECRET",
                  "materials": [{"raw_item_id": 923, "status": "ready", "title": "SECRET"},
                                {"status": "failed"}, {"status": "SECRET"}],
              }}
    (tmp_path / "server-report.json").write_text(json.dumps(report))
    cycle = public_cycle(tmp_path, [])
    expected = {"status": "budget_or_provider_unavailable", "stop_reason": "time_budget",
                "model_calls": 3, "not_started_count": 2,
                "decisions": {"ready": 1, "failed": 1, "unknown": 1}}
    assert cycle["hosted_gpt_fallback"] == expected
    assert "SECRET" not in json.dumps(cycle)
    assert cycle["run_id"] == 17 and cycle["fallback_required"]
    runtime = snapshot(ROOT)
    runtime["cities"][0]["last_cycle"] = cycle
    cycle["hosted_gpt_fallback"]["decisions"].update(blocked=True, waiting=-1, SECRET=5)
    cycle["hosted_gpt_fallback"].update(reason="SECRET", materials=[{"title": "SECRET"}])
    safe = merge(snapshot(ROOT), runtime)["cities"][0]["last_cycle"]
    assert safe["hosted_gpt_fallback"] == expected
    cycle["hosted_gpt_fallback"]["status"] = "SECRET"
    assert "hosted_gpt_fallback" not in merge(snapshot(ROOT), runtime)["cities"][0]["last_cycle"]


def test_cycle_health_unknown_is_not_reported_as_clean():
    for count, fallback in [(None, None), (-1, "PRIVATE_ERROR"), (True, {})]:
        runtime = snapshot(ROOT)
        runtime["cities"][0]["last_cycle"] = {
            "status": "PRIMARY_PARTIAL", "processing_error_count": count,
            "fallback_required": fallback}
        cycle = merge(snapshot(ROOT), runtime)["cities"][0]["last_cycle"]
        assert cycle["processing_error_count"] is None
        assert cycle["fallback_required"] is None


def test_dashboard_distinguishes_provider_rejection_cooldown_and_unknown_fallback() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the dashboard")
    subprocess.run(
        [node, "-e", r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const parent = {
  children: [],
  replaceChildren() { this.children = []; },
  append(child) { this.children.push(child.textContent); },
};
const ctx = {
  parent, document: {
    getElementById: () => ({ addEventListener() {} }),
    createElement: () => ({}),
  },
  fetch: () => new Promise(() => {}),
  setInterval() {},
};
vm.runInNewContext(fs.readFileSync('web/newsroom/app.js', 'utf8') + `
renderCycle(parent, {
  fallback_required: true,
  ai_calls: [
    {error_phase: 'http_error_429', status: 'failed'},
    {error_phase: 'quota_cooldown', status: 'failed'},
    {error_phase: 'private-value', status: 'failed'},
  ],
});
`, ctx);
assert.match(parent.children[0], /HTTP 429 от провайдера/);
assert.match(parent.children[1], /Пропущено: пауза/);
assert.match(parent.children[2], /failed/);
assert.doesNotMatch(parent.children.join(' '), /private-value/);
assert.match(parent.children[4], /результат не подтверждён/);
vm.runInNewContext(`renderCycle(parent, {fallback_required: true, hosted_gpt_fallback:
 {status: 'processed', decisions: {ready: 2, failed: 1, SECRET: 1}}})`, ctx);
assert.match(parent.children[1], /запрошен · GPT — готово 2, ошибок 1/);
assert.doesNotMatch(parent.children[1], /не подтверждён|SECRET/);
vm.runInNewContext(`renderCycle(parent, {fallback_required: true, hosted_gpt_fallback:
 {status: 'budget_or_provider_unavailable', stop_reason: 'call_budget', not_started_count: 2,
  decisions: {blocked: 1}}})`, ctx);
assert.match(parent.children[1], /лимит вызовов, заблокировано 1, не начато 2/);
vm.runInNewContext('renderCycle(parent, {fallback_required: false})', ctx);
assert.match(parent.children[1], /не требуется/);
vm.runInNewContext('renderCycle(parent, {})', ctx);
assert.match(parent.children[1], /нет данных/);
"""],
        cwd=ROOT,
        check=True,
    )
