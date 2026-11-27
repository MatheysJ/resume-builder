from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from contextlib import closing
from datetime import date
from importlib.resources import files
from pathlib import Path

from jobhunt import db, llm
from jobhunt.filters import Duplicate, discard_reason
from jobhunt.profile import Profile, ProfileError, load_profile
from jobhunt.tailor import (
    TailorError,
    analyze_job,
    apply_plan,
    choose_master,
    dump_resume,
    free_stem,
    load_masters,
    output_name,
    plan_resume,
    score,
    worked_at,
)
from jobhunt.text import detect_language
from resume_builder.model import Resume, ResumeError
from resume_builder.theming import ThemeError, load_theme

EXIT_OK = 0
EXIT_INVALID_INPUT = 1
EXIT_MODEL = 2
EXIT_DOES_NOT_FIT = 3
EXIT_SOURCE = 4

PROFILE_FILE = "profile.yaml"
DATABASE_FILE = "jobhunt.db"
OUTPUT_DIR = "out"
SITES = ("gupy", "linkedin", "indeed", "glassdoor", "outro")
# Sites whose application takes no resume file: only the text and the questions.
NO_PDF_SITES = frozenset({"gupy"})
_GUPY = re.compile(r"\bgupy\b", re.IGNORECASE)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jobhunt",
        description="Busca vagas e prepara candidaturas a partir do seu currículo mestre.",
    )
    parser.add_argument(
        "-d", "--data", type=Path, default=Path("data"),
        help="pasta do perfil e do banco, fora do Git (padrão: data)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="cria o perfil de exemplo e o banco")
    commands.add_parser("check", help="valida o perfil e o currículo mestre")

    search = commands.add_parser(
        "search", help="busca vagas no LinkedIn, Indeed e Glassdoor e guarda as novas no banco"
    )
    search.add_argument(
        "--sites", nargs="+", choices=("linkedin", "indeed", "glassdoor"),
        help="só estes sites (padrão: search.sites do perfil)",
    )
    search.add_argument("--terms", nargs="+", help="só estes termos (padrão: search.terms)")
    search.add_argument(
        "--limit", type=int, help="vagas por termo e site (padrão: search.results_per_term)"
    )

    filter_ = commands.add_parser(
        "filter", help="aplica as regras do perfil às vagas novas, sem gastar tokens"
    )
    filter_.add_argument(
        "--show", type=int, default=20, help="quantas vagas aprovadas listar (padrão: 20)"
    )

    tailor = commands.add_parser(
        "tailor",
        help="analisa uma vaga e gera o currículo sob medida (YAML e PDF) e o texto da candidatura",
    )
    source = tailor.add_mutually_exclusive_group(required=True)
    source.add_argument("--text", type=Path, help="arquivo com o texto da vaga, colado do site")
    source.add_argument(
        "--job", type=int, help="número de uma vaga do banco (o #N de `jobhunt filter`)"
    )
    tailor.add_argument("--lang", help="idioma da vaga (pt, en…); sem valor, vem do texto")
    tailor.add_argument("--name", help="nome dos arquivos de saída (padrão: empresa e cargo)")
    tailor.add_argument("-t", "--theme", default="classic", help="tema do PDF (padrão: classic)")
    tailor.add_argument("--pages", type=int, default=1, help="máximo de páginas (padrão: 1)")
    tailor.add_argument(
        "--site", choices=SITES,
        help="onde é a candidatura; na Gupy não há PDF, só o texto (padrão: gupy se o texto "
        "da vaga citar a Gupy; senão, gera o PDF)",
    )
    return parser


def _count(number: int, singular: str, plural: str) -> str:
    return f"{number} {singular if number == 1 else plural}"


def _init(data: Path) -> int:
    data.mkdir(parents=True, exist_ok=True)
    profile = data / PROFILE_FILE
    if profile.exists():
        print(f"{profile} já existe e não foi alterado")
    else:
        template = files("jobhunt").joinpath("templates", PROFILE_FILE)
        profile.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"criado: {profile}")

    with closing(db.connect(data / DATABASE_FILE)):
        print(f"banco: {data / DATABASE_FILE}")
    print(f"próximo passo: edite {profile}, aponte `resume` para o seu currículo mestre "
          "e rode `jobhunt check`")
    return EXIT_OK


def _profile(data: Path) -> Profile:
    path = data / PROFILE_FILE
    if not path.exists():
        raise ProfileError(f"{path} não existe; rode `jobhunt init` primeiro")
    return load_profile(path)


def _check(data: Path) -> int:
    profile = _profile(data)
    masters = load_masters(profile.resume)

    search = profile.search
    print(
        f"perfil ok · {_count(len(search.terms), 'termo', 'termos')} de busca"
        f" · sites: {', '.join(search.sites)}"
        f" · {_count(len(profile.skills), 'competência', 'competências')}"
        f" · {_count(len(profile.answers), 'resposta salva', 'respostas salvas')}"
    )
    for master in masters.values():
        resume = master.resume
        entries = [entry for section in resume.sections for entry in section.entries]
        bullets = sum(len(entry.bullets) for entry in entries)
        print(
            f"currículo mestre ok · {master.path} · {resume.meta.lang}"
            f" · {_count(len(resume.sections), 'seção', 'seções')}"
            f" · {_count(len(entries), 'item', 'itens')}"
            f" · {_count(bullets, 'bullet', 'bullets')}"
        )
    return EXIT_OK


