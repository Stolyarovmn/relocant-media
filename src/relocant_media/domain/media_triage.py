"""Смена мест в предварительном сравнении без решений о судьбе материалов."""

import html
import math
import re
from collections import Counter, defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

_SERBIAN = str.maketrans(dict(zip(
    "абвгдђежзијклљмнњопрстћуфхцчџшšđžćč",
    "a b v g d dj e z z i j k l lj m n nj o p r s t c u f h c c dz s s dj z c c".split(),
    strict=True,
)))
_STOP = frozenset("""
    ali bila bilo danas gde ima ipak ili jos kao kako kada koji koja koje nakon nije nisu
    nova novi ove zbog samo sve svi sada sta sto vise vreme kod tekst video foto izvor
    dana podeli vest vesti komentara srbija srbije srbiji rekao saopstio navodi
""".split())
_CHANGE = re.compile(
    r"\b(?:demant|opovrg|neistin|isprav|otkaz|otvoren|zatvoren|odloz|povuc|ukida|ne\b)"
)
_SERVICE = re.compile(
    r"\b(?:moratorijum|penzij|isplat|isplaciv|socijaln\w* davanj|placen\w* odsustv|"
    r"olaksic|telefonsk\w* linij|prijav\w* za pomoc|da se (?:jave|prijav|evidentir)|"
    r"nose maske|obustav\w* saobracaja)"
)
_DISTRICT = re.compile(r"\b(?:baric(?:a|u|em)?|umk[aeui]|umci|obrenov(?:ac|c\w*)|"
                       r"cukaric\w*|sremcic\w*|beograd\w*)\b")
_POLITICS = re.compile(
    r"\b(?:politic|izbor|vladajuc|opozici|strank|poslani|parlament|mandat|koalicij|"
    r"sns\b|sps\b|ssp\b|zlf\b|vucic|dacic|brnabic|djilas|vlad[aeiu]\b|ministr|ministar|"
    r"predsedni|skupstin|premijer|protest)"
)
_STATEMENT = re.compile(
    r"\b(?:izjav|poruc|ocen|rekao|rekla|kaze|kazao|optuz|reagov|odgovor|kritik|"
    r"saopst|tvrdi|smatra|ostavk|rasprav|izbor|opozicij)"
)
_IMPACT = re.compile(
    r"\b(?:saobrac|prevoz|most|ulic|zatvor|bezbed|upozor|prekid|obustav|izmen|prijav|rok|"
    r"cen[aeiu]\b|racun|plat[ae]|penzij|stranc|borav|viz[aeu]\b|zakon|odluk|donel|doneo|"
    r"usvoj|stupa|porez|sajam|isplat|dokument|skol|zdrav|vod[aeui]\b|struj|evakua|zagad|"
    r"blokad|linij|otkaz|odloz|pomoc|pozar|radov|pravil|tarif|najam|dozvol|koncert|festival)"
)


def _statement(title: str, text: str, original: str) -> bool:
    """Признак для порядка сравнения. При указании последствий сохраняем место."""
    return bool(_POLITICS.search(title) and (":" in original or _STATEMENT.search(text))
                and not _IMPACT.search(text) and not _service(title, text))


# Только устойчивые обороты. В той же статье может быть второе, буквальное
# употребление слова. Его по-прежнему должны увидеть проверки ниже.
_RHETORIC = re.compile(
    r"\b(?:vodi (?:drzavu|drzava|kampanju|pregovore|razgovore|istragu|politiku)|"
    r"politick(?:u cenu|a cena|e cene|oj ceni)|(?:kritik\w*|optuzb\w*) na racun|"
    r"donosenje odluka(?= nec[eu] cekati\b)|donosio odluke(?= (?:kazao|pred nama)\b)|"
    r"odluka(?= biramo coveka\b)|a ne povratak(?= u jedno)|ne kao jednog|"
    r"racunajuci da|racunamo i verujemo|pravili (?:neku tajnu|plan)|"
    r"otvoreni smo za (?:razgovor|dijalog|suocavanje))\b"
)

