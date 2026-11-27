"""Master resumes, one per language, and the IDs the model uses to point at their items.

IDs are assigned on every call: `s0.e1.b2` is the third bullet of the second
item of the first section, `s2.k0` the first row of a skills section and `s3`
a whole section.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from resume_builder.model import Resume, Section, load_resume


class MasterError(ValueError):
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
            raise MasterError(
                f"{path} e {other} têm o mesmo idioma ({master.resume.meta.lang}); "
                "use um currículo mestre por idioma (meta.lang)"
            )
        masters[master.language] = master
    return masters


def choose_master(masters: dict[str, Master], language: str | None) -> Master:
    if language is None:
        return next(iter(masters.values()))
    language = primary_language(language)
    if language not in masters:
        available = ", ".join(sorted(masters))
        raise MasterError(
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


def skill_text(label: str, value: str) -> str:
    return f"{label}: {value}"


def numbered(resume: Resume, *, lengths: bool = False, bullet_chars: int | None = None) -> str:
    """The master resume as text, with the IDs the model uses to point at items.
    With `lengths`, bullets and skill rows end with their size, for the plan's budgets.
    With `bullet_chars`, bullets are cut to that size: same IDs, fewer tokens."""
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
                    f"  s{s}.e{e}.b{b} {_cut(bullet, bullet_chars)}"
                    + (f" [{len(bullet)}]" if lengths else "")
                    for b, bullet in enumerate(entry.bullets)
                ]
        elif section.kind == "skills":
            for k, skill in enumerate(section.skills):
                text = skill_text(skill.label, skill.value)
                lines.append(f"  s{s}.k{k} {text}" + (f" [{len(text)}]" if lengths else ""))
        elif section.kind == "list":
            lines += [f"  - {item}" for item in section.items]
        else:
            lines.append(f"  {section.text}")
    return "\n".join(lines)


def _cut(text: str, limit: int | None) -> str:
    if limit is None or len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "…"
