"""Post-run checks against actual delivery receipts; no model calls or sends."""

import argparse
import json
from html import escape
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from relocant_media.domain.draft_language import draft_language_reason
from relocant_media.domain.freshness import draft_date_reason
from relocant_media.domain.presentation import valid_title_presentation
from relocant_media.domain.roundup_receipt import ROUNDUP_RECEIPT, confirmed_roundup, roundup_body
from relocant_media.storage.models import EditorialRun, Post


def audit_cycle(session: Session, report: dict[str, Any]) -> dict[str, Any]:
    pins = report.get("pin_maintenance", {})
    intake = report.get("private_intake", {})
    checks = dict(
        primary_completed=report.get("status") in {"PRIMARY_OK", "PRIMARY_PARTIAL"},
        no_processing_errors=not report.get("processing_errors"),
        no_fallback_needed=report.get("fallback_required") is False,
        pin_maintenance_verified=report.get("channel_transport") == "disabled"
        or (bool(pins) and not pins.get("blocked") and pins.get("owner_action_required") is False),
        unique_receipts=True,
        receipts_match_database=True,
        russian_copy=True,
        title_prefix=True,
        absolute_dates=True,
        private_intake_healthy=intake.get("status") in
            (None, "disabled", "ready", "batch_collector"),
        private_feedback_healthy=report.get("private_feedback", {}).get("status")
            in (None, "disabled", "ready"),
    )
    ids = report.get("sent_message_ids", [])
    checks["unique_receipts"] = len(ids) == len(set(ids))
    messages = []
    for mid in ids:
        if type(mid) is not int or mid <= 0:
            checks["receipts_match_database"] = False
            continue
        rows = session.execute(
            select(Post, EditorialRun)
            .join(EditorialRun, EditorialRun.post_id == Post.id)
            .where(Post.telegram_message_id == mid, Post.city == "belgrade")
        ).all()
        valid = bool(rows) and all(run.delivery_status == "sent" for _, run in rows)
        members = [(run.raw_item_id, run.outcome) for _, run in rows]
        grouped = any(ROUNDUP_RECEIPT in outcome for _, outcome in members)
        if grouped:
            receipt = confirmed_roundup(mid, members)
            valid &= receipt is not None and all(
                f"<b>{escape(post.title)}</b>\n{escape(roundup_body(post.body))}\n"
                in receipt["html"] for post, _ in rows
            )
        else:
            valid &= len(rows) == 1 and ROUNDUP_RECEIPT not in rows[0][1].outcome
        checks["receipts_match_database"] &= valid
        if not valid:
            continue
        for post, _ in rows:
            checks["russian_copy"] &= draft_language_reason(post.title, post.body) is None
            checks["title_prefix"] &= valid_title_presentation(post.title)
            checks["absolute_dates"] &= draft_date_reason(post.title, post.body) is None
        post, run = rows[0]
        messages.append(
            dict(
                message_id=mid,
                post_id=post.id,
                raw_item_id=run.raw_item_id,
                title=post.title,
                language_reason=draft_language_reason(post.title, post.body),
                category=post.category,
                editorial_rule_version=post.editorial_rule_version,
                **({"roundup_member_ids": sorted(raw_id for raw_id, _ in members)}
                   if grouped else {}),
            )
        )
    passed = all(checks.values())
    status = ("passed" if ids else "passed_no_publications") if passed else "requires_review"
    return dict(
        status=status,
        checks=checks,
        messages=messages,
        ai_calls=0,
        telegram_sends=0,
        scope="Проверены сохранённые тексты и квитанции; вид Telegram сверяется отдельно.",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--run", type=Path, required=True)
    args = parser.parse_args()
    if not args.database.is_file():
        raise ValueError("existing database required")
    report = json.loads((args.run / "server-report.json").read_text(encoding="utf-8"))
    engine = create_engine(f"sqlite:///file:{args.database.resolve().as_posix()}?mode=ro&uri=true")
    try:
        with Session(engine) as session:
            result = audit_cycle(session, report)
    finally:
        engine.dispose()
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
