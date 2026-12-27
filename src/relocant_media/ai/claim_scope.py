"""Сужение новости до подтверждённой темы без изменения вердиктов по фактам."""
import re

from relocant_media.ai.models import (
    ClaimSet,
    RankingResult,
    RussianDraft,
    SelectionBrief,
    VerificationResult,
)
from relocant_media.domain.draft_language import normalize_road_terms, normalize_route_names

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


def route_draft[Draft: RussianDraft](
    draft: Draft, claims: ClaimSet, supported: set[str], category: str,
) -> Draft:
    """Не трогаем утверждения и цитаты, исправляем только новый текст до ревью."""
    if category not in {"sport", "transport"} or not re.search(
        "[ђћљј]|магл|magl", draft.title + draft.body,
    ):
        return draft
    ids = set(draft.claim_ids) & supported
    quotes = [ref.quote for c in claims.claims if c.claim_id in ids for ref in c.citations]
    if category == "sport":
        # Используем лишь известную пару названий при прямом подтверждении
        # написания клуба в источнике. Имена игроков и дословная речь сохраняются.
        if not any(re.search(r"\b(?:Olimpijakos|Олимпијакос)\b", q) for q in quotes):
            return draft

        def club(text: str) -> str:
            return re.sub(r"(?<!\S)«Олимпијакос»(?=[.,!?:…]?(?:\s|$))", "«Олимпиакос»", text)

        return draft.model_copy(update={"title": club(draft.title), "body": club(draft.body)})
    names = {name for quote in quotes for name in re.findall(
        r"\b(?:[A-ZČĆŽŠĐ][a-zčćžšđ]{3,45}|[А-ЯЉЊЂЋЈЏ][а-яљњђћјџ]{3,45})\b", quote)}
    fog = any(re.search(r"\b(?:magl[aeiu]|магл[аеиу])\b", quote)
              and re.search(r"\b(?:putevima|vozače|mostovima|saobraćaju|"
                            r"путевима|возаче|мостовима|саобраћају)\b", quote)
              for quote in quotes)

    def clean(text: str) -> str:
        return normalize_road_terms(normalize_route_names(text, names), names, fog=fog)

    return draft.model_copy(update={
        "title": clean(draft.title),
        "body": clean(draft.body),
    })


def _spans(body: str, quote: str) -> range | None:
    quote = " ".join(quote.split())
    start = body.find(quote)
    if start < 0 or len(quote) < 12 or body.find(quote, start + 1) >= 0:
        return None
    return range(start, start + len(quote))


def _overlap(left: range, right: range) -> int:
    return min(left.stop, right.stop) - max(left.start, right.start)


def keep_topic(category: str) -> str:
    instruction = (
        "\nГлавную новость раскрывают central_claim_ids. Используй содержательную часть "
        "хотя бы одного такого факта и укажи его в claim_ids. Исправляй или убирай "
        "неподтверждённые детали без подмены темы. В сравнении сохрани обе стороны. "
        "Сохраняй условия и оговорки источника. Обоснование отбора не является доказательством."
    )
    if category == "sport":
        instruction += (
            " Назови автора прогноза и отличай прогноз от результата. Не превращай обзор "
            "турнира в анонс следующей встречи. Названия клубов передавай по-русски как "
            "имена собственные. Слово «дерби» среднего рода. Сербское trka передавай "
            "по смыслу как забег или гонку, в том числе в названии."
        )
    return instruction


def central_claims(
    ranking: RankingResult, claims: ClaimSet, supported: set[str], body: str,
    *, repair: bool = False,
) -> set[str]:
    """Только существенные проверенные факты с общей дословной цитатой отбора."""
    selection = ranking.selection
    if not selection:
        return set()
    allowed = {"city_life": {"sport", "culture", "city"}}
    if repair:
        allowed.update(city_changes={"city", "transport"}, weekend={"events"})
    if ranking.category not in allowed.get(selection.rubric_id, set()):
        return set()
    body = " ".join(body.split())
    focus = [span for ref in selection.evidence_refs if (span := _spans(body, ref.quote))]
    return {
        claim.claim_id for claim in claims.claims
        if claim.material and claim.claim_id in supported
        and any((part := _spans(body, citation.quote)) is not None
                and any(_overlap(part, ref) >= 32 for ref in focus)
                for citation in claim.citations)
    }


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
