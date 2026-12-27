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
from relocant_media.domain.media_story import film_portrait
from relocant_media.domain.media_triage import _DISTRICT, _clean, voting_access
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


_CLUB_ARTICLES = {
    "basketball_crvena_zvezda": ("https://kkcrvenazvezda.rs/news/", "crvena zvezda"),
    "basketball_partizan": ("https://www.partizan.basketball/vesti/", "partizan"),
}


def _local_club(article: EvidenceDocument, profile: CityEditorialProfile) -> str | None:
    site = _CLUB_ARTICLES.get(article.source_id)
    if (not site or profile.city_id != "belgrade" or not article.url.startswith(site[0])
            or not re.fullmatch(r"[\w-]+/?", article.url[len(site[0]):])
            or site[1] not in {_clean(a) for a in profile.geography.local_sports_club_aliases}):
        return None
    return site[1]


def club_statement(article: EvidenceDocument, profile: CityEditorialProfile) -> list[str]:
    """Вопрос и ответ из интервью руководителя на сайте местного клуба."""
    club = _local_club(article, profile)
    if not club:
        return []
    intro = article.body[:480].strip()
    speaker = rf"\b(?:predsednik|sportski direktor) (?:kk )?{club}\b"
    if not (re.search(speaker, _clean(article.title)) and re.search(speaker, _clean(intro))):
        return []
    for question in re.finditer(r"[^.?!\n]{8,200}\?", article.body[:32000]):
        if not re.search(r"\b(?:transfer|odlask|odlaz|sastav|ostank)\w*", _clean(question[0])):
            continue
        answer = re.match(r"[^.?!\n]{8,499}[.!]", article.body[question.end():question.end()+500])
        if not answer:
            continue
        normalized = _clean(answer[0])
        if (re.match(r"\s*[A-ZČŠĐŽĆА-ЯЉЊЂЏЋЈ]\w+\s+[A-ZČŠĐŽĆА-ЯЉЊЂЏЋЈ]\w+", answer[0])
                and re.search(r"\bostaj(?:e|u) (?:na okupu|u (?:timu|klubu|ekipi))\b", normalized)
                and not re.search(r"\b(?:ne|nije|nisu|ako|mozda|navodno|nadam|zelimo|"
                                  r"moguc\w*|demant\w*|netacn\w*)\b", normalized)):
            return [intro, article.body[question.start():question.end()+answer.end()].strip()]
    return []


def repair_club_quotes(
    ranking: RankingResult, profile: CityEditorialProfile, documents: tuple[EvidenceDocument, ...],
) -> RankingResult:
    """Вернуть дословную подстроку, когда клуб экранировал пунктуацию в разметке."""
    brief = ranking.selection
    # На одном сайте так оформляют и интервью о бюджете, и анонсы матчей.
    # Восстанавливаем только разметку. Категория и её правила согласования сохраняются.
    if (not ranking.should_process or not brief
            or ranking.category not in {"sport", "economy", "events"}
            or len(documents) != 1 or not _local_club(documents[0], profile)
            or selection_reason(ranking, profile, documents) != "selection_ungrounded_evidence"):
        return ranking
    doc = documents[0]
    # Пропускаем при поиске только одиночный служебный слеш перед знаком.
    # В цитате сохраняем и знак, и исходное экранирование, в том числе внутри чисел.
    escapes = {m.start() for m in re.finditer(r"(?<!\\)\\(?=[.!()-])", doc.body)}
    if not escapes:
        return ranking
    offsets = [i for i in range(len(doc.body)) if i not in escapes]
    plain = "".join(doc.body[i] for i in offsets)
    refs = []
    for ref in brief.evidence_refs:
        if (ref.source_id, ref.url) != (doc.source_id, doc.url):
            return ranking
        if ref.quote in doc.body:
            refs.append(ref)
            continue
        start = plain.find(ref.quote)
        if start < 0 or plain.find(ref.quote, start+1) >= 0:
            return ranking
        left = offsets[start]
        right = offsets[start+len(ref.quote)-1] + 1
        exact = doc.body[left:right]
        if len(exact) > 800:
            return ranking
        refs.append(SelectionCitation(source_id=doc.source_id, url=doc.url, quote=exact))
    fixed = ranking.model_copy(update={
        "selection": brief.model_copy(update={"evidence_refs": tuple(refs)}),
        "confidence": min(ranking.confidence, BORDERLINE_CONFIDENCE),
        "rationale": "Восстановлено экранирование цитат клуба. " + ranking.rationale,
    })
    return ranking if selection_reason(fixed, profile, documents) else fixed


