"""Tailored resume for one job: analysis, selection plan, validation and the cut.

The model never writes the resume. It reads the job and the numbered master
resume and returns (1) an analysis of the job and (2) a plan that points to
items of the master by ID. Code computes the score, checks the plan (IDs,
lengths, and that no rewrite brings a number the original bullet lacks) and
builds the cut with `dataclasses.replace`.

IDs are assigned on every call: `s0.e1.b2` is the third bullet of the second
item of the first section, `s2.k0` the first row of a skills section and `s3`
a whole section.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from jobhunt.llm import LanguageModel, SystemBlock, complete_step
from jobhunt.profile import Profile, Seniority, WorkModel
from jobhunt.text import normalize
from resume_builder.model import Resume, Section, load_resume

HEADLINE_MAX = 120
SUMMARY_MAX = 600
# Characters of all kept bullets together. The one-page resumes written by hand
# for real applications keep 5–8 bullets and stay under ~2,000 characters.
BULLETS_BUDGET = 2000
SKILLS_BUDGET = 600  # characters of the kept skill rows; the same resumes keep about 6
# The free-text field of a Gupy application ("fale sobre você") takes 1,500
# characters, and Gupy does not take a PDF: this text is what the company reads.
PITCH_MAX = 1500
WARNING_PENALTY = 5  # score points lost per warning
PLAN_ATTEMPTS = 3  # the first plan, plus up to two retries that see the errors

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


class TailorError(ValueError):
    pass


# --- Master resumes, one per language ---------------------------------------


def primary_language(tag: str) -> str:
    """`pt-BR` → `pt`; the job's language only needs the primary subtag."""
    return tag.split("-")[0].strip().casefold()


@dataclass(frozen=True)
class Master:
    path: Path
    resume: Resume

    @property
    def language(self) -> str:
        return primary_language(self.resume.meta.lang)


def load_masters(paths: Sequence[Path]) -> dict[str, Master]:
    """Load every master resume, keyed by language; two with one language is an error."""
    masters: dict[str, Master] = {}
    for path in paths:
        master = Master(path, load_resume(path))
        if master.language in masters:
            other = masters[master.language].path
            raise TailorError(
                f"{path} e {other} têm o mesmo idioma ({master.resume.meta.lang}); "
                "use um currículo mestre por idioma (meta.lang)"
            )
        masters[master.language] = master
    return masters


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


def choose_master(masters: dict[str, Master], language: str | None) -> Master:
    if language is None:
        return next(iter(masters.values()))
    language = primary_language(language)
    if language not in masters:
        available = ", ".join(sorted(masters))
        raise TailorError(
            f"a vaga está em '{language}', mas não há currículo mestre nesse idioma "
            f"(há: {available}); crie um com meta.lang: {language} e acrescente-o a "
            "`resume` no perfil, ou force o idioma com --lang"
        )
    return masters[language]


# --- Numbering ---------------------------------------------------------------


def _entry_sections(resume: Resume) -> Iterator[tuple[int, Section]]:
    for s, section in enumerate(resume.sections):
        if section.kind == "entries":
            yield s, section


def item_ids(resume: Resume) -> dict[str, tuple[int, int]]:
    """Every selectable item: `s0.e1` → (section index, entry index)."""
    return {
        f"s{s}.e{e}": (s, e)
        for s, section in _entry_sections(resume)
        for e in range(len(section.entries))
    }


def bullet_texts(resume: Resume) -> dict[str, str]:
    """Every bullet by ID: `s0.e1.b2` → its text."""
    return {
        f"s{s}.e{e}.b{b}": bullet
        for s, section in _entry_sections(resume)
        for e, entry in enumerate(section.entries)
        for b, bullet in enumerate(entry.bullets)
    }


def skill_ids(resume: Resume) -> dict[str, tuple[int, int]]:
    """Every skill row: `s2.k3` → (section index, row index)."""
    return {
        f"s{s}.k{k}": (s, k)
        for s, section in enumerate(resume.sections)
        if section.kind == "skills"
        for k in range(len(section.skills))
    }


def known_ids(resume: Resume) -> set[str]:
    sections = {f"s{s}" for s in range(len(resume.sections))}
    return sections | set(item_ids(resume)) | set(bullet_texts(resume)) | set(skill_ids(resume))


def _skill_text(label: str, value: str) -> str:
    return f"{label}: {value}"


