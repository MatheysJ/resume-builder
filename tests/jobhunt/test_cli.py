import json
from contextlib import closing
from types import SimpleNamespace

import pytest

from jobhunt import cli, db, llm
from jobhunt.cli import EXIT_DOES_NOT_FIT, EXIT_INVALID_INPUT, EXIT_MODEL, EXIT_OK, main
from resume_builder.model import load_resume


def test_init_creates_profile_and_database(tmp_path, capsys):
    data = tmp_path / "data"

    assert main(["--data", str(data), "init"]) == EXIT_OK
    assert (data / "profile.yaml").read_text(encoding="utf-8").startswith("# Perfil do jobhunt")
    assert (data / "jobhunt.db").exists()
    assert "criado:" in capsys.readouterr().out


def test_init_never_overwrites_the_profile(data_dir, capsys):
    profile = data_dir / "profile.yaml"
    profile.write_text("meu perfil", encoding="utf-8")

    assert main(["--data", str(data_dir), "init"]) == EXIT_OK
    assert profile.read_text(encoding="utf-8") == "meu perfil"
    assert "não foi alterado" in capsys.readouterr().out


def test_check_summarizes_profile_and_master_resume(data_dir, capsys):
    assert main(["--data", str(data_dir), "check"]) == EXIT_OK

    out = capsys.readouterr().out
    assert "perfil ok · 2 termos de busca" in out
    assert "currículo mestre ok" in out
    assert "bullets" in out


def test_check_without_profile_suggests_init(tmp_path, capsys):
    assert main(["--data", str(tmp_path), "check"]) == EXIT_INVALID_INPUT
    assert "jobhunt init" in capsys.readouterr().err


def test_check_reports_an_invalid_master_resume(data_dir, capsys):
    (data_dir / "master.yaml").write_text("basics: {}", encoding="utf-8")

    assert main(["--data", str(data_dir), "check"]) == EXIT_INVALID_INPUT
    assert "basics.name: campo obrigatório" in capsys.readouterr().err


JOB = "Buscamos pessoa engenheira de software com experiência em Java para o time de pagamentos."


class FakeBuild:
    def __init__(self, pages=1, fits=True):
        self.pdf = b"%PDF-fake"
        self.fit = SimpleNamespace(pages=pages, font_size=10.5, fits=fits)


@pytest.fixture
def tailor_run(data_dir, tmp_path, monkeypatch, fake_model, analysis_data, plan_data):
    job = tmp_path / "vaga.txt"
    job.write_text(JOB, encoding="utf-8")
    monkeypatch.chdir(tmp_path)  # no .env from the repository
    # The example analysis scores 50: these tests are about tailoring, not the gate,
    # which has tests of its own.
    profile = data_dir / "profile.yaml"
    profile.write_text(profile.read_text(encoding="utf-8").replace(
        "min_apply_score: 60", "min_apply_score: 0"), encoding="utf-8")
    model = fake_model([analysis_data, plan_data])
    monkeypatch.setattr(cli, "make_model", lambda: model)
    built = []

    def render(resume, theme_css, max_pages):
        built.append(resume)
        return FakeBuild()

    monkeypatch.setattr(cli, "render_pdf", render)

    def run(*extra):
        return main(["--data", str(data_dir), "tailor", "--text", str(job), *extra])

    return run, model, built


