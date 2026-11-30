"""Общая квитанция материалов, отправленных одним сообщением Telegram."""

import hashlib
from typing import Any

from relocant_media.domain.topic_tags import is_draft_tag_line

ROUNDUP_RECEIPT = "_news_roundup"
MAX_MEMBERS = 4


def roundup_body(body: str) -> str:
    return "\n".join(line for line in body.split("\n") if not is_draft_tag_line(line)).strip()


def confirmed_roundup(
    message_id: int, members: list[tuple[int, dict[str, Any]]],
) -> dict[str, Any] | None:
    if not 2 <= len(members) <= MAX_MEMBERS:
        return None
    receipt = members[0][1].get(ROUNDUP_RECEIPT)
    if not isinstance(receipt, dict):
        return None
    ids = receipt.get("member_ids")
    html = receipt.get("html")
    if (
        receipt.get("state") != "sent" or receipt.get("message_id") != message_id
        or not isinstance(ids, list) or any(type(raw_id) is not int for raw_id in ids)
        or sorted(ids) != sorted(raw_id for raw_id, _ in members)
        or not isinstance(html, str) or not html
        or receipt.get("html_sha256") != hashlib.sha256(html.encode("utf-8")).hexdigest()
        or any(outcome.get(ROUNDUP_RECEIPT) != receipt for _, outcome in members)
    ):
        return None
    return receipt