def numbered(resume: Resume, *, lengths: bool = False) -> str:
    """The master resume as text, with the IDs the model uses to point at items.
    With `lengths`, bullets and skill rows end with their size, for the plan's budgets."""
    lines = [f"Nome: {resume.basics.name}", f"Título atual: {resume.basics.headline}"]
    if resume.summary:
        lines += ["", "Resumo atual (referência, não selecionável):", resume.summary]
    for s, section in enumerate(resume.sections):
        lines += ["", f"## s{s} · {section.title} ({section.kind})"]
        if section.kind == "entries":
            for e, entry in enumerate(section.entries):
                head = " · ".join(
                    part for part in (entry.title, entry.org, entry.period, entry.location) if part
                )
                lines.append(f"s{s}.e{e} {head}")
                if entry.text:
                    lines.append(f"  contexto: {entry.text}")
                lines += [
                    f"  s{s}.e{e}.b{b} {bullet}" + (f" [{len(bullet)}]" if lengths else "")
                    for b, bullet in enumerate(entry.bullets)
                ]
        elif section.kind == "skills":
            for k, skill in enumerate(section.skills):
                text = _skill_text(skill.label, skill.value)
                lines.append(f"  s{s}.k{k} {text}" + (f" [{len(text)}]" if lengths else ""))
        elif section.kind == "list":
            lines += [f"  - {item}" for item in section.items]
        else:
            lines.append(f"  {section.text}")
    return "\n".join(lines)


# --- Analysis (§5.3) ---------------------------------------------------------


class _Schema(BaseModel):
    # Also the JSON schema sent to the model: no defaults (every key required)
    # and no length or range constraints, which structured outputs do not accept.
    model_config = ConfigDict(extra="forbid", frozen=True)


class Salary(_Schema):
    min: float | None
    max: float | None
    currency: str | None
    period: Literal["hour", "month", "year"] | None


class Requirement(_Schema):
    text: str
    required: bool
    match: Literal["yes", "partial", "no"]
    evidence: str | None


class Analysis(_Schema):
    company: str | None
    role: str
    seniority: Seniority | None
    work_model: WorkModel | None
    contract: str | None
    salary: Salary | None
    benefits: list[str]
    requirements: list[Requirement]
    warnings: list[str]
    summary: str


_MATCH_VALUE = {"yes": 1.0, "partial": 0.5, "no": 0.0}


def score(analysis: Analysis, *, warning_penalty: float = WARNING_PENALTY) -> int:
    """0–100: required requirements weigh 3, desirable ones 1; each warning subtracts."""
    weights = [(3 if r.required else 1, _MATCH_VALUE[r.match]) for r in analysis.requirements]
    total = sum(weight for weight, _ in weights)
    if total == 0:
        return 0
    earned = sum(weight * value for weight, value in weights)
    value = round(100 * earned / total - warning_penalty * len(analysis.warnings))
    return max(0, min(100, value))


def drop_unknown_evidence(analysis: Analysis, resume: Resume) -> Analysis:
    """An evidence ID that does not exist is noise: keep the requirement, drop the pointer."""
    ids = known_ids(resume)
    requirements = [
        r if r.evidence is None or r.evidence in ids else r.model_copy(update={"evidence": None})
        for r in analysis.requirements
    ]
    return analysis.model_copy(update={"requirements": requirements})


# --- Selection plan (§5.6) ---------------------------------------------------


class KeepItem(_Schema):
    item: str  # `s0.e1`
    bullets: list[int]  # bullet indexes, in the order they should appear


class Rewrite(_Schema):
    bullet: str  # `s0.e1.b2`
    text: str


class Plan(_Schema):
    headline: str
    summary: str
    keep: list[KeepItem]
    rewrite: list[Rewrite]
    skills: list[str]  # skill row IDs (`s2.k0`), in the order they should appear
    pitch: str  # plain-text application message for free-text fields (Gupy)


def numbers(text: str) -> set[str]:
    """Numbers in `text`, with `5,3` and `5.3` taken as the same number."""
    return {match.replace(",", ".") for match in _NUMBER.findall(text)}


def rewrite_limit(original: str) -> int:
    return int(len(original) * 1.25) + 20


