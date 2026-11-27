import pytest

from jobhunt.analyze import Analysis
from jobhunt.db import Posting
from jobhunt.salary import (
    Estimate,
    SalaryError,
    TableRow,
    describe,
    estimate,
    family,
    from_peers,
    from_table,
    load_table,
    posted,
)


def job(title="Desenvolvedor Full Stack Pleno", **fields) -> Posting:
    return Posting(site="glassdoor", external_id=title, url="u", title=title, **fields)


def analysis(analysis_data, **changes) -> Analysis:
    return Analysis.model_validate({**analysis_data, **changes})


@pytest.mark.parametrize(
    ("title", "name"),
    [
        ("Desenvolvedor Full Stack Pleno", "full stack"),
        ("Fullstack Developer", "full stack"),
        ("Desenvolvedor React Native", "mobile"),
        ("Desenvolvedor FrontEnd React", "front-end"),
        ("Pessoa Desenvolvedora Back-end Java", "back-end"),
        ("Engenheiro de Dados", "dados"),
        ("Consultor de Plataformas Digitais", "outro"),
    ],
)
def test_role_family(title, name):
    assert family(title) == name


def test_posted_range_from_the_site_is_monthly_clt(analysis_data):
    clt = job(salary_min=10000, salary_max=12000, salary_currency="BRL",
              salary_interval="monthly")
    assert posted(clt, None, 1.4) == Estimate(10000, 12000, "BRL", "publicada", "alta")

    pj = job("Dev Java PJ", salary_min=14000, salary_currency="BRL", salary_interval="monthly")
    found = posted(pj, None, 1.4)
    assert (found.low, found.basis) == (10000, "publicada, PJ convertido para CLT")

    yearly = job(salary_max=180000, salary_currency="BRL", salary_interval="yearly")
    assert posted(yearly, None, 1.4).high == 15000


def test_posted_range_from_the_analysis_when_the_site_has_none(analysis_data):
    read = analysis(analysis_data, contract="PJ",
                    salary={"min": 7000, "max": 14000, "currency": "BRL", "period": "month"})
    assert posted(job(), read, 1.4) == Estimate(5000, 10000, "BRL",
                                                "publicada, PJ convertido para CLT", "alta")

    dollars = analysis(analysis_data, salary={"min": 4000, "max": 5000, "currency": "USD",
                                              "period": "month"})
    assert posted(job(), dollars, 1.4) == Estimate(4000, 5000, "USD", "publicada", "alta")
    assert posted(job(), analysis(analysis_data, salary=None), 1.4) is None


def peers(*values, title="Desenvolvedor Full Stack Pleno"):
    return [job(title, salary_min=v, salary_max=v, salary_currency="BRL",
                salary_interval="monthly") for v in values]


def test_median_of_peers_needs_five_of_the_same_family_and_level():
    same = peers(8000, 9000, 10000, 11000, 12000)
    found = from_peers(same, "full stack", "mid", 1.4)

    assert found.basis == "mediana de 5 vagas (full stack, pleno)"
    assert found.confidence == "média"
    assert found.low < 10000 < found.high
    assert from_peers(same[:4], "full stack", "mid", 1.4) is None
    others = peers(5000, 5000, 5000, title="Desenvolvedor Full Stack Sênior")
    assert from_peers(same[:4] + others, "full stack", "mid", 1.4) is None
    assert from_peers(same, "back-end", "mid", 1.4) is None


def test_table(tmp_path):
    path = tmp_path / "salaries.csv"
    path.write_text("family,seniority,min,max,source\n"
                    "full stack,mid,9000,13000,Guia Salarial 2026\n", encoding="utf-8")
    rows = load_table(path)

    assert rows == [TableRow("full stack", "mid", 9000, 13000, "Guia Salarial 2026")]
    assert from_table(rows, "full stack", "mid").basis == "tabela (Guia Salarial 2026)"
    assert from_table(rows, "full stack", "senior") is None
    assert load_table(tmp_path / "nao-existe.csv") == []

    path.write_text("cargo,min\n", encoding="utf-8")
    with pytest.raises(SalaryError, match="as colunas devem ser"):
        load_table(path)
    path.write_text("family,seniority,min,max,source\nfull stack,mid,muito,1,x\n",
                    encoding="utf-8")
    with pytest.raises(SalaryError, match="linha 2"):
        load_table(path)


def test_estimate_falls_back_in_order(analysis_data):
    mid = analysis(analysis_data, seniority="mid", salary=None)
    table = [TableRow("full stack", "mid", 9000, 13000, "Guia")]
    no_salary = job()

    assert estimate(no_salary, mid, peers=peers(8000, 9000, 10000, 11000, 12000),
                    table=table).confidence == "média"
    assert estimate(no_salary, mid, table=table).confidence == "baixa"
    assert estimate(no_salary, mid) is None
    published = job(salary_min=10000, salary_currency="BRL", salary_interval="monthly")
    assert estimate(published, mid, table=table).confidence == "alta"
    # Without an analysis, the seniority comes from the title.
    assert estimate(no_salary, None, table=table).basis == "tabela (Guia)"


def test_describe():
    assert describe(None) == "sem estimativa"
    assert describe(Estimate(10000, 12500, "BRL", "publicada", "alta")) == (
        "R$ 10.000–12.500/mês CLT (publicada; confiança alta)"
    )
    assert describe(Estimate(4000, 4000, "USD", "publicada", "alta")) == (
        "USD 4.000/mês (publicada; confiança alta)"
    )
    assert describe(Estimate(None, 9000, "BRL", "publicada", "alta")).startswith("R$ 9.000/mês")
