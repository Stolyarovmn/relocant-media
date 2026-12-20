"""Подсказки для извлечения цитат. Содержательную оценку выполняют модели."""

import re
from collections.abc import Iterable
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import urlsplit

from relocant_media.ai.models import ClaimSet, EvidenceCitation, EvidenceDocument
from relocant_media.domain.media_copies import PUBLIC_MEDIA_HOSTS


def public_article(documents: tuple[EvidenceDocument, ...]) -> EvidenceDocument | None:
    """В схему ответа можно включать только публичную ссылку одного издания."""
    if len(documents) != 1:
        return None
    doc = documents[0]
    domain = PUBLIC_MEDIA_HOSTS.get(doc.source_id)
    if not domain or len(doc.url) > 800 or re.search(r"[\s?#\\]", doc.url):
        return None
    try:
        parts = urlsplit(doc.url)
    except ValueError:
        return None
    if parts.scheme == "https" and parts.netloc.lower() in (domain, "www." + domain):
        return doc
    return None


def bind_citation_source(schema: dict[str, Any], article: EvidenceDocument) -> None:
    """Ограничиваем генерацию. Неверный адрес в полученном ответе не исправляем."""
    for name in ("SelectionCitation", "EvidenceCitation", "CoverageCitation"):
        citation = schema.get("$defs", {}).get(name)
        if citation:
            citation["properties"]["source_id"]["enum"] = [article.source_id]
            citation["properties"]["url"]["enum"] = [article.url]


def _verbatim(citation: EvidenceCitation, article: EvidenceDocument) -> EvidenceCitation:
    fields = (article.title, article.body)
    if (citation.source_id != article.source_id or citation.url != article.url
            or not citation.quote.strip() or len(citation.quote) > 1600
            or any(citation.quote in field for field in fields)):
        return citation
    # При извлечении фактов уже допускается разная ширина пробелов. Сохраняем
    # саму подстроку до независимой проверки, не склеивая заголовок и текст.
    pattern = re.compile(r"\s+".join(map(re.escape, citation.quote.split())))
    for field in fields:
        if match := pattern.search(field):
            return citation.model_copy(update={"quote": match.group()})
    return citation


def preserve_source_spacing(claims: ClaimSet, article: EvidenceDocument) -> ClaimSet:
    return claims.model_copy(update={"claims": tuple(
        claim.model_copy(update={"citations": tuple(
            _verbatim(c, article) for c in claim.citations
        )}) for claim in claims.claims
    )})


def retry_passages(article: EvidenceDocument, citations: Iterable[EvidenceCitation], *,
                   body_only: bool) -> list[str]:
    """Только для подсказки при повторе. Совпадение слов ничего не подтверждает."""
    fields = (article.body,) if body_only else (article.body, article.title)
    spans = list(re.finditer(r"\w+", article.body[:32000]))
    words = [m.group().casefold() for m in spans]
    result: list[str] = []
    for i, citation in enumerate(citations):
        if i >= 12 or len(result) == 3:
            break
        quote = " ".join(citation.quote.split())
        if (citation.source_id != article.source_id or not quote
                or any(quote in " ".join(field.split()) for field in fields)):
            continue
        needle = re.findall(r"\w+", quote[:1200].casefold())
        match = SequenceMatcher(None, needle, words).find_longest_match()
        if match.size < 3:
            continue
        start = max(0, spans[match.b].start() - 120)
        passage = article.body[start:start + 520]
        if passage not in result:
            result.append(passage)
    return result
