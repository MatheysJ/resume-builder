"""Rules that discard a job before any token is spent (§5.2 of the spec).

Every rule only discards on explicit evidence: a title with no seniority word,
a posting that does not say where the work happens or a salary in another
currency all pass, because the analysis can still judge them and a wrong
discard is invisible.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass

from jobhunt.db import NO_DESCRIPTION, Posting
from jobhunt.profile import Filters
from jobhunt.text import detect_language, normalize

# Matched against `normalize(title)`: lowercase, no accents, words one space apart.
_SENIORITY = {
    "intern": re.compile(r"\b(estagio|estagiari[oa]|intern|internship|trainee)\b"),
    "junior": re.compile(r"\b(junior|jr|entry level)\b"),
    "mid": re.compile(r"\b(pleno|mid|mid level|semi senior|ssr|pl(?! sql))\b"),
    "senior": re.compile(r"\b(senior|sr)\b"),
    "staff": re.compile(r"\b(staff|principal)\b"),
    "lead": re.compile(r"\b(lead|lider|tech lead|head|manager|gerente|coordenador[a]?)\b"),
}
_SENIORITY_NAMES = {
    "intern": "estágio", "junior": "júnior", "mid": "pleno", "senior": "sênior",
    "staff": "staff", "lead": "liderança",
}

# Matched against `normalize(title + location + description)`.
_WORK_MODEL = {
    "remote": re.compile(r"\b(remoto|remote|home office|anywhere|teletrabalho)\b"),
    "hybrid": re.compile(r"\b(hibrido|hybrid)\b"),
    "onsite": re.compile(r"\b(presencial|on site|onsite|in office)\b"),
}
_WORK_MODEL_NAMES = {"remote": "remoto", "hybrid": "híbrido", "onsite": "presencial"}

_PJ = re.compile(r"\b(pj|pessoa juridica)\b")
_MONTHLY = {"yearly": 1 / 12, "monthly": 1.0, "weekly": 52 / 12, "daily": 21.0, "hourly": 168.0}


@dataclass(frozen=True)
class Duplicate:
    job_id: int
    site: str


def seniorities(title: str) -> set[str]:
    """Seniority levels the title names; empty when it names none."""
    text = normalize(title)
    return {level for level, pattern in _SENIORITY.items() if pattern.search(text)}


def work_models(posting: Posting) -> set[str]:
    """Work models the posting mentions; `is_remote` from the site counts as remote."""
    text = normalize(f"{posting.title} {posting.location} {posting.description}")
    found = {model for model, pattern in _WORK_MODEL.items() if pattern.search(text)}
    if posting.is_remote:
        found.add("remote")
    return found


def monthly_salary(posting: Posting, pj_factor: float) -> float | None:
    """Posted salary as a monthly CLT equivalent in BRL; None when it cannot be compared."""
    value = posting.salary_max or posting.salary_min
    if not value or (posting.salary_currency or "").upper() != "BRL":
        return None
    factor = _MONTHLY.get((posting.salary_interval or "").lower())
    if factor is None:
        return None
    monthly = value * factor
    text = normalize(f"{posting.title} {posting.description}")
    if posting.job_type == "contract" or _PJ.search(text):
        monthly /= pj_factor
    return monthly


def _contains_words(text: str, phrase: str) -> bool:
    words, wanted = normalize(text).split(), normalize(phrase).split()
    return bool(wanted) and any(
        words[i:i + len(wanted)] == wanted for i in range(len(words) - len(wanted) + 1)
    )


_LANGUAGE_NAMES = {"pt": "português", "en": "inglês", "es": "espanhol"}


def discard_reason(
    posting: Posting,
    filters: Filters,
    *,
    duplicate: Duplicate | None = None,
    languages: Collection[str] | None = None,
) -> str | None:
    """Why the job should be discarded, in Portuguese, or None when it goes on.
    `languages` are those with a master resume; a job in another one cannot be tailored."""
    if duplicate is not None:
        return f"duplicada da vaga #{duplicate.job_id} ({duplicate.site})"
    if not posting.description.strip():
        return NO_DESCRIPTION

    if languages:
        language = detect_language(f"{posting.title}\n{posting.description}")
        if language is not None and language not in languages:
            name = _LANGUAGE_NAMES.get(language, language)
            return f"idioma sem currículo mestre: {name}"

    for company in filters.exclude_companies:
        if _contains_words(posting.company, company):
            return f"empresa excluída: {company}"
    for term in filters.exclude_terms:
        if _contains_words(posting.title, term):
            return f"termo excluído no título: {term}"

    if filters.seniority:
        levels = seniorities(posting.title)
        if levels and not levels & set(filters.seniority):
            names = ", ".join(_SENIORITY_NAMES[level] for level in sorted(levels))
            return f"senioridade fora do perfil: {names}"

    models = work_models(posting)
    if filters.work_model and models and not models & set(filters.work_model):
        names = ", ".join(_WORK_MODEL_NAMES[model] for model in sorted(models))
        return f"modelo de trabalho fora do perfil: {names}"

    if filters.locations and "remote" not in models and posting.location:
        place = f"{posting.location} {posting.title}"
        if not any(_contains_words(place, location) for location in filters.locations):
            return f"sem trabalho remoto e fora de {', '.join(filters.locations)}"

    if filters.min_salary is not None:
        monthly = monthly_salary(posting, filters.pj_factor)
        if monthly is not None and monthly < filters.min_salary:
            return (
                f"salário publicado abaixo do mínimo: R$ {monthly:,.0f}/mês "
                f"(mínimo R$ {filters.min_salary:,.0f})"
            ).replace(",", ".")
    return None
