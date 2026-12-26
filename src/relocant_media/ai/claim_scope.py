"""Сужение новости до подтверждённой темы без изменения вердиктов по фактам."""
from relocant_media.ai.models import ClaimSet, SelectionBrief, VerificationResult

TOPIC_NOTE = (
    "\nВ other_topic_ids перечисли только идентификаторы утверждений о совершенно "
    "другом сюжете статьи, например об ином клубе в отдельном ответе интервью. "
    "Оцени это независимо от подтверждения факта и его существенности для другой темы. "
    "Не включай контекст основной темы, автора, место, сроки, условия, исключения, "
    "причины, оговорки, опровержения, уточнения и противоречия. Не выводи связь "
    "из наличия или отсутствия доказательств. При сомнении верни пустой список."
)


class ScopedClaims(ClaimSet):
    other_topic_ids: tuple[str, ...] = ()


class ScopedVerification(VerificationResult):
    other_topic_ids: tuple[str, ...] = ()


def _spans(body: str, quote: str) -> range | None:
    quote = " ".join(quote.split())
    start = body.find(quote)
    if start < 0 or len(quote) < 12 or body.find(quote, start + 1) >= 0:
        return None
    return range(start, start + len(quote))


def _overlap(left: range, right: range) -> int:
    return min(left.stop, right.stop) - max(left.start, right.start)


def separate_topic(
    claims: ClaimSet, verification: VerificationResult, selection: SelectionBrief,
    body: str, unsupported: set[str],
) -> tuple[tuple[str, ...], set[str]]:
    """Запускается только после проверки цитат и всех идентификаторов."""
    if not isinstance(claims, ScopedClaims) or not isinstance(verification, ScopedVerification):
        return (), set()
    excluded = set(claims.other_topic_ids)
    if (not unsupported or not unsupported <= excluded
            or excluded != set(verification.other_topic_ids)
            or len(excluded) != len(claims.other_topic_ids)
            or len(excluded) != len(verification.other_topic_ids)
            or not excluded < {c.claim_id for c in claims.claims}):
        return (), set()

    body = " ".join(body.split())
    focus = []
    for ref in selection.evidence_refs:
        span = _spans(body, ref.quote)
        if span is None:
            return (), set()
        focus.append(span)
    aside, kept = [], []
    anchors: set[str] = set()
    for claim in claims.claims:
        for citation in claim.citations:
            span = _spans(body, citation.quote)
            if span is None:
                return (), set()
            if claim.claim_id in excluded:
                aside.append(span)
            else:
                kept.append(span)
                if claim.material and any(_overlap(span, ref) >= 32 for ref in focus):
                    anchors.add(claim.claim_id)
    if not anchors or any(_overlap(a, b) > 0 for a in aside for b in focus + kept):
        return (), set()
    return tuple(sorted(excluded)), anchors