def _league_leaders(
    article: EvidenceDocument, profile: CityEditorialProfile,
) -> tuple[_Angle, list[str]] | None:
    """Промежуточная таблица с двумя лидерами из местных клубов в общем обзоре."""
    first = article.body[:780].strip()
    lead = _clean(first)
    clubs = {_clean(alias) for alias in profile.geography.local_sports_club_aliases}
    if (not {"partizan", "crvena zvezda"} <= clubs
            or not re.search(r"\bevrolig", _clean(article.title))
            or not re.search(r"\b(?:polovin\w*|kraj\w*) (?:regularnog dela |sezone )?evrolig", lead)
            or not re.search(r"\b\d+ odigran\w* kola\b", lead)):
        return None
    body = article.body[:32000]
    for marker in re.finditer(r"\b(?:prva dva mesta|прва два места)\b", body, re.I):
        passage = body[max(0, marker.start()-90):marker.end()+400].strip()
        text = _clean(passage)
        if re.search(r"\b(?:nije|nisu|ne|prosle|ranije|mogli|mozda|prognoz\w*|"
                     r"sponzoris\w*|promo|demant\w*|ispravk\w*)\b", text):
            continue
        pair = re.search(
            r"\bprva dva mesta .{0,85}\bprvi (asistent|strelac|skakac) evrolige je "
            r"[a-z ]{2,56} (partizan|crvena zvezda) sa \d+(?: \d+)? (\w+)"
            r".{0,95}?\bprati ga [a-z ]{2,56} (partizan|crvena zvezda) sa \d+(?: \d+)? (\w+)",
            text,
        )
        if not pair or pair[2] == pair[4]:
            continue
        units = {"asistent": ("asistencij", "dodavanj"), "strelac": ("poen",),
                 "skakac": ("skok",)}[pair[1]]
        if all(pair[i].startswith(units) for i in (3, 5)):
            return _Angle("city_life", "city", "understanding", "Болельщики местных клубов",
                "Узнать, по какому показателю игроки двух белградских клубов лидируют в лиге.",
                "В итогах этапа указаны два первых места. Сверить показатель, период и игроков.",
                (r"евролиг|evrolig|euroleague", r"передач|ассист|очк|подбор|asistenc|poen|skok",
                 r"партизан|partizan|зв[её]зд|zvezd|белград")), [first, passage]
    return None


