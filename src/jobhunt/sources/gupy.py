"""Gupy: one request per search term to the address in JOBHUNT_GUPY_SEARCH_URL.

The address is set in `.env`, outside Git. Each result already carries the
description, the work model, the place and the contract type, so no job page
is opened. Requests are anonymous (no login, no cookies, nothing about the
user in the headers) and few: one per term, spaced, for personal use (§5.1).
"""

from __future__ import annotations

import html
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from jobhunt.db import Posting
from jobhunt.profile import Search
from jobhunt.sources import SearchResult

URL_VARIABLE = "JOBHUNT_GUPY_SEARCH_URL"
MAX_PER_TERM = 50

_WORKPLACE = {"remote": "remoto", "hybrid": "híbrido", "on-site": "presencial"}
_WORK_MODEL = {"remote": "remote", "hybrid": "hybrid", "on-site": "onsite"}
_CONTRACT = {
    "vacancy_type_effective": "fulltime",  # CLT
    "vacancy_type_legal_entity": "contract",  # PJ
    "vacancy_type_internship": "internship",
    "vacancy_type_temporary": "temporary",
    "vacancy_type_apprentice": "apprentice",
}

Fetch = Callable[[str], Any]  # URL → parsed JSON


def fetch_json(url: str) -> Any:
    # Anonymous: no cookies, no credentials and nothing identifying in the headers.
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"}
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _description(raw: str) -> str:
    """Gupy sends text with HTML entities and glued section titles; clean it a little."""
    text = html.unescape(raw).replace(" ", " ")
    for title in ("Responsabilidades e atribuições", "Requisitos e qualificações",
                  "Informações adicionais"):
        text = text.replace(title, f"\n\n{title}\n")
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(lines).strip()


def to_posting(record: dict[str, Any]) -> Posting | None:
    job_id, title, url = _text(record.get("id")), _text(record.get("name")), _text(
        record.get("jobUrl")
    )
    if not (job_id and title and url):
        return None
    url = url.split("?", 1)[0]  # drop the tracking query (jobBoardSource)
    workplace = _text(record.get("workplaceType"))
    place = ", ".join(part for part in (_text(record.get("city")), _text(record.get("state")))
                      if part)
    # The work model goes into the location, as Glassdoor does ("Trabalho remoto"),
    # so the filters read it like any other site.
    location = " · ".join(part for part in (place, _WORKPLACE.get(workplace, "")) if part)
    return Posting(
        site="gupy",
        external_id=job_id,
        url=url,
        title=title,
        company=_text(record.get("careerPageName")),
        location=location,
        description=_description(_text(record.get("description"))),
        is_remote=True if workplace == "remote" else (False if workplace else None),
        job_type=_CONTRACT.get(_text(record.get("type"))),
        posted_at=_text(record.get("publishedDate"))[:10] or None,
        work_model=_WORK_MODEL.get(workplace),
    )


def to_postings(records: Iterable[dict[str, Any]]) -> list[Posting]:
    postings = (to_posting(record) for record in records)
    return [posting for posting in postings if posting is not None]


def _recent(record: dict[str, Any], hours: int, now: datetime) -> bool:
    published = _text(record.get("publishedDate"))
    if not published:
        return True
    try:
        moment = datetime.fromisoformat(published.replace("Z", "+00:00"))
    except ValueError:
        return True
    return now - moment <= timedelta(hours=hours)


def search(
    config: Search,
    *,
    terms: Sequence[str] | None = None,
    limit: int | None = None,
    fetch: Fetch = fetch_json,
    url: str | None = None,
    pause: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
) -> SearchResult:
    """One request per term (up to MAX_PER_TERM jobs), keeping those published in the
    last `hours_old` hours, as the other sites do."""
    now = now or datetime.now(UTC)
    wanted = min(limit or config.results_per_term, MAX_PER_TERM)
    result = SearchResult()
    url = url or os.environ.get(URL_VARIABLE, "").strip()
    if not url:
        result.calls += 1
        result.problems.append(f"gupy: defina {URL_VARIABLE} no .env (fora do Git) para "
                               "buscar na Gupy; os outros sites seguem normalmente")
        return result
    for i, term in enumerate(terms or config.terms_for("gupy")):
        if i:
            sleep(pause)
        query = urllib.parse.urlencode({"jobName": term, "limit": wanted, "offset": 0})
        result.calls += 1
        try:
            data = fetch(f"{url}?{query}")
        except urllib.error.HTTPError as error:
            hint = f"; confira {URL_VARIABLE}" if error.code == 404 else ""
            result.problems.append(f"gupy · {term!r}: HTTP {error.code}{hint}")
            continue
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            result.problems.append(f"gupy · {term!r}: {error}")
            continue
        records = data.get("data") if isinstance(data, dict) else None
        if not isinstance(records, list):
            result.problems.append(f"gupy · {term!r}: resposta sem a lista `data`; "
                                   f"confira {URL_VARIABLE}")
            continue
        recent = [r for r in records if _recent(r, config.hours_old, now)]
        result.postings.extend(to_postings(recent))
    return result
