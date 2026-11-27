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
    assert "gupy: o adaptador entra na fase 3" in out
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
