"""Criterios de experiencia, antigüedad e idioma para las ofertas."""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, time, timedelta, timezone

from langdetect import DetectorFactory, LangDetectException, detect_langs

CR_TZ = timezone(timedelta(hours=-6))
DetectorFactory.seed = 0


def fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", fold(text or "")).strip()


NUMBERS = {
    "zero": 0, "cero": 0, "one": 1, "un": 1, "uno": 1, "una": 1,
    "two": 2, "dos": 2, "three": 3, "tres": 3, "four": 4, "cuatro": 4,
    "five": 5, "cinco": 5, "six": 6, "seis": 6, "seven": 7, "siete": 7,
    "eight": 8, "ocho": 8, "nine": 9, "nueve": 9, "ten": 10, "diez": 10,
    "eleven": 11, "once": 11, "twelve": 12, "doce": 12,
    "eighteen": 18, "dieciocho": 18, "twenty four": 24, "veinticuatro": 24,
}
NUMBER = r"(?:\d+(?:[.,]\d+)?|" + "|".join(NUMBERS) + ")"
DURATION = re.compile(
    rf"(?<!\w)(?P<over>\b(?:mas de|more than|over)\b|>)?\s*(?P<minimum>{NUMBER})"
    rf"(?:\s*(?:[-–—/]|a\b|hasta\b|to\b|y\b|and\b|o\b|or\b)\s*(?P<maximum>{NUMBER}))?"
    r"\s*\+?[- ]*(?P<unit>anos?|years?|yrs?|mes(?:es)?|months?|mos?)\b"
    rf"(?:\s+(?:(?:y|and)\s+)?(?P<extra>{NUMBER})\s*(?:mes(?:es)?|months?|mos?)\b)?"
)
EXPERIENCE = re.compile(r"\b(?:experiencia|experience|trabajando|working|desarrollando)\b")
NO_EXPERIENCE = re.compile(
    r"\b(?:sin experiencia|no (?:se )?(?:requiere|necesita) experiencia|"
    r"no (?:prior |previous |work )?experience|experience (?:is )?not required)\b"
)


def _quantity(value: str) -> float:
    return NUMBERS[value] if value in NUMBERS else float(value.replace(",", "."))


def entry_experience(title: str, description: str, months: int | None = None) -> bool:
    text = fold(f"{title}\n{description}")
    text = re.sub(r"\b(experience|experiencia):\s*\n\s*", r"\1: ", text)
    confirmed = months is not None or bool(NO_EXPERIENCE.search(text))
    if months is not None and not 0 <= months <= 12:
        return False
    for line in re.split(r"\n|(?<=[.!?;])\s+", text):
        if not EXPERIENCE.search(line):
            continue
        for match in DURATION.finditer(line):
            factor = 1 if match["unit"].startswith(("mes", "mo")) else 12
            minimum = _quantity(match["minimum"])
            maximum = _quantity(match["maximum"]) if match["maximum"] else minimum
            total = factor * max(minimum, maximum) + _quantity(match["extra"] or "0")
            if total > 12 or (match["over"] and total >= 12):
                return False
            confirmed = True
    return confirmed


MONTHS = dict(zip("jan feb mar apr may jun jul aug sep oct nov dec".split(), range(1, 13)))
MONTHS.update(ene=1, abr=4, ago=8, set=9, dic=12)
RELATIVE_DATE = re.compile(
    r"\b(\d+)\s*(min(?:utos?|utes?)?|h(?:rs?|oras?|ours?)?|d(?:ias?|ays?)?)\b"
)


def publication_time(text: str, observed: datetime) -> datetime | None:
    """Devuelve la hora conocida o la más antigua compatible con la fecha visible."""
    value = (text or "").strip()
    if not value:
        return None
    try:
        exact = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        pass
    else:
        return exact if exact.tzinfo else exact.replace(tzinfo=CR_TZ)

    local_day = observed.astimezone(CR_TZ).date()
    midnight = datetime.combine(local_day, time.min, tzinfo=CR_TZ)
    normalized = norm(value)
    if re.search(r"\b(?:actualizad[oa]s?|updated|reposted|republicad[oa]s?)\b", normalized):
        return None
    if re.search(r"\b(hoy|today)\b", normalized):
        return midnight
    if re.search(r"\b(ayer|yesterday)\b", normalized):
        return midnight - timedelta(days=1)
    if re.search(r"\b(just now|ahora mismo|hace instantes)\b", normalized):
        return observed - timedelta(minutes=1)
    if re.search(r"\b(menos de una hora|less than an hour)\b", normalized):
        return observed - timedelta(hours=1)
    match = RELATIVE_DATE.search(fold(value))
    if match:
        unit = {"m": "minutes", "h": "hours", "d": "days"}[match[2][0]]
        # «Hace 5 horas» puede representar hasta 6 horas de antigüedad.
        return observed - timedelta(**{unit: min(int(match[1]) + 1, 3650)})

    numeric = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", value)
    dmy = re.fullmatch(r"(\d{1,2}) (?:de )?([a-z]{3})[a-z]* (?:de )?(\d{4})", normalized)
    mdy = re.fullmatch(r"([a-z]{3})[a-z]* (\d{1,2}) (\d{4})", normalized)
    try:
        if numeric:
            return datetime(int(numeric[3]), int(numeric[2]), int(numeric[1]), tzinfo=CR_TZ)
        if dmy and dmy[2] in MONTHS:
            return datetime(int(dmy[3]), MONTHS[dmy[2]], int(dmy[1]), tzinfo=CR_TZ)
        if mdy and mdy[1] in MONTHS:
            return datetime(int(mdy[3]), MONTHS[mdy[1]], int(mdy[2]), tzinfo=CR_TZ)
    except ValueError:
        return None
    return None


FOREIGN_LANGUAGE = re.compile(
    r"\b(?:ingles|english|bilingue|bilingual|portugues|portuguese|frances|french|"
    r"aleman|german|italiano|italian|mandarin|japones|japanese)\b"
)
OPTIONAL_ENGLISH = re.compile(
    r"\b(?:no (?:se )?(?:requiere|necesita) ingles|"
    r"ingles (?:es )?(?:deseable|opcional|no (?:requerido|indispensable)))\b"
)


def detect_language(text: str) -> str:
    try:
        best = detect_langs(text)[0]
    except LangDetectException:
        return ""
    return best.lang if best.prob >= 0.9 else ""


def spanish_job(description: str) -> bool:
    if not description or FOREIGN_LANGUAGE.search(OPTIONAL_ENGLISH.sub("", norm(description))):
        return False
    if detect_language(description) != "es":
        return False
    return all(detect_language(line) in ("", "es") for line in description.splitlines()
               if len(line.split()) >= 12)
