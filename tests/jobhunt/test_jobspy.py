import json
from pathlib import Path

import pytest

from jobhunt.profile import Search
from jobhunt.sources import jobspy
from jobhunt.sources.jobspy import SourceError, to_posting, to_postings

# Invented jobs in the format JobSpy 1.5.0 returns (LinkedIn, Glassdoor and Indeed).
RECORDS = json.loads(
    (Path(__file__).parent / "fixtures" / "jobspy_records.json").read_text(encoding="utf-8")
)


class FakeFrame:
    """The two things the adapter uses from a JobSpy DataFrame."""

    def __init__(self, records, errors=None):
        self._records = records
        self.attrs = {"errors": errors or {}, "warnings": {}}

    def to_json(self, **options):
        return json.dumps(self._records)


class FakeScrape:
    def __init__(self, *frames):
        self.frames = list(frames)
        self.calls = []

    def __call__(self, **arguments):
        self.calls.append(arguments)
        frame = self.frames.pop(0)
        if isinstance(frame, Exception):
            raise frame
        return frame


def by_site(site):
    return [record for record in RECORDS if record["site"] == site]


def test_records_become_postings():
    postings = to_postings(RECORDS)

    assert len(postings) == len(RECORDS)
    glassdoor = next(p for p in postings if p.site == "glassdoor")
    assert glassdoor.external_id.startswith("gd-")
    assert (glassdoor.salary_min, glassdoor.salary_currency, glassdoor.salary_interval) == (
        12345.67, "BRL", "monthly"
    )
    assert glassdoor.salary_source == "direct_data"
    assert glassdoor.posted_at == "2026-11-26"
    linkedin = next(p for p in postings if p.site == "linkedin")
    assert linkedin.salary_min is None and linkedin.is_remote is False
    assert linkedin.description and linkedin.company
    indeed = [p for p in postings if p.site == "indeed"]
    assert indeed[0].is_remote is True and indeed[1].job_type is None


def test_incomplete_records_are_skipped():
    assert to_posting({"site": "linkedin", "id": "li-1", "title": "x"}) is None  # no url
    assert to_posting({**RECORDS[0], "title": None}) is None
    assert to_posting({**RECORDS[0], "job_type": ["fulltime", "contract"]}).job_type == (
        "fulltime, contract"
    )


def search_config(**changes):
    return Search(terms=["java", "react"], location="Latin America", **changes)


def test_linkedin_gets_the_location_and_the_others_the_country():
    scrape = FakeScrape(*[FakeFrame([]) for _ in range(6)])
    pauses = []

    result = jobspy.search(
        search_config(countries=["brazil", "Argentina"]), scrape=scrape, sleep=pauses.append,
        limit=5,
    )

    assert result.calls == 6 and result.problems == []
    first, second, third = scrape.calls[:3]
    assert first["site_name"] == ["linkedin"] and first["location"] == "Latin America"
    assert second["site_name"] == ["indeed", "glassdoor"]
    assert second["country_indeed"] == "brazil" and "location" not in second
    assert third["country_indeed"] == "argentina"
    assert {call["results_wanted"] for call in scrape.calls} == {5}
    assert all(call["fetch_description"] for call in scrape.calls)
    assert len(pauses) == 5  # one between each pair of calls


def test_site_and_term_overrides_and_gupy_is_not_here():
    scrape = FakeScrape(FakeFrame(by_site("glassdoor")))

    result = jobspy.search(
        search_config(sites=["gupy", "glassdoor"]), terms=["java"], scrape=scrape,
        sleep=lambda seconds: None,
    )

    assert [call["site_name"] for call in scrape.calls] == [["glassdoor"]]
    assert [p.site for p in result.postings] == ["glassdoor"]


def test_failures_are_reported_and_the_rest_goes_on():
    scrape = FakeScrape(
        RuntimeError("timeout"),
        FakeFrame(by_site("indeed"), errors={"glassdoor": "location not found"}),
    )

    result = jobspy.search(search_config(sites=["linkedin", "indeed", "glassdoor"]),
                           terms=["java"], scrape=scrape, sleep=lambda seconds: None)

    assert len(result.postings) == 2
    assert result.problems == [
        "linkedin · 'java': RuntimeError: timeout",
        "glassdoor · 'java': location not found",
    ]


def test_a_429_stops_that_site_for_the_rest_of_the_run():
    blocked = FakeFrame([], errors={"linkedin": "response status code 429 (blocked)"})
    scrape = FakeScrape(blocked, FakeFrame(by_site("glassdoor")), FakeFrame([]))

    result = jobspy.search(search_config(sites=["linkedin", "glassdoor"]), scrape=scrape,
                           sleep=lambda seconds: None)

    # linkedin·java (429), glassdoor·java, glassdoor·react; linkedin·react is skipped.
    assert [call["site_name"] for call in scrape.calls] == [["linkedin"], ["glassdoor"],
                                                           ["glassdoor"]]
    assert any("bloqueado temporariamente" in problem for problem in result.problems)


def test_unknown_country_names_the_valid_ones():
    pytest.importorskip("jobspy")
    with pytest.raises(SourceError, match="país desconhecido 'brasil'.*brazil"):
        jobspy.search(search_config(countries=["brasil"], sites=["glassdoor"]),
                      scrape=FakeScrape(), sleep=lambda seconds: None)


def test_site_terms_give_each_site_its_own_terms():
    scrape = FakeScrape(*[FakeFrame([]) for _ in range(5)])
    config = search_config(sites=["linkedin", "indeed", "glassdoor"],
                           site_terms={"glassdoor": ["java"], "indeed": ["java", "node"]})

    jobspy.search(config, scrape=scrape, sleep=lambda seconds: None)

    made = [(call["site_name"], call["search_term"]) for call in scrape.calls]
    assert made == [
        (["linkedin"], "java"),  # the profile terms, interleaved with the others
        (["indeed", "glassdoor"], "java"),  # one call for the term both share
        (["linkedin"], "react"),
        (["indeed"], "node"),
    ]
    scrape = FakeScrape(*[FakeFrame([]) for _ in range(2)])
    jobspy.search(config, terms=["go"], scrape=scrape, sleep=lambda seconds: None)
    assert [c["search_term"] for c in scrape.calls] == ["go", "go"]  # --terms wins
