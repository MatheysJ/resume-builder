"""LinkedIn, Indeed and Glassdoor through JobSpy (python-jobspy, unofficial).

No other module knows JobSpy: `search` returns `Posting`s, and the conversion
from JobSpy records is a pure function tested against a saved response.

Where each site searches, as measured with JobSpy 1.5.0 (nov/2026):
- LinkedIn takes a free-text location, so a region such as "Latin America"
  works; its `is_remote` is often False even for remote jobs, which is why the
  filters also read the text.
- Indeed and Glassdoor search one country at a time (`country_indeed`); a
  region as location makes Glassdoor return nothing without an error, so they
  get no location and search the whole country of each `search.countries`.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from jobhunt.db import Posting
from jobhunt.profile import Search

SITES = ("linkedin", "indeed", "glassdoor")
COUNTRY_SITES = ("indeed", "glassdoor")

Scrape = Callable[..., Any]  # jobspy.scrape_jobs: keyword arguments → DataFrame


class SourceError(ValueError):
    pass


@dataclass
class SearchResult:
    postings: list[Posting] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # in Portuguese, one per failed call
    calls: int = 0


def _clean(value: Any) -> Any:
    if isinstance(value, float) and math.isnan(value):
        return None
    return value


def _text(value: Any) -> str:
    value = _clean(value)
    return "" if value is None else str(value).strip()


def _number(value: Any) -> float | None:
    value = _clean(value)
    return None if value is None else float(value)


def to_posting(record: dict[str, Any]) -> Posting | None:
    """One JobSpy record as a Posting; None when it lacks what a job needs."""
    external_id, url, title = _text(record.get("id")), _text(record.get("job_url")), _text(
        record.get("title")
    )
    site = _text(record.get("site"))
    if not (external_id and url and title and site):
        return None
    job_type = _clean(record.get("job_type"))
    if isinstance(job_type, (list, tuple)):
        job_type = ", ".join(str(item) for item in job_type)
    posted = _text(record.get("date_posted"))
    is_remote = _clean(record.get("is_remote"))
    return Posting(
        site=site,
        external_id=external_id,
        url=url,
        title=title,
        company=_text(record.get("company")),
        location=_text(record.get("location")),
        description=_text(record.get("description")),
        salary_min=_number(record.get("min_amount")),
        salary_max=_number(record.get("max_amount")),
        salary_currency=_text(record.get("currency")) or None,
        salary_interval=_text(record.get("interval")) or None,
        salary_source=_text(record.get("salary_source")) or None,
        is_remote=None if is_remote is None else bool(is_remote),
        job_type=_text(job_type) or None,
        posted_at=posted[:10] or None,
    )


def to_postings(records: Iterable[dict[str, Any]]) -> list[Posting]:
    postings = (to_posting(record) for record in records)
    return [posting for posting in postings if posting is not None]


def records(frame: Any) -> list[dict[str, Any]]:
    """A JobSpy DataFrame as plain JSON records (NaN → None, dates → ISO text)."""
    return json.loads(frame.to_json(orient="records", date_format="iso", force_ascii=False))


def _country(name: str) -> str:
    from jobspy.model import Country

    valid = sorted(country.name.lower() for country in Country)
    key = name.strip().lower().replace(" ", "")
    if key not in valid:
        raise SourceError(
            f"search.countries: país desconhecido {name!r} para Indeed e Glassdoor; "
            f"use um de: {', '.join(valid)}"
        )
    return key


def _calls(config: Search, sites: Sequence[str], terms: Sequence[str]) -> list[dict[str, Any]]:
    """Every scrape_jobs call to make: one per term for LinkedIn, one per term and
    country for Indeed and Glassdoor together."""
    calls = []
    country_sites = [site for site in sites if site in COUNTRY_SITES]
    countries = [_country(name) for name in config.countries] if country_sites else []
    for term in terms:
        if "linkedin" in sites:
            calls.append({"site_name": ["linkedin"], "search_term": term,
                          "location": config.location or None})
        for country in countries:
            calls.append({"site_name": country_sites, "search_term": term,
                          "country_indeed": country})
    return calls


def search(
    config: Search,
    *,
    sites: Sequence[str] | None = None,
    terms: Sequence[str] | None = None,
    limit: int | None = None,
    scrape: Scrape | None = None,
    pause: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
) -> SearchResult:
    """Run every term on every site of the profile (or the given overrides).
    A failed call is reported in `problems` and the others go on."""
    if scrape is None:
        from jobspy import scrape_jobs as scrape

    # JobSpy logs each failure itself; they are reported once, in `problems`.
    logging.getLogger("jobspy").setLevel(logging.CRITICAL)
    wanted = [site for site in (sites or config.sites) if site in SITES]
    result = SearchResult()
    blocked: set[str] = set()
    for i, call in enumerate(_calls(config, wanted, terms or config.terms)):
        call = {**call, "site_name": [s for s in call["site_name"] if s not in blocked]}
        if not call["site_name"]:
            continue
        if i:
            sleep(pause)  # spaced calls: fewer 429s from the sites
        where = f"{'/'.join(call['site_name'])} · {call['search_term']!r}"
        if "country_indeed" in call:
            where += f" · {call['country_indeed']}"
        result.calls += 1
        try:
            frame = scrape(
                **call,
                results_wanted=limit or config.results_per_term,
                hours_old=config.hours_old,
                fetch_description=True,
                description_format="markdown",
                verbose=None,  # None: JobSpy keeps the level set above
            )
        except Exception as error:  # an unofficial scraper fails in many ways
            result.problems.append(f"{where}: {type(error).__name__}: {error}")
            continue
        for site, message in (getattr(frame, "attrs", {}).get("errors") or {}).items():
            result.problems.append(f"{site} · {call['search_term']!r}: {message}")
            if "429" in str(message):
                # Insisting after a block makes it longer: skip the site for this run.
                blocked.add(site)
                result.problems.append(
                    f"{site}: bloqueado temporariamente (429); as próximas buscas nele "
                    "foram puladas. Tente mais tarde ou reduza search.results_per_term"
                )
        result.postings.extend(to_postings(records(frame)))
    return result
