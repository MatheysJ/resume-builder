import sqlite3
from contextlib import closing

import pytest

from jobhunt import db


def posting(external_id: str, **fields) -> db.Posting:
    return db.Posting(
        site=fields.pop("site", "linkedin"),
        external_id=external_id,
        url=f"https://example.com/jobs/{external_id}",
        title=fields.pop("title", "Desenvolvedor Back-end"),
        **fields,
    )


def test_connect_applies_every_migration(tmp_path):
    with closing(db.connect(tmp_path / "jobs.db")) as connection:
        (version,) = connection.execute("PRAGMA user_version").fetchone()
        tables = {row["name"] for row in connection.execute("SELECT name FROM sqlite_master")}

    assert version == len(db.MIGRATIONS)
    assert {"jobs", "model_usage"} <= tables


def test_old_database_gains_model_usage_and_keeps_jobs(tmp_path):
    path = tmp_path / "jobs.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(db.MIGRATIONS[0] + "PRAGMA user_version = 1;")
        connection.execute(
            "INSERT INTO jobs (site, external_id, url, title, dedup_key) VALUES (?, ?, ?, ?, ?)",
            ("gupy", "1", "u", "t", "k"),
        )
        connection.commit()

    with closing(db.connect(path)) as connection:
        db.record_usage(connection, step="tailor", model="m", input_tokens=1, cache_read_tokens=0,
                        cache_write_tokens=0, output_tokens=1, cost_usd=0.25)
        db.record_usage(connection, step="tailor", model="m", input_tokens=1, cache_read_tokens=0,
                        cache_write_tokens=0, output_tokens=1, cost_usd=None)
        (jobs,) = connection.execute("SELECT count(*) FROM jobs").fetchone()
        assert db.spent_today(connection) == 0.25

    assert jobs == 1


def test_paths_written_on_windows_get_forward_slashes(tmp_path):
    path = tmp_path / "jobs.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript("".join(db.MIGRATIONS[:6]) + "PRAGMA user_version = 6;")
        connection.execute(
            "INSERT INTO jobs (site, external_id, url, title, dedup_key) VALUES (?, ?, ?, ?, ?)",
            ("gupy", "1", "u", "t", "k"),
        )
        connection.execute(
            "INSERT INTO applications (job_id, resume_path, pdf_path, pitch_path, "
            "screenshot_path) VALUES (1, ?, NULL, ?, ?)",
            (r"data\out\vaga.yaml", r"data\out\vaga.txt", "data/out/ok.png"),
        )
        connection.commit()

    with closing(db.connect(path)) as connection:
        application = db.latest_application(connection, 1)
        (screenshot,) = connection.execute("SELECT screenshot_path FROM applications").fetchone()

    assert application.resume_path == "data/out/vaga.yaml"
    assert application.pdf_path is None
    assert application.pitch_path == "data/out/vaga.txt"
    assert screenshot == "data/out/ok.png"


def test_connect_twice_keeps_the_data(tmp_path):
    path = tmp_path / "jobs.db"
    with closing(db.connect(path)) as connection:
        db.add_postings(connection, [posting("1")])

    with closing(db.connect(path)) as connection:
        (count,) = connection.execute("SELECT count(*) FROM jobs").fetchone()

    assert count == 1


def test_add_postings_counts_only_new_ones(tmp_path):
    with closing(db.connect(tmp_path / "jobs.db")) as connection:
        assert db.add_postings(connection, [posting("1"), posting("2")]) == 2
        assert db.add_postings(connection, [posting("2"), posting("3")]) == 1
        assert db.add_postings(connection, [posting("1", site="glassdoor")]) == 1

        query = "SELECT status, found_at FROM jobs WHERE external_id = '3'"
        row = connection.execute(query).fetchone()

    assert row["status"] == "new"
    assert row["found_at"]


def test_dedup_key_ignores_case_accents_and_punctuation():
    a = posting("1", company="Itaú Unibanco", title="Dev Back-End Sênior", location="São Paulo")
    b = posting("2", company="itau unibanco", title="dev back end senior", location="Sao Paulo, ")

    assert a.dedup_key == b.dedup_key == "itau unibanco dev back end senior sao paulo"


def test_newer_database_is_rejected(tmp_path):
    path = tmp_path / "jobs.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(f"PRAGMA user_version = {len(db.MIGRATIONS) + 1}")

    with pytest.raises(db.DatabaseError, match="mais nova"):
        db.connect(path)


def test_failed_migration_changes_nothing(tmp_path, monkeypatch):
    broken = (*db.MIGRATIONS, "CREATE TABLE extra (id INTEGER); SELECT * FROM nao_existe;")
    monkeypatch.setattr(db, "MIGRATIONS", broken)
    path = tmp_path / "jobs.db"

    with pytest.raises(sqlite3.OperationalError):
        db.connect(path)

    with closing(sqlite3.connect(path)) as connection:
        (version,) = connection.execute("PRAGMA user_version").fetchone()
        tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master")}

    assert version == len(broken) - 1
    assert "extra" not in tables


def test_a_repeat_fills_a_missing_description_and_retries_the_filter(tmp_path):
    with closing(db.connect(tmp_path / "jobs.db")) as connection:
        assert db.add_postings(connection, [posting("1"), posting("2")]) == 2
        db.set_status(connection, 1, "discarded", db.NO_DESCRIPTION)
        db.set_status(connection, 2, "discarded", "senioridade fora do perfil: júnior")

        again = [posting("1", description="Texto da vaga"), posting("2", description="Outro")]
        assert db.add_postings(connection, again) == 0  # nothing new

        rows = connection.execute(
            "SELECT id, status, filter_reason, description FROM jobs ORDER BY id").fetchall()
        assert tuple(rows[0]) == (1, "new", None, "Texto da vaga")
        # A job with another reason keeps it, but still gets the text.
        assert tuple(rows[1]) == (2, "discarded", "senioridade fora do perfil: júnior", "Outro")

        # A description already stored is never replaced.
        db.add_postings(connection, [posting("1", description="Mudou")])
        (text,) = connection.execute("SELECT description FROM jobs WHERE id = 1").fetchone()
        assert text == "Texto da vaga"
        assert db.job(connection, 1).description == "Texto da vaga"
        assert db.job(connection, 99) is None


def test_work_model_is_stored_and_read_back(tmp_path):
    with closing(db.connect(tmp_path / "jobs.db")) as connection:
        db.add_postings(connection, [posting("1", work_model="hybrid")])

        assert db.job(connection, 1).work_model == "hybrid"

        db.add_postings(connection, [posting("2")])
        db.add_postings(connection, [posting("2", work_model="onsite"),
                                     posting("1", work_model="remote")])
        assert db.job(connection, 2).work_model == "onsite"  # filled in
        assert db.job(connection, 1).work_model == "hybrid"  # never replaced
