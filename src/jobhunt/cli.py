from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter
from contextlib import closing
from datetime import date
from importlib.resources import files
from pathlib import Path

from jobhunt import db, llm
from jobhunt.analyze import (
    AnalysisError,
    analysis_key,
    analyze_job,
    batch_outcome,
    batch_request,
    from_json,
    job_text,
    score,
    to_json,
)
from jobhunt.filters import Duplicate, discard_reason
from jobhunt.master import MasterError, choose_master, load_masters
from jobhunt.profile import Profile, ProfileError, load_profile
from jobhunt.salary import SalaryError, describe, estimate, load_table
from jobhunt.tailor import (
    TailorError,
    apply_plan,
    dump_resume,
    free_stem,
    output_name,
    plan_resume,
    worked_at,
)
from jobhunt.text import detect_language, normalize
from resume_builder.model import Resume, ResumeError
from resume_builder.theming import ThemeError, load_theme

EXIT_OK = 0
EXIT_INVALID_INPUT = 1
EXIT_MODEL = 2
EXIT_DOES_NOT_FIT = 3
EXIT_SOURCE = 4
EXIT_LOW_SCORE = 5
ASSISTED_SITES = ("linkedin", "gupy")  # where `apply` fills the form
APPLY_STATUSES = ("approved", "tailored", "filled")  # what `apply` takes without --force

