"""Salary estimate without the model (§5.4), in this order until one is found:

1. the range the posting publishes (from the site or from the analysis): high confidence;
2. the median of stored jobs with a published range and the same role family and
   seniority, when there are at least MIN_PEERS: medium confidence;
3. a reference table in data/salaries.csv: low confidence;
4. nothing: "sem estimativa". The model is never asked to guess a salary.

Everything is a monthly CLT equivalent: PJ ranges are divided by `pj_factor`.
Only BRL values are compared with each other; a range in another currency is
shown as published.
"""

from __future__ import annotations

import csv
import re
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from jobhunt.analyze import Analysis
from jobhunt.db import Posting
from jobhunt.filters import is_pj, monthly_range, seniorities
from jobhunt.text import normalize

MIN_PEERS = 5
TABLE_COLUMNS = ("family", "seniority", "min", "max", "source")

# Role families, matched against `normalize(title)` in this order (mobile before
# front-end, because "React Native" is mobile).
_FAMILIES = (
    ("full stack", re.compile(r"\b(full ?stack|fullstack)\b")),
    ("mobile", re.compile(r"\b(mobile|android|ios|react native|flutter)\b")),
    ("dados", re.compile(r"\b(dados|data|bi|analytics)\b")),
    ("front-end", re.compile(r"\b(front ?end|frontend|react|angular|vue)\b")),
    ("back-end", re.compile(r"\b(back ?end|backend|java|node|net|python|golang|kotlin)\b")),
)
_PERIODS = {"month": "monthly", "year": "yearly", "hour": "hourly"}
_SENIORITY_NAMES = {
    "intern": "estágio", "junior": "júnior", "mid": "pleno", "senior": "sênior",
    "staff": "staff", "lead": "liderança",
}


class SalaryError(ValueError):
    pass


@dataclass(frozen=True)
class Estimate:
    low: float | None
    high: float | None
    currency: str
    basis: str  # where it came from, in Portuguese
    confidence: str  # alta, média, baixa


@dataclass(frozen=True)
class TableRow:
    family: str
    seniority: str
    low: float
    high: float
    source: str


def family(title: str) -> str:
    text = normalize(title)
    for name, pattern in _FAMILIES:
        if pattern.search(text):
            return name
    return "outro"


def posted(posting: Posting, analysis: Analysis | None, pj_factor: float) -> Estimate | None:
    """The range the job publishes: the site's fields first, then what the analysis read."""
    if posting.salary_min or posting.salary_max:
        low, high, interval = posting.salary_min, posting.salary_max, posting.salary_interval
        currency = (posting.salary_currency or "BRL").upper()
    elif analysis is not None and analysis.salary is not None:
        salary = analysis.salary
        low, high, interval = salary.min, salary.max, _PERIODS.get(salary.period or "")
        currency = (salary.currency or "BRL").upper()
    else:
        return None
    # The PJ conversion only makes sense against a CLT reference in BRL.
    pj = currency == "BRL" and is_pj(posting, analysis.contract if analysis else None)
    found = monthly_range(low, high, interval, pj=pj, pj_factor=pj_factor)
    if found is None:
        return None
    basis = "publicada" + (", PJ convertido para CLT" if pj else "")
    return Estimate(found[0], found[1], currency, basis, "alta")


def from_peers(
    peers: Iterable[Posting], role: str, seniority: str | None, pj_factor: float,
    *, min_count: int = MIN_PEERS,
) -> Estimate | None:
    """Median of the monthly BRL midpoints of stored jobs of the same family and seniority."""
    values = []
    for peer in peers:
        if (peer.salary_currency or "").upper() != "BRL" or family(peer.title) != role:
            continue
        if seniority is not None and seniorities(peer.title) != {seniority}:
            continue
        found = monthly_range(peer.salary_min, peer.salary_max, peer.salary_interval,
                              pj=is_pj(peer), pj_factor=pj_factor)
        if found is None:
            continue
        present = [v for v in found if v]
        values.append(sum(present) / len(present))
    if len(values) < min_count:
        return None
    low, _, high = statistics.quantiles(values, n=4) if len(values) > 1 else (values * 3)
    level = f", {_SENIORITY_NAMES.get(seniority, seniority)}" if seniority else ""
    return Estimate(low, high, "BRL", f"mediana de {len(values)} vagas ({role}{level})", "média")


def load_table(path: Path) -> list[TableRow]:
    """data/salaries.csv: family, seniority, min, max (monthly CLT, BRL), source."""
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf-8", newline="") as file:
        reader = csv.DictReader(file)
        if tuple(reader.fieldnames or ()) != TABLE_COLUMNS:
            raise SalaryError(f"{path}: as colunas devem ser {', '.join(TABLE_COLUMNS)}")
        for line, row in enumerate(reader, start=2):
            try:
                rows.append(TableRow(row["family"].strip(), row["seniority"].strip(),
                                     float(row["min"]), float(row["max"]), row["source"].strip()))
            except (TypeError, ValueError):
                raise SalaryError(f"{path}, linha {line}: min e max devem ser números") from None
    return rows


def from_table(
    rows: Sequence[TableRow], role: str, seniority: str | None, *, levels: Sequence[str] = ()
) -> Estimate | None:
    """The table row of the family and seniority. When the job does not say its seniority,
    the range across `levels` (the profile's) is used, and the basis says so."""
    for row in rows:
        if row.family == role and row.seniority == seniority:
            return Estimate(row.low, row.high, "BRL", f"tabela: {row.source}", "baixa")
    if seniority is not None:
        return None
    matching = [row for row in rows if row.family == role and row.seniority in levels]
    if not matching:
        return None
    present = [level for level in _SENIORITY_NAMES
               if level in levels and any(r.seniority == level for r in matching)]
    names = _SENIORITY_NAMES[present[0]]
    if len(present) > 1:
        names += f" a {_SENIORITY_NAMES[present[-1]]}"
    sources = "; ".join(dict.fromkeys(row.source for row in matching))
    return Estimate(min(r.low for r in matching), max(r.high for r in matching), "BRL",
                    f"tabela, faixa de {names}: {sources}", "baixa")


def estimate(
    posting: Posting,
    analysis: Analysis | None,
    *,
    peers: Iterable[Posting] = (),
    table: Sequence[TableRow] = (),
    pj_factor: float = 1.4,
    levels: Sequence[str] = (),
) -> Estimate | None:
    found = posted(posting, analysis, pj_factor)
    if found is not None:
        return found
    role = family(posting.title)
    seniority = analysis.seniority if analysis else None
    titled: Sequence[str] = ()
    if seniority is None:
        found_levels = seniorities(posting.title)
        if len(found_levels) == 1:
            seniority = next(iter(found_levels))
        titled = [level for level in _SENIORITY_NAMES if level in found_levels]
    # A title with several levels ("Pleno/Sênior") gives the range; else the profile's.
    return from_peers(peers, role, seniority, pj_factor) or from_table(
        table, role, seniority, levels=titled or levels
    )


def describe(found: Estimate | None) -> str:
    if found is None:
        return "sem estimativa"
    symbol = "R$" if found.currency == "BRL" else found.currency

    def money(value: float | None) -> str:
        return f"{value:,.0f}".replace(",", ".") if value else "?"

    values = [v for v in (found.low, found.high) if v]
    if len(values) == 2 and round(values[0]) != round(values[1]):
        amount = f"{symbol} {money(found.low)}–{money(found.high)}"
    else:
        amount = f"{symbol} {money(values[0])}"
    clt = " CLT" if found.currency == "BRL" else ""
    return f"{amount}/mês{clt} ({found.basis}; confiança {found.confidence})"
