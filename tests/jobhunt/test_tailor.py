import re
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from jobhunt import db
from jobhunt.analyze import Analysis, AnalysisError, analyze_job, drop_unknown_evidence, score
from jobhunt.master import (
    Master,
    MasterError,
    bullet_texts,
    choose_master,
    item_ids,
    load_masters,
    numbered,
)
from jobhunt.profile import load_profile
from jobhunt.tailor import (
    Plan,
    TailorError,
    apply_plan,
    dump_resume,
    free_stem,
    numbers,
    output_name,
    plan_resume,
    resume_to_data,
    validate_plan,
    worked_at,
)
from jobhunt.text import detect_language
from resume_builder.model import Meta, parse_resume

JOB_PT = "Buscamos pessoa engenheira de software com experiência em Java para o time de pagamentos."
JOB_EN = "We are looking for a software engineer with experience in Java to join our team."
JOB_ES = "Buscamos una persona con experiencia en Java y React para el equipo de desarrollo."


# --- numbering ---------------------------------------------------------------


def test_ids_cover_items_and_bullets_of_entry_sections_only(example):
    assert item_ids(example)["s0.e1"] == (0, 1)
    assert "s3.e0" in item_ids(example)  # education is an entries section
    assert not any(key.startswith("s2.") for key in item_ids(example))  # skills
    assert bullet_texts(example)["s0.e0.b1"].startswith("Reduzi o tempo de conciliação")


def test_numbered_shows_ids_context_and_fixed_sections(example):
    text = numbered(example)

    assert "s0.e0.b1 Reduzi o tempo" in text
    assert "## s2 · Competências (skills)" in text
    assert "  s2.k0 Back-end: Java, Spring Boot" in text
    assert "contexto: Conciliação de arquivos" in text


# --- languages and masters -----------------------------------------------------


@pytest.mark.parametrize(
    ("text", "language"), [(JOB_PT, "pt"), (JOB_EN, "en"), (JOB_ES, "es"), ("Java", None)]
)
def test_detect_language(text, language):
    assert detect_language(text) == language


def test_masters_are_keyed_by_language(example_path, tmp_path):
    english = tmp_path / "master.en.yaml"
    data = yaml.safe_load(example_path.read_text(encoding="utf-8"))
    data["meta"]["lang"] = "en"
    english.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    masters = load_masters([example_path, english])

    assert set(masters) == {"pt", "en"}
    assert choose_master(masters, "en-US").path == english
    assert choose_master(masters, None).path == example_path  # undetected: the first one


def test_two_masters_with_one_language_are_an_error(example_path):
    with pytest.raises(MasterError, match="mesmo idioma"):
        load_masters([example_path, example_path])


def test_job_in_a_language_without_master_explains_what_to_do(example_path):
    with pytest.raises(MasterError, match="não há currículo mestre nesse idioma.*meta.lang: en"):
        choose_master(load_masters([example_path]), "en")


# --- analysis and score ------------------------------------------------------


def analysis(data, **changes) -> Analysis:
    return Analysis.model_validate({**data, **changes})


def test_score_weighs_required_three_and_partial_half(analysis_data):
    # Java required yes (3), Kafka desirable partial (0.5 of 1), Go required no (0 of 3).
    assert score(analysis(analysis_data)) == round(100 * 3.5 / 7)


def test_warnings_lower_the_score_and_it_stays_in_range(analysis_data):
    base = score(analysis(analysis_data))
    assert score(analysis(analysis_data, warnings=["exige inglês"])) == base - 5
    assert score(analysis(analysis_data, warnings=["x"] * 30)) == 0
    assert score(analysis(analysis_data, requirements=[])) == 0


def test_a_missing_core_requirement_caps_the_score(analysis_data):
    many = [{"text": f"item {i}", "required": True, "core": False, "match": "yes",
             "evidence": None} for i in range(12)]
    dotnet = {"text": "C# e .NET", "required": True, "core": True, "match": "no",
              "evidence": None}

    assert score(analysis(analysis_data, requirements=many + [dotnet], warnings=[])) == 50
    assert score(analysis(analysis_data, requirements=many + [dotnet], warnings=[]),
                 core_missing_cap=30) == 30
    partial = {**dotnet, "match": "partial"}
    with_partial = analysis(analysis_data, requirements=many + [partial], warnings=[])
    assert score(with_partial) == 96  # 37.5 of 39 points: partial does not cap
    low = [{**dotnet, "core": False}, *many[:1]]
    assert score(analysis(analysis_data, requirements=low, warnings=[])) == 50  # below the cap