def _reported_angle(
    article: EvidenceDocument, profile: CityEditorialProfile,
    *, sport: bool = True,
) -> tuple[_Angle, list[str]] | None:
    """Ищем в исходном body прямую речь, в том числе в глубине интервью."""
    title, body = _clean(article.title), article.body[:32000]
    lead = _clean(body[:1560])
    if re.search(r"\b(?:pr tekst|sponzoris\w*|placeni tekst|promo kod|demant\w*|ispravk\w*)\b",
                 title + " " + lead):
        return None
    first = body[:780].strip()
    if sport and (leaders := _league_leaders(article, profile)):
        return leaders
    if film_portrait(title, lead):
        role = re.search(r"\bigra(?:o|la) sam srpsk", body[:1600], re.I)
        if role is None:
            return None
        quotes = [first] if role.start() < 540 else [first, body[role.start():role.start()+440]]
        return _Angle("city_life", "country", "connection", "Любители сербской культуры",
            "Узнать, как сербский прототип повлиял на образ героя фильма.",
            "Исполнитель рассказал, на кого ориентировался при подготовке роли.",
            (r"\b(?:роль|роли|персонаж|героя)", r"\b(?:вдохнов|прототип|образ|пример)")), quotes
    clubs = {_clean(alias) for alias in profile.geography.local_sports_club_aliases}
    if (not any(f" {alias} " in f" {title} " for alias in clubs if alias)
            or not _all(lead, r"\b(?:kosark|fudbal|odbojk|rukomet|vaterpol)\w*",
                        r"\b(?:reprezentacij\w* srbij|srpsk\w* reprezentativ)")):
        return None
    if (_all(title, r"\b(?:propao|propala|nije doslo|zasto nije)\b",
             r"\b(?:dolazak|transfer|prelazak)")
            and _all(lead, r"\bprvi put\b", r"\bpregovor\w*", r"\b(?:intervju|razgovor)\w*")):
        for match in re.finditer(r"[„«\"]([^“”»\"]{60,680})[“”»\"]", body[:6000]):
            if _all(_clean(match[1]), r"\b(?:sam|nisam)\b", r"\b(?:zbog|jer|zato|medjutim)\b",
                    r"\b(?:nisam otisao|nisam presao|propao|odustao|nisam potpisao)\b"):
                return _Angle("city_life", "city", "connection", "Болельщики белградского клуба",
                    "Разобраться, почему переговоры с клубом закончились без перехода.",
                    "Участник впервые объясняет срыв переговоров. Это его версия давних событий.",
                    (r"переход|трансфер|переговор", r"сорвал|не состоял|отказ|не переш")), [
                        first, match[0]]
    if not re.search(r"\b(?:razgovor|intervju)\w*", lead):
        return None
    named = {alias[:6] for alias in clubs if alias and f" {alias} " in f" {title} "}
    for match in re.finditer(r"\b(?:rekonstrukcij\w*|promen\w* u|pojačanj\w* za)\s+",
                             body, re.I):
        passage = body[max(0, match.start()-120):match.start()+650].strip()
        team = _clean(body[match.end():match.end()+45])
        if (_all(_clean(passage), r"\b(?:povratak|vratio|vratila)\b", r"\bpojacanj\w*",
                 r"\b(?:mislim|dopada mi se|po mom misljenju)\b")
                and any(alias[:6] in named and (team + " ").startswith(alias + " ")
                        for alias in clubs)):
            return _Angle("city_life", "city", "understanding", "Болельщики белградского клуба",
                "Понять, как игрок сборной оценивает изменения в команде.",
                "В интервью разобраны возвращение игрока и усиление состава местного клуба.",
                (r"состав|усилени|новичк", r"оценил|мнение|рассказал|разобрал")), [first, passage]
    return None


def reader_passages(
    article: EvidenceDocument, profile: CityEditorialProfile,
) -> list[str]:
    """Подсветка в запросе, без нового факта или решения за модель."""
    if profile.city_id != "belgrade" or not profile.geography.allow_country_scope:
        return []
    found = _reported_angle(article, profile)
    if found:
        return found[1]
    # В повторной проверке модель цитирует последнюю выдержку. Держим условие
    # в одном фрагменте, даже если оно пересекает границу первых 780 символов.
    title = _clean(article.title)
    access = voting_access(title + " " + _clean(article.body[:1560]))
    for start in (0, 520, 780):
        quote = article.body[start:start+780].strip()
        lead = _clean(quote)
        if len(quote) >= 8 and ((access and voting_access(lead)) or (
            _DISTRICT.search(lead) and re.search(
                r"\bpomaz\w* (?:\w+ ){0,5}u sanaciji (?:kuc|domov|stanov)", lead,
            )
        )):
            return [quote]
    return []


def _civic_candidate(original: RankingResult, title: str, body: str) -> bool:
    # Сопутствующее «не входить в зону» не отрицает открытие приёмных пунктов.
    # Проверяем отрицание самого результата и явные возражения против публикации.
    if original.category not in {"city", "schools"} or re.search(
        r"реклам|устар|дубликат|дубль|повтор публикации|уже (?:сообщал|писал)|"
        r"уже (?:выш\w*|опубликован\w*) в (?:нашем )?канале|"
        r"(?:\bid|№)\s*[:=#]?\s*\d+", original.rationale, re.I,
    ):
        return False
    return not re.search(
        r"\b(?:pr tekst|sponzoris\w*|reklamni tekst|placeni tekst|promo kod|"
        r"otkaz\w*|odlozen\w*|demant\w*|ispravk\w*|nece|"
        r"(?:ne|nije|nisu|nismo|nema|netacno|planira\w*)\b.{0,34}\b(?:otvor|prijav|vracen|smesten|"
        r"podel|zavrs|pristup|uspostav)\w*)\b",
        title + " " + _clean(body[:1560]),
    )


