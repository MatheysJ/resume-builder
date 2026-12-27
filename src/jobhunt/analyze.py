"""Job analysis (§5.3): what the posting asks for, how the master meets it, and the score.

The model extracts and judges; code computes the score, so it is stable and
explainable. The batch triage sends a compact profile (bullets cut short, same
IDs) and the Batch API; `jobhunt tailor` sends the whole master.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from importlib.resources import files
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from jobhunt.db import Posting
from jobhunt.llm import Completion, LanguageModel, LLMError, Request, SystemBlock, complete_step
from jobhunt.master import Master, known_ids, numbered
from jobhunt.profile import Profile, Seniority, WorkModel
from resume_builder.model import Resume

WARNING_PENALTY = 5  # score points lost per warning
# Highest score when a core requirement (what defines the job: its main language,
# framework or platform) is missing. Without it, a job split into many small
# requirements could score high while asking for a stack the candidate lacks.
CORE_MISSING_CAP = 50
# Bullets cut to this size in the batch triage: the model still sees what each item
# is about and points to it by ID, with about half the tokens of the whole master.
COMPACT_BULLET_CHARS = 140


class AnalysisError(ValueError):
    pass


class Schema(BaseModel):
    # Also the JSON schema sent to the model: no defaults (every key required)
    # and no length or range constraints, which structured outputs do not accept.
    model_config = ConfigDict(extra="forbid", frozen=True)


class Salary(Schema):
    min: float | None
    max: float | None
    currency: str | None
    period: Literal["hour", "month", "year"] | None


class Requirement(Schema):
    text: str
    required: bool
    core: bool  # defines the job; analyses made before this field read it as False
    match: Literal["yes", "partial", "no"]
    evidence: str | None


class Analysis(Schema):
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


def score(
    analysis: Analysis,
    *,
    warning_penalty: float = WARNING_PENALTY,
    core_missing_cap: int = CORE_MISSING_CAP,
) -> int:
    """0–100: required requirements weigh 3, desirable ones 1; each warning subtracts;
    a missing core requirement caps the result at `core_missing_cap`."""
    weights = [(3 if r.required else 1, _MATCH_VALUE[r.match]) for r in analysis.requirements]
    total = sum(weight for weight, _ in weights)
    if total == 0:
        return 0
    earned = sum(weight * value for weight, value in weights)
    value = round(100 * earned / total - warning_penalty * len(analysis.warnings))
    if any(r.core and r.match == "no" for r in analysis.requirements):
        value = min(value, core_missing_cap)
    return max(0, min(100, value))


def drop_unknown_evidence(analysis: Analysis, resume: Resume) -> Analysis:
    """An evidence ID that does not exist is noise: keep the requirement, drop the pointer."""
    ids = known_ids(resume)
    requirements = [
        r if r.evidence is None or r.evidence in ids else r.model_copy(update={"evidence": None})
        for r in analysis.requirements
    ]
    return analysis.model_copy(update={"requirements": requirements})


def load_prompt(name: str) -> str:
    return files("jobhunt").joinpath("prompts", f"{name}.md").read_text(encoding="utf-8")


def json_schema(model: type[BaseModel]) -> dict[str, Any]:
    return model.model_json_schema()


def job_block(text: str) -> str:
    return f"<job>\n{text.strip()}\n</job>"


def job_text(posting: Posting) -> str:
    """What the model reads about a stored job: title, company, place, link and text."""
    header = " · ".join(part for part in (posting.company, posting.location) if part)
    return f"{posting.title}\n{header}\n{posting.url}\n\n{posting.description}".strip()


def candidate(profile: Profile, master: Master, *, compact: bool = False) -> str:
    """The candidate as the analysis sees it: skills with years and the numbered master."""
    skills = "\n".join(
        f"- {skill.name}: {skill.years:g} anos"
        + (f" (também: {', '.join(skill.aliases)})" if skill.aliases else "")
        for skill in profile.skills
    )
    resume = numbered(master.resume, bullet_chars=COMPACT_BULLET_CHARS if compact else None)
    return (
        f"Competências com anos de experiência:\n{skills or '- (nenhuma)'}\n\n"
        f"<resume>\n{resume}\n</resume>"
    )


def analysis_key(profile: Profile, master: Master, text: str) -> str:
    """Hash of everything the analysis depends on (§6.3): job text, prompt, model and the
    compact candidate. A stored analysis with another key is stale and is redone."""
    config = profile.models.analyze
    parts = [load_prompt("analyze"), config.model, config.effort or "",
             candidate(profile, master, compact=True), text]
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:32]


def _messages(profile: Profile, master: Master, text: str, compact: bool) -> list[dict[str, Any]]:
    return [{
        "role": "user",
        "content": f"{candidate(profile, master, compact=compact)}\n\n{job_block(text)}",
    }]


def parse_analysis(data: Any, master: Master) -> Analysis:
    try:
        analysis = Analysis.model_validate(data)
    except ValidationError as error:
        raise AnalysisError(f"a análise do modelo não segue o schema: {error}") from None
    return drop_unknown_evidence(analysis, master.resume)


def analyze_job(
    llm: LanguageModel,
    connection: sqlite3.Connection,
    profile: Profile,
    master: Master,
    job_text: str,
    *,
    compact: bool = False,
) -> Analysis:
    completion = complete_step(
        llm,
        connection,
        step="analyze",
        config=profile.models.analyze,
        budget_usd=profile.models.daily_budget_usd,
        system=[SystemBlock(load_prompt("analyze"))],
        messages=_messages(profile, master, job_text, compact),
        schema=json_schema(Analysis),
    )
    return parse_analysis(completion.data, master)


def batch_request(custom_id: str, profile: Profile, master: Master, text: str) -> Request:
    """One analysis for the Batch API, with the compact candidate."""
    config = profile.models.analyze
    return Request(
        custom_id=custom_id,
        model=config.model,
        effort=config.effort,
        system=[SystemBlock(load_prompt("analyze"))],
        messages=_messages(profile, master, text, True),
        schema=json_schema(Analysis),
    )


def batch_outcome(result: Completion | LLMError, master: Master) -> Analysis | str:
    """A batch result as an Analysis, or the reason it failed (in Portuguese)."""
    if isinstance(result, LLMError):
        return str(result)
    try:
        return parse_analysis(result.data, master)
    except AnalysisError as error:
        return str(error)


def to_json(analysis: Analysis) -> str:
    return json.dumps(analysis.model_dump(), ensure_ascii=False)


def from_json(text: str) -> Analysis:
    """A stored analysis; one made before `core` existed reads every requirement as not core."""
    data = json.loads(text)
    for requirement in data.get("requirements", []):
        requirement.setdefault("core", False)
    return Analysis.model_validate(data)
