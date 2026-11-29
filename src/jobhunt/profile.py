"""Load and validate the profile: search terms, filters, skills and saved answers.

The career content itself (experience, bullets, education) lives in the master
resume, a regular resume-builder YAML that the profile points to.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

Site = Literal["linkedin", "indeed", "glassdoor", "gupy"]
Seniority = Literal["intern", "junior", "mid", "senior", "staff", "lead"]
WorkModel = Literal["remote", "hybrid", "onsite"]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Effort = Literal["low", "medium", "high", "xhigh", "max"]


class ProfileError(ValueError):
    pass


class _Strict(BaseModel):
    # Unknown keys are errors, so a typo never disappears silently.
    model_config = ConfigDict(extra="forbid", frozen=True, coerce_numbers_to_str=True)


class Search(_Strict):
    terms: tuple[Text, ...] = Field(min_length=1)
    location: str = ""  # LinkedIn only; a region such as "Latin America" works there
    countries: tuple[Text, ...] = ("brazil",)  # Indeed and Glassdoor search one country each
    sites: tuple[Site, ...] = ("linkedin", "indeed", "glassdoor", "gupy")
    remote_only: bool = False
    hours_old: int = Field(72, ge=1)
    results_per_term: int = Field(30, ge=1, le=200)
    # Terms for one site instead of `terms`: Gupy matches the job title, so it needs
    # short terms ("desenvolvedor java") where LinkedIn does well with long ones.
    site_terms: dict[Site, Annotated[tuple[Text, ...], Field(min_length=1)]] = Field(
        default_factory=dict
    )

    def terms_for(self, site: str) -> tuple[str, ...]:
        return self.site_terms.get(site, self.terms)  # type: ignore[call-overload]


class Filters(_Strict):
    seniority: tuple[Seniority, ...] = ()
    work_model: tuple[WorkModel, ...] = ()
    min_salary: float | None = Field(None, gt=0)
    pj_factor: float = Field(1.4, gt=0)
    exclude_companies: tuple[Text, ...] = ()
    exclude_terms: tuple[Text, ...] = ()
    # Places where a job without remote work is still acceptable (hybrid or on-site).
    # A job that does not mention remote work and is elsewhere is discarded; empty
    # list: no rule.
    locations: tuple[Text, ...] = ()


class Skill(_Strict):
    name: Text
    years: float = Field(ge=0)
    aliases: tuple[Text, ...] = ()


class Answer(_Strict):
    question: Text
    answer: Text


class StepModel(_Strict):
    model: Text
    effort: Effort | None = None  # None leaves the model's own default


class Models(_Strict):
    analyze: StepModel = StepModel(model="claude-haiku-5-5", effort="low")
    tailor: StepModel = StepModel(model="claude-sonnet-5-5", effort="medium")
    answer: StepModel = StepModel(model="claude-haiku-5-5", effort="low")
    daily_budget_usd: float | None = Field(1.0, gt=0)  # None: no limit


class Scoring(_Strict):
    warning_penalty: float = Field(5, ge=0)  # points lost per warning of the analysis
    core_missing_cap: int = Field(50, ge=0, le=100)  # top score when a core requirement lacks
    # Below this score, or with a core requirement missing, `tailor` stops before
    # writing the resume and `apply` asks for --force.
    min_apply_score: int = Field(60, ge=0, le=100)


class Profile(_Strict):
    # One master resume per language; the language comes from each file's `meta.lang`.
    # A single path is accepted as a one-item list.
    resume: tuple[Path, ...] = Field(min_length=1)
    search: Search
    filters: Filters = Field(default_factory=Filters)
    skills: tuple[Skill, ...] = ()
    answers: tuple[Answer, ...] = ()
    models: Models = Field(default_factory=Models)
    scoring: Scoring = Field(default_factory=Scoring)

    @field_validator("resume", mode="before")
    @classmethod
    def _one_or_many(cls, value: Any) -> Any:
        return [value] if isinstance(value, (str, Path)) else value


def load_profile(path: str | Path) -> Profile:
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ProfileError(f"{path}: não foi possível ler o arquivo ({error.strerror})") from error
    except UnicodeDecodeError as error:
        raise ProfileError(f"{path}: o arquivo precisa estar em UTF-8") from error
    except yaml.YAMLError as error:
        raise ProfileError(f"{path}: YAML inválido: {error}") from error
    return parse_profile(data, base=path.parent, source=str(path))


def parse_profile(data: Any, *, base: Path = Path("."), source: str = "perfil") -> Profile:
    """Validate `data`; a relative `resume` path is resolved against `base`."""
    try:
        profile = Profile.model_validate(data)
    except ValidationError as error:
        details = "\n".join(f"  {_describe(item)}" for item in error.errors())
        raise ProfileError(f"{source}:\n{details}") from None
    return profile.model_copy(update={"resume": tuple(base / path for path in profile.resume)})


_MESSAGES = {
    "missing": "campo obrigatório",
    "extra_forbidden": "campo desconhecido",
    "model_type": "esperado um objeto (chave: valor)",
    "dict_type": "esperado um objeto (chave: valor)",
    "list_type": "esperada uma lista",
    "tuple_type": "esperada uma lista",
    "too_short": "a lista não pode ficar vazia",
    "string_type": "esperado um texto",
    "string_too_short": "texto vazio",
    "bool_type": "use true ou false",
    "bool_parsing": "use true ou false",
    "int_type": "esperado um número inteiro",
    "int_parsing": "esperado um número inteiro",
    "int_from_float": "esperado um número inteiro",
    "float_type": "esperado um número",
    "float_parsing": "esperado um número",
    "path_type": "esperado um caminho de arquivo",
}

_BOUNDS = {
    "greater_than": ("gt", "maior que"),
    "greater_than_equal": ("ge", "pelo menos"),
    "less_than_equal": ("le", "no máximo"),
}


def _describe(error: Any) -> str:
    kind = error["type"]
    context = error.get("ctx", {})
    if kind == "literal_error":
        message = "use " + context["expected"].replace(" or ", " ou ")
    elif kind in _BOUNDS:
        key, words = _BOUNDS[kind]
        message = f"deve ser {words} {context[key]}"
    else:
        message = _MESSAGES.get(kind, error["msg"])
    return f"{_location(error['loc'])}: {message}"


def _location(parts: tuple[str | int, ...]) -> str:
    path = ""
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            path += f".{part}" if path else part
    return path or "raiz"