def _civic_angle(title: str, lead: str, category: str) -> _Angle | None:
    """Новая процедура или измеримый результат для конкретной группы жителей."""
    if category == "schools" and _all(
        title, r"\b(?:esdnevnik|elektronsk\w* dnevnik)", r"\bpristup",
    ) and _all(
        lead, r"\bministarstvo prosvete\b", r"\besdnevnik", r"\bpripreme\b.{0,90}\bzavrsene\b",
        r"\bpristup\w*.{0,65}\bpostepeno\b", r"\bnajpre\b.{0,24}\bdirektori skola\b",
        r"\bnastavnic\w*\b", r"\bdo kraja (?:ove sedmice|(?:ovog )?meseca|januara|"
        r"februara|marta|aprila|maja|juna|jula|avgusta|septembra|oktobra|novembra|decembra)\b",
    ):
        return _Angle("city_changes", "country", "understanding", "Семьи школьников Сербии",
            "Разобраться в очерёдности восстановления доступа к электронному дневнику.",
            "Министерство описало порядок доступа для сотрудников школ. Сроки для родителей "
            "проверить отдельно.",
            (r"дневник|esdnevnik", r"доступ|восстанов", r"директор|учител|педагог"))
    if category != "city" or not _DISTRICT.search(title) or not _DISTRICT.search(lead):
        return None
    if (_all(title, r"\bpunkt\w*", r"\bprijav\w* stet")
            and _all(lead, r"\b(?:opstin\w*|gradsk\w+ uprav\w*)\b",
                     r"\b(?:objavi|saopsti)\w*", r"\botvoren\w* (?:(?:\d+|dva|tri) )?punkt",
                     r"\b(?:prijav\w*|evidentir\w*) stet", r"\bu (?:zgradi|prostorijama|ulici) ",
                     r"\b\d{1,2} (?:januar|februar|mart|april|maj|jun|jul|avgust|"
                     r"septemb|oktob|novemb|decemb)")):
        return _Angle("city_changes", "city", "action", "Жители пострадавшего района",
            "Проверить, где и когда можно сообщить об ущербе.",
            "Муниципалитет назвал место и дату работы пунктов приёма заявлений.",
            (r"ущерб|поврежден", r"пункт|при[её]м заяв|подать заяв|сообщить об"))
    if (_all(title, r"\b(?:zivotinj|pasa|macak)", r"\b(?:spasav|smesten|vracen|zbrin)")
            and _all(lead, r"\b(?:veterin|prihvatilist|azil)\w*", r"\b\d+ (?:pasa|macak)",
                     r"\bvracen\w* vlasnic\w*", r"\bsmesten\w* u privremene domove\b")):
        return _Angle("city_life", "city", "connection", "Владельцы животных и волонтёры",
            "Узнать, как в районе организовали помощь питомцам.",
            "Сообщается о возврате животных владельцам и размещении во временных домах.",
            (r"животн|питомц|собак|кош(ек|к)", r"вернул|возвращен|передерж|временн\w+ дом"))
    if (_all(title, r"\b(?:klub|fk|udruzenj\w*|fondacij\w*|crveni krst)\b", r"\bpomoc")
            and _all(lead, r"\bporodic\w*", r"\b(?:volonter|klub|udruzenj|fondacij|crven\w+ krst)",
                     r"\bpodel(?:io|ila|ili|jeno)\b (?:preko |vise od |oko )?\d+ "
                     r"(?:tih )?(?:paket\w*|ton[aeu]?) pomoci\b",
                     r"\b(?:hran[aeiu]|higijen|odec|vod[aeiu])\w*")):
        return _Angle("city_life", "city", "connection", "Жители района и волонтёры",
            "Узнать, какая помощь уже дошла до семей и кто её передал.",
            "Организаторы указали объём фактически розданной помощи семьям.",
            (r"разда[лн]|выда[лн]|переда[лн]|распредел|получил",
             r"тонн|пакет|набор", r"помощ|продукт"))
    return None


