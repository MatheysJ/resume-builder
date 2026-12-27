from __future__ import annotations

import re
import unicodedata

_WORD = re.compile(r"[^\W_]+")


def normalize(text: str) -> str:
    """Lowercase, drop accents and keep only letters and digits, one space apart.

    Used to compare text typed by different people: company names, job titles,
    form questions. "Back-End Sênior" and "back end senior" become the same key.
    """
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(_WORD.findall(plain))


_STOPWORDS = {
    "pt": frozenset(
        "de da do das dos que para com uma um os as em no na nos nas por não ou você "
        "seu sua experiência conhecimento conhecimentos vaga requisitos desejável "
        "atividades responsabilidades benefícios trabalho".split()
    ),
    "en": frozenset(
        "the and of to with for you we our your is are will be in on or as an "
        "experience knowledge requirements responsibilities benefits work team "
        "skills role".split()
    ),
    # Common in Latin American postings; without it, Spanish reads as Portuguese.
    "es": frozenset(
        "de que para con una un los las el y en del por no o tu su experiencia "
        "conocimiento conocimientos requisitos deseable responsabilidades beneficios "
        "trabajo equipo desarrollo".split()
    ),
}


def detect_language(text: str) -> str | None:
    """Guess `pt`, `en` or `es` by counting common words; None when it cannot tell."""
    words = text.casefold().split()
    counts = {
        language: sum(word.strip(".,;:()!?\"'") in stopwords for word in words)
        for language, stopwords in _STOPWORDS.items()
    }
    best = max(counts, key=lambda language: counts[language])
    if counts[best] == 0 or list(counts.values()).count(counts[best]) > 1:
        return None
    return best