# В тексте политического комментария отделяем название ведомства от угрозы,
# визит от регистрации проживания. Заголовки и другие употребления сохраняем.
_INSTITUTION = re.compile(
    r"\b(?:bezbednosno (?:informativn\w* agencij\w*|obavestajn\w* sistem\w*)|"
    r"bezbednosn\w* (?:sluzb\w*|sistem\w*)|zakonsk\w* (?:i ustavn\w* )?ulo(?:g\w*|zi)|"
    r"tokom boravka(?= u (?!srbij|beograd|zemlj|inostranstv)\w+))\b"
)
_CIVIC_IMPACT = re.compile(
    r"\b(?:privremen|staln|prebival|drzavljan|pasos|azil|migrac|granic|registrac|"
    r"istek|vazenj|produz|dana\b|noci\b|mesec|policij|rizik|opasnost|pretnj|napad|"
    r"kvar|incident|ugrozen|povred|vanredn|krsenj|nasilj|stanovnik|uzbun)"
)

# В бытовых советах «позволить себе» и «помочь вам» не являются выдачей
# разрешения и выплатой пособия. Медицинские сообщения не разбираем как советы.
_ADVICE = re.compile(r"\b(?:znakov\w*|navik\w*|savet\w*|nacin\w*)\b")
_WELLBEING = re.compile(r"\b(?:srecn\w*|raspolozenj\w*|samopouzdanj\w*|zadovoljn\w*)\b")
_CLINICAL = re.compile(
    r"\b(?:lekar|doktor|medicin|pacijen|bolest|bolnic|terapij|ambulant|simptom|"
    r"pregled|vakcin|hitn|lekov|klinik|obole|rizik|opasnost|tretman|savetovalist)"
)
_PERSONAL = re.compile(
    r"\b(?:sebi dozvol\w* da|dozvol\w* sebi da|"
    r"(?:moze|mogu) (?:nam|vam|ti|im) pomoci da|povezan\w* sa zdravljem mozga)\b"
)
_ICE = re.compile(r"\b(?:poledic|zaledjen|zbog leda\b|na ledu\b|klizav\w* (?:kolovoz|trotoar))")

# В рецепте крышка на банке не означает закрытия объекта. Отступление
# от проверки возможно лишь для самих оборотов и только при пометке Jev.
_RECIPE = re.compile(
    r"\b(?:recept\w*|corba|corbu|supa|supu|kolac\w*|tort[aeu]|soliti|soljenj\w*)\b")
_COOKING = re.compile(
    r"\b(?:rern\w*|serp\w*|sastojc\w*|provr[ie]\w*|peci|kotlet\w*|przenj\w*)\b")
_KITCHEN = re.compile(
    r"\b(?:zatvoren(?:oj|u|e) (?:posud[iue]|tegl[iue]|boc[iue]|kutij[iue])|"
    r"dozvol(?:iti|ite) da provri|se vodi rasprava|zadrz(?:e|i|ati) vise vode|"
    r"pravilno soljenje|nece pomoci ako(?= (?:kotlet|meso|povrce))|"
    r"ne mozemo da uticemo na kolicinu tecnosti)\b"
)
_FOOD_ALERT = re.compile(
    r"\b(?:trovanj|otrov|zaraz|alergen|bakterij|salmonel|listerij|kontamin|"
    r"opoziv|povlac|povuk|inspekcij|neispravn|zabran|sanitarn|lek\b|lek[aou]\b)"
)

# Опубликованный опрос доверия и предупреждение об угрозе могут упоминать
# одни и те же учреждения. Исключаем только выражения из описания опроса.
_POLL = re.compile(r"\b(?:anketa|istrazivanje|istrazivanja|barometar)\b")
_TRUST = re.compile(r"\b(?:veruj\w*|poverenj\w*)\b")
_POLL_TERMS = re.compile(
    r"\b(?:bezbednosn\w* (?:institucij\w*|studij\w*|barometr\w*|barometar)|"
    r"percepcij\w* (?:ukupne )?bezbednosne situacije|"
    r"bezbednosne snage(?= (?:\w+ ){0,5}(?:su |je )?na vrhu liste)|"
    r"policija(?= (?:su |je )?na vrhu liste)|"
    r"pretnjama koje (?:ih|ispitanike|gradjane) najvise brinu|pre godinu dana)\b"
)
_POLL_ALERT = re.compile(
    r"\b(?:alarm|hitn|pucnj|eksploz|hapse|uhapse|sukob|izbod|stradal|ubij|"
    r"zabran|nared|operacij|pozivaju|pozvala|pozvao|mere\b|merama\b|red voznje|radno vreme)"
)