def test_tailor_writes_analysis_yaml_and_pdf(tailor_run, data_dir, capsys):
    run, model, built = tailor_run

    assert run() == EXIT_OK

    out = capsys.readouterr().out
    stem = data_dir / "out" / "fintech-exemplo-engenheira-de-software-back-end"
    analysis = json.loads(stem.with_name(stem.name + ".analysis.json").read_text(encoding="utf-8"))
    assert analysis["score"] == 50
    resume = load_resume(stem.with_suffix(".yaml"))
    assert resume == built[0]
    assert resume.basics.headline == "Engenheira de Software Back-end · Java e AWS"
    assert stem.with_suffix(".pdf").read_bytes() == b"%PDF-fake"
    assert "score 50/100" in out and "obrigatórios não atendidos: Go" in out
    assert "custo do modelo: US$" in out
    assert len(model.calls) == 2
    assert stem.with_suffix(".txt").read_text(encoding="utf-8").startswith("Sou engenheira")
    assert analysis["worked_at"] == []
    assert "texto da candidatura:" in out and "já trabalhou na Fintech Exemplo? não" in out
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        steps = [row[0] for row in connection.execute("SELECT step FROM model_usage ORDER BY id")]
    assert steps == ["analyze", "tailor"]


def test_tailor_for_gupy_writes_the_text_and_skips_the_pdf(tailor_run, data_dir, capsys):
    run, _, built = tailor_run

    assert run("--site", "gupy", "--name", "g") == EXIT_OK

    assert built == []
    assert not (data_dir / "out" / "g.pdf").exists()
    assert (data_dir / "out" / "g.txt").exists() and (data_dir / "out" / "g.yaml").exists()
    assert "gupy: a candidatura não recebe PDF" in capsys.readouterr().out


def test_tailor_detects_a_gupy_job_from_its_text(tailor_run, tmp_path, analysis_data, plan_data):
    run, model, built = tailor_run
    (tmp_path / "vaga.txt").write_text(JOB + "\nhttps://acme.gupy.io/jobs/1", encoding="utf-8")

    assert run("--name", "detectada") == EXIT_OK
    assert built == []

    model.answers += [analysis_data, plan_data]
    assert run("--name", "forcada", "--site", "linkedin") == EXIT_OK  # the flag wins
    assert len(built) == 1


def test_tailor_points_to_a_previous_job_at_the_company(tailor_run, analysis_data, data_dir,
                                                          capsys):
    run, model, _ = tailor_run
    model.answers[0] = {**analysis_data, "company": "Varejo Digital"}

    assert run() == EXIT_OK
    out = capsys.readouterr().out
    assert "já trabalhou na Varejo Digital? sim? confira: Engenheira de Software · Varejo" in out


def test_tailor_never_overwrites_a_previous_cut(tailor_run, data_dir, fake_model,
                                                analysis_data, plan_data, monkeypatch):
    run, model, _ = tailor_run
    assert run("--name", "acme") == EXIT_OK
    model.answers += [analysis_data, plan_data]

    assert run("--name", "acme") == EXIT_OK
    assert (data_dir / "out" / "acme.yaml").exists()
    assert (data_dir / "out" / "acme-2.yaml").exists()


def test_tailor_english_job_without_english_master_stops_before_the_model(tailor_run, capsys):
    run, model, _ = tailor_run

    assert run("--lang", "en") == EXIT_INVALID_INPUT
    assert "não há currículo mestre nesse idioma" in capsys.readouterr().err
    assert model.calls == []


def test_tailor_without_pango_keeps_the_yaml(tailor_run, data_dir, monkeypatch, capsys):
    run, _, _ = tailor_run

    def no_pango(*args):
        raise OSError("cannot load library 'libpango-1.0-0'")

    monkeypatch.setattr(cli, "render_pdf", no_pango)

    assert run("--name", "sem-pdf") == EXIT_INVALID_INPUT
    assert "o YAML foi salvo" in capsys.readouterr().err
    assert (data_dir / "out" / "sem-pdf.yaml").exists()


def test_tailor_reports_when_it_does_not_fit(tailor_run, monkeypatch, capsys):
    run, _, _ = tailor_run
    monkeypatch.setattr(cli, "render_pdf", lambda *args: FakeBuild(pages=2, fits=False))

    assert run() == EXIT_DOES_NOT_FIT
    assert "não coube em 1 página" in capsys.readouterr().err