def validate_plan(resume: Resume, plan: Plan, *, job_names: str = "") -> list[str]:
    """Every problem with the plan, in Portuguese; an empty list means it is valid.
    `job_names` (company and role of the job) may lend numbers to the pitch, so that
    a name like "C6 Bank" is not taken for an invented number."""
    errors: list[str] = []
    items = item_ids(resume)
    bullets = bullet_texts(resume)

    kept_bullets: set[str] = set()
    seen_items: set[str] = set()
    for i, keep in enumerate(plan.keep):
        where = f"keep[{i}]"
        if keep.item not in items:
            errors.append(f"{where}: o item {keep.item!r} não existe")
            continue
        if keep.item in seen_items:
            errors.append(f"{where}: o item {keep.item} aparece mais de uma vez")
        seen_items.add(keep.item)
        s, e = items[keep.item]
        count = len(resume.sections[s].entries[e].bullets)
        if len(set(keep.bullets)) != len(keep.bullets):
            errors.append(f"{where}: bullets repetidos em {keep.item}")
        for index in keep.bullets:
            if not 0 <= index < count:
                errors.append(f"{where}: {keep.item} não tem o bullet {index} (tem {count})")
            else:
                kept_bullets.add(f"{keep.item}.b{index}")

    final = {rewrite.bullet: rewrite.text.strip() for rewrite in plan.rewrite}
    size = sum(len(final.get(bullet, bullets[bullet])) for bullet in kept_bullets)
    if size > BULLETS_BUDGET:
        errors.append(
            f"keep: os bullets mantidos somam {size} caracteres e o limite é {BULLETS_BUDGET}, "
            "para caber em uma página; tire bullets ou encurte reescritas"
        )

    rewritten: set[str] = set()
    for i, rewrite in enumerate(plan.rewrite):
        where = f"rewrite[{i}] ({rewrite.bullet})"
        if rewrite.bullet not in bullets:
            errors.append(f"{where}: o bullet não existe")
            continue
        if rewrite.bullet not in kept_bullets:
            errors.append(f"{where}: só bullets mantidos em `keep` podem ser reescritos")
        if rewrite.bullet in rewritten:
            errors.append(f"{where}: o bullet foi reescrito mais de uma vez")
        rewritten.add(rewrite.bullet)
        original = bullets[rewrite.bullet]
        text = rewrite.text.strip()
        if not text:
            errors.append(f"{where}: texto vazio")
        if len(text) > rewrite_limit(original):
            errors.append(
                f"{where}: {len(text)} caracteres; o limite é {rewrite_limit(original)}"
            )
        invented = sorted(numbers(text) - numbers(original))
        if invented:
            errors.append(f"{where}: números que não estão no bullet original: {invented}")

    rows = skill_ids(resume)
    unknown = [row for row in plan.skills if row not in rows]
    if unknown:
        errors.append(f"skills: linhas de competências que não existem: {unknown}")
    if len(set(plan.skills)) != len(plan.skills):
        errors.append("skills: linhas repetidas")
    size = 0
    for row in set(plan.skills) & set(rows):
        s, k = rows[row]
        skill = resume.sections[s].skills[k]
        size += len(_skill_text(skill.label, skill.value))
    if size > SKILLS_BUDGET:
        errors.append(
            f"skills: as linhas mantidas somam {size} caracteres e o limite é {SKILLS_BUDGET}, "
            "para caber em uma página; tire linhas"
        )

    master_numbers = numbers(" ".join(_strings(resume_to_data(resume))))
    for field, value, limit in (
        ("headline", plan.headline, HEADLINE_MAX),
        ("summary", plan.summary, SUMMARY_MAX),
    ):
        if not value.strip():
            errors.append(f"{field}: texto vazio")
        if len(value) > limit:
            errors.append(f"{field}: {len(value)} caracteres; o limite é {limit}")
        invented = sorted(numbers(value) - master_numbers)
        if invented:
            errors.append(f"{field}: números que não estão no currículo mestre: {invented}")

    pitch = plan.pitch.strip()
    if not pitch:
        errors.append("pitch: texto vazio")
    if len(pitch) > PITCH_MAX:
        errors.append(
            f"pitch: {len(pitch)} caracteres; o limite é {PITCH_MAX} "
            f"(corte pelo menos {len(pitch) - PITCH_MAX}; mire em 1.000 a 1.300)"
        )
    if "**" in pitch or "](" in pitch:
        errors.append("pitch: use texto simples, sem markdown (o campo da Gupy não formata)")
    invented = sorted(numbers(pitch) - master_numbers - numbers(job_names))
    if invented:
        errors.append(f"pitch: números que não estão no currículo mestre: {invented}")
    return errors