PROFILE_FILE = "profile.yaml"
DATABASE_FILE = "jobhunt.db"
OUTPUT_DIR = "out"
SALARY_TABLE = "salaries.csv"
BATCH_POLL_SECONDS = 30
sleep = time.sleep  # replaced in tests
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
        "search", help="busca vagas no LinkedIn, Indeed, Glassdoor e Gupy e guarda as novas"
    )
    search.add_argument(
        "--sites", nargs="+", choices=("linkedin", "indeed", "glassdoor", "gupy"),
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

    analyze = commands.add_parser(
        "analyze", help="analisa as vagas aprovadas no filtro e calcula o score (modelo)"
    )
    analyze.add_argument(
        "--batch", action="store_true",
        help="usa a Batch API: metade do preço, resposta em minutos (até 24 h)",
    )
    analyze.add_argument(
        "--wait", type=int, default=30, help="minutos esperando o lote (padrão: 30)"
    )
    analyze.add_argument("--limit", type=int, help="analisa no máximo N vagas")
    analyze.add_argument(
        "--keep-old", action="store_true",
        help="aceita as análises já feitas mesmo com prompt, modelo ou mestre mudados "
        "(não refaz nenhuma; só analisa as vagas novas)",
    )

    review = commands.add_parser(
        "review", help="lista as vagas analisadas por score; aprove ou rejeite cada uma"
    )
    review.add_argument("--approve", type=int, nargs="+", default=[], metavar="N",
                        help="aprova as vagas #N")
    review.add_argument("--reject", type=int, nargs="+", default=[], metavar="N",
                        help="rejeita as vagas #N")
    review.add_argument("--min-score", type=int, default=0, help="só score a partir de N")
    review.add_argument("--all", action="store_true",
                        help="inclui as já aprovadas, rejeitadas e com currículo")
    review.add_argument("--limit", type=int, default=30, help="quantas listar (padrão: 30)")

    apply_ = commands.add_parser(
        "apply", help="preenche a candidatura (LinkedIn ou Gupy) e para antes de enviar"
    )
    apply_.add_argument("--job", type=int, required=True, help="número da vaga")
    apply_.add_argument("--force", action="store_true",
                        help="segue mesmo sem a vaga ter sido aprovada no review")
    apply_.add_argument("--debug", action="store_true",
                        help="guarda o HTML e um screenshot de cada etapa em data/debug/")

    login = commands.add_parser(
        "login", help="abre o site no Chrome do jobhunt para você fazer login uma vez"
    )
    login.add_argument("site", choices=ASSISTED_SITES)

    answers = commands.add_parser(
        "answers", help="respostas que o modelo deu a perguntas novas, para você confirmar"
    )
    answers.add_argument("--confirm", type=int, nargs="+", default=[], metavar="N",
                         help="confirma as respostas #N como estão")
    answers.add_argument("--set", nargs=2, metavar=("N", "RESPOSTA"),
                         help="corrige e confirma a resposta #N")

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
    tailor.add_argument(
        "--force", action="store_true",
        help="gera o currículo mesmo com score baixo ou requisito central faltando",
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


def run_search(config, *, sites=None, terms=None, limit=None):
    """LinkedIn, Indeed and Glassdoor through JobSpy, Gupy through its own adapter."""
    from jobhunt.sources import SearchResult, gupy

    wanted = list(sites or config.sites)
    result = SearchResult()
    if any(site in wanted for site in ("linkedin", "indeed", "glassdoor")):
        # Lazy import: JobSpy pulls in pandas, and only this command needs it.
        from jobhunt.sources import jobspy

        result = result.merge(jobspy.search(config, sites=wanted, terms=terms, limit=limit))
    if "gupy" in wanted:
        result = result.merge(gupy.search(config, terms=terms, limit=limit))
    return result


def _search(args: argparse.Namespace) -> int:
    from jobhunt.sources.jobspy import SourceError

    profile = _profile(args.data)
    if args.limit is not None and args.limit < 1:
        raise TailorError("--limit deve ser pelo menos 1")
    llm.load_env(Path(".env"), args.data / ".env")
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


def _pending(connection, profile: Profile, masters, skip: set[int]):
    """Jobs to analyze: approved by the filter, or analyzed with a stale key (§6.3)."""
    found, unsupported = [], 0
    for job in db.stored_jobs(connection, ("filtered", "analyzed")):
        if job.id in skip:
            continue
        text = job_text(job.posting)
        try:
            master = choose_master(masters, detect_language(text))
        except MasterError:
            unsupported += 1
            continue
        key = analysis_key(profile, master, text)
        if job.status == "filtered" or job.analysis_key != key:
            found.append((job, master, text, key))
    return found, unsupported


def _weak(analysis, scoring) -> str | None:
    """Why a job is not worth a resume: a low score or a core requirement missing."""
    missing = [r.text for r in analysis.requirements if r.core and r.match == "no"]
    if missing:
        return f"falta requisito central: {', '.join(missing)}"
    value = _score(analysis, scoring)
    if value < scoring.min_apply_score:
        return f"score {value}, abaixo do mínimo {scoring.min_apply_score}"
    return None


def _score(analysis, scoring) -> int:
    return score(analysis, warning_penalty=scoring.warning_penalty,
                 core_missing_cap=scoring.core_missing_cap)


def _rescore(connection, scoring) -> None:
    """Scores follow the `scoring` of the profile: recomputed from the stored analyses."""
    statuses = ("analyzed", "approved", "rejected", "tailored")
    for job in db.stored_jobs(connection, statuses):
        if job.analysis:
            current = _score(from_json(job.analysis), scoring)
            if current != job.score:
                db.set_score(connection, job.id, current)


def _save(connection, job_id: int, analysis, key: str, scoring) -> int:
    job_score = _score(analysis, scoring)
    db.save_analysis(connection, job_id, to_json(analysis), job_score, key)
    return job_score


def _collect(
    connection, model, masters, batch_id: str, items: dict, scoring
) -> tuple[int, int]:
    """Store the results of an ended batch; returns (analyzed, failed)."""
    done = failed = 0
    for custom_id, result in model.results(batch_id).items():
        if custom_id not in items:
            continue
        job_id, key, language = items[custom_id]
        if not isinstance(result, llm.LLMError):
            llm.record(connection, "analyze", result, batch=True)
        outcome = batch_outcome(result, masters[language])
        if isinstance(outcome, str):
            failed += 1
            print(f"#{job_id}: {outcome}", file=sys.stderr)
            continue
        job_score = _save(connection, job_id, outcome, key, scoring)
        done += 1
        print(f"#{job_id} · score {job_score} · {outcome.role} · {outcome.company or '?'}")
    db.close_batch(connection, batch_id)
    return done, failed


def _wait(model, batch_id: str, minutes: int) -> bool:
    deadline = time.monotonic() + minutes * 60
    while not model.ended(batch_id):
        if time.monotonic() >= deadline:
            return False
        sleep(BATCH_POLL_SECONDS)
    return True


def _analyze(args: argparse.Namespace) -> int:
    profile = _profile(args.data)
    masters = load_masters(profile.resume)
    llm.load_env(Path(".env"), args.data / ".env")
    model = make_model()
    scoring = profile.scoring
    with closing(db.connect(args.data / DATABASE_FILE)) as connection:
        _rescore(connection, scoring)
        spent_before = db.spent_today(connection)
        waiting = db.open_batch(connection, "analyze")
        if waiting is not None:
            batch_id, items = waiting
            print(f"lote {batch_id} enviado antes: {_count(len(items), 'vaga', 'vagas')}")
            if not (model.ended(batch_id) or (args.batch and _wait(model, batch_id, args.wait))):
                print("o lote ainda não terminou; rode `jobhunt analyze --batch` mais tarde")
                return EXIT_OK
            done, failed = _collect(connection, model, masters, batch_id, items, scoring)
            print(f"lote coletado: {done} analisadas, {failed} com erro")

        jobs, unsupported = _pending(connection, profile, masters, set())
        if args.keep_old:
            stale = [(job, key) for job, _, _, key in jobs if job.status == "analyzed"]
            for job, key in stale:
                db.set_analysis_key(connection, job.id, key)
            if stale:
                print(f"{_count(len(stale), 'análise antiga mantida', 'análises antigas mantidas')}"
                      " sem refazer")
            jobs = [item for item in jobs if item[0].status != "analyzed"]
        if unsupported:
            print(f"{_count(unsupported, 'vaga', 'vagas')} num idioma sem currículo mestre "
                  "ficaram de fora", file=sys.stderr)
        jobs = jobs[: args.limit] if args.limit else jobs
        if not jobs:
            print("nenhuma vaga para analisar; rode `jobhunt filter` antes")
        elif args.batch:
            llm.check_budget(connection, profile.models.daily_budget_usd)
            requests, items = [], {}
            for job, master, text, key in jobs:
                custom_id = f"job-{job.id}"
                requests.append(batch_request(custom_id, profile, master, text))
                items[custom_id] = [job.id, key, master.language]
            batch_id = model.submit(requests)
            db.add_batch(connection, batch_id, "analyze", items)
            print(f"lote {batch_id} enviado: {_count(len(jobs), 'vaga', 'vagas')}; "
                  f"esperando até {args.wait} min (Ctrl+C para sair; o lote continua)")
            try:
                ended = _wait(model, batch_id, args.wait)
            except KeyboardInterrupt:
                ended = False
            if not ended:
                print("o lote ainda não terminou; rode `jobhunt analyze --batch` mais tarde")
                return EXIT_OK
            done, failed = _collect(connection, model, masters, batch_id, items, scoring)
            print(f"{done} analisadas, {failed} com erro")
        else:
            for job, master, text, key in jobs:
                analysis = analyze_job(model, connection, profile, master, text, compact=True)
                job_score = _save(connection, job.id, analysis, key, scoring)
                print(f"#{job.id} · score {job_score} · {analysis.role} · "
                      f"{analysis.company or '?'}")
        print(f"custo do modelo: US$ {db.spent_today(connection) - spent_before:.4f}")
    print("próximo passo: `jobhunt review`")
    return EXIT_OK


def _review(args: argparse.Namespace) -> int:
    profile = _profile(args.data)
    table = load_table(args.data / SALARY_TABLE)
    with closing(db.connect(args.data / DATABASE_FILE)) as connection:
        _rescore(connection, profile.scoring)
        for status, ids in (("approved", args.approve), ("rejected", args.reject)):
            for job_id in ids:
                current = db.status(connection, job_id)
                if current not in ("analyzed", "approved", "rejected"):
                    raise TailorError(
                        f"#{job_id} não pode ser revisada (status: {current or 'não existe'}); "
                        "só vagas analisadas"
                    )
                db.set_status(connection, job_id, status)
                print(f"#{job_id}: {'aprovada' if status == 'approved' else 'rejeitada'}")
        if args.approve or args.reject:
            return EXIT_OK

        statuses = ("analyzed", "approved", "rejected", "tailored") if args.all else ("analyzed",)
        jobs = [job for job in db.stored_jobs(connection, statuses)
                if job.analysis and (job.score or 0) >= args.min_score]
        peers = db.salaried(connection)
    if not jobs:
        print("nenhuma vaga analisada para revisar; rode `jobhunt analyze` antes")
        return EXIT_OK
    labels = {"approved": " [aprovada]", "rejected": " [rejeitada]", "tailored": " [currículo]"}
    for job in jobs[: args.limit]:
        analysis = from_json(job.analysis)
        posting = job.posting
        where = " · ".join(p for p in (analysis.company or posting.company, posting.location) if p)
        print(f"#{job.id:<4} {job.score:>3}  {analysis.role} · {where} · {posting.site}"
              f"{labels.get(job.status, '')}")
        found = estimate(posting, analysis, peers=peers, table=table,
                         pj_factor=profile.filters.pj_factor, levels=profile.filters.seniority)
        print(f"       salário: {describe(found)}")
        missing = [f"{r.text}{' (central)' if r.core else ''}"
                   f"{'' if r.required else ' (desejável)'}"
                   for r in analysis.requirements if r.match == "no"]
        if missing:
            print(f"       faltam: {'; '.join(missing)}")
        for warning in analysis.warnings:
            print(f"       alerta: {warning}")
        print(f"       {posting.url}")
    if len(jobs) > args.limit:
        print(f"… e mais {len(jobs) - args.limit} (--limit, --min-score)")
    print("aprove com `jobhunt review --approve N…` e gere o currículo com "
          "`jobhunt tailor --job N`")
    return EXIT_OK


def run_apply(site: str, job_url: str, resolve_field, *, data: Path, screenshot: Path,
              learn=lambda item, value: None, debug_dir: Path | None = None):
    # Lazy import: Playwright is in the `apply` extra and only this command needs it.
    from jobhunt.apply import gupy, linkedin

    module = {"linkedin": linkedin, "gupy": gupy}[site]
    return module.apply(job_url, resolve_field, user_data_dir=data / "browser",
                        screenshot_path=screenshot, learn=learn, debug_dir=debug_dir)


def run_login(site: str, data: Path) -> None:
    from jobhunt.apply import forms, gupy, linkedin

    start = {"linkedin": linkedin.LOGIN_URL, "gupy": gupy.LOGIN_URL}[site]
    forms.login(start, data / "browser")


def _login(args: argparse.Namespace) -> int:
    run_login(args.site, args.data)
    print(f"sessão do {args.site} guardada em {args.data / 'browser'} (fora do Git)")
    return EXIT_OK


def _apply(args: argparse.Namespace) -> int:
    from jobhunt.answers import Context, resolve, saved_pairs

    data: Path = args.data
    profile = _profile(data)
    masters = load_masters(profile.resume)
    with closing(db.connect(data / DATABASE_FILE)) as connection:
        posting = db.job(connection, args.job)
        application = db.latest_application(connection, args.job)
        stored = db.stored_jobs(connection, ("tailored", "approved", "analyzed", "filtered",
                                             "filled", "submitted"))
    if posting is None:
        raise TailorError(f"não há vaga #{args.job} no banco")
    current = next((j.status for j in stored if j.id == args.job), None)
    if current not in APPLY_STATUSES and not args.force:
        raise TailorError(f"a vaga #{args.job} não foi aprovada (status: {current}); aprove "
                          f"com `jobhunt review --approve {args.job}` ou use --force")
    if application is None:
        raise TailorError(f"a vaga #{args.job} ainda não tem currículo; rode "
                          f"`jobhunt tailor --job {args.job}` antes")
    analysis = next((from_json(j.analysis) for j in stored
                     if j.id == args.job and j.analysis), None)
    company = (analysis.company if analysis else None) or posting.company
    materials = [path for path in (application.pdf_path, application.pitch_path) if path]
    if posting.site == "linkedin" and not (application.pdf_path
                                           and Path(application.pdf_path).exists()):
        raise TailorError(f"o PDF da vaga #{args.job} não existe ({application.pdf_path}); "
                          "gere-o de novo com `jobhunt tailor` (no Docker, se faltar o Pango)")
    if posting.site not in ASSISTED_SITES:
        print(f"candidatura assistida só no LinkedIn e na Gupy por ora; abra {posting.url}")
        print("materiais: " + ", ".join(materials))
        return EXIT_OK
    pitch = None
    if application.pitch_path and Path(application.pitch_path).exists():
        pitch = Path(application.pitch_path).read_text(encoding="utf-8").strip()

    master = choose_master(masters, detect_language(job_text(posting)))
    llm.load_env(Path(".env"), data / ".env")
    model_holder: list = []

    with closing(db.connect(data / DATABASE_FILE)) as connection:
        context = Context(profile, master, company, posting.title,
                          saved_pairs(profile, db.saved_answers(connection)),
                          application.pdf_path, pitch)

        def resolve_field(item):
            found = resolve(item, context)
            if found.value is None and found.note == "pergunta nova":
                if not model_holder:
                    model_holder.append(make_model())
                found = resolve(item, context, llm=model_holder[0], connection=connection)
            return found

        screenshot = data / OUTPUT_DIR / f"candidatura-{args.job}.png"
        def learn(item, value):
            # What you typed where the answers had nothing: next time it is known.
            db.save_answer(connection, normalize(item.label), item.label, value, "you",
                           reviewed=True)

        debug_dir = data / "debug" / f"vaga-{args.job}" if args.debug else None
        outcome = run_apply(posting.site, posting.url, resolve_field, data=data,
                            screenshot=screenshot, learn=learn, debug_dir=debug_dir)
        if outcome.message:
            print(outcome.message)
        if outcome.status in ("filled", "submitted", "stopped", "failed"):
            db.finish_application(connection, application.id, status=outcome.status,
                                  answers=json.dumps(outcome.answers, ensure_ascii=False),
                                  screenshot_path=outcome.screenshot)
            if outcome.status in ("filled", "submitted"):
                db.set_status(connection, args.job, outcome.status)
        pending = db.unreviewed_answers(connection)
    for answer in outcome.answers:
        value = answer["value"] if answer["value"] is not None else "—"
        print(f"  {answer['label']}: {value} ({answer['origin']}; {answer['note']})")
    labels = {"filled": "preenchida, sem envio", "submitted": "enviada por você",
              "external": "fora do formulário do site", "stopped": "parou para você",
              "failed": "interrompida"}
    print(f"candidatura #{args.job}: {labels[outcome.status]}")
    if pending:
        print(f"{_count(len(pending), 'resposta nova', 'respostas novas')} do modelo para "
              "confirmar: `jobhunt answers`")
    return EXIT_OK


def _answers(args: argparse.Namespace) -> int:
    with closing(db.connect(args.data / DATABASE_FILE)) as connection:
        for answer_id in args.confirm:
            if not db.review_answer(connection, answer_id, None):
                raise TailorError(f"não há resposta #{answer_id}")
            print(f"#{answer_id}: confirmada")
        if args.set:
            answer_id, text = int(args.set[0]), args.set[1].strip()
            if not text or not db.review_answer(connection, answer_id, text):
                raise TailorError(f"não há resposta #{answer_id} (ou o texto está vazio)")
            print(f"#{answer_id}: corrigida e confirmada")
        if args.confirm or args.set:
            return EXIT_OK
        pending = db.unreviewed_answers(connection)
    if not pending:
        print("nenhuma resposta do modelo esperando confirmação")
        return EXIT_OK
    for answer_id, question, answer in pending:
        print(f"#{answer_id} {question}\n     → {answer}")
    print("confirme com `jobhunt answers --confirm N…` ou corrija com "
          "`jobhunt answers --set N \"resposta\"`")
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
    text = job_text(posting)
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
        weak = _weak(analysis, profile.scoring)
        if weak and not args.force:
            print(f"{analysis.role} · {analysis.company or '?'}: {weak}", file=sys.stderr)
            print("o currículo não foi gerado (só a análise foi paga); use --force para "
                  "gerar mesmo assim", file=sys.stderr)
            return EXIT_LOW_SCORE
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

    job_score = _score(analysis, profile.scoring)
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
    if args.job is not None:
        with closing(db.connect(data / DATABASE_FILE)) as connection:
            if db.status(connection, args.job) == "approved":
                db.set_status(connection, args.job, "tailored")
            no_pdf = site in NO_PDF_SITES
            # Forward slashes work on every system: a database made on Windows
            # keeps working after the folder moves to Linux or macOS.
            db.add_application(connection, args.job, resume_path=yaml_path.as_posix(),
                               pdf_path=None if no_pdf else pdf_path.as_posix(),
                               pitch_path=pitch_path.as_posix())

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


def _utf8_output() -> None:
    """Windows terminals such as Git Bash expect UTF-8; Python may write cp1252 there."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):  # replaced streams (tests) or not reconfigurable
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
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
        if args.command == "analyze":
            return _analyze(args)
        if args.command == "review":
            return _review(args)
        if args.command == "apply":
            return _apply(args)
        if args.command == "answers":
            return _answers(args)
        if args.command == "login":
            return _login(args)
        return _check(args.data)
    except (ProfileError, ResumeError, ThemeError, TailorError, MasterError, AnalysisError,
            SalaryError, db.DatabaseError) as error:
        print(f"erro: {error}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    except llm.LLMError as error:
        print(f"erro do modelo: {error}", file=sys.stderr)
        return EXIT_MODEL