def test_an_analysis_stored_before_core_still_reads(analysis_data):
    from jobhunt.analyze import from_json

    for requirement in analysis_data["requirements"]:
        del requirement["core"]
    old = from_json(__import__("json").dumps(analysis_data))

    assert [r.core for r in old.requirements] == [False, False, False]


def test_unknown_evidence_is_dropped(analysis_data, example):
    analysis_data["requirements"][0]["evidence"] = "s9.e9.b9"
    analysis_data["requirements"][1]["evidence"] = "s2"  # a whole section is valid

    cleaned = drop_unknown_evidence(analysis(analysis_data), example)

    assert [r.evidence for r in cleaned.requirements] == [None, "s2", None]


# --- plan validation -----------------------------------------------------------


def plan(data, **changes) -> Plan:
    return Plan.model_validate({**data, **changes})


def test_valid_plan_has_no_errors(plan_data, example):
    assert validate_plan(example, plan(plan_data)) == []


def test_numbers_treat_comma_and_dot_alike():
    assert numbers("LCP de 5,3 s para 1.7 s, −70%") == {"5.3", "1.7", "70"}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"keep": [{"item": "s9.e0", "bullets": []}]}, "o item 's9.e0' não existe"),
        ({"keep": [{"item": "s2.e0", "bullets": []}]}, "o item 's2.e0' não existe"),
        ({"keep": [{"item": "s0.e0", "bullets": [7]}]}, "s0.e0 não tem o bullet 7"),
        ({"keep": [{"item": "s0.e0", "bullets": [1, 1]}]}, "bullets repetidos"),
        (
            {"keep": [{"item": "s0.e0", "bullets": []}, {"item": "s0.e0", "bullets": []}]},
            "aparece mais de uma vez",
        ),
        (
            {"rewrite": [{"bullet": "s0.e0.b3", "text": "Mentoria."}]},
            "só bullets mantidos",
        ),
        ({"rewrite": [{"bullet": "s0.e0.b9", "text": "x"}]}, "o bullet não existe"),
        (
            {"rewrite": [{"bullet": "s0.e0.b1", "text": "Conciliação de 4 h para 10 min."}]},
            r"números que não estão no bullet original: \['10'\]",
        ),
        ({"rewrite": [{"bullet": "s0.e0.b0", "text": "x" * 400}]}, "o limite é"),
        ({"headline": "x" * 121}, "headline: 121 caracteres"),
        ({"summary": "x" * 601}, "summary: 601 caracteres"),
        ({"summary": "Back-end com 12 anos."}, r"summary: números que não estão no currículo"),
        ({"summary": " "}, "summary: texto vazio"),
        ({"skills": ["s2.k9", "s0.k0"]}, r"não existem: \['s2.k9', 's0.k0'\]"),
        ({"skills": ["s2.k0", "s2.k0"]}, "skills: linhas repetidas"),
        ({"pitch": "x" * 1501}, "pitch: 1501 caracteres; o limite é 1500"),
        ({"pitch": " "}, "pitch: texto vazio"),
        ({"pitch": "Sou **engenheira** de software."}, "pitch: use texto simples"),
        ({"pitch": "Liderei 12 pessoas em pagamentos."}, r"pitch: números .*\['12'\]"),
    ],
)
def test_plan_errors(plan_data, example, changes, message):
    errors = validate_plan(example, plan(plan_data, **changes))

    assert any(re.search(message, error) for error in errors), errors


def test_pitch_may_repeat_numbers_from_the_company_name(plan_data, example):
    pitch = plan(plan_data, pitch="Quero trabalhar no C7 Bank.")

    assert any("pitch: números" in error for error in validate_plan(example, pitch))
    assert validate_plan(example, pitch, job_names="C7 Bank Engenheira de Software") == []


