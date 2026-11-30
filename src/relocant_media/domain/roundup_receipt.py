"""Общая квитанция материалов, отправленных одним сообщением Telegram."""

import hashlib
import re
from dataclasses import dataclass
from html import escape
from typing import Any

from relocant_media.domain.source_locations import is_public_https_url

ROUNDUP_RECEIPT = "_news_roundup"
MAX_MEMBERS = 4
_HEADING = re.compile(r"<b>(?:\[тестовый запуск\] )?Новости Белграда · \d{1,2} [а-я]+</b>")


@dataclass(frozen=True)
class RoundupProof:
    raw_id: int
    title: str
    body: str
    outcome: dict[str, Any]


def roundup_entry(title: str, body: str, source_url: str) -> str:
    return (f"<b>{escape(title)}</b>\n{escape(body)}\n"
            f'<a href="{escape(source_url)}">Источник</a>')


def confirmed_roundup(
    message_id: int, members: list[RoundupProof],
) -> dict[str, Any] | None:
    if not 2 <= len(members) <= MAX_MEMBERS:
        return None
    receipt = members[0].outcome.get(ROUNDUP_RECEIPT)
    if not isinstance(receipt, dict):
        return None
    ids = receipt.get("member_ids")
    html = receipt.get("html")
    urls = receipt.get("source_urls")
    if (
        receipt.get("state") != "sent" or receipt.get("message_id") != message_id
        or not isinstance(ids, list) or any(type(raw_id) is not int for raw_id in ids)
        or sorted(ids) != sorted(member.raw_id for member in members)
        or not isinstance(urls, list) or len(urls) != len(ids)
        or any(not isinstance(url, str) or not is_public_https_url(url) for url in urls)
        or not isinstance(html, str) or not html
        or receipt.get("html_sha256") != hashlib.sha256(html.encode("utf-8")).hexdigest()
        or any(member.outcome.get(ROUNDUP_RECEIPT) != receipt for member in members)
    ):
        return None
    heading, _, _ = html.partition("\n\n")
    if not _HEADING.fullmatch(heading):
        return None
    entries = []
    by_id = {member.raw_id: member for member in members}
    for raw_id, url in zip(ids, urls, strict=True):
        member = by_id[raw_id]
        package = member.outcome.get("_package")
        event = package.get("event") if isinstance(package, dict) else None
        documents = event.get("documents") if isinstance(event, dict) else None
        if not isinstance(documents, list) or not any(
            isinstance(doc, dict) and doc.get("url") == url for doc in documents
        ):
            return None
        entries.append(roundup_entry(member.title, member.body, url))
    return receipt if html == "\n\n".join((heading, *entries, "#Сводка")) else None
