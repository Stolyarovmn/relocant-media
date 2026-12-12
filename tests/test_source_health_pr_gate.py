from pathlib import Path

import pytest
import yaml

from relocant_media.ops.source_health_pr_gate import baseline_targets, compare_health


def row(source_id: str, status: str = "error", **fields) -> dict:
    return {
        "id": source_id,
        "status": status,
        "url": f"https://{source_id}.example.test/",
        "strategy": "venue_feed",
        "type": "official_events",
        "error_type": "ValueError",
        "error_message": "definite missing title",
        **fields,
    }


def report(*rows: dict) -> dict:
    return {"online": True, "sources": list(rows)}


def test_only_same_error_from_unchanged_config_can_pass():
    known = row("known")
    changed = row("changed")
    absent = row("absent")
    regression = row("regression", error_message="new extraction failure")
    head = report(known, changed, absent, regression, row("healthy", "empty"))
    base = report(known, changed, row("regression"), row("healthy"))
    assert baseline_targets(head, {"changed"}) == ("known", "absent", "regression")
    assert compare_health(head, base, {"changed"}) == (("known",), (
        "changed", "absent", "regression",
    ))


def test_transport_failure_keeps_strict_gate_for_changed_source():
    head = report(row("flight", "transport_error", error_type="ConnectError"))
    assert baseline_targets(head, set()) == ()
    assert compare_health(head, None, set()) == ((), ())
    assert compare_health(head, None, {"flight"}) == ((), ("flight",))


def test_temporary_429_stays_visible_without_new_gate_for_unchanged_source():
    head = report(row("traffic", "partial", item_failures=[{
        "url": "https://example.test/update",
        "error_type": "HTTPStatusError",
        "error_message": "429 Too Many Requests",
    }]))
    base = report(row("traffic", "empty"))
    assert baseline_targets(head, set()) == ()
    assert compare_health(head, base, set()) == ((), ())
    assert compare_health(head, base, {"traffic"}) == ((), ("traffic",))
    assert head["sources"][0]["item_failures"][0]["error_message"] == "429 Too Many Requests"


def test_batch_error_worsening_and_changed_endpoint_are_blocking():
    old_item = {"url": "https://example.test/old", "error_type": "ValueError",
                "error_message": "invalid date"}
    new_item = {**old_item, "url": "https://example.test/new"}
    old = row("batch", item_failures=[old_item])
    head = row("batch", item_failures=[old_item, new_item])
    assert compare_health(report(old), report(old), set()) == (("batch",), ())
    assert compare_health(report(head), report(old), set()) == ((), ("batch",))
    moved = row("endpoint", url="https://moved.example.test/")
    assert compare_health(report(moved), report(row("endpoint")), set()) == ((), ("endpoint",))


def test_missing_signature_or_invalid_report_cannot_exempt_bad_source():
    malformed = row("bad", error_message="")
    assert compare_health(report(malformed), report(malformed), set()) == ((), ("bad",))
    with pytest.raises(ValueError, match="сетевой проверки"):
        compare_health(report(row("known")), {"online": False, "sources": []}, set())
    with pytest.raises(ValueError, match="Некорректная строка"):
        baseline_targets(report(row("known"), row("known")), set())


def test_pull_request_audit_has_independent_read_only_checks():
    path = Path(__file__).resolve().parents[1] / ".github/workflows/source-health.yml"
    text = path.read_text(encoding="utf-8")
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert "pull_request" in workflow["on"]
    assert "pull_request_target" not in workflow["on"]
    assert workflow["permissions"] == {"contents": "read"}
    assert "secrets." not in text
    steps = workflow["jobs"]["check"]["steps"]
    assert steps[0]["with"]["persist-credentials"] == "false"
    strict = next(
        step for step in steps if step.get("name") == "Strict audit changed source configs"
    )
    assert "!cancelled()" in strict["if"]
    assert "steps.audit" not in strict["if"]
    assert "--fail-on-partial" in strict["run"]
    assert "--fail-on-transport" in strict["run"]
    baseline = next(step for step in steps if "exact PR baseline" in step.get("name", ""))
    assert 'git worktree add --detach "$BASE_DIR" "$BASE_SHA"' in baseline["run"]
    assert "scripts/install_python.py" in baseline["run"]