def test_worked_at_finds_the_company_among_the_items(example):
    assert worked_at(example, "Varejo Digital") == [
        "Engenheira de Software · Varejo Digital Ltda."
    ]
    assert worked_at(example, "varejo-digital") == ["Engenheira de Software · Varejo Digital Ltda."]
    # A shared word matches every item that has it; the caller shows them to be checked.
    assert len(worked_at(example, "Exemplo")) == 3
    assert worked_at(example, "Acme") == []
    assert worked_at(example, None) == []
    assert worked_at(example, "Digital Varejo") == []  # word order matters


def test_number_from_another_bullet_is_still_invented(plan_data, example):
    # "60" exists in the master (s0.e1.b1), but not in the bullet being rewritten.
    plan_data["rewrite"] = [{"bullet": "s0.e0.b1", "text": "Conciliação 60% mais rápida."}]

    assert any("['60']" in error for error in validate_plan(example, plan(plan_data)))


def test_kept_bullets_must_fit_the_page_budget(plan_data, example, monkeypatch):
    monkeypatch.setattr("jobhunt.tailor.BULLETS_BUDGET", 150)
    plan_data["rewrite"] = []
    errors = validate_plan(example, plan(plan_data))
    size = sum(len(example.sections[0].entries[0].bullets[b]) for b in (0, 1))

    assert size > 150
    assert any(f"somam {size} caracteres e o limite é 150" in error for error in errors), errors

    short = "Conciliação de **4 h para 35 min**."
    plan_data["rewrite"] = [{"bullet": "s0.e0.b0", "text": "Migração sem indisponibilidade."},
                            {"bullet": "s0.e0.b1", "text": short}]
    assert validate_plan(example, plan(plan_data)) == []  # rewrites count, not originals


def test_kept_skill_rows_must_fit_their_budget(plan_data, example, monkeypatch):
    monkeypatch.setattr("jobhunt.tailor.SKILLS_BUDGET", 60)

    errors = validate_plan(example, plan(plan_data))

    assert any("skills: as linhas mantidas somam" in error for error in errors), errors


def test_tailor_prompt_shows_bullet_lengths(example):
    assert "s0.e0.b3 Conduzo revisões de código e mentoria de duas pessoas" in numbered(example)
    assert numbered(example, lengths=True).count(" [") >= 7 + 4  # bullets and skill rows
    assert "[" not in numbered(example).split("## s0")[1].split("## s1")[0]


# --- applying the plan -------------------------------------------------------


def test_apply_plan_keeps_order_rewrites_and_drops_the_rest(plan_data, example):
    tailored = apply_plan(example, plan(plan_data))
    titles = [section.title for section in tailored.sections]

    assert titles == ["Experiência", "Competências", "Formação", "Idiomas e certificações"]
    experience = tailored.sections[0]
    assert [entry.org for entry in experience.entries] == [
        "Pagamentos Exemplo S.A.", "Varejo Digital Ltda.",
    ]
    assert experience.entries[0].bullets == (
        "Conciliação de **4 h para 35 min** com lotes e filas SQS.",
        example.sections[0].entries[0].bullets[0],
    )
    assert experience.entries[1].bullets == ()
    assert tailored.basics.headline == plan_data["headline"]
    assert tailored.meta.subject == plan_data["headline"]
    assert tailored.summary == plan_data["summary"]
    skills = example.sections[2].skills
    assert tailored.sections[1].skills == (skills[1], skills[0])  # chosen rows, chosen order
    assert tailored.sections[3] == example.sections[4]  # lists stay whole


def test_a_skills_section_with_no_row_kept_disappears(plan_data, example):
    tailored = apply_plan(example, plan(plan_data, skills=[]))

    assert "Competências" not in [section.title for section in tailored.sections]


def test_yaml_round_trip(example):
    tailored = replace(example, meta=replace(example.meta, keywords=("Java",)), credit=False)
    text = dump_resume(tailored, header="Gerado por teste\n\nsegunda linha")

    assert text.startswith("# Gerado por teste\n#\n# segunda linha\n")
    assert parse_resume(yaml.safe_load(text)) == tailored
    assert parse_resume(resume_to_data(example)) == example