def test_tailor_model_errors_have_their_own_exit_code(tailor_run, monkeypatch, capsys):
    run, _, _ = tailor_run

    def broken():
        raise llm.LLMError("defina ANTHROPIC_API_KEY no ambiente ou num arquivo .env")

    monkeypatch.setattr(cli, "make_model", broken)

    assert run() == EXIT_MODEL
    assert "erro do modelo: defina ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_tailor_empty_job_file(tailor_run, tmp_path, data_dir, capsys):
    empty = tmp_path / "vazia.txt"
    empty.write_text("  \n", encoding="utf-8")

    assert main(["--data", str(data_dir), "tailor", "--text", str(empty)]) == EXIT_INVALID_INPUT
    assert "o arquivo está vazio" in capsys.readouterr().err


def test_search_stores_new_postings_per_site(data_dir, monkeypatch, capsys):
    from jobhunt.sources.jobspy import SearchResult

    received = {}

    def fake_search(config, **options):
        received.update(options)
        return SearchResult(postings=[
            db.Posting("linkedin", "li-1", "u1", "Dev Java", "Acme"),
            db.Posting("glassdoor", "gd-1", "u2", "Dev React", "Beta"),
            db.Posting("glassdoor", "gd-2", "u3", "Dev Node", "Gama"),
        ], problems=["linkedin · 'java': timeout"], calls=2)

    monkeypatch.setattr(cli, "run_search", fake_search)

    assert main(["--data", str(data_dir), "search", "--sites", "glassdoor", "linkedin",
                 "--limit", "5"]) == EXIT_OK
    assert main(["--data", str(data_dir), "search"]) == EXIT_OK  # same jobs: none new

    out, err = capsys.readouterr()
    assert received == {"sites": None, "terms": None, "limit": None}
    assert "glassdoor: 2 vagas encontradas, 2 novas" in out
    assert "glassdoor: 2 vagas encontradas, 0 novas" in out
    assert "aviso: linkedin · 'java': timeout" in err


def test_search_fails_when_every_call_fails(data_dir, monkeypatch, capsys):
    from jobhunt.sources.jobspy import SearchResult

    monkeypatch.setattr(cli, "run_search", lambda config, **options: SearchResult(
        problems=["a", "b"], calls=2))

    assert main(["--data", str(data_dir), "search"]) == cli.EXIT_SOURCE


