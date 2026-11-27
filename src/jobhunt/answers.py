"""Answers to application form questions (§5.7), resolved in this order:

1. data of the master resume (name, e-mail, phone, links, city);
2. deterministic rules: "how many years of experience with X?" from
   `skills[].years`, "have you worked at this company?" from the master, and
   "tell us about yourself" from the application text tailor wrote for the job;
3. saved answers: the profile's and those confirmed before, by normalized
   question, exact first and then with difflib similarity ≥ SIMILARITY;
4. the model, only for new questions, within the field's options. Its answer
   is saved with reviewed = false, for you to confirm (`jobhunt answers`).

A field nobody can answer is left for you to fill in the browser.
"""

from __future__ import annotations

import difflib
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from jobhunt import db
from jobhunt.analyze import Schema, json_schema, load_prompt
from jobhunt.llm import LanguageModel, SystemBlock, complete_step
from jobhunt.master import Master
from jobhunt.profile import Profile
from jobhunt.tailor import worked_at
from jobhunt.text import normalize

SIMILARITY = 0.9

Kind = Literal["text", "textarea", "number", "select", "radio", "checkbox", "file"]
Origin = Literal["resume", "rule", "saved", "model", "none"]


@dataclass(frozen=True)
class Field:
    label: str
    kind: Kind
    options: tuple[str, ...] = ()
    required: bool = False
    key: str = ""  # CSS selector of the element (by id, else by name)
    option_keys: tuple[str, ...] = ()  # CSS selector of what to click for each option
    current: str = ""  # what the site already filled in; kept as it is
    max_length: int | None = None  # characters the field takes, when it says


@dataclass(frozen=True)
class Resolution:
    value: str | None
    origin: Origin
    note: str = ""  # why, in Portuguese, for the summary


_YES = ("sim", "yes", "si")
_NO = ("nao", "não", "no")


def choose(options: Sequence[str], wanted: str) -> str | None:
    """The option that means `wanted`: equal after normalizing, then contained, then the
    yes/no synonyms. None when no option fits."""
    target = normalize(wanted)
    by_key = {normalize(option): option for option in options}
    if target in by_key:
        return by_key[target]
    for key, option in by_key.items():
        if target and (target in key.split() or key in target.split()):
            return option
    for group in (_YES, _NO):
        if target in {normalize(word) for word in group}:
            for key, option in by_key.items():
                if key.split()[:1] and key.split()[0] in {normalize(w) for w in group}:
                    return option
    return None


def _fit(field: Field, value: str, origin: Origin, note: str = "") -> Resolution:
    """A value checked against the field: options must contain it, numbers must be numbers."""
    if field.options:
        option = choose(field.options, value)
        if option is None:
            return Resolution(None, "none", f"{value!r} não está entre as opções")
        value = option
    if field.kind == "number" and not re.fullmatch(r"\d+([.,]\d+)?", value):
        return Resolution(None, "none", f"{value!r} não é um número")
    return Resolution(value, origin, note)


# --- 1. master resume ----------------------------------------------------------

# Matched against `normalize(label)`. Names and city must be the whole label ("Nome",
# "Cidade"), links need a word like "perfil" or "url": otherwise "Qual o nome da sua
# escola?" or "Como soube da vaga (LinkedIn)?" would get the candidate's data.
_LINK = r"(perfil|profile|url|link|endereco)"
_PERSONAL = (
    ("email", re.compile(r"\b(e ?mail|email address)\b")),
    ("phone", re.compile(r"\b(telefone|celular|phone|mobile|whatsapp)\b")),
    ("first", re.compile(r"^(primeiro nome|first name|nome|nome completo|full name|name)$")),
    ("last", re.compile(r"^(sobrenome|last name|surname|family name)$")),
    ("city", re.compile(r"^(cidade|city|localizacao|location|cidade atual|current city)$")),
    ("linkedin", re.compile(rf"\blinkedin\b.*\b{_LINK}\b|\b{_LINK}\b.*\blinkedin\b|^linkedin$")),
    ("github", re.compile(rf"\bgithub\b.*\b{_LINK}\b|\b{_LINK}\b.*\bgithub\b|^github$")),
    ("site", re.compile(r"^(portfolio|site|website|site pessoal|personal website)$")),
)


def from_resume(field: Field, master: Master) -> Resolution | None:
    label = normalize(field.label)
    basics = master.resume.basics
    names = basics.name.split()
    for name, pattern in _PERSONAL:
        if not pattern.search(label):
            continue
        if name == "email":
            value = basics.email
        elif name == "phone":
            value = basics.phone
        elif name == "first":
            value = basics.name if label in ("nome completo", "full name", "name") else names[0]
        elif name == "last":
            value = " ".join(names[1:])
        elif name == "city":
            value = basics.location.split("·")[0].strip()
        else:
            urls = [link.url for link in basics.links]
            found = next((url for url in urls if name in normalize(url)), None)
            if name == "site":
                found = next((url for url in urls
                              if "linkedin" not in url and "github" not in url), None)
            link = found
            value = link or ""
        if value:
            return _fit(field, value, "resume", "dado do currículo mestre")
        return Resolution(None, "none", "o currículo mestre não tem esse dado")
    return None


# --- 2. rules ------------------------------------------------------------------

_YEARS = re.compile(r"\b(quantos anos|how many years|anos de experiencia|years of experience|"
                    r"years of work experience|experiencia com)\b")
_WORKED = re.compile(r"\b(ja trabalhou|trabalhou anteriormente|have you (ever )?worked|"
                     r"previously (been )?employed|worked (for|at) (this|our))\b")


