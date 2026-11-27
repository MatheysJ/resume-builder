"""Tailored resume for one job: selection plan, validation and the cut.

The model never writes the resume. It reads the job, its analysis (analyze.py)
and the numbered master (master.py) and returns a plan that points to items of
the master by ID. Code checks the plan (IDs, lengths, and that no rewrite
brings a number the original bullet lacks) and builds the cut with
`dataclasses.replace`.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from jobhunt.analyze import Analysis, Schema, job_block, json_schema, load_prompt
from jobhunt.llm import LanguageModel, SystemBlock, complete_step
from jobhunt.master import Master, bullet_texts, item_ids, numbered, skill_ids, skill_text
from jobhunt.profile import Profile
from jobhunt.text import normalize
from resume_builder.model import Resume, Section

HEADLINE_MAX = 120
SUMMARY_MAX = 600
# Characters of all kept bullets together. The one-page resumes written by hand
# for real applications keep 5–8 bullets and stay under ~2,000 characters.
BULLETS_BUDGET = 2000
SKILLS_BUDGET = 600  # characters of the kept skill rows; the same resumes keep about 6
# The free-text field of a Gupy application ("fale sobre você") takes 1,500
# characters, and Gupy does not take a PDF: this text is what the company reads.
PITCH_MAX = 1500
PLAN_ATTEMPTS = 3  # the first plan, plus up to two retries that see the errors

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


class TailorError(ValueError):
    pass


# --- Selection plan (§5.6) ---------------------------------------------------


class KeepItem(Schema):
    item: str  # `s0.e1`
    bullets: list[int]  # bullet indexes, in the order they should appear


class Rewrite(Schema):
    bullet: str  # `s0.e1.b2`
    text: str


class Plan(Schema):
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
        size += len(skill_text(skill.label, skill.value))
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
        SystemBlock(load_prompt("tailor")),
        SystemBlock(f"<resume lang=\"{master.resume.meta.lang}\">\n"
                    f"{numbered(master.resume, lengths=True)}\n</resume>", cache=True),
    ]
    requirements = json.dumps(
        [r.model_dump() for r in analysis.requirements], ensure_ascii=False, indent=1
    )
    messages: list[dict[str, Any]] = [{
        "role": "user",
        "content": f"{job_block(job_text)}\n\n<requirements>\n{requirements}\n</requirements>\n\n"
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
            schema=json_schema(Plan),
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