def test_filter_moves_new_jobs_and_explains_discards(data_dir, capsys):
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        db.add_postings(connection, [
            db.Posting("linkedin", "1", "u1", "Desenvolvedor Java Sênior", "Acme", "Remoto",
                       description=JOB),
            db.Posting("indeed", "2", "u2", "Desenvolvedor Java Sênior", "Acme", "Remoto",
                       description=JOB),
            db.Posting("glassdoor", "3", "u3", "Desenvolvedor Júnior", "Beta", description=JOB),
            db.Posting("glassdoor", "4", "u4", "Dev React", "Gama", "Recife, PE",
                       description="Atuação presencial"),
        ])

    assert main(["--data", str(data_dir), "filter"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "4 vagas novas: 1 aprovada, 3 descartadas" in out
    assert "1 × duplicada da vaga" in out
    assert "#1 [linkedin] Desenvolvedor Java Sênior · Acme · Remoto" in out

    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        rows = connection.execute("SELECT id, status, filter_reason FROM jobs ORDER BY id")
        statuses = [tuple(row) for row in rows]
    assert statuses[0] == (1, "filtered", None)
    assert statuses[1] == (2, "discarded", "duplicada da vaga #1 (linkedin)")
    assert statuses[2][2] == "senioridade fora do perfil: júnior"

    assert main(["--data", str(data_dir), "filter"]) == EXIT_OK  # nothing new is left
    assert "nenhuma vaga nova" in capsys.readouterr().out


def test_tailor_from_a_stored_job(tailor_run, data_dir, capsys):
    run, model, built = tailor_run
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        db.add_postings(connection, [
            db.Posting("linkedin", "li-9", "https://linkedin/9", "Dev Java", "Acme", "Remoto",
                       description=JOB),
            db.Posting("gupy", "g-1", "https://acme.gupy.io/jobs/1", "Dev Java", "Acme",
                       description=JOB),
            db.Posting("glassdoor", "gd-1", "https://gd/1", "Dev Java", "Beta"),
        ])

    assert main(["--data", str(data_dir), "tailor", "--job", "1", "--name", "a"]) == EXIT_OK
    content = model.calls[0]["messages"][0]["content"]
    assert "Dev Java\nAcme · Remoto\nhttps://linkedin/9" in content
    assert len(built) == 1  # LinkedIn takes a PDF
    assert "para a vaga #1 (linkedin)" in (data_dir / "out" / "a.yaml").read_text(encoding="utf-8")
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        application = db.latest_application(connection, 1)
    # Stored with forward slashes, so the database still works after a move from Windows.
    assert application.resume_path == (data_dir / "out" / "a.yaml").as_posix()
    assert application.pdf_path == (data_dir / "out" / "a.pdf").as_posix()

    capsys.readouterr()
    assert main(["--data", str(data_dir), "tailor", "--job", "3"]) == EXIT_INVALID_INPUT
    assert "veio sem descrição" in capsys.readouterr().err
    assert main(["--data", str(data_dir), "tailor", "--job", "99"]) == EXIT_INVALID_INPUT
    assert "não há vaga #99" in capsys.readouterr().err


def test_tailor_from_a_stored_gupy_job_skips_the_pdf(tailor_run, data_dir):
    run, model, built = tailor_run
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        db.add_postings(connection, [db.Posting("gupy", "g-1", "https://x", "Dev", "Acme",
                                                description=JOB)])

    assert main(["--data", str(data_dir), "tailor", "--job", "1", "--name", "g"]) == EXIT_OK
    assert built == []


def stored(data_dir, *postings, status="filtered"):
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        db.add_postings(connection, postings)
        for (job_id,) in connection.execute("SELECT id FROM jobs").fetchall():
            db.set_status(connection, job_id, status)


def posting(n, title="Desenvolvedor Java", **fields):
    fields.setdefault("description", JOB)
    return db.Posting("linkedin", f"li-{n}", f"https://x/{n}", title, "Acme", "Remoto", **fields)


@pytest.fixture
def analyze_run(data_dir, tmp_path, monkeypatch, fake_model):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "sleep", lambda seconds: None)
    model = fake_model([])
    monkeypatch.setattr(cli, "make_model", lambda: model)

    def run(*extra):
        return main(["--data", str(data_dir), "analyze", *extra])

    return run, model


def statuses(data_dir):
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        rows = connection.execute("SELECT id, status, score FROM jobs ORDER BY id").fetchall()
    return [tuple(row) for row in rows]


def test_analyze_now_scores_and_moves_the_jobs(analyze_run, data_dir, analysis_data, capsys):
    run, model = analyze_run
    stored(data_dir, posting(1), posting(2))
    model.answers += [analysis_data, analysis_data]

    assert run() == EXIT_OK

    assert statuses(data_dir) == [(1, "analyzed", 50), (2, "analyzed", 50)]
    assert "<resume>" in model.calls[0]["messages"][0]["content"]
    out = capsys.readouterr().out
    assert "#1 · score 50 · Engenheira de Software Back-end · Fintech Exemplo" in out

    assert run() == EXIT_OK  # nothing changed: nothing to redo
    assert len(model.calls) == 2
    assert "nenhuma vaga para analisar" in capsys.readouterr().out


def test_analyze_in_batch_records_half_the_cost(analyze_run, data_dir, analysis_data, capsys):
    run, model = analyze_run
    stored(data_dir, posting(1), posting(2))
    model.answers += [analysis_data, llm.LLMError("o pedido do lote terminou como expired")]
    model.polls_to_end = 2

    assert run("--batch", "--wait", "5") == EXIT_OK

    assert statuses(data_dir) == [(1, "analyzed", 50), (2, "filtered", None)]
    out, err = capsys.readouterr()
    assert "lote msgbatch_1 enviado: 2 vagas" in out and "1 analisadas, 1 com erro" in out
    assert "#2: o pedido do lote terminou como expired" in err
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        (cost,) = connection.execute("SELECT cost_usd FROM model_usage").fetchone()
        assert db.open_batch(connection, "analyze") is None
    assert cost == pytest.approx(llm.cost_usd("claude-haiku-5-5", model.usage) / 2)


def test_a_batch_not_ended_is_collected_by_the_next_run(analyze_run, data_dir, analysis_data,
                                                        monkeypatch, capsys):
    run, model = analyze_run
    stored(data_dir, posting(1))
    model.answers += [analysis_data]
    model.polls_to_end = 99
    monkeypatch.setattr(cli, "BATCH_POLL_SECONDS", 0)

    assert run("--batch", "--wait", "0") == EXIT_OK
    assert "ainda não terminou" in capsys.readouterr().out
    assert statuses(data_dir) == [(1, "filtered", None)]

    model.polls_to_end = 0
    assert run() == EXIT_OK  # even without --batch, an ended batch is collected first
    out = capsys.readouterr().out
    assert "lote msgbatch_1 enviado antes: 1 vaga" in out and "lote coletado: 1 analisadas" in out
    assert statuses(data_dir) == [(1, "analyzed", 50)]


def test_a_stale_analysis_is_redone(analyze_run, data_dir, analysis_data):
    run, model = analyze_run
    stored(data_dir, posting(1))
    model.answers += [analysis_data]
    assert run() == EXIT_OK
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        connection.execute("UPDATE jobs SET analysis_key = 'antiga'")
        connection.commit()

    model.answers += [{**analysis_data, "warnings": ["exige mudança"]}]
    assert run() == EXIT_OK
    assert statuses(data_dir) == [(1, "analyzed", 45)]


def test_review_lists_by_score_and_approves(analyze_run, data_dir, analysis_data, capsys):
    run, model = analyze_run
    stored(data_dir, posting(1, "Dev Full Stack Pleno"), posting(2, "Dev Full Stack Pleno"))
    weak = {**analysis_data, "requirements": [
        {"text": "Go", "required": True, "core": True, "match": "no", "evidence": None}],
        "salary": {"min": 9000, "max": 12000, "currency": "BRL", "period": "month"}}
    model.answers += [analysis_data, weak]
    assert run() == EXIT_OK
    capsys.readouterr()

    assert main(["--data", str(data_dir), "review"]) == EXIT_OK
    out = capsys.readouterr().out
    assert out.index("#1 ") < out.index("#2 ")  # 50 before 0
    assert "salário: R$ 9.000–12.000/mês CLT (publicada; confiança alta)" in out
    assert "faltam: Go (central)" in out and "faltam: Kafka" not in out
    assert "salário: R$ 14.000–18.000/mês CLT" in out  # read by the analysis of #1
    assert "https://x/1" in out

    assert main(["--data", str(data_dir), "review", "--approve", "1", "--reject", "2"]) == EXIT_OK
    assert [s for _, s, _ in statuses(data_dir)] == ["approved", "rejected"]
    capsys.readouterr()
    assert main(["--data", str(data_dir), "review"]) == EXIT_OK
    assert "nenhuma vaga analisada" in capsys.readouterr().out
    assert main(["--data", str(data_dir), "review", "--all", "--min-score", "10"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "[aprovada]" in out and "#2 " not in out


def test_review_refuses_a_job_not_analyzed(data_dir, capsys):
    stored(data_dir, posting(1))

    assert main(["--data", str(data_dir), "review", "--approve", "1"]) == EXIT_INVALID_INPUT
    assert "#1 não pode ser revisada (status: filtered)" in capsys.readouterr().err


def test_tailor_marks_an_approved_job_as_tailored(tailor_run, data_dir):
    run, model, built = tailor_run
    stored(data_dir, posting(1), status="approved")

    assert main(["--data", str(data_dir), "tailor", "--job", "1", "--name", "t"]) == EXIT_OK
    assert statuses(data_dir)[0][1] == "tailored"


def test_changing_the_warning_penalty_rescores_without_the_model(analyze_run, data_dir,
                                                                analysis_data, capsys):
    run, model = analyze_run
    stored(data_dir, posting(1))
    model.answers += [{**analysis_data, "warnings": ["exige mudança", "exige inglês"]}]
    assert run() == EXIT_OK
    assert statuses(data_dir) == [(1, "analyzed", 40)]  # 50 − 2 × 5

    profile = data_dir / "profile.yaml"
    text = profile.read_text(encoding="utf-8").replace("warning_penalty: 5", "warning_penalty: 0")
    profile.write_text(text, encoding="utf-8")
    assert main(["--data", str(data_dir), "review"]) == EXIT_OK

    assert statuses(data_dir) == [(1, "analyzed", 50)]
    assert len(model.calls) == 1


def test_keep_old_accepts_stale_analyses_without_the_model(analyze_run, data_dir,
                                                           analysis_data, capsys):
    run, model = analyze_run
    stored(data_dir, posting(1))
    model.answers += [analysis_data]
    assert run() == EXIT_OK
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        connection.execute("UPDATE jobs SET analysis_key = 'prompt antigo'")
        connection.commit()
    stored(data_dir, posting(2))  # a new job is still analyzed
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        db.set_status(connection, 1, "analyzed")
    model.answers += [analysis_data]

    assert run("--keep-old") == EXIT_OK

    assert "1 análise antiga mantida sem refazer" in capsys.readouterr().out
    assert len(model.calls) == 2  # job 1 once, job 2 once
    assert run() == EXIT_OK  # the kept key is current now: nothing to redo
    assert len(model.calls) == 2


def test_run_search_sends_gupy_to_its_adapter(monkeypatch):
    from jobhunt.profile import Search
    from jobhunt.sources import SearchResult, gupy

    called = {}

    def fake_gupy(config, **options):
        called.update(options)
        return SearchResult(postings=[db.Posting("gupy", "1", "u", "Dev")], calls=1)

    monkeypatch.setattr(gupy, "search", fake_gupy)

    result = cli.run_search(Search(terms=["java"]), sites=["gupy"], limit=5)

    assert [p.site for p in result.postings] == ["gupy"]  # JobSpy was not called
    assert called == {"terms": None, "limit": 5}


@pytest.fixture
def applied(tailor_run, data_dir, monkeypatch):
    """A LinkedIn job with a tailored resume, and a fake browser."""
    run, model, built = tailor_run
    stored(data_dir, posting(1), status="approved")
    assert main(["--data", str(data_dir), "tailor", "--job", "1", "--name", "a"]) == EXIT_OK
    seen = []

    def fake_browser(site, job_url, resolve_field, *, data, screenshot, **options):
        from jobhunt.apply.linkedin import Outcome

        outcome = Outcome("filled", screenshot=str(screenshot))
        for item in seen_fields:
            found = resolve_field(item)
            outcome.answers.append({"label": item.label, "value": found.value,
                                    "origin": found.origin, "note": found.note})
        seen.append(job_url)
        return outcome

    seen_fields = []
    monkeypatch.setattr(cli, "run_apply", fake_browser)
    return model, seen, seen_fields


def test_apply_fills_with_known_answers_and_asks_the_model_once(applied, data_dir, capsys):
    from jobhunt.answers import Field

    model, seen, fields = applied
    fields += [Field("E-mail", "text"), Field("Currículo", "file"),
               Field("Quantos anos de experiência com Java?", "number"),
               Field("Possui experiência com Kafka?", "radio", ("Sim", "Não"))]
    model.answers += [{"answer": "Não", "confident": True}]
    capsys.readouterr()

    assert main(["--data", str(data_dir), "apply", "--job", "1"]) == EXIT_OK

    out = capsys.readouterr().out
    assert seen == ["https://x/1"]
    assert "E-mail: ana.souza@example.com (resume" in out
    assert "Currículo:" in out and "a.pdf (resume; PDF sob medida)" in out
    assert "Quantos anos de experiência com Java?: 6 (rule" in out
    assert "Possui experiência com Kafka?: Não (model" in out
    assert "candidatura #1: preenchida, sem envio" in out
    assert "1 resposta nova do modelo para confirmar" in out
    assert statuses(data_dir)[0][1] == "filled"
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        (status, screenshot) = connection.execute(
            "SELECT status, screenshot_path FROM applications").fetchone()
    assert status == "filled" and screenshot.endswith("candidatura-1.png")


def test_answers_lists_and_confirms_the_model_answers(applied, data_dir, capsys):
    from jobhunt.answers import Field

    model, _, fields = applied
    fields += [Field("Possui CNH?", "radio", ("Sim", "Não"))]
    model.answers += [{"answer": "Sim", "confident": True}]
    assert main(["--data", str(data_dir), "apply", "--job", "1"]) == EXIT_OK
    capsys.readouterr()

    assert main(["--data", str(data_dir), "answers"]) == EXIT_OK
    assert "#1 Possui CNH?\n     → Sim" in capsys.readouterr().out
    assert main(["--data", str(data_dir), "answers", "--set", "1", "Não"]) == EXIT_OK
    assert main(["--data", str(data_dir), "answers"]) == EXIT_OK
    assert "nenhuma resposta do modelo" in capsys.readouterr().out
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        (answer,) = db.saved_answers(connection)
    assert (answer.answer, answer.origin, answer.reviewed) == ("Não", "you", True)


def test_apply_needs_a_tailored_resume_and_a_pdf(data_dir, tailor_run, capsys):
    stored(data_dir, posting(1), status="approved")
    assert main(["--data", str(data_dir), "apply", "--job", "1"]) == EXIT_INVALID_INPUT
    assert "rode `jobhunt tailor --job 1` antes" in capsys.readouterr().err

    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        db.add_application(connection, 1, resume_path="x.yaml", pdf_path="sumiu.pdf",
                           pitch_path=None)
    assert main(["--data", str(data_dir), "apply", "--job", "1"]) == EXIT_INVALID_INPUT
    assert "o PDF da vaga #1 não existe" in capsys.readouterr().err


def test_apply_on_another_site_shows_the_materials(data_dir, capsys):
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        db.add_postings(connection, [db.Posting("indeed", "i", "https://i/1", "Dev",
                                                description=JOB)])
        db.set_status(connection, 1, "approved")
        db.add_application(connection, 1, resume_path="a.yaml", pdf_path="a.pdf",
                           pitch_path="a.txt")

    assert main(["--data", str(data_dir), "apply", "--job", "1"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "só no LinkedIn e na Gupy por ora; abra https://i/1" in out
    assert "materiais: a.pdf, a.txt" in out


def test_apply_on_gupy_answers_with_the_application_text(data_dir, tmp_path, monkeypatch,
                                                         capsys):
    from jobhunt.answers import Field
    from jobhunt.apply.forms import Outcome

    pitch = tmp_path / "texto.txt"
    pitch.write_text("Sou engenheira de software com 6 anos em pagamentos.\n", encoding="utf-8")
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        db.add_postings(connection, [db.Posting("gupy", "g", "https://g/1", "Dev",
                                                description=JOB)])
        db.set_status(connection, 1, "approved")
        db.add_application(connection, 1, resume_path="a.yaml", pdf_path=None,
                           pitch_path=str(pitch))
    used = {}

    def fake_browser(site, job_url, resolve_field, *, data, screenshot, **options):
        used["site"] = site
        found = resolve_field(Field("Fale um pouco sobre você", "textarea", max_length=1500))
        used["value"] = found.value
        return Outcome("stopped", message="esta etapa tem um teste ou um vídeo, que é com você")

    monkeypatch.setattr(cli, "run_apply", fake_browser)

    assert main(["--data", str(data_dir), "apply", "--job", "1"]) == EXIT_OK
    assert used == {"site": "gupy",
                    "value": "Sou engenheira de software com 6 anos em pagamentos."}
    out = capsys.readouterr().out
    assert "esta etapa tem um teste ou um vídeo" in out and "parou para você" in out


def test_tailor_stops_before_the_resume_when_the_job_is_weak(data_dir, tmp_path, monkeypatch,
                                                             fake_model, analysis_data, capsys):
    job = tmp_path / "vaga.txt"
    job.write_text(JOB, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    angular = {**analysis_data, "requirements": [
        {"text": "Angular", "required": True, "core": True, "match": "no", "evidence": None},
        {"text": "Java", "required": True, "core": False, "match": "yes", "evidence": None}]}
    model = fake_model([analysis_data, angular])
    monkeypatch.setattr(cli, "make_model", lambda: model)

    assert main(["--data", str(data_dir), "tailor", "--text", str(job)]) == cli.EXIT_LOW_SCORE
    assert "score 50, abaixo do mínimo 60" in capsys.readouterr().err
    assert main(["--data", str(data_dir), "tailor", "--text", str(job)]) == cli.EXIT_LOW_SCORE
    err = capsys.readouterr().err
    assert "falta requisito central: Angular" in err and "--force" in err
    assert len(model.calls) == 2  # only the analyses: no plan was paid for
    assert not (data_dir / "out").exists()


def test_apply_needs_an_approved_job(data_dir, capsys):
    stored(data_dir, posting(1), status="analyzed")

    assert main(["--data", str(data_dir), "apply", "--job", "1"]) == EXIT_INVALID_INPUT
    err = capsys.readouterr().err
    assert "não foi aprovada (status: analyzed)" in err and "--approve 1" in err
    # --force skips the gate and reaches the next check.
    assert main(["--data", str(data_dir), "apply", "--job", "1", "--force"]) == (
        EXIT_INVALID_INPUT)
    assert "ainda não tem currículo" in capsys.readouterr().err


def test_login_opens_the_site(data_dir, monkeypatch, capsys):
    opened = []
    monkeypatch.setattr(cli, "run_login", lambda site, data: opened.append(site))

    assert main(["--data", str(data_dir), "login", "gupy"]) == EXIT_OK
    assert opened == ["gupy"] and "sessão do gupy guardada" in capsys.readouterr().out


def test_apply_learns_what_you_typed_and_can_debug(data_dir, monkeypatch, tmp_path):
    from jobhunt.answers import Field
    from jobhunt.apply.forms import Outcome

    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        db.add_postings(connection, [db.Posting("gupy", "g", "https://g/1", "Dev",
                                                description=JOB)])
        db.set_status(connection, 1, "approved")
        db.add_application(connection, 1, resume_path="a.yaml", pdf_path=None, pitch_path=None)
    seen = {}

    def fake_browser(site, job_url, resolve_field, *, data, screenshot, learn, debug_dir):
        seen["debug"] = debug_dir
        learn(Field("Informe seu salário bruto atual", "textarea"), "7000")
        return Outcome("filled")

    monkeypatch.setattr(cli, "run_apply", fake_browser)

    assert main(["--data", str(data_dir), "apply", "--job", "1", "--debug"]) == EXIT_OK
    assert seen["debug"] == data_dir / "debug" / "vaga-1"
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        (answer,) = db.saved_answers(connection)
    assert (answer.question, answer.answer, answer.origin, answer.reviewed) == (
        "Informe seu salário bruto atual", "7000", "you", True)