def _district_wages(title: str, lead: str) -> bool:
    """Сопоставимые суммы из одного сообщения статистического ведомства."""
    month = (r"(januar|februar|mart|april|maj|jun|jul|avgust|septemb|oktob|novemb|decemb)"
             r"(?:ar|r)?(?:a|u|sk[iaeou]|skih|skog|skom)?")
    amount = r"\b(?:\d{2,3} \d{3}|\d{5,6}) dinar\w*\b"
    if (not re.search(r"\b(?:plat[aeu]|zarad[aeu])\b", title)
            or re.search(r"\b(?:bruto|procena|prognoz\w*|ocekuj\w*|nije|ranije|prosle godine|"
                         r"proslogodisnj\w*)\b", lead)
            or not re.search(r"\b(?:rzs|republick\w+ zavod\w* za statistiku)\b", lead)):
        return False
    national = re.search(
        rf"\bprosecn\w+ (?:{month} )?neto (?:plat\w*|zarad\w*) u srbiji .{{0,56}}?{amount}", lead)
    if not national or not re.search(rf"\b{month}\b", national[0]):
        return False
    local = re.search(
        r"\b(?:najvis[ia]|najniz[ia]|prosecn[ia]) (?:prosek|neto plat\w*|neto zarad\w*) "
        r"(?:je )?(?:ostvaren\w* )?u beogradskoj opstini [a-z]+ (?:[a-z]+ )?" + amount, lead)
    return bool(local and len(set(re.findall(rf"\b{month}\b", lead))) == 1
                and len(set(re.findall(r"\b20\d{2}\b", lead))) <= 1)