def worked_at(resume: Resume, company: str | None) -> list[str]:
    """Items of the master whose organization names the job's company, for "já trabalhou
    nesta empresa?". Compared word by word after `normalize`, so "Compass UOL" matches
    "Compass.UOL"; the caller shows the items, since a group name ("UOL") also matches."""
    wanted = normalize(company or "").split()
    if not wanted:
        return []
    found = []
    for section in resume.sections:
        for entry in section.entries:
            org = normalize(entry.org).split()
            if any(org[i:i + len(wanted)] == wanted for i in range(len(org))):
                found.append(" · ".join(part for part in (entry.title, entry.org) if part))
    return found


def apply_plan(resume: Resume, plan: Plan) -> Resume:
    """The cut described by a valid plan. Items outside `keep` and skill rows outside
    `skills` leave; so does a section left empty. Lists and text sections stay whole."""
    rewrites = {rewrite.bullet: rewrite.text.strip() for rewrite in plan.rewrite}
    keep = {keep.item: keep.bullets for keep in plan.keep}
    rows = skill_ids(resume)

    sections = []
    for s, section in enumerate(resume.sections):
        if section.kind == "skills":
            skills = tuple(
                section.skills[rows[row][1]] for row in plan.skills if rows[row][0] == s
            )
            if skills:
                sections.append(replace(section, skills=skills))
            continue
        if section.kind != "entries":
            sections.append(section)
            continue
        entries = tuple(
            replace(
                entry,
                bullets=tuple(
                    rewrites.get(f"s{s}.e{e}.b{b}", entry.bullets[b]) for b in keep[f"s{s}.e{e}"]
                ),
            )
            for e, entry in enumerate(section.entries)
            if f"s{s}.e{e}" in keep
        )
        if entries:
            sections.append(replace(section, entries=entries))

    headline = plan.headline.strip()
    return replace(
        resume,
        basics=replace(resume.basics, headline=headline),
        meta=replace(resume.meta, subject=headline),
        summary=plan.summary.strip(),
        sections=tuple(sections),
    )


# --- Model calls -------------------------------------------------------------


def _prompt(name: str) -> str:
    return files("jobhunt").joinpath("prompts", f"{name}.md").read_text(encoding="utf-8")


def _schema(model: type[BaseModel]) -> dict[str, Any]:
    return model.model_json_schema()


def _job_block(text: str) -> str:
    return f"<job>\n{text.strip()}\n</job>"


def analyze_job(
    llm: LanguageModel,
    connection: sqlite3.Connection,
    profile: Profile,
    master: Master,
    job_text: str,
) -> Analysis:
    skills = "\n".join(
        f"- {skill.name}: {skill.years:g} anos"
        + (f" (também: {', '.join(skill.aliases)})" if skill.aliases else "")
        for skill in profile.skills
    )
    candidate = f"Competências com anos de experiência:\n{skills or '- (nenhuma)'}"
    completion = complete_step(
        llm,
        connection,
        step="analyze",
        config=profile.models.analyze,
        budget_usd=profile.models.daily_budget_usd,
        system=[SystemBlock(_prompt("analyze"))],
        messages=[{
            "role": "user",
            "content": f"{candidate}\n\n<resume>\n{numbered(master.resume)}\n</resume>\n\n"
            f"{_job_block(job_text)}",
        }],
        schema=_schema(Analysis),
    )
    try:
        analysis = Analysis.model_validate(completion.data)
    except ValidationError as error:
        raise TailorError(f"a análise do modelo não segue o schema: {error}") from None
    return drop_unknown_evidence(analysis, master.resume)