# В материале о съёмках название фильма не является адресом. Соседняя
# буквальная улица, сеанс, фестиваль или происшествие остаются защищёнными.
_CINEMA = re.compile(r"\b(?:film\w*|dokumentarac|dokumentarc\w+|dokumentarn\w+)\b")
_PRODUCTION = re.compile(r"\b(?:glum(?:ac|c\w*|ic\w*)|reditelj\w*|ulog\w*|snima\w*)\b")
_SCREENING = re.compile(
    r"\b(?:projekcij|premijer|prikaziv|bioskop|ulaznic|kart[aeui]\b|repertoar|"
    r"otvaranj|dogadjaj|poziv|prikazuj|termin|lokacij|snimanj\w* u ulici)"
)
_FILM_WORDS = re.compile(
    r"\b(?:dokumentarac|dokumentarc\w+|dokumentarn\w* (?:film|serijal|serij)\w*|"
    r"strava u ulici brestova|odluku koja (?:mu|joj) je otvorila|"
    r"doneo (?:samo )?reditelj|ovako otvorenog)\b"
)

# Защитные корни «most», «škol» и «zdrav» многозначны. Уточняем
# конкретное употребление только после метки Jev. Повторные упоминания
# и опасные сочетания ниже по тексту проверяются независимо.
_SPEECH = re.compile(
    r"\b(?:most (?:ovih )?(?:naglih |politickih )?promena|"
    r"donosio odluke u teskim situacijama)\b"
)
_WORSHIP = re.compile(r"\b(?:liturgij\w*|besed[aeui]|propoved\w*)\b")
_SERMON = re.compile(r"\b(?:skola vere|temelji zdravog drustva)\b")
_NEXT_WEEK = re.compile(r"\bnaredne nedelje\b")


def _figurative_use(title: str, lead: str, *, speech: bool) -> str:
    text = title + " " + lead
    # «На следующей неделе» не является распоряжением (naredba).
    if (any(r.search(text) for r in (_CIVIC_IMPACT, _CLINICAL, _DISTRICT))
            or _POLL_ALERT.search(_NEXT_WEEK.sub(" ", text))):
        return text
    if speech:
        return _SPEECH.sub(" ", title) + " " + _SPEECH.sub(" ", lead)
    return title + " " + _SERMON.sub(" ", lead)


def _poll_context(title: str, lead: str) -> str:
    context = _POLL_TERMS.sub(" ", title) + " " + _POLL_TERMS.sub(" ", lead)
    if _CIVIC_IMPACT.search(context) or _POLL_ALERT.search(context) or _CLINICAL.search(context):
        return title + " " + lead
    return context


def _political_text(title: str, lead: str) -> str:
    # Не образуем оборот на границе заголовка и статьи. Новое употребление
    # в полном тексте проверяем даже при согласии модели с первой оценкой.
    text = title + " " + lead
    if not _CIVIC_IMPACT.search(text) and _POLITICS.search(text):
        lead = _INSTITUTION.sub(" ", lead)
    return _RHETORIC.sub(" ", title) + " " + _RHETORIC.sub(" ", lead)


