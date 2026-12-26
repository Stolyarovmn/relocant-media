"""Узкие основания передать спорный отказ на разбор. Не дают права автопубликации."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from relocant_media.ai.citation_guidance import public_article
from relocant_media.ai.models import (
    EvidenceDocument,
    RankingResult,
    SelectionBrief,
    SelectionCitation,
)
from relocant_media.ai.selection import selection_reason
from relocant_media.domain.city_profile import CityEditorialProfile
from relocant_media.domain.freshness import freshness_decision
from relocant_media.domain.media_triage import _clean
from relocant_media.domain.policy import AUTO_PUBLISH_CATEGORIES, BORDERLINE_CONFIDENCE

RECOVERY = "Пересмотр читательской ценности. "


@dataclass(frozen=True)
class _Angle:
    rubric: str
    locality: Literal["city", "country"]
    kind: Literal["understanding", "experience", "connection", "action"]
    audience: str
    benefit: str
    detail: str
    # Совпадение с историей лишь отменяет дополнительный отбор, не закрывает материал.
    previous: tuple[str, ...]


def _all(text: str, *patterns: str) -> bool:
    return all(re.search(p, text) for p in patterns)


def _angle(title: str, lead: str, category: str, today: bool) -> _Angle | None:
    local = re.search(r"\bbeograd\w*", lead)
    if local and category in {"city", "economy", "events"} and _all(
        title, r"\b(?:cen|kost|koliko|skuplj|jeftin)\w*", r"\bbeograd\w*",
    ) and _all(lead, r"\b(?:od|izmedju) \d+", r"\bdo \d+",
               r"\b(?:evr|dinar)\w*", r"\b(?:doplata|doplate|minimaln\w* potros|rezervaci)\w*",
               r"\b(?:ulaz|kart|vecer|smestaj|paket)\w*"):
        return _Angle("city_guide" if category == "economy" else "city_life",
            "city", "experience", "Жители, сравнивающие варианты досуга в Белграде",
            "Разобраться в полной стоимости без рекламы заведений.",
            "Источник сопоставляет цены и дополнительные условия оплаты.",
            (r"белград", r"цен|стоимост", r"доплат|депозит|минимальн\w* (?:заказ|сумм)"))
    if local and category in {"city", "economy"} and _all(
        title, r"\busvoj\w+", r"\bbudzet\w*",
    ) and _all(lead, r"\b(?:odbornic|skupstin)\w*", r"\busvoj\w+",
               r"\bbudzet\w*", r"\b20\d\d\b", r"\b(?:glas|protiv)\w*"):
        return _Angle("city_changes", "city", "understanding", "Жители Белграда",
            "Понять, какие городские расходы получили одобрение депутатов.",
            "Появился результат голосования о бюджете города.",
            (r"бюджет", r"белград", r"приня[лт]|утвердил|утвержд[её]н|одобрил"))
    if category == "city" and local and _all(
        title, r"\bdonir\w*", r"\b(?:milion|hiljad)\w* dinar",
    ) and _all(lead, r"\b(?:odluku|odlucil\w*)", r"\bizdvoj\w*", r"\bhumanitarn\w* pomoc",
               r"\d+ (?:milion\w* )?dinar", r"\b(?:ugrozen|pogodjen)\w*"):
        return _Angle("city_life", "city", "connection", "Участники городской инициативы",
            "Узнать о решении местной организации помочь пострадавшим.",
            "Указаны решение, размер взноса и получатели помощи.",
            (r"выделил|пожертвовал", r"пострадавш", r"динар"))
    if category == "city" and local and _all(
        title, r"\b(?:prikuplj|skuplj|sakup)\w*", r"\d+",
    ) and _all(lead, r"\b(?:prikuplj|skuplj|sakup)\w*", r"\bpomoc\w*",
               r"\d+ (?:milion\w* )?(?:dinar|evr)\w*", r"\b(?:podel|raspodel)\w*",
               r"\b(?:sledec|naredn|predstojec|pocinj|otpoce)\w*"):
        return _Angle("city_life", "city", "connection", "Жители и участники сбора помощи",
            "Понять результат местной инициативы и планы распределения средств.",
            "Организаторы сообщили сумму и следующий этап помощи.",
            (r"собр\w+|сбор\w*", r"помощ", r"храм|церк|спц" if re.search(
                r"\b(?:spc|hram\w*|crkv\w*)", lead) else r"разда|распредел"))
    if category == "city" and _all(title, r"\b(?:popis|procen)\w* stet\w*", r"\b\d+ dan\w*") and (
        re.search(r"\b(?:beograd\w*|obrenov\w*|baric\w*)", lead)
    ) and _all(lead, r"\bkomisij\w*", r"\b(?:popis|procen)\w* stet\w*",
               r"\bjos \d+ (?:radnih )?dan\w*"):
        return _Angle("city_changes", "city", "understanding", "Жители пострадавших районов",
            "Отличить срок работы комиссии от сроков для самих жителей.",
            "Сообщена оценка оставшегося времени на опись ущерба.",
            (r"опи[сш]|оценк", r"ущерб", r"\d+ (?:рабоч\w+ )?дн"))
    if (category in {"city", "schools", "culture"} and
            _all(title, r"\bkonkurs", r"\b(?:mlad|student|ucen|skol|stipend|film|obrazov)")
            and _all(lead, r"\b(?:srbij|beograd)\w*", r"\b(?:prijav|konkuris)\w*",
                     r"\bdo \d{1,2} [a-z]+ 20\d\d", r"\b(?:otvor|raspisa)\w*")):
        return _Angle("city_life" if category == "culture" else "city_changes",
            "country", "experience", "Молодые читатели в Сербии",
            "Проверить, кто может участвовать в программе и как подать заявку.",
            "Названы программа, начало приёма заявок и крайний срок.",
            (r"конкурс|программ", r"заяв|при[её]м", r"до \d+"))
    if category == "sport" and _all(
        title, r"\bsrbij\w*", r"\b(?:igr|docek|protiv|mec)\w*",
    ) and _all(lead, r"\breprezentacij\w* srbije", r"\b(?:ulaznic|karat|prodaj)\w*",
               r"\d+ (?:januar|februar|mart|april|maj|jun|jul|avgust|septemb|oktob|novemb|decemb)",
               r"\b(?:dvoran|hal[aiu]|stadion)\w*"):
        return _Angle("city_life", "country", "experience", "Болельщики сборной Сербии",
            "Узнать, где пройдёт игра сборной и что известно о билетах.",
            "Опубликованы условия посещения матча сборной.",
            (r"сборн\w+ серби", r"матч|игр", r"билет"))
    if category == "schools" and _all(title, r"\bkonkurs", r"nastavn|ucitelj|skol") and _all(
        lead, r"\bsrbij\w*", r"\broditelj\w*", r"\b(?:nominov|prijav)\w*",
        r"\b(?:otvoren|raspisan)\w*", r"\bdo \d{1,2} [a-z]+ 20\d\d", r"\b(?:sajt|adres)\w*",
    ):
        return _Angle("city_changes", "country", "action", "Родители школьников в Сербии",
            "Узнать, как семьи могут участвовать в образовательном конкурсе.",
            "Открыта подача заявок, названы срок и способ участия.",
            (r"учител|педагог|школьн", r"конкурс|преми", r"заяв|выдви"))
    if category in {"jobs", "economy"} and _all(
        title, r"\b(?:zaposlen|poslodav)\w*", r"\b(?:nerad\w*|ne rade)", r"\bpreporu\w*",
    ) and _all(lead, r"\bvlada srbije\b", r"\bposlodav\w*", r"\bpreporu\w*",
               r"\b(?:nerad\w*|ne rade)\b", r"\d+ (?:januar|decemb|maj|april|februar)\w*"):
        return _Angle("city_guide", "country", "understanding", "Работающие жители Сербии",
            "Отличить рекомендацию работодателям от обязательного изменения графика.",
            "Разъясняется, на какие дни распространяется рекомендация.",
            (r"рекоменд", r"выходн|нерабоч", r"работодател|сотрудник"))
    if category in {"city", "culture"} and today and _all(
        title, r"\b(?:praznik|detinjci|materice|badnj\w*|danas (?:je )?(?:bozic|uskrs|vaskrs))\b",
        r"\b(?:znacen|zasto|kako|danas)\w*",
    ) and _all(lead, r"\b(?:srbij|srpsk|detinjci|materice|badnj\w*)\w*",
               r"\b(?:obelezav|slav|prazn)\w*", r"\b(?:obicaj|porodic|poklon|tradicij)\w*"):
        return _Angle("city_life", "country", "connection", "Семьи, знакомящиеся с жизнью Сербии",
            "Понять смысл местного праздничного обычая и его роль в семье.",
            "В материале разобраны традиция и её календарный контекст.",
            (r"обыча|традици", r"праздник|детинци|сочельник"))
    return None


def recover_selection(
    original: RankingResult, profile: CityEditorialProfile,
    documents: tuple[EvidenceDocument, ...], history: list[dict[str, str]] | None,
    now: datetime,
) -> RankingResult | None:
    """Только дополнительный путь к проверке фактов для открытых СМИ."""
    if 1 < len(documents) <= 4:
        # Пакет уже связан редакцией. Требуем одно и то же основание во всех
        # источниках и оставляем их отдельные цитаты для последующих проверок.
        accepted = [recover_selection(original, profile, (d,), history, now) for d in documents]
        briefs = [row.selection for row in accepted if row is not None and row.selection]
        first = accepted[0]
        if (first is None or len(briefs) != len(documents)
                or len({(b.rubric_id, b.novelty) for b in briefs}) != 1):
            return None
        merged = first.model_copy(update={"selection": briefs[0].model_copy(update={
            "evidence_refs": tuple(ref for b in briefs for ref in b.evidence_refs),
        })})
        return None if selection_reason(merged, profile, documents) else merged
    article = public_article(documents)
    if (original.should_process or profile.city_id != "belgrade" or article is None
            or history is None or article.published_at is None or now.tzinfo is None
            or article.published_at.tzinfo is None or article.published_at_precision != "instant"):
        return None
    if re.search(r"недостовер|опровержен|не подтвержден|не подтверждён|противореч|"
                 r"скрытая реклама|спонсорск|персональн", original.rationale.casefold()):
        return None
    title = _clean(article.title)
    zone = ZoneInfo(profile.timezone)
    today = article.published_at.astimezone(zone).date() == now.astimezone(zone).date()
    quotes = []
    angle = None
    # Один или два непрерывных фрагмента из начала статьи. Дальнейшие блоки
    # могут относиться к другим мерам или содержать ссылки на другие новости.
    for start in (0, 780):
        quote = article.body[start:start + 780].strip()
        if len(quote) < 8:
            return None
        quotes.append(quote)
        lead = _clean(article.body[:start + 780])
        if re.search(r"\b(?:sponzoris\w*|placeni tekst|promo kod|demant\w*|"
                     r"nije usvojen\w*|nece biti|otkazan\w*)", lead):
            return None
        angle = _angle(title, lead, original.category, today)
        if angle:
            break
    if angle is None or any(_all(
        (post.get("title", "") + " " + post.get("body", "")).casefold(), *angle.previous,
    ) for post in history[:20]):
        return None
    if freshness_decision(
        article.title, article.body, article.published_at, now,
        published_at_precision=article.published_at_precision, timezone_name=profile.timezone,
    ).action != "keep":
        return None
    brief = SelectionBrief(policy_version=profile.policy_version, profile_sha256=profile.sha256,
        audience=angle.audience, benefit=angle.benefit, novelty=angle.detail,
        why_now=("В свежем сообщении есть повод для проверки. " + angle.detail),
        rubric_id=angle.rubric, locality=angle.locality, value_kind=angle.kind,
        evidence_refs=tuple(SelectionCitation(
            source_id=article.source_id, url=article.url, quote=q) for q in quotes if len(q) >= 8))
    # Уверенность модели в отказе не переносится на допуск к публикации.
    recovered = original.model_copy(update={
        "selection": brief, "should_process": True,
        "confidence": min(original.confidence, BORDERLINE_CONFIDENCE),
        "rationale": RECOVERY + angle.detail + " Исходный отказ: " + original.rationale,
    })
    return None if selection_reason(recovered, profile, documents) else recovered


def repair_format(
    ranking: RankingResult, profile: CityEditorialProfile, documents: tuple[EvidenceDocument, ...],
) -> RankingResult:
    """Последний шаг после неудачной коррекции модели. Новый факт здесь создать нельзя."""
    brief = ranking.selection
    doc = public_article(documents)
    if (not ranking.should_process or brief is None or doc is None
            or profile.city_id != "belgrade"
            or ranking.category not in (
                AUTO_PUBLISH_CATEGORIES | {"economy", "schools", "utilities"})):
        return ranking
    reason = selection_reason(ranking, profile, documents)
    if reason == "selection_rubric_mismatch":
        compatible = [r.id for r in profile.rubrics if ranking.category in r.categories]
        if len(compatible) != 1 or not profile.rubric(brief.rubric_id):
            return ranking
        brief = brief.model_copy(update={"rubric_id": compatible[0]})
    elif reason == "selection_ungrounded_evidence":
        # Только вид кавычек. Не исправляем цифры, знаки, буквы и URL.
        table = str.maketrans("«»„“”", '"""""')
        body = doc.body
        folded = body.translate(table)
        refs = []
        for ref in brief.evidence_refs:
            query = ref.quote.translate(table)
            if (ref.source_id, ref.url) != (doc.source_id, doc.url) or query not in folded:
                return ranking
            start = folded.index(query)
            exact = body[start:start+len(query)]
            if len(exact) < 8 or folded.count(query) != 1:
                return ranking
            refs.append(ref.model_copy(update={"quote": exact}))
        brief = brief.model_copy(update={"evidence_refs": tuple(refs)})
    else:
        return ranking
    repaired = ranking.model_copy(update={"selection": brief,
        "confidence": min(ranking.confidence, BORDERLINE_CONFIDENCE),
        "rationale": "Исправлено оформление отбора. " + ranking.rationale})
    return ranking if selection_reason(repaired, profile, documents) else repaired