def plan_resume(
    llm: LanguageModel,
    connection: sqlite3.Connection,
    profile: Profile,
    master: Master,
    job_text: str,
    analysis: Analysis,
    *,
    on_retry: Callable[[list[str]], None] | None = None,
) -> Plan:
    """The model's plan, checked by `validate_plan`. An invalid plan goes back to the
    model with its errors, up to PLAN_ATTEMPTS plans in all; `on_retry` gets the errors."""
    # Instructions and master first and unchanged between jobs, so the prefix is
    # cached and the next job of the session rereads it at 10% of the price.
    system = [
        SystemBlock(_prompt("tailor")),
        SystemBlock(f"<resume lang=\"{master.resume.meta.lang}\">\n"
                    f"{numbered(master.resume, lengths=True)}\n</resume>", cache=True),
    ]
    requirements = json.dumps(
        [r.model_dump() for r in analysis.requirements], ensure_ascii=False, indent=1
    )
    messages: list[dict[str, Any]] = [{
        "role": "user",
        "content": f"{_job_block(job_text)}\n\n<requirements>\n{requirements}\n</requirements>\n\n"
        f"Escreva headline, summary e reescritas em {master.resume.meta.lang}.",
    }]

    job_names = f"{analysis.company or ''} {analysis.role}"
    errors: list[str] = []
    for _ in range(PLAN_ATTEMPTS):
        completion = complete_step(
            llm,
            connection,
            step="tailor",
            config=profile.models.tailor,
            budget_usd=profile.models.daily_budget_usd,
            system=system,
            messages=messages,
            schema=_schema(Plan),
        )
        try:
            plan = Plan.model_validate(completion.data)
            errors = validate_plan(master.resume, plan, job_names=job_names)
        except ValidationError as error:
            errors = [f"o plano não segue o schema: {error}"]
        if not errors:
            return plan
        if on_retry is not None:
            on_retry(errors)
        messages = [
            *messages,
            {"role": "assistant", "content": json.dumps(completion.data, ensure_ascii=False)},
            {"role": "user", "content": "O plano tem estes erros. Devolva o plano inteiro "
             "corrigido, sem inventar fatos nem números:\n" + "\n".join(f"- {e}" for e in errors)},
        ]
    raise TailorError("o plano do modelo continuou inválido:\n" + "\n".join(
        f"  {error}" for error in errors
    ))


# --- Output ------------------------------------------------------------------


def resume_to_data(resume: Resume) -> dict[str, Any]:
    """The resume as resume-builder YAML data, the inverse of `parse_resume`."""
    meta = _compact({
        "title": resume.meta.title,
        "author": resume.meta.author,
        "subject": resume.meta.subject,
        "keywords": list(resume.meta.keywords),
        "lang": resume.meta.lang,
    })
    basics = _compact({
        "name": resume.basics.name,
        "headline": resume.basics.headline,
        "location": resume.basics.location,
        "email": resume.basics.email,
        "phone": resume.basics.phone,
        "links": [{"label": link.label, "url": link.url} for link in resume.basics.links],
    })
    data: dict[str, Any] = {"meta": meta, "basics": basics}
    if resume.summary:
        data["summary"] = resume.summary
    data["sections"] = [_section_data(section) for section in resume.sections]
    if not resume.credit:
        data["credit"] = False
    return data


def _section_data(section: Section) -> dict[str, Any]:
    data: dict[str, Any] = {"title": section.title, "kind": section.kind}
    if section.column != "main":
        data["column"] = section.column
    if section.kind == "entries":
        data["items"] = [
            _compact({
                "title": entry.title,
                "org": entry.org,
                "period": entry.period,
                "location": entry.location,
                "text": entry.text,
                "bullets": list(entry.bullets),
            })
            for entry in section.entries
        ]
    elif section.kind == "skills":
        data["items"] = [{"label": skill.label, "value": skill.value} for skill in section.skills]
    elif section.kind == "list":
        data["items"] = list(section.items)
    else:
        data["text"] = section.text
    return data


def _compact(data: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in data.items() if value not in ("", [], ())}


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def dump_resume(resume: Resume, *, header: str = "") -> str:
    body = yaml.safe_dump(
        resume_to_data(resume), allow_unicode=True, sort_keys=False, width=100
    )
    comment = "".join(f"# {line}\n" if line else "#\n" for line in header.splitlines())
    return comment + body


def output_name(analysis: Analysis, *, max_length: int = 60) -> str:
    """A file name from company and role: `acme-engenheiro-de-software`."""
    slug = normalize(f"{analysis.company or ''} {analysis.role}").replace(" ", "-")
    return slug[:max_length].rstrip("-") or "vaga"


def free_stem(folder: Path, name: str) -> Path:
    """`folder/name`, or `name-2`, `name-3`… when a YAML with that name already exists."""
    candidate, number = folder / name, 2
    while candidate.with_suffix(".yaml").exists():
        candidate, number = folder / f"{name}-{number}", number + 1
    return candidate