def can_defer_media(row: "MediaItem", *, noise: bool = False, politics: bool = False) -> bool:
    """Практические изменения и опровержения не уступают место по оценке модели."""
    title = _clean(row.title)
    lead = _clean(row.lead)
    text = title + " " + lead
    if (not row.movable or row.local or _CHANGE.search(title) or _service(title, text)
            or _ICE.search(text)):
        return False
    if politics:
        text = _political_text(title, lead)
        if _POLITICS.search(title) and _SPEECH.search(text):
            text = _figurative_use(title, lead, speech=True)
    elif (noise and _POLL.search(title) and _TRUST.search(title)
          and re.search(r"\bbezbednosn\w* institucij", title)):
        text = _poll_context(title, lead)
    elif (noise and _ADVICE.search(title) and _WELLBEING.search(title)
          and not _CLINICAL.search(text)):
        text = title + " " + _PERSONAL.sub(" ", lead)
    elif noise and _RECIPE.search(title) and _COOKING.search(lead):
        if (_FOOD_ALERT.search(text) or _POLL_ALERT.search(text) or _CLINICAL.search(text)
                or any(not m.group().startswith(("dana", "noci", "mesec"))
                       for m in _CIVIC_IMPACT.finditer(text))):
            return False
        text = title + " " + _KITCHEN.sub(" ", lead)
    elif noise and _CINEMA.search(title) and _PRODUCTION.search(text):
        if any(rule.search(text) for rule in (
                _CIVIC_IMPACT, _POLL_ALERT, _CLINICAL, _SCREENING, _DISTRICT)):
            return False
        text = _FILM_WORDS.sub(" ", title) + " " + _FILM_WORDS.sub(" ", lead)
    elif noise and _WORSHIP.search(title) and _SERMON.search(lead):
        text = _figurative_use(title, lead, speech=False)
    if _IMPACT.search(text):
        return False
    if not noise:
        return not _CHANGE.search(text)
    # «ne» в выдержке из постороннего комментария само по себе не означает
    # опровержения. Отрицание в заголовке, ограничения и отмены защищены.
    return (all(word == "ne" for word in _CHANGE.findall(text))
            and not re.search(r"\bne (?:radi|vazi|moz|mog|vozi|prima|sme|plac|ulaz|"
                              r"prolaz|odrz|ide\b|idu\b|dolaz|potreb|dozvol|funkcion)", text))


@dataclass(frozen=True)
class MediaItem:
    key: int
    title: str
    lead: str
    deadline: datetime
    local: bool
    movable: bool


def _clean(value: str) -> str:
    return " ".join(re.findall("[a-z0-9]+", html.unescape(value).lower().translate(_SERBIAN)))


def _roots(text: str) -> set[str]:
    return {word[:6] if len(word) > 6 else re.sub(r"(?<=....)[aeiou]$", "", word)
            for word in text.split()
            if len(word) >= 3 and word not in _STOP and not word.isdigit()}


def voting_access(text: str) -> bool:
    """В нормализованном тексте есть условия доступа к голосованию для жителей."""
    if re.search(r"\b(?:zatvorena (?:su )?biralista|biralista zatvorena|"
                 r"zavrseno (?:je )?glasanje)\b", text) and re.search(
                     r"\b(?:broj\w* (?:se )?glasov|rezultat\w* izbor)", text):
        return False
    return bool(
        re.search(r"\b(?:glasanj\w* van birack\w* mesta|glasanj\w* od kuce)\b", text)
        or re.search(
            r"\b(?:premest|izmest|preselj|prebac|promenj|izmenj)\w* (?:\w+ ){0,4}"
            r"(?:birack\w* mest|biralist)", text,
        )
        or re.search(r"\b(?:birack\w* mest\w*|biralist\w*) (?:\w+ ){0,3}"
                     r"(?:premest|izmest|preselj|prebac)", text)
        or (re.search(r"\b(?:glasaj|glasat|birac|biralist)", text)
            and re.search(r"\b(?:nov|izmenjen|promenjen)\w* (?:su )?(?:adres|lokacij)", text))
    )


def _service(title: str, text: str) -> bool:
    medical = (re.search(r"\b(?:dom zdravlja|ambulant|bolnic)", text)
               and re.search(r"\b(?:zatvor|premesten|pacijent|dezurstv)", title))
    return bool(medical or _SERVICE.search(title) or voting_access(text))