def run_search(config, **options):
    # Lazy import: JobSpy pulls in pandas, and only this command needs it.
    from jobhunt.sources import jobspy

    return jobspy.search(config, **options)


def _search(args: argparse.Namespace) -> int:
    from jobhunt.sources.jobspy import SourceError

    profile = _profile(args.data)
    if args.limit is not None and args.limit < 1:
        raise TailorError("--limit deve ser pelo menos 1")
    if not args.sites and "gupy" in profile.search.sites:
        print("gupy: o adaptador entra na fase 3; por ora, cole a vaga em `jobhunt tailor`")
    try:
        result = run_search(profile.search, sites=args.sites, terms=args.terms, limit=args.limit)
    except SourceError as error:
        raise ProfileError(str(error)) from None
    for problem in result.problems:
        print(f"aviso: {problem}", file=sys.stderr)

    found = Counter(posting.site for posting in result.postings)
    with closing(db.connect(args.data / DATABASE_FILE)) as connection:
        for site in sorted(found):
            postings = [p for p in result.postings if p.site == site]
            new = db.add_postings(connection, postings)
            empty = sum(not p.description for p in postings)
            line = (f"{site}: {_count(found[site], 'vaga encontrada', 'vagas encontradas')}"
                    f", {_count(new, 'nova', 'novas')}")
            if empty:
                line += f", {empty} sem descrição (o site limitou as páginas das vagas)"
            print(line)
    if not found:
        print("nenhuma vaga encontrada")
    print("próximo passo: `jobhunt filter`")
    return EXIT_SOURCE if result.calls and len(result.problems) >= result.calls else EXIT_OK


def _filter(args: argparse.Namespace) -> int:
    profile = _profile(args.data)
    languages = set(load_masters(profile.resume))
    reasons: Counter[str] = Counter()
    kept: list[tuple[int, db.Posting]] = []
    with closing(db.connect(args.data / DATABASE_FILE)) as connection:
        jobs = db.jobs_with_status(connection, "new")
        for job_id, posting in jobs:
            first = db.first_with_key(connection, posting.dedup_key, job_id)
            duplicate = Duplicate(*first) if first else None
            reason = discard_reason(
                posting, profile.filters, duplicate=duplicate, languages=languages
            )
            if reason is None:
                db.set_status(connection, job_id, "filtered")
                kept.append((job_id, posting))
            else:
                db.set_status(connection, job_id, "discarded", reason)
                # Group "duplicada da vaga #12 (indeed)" and the like under one line.
                reasons[reason.split(":")[0] if ":" in reason else reason.split(" #")[0]] += 1

    if not jobs:
        print("nenhuma vaga nova; rode `jobhunt search` antes")
        return EXIT_OK
    print(f"{_count(len(jobs), 'vaga nova', 'vagas novas')}: "
          f"{_count(len(kept), 'aprovada', 'aprovadas')}, "
          f"{_count(len(jobs) - len(kept), 'descartada', 'descartadas')}")
    for reason, count in reasons.most_common():
        print(f"  {count} × {reason}")
    for job_id, posting in kept[: args.show]:
        where = " · ".join(part for part in (posting.company, posting.location) if part)
        print(f"#{job_id} [{posting.site}] {posting.title} · {where}")
    if len(kept) > args.show:
        print(f"… e mais {len(kept) - args.show}")
    return EXIT_OK


def make_model() -> llm.LanguageModel:
    return llm.AnthropicModel()


def render_pdf(resume: Resume, theme_css: str, max_pages: int):
    # Lazy import: WeasyPrint needs Pango, and only this step uses it.
    from resume_builder.pdf import BuildOptions, build_pdf

    return build_pdf(resume, BuildOptions(theme_css=theme_css, max_pages=max_pages))


def _stored_job(data: Path, job_id: int) -> tuple[str, str, str]:
    """A job from the database as (text for the model, site, where it came from)."""
    with closing(db.connect(data / DATABASE_FILE)) as connection:
        posting = db.job(connection, job_id)
    if posting is None:
        raise TailorError(f"não há vaga #{job_id} no banco; veja os números em `jobhunt filter`")
    header = " · ".join(part for part in (posting.company, posting.location) if part)
    text = f"{posting.title}\n{header}\n{posting.url}\n\n{posting.description}".strip()
    if not posting.description:
        raise TailorError(f"a vaga #{job_id} veio sem descrição de {posting.site}; "
                          "cole o texto dela num arquivo e use --text")
    return text, posting.site, f"#{job_id} ({posting.site})"


