"""SQLite storage.

The schema evolves through MIGRATIONS, applied in order and tracked by
`PRAGMA user_version`. Never edit a migration that was already released: add a
new one at the end.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from jobhunt.text import normalize

MIGRATIONS: tuple[str, ...] = (
    """
    CREATE TABLE jobs (
        id          INTEGER PRIMARY KEY,
        site        TEXT NOT NULL,
        external_id TEXT NOT NULL,
        url         TEXT NOT NULL,
        title       TEXT NOT NULL,
        company     TEXT NOT NULL DEFAULT '',
        location    TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '',
        dedup_key   TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'new',
        found_at    TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE (site, external_id)
    );
    CREATE INDEX jobs_status ON jobs (status);
    CREATE INDEX jobs_dedup_key ON jobs (dedup_key);
    """,
    """
    CREATE TABLE model_usage (
        id                 INTEGER PRIMARY KEY,
        step               TEXT NOT NULL,
        model              TEXT NOT NULL,
        input_tokens       INTEGER NOT NULL,
        cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
        cache_write_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens      INTEGER NOT NULL,
        cost_usd           REAL,
        at                 TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE INDEX model_usage_at ON model_usage (at);
    """,
    """
    ALTER TABLE jobs ADD COLUMN salary_min REAL;
    ALTER TABLE jobs ADD COLUMN salary_max REAL;
    ALTER TABLE jobs ADD COLUMN salary_currency TEXT;
    ALTER TABLE jobs ADD COLUMN salary_interval TEXT;
    ALTER TABLE jobs ADD COLUMN salary_source TEXT;
    ALTER TABLE jobs ADD COLUMN is_remote INTEGER;
    ALTER TABLE jobs ADD COLUMN job_type TEXT;
    ALTER TABLE jobs ADD COLUMN posted_at TEXT;
    ALTER TABLE jobs ADD COLUMN filter_reason TEXT;
    """,
    """
    ALTER TABLE jobs ADD COLUMN analysis TEXT;
    ALTER TABLE jobs ADD COLUMN score INTEGER;
    ALTER TABLE jobs ADD COLUMN analysis_key TEXT;
    ALTER TABLE jobs ADD COLUMN analyzed_at TEXT;
    CREATE INDEX jobs_score ON jobs (score);
    CREATE TABLE batches (
        id           INTEGER PRIMARY KEY,
        batch_id     TEXT NOT NULL UNIQUE,
        step         TEXT NOT NULL,
        items        TEXT NOT NULL,
        created_at   TEXT NOT NULL DEFAULT (datetime('now')),
        collected_at TEXT
    );
    """,
    """
    ALTER TABLE jobs ADD COLUMN work_model TEXT;
    """,
    """
    CREATE TABLE answers (
        id           INTEGER PRIMARY KEY,
        question_key TEXT NOT NULL UNIQUE,
        question     TEXT NOT NULL,
        answer       TEXT NOT NULL,
        origin       TEXT NOT NULL,
        reviewed     INTEGER NOT NULL DEFAULT 0,
        created_at   TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE TABLE applications (
        id              INTEGER PRIMARY KEY,
        job_id          INTEGER NOT NULL REFERENCES jobs (id),
        resume_path     TEXT,
        pdf_path        TEXT,
        pitch_path      TEXT,
        answers         TEXT,
        screenshot_path TEXT,
        status          TEXT NOT NULL DEFAULT 'tailored',
        created_at      TEXT NOT NULL DEFAULT (datetime('now')),
        submitted_at    TEXT
    );
    CREATE INDEX applications_job ON applications (job_id);
    """,
    # Paths written on Windows (`data\out\x.pdf`) do not resolve elsewhere; forward
    # slashes work on every system. SQLite reads '\' as a plain backslash.
    r"""
    UPDATE applications SET
        resume_path     = replace(resume_path, '\', '/'),
        pdf_path        = replace(pdf_path, '\', '/'),
        pitch_path      = replace(pitch_path, '\', '/'),
        screenshot_path = replace(screenshot_path, '\', '/');
    """,
)


class DatabaseError(RuntimeError):
    pass


@dataclass(frozen=True)
class Posting:
    """A job posting as a source returns it, before any filtering or analysis."""

    site: str
    external_id: str
    url: str
    title: str
    company: str = ""
    location: str = ""
    description: str = ""
    # Posted salary as the site gives it; `salary_source` says whether the site
    # copied it from the posting or estimated it (JobSpy: direct_data / description).
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    salary_interval: str | None = None  # yearly, monthly, weekly, daily, hourly
    salary_source: str | None = None
    is_remote: bool | None = None  # None: the site does not say
    job_type: str | None = None  # fulltime, contract, parttime, internship…
    posted_at: str | None = None  # ISO date
    # remote, hybrid or onsite when the site states it in a field (Gupy does); it is
    # worth more than any guess from the text.
    work_model: str | None = None

    @property
    def dedup_key(self) -> str:
        # Same company, title and place on two sites is most likely the same job.
        return normalize(f"{self.company} {self.title} {self.location}")


def connect(path: str | Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        _migrate(connection)
    except BaseException:
        connection.close()
        raise
    return connection


# The filter reason for a job that came without description; a later search that
# brings the text puts the job back to `new` (see add_postings).
NO_DESCRIPTION = "sem descrição: o site não entregou o texto; a próxima busca tenta de novo"


def add_postings(connection: sqlite3.Connection, postings: Iterable[Posting]) -> int:
    """Store new postings and return how many were new. A repeat changes nothing, except
    that it fills what a stored job lacks: the description (LinkedIn sometimes limits the
    job pages; a job discarded for that goes back to `new`) and the work model."""
    rows = [
        (p.site, p.external_id, p.url, p.title, p.company, p.location, p.description, p.dedup_key,
         p.salary_min, p.salary_max, p.salary_currency, p.salary_interval, p.salary_source,
         None if p.is_remote is None else int(p.is_remote), p.job_type, p.posted_at,
         p.work_model)
        for p in postings
    ]
    (before,) = connection.execute("SELECT count(*) FROM jobs").fetchone()
    with connection:
        connection.executemany(
            """
            INSERT INTO jobs
                (site, external_id, url, title, company, location, description, dedup_key,
                 salary_min, salary_max, salary_currency, salary_interval, salary_source,
                 is_remote, job_type, posted_at, work_model)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (site, external_id) DO UPDATE SET
                status = CASE WHEN filter_reason = :no_description AND jobs.description = ''
                              AND excluded.description <> '' THEN 'new' ELSE status END,
                filter_reason = CASE WHEN filter_reason = :no_description
                                     AND jobs.description = '' AND excluded.description <> ''
                                     THEN NULL ELSE filter_reason END,
                description = CASE WHEN jobs.description = '' THEN excluded.description
                                   ELSE jobs.description END,
                work_model = coalesce(jobs.work_model, excluded.work_model)
            """.replace(":no_description", "'" + NO_DESCRIPTION.replace("'", "''") + "'"),
            rows,
        )
    (after,) = connection.execute("SELECT count(*) FROM jobs").fetchone()
    return after - before


def record_usage(
    connection: sqlite3.Connection,
    *,
    step: str,
    model: str,
    input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    cost_usd: float | None,
) -> None:
    """Store one model call; `cost_usd` is None when the model has no known price."""
    with connection:
        connection.execute(
            """
            INSERT INTO model_usage (step, model, input_tokens, cache_read_tokens,
                                     cache_write_tokens, output_tokens, cost_usd)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (step, model, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens,
             cost_usd),
        )


def spent_today(connection: sqlite3.Connection) -> float:
    """Total known cost, in US$, of the model calls made today (UTC)."""
    (total,) = connection.execute(
        "SELECT coalesce(sum(cost_usd), 0) FROM model_usage WHERE date(at) = date('now')"
    ).fetchone()
    return float(total)


_POSTING_COLUMNS = (
    "site, external_id, url, title, company, location, description, salary_min, salary_max, "
    "salary_currency, salary_interval, salary_source, is_remote, job_type, posted_at, "
    "work_model"
)


def _posting(row: sqlite3.Row) -> Posting:
    data = {key: row[key] for key in _POSTING_COLUMNS.split(", ")}
    if data["is_remote"] is not None:
        data["is_remote"] = bool(data["is_remote"])
    return Posting(**data)


def jobs_with_status(connection: sqlite3.Connection, status: str) -> list[tuple[int, Posting]]:
    """Jobs in a status, oldest first, as (id, Posting)."""
    rows = connection.execute(
        f"SELECT id, {_POSTING_COLUMNS} FROM jobs WHERE status = ? ORDER BY id", (status,)
    ).fetchall()
    return [(row["id"], _posting(row)) for row in rows]


def status(connection: sqlite3.Connection, job_id: int) -> str | None:
    row = connection.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return None if row is None else row["status"]


def job(connection: sqlite3.Connection, job_id: int) -> Posting | None:
    row = connection.execute(
        f"SELECT {_POSTING_COLUMNS} FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    return None if row is None else _posting(row)


@dataclass(frozen=True)
class StoredJob:
    id: int
    status: str
    posting: Posting
    analysis: str | None = None  # JSON
    score: int | None = None
    analysis_key: str | None = None


def stored_jobs(connection: sqlite3.Connection, statuses: Iterable[str]) -> list[StoredJob]:
    """Jobs in the given statuses, best score first, then oldest first."""
    wanted = list(statuses)
    marks = ", ".join("?" for _ in wanted)
    rows = connection.execute(
        f"SELECT id, status, analysis, score, analysis_key, {_POSTING_COLUMNS} FROM jobs "
        f"WHERE status IN ({marks}) ORDER BY score IS NULL, score DESC, id",
        wanted,
    ).fetchall()
    return [
        StoredJob(row["id"], row["status"], _posting(row), row["analysis"], row["score"],
                  row["analysis_key"])
        for row in rows
    ]


def save_analysis(
    connection: sqlite3.Connection, job_id: int, analysis: str, score: int, key: str
) -> None:
    with connection:
        connection.execute(
            "UPDATE jobs SET analysis = ?, score = ?, analysis_key = ?, "
            "analyzed_at = datetime('now'), status = 'analyzed' WHERE id = ?",
            (analysis, score, key, job_id),
        )


def set_analysis_key(connection: sqlite3.Connection, job_id: int, key: str) -> None:
    with connection:
        connection.execute("UPDATE jobs SET analysis_key = ? WHERE id = ?", (key, job_id))


def set_score(connection: sqlite3.Connection, job_id: int, score: int) -> None:
    with connection:
        connection.execute("UPDATE jobs SET score = ? WHERE id = ?", (score, job_id))


def salaried(connection: sqlite3.Connection) -> list[Posting]:
    """Every job with a posted salary, in any status: the base for the median (§5.4)."""
    rows = connection.execute(
        f"SELECT {_POSTING_COLUMNS} FROM jobs WHERE salary_min IS NOT NULL "
        "OR salary_max IS NOT NULL"
    ).fetchall()
    return [_posting(row) for row in rows]


def open_batch(connection: sqlite3.Connection, step: str) -> tuple[str, dict] | None:
    """The batch of a step sent and not yet collected, as (batch id, items)."""
    row = connection.execute(
        "SELECT batch_id, items FROM batches WHERE step = ? AND collected_at IS NULL "
        "ORDER BY id LIMIT 1",
        (step,),
    ).fetchone()
    return None if row is None else (row["batch_id"], json.loads(row["items"]))


def add_batch(connection: sqlite3.Connection, batch_id: str, step: str, items: dict) -> None:
    with connection:
        connection.execute(
            "INSERT INTO batches (batch_id, step, items) VALUES (?, ?, ?)",
            (batch_id, step, json.dumps(items)),
        )


def close_batch(connection: sqlite3.Connection, batch_id: str) -> None:
    with connection:
        connection.execute(
            "UPDATE batches SET collected_at = datetime('now') WHERE batch_id = ?", (batch_id,)
        )


@dataclass(frozen=True)
class SavedAnswer:
    question: str
    answer: str
    origin: str  # profile, model, you
    reviewed: bool


def saved_answers(connection: sqlite3.Connection) -> list[SavedAnswer]:
    rows = connection.execute(
        "SELECT question, answer, origin, reviewed FROM answers ORDER BY id"
    ).fetchall()
    return [SavedAnswer(r["question"], r["answer"], r["origin"], bool(r["reviewed"]))
            for r in rows]


def save_answer(
    connection: sqlite3.Connection, key: str, question: str, answer: str, origin: str,
    *, reviewed: bool,
) -> None:
    """Store an answer by its normalized question; a new answer replaces the old one."""
    with connection:
        connection.execute(
            """
            INSERT INTO answers (question_key, question, answer, origin, reviewed)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (question_key) DO UPDATE SET
                question = excluded.question, answer = excluded.answer,
                origin = excluded.origin, reviewed = excluded.reviewed
            """,
            (key, question, answer, origin, int(reviewed)),
        )


def unreviewed_answers(connection: sqlite3.Connection) -> list[tuple[int, str, str]]:
    rows = connection.execute(
        "SELECT id, question, answer FROM answers WHERE reviewed = 0 ORDER BY id"
    ).fetchall()
    return [(r["id"], r["question"], r["answer"]) for r in rows]


def review_answer(connection: sqlite3.Connection, answer_id: int, answer: str | None) -> bool:
    """Confirm an answer (optionally correcting it); False when there is no such answer."""
    with connection:
        cursor = connection.execute(
            "UPDATE answers SET reviewed = 1, origin = CASE WHEN ? IS NULL THEN origin "
            "ELSE 'you' END, answer = coalesce(?, answer) WHERE id = ?",
            (answer, answer, answer_id),
        )
    return cursor.rowcount == 1


@dataclass(frozen=True)
class Application:
    id: int
    job_id: int
    resume_path: str | None
    pdf_path: str | None
    pitch_path: str | None
    status: str


def add_application(
    connection: sqlite3.Connection, job_id: int, *, resume_path: str | None,
    pdf_path: str | None, pitch_path: str | None,
) -> int:
    with connection:
        cursor = connection.execute(
            "INSERT INTO applications (job_id, resume_path, pdf_path, pitch_path) "
            "VALUES (?, ?, ?, ?)",
            (job_id, resume_path, pdf_path, pitch_path),
        )
    return cursor.lastrowid


def latest_application(connection: sqlite3.Connection, job_id: int) -> Application | None:
    row = connection.execute(
        "SELECT id, job_id, resume_path, pdf_path, pitch_path, status FROM applications "
        "WHERE job_id = ? ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    return None if row is None else Application(*row)


def finish_application(
    connection: sqlite3.Connection, application_id: int, *, status: str, answers: str,
    screenshot_path: str | None,
) -> None:
    """Record how an assisted application ended: `filled` (stopped before sending),
    `submitted` (you sent it) or `failed`."""
    with connection:
        connection.execute(
            "UPDATE applications SET status = ?, answers = ?, screenshot_path = ?, "
            "submitted_at = CASE WHEN ? = 'submitted' THEN datetime('now') END WHERE id = ?",
            (status, answers, screenshot_path, status, application_id),
        )


def first_with_key(
    connection: sqlite3.Connection, dedup_key: str, before_id: int
) -> tuple[int, str] | None:
    """The oldest other job with the same dedup key, as (id, site)."""
    row = connection.execute(
        "SELECT id, site FROM jobs WHERE dedup_key = ? AND id < ? ORDER BY id LIMIT 1",
        (dedup_key, before_id),
    ).fetchone()
    return None if row is None else (row["id"], row["site"])


def set_status(
    connection: sqlite3.Connection, job_id: int, status: str, reason: str | None = None
) -> None:
    with connection:
        connection.execute(
            "UPDATE jobs SET status = ?, filter_reason = ? WHERE id = ?", (status, reason, job_id)
        )


def _migrate(connection: sqlite3.Connection) -> None:
    (version,) = connection.execute("PRAGMA user_version").fetchone()
    if version > len(MIGRATIONS):
        raise DatabaseError(
            f"o banco está na versão {version}, mais nova que esta versão do jobhunt "
            f"({len(MIGRATIONS)}); atualize o código"
        )
    for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
        # One transaction per migration: the schema and its version change together.
        try:
            connection.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
        except sqlite3.Error:
            connection.rollback()
            raise
