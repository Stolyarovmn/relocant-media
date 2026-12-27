"""Cheap tripwire for untranslated prose; names are not a language verdict."""
import re

_SERBIAN = set("крајњи завршетак изградње пропратних саобраћајница градоначелник "
               "изјавио добијени локацијски године очекује током крену радови "
               "теренима такмичење препонском јахању бесплатан одржаће саопштено "
               "трка трку трке трци трком тркама "
               "магла маглы магле маглу маглой magla magle magli maglu maglom "
               "дрес дреса дресу дресом дресове дресова дресы дресов dres dresa dresu "
               "dresom dresove dresova".split())


def _prose(text: str) -> str:
    # Short quoted proper names may retain Serbian spelling. Sentences do not.
    text = re.sub(r'[«„“"]([^»“”"\n]{1,70})[»“”"]',
                  lambda m: " " if len(m[1].split()) <= 6 and m[1][0].isupper()
                  and not any(w.casefold() in _SERBIAN for w in m[1].split()) else m[0], text)
    return text


# Letters that exist in Serbian Cyrillic but not in Russian. In a Russian post even a
# capitalised street name like «Војвођанска» reads as a typo and cannot be typed into a
# navigator, so names are transcribed to Russian with the Latin original in brackets.
SERBIAN_ONLY_CYRILLIC = re.compile(r"[јљњћђџЈЉЊЋЂЏ]")

# В сербском прошедшем времени «су» может стоять с обеих сторон
# причастия. Буквы при этом могут целиком совпадать с русским алфавитом.
# Регистр вспомогательного глагола важен для названий и аббревиатур.
_SERBIAN_PERFECT = re.compile(
    r"\b(?:[А-Яа-я][а-я]+л[иеа]\s+су|су\s+(?:се\s+)?[а-я]{2,}л[иеа])\b"
)
_LOOKALIKES = str.maketrans("aceopxy", "асеорху")
_MIXED_WORD = re.compile(r"(?<!\S)([а-яё]+)[aceopxy]([а-яё]+)(?=[,.!?…]?(?:\s|$))")
_ROUTE_PAIR = re.compile(
    r"(?<!\S)([А-ИК-Ш][а-ик-шђћ]{3,45}) \(([A-ZČĆŽŠĐ][a-zčćžšđ]{3,45})\)(?=[,.!?…]?(?:\s|$))"
)
_SERBIAN_LATIN = str.maketrans("абвгдђежзиклмнопрстћуфхцчш", "abvgdđežziklmnoprstćufhcčš")

# Только известные формы топонимов. Окончание в сербской цитате зависит от предлога.
_ROUTE_NAMES = {
    "Ваљево": ("Валево", {"Valjevo", "Valjeva", "Valjevu", "Ваљево", "Ваљева", "Ваљеву"}),
    "Мислођин": ("Мислоджин", {"Mislođin", "Mislođina", "Mislođinu", "Мислођин"}),
    "Раља": ("Раля", {"Ralja", "Ralje", "Ralji", "Раља"}),
}
_PLACE = re.compile(r"(?<!\S)(Ваљево|Мислођин|Раља)(?=\s|[.,!?…](?:\s|$)|$)")
_FOG = re.compile(
    r"(?<!\S)(?:(?P<about>[Оо]) (?P<possible>возможной )?(?:магле|magl[ei])"
    r"|(?P<cause>[Ии]з-за) (?:маглы|magle))(?=\s|[.,!?…](?:\s|$)|$)"
)


def normalize_road_terms(text: str, words: set[str], *, fog: bool) -> str:
    """Исправляем только русскую прозу при наличии опоры в цитатах этого черновика."""
    def place(m: re.Match[str]) -> str:
        spelling, proof = _ROUTE_NAMES[m[0]]
        return spelling if words & proof else m[0]

    def weather(m: re.Match[str]) -> str:
        if m["cause"]:
            return m["cause"] + " тумана"
        return m["about"] + (" возможном" if m["possible"] else "") + " тумане"

    # Не меняем прямую речь, ссылки, хештеги и подписи чужих материалов.
    pieces = re.split(r'(«[^»]*»|„[^“]*“|“[^”]*”|"[^"]*"|https?://\S+|^\s*[>—].*$)',
                      text, flags=re.MULTILINE)
    if any(re.search(r'[«»„“”"]', part) for part in pieces[::2]):
        return text
    for index in range(0, len(pieces), 2):
        part = _PLACE.sub(place, pieces[index])
        if fog:
            part = _FOG.sub(weather, part)
            part = re.sub(r"(?<!\S)Участникам движения просят\b",
                          "Участников движения просят", part)
        pieces[index] = part
    return "".join(pieces)


def normalize_route_names(text: str, quoted_names: set[str]) -> str:
    """Только однозначные пары, где исходное написание уже стоит рядом."""
    def replace(m: re.Match[str]) -> str:
        name, latin = m.groups()
        if latin not in quoted_names or name.lower().translate(_SERBIAN_LATIN) != latin.lower():
            return m[0]
        return name.replace("ђ", "дж").replace("ћ", "ч") + " (" + latin + ")"

    return _ROUTE_PAIR.sub(replace, text)


def normalize_draft_letters(text: str) -> str:
    """Один латинский двойник в середине строчного слова до проверки черновика."""
    # Границы по пробелам сохраняют адреса, ссылки, имена аккаунтов и коды.
    return _MIXED_WORD.sub(
        lambda m: m[0].translate(_LOOKALIKES) if len(m[0]) >= 5 else m[0], text,
    )


def serbian_cyrillic_words(text: str) -> list[str]:
    text = re.sub(r"https?://\S+", "", text)
    return [word for word in re.findall(r"[^\W\d_]+", text) if SERBIAN_ONLY_CYRILLIC.search(word)]


def draft_language_reason(title: str, body: str) -> str | None:
    """Reject clear Serbian/Latin prose, never claim perfect language detection."""
    for text in (title.removeprefix("[тестовый запуск]"), body):
        text = re.sub(r"https?://\S+", "", text)
        if SERBIAN_ONLY_CYRILLIC.search(text) or _SERBIAN_PERFECT.search(text):
            return "draft_requires_russian_translation"
        prose = _prose(text)
        words = re.findall(r"[^\W\d_]+", prose)
        if any(word.casefold() in _SERBIAN for word in words):
            return "draft_requires_russian_translation"
        # Preserve capitalized local street/venue names, but not Latin sentences.
        lower = " ".join(w for w in words if not (w[0].isupper() and re.search(r"[a-zA-Z]", w)))
        russian = len(re.findall(r"[а-яёА-ЯЁ]", lower))
        latin = len(re.findall(r"[a-zA-ZčćžšđČĆŽŠĐ]", lower))
        if not re.search(r"[а-яёА-ЯЁ]", prose) or latin > max(12, russian // 3):
            return "draft_requires_russian_translation"
    return None