def _read_job(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise TailorError(f"{path}: não foi possível ler o arquivo ({error.strerror})") from None
    except UnicodeDecodeError:
        raise TailorError(f"{path}: o arquivo precisa estar em UTF-8") from None
    if not text:
        raise TailorError(f"{path}: o arquivo está vazio")
    return text


def _report_retry(errors: list[str]) -> None:
    print("o primeiro plano do modelo foi recusado; nova tentativa com os erros:", file=sys.stderr)
    for error in errors:
        print(f"  {error}", file=sys.stderr)


def _tailor(args: argparse.Namespace) -> int:
    data: Path = args.data
    if args.pages < 1:
        raise TailorError("--pages deve ser pelo menos 1")
    profile = _profile(data)
    masters = load_masters(profile.resume)
    theme_css = load_theme(args.theme)
    if args.job is not None:
        job_text, job_site, origin = _stored_job(data, args.job)
    else:
        job_text, job_site, origin = _read_job(args.text), None, args.text.name
    master = choose_master(masters, args.lang or detect_language(job_text))

    llm.load_env(Path(".env"), data / ".env")
    model = make_model()
    with closing(db.connect(data / DATABASE_FILE)) as connection:
        spent_before = db.spent_today(connection)
        analysis = analyze_job(model, connection, profile, master, job_text)
        plan = plan_resume(
            model, connection, profile, master, job_text, analysis, on_retry=_report_retry
        )
        spent = db.spent_today(connection) - spent_before
    resume = apply_plan(master.resume, plan)

    folder = data / OUTPUT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    stem = free_stem(folder, args.name or output_name(analysis))
    yaml_path, pdf_path = stem.with_suffix(".yaml"), stem.with_suffix(".pdf")
    analysis_path = stem.with_name(stem.name + ".analysis.json")
    pitch_path = stem.with_suffix(".txt")
    site = args.site or job_site or ("gupy" if _GUPY.search(job_text) else None)
    previous_jobs = worked_at(master.resume, analysis.company)

    job_score = score(analysis)
    analysis_path.write_text(
        json.dumps(
            {"score": job_score, "worked_at": previous_jobs, **analysis.model_dump()},
            ensure_ascii=False, indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    pitch_path.write_text(plan.pitch.strip() + "\n", encoding="utf-8")
    header = (
        f"Gerado por `jobhunt tailor` em {date.today().isoformat()} a partir de "
        f"{master.path.name}, para a vaga {origin}.\n"
        "Pode editar à mão; depois, gere o PDF de novo com:\n"
        f"  resume-builder build {yaml_path.as_posix()} -o {pdf_path.as_posix()}"
    )
    yaml_path.write_text(dump_resume(resume, header=header), encoding="utf-8")

    company = analysis.company or "empresa não informada"
    print(f"{analysis.role} · {company} · score {job_score}/100 · idioma {master.language}")
    missing = [r.text for r in analysis.requirements if r.required and r.match == "no"]
    if missing:
        print(f"obrigatórios não atendidos: {', '.join(missing)}")
    for warning in analysis.warnings:
        print(f"alerta: {warning}")
    if analysis.company:
        answer = f"sim? confira: {'; '.join(previous_jobs)}" if previous_jobs else "não"
        print(f"já trabalhou na {analysis.company}? {answer}")
    print(f"análise: {analysis_path}")
    print(f"texto da candidatura: {pitch_path} · {len(plan.pitch.strip())} caracteres")
    print(f"currículo: {yaml_path}")
    print(f"custo do modelo: US$ {spent:.4f}")
    if site in NO_PDF_SITES:
        print(f"{site}: a candidatura não recebe PDF; cole o texto da candidatura")
        return EXIT_OK

    try:
        result = render_pdf(resume, theme_css, args.pages)
    except OSError as error:  # WeasyPrint without Pango
        raise TailorError(
            f"o YAML foi salvo, mas o PDF não pôde ser gerado ({error}); gere-o no Docker: "
            f"docker compose run --rm resume build {yaml_path.as_posix()} -o {pdf_path.as_posix()}"
        ) from None
    pdf_path.write_bytes(result.pdf)
    fit = result.fit
    pages = _count(fit.pages, "página", "páginas")
    print(f"pdf: {pdf_path} · {pages} · fonte {fit.font_size:g} pt")
    if not fit.fits:
        print(
            f"aviso: não coube em {_count(args.pages, 'página', 'páginas')}; "
            f"corte bullets em {yaml_path} e gere o PDF de novo",
            file=sys.stderr,
        )
        return EXIT_DOES_NOT_FIT
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "init":
            return _init(args.data)
        if args.command == "tailor":
            return _tailor(args)
        if args.command == "search":
            return _search(args)
        if args.command == "filter":
            return _filter(args)
        return _check(args.data)
    except (ProfileError, ResumeError, ThemeError, TailorError, db.DatabaseError) as error:
        print(f"erro: {error}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    except llm.LLMError as error:
        print(f"erro do modelo: {error}", file=sys.stderr)
        return EXIT_MODEL