def _angle(title: str, lead: str, category: str, today: bool) -> _Angle | None:
    local = re.search(r"\bbeograd\w*", lead)
    if category in {"economy", "jobs"} and today and _district_wages(title, lead):
        return _Angle("city_changes", "city", "understanding", "Работающие жители Белграда",
            "Сопоставить среднюю зарплату по муниципалитету с показателем по Сербии.",
            "В данных за отчётный месяц есть местный ориентир. Сверить период и вид суммы.",
            (r"зарплат|заработ", r"белград|район|муниципалитет|общин|стари[ -]град"))
    if (category == "culture" and today and _all(title, r"\b(?:teatar|pozorist)\w*",
                                                 r"\b(?:gostov|turnej|izve)\w*")
            and _all(lead, r"\b(?:teatar|pozoriste) iz beograda\b",
                     r"\bvrati(?:o|la|li) se sa turneje\b",
                     r"\bu (?:[2-9]|[1-9]\d|dva|tri|cetiri|pet|sest|sedam|osam|devet|deset) "
                     r"(?:[a-z]+ )?grad(?:a|ova)\b", r"\bizve\w* predstavu\b",
                     r"\borganizova\w* .{0,55}\bsrpsk\w+ udruzenj\w*")):
        return _Angle("city_life", "city", "connection", "Зрители белградских театров",
            "Узнать, где выступила белградская труппа и кто организовал поездку.",
            "Театр сообщил об итогах гастролей в нескольких городах при участии объединений.",
            (r"театр|трупп|teatar", r"гастрол|турне|выступил"))
    if (category in {"economy", "jobs"} and today
            and _all(title, r"\b(?:plat|zarad)\w*", r"\bprosec\w*")
            and _all(lead, r"\brepublick\w+ zavod\w* za statistiku\b", r"\bprosec\w+ neto",
                     r"\bmedijaln\w+ neto", r"\b50 (?:odsto|procenata)\b",
                     r"\b20\d\d\b", r"\bdinar\w*")):
        return _Angle("city_changes", "country", "understanding", "Работающие жители Сербии",
            "Сравнить среднюю зарплату с уровнем, до которого получает половина работников.",
            "Статистическое ведомство приводит среднюю и медианную зарплаты за отчётный период.",
            (r"зарплат|заработ", r"медиан|половин\w* работ"))
    if (category in {"economy", "jobs"} and today
            and _all(title, r"\bproduz\w*", r"\bugovor\w*", r"\bzaposlen\w*")
            and _all(lead, r"\bvlad\w+ (?:republike )?srbije\b", r"\bjavnom sektoru",
                     r"\bodluk\w*", r"\bsaglasnost\w* za nastavak radnog angazovanja",
                     r"\bugovor\w* (?:koji )?isticu \d+ [a-z]+ 20\d\d")):
        return _Angle("city_changes", "country", "understanding", "Сотрудники госсектора Сербии",
            "Понять, для каких договоров дано согласие на продолжение работы.",
            "Решение касается договоров с указанной датой окончания. Проверить границы решения.",
            (r"договор|контракт", r"госсектор|государственн|бюджетн", r"продл|продолж"))
    if (category in {"city", "culture"} and today
            and _all(title, r"\bsrbij\w*", r"\b(?:pronadjen|otkriven)\w*")
            and _all(lead, r"\barheolosk\w+ lokalitet\w*", r"\bpronadjen\w+",
                     r"\b(?:predmet|nalaz|ostat|grobnic|mozaik)\w*", r"\b(?:veka|godina)\b",
                     r"\b(?:antik|antick|rimsk|srednjovek|praistor)\w*")):
        return _Angle("city_life", "country", "connection", "Читатели об истории Сербии",
            "Узнать, что археологическая находка рассказывает об истории этого места.",
            "Сообщается о находке на археологическом памятнике и её датировке.",
            (r"археолог|раскоп", r"нашли|обнаруж|находк"))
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
    """Дополнительный путь к проверке фактов, с обязательным решением владельца."""
    if 1 < len(documents) <= 4:
        if not all(public_article((d,)) for d in documents):
            return None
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
    club_quotes = (club_statement(documents[0], profile)
                   if len(documents) == 1 and original.category == "sport" else [])
    if club_quotes:
        article = documents[0]
    if (original.should_process or profile.city_id != "belgrade" or article is None
            or history is None or article.published_at is None or now.tzinfo is None
            or article.published_at.tzinfo is None or article.published_at_precision != "instant"):
        return None
    if re.search(r"недостовер|опровержен|не подтвержден|не подтверждён|противореч|"
                 r"скрытая реклама|спонсорск|персональн", original.rationale.casefold()):
        return None
    title = _clean(article.title)
    civic = _civic_candidate(original, title, article.body)
    zone = ZoneInfo(profile.timezone)
    today = article.published_at.astimezone(zone).date() == now.astimezone(zone).date()
    quotes = []
    angle = None
    # Один или два непрерывных фрагмента из начала статьи. Дальнейшие блоки
    # могут относиться к другим мерам или содержать ссылки на другие новости.
    for start in (0, 780):
        quote = article.body[start:start + 780].strip()
        if len(quote) < 8:
            break
        quotes.append(quote)
        lead = _clean(article.body[:start + 780])
        if re.search(r"\b(?:sponzoris\w*|placeni tekst|promo kod|demant\w*|"
                     r"nije usvojen\w*|nece biti|otkazan\w*)", lead):
            return None
        if club_quotes:
            if not today:
                return None
            quotes = club_quotes
            angle = _Angle("city_life", "city", "understanding", "Болельщики местного клуба",
                "Понять позицию клуба по поводу возможного ухода игроков.",
                "Руководитель ответил на вопрос о составе. Сохранить атрибуцию и оговорки.",
                (r"звезд|звёзд|zvezd|партизан|partizan", r"остаю|оста[её]тся|сохран\w* состав"))
        else:
            angle = _angle(title, lead, original.category, today)
        if angle is None and civic:
            angle = _civic_angle(title, lead, original.category)
        if angle:
            break
    if (angle is not None and (club_quotes or original.category in {"culture", "economy", "jobs"})
            and re.search(r"дубл|повтор публикации|уже (?:опублик|сообщ|писал)|"
                          r"спонсор|реклам|устарел|(?:\bid|№)\s*[:=#]?\s*\d+",
                          original.rationale, re.I)):
        return None
    if (angle is None and original.category in {"culture", "sport"} and today
            and not re.search(r"дубл|уже (?:опублик|сообщ|писал)|повтор публикац",
                              original.rationale.casefold())):
        found = _reported_angle(article, profile, sport=original.category == "sport")
        if found:
            angle, quotes = found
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
            if (ref.source_id, ref.url) != (doc.source_id, doc.url):
                return ranking
            if query not in folded:
                # Модель заново открыла кавычки в середине длинной прямой речи.
                # Берём только уникальный текст с начала следующего предложения.
                if (not query.startswith('"') or len(query) < 41 or query[1:] not in folded
                        or not re.search(r"[.!?]\s+$", folded[:folded.index(query[1:])])):
                    return ranking
                query = query[1:]
            start = folded.index(query)
            exact = body[start:start+len(query)]
            if len(exact) < 8 or folded.find(query, start+1) >= 0:
                return ranking
            refs.append(ref.model_copy(update={"quote": exact}))
        brief = brief.model_copy(update={"evidence_refs": tuple(refs)})
    else:
        return ranking
    repaired = ranking.model_copy(update={"selection": brief,
        "confidence": min(ranking.confidence, BORDERLINE_CONFIDENCE),
        "rationale": "Исправлено оформление отбора. " + ranking.rationale})
    return ranking if selection_reason(repaired, profile, documents) else repaired
