import json
import urllib.error
from datetime import UTC, datetime
from pathlib import Path

from jobhunt.filters import discard_reason, work_models
from jobhunt.profile import Filters, Search
from jobhunt.sources import gupy

# A saved Gupy response (nov/2026), trimmed. The first two jobs are real; the third
# keeps the real title, company and remote model of the listing, with a short
# description, contract type and dates written for the test.
DATA = json.loads((Path(__file__).parent / "fixtures" / "gupy_jobs.json").read_text(
    encoding="utf-8"))
NOW = datetime(2026, 11, 27, 12, tzinfo=UTC)
URL = "https://busca.example.test/jobs"  # the real address lives in .env, outside Git


def test_records_become_postings():
    first, second, third = gupy.to_postings(DATA["data"])

    assert first.site == "gupy" and first.external_id == "12844862"
    assert first.url == ("https://araguaia.gupy.io/job/"
                         "eyJqb2JJZCI6MTI4NDQ4NjIsInNvdXJjZSI6Imd1cHlfcG9ydGFsIn0=")
    assert first.company == "Araguaia"
    assert first.location == "Anápolis, Goiás · presencial"
    assert first.is_remote is False and first.job_type == "fulltime"
    assert first.posted_at == "2026-11-25"
    assert "&nbsp;" not in first.description and "45 anos" in first.description
    assert "\n\nRequisitos e qualificações\n" in first.description
    assert third.location == "remoto" and third.is_remote is True
    assert (first.work_model, third.work_model) == ("onsite", "remote")
    assert third.job_type == "contract"  # PJ


def test_the_work_model_reaches_the_filters():
    first, _, third = gupy.to_postings(DATA["data"])

    assert work_models(first) == {"onsite"}
    assert discard_reason(first, Filters(work_model=("remote", "hybrid"))) == (
        "modelo de trabalho fora do perfil: presencial"
    )
    assert discard_reason(third, Filters(work_model=("remote",))) is None


def test_the_stated_model_wins_over_the_text():
    first = gupy.to_postings(DATA["data"])[0]
    benefit = first.__class__(**{**first.__dict__,
                                 "description": first.description + "\nAuxílio home office"})

    assert work_models(benefit) == {"onsite"}  # the text alone would say remote too


def test_incomplete_records_are_skipped():
    assert gupy.to_posting({"id": 1, "name": "Dev"}) is None
    assert gupy.to_posting({"id": 1, "name": "Dev", "jobUrl": "https://x"}).location == ""


def config(**changes):
    values = {"terms": ["full stack", "java"], "hours_old": 72, "results_per_term": 10}
    return Search(**{**values, **changes})


def test_one_request_per_term_keeping_recent_jobs():
    urls = []

    def fetch(url):
        urls.append(url)
        return DATA

    result = gupy.search(config(), fetch=fetch, url=URL, sleep=lambda seconds: None, now=NOW)

    assert len(urls) == 2 and result.calls == 2
    assert urls[0] == f"{URL}?jobName=full+stack&limit=10&offset=0"
    # 72 hours before NOW: the job of 19/11 is out, the others stay (twice, one per term).
    assert [p.external_id for p in result.postings] == ["12844862", "12891479"] * 2


def test_failures_are_reported_and_the_rest_goes_on():
    answers = [urllib.error.HTTPError("u", 404, "Not Found", None, None), {"erro": 1}, DATA]

    def fetch(url):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    result = gupy.search(config(terms=["a", "b", "c"]), fetch=fetch, url=URL,
                         sleep=lambda seconds: None, now=NOW, limit=99)

    assert result.problems == [
        "gupy · 'a': HTTP 404; confira JOBHUNT_GUPY_SEARCH_URL",
        "gupy · 'b': resposta sem a lista `data`; confira JOBHUNT_GUPY_SEARCH_URL",
    ]
    assert len(result.postings) == 2


def test_the_address_comes_from_the_environment(monkeypatch):
    urls = []
    monkeypatch.setenv("JOBHUNT_GUPY_SEARCH_URL", URL)

    gupy.search(config(terms=["java"]), fetch=lambda url: urls.append(url) or DATA, now=NOW)
    assert urls[0].startswith(f"{URL}?")

    monkeypatch.delenv("JOBHUNT_GUPY_SEARCH_URL")
    result = gupy.search(config(), fetch=lambda url: 1 / 0, now=NOW)
    assert result.postings == [] and result.calls == 1
    assert result.problems == ["gupy: defina JOBHUNT_GUPY_SEARCH_URL no .env (fora do Git) "
                               "para buscar na Gupy; os outros sites seguem normalmente"]


def test_gupy_uses_its_own_terms():
    urls = []
    gupy.search(config(site_terms={"gupy": ["desenvolvedor java"]}), url=URL,
                fetch=lambda url: urls.append(url) or DATA, now=NOW)

    assert len(urls) == 1 and "jobName=desenvolvedor+java" in urls[0]
