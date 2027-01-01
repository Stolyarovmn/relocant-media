"""Дополнительные проверки источников до независимого ревью черновика."""
import re
from datetime import datetime

from relocant_media.ai.models import EditorialOutcome
from relocant_media.domain.freshness import evidence_freshness
from relocant_media.domain.sensitivity import sensitive_signals
from relocant_media.storage.models import EditorialRun, RawItem, Source

_NAMES = re.compile(r"\bimena za dečake\b", re.I)
_FICTIONAL_BOY = re.compile(r"\bdečak ([A-ZČĆŽŠĐ][a-zčćžšđ]{2,35})\b")
_FAIRY_TALE = re.compile(r"\bglavni junak (?:ove |te )?bajke\b", re.I)


def _without_story_character(text: str) -> str:
    """В той же аннотации должны быть прямо названы герой и жанр книги."""
    match = _FICTIONAL_BOY.search(text)
    if (match and _FAIRY_TALE.search(text)
            and re.search(r"\bknjig[aeiu]\b", text, re.I)
            and re.search(rf"\b{re.escape(match[1])} je (?:heroj|junak)\b", text)
            and not re.search(r"\b(?:stvarn\w*|istinit\w*|godina|godišnj\w*)\b", text, re.I)):
        return text[:match.start()] + match[1] + text[match.end():]
    return text


_BIOGRAPHY = re.compile(
    r"\bpreminu(?:o|la)(?:[ \t]+je)?(?:[ \t]+u[ \t]+Beogradu)?[ \t]+"
    r"(?:(?:[1-9]|[12][0-9]|3[01])\.[ \t]+"
    r"(?:januara|februara|marta|aprila|maja|juna|jula|avgusta|septembra|oktobra|"
    r"novembra|decembra)[ \t]+)?(?:18|19)[0-9]{2}\.[ \t]+godine\b", re.I,
)
_HISTORICAL = re.compile(
    r"\b(?:preminu(?:o|la)|премину(?:о|ла)|скончал(?:ся|ась)|умер(?:ла)?)\s+"
    r"(?:[1-9]|[12][0-9]|3[01])\.?\s+"
    r"(?:januara|februara|marta|aprila|maja|juna|jula|avgusta|septembra|oktobra|"
    r"novembra|decembra|января|февраля|марта|апреля|мая|июня|июля|августа|сентября|"
    r"октября|ноября|декабря)\s+(1[0-7][0-9]{2})\.?\s+(?:godine|года)\b", re.I,
)


def cultural_reference(category: str, sources: list[str], draft: str) -> bool:
    """Только ложное срабатывание в культурной статье. Решение остаётся у владельца."""
    if category != "culture" or not sources or not draft.strip():
        return False
    source = "\n".join(sources)
    if not sensitive_signals([source]):
        return False
    if _FAIRY_TALE.search(source):
        # Разные публикации не могут подтвердить вымышленность персонажа друг друга.
        return not sensitive_signals([*map(_without_story_character, sources), draft])
    # Год прямо относится к смерти в сербской биографической справке.
    # Упоминания в черновике и любые другие сигналы требуют прежней проверки.
    if _BIOGRAPHY.search(source):
        return not sensitive_signals([_BIOGRAPHY.sub(" ", source), draft])
    source_years = set(_HISTORICAL.findall(source))
    draft_years = set(_HISTORICAL.findall(draft))
    if not draft_years <= source_years:
        return False
    # Остальные упоминания, в том числе современные и относящиеся к другому
    # человеку, по-прежнему требуют официального подтверждения.
    return not sensitive_signals([
        _HISTORICAL.sub(" ", _NAMES.sub(" ", source)), _HISTORICAL.sub(" ", draft),
    ])


def late_official_evidence(
    run: EditorialRun, members: list[tuple[RawItem, Source]], now: datetime,
) -> bool:
    """Допускаем только дополнение прежнего комплекта подтверждающим сообщением."""
    from relocant_media.services.editorial import _snapshot_member
    from relocant_media.services.gpt_fallback import _registered_public, _registry

    original = run.evidence.get("documents")
    if (not original or not isinstance(original, list) or not members
            or members[0][0].id != run.raw_item_id or members[0][1].city != "belgrade"
            or members[0][1].source_type != "news_media"
            or "_package" in run.outcome or "_reader_submission_id" in run.outcome):
        return False
    old = [(item, s) for item, s in members if s.ownership != "official"]
    extra = [(item, s) for item, s in members if s.ownership == "official"]
    if (not extra or [_snapshot_member(*pair) for pair in old] != original
            or any(s.ownership != "media" or not s.enabled or s.high_risk for _, s in old)):
        return False
    outcome = EditorialOutcome.model_validate(run.outcome)
    if not outcome.draft or not outcome.claims or not outcome.verification:
        return False
    used = set(outcome.draft.claim_ids) & {
        v.claim_id for v in outcome.verification.claims if v.supported}
    quotes = [ref.quote.strip() for c in outcome.claims.claims if c.claim_id in used
              for ref in c.citations if sensitive_signals([ref.quote])]
    draft_signals = sensitive_signals([outcome.draft.title, outcome.draft.body])
    if (not quotes or any(len(q) < 30 for q in quotes)
            or not draft_signals <= sensitive_signals(quotes)):
        return False
    registry = _registry()
    for item, policy in extra:
        if (not _registered_public(item, policy, registry.get(policy.id))
                or item.published_at is None or evidence_freshness(
                    item.title, item.body, item.published_at, now,
                    precision=item.published_at_precision, source_type=policy.source_type,
                    verified_at=item.ingested_at,
                ).action != "keep"):
            return False
    # Совпадения заголовка или темы для чувствительного факта недостаточно.
    return all(any(q in item.body for item, _ in extra) for q in quotes)
