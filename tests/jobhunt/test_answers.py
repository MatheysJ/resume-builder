from contextlib import closing

import pytest

from jobhunt import db
from jobhunt.answers import (
    Context,
    Field,
    Resolution,
    choose,
    from_saved,
    resolve,
    resolve_known,
    saved_pairs,
)
from jobhunt.master import Master
from jobhunt.profile import load_profile


@pytest.fixture
def context(data_dir, example):
    profile = load_profile(data_dir / "profile.yaml")
    return Context(profile=profile, master=Master(data_dir / "master.yaml", example),
                   company="Fintech Exemplo", job_title="Engenheira Back-end",
                   saved=saved_pairs(profile, []), pdf_path="out/cv.pdf")


def known(context, label, kind="text", options=()):
    return resolve_known(Field(label, kind, tuple(options)), context)


@pytest.mark.parametrize(
    ("options", "wanted", "chosen"),
    [
        (("Sim", "Não"), "Não", "Não"),
        (("Yes", "No"), "não", "No"),
        (("Selecione uma opção", "Sim, tenho", "Não tenho"), "sim", "Sim, tenho"),
        (("Iniciante", "Intermediário", "Avançado"), "avançado", "Avançado"),
        (("A", "B"), "C", None),
    ],
)
def test_choose_an_option(options, wanted, chosen):
    assert choose(options, wanted) == chosen


@pytest.mark.parametrize(
    ("label", "value"),
    [
        ("E-mail", "ana.souza@example.com"),
        ("Endereço de e-mail", "ana.souza@example.com"),
        ("Telefone celular", "+55 11 90000-0000"),
        ("First name", "Ana"),
        ("Sobrenome", "Souza"),
        ("Nome completo", "Ana Souza"),
        ("Cidade", "São Paulo, SP"),
        ("Perfil do LinkedIn", "https://www.linkedin.com/in/ana-souza-exemplo"),
        ("GitHub", "https://github.com/ana-souza-exemplo"),
    ],
)
def test_personal_data_comes_from_the_master(context, label, value):
    assert known(context, label) == Resolution(value, "resume", "dado do currículo mestre")


@pytest.mark.parametrize("label", [
    "Qual o nome da sua escola?",
    "Are you willing to relocate to our location?",
    "Como soube da vaga (LinkedIn, Indeed, indicação)?",
])
def test_questions_that_only_mention_a_datum_are_not_personal_data(context, label):
    assert known(context, label).origin != "resume"


def test_a_missing_personal_datum_is_left_for_you(context):
    assert known(context, "Portfolio").note == "o currículo mestre não tem esse dado"


def test_years_of_experience_by_rule(context):
    found = known(context, "Quantos anos de experiência você tem com Java?", "number")
    assert (found.value, found.origin) == ("6", "rule")
    assert known(context, "How many years of work experience do you have with JVM?").value == "6"
    options = known(context, "Quantos anos de experiência com AWS?", "select", ("3", "4", "5"))
    assert options.value == "4"
    assert known(context, "Quantos anos de experiência com Rust?").note == "pergunta nova"


def test_worked_here_by_rule(context):
    question = "Você já trabalhou na empresa anteriormente?"
    assert known(context, question, "radio", ("Sim", "Não")).value == "Não"

    former = Context(**{**context.__dict__, "company": "Varejo Digital"})
    found = resolve_known(Field(question, "radio", ("Sim", "Não")), former)
    assert found.value is None and "Varejo Digital Ltda." in found.note


def test_saved_answers_exact_and_similar(context):
    assert known(context, "Qual a sua pretensão salarial?").value == "14000"
    assert known(context, "Qual é a sua pretensão salarial?").origin == "saved"  # ≥ 0.9
    assert known(context, "Qual a sua pretensão para PJ?").note == "pergunta nova"
    assert from_saved(Field("Disponibilidade", "text"), []) is None


def test_only_confirmed_model_answers_are_reused(context):
    stored = [db.SavedAnswer("Possui CNH?", "Sim", "model", reviewed=False),
              db.SavedAnswer("Aceita viajar?", "Não", "you", reviewed=True)]
    pairs = saved_pairs(context.profile, stored)

    assert ("Aceita viajar?", "Não") in pairs
    assert ("Possui CNH?", "Sim") not in pairs


def test_answer_outside_the_options_is_not_used(context):
    found = known(context, "Qual a sua disponibilidade para início?", "select",
                  ("Imediata", "15 dias"))
    assert found.value is None and "não está entre as opções" in found.note


def test_file_field_gets_the_tailored_pdf(context):
    assert known(context, "Currículo", "file").value == "out/cv.pdf"
    no_pdf = Context(**{**context.__dict__, "pdf_path": None})
    assert resolve_known(Field("Currículo", "file"), no_pdf).value is None


def test_new_question_goes_to_the_model_and_waits_for_review(context, data_dir, fake_model):
    model = fake_model([{"answer": "sim", "confident": True}])
    field = Field("Possui experiência com mensageria?", "radio", ("Sim", "Não"))
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        found = resolve(field, context, llm=model, connection=connection)

        assert (found.value, found.origin) == ("Sim", "model")
        (stored,) = db.saved_answers(connection)
        assert (stored.answer, stored.origin, stored.reviewed) == ("Sim", "model", False)
        assert "<options>\n- Sim\n- Não\n</options>" in model.calls[0]["messages"][0]["content"]

        (answer_id, _, _), = db.unreviewed_answers(connection)
        assert db.review_answer(connection, answer_id, "Não")
        (stored,) = db.saved_answers(connection)
        assert (stored.answer, stored.origin, stored.reviewed) == ("Não", "you", True)


def test_the_model_may_decline(context, data_dir, fake_model):
    model = fake_model([{"answer": "", "confident": False}])
    with closing(db.connect(data_dir / "jobhunt.db")) as connection:
        found = resolve(Field("Pretensão para PJ?", "text"), context, llm=model,
                        connection=connection)
        assert found.value is None and "não soube" in found.note
        assert db.saved_answers(connection) == []


def test_known_answers_never_call_the_model(context, fake_model):
    model = fake_model([])
    assert resolve(Field("E-mail", "text"), context, llm=model).value
    assert model.calls == []


PITCH = "Sou engenheira de software com 6 anos em pagamentos."


@pytest.mark.parametrize("label", [
    "Fale um pouco sobre você", "Por que você quer trabalhar conosco?",
    "Carta de apresentação", "Tell us about yourself", "Cover letter",
])
def test_free_text_about_you_gets_the_application_text(context, label):
    with_pitch = Context(**{**context.__dict__, "pitch": PITCH})

    found = resolve_known(Field(label, "textarea"), with_pitch)

    assert (found.value, found.origin) == (PITCH, "resume")


def test_application_text_respects_the_field_limit(context):
    with_pitch = Context(**{**context.__dict__, "pitch": PITCH})

    found = resolve_known(Field("Fale sobre você", "textarea", max_length=20), with_pitch)

    assert found.value is None and "aceita 20" in found.note
    assert resolve_known(Field("Fale sobre você", "textarea"), context).note.startswith(
        "não há texto da candidatura")
    assert resolve_known(Field("Sobre você: possui CNH?", "radio", ("Sim", "Não")),
                         with_pitch).origin != "resume"  # only free-text fields