def by_rule(
    field: Field, profile: Profile, master: Master, company: str | None
) -> Resolution | None:
    label = normalize(field.label)
    if _YEARS.search(label):
        for skill in profile.skills:
            names = [skill.name, *skill.aliases]
            if any(re.search(rf"\b{re.escape(normalize(n))}\b", label) for n in names):
                years = str(round(skill.years))
                return _fit(field, years, "rule", f"{skill.name}: {skill.years:g} anos no perfil")
        return None
    if _WORKED.search(label) and company:
        found = worked_at(master.resume, company)
        if found:
            # A shared word (a group name) also matches: you decide.
            return Resolution(None, "none", f"confira: o mestre tem {'; '.join(found)}")
        return _fit(field, "Não" if master.language == "pt" else "No", "rule",
                    f"nenhum item do mestre é da {company}")
    return None


# The free-text question that the application text (tailor's `pitch`) answers.
_PITCH = re.compile(
    r"\b(fale (um pouco )?(mais )?sobre (voce|vc)|conte (um pouco )?(mais )?sobre (voce|vc)|"
    r"apresente se|carta de apresentacao|cover letter|tell us (a bit )?about yourself|"
    r"por que (voce )?(quer|gostaria)|why (do )?you want|why are you interested|"
    r"motivacao|resumo profissional|sobre voce)\b"
)


def from_pitch(field: Field, pitch: str | None) -> Resolution | None:
    """"Fale sobre você", "por que você quer trabalhar aqui", "cover letter": the
    application text written for this job, if the field takes its size."""
    if field.kind not in ("textarea", "text") or not _PITCH.search(normalize(field.label)):
        return None
    if not pitch:
        return Resolution(None, "none", "não há texto da candidatura; rode `jobhunt tailor`")
    if field.max_length is not None and len(pitch) > field.max_length:
        return Resolution(None, "none", f"o texto da candidatura tem {len(pitch)} caracteres "
                          f"e o campo aceita {field.max_length}; resuma na janela")
    return Resolution(pitch, "resume", "texto da candidatura desta vaga")


# --- 3. saved answers ------------------------------------------------------------

def from_saved(field: Field, saved: Sequence[tuple[str, str]]) -> Resolution | None:
    """Saved (question, answer) pairs: exact normalized question, then similar enough."""
    label = normalize(field.label)
    if not label:
        return None
    by_key = {normalize(question): answer for question, answer in saved}
    if label in by_key:
        return _fit(field, by_key[label], "saved", "resposta salva")
    close = difflib.get_close_matches(label, list(by_key), n=1, cutoff=SIMILARITY)
    if close:
        return _fit(field, by_key[close[0]], "saved", f"resposta salva para {close[0]!r}")
    return None


def saved_pairs(profile: Profile, stored: Sequence[db.SavedAnswer]) -> list[tuple[str, str]]:
    """The profile's answers and the confirmed ones; unconfirmed model answers are not used."""
    pairs = [(answer.question, answer.answer) for answer in profile.answers]
    pairs += [(a.question, a.answer) for a in stored if a.reviewed]
    return pairs


# --- 4. model ----------------------------------------------------------------------

class ModelAnswer(Schema):
    answer: str
    confident: bool


def ask_model(
    llm: LanguageModel, connection: sqlite3.Connection, profile: Profile, master: Master,
    field: Field, job_title: str,
) -> Resolution:
    from jobhunt.analyze import candidate

    options = "\n".join(f"- {option}" for option in field.options) or "(texto livre)"
    completion = complete_step(
        llm, connection, step="answer", config=profile.models.answer,
        budget_usd=profile.models.daily_budget_usd,
        system=[SystemBlock(load_prompt("answer"))],
        messages=[{"role": "user", "content": (
            f"{candidate(profile, master, compact=True)}\n\nVaga: {job_title}\n\n"
            f"<question>{field.label}</question>\n<options>\n{options}\n</options>"
        )}],
        schema=json_schema(ModelAnswer), max_tokens=2000,
    )
    try:
        reply = ModelAnswer.model_validate(completion.data)
    except ValidationError:
        return Resolution(None, "none", "o modelo respondeu fora do formato")
    if not reply.confident or not reply.answer.strip():
        return Resolution(None, "none", "o modelo não soube responder com o que há no perfil")
    resolution = _fit(field, reply.answer.strip(), "model", "pergunta nova: confirme depois")
    if resolution.value is not None:
        db.save_answer(connection, normalize(field.label), field.label, resolution.value,
                       "model", reviewed=False)
    return resolution


# --- all together --------------------------------------------------------------------

@dataclass(frozen=True)
class Context:
    profile: Profile
    master: Master
    company: str | None
    job_title: str
    saved: Sequence[tuple[str, str]]
    pdf_path: str | None = None
    pitch: str | None = None  # the application text tailor wrote for this job


def resolve_known(field: Field, context: Context) -> Resolution:
    """Steps 1–3, without the model."""
    if field.kind == "file":
        if context.pdf_path:
            return Resolution(context.pdf_path, "resume", "PDF sob medida")
        return Resolution(None, "none", "não há PDF; rode `jobhunt tailor --job N`")
    for step in (lambda: from_resume(field, context.master),
                 lambda: by_rule(field, context.profile, context.master, context.company),
                 lambda: from_pitch(field, context.pitch),
                 lambda: from_saved(field, context.saved)):
        found = step()
        if found is not None:
            return found
    return Resolution(None, "none", "pergunta nova")


def resolve(
    field: Field, context: Context, *, llm: LanguageModel | None = None,
    connection: sqlite3.Connection | None = None,
) -> Resolution:
    known = resolve_known(field, context)
    if known.value is not None or known.note != "pergunta nova" or llm is None:
        return known
    return ask_model(llm, connection, context.profile, context.master, field, context.job_title)
