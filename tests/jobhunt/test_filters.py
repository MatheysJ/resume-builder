import pytest

from jobhunt.db import NO_DESCRIPTION, Posting
from jobhunt.filters import (
    Duplicate,
    discard_reason,
    monthly_salary,
    seniorities,
    work_models,
)
from jobhunt.profile import Filters


def job(title="Desenvolvedor Full Stack", **fields) -> Posting:
    fields.setdefault("description", "Vaga para o time de produto.")
    return Posting(site="linkedin", external_id="1", url="https://x", title=title, **fields)


PROFILE = Filters(
    seniority=("mid", "senior"),
    work_model=("remote", "hybrid"),
    min_salary=12000,
    pj_factor=1.4,
    exclude_companies=("Empresa Ruim",),
    exclude_terms=("estágio", "php"),
)


@pytest.mark.parametrize(
    ("title", "levels"),
    [
        ("Desenvolvedor Full Stack Sênior", {"senior"}),
        ("Dev Java Pleno/Sênior", {"mid", "senior"}),
        ("Desenvolvedor Java PL", {"mid"}),
        ("Analista PL/SQL", set()),  # PL/SQL is a language, not "pleno"
        ("Software Engineer Sr.", {"senior"}),
        ("Ssr. Full Stack Developer", {"mid"}),
        ("Desenvolvedor Júnior", {"junior"}),
        ("Estágio em Desenvolvimento", {"intern"}),
        ("Tech Lead Java", {"lead"}),
        ("Staff Software Engineer", {"staff"}),
        ("Engenheiro de Software", set()),
    ],
)
def test_seniority_from_the_title(title, levels):
    assert seniorities(title) == levels


def test_work_models_come_from_text_and_the_remote_flag():
    assert work_models(job(location="São Paulo, SP", description="Modelo híbrido")) == {"hybrid"}
    assert work_models(job(is_remote=True)) == {"remote"}
    assert work_models(job(description="Trabalho presencial ou remoto")) == {"onsite", "remote"}
    assert work_models(job()) == set()


def test_monthly_salary_normalizes_interval_and_pj():
    assert monthly_salary(job(salary_max=180000, salary_currency="BRL",
                              salary_interval="yearly"), 1.4) == 15000
    assert monthly_salary(job(salary_min=14000, salary_currency="BRL",
                              salary_interval="monthly", job_type="contract"), 1.4) == 10000
    assert monthly_salary(job(title="Dev Java PJ", salary_max=14000, salary_currency="BRL",
                              salary_interval="monthly"), 1.4) == 10000
    # Another currency or no interval: nothing to compare with.
    assert monthly_salary(job(salary_max=5000, salary_currency="USD",
                              salary_interval="monthly"), 1.4) is None
    assert monthly_salary(job(salary_max=5000, salary_currency="BRL"), 1.4) is None
    assert monthly_salary(job(), 1.4) is None


@pytest.mark.parametrize(
    ("posting", "reason"),
    [
        (job(), None),
        (job("Desenvolvedor Full Stack Sênior", is_remote=True), None),
        (job("Dev Pleno/Júnior"), None),  # one of the levels fits
        (job("Desenvolvedor Júnior"), "senioridade fora do perfil: júnior"),
        (job("Estágio em Desenvolvimento"), "termo excluído no título: estágio"),
        (job("Desenvolvedor PHP Pleno"), "termo excluído no título: php"),
        (job("Desenvolvedor PHPUnit"), None),  # whole words only
        (job(company="Empresa Ruim Ltda."), "empresa excluída: Empresa Ruim"),
        (job(description="Atuação 100% presencial em Curitiba"),
         "modelo de trabalho fora do perfil: presencial"),
        (job(salary_max=8000, salary_currency="BRL", salary_interval="monthly"),
         "salário publicado abaixo do mínimo: R$ 8.000/mês (mínimo R$ 12.000)"),
        (job(salary_max=15000, salary_currency="BRL", salary_interval="monthly"), None),
    ],
)
def test_discard_reasons(posting, reason):
    assert discard_reason(posting, PROFILE) == reason


def test_job_without_description_waits_for_the_next_search():
    assert discard_reason(job(description=""), PROFILE) == NO_DESCRIPTION
    assert discard_reason(job(description="  "), Filters()) == NO_DESCRIPTION


def test_duplicate_comes_first():
    reason = discard_reason(job(), PROFILE, duplicate=Duplicate(job_id=7, site="indeed"))

    assert reason == "duplicada da vaga #7 (indeed)"


def test_empty_profile_filters_nothing():
    assert discard_reason(job("Estagiário PHP", description="presencial"), Filters()) is None


NEAR = Filters(work_model=("remote", "hybrid"), locations=("Campinas", "São Paulo"))


@pytest.mark.parametrize(
    ("posting", "reason"),
    [
        (job(location="Cochabamba, Bolivia"), "sem trabalho remoto e fora de Campinas, São Paulo"),
        (job(location="Cochabamba, Bolivia", description="Trabajo 100% remoto"), None),
        (job(location="Manaus, Brazil", is_remote=True), None),
        (job(location="Indaiatuba, São Paulo, Brazil"), None),  # the state counts as a place
        (job(location="Campinas, SP", description="Modelo híbrido"), None),
        (job(location="Recife, PE", description="Modelo híbrido"),
         "sem trabalho remoto e fora de Campinas, São Paulo"),
        (job(title="Dev Java - Campinas", location="Brazil"), None),  # the place in the title
        (job(), None),  # no location: nothing to judge
    ],
)
def test_jobs_without_remote_work_must_be_near(posting, reason):
    assert discard_reason(posting, NEAR) == reason


def test_job_in_a_language_without_master_is_discarded():
    spanish = job("Desarrollador Fullstack", description="Buscamos una persona con experiencia "
                  "en Java y React para el equipo de desarrollo.")
    english = job("Full Stack Engineer", description="We are looking for an engineer with "
                  "experience in Java to join our team.")

    assert discard_reason(spanish, Filters(), languages={"pt", "en"}) == (
        "idioma sem currículo mestre: espanhol"
    )
    assert discard_reason(english, Filters(), languages={"pt", "en"}) is None
    assert discard_reason(english, Filters(), languages={"pt"}) == (
        "idioma sem currículo mestre: inglês"
    )
    assert discard_reason(spanish, Filters()) is None  # no languages given: no rule