def _topics(texts: dict[int, tuple[str, str]]) -> dict[int, int]:
    """Сходство только с представителем темы. Цепочки совпадений не склеиваем."""
    terms = {key: (_roots(title), _roots(lead)) for key, (title, lead) in texts.items()}
    counts = Counter(word for title, lead in terms.values() for word in title | lead)
    weights = {w: math.log((len(texts) + 1) / (n + 1)) ** 2 + 0.1 for w, n in counts.items()}

    def mass(words: set[str]) -> float:
        return sum(weights[w] for w in sorted(words))

    # Ограничиваем число соседей по общему слову, сохраняя обход всей очереди.
    index: dict[str, deque[int]] = defaultdict(lambda: deque(maxlen=48))
    vectors: dict[int, tuple[set[str], float, tuple[str, ...]]] = {}
    topics = {}
    for key, (title, lead) in terms.items():
        words = title | lead
        norm = math.sqrt(mass(words))
        headline = texts[key][0]
        marks = (*re.findall(r"\d+", headline), *_CHANGE.findall(headline))
        neighbours = Counter(i for w in sorted(words) for i in index[w])
        best, leader = 0.40, key
        for other, hits in neighbours.most_common(24):
            if hits < 3:
                break
            previous, length, flags = vectors[other]
            if flags != marks or not title.intersection(terms[other][0]):
                continue
            score = mass(words & previous) / (norm * length)
            if score >= best:
                best, leader = score, other
        topics[key] = leader
        if leader == key:
            vectors[key] = words, norm, marks
            for word in words:
                index[word].append(key)
    return topics


def _history(runs: Iterable[dict[str, Any]]) -> tuple[set[int], Counter[int]]:
    seen: set[int] = set()
    deferred: Counter[int] = Counter()
    for run in runs:
        batch = run.get("batch_preselection")
        if not isinstance(batch, dict):
            continue
        for field in ("selected_ids", "deferred_ids", "full_review_ids", "media_extension_ids",
                      "protected_ids"):
            ids = batch.get(field)
            if not isinstance(ids, list):
                continue
            unique = {i for i in ids if type(i) is int}
            seen.update(unique)
            if field == "deferred_ids" and batch.get("status") == "ranked":
                deferred.update(unique)
    return seen, deferred


def spread_deadline_group(
    items: list[MediaItem], shortlist: list[int], history: list[dict[str, Any]], *,
    group: set[int], target: int, preferred: set[int],
) -> tuple[dict[int, int], set[int]]:
    """Дать разным материалам с общим сроком хотя бы одно сравнение.

    Не вытесняем более близкий срок, полезную местную тему или единственный
    шанс новости с таким же сроком. У неудачного сравнения нет решения об отказе.
    """
    seen, deferred = _history(run for run in history
                              if isinstance(run.get("batch_preselection"), dict)
                              and run["batch_preselection"].get("status") == "ranked")
    visible = set(shortlist)
    unseen = group - seen
    needed = target - len(unseen & visible)
    if needed <= 0:
        return {}, unseen & visible
    candidates = [r for r in items if r.key in unseen and r.key not in visible and not r.local]
    if not candidates:
        return {}, unseen & visible
    deadline = candidates[0].deadline
    options = []
    for row in items:
        if (row.key not in visible or not row.movable or row.local or row.key in preferred
                or row.deadline < deadline or (row.deadline == deadline and not deferred[row.key])):
            continue
        title = _clean(row.title)
        if _CHANGE.search(title) or _service(title, title + " " + _clean(row.lead)):
            continue
        options.append(row)
    # Сначала повторно отложенные. Среди остальных уступают только те,
    # кому до срока дольше, начиная с последних позиций списка.
    options.sort(key=lambda r: (deferred[r.key], r.deadline, shortlist.index(r.key)), reverse=True)
    candidates.sort(key=lambda r: (r.key not in preferred, r.key))
    # Учитываем близкие пересказы так же, как при обычной смене позиций.
    topics = _topics({r.key: (_clean(r.title), _clean(r.lead))
                      for r in items if r.key in visible or r.key in unseen})
    represented = {topics[k] for k in visible if k in topics}
    distinct = []
    for candidate in candidates:
        if topics[candidate.key] not in represented:
            distinct.append(candidate)
            represented.add(topics[candidate.key])
    moved = {old.key: new.key for old, new in zip(options[:needed], distinct, strict=False)}
    return moved, (unseen & visible) | set(moved.values())