def test_output_names(tmp_path, analysis_data):
    assert output_name(analysis(analysis_data)) == "fintech-exemplo-engenheira-de-software-back-end"
    assert output_name(analysis(analysis_data, company=None, role="!!")) == "vaga"

    (tmp_path / "vaga.yaml").write_text("", encoding="utf-8")
    (tmp_path / "vaga-2.yaml").write_text("", encoding="utf-8")
    assert free_stem(tmp_path, "vaga") == tmp_path / "vaga-3"


# --- model calls, with the fake model -----------------------------------------


@pytest.fixture
def setup(data_dir, example):
    profile = load_profile(data_dir / "profile.yaml")
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        yield profile, Master(data_dir / "master.yaml", example), connection


def test_analyze_job_sends_skills_resume_and_job(setup, fake_model, analysis_data):
    profile, master, connection = setup
    model = fake_model([analysis_data])

    result = analyze_job(model, connection, profile, master, JOB_PT)

    assert result.company == "Fintech Exemplo"
    call = model.calls[0]
    assert (call["model"], call["effort"]) == ("claude-haiku-5-5", "low")
    content = call["messages"][0]["content"]
    assert "- Java: 6 anos (também: Java 17, Java 21, JVM)" in content
    assert "s0.e0.b1" in content and JOB_PT in content
    assert call["schema"]["additionalProperties"] is False
    (row,) = connection.execute("SELECT step, model FROM model_usage").fetchall()
    assert tuple(row) == ("analyze", "claude-haiku-5-5")


def test_plan_resume_caches_instructions_and_master(setup, fake_model, analysis_data, plan_data):
    profile, master, connection = setup
    model = fake_model([plan_data])

    result = plan_resume(model, connection, profile, master, JOB_PT, analysis(analysis_data))

    assert result.headline == plan_data["headline"]
    system = model.calls[0]["system"]
    assert [block.cache for block in system] == [False, True]
    assert 'lang="pt-BR"' in system[1].text
    assert JOB_PT not in system[0].text + system[1].text  # the job stays out of the prefix
    assert "Kafka" in model.calls[0]["messages"][0]["content"]


def test_invalid_plan_gets_one_retry_with_the_errors(setup, fake_model, analysis_data, plan_data):
    profile, master, connection = setup
    bad = {**plan_data, "keep": [{"item": "s9.e9", "bullets": []}]}
    model = fake_model([bad, plan_data])

    reported = []

    result = plan_resume(model, connection, profile, master, JOB_PT, analysis(analysis_data),
                         on_retry=reported.append)

    assert result == plan(plan_data)
    assert "'s9.e9' não existe" in reported[0][0]
    retry = model.calls[1]["messages"]
    assert [message["role"] for message in retry] == ["user", "assistant", "user"]
    assert "'s9.e9' não existe" in retry[2]["content"]


def test_plan_still_invalid_after_retry_is_an_error(setup, fake_model, analysis_data, plan_data):
    profile, master, connection = setup
    bad = {**plan_data, "summary": "Mais de 99 projetos."}
    model = fake_model([bad, bad, bad])

    with pytest.raises(TailorError, match="continuou inválido"):
        plan_resume(model, connection, profile, master, JOB_PT, analysis(analysis_data))
    assert len(model.calls) == 3


def test_too_long_pitch_says_how_much_to_cut(plan_data, example):
    errors = validate_plan(example, Plan.model_validate({**plan_data, "pitch": "x" * 1548}))

    assert any("corte pelo menos 48" in error for error in errors), errors


def test_answer_outside_the_schema_is_an_error(setup, fake_model, analysis_data):
    profile, master, connection = setup
    model = fake_model([{**analysis_data, "match": "talvez"}])

    with pytest.raises(AnalysisError, match="não segue o schema"):
        analyze_job(model, connection, profile, master, JOB_PT)


def test_master_language_comes_from_meta(example):
    master = Master(Path("cv.yaml"), replace(example, meta=Meta("t", "a", lang="en-US")))

    assert master.language == "en"