def rotate_media(
    items: list[MediaItem], shortlist: list[int], runs: Iterable[dict[str, Any]],
    *, preferred: set[int] | None = None, screen_in_python: bool = True,
) -> tuple[dict[int, int], dict[str, int]]:
    """До пяти новых тем за счёт повторно отложенных, без изменения размера окна."""
    seen, deferred = _history(runs)
    texts = {row.key: (_clean(row.title), _clean(row.lead)) for row in items}
    topics = _topics(texts)
    occupied = set(shortlist) | seen
    represented = {topic for key, topic in topics.items() if key in occupied}
    # Оставляем в окне хотя бы одного представителя каждой темы, отдавая
    # предпочтение защищённому месту, затем ближайшему сроку.
    leaders: dict[int, int] = {}
    for row in sorted(items, key=lambda r: (r.movable, r.deadline, r.key)):
        if row.key in shortlist:
            leaders.setdefault(topics[row.key], row.key)
    in_window = Counter(topics[i] for i in shortlist if i in topics)
    early: dict[int, str] = {}
    statements: set[int] = set()
    candidates = []
    slots = []
    once = []
    for row in items:
        key = row.key
        title, lead = texts[key]
        text = title + " " + lead
        service = _service(title, text)
        if _statement(title, text, row.title):
            statements.add(key)
        if (key in shortlist and row.movable and not service and not _CHANGE.search(title)):
            leader = leaders[topics[key]]
            if leader == key and in_window[topics[key]] > 1:
                continue
            if (screen_in_python and not row.local and key not in (preferred or ())
                    and not _IMPACT.search(text) and not _CHANGE.search(lead)):
                if leader != key:
                    original = " ".join(texts[leader])
                    if re.findall(r"\d+", text) == re.findall(r"\d+", original):
                        early[key] = "similar"
                elif key in statements:
                    early[key] = "statement"
            if key in early or deferred[key] >= 2:
                slots.append(row)
            elif deferred[key] == 1 and not row.local and key not in (preferred or ()):
                once.append(row)
        if key in occupied or topics[key] in represented or key in statements:
            continue
        useful = service and (row.local or bool(_DISTRICT.search(text)))
        candidates.append((not useful, not row.local, row.deadline, key))
    # Что заняло больше обычных мест в текущей группе, то и проверяем первым.
    pressure = Counter(early.values())
    slots.sort(key=lambda r: (pressure[early.get(r.key, "")], deferred[r.key],
                              r.deadline, shortlist.index(r.key)), reverse=True)
    swaps: dict[int, int] = {}
    for ordinary, _, deadline, key in sorted(candidates):
        if len(swaps) >= 5 or not slots:
            break
        if topics[key] in represented:
            continue
        # Местная спортивная заметка уступает место только местной полезной теме.
        slot = next((s for s in slots if (not s.local or not ordinary)
                     and (s.key not in early or deadline <= s.deadline)), None)
        if slot is not None:
            slots.remove(slot)
            swaps[slot.key] = key
            represented.add(topics[key])
    # Допускаем одну новую тему к независимому сравнению за счёт общей,
    # уже отложенной темы. Срок новой темы не позже исходной.
    promoted = False
    if preferred and once and len(swaps) < 5:
        target = max(once, key=lambda row: row.deadline)
        for _, _, deadline, key in sorted(candidates):
            if key in preferred and topics[key] not in represented and deadline <= target.deadline:
                swaps[target.key] = key
                promoted = True
                break
    sizes = Counter(topics.values())
    return swaps, {
        **({"statements": len(statements)} if statements else {}),
        **{f"{kind}_slots": n for kind, n in pressure.items()},
        **{f"{kind}_replaced": sum(early.get(i) == kind for i in swaps) for kind in pressure},
        **({"promoted": 1} if promoted else {}),
        "evaluated": len(items), "topics": len(sizes),
        "grouped": sum(size for size in sizes.values() if size > 1),
        "unseen": sum(row.key not in seen for row in items), "rotated": len(swaps),
    }
