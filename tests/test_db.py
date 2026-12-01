import sqlite3

import pytest
from sakuga.db import DB, SCHEMA

KV = "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);\n"
MIGRATED = [
    ("listings", "checked"),
    ("cels", "rejected"),
    ("cels", "mailed"),
    ("listings", "asked"),
    ("listings", "photos"),
    ("listings", "recheck"),
    ("listings", "photos_tried"),
    ("listings", "photos_done"),
    ("listings", "hinted"),
    ("run_sources", "partial"),
    ("runs", "kept"),
    ("runs", "new_cels"),
    ("runs", "llm_calls"),
    ("runs", "llm_cost"),
]


def old_db(path, drop):
    """A file as the pre-fieldkit code left it, minus the columns in `drop`."""
    con = sqlite3.connect(path)
    con.executescript(KV + SCHEMA)
    for table, col in drop:
        try:
            con.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
        except sqlite3.OperationalError:  # never in SCHEMA: already absent
            pass
    con.execute(
        "INSERT INTO cels (id, franchise, kind, digest_id, first_seen, last_seen)"
        " VALUES (1, 'eva', 'cel', 5, 't', 't')"
    )
    con.execute("INSERT INTO kv VALUES ('yen_per_gbp', '200.0')")
    con.execute("INSERT INTO runs (id, started) VALUES (1, 't')")
    con.commit()
    con.close()


def check(path):
    db = DB(path)
    with db.tx() as c:
        for table, col in MIGRATED:
            assert col in {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.get("yen_per_gbp", 0) == 200.0
    assert db.one("SELECT mailed FROM cels WHERE id = 1")["mailed"] in (
        "before email",
        None,
    )
    assert db.one("SELECT status FROM runs WHERE id = 1")["status"] == "interrupted"
    db.run(
        "INSERT INTO listings (id, source, title, url, franchise, kind, first_seen, last_seen)"
        " VALUES ('a', 'y', 't', 'u', 'eva', 'cel', 't', 't')"
    )
    db.put("k", {"v": 1})
    assert db.get("k", None) == {"v": 1}
    assert DB(path).get("k", None) == {"v": 1}  # a second open changes nothing


@pytest.mark.parametrize("drop", [[m] for m in MIGRATED], ids=[m[1] for m in MIGRATED])
def test_opens_a_database_that_predates_each_column(tmp_path, drop):
    old_db(tmp_path / "old.db", drop)
    check(tmp_path / "old.db")


def test_opens_the_oldest_database(tmp_path):
    old_db(tmp_path / "old.db", MIGRATED)
    check(tmp_path / "old.db")


def test_mailed_backfill_marks_only_what_was_announced(tmp_path):
    old_db(tmp_path / "old.db", [("cels", "mailed")])
    db = DB(tmp_path / "old.db")
    assert db.one("SELECT mailed FROM cels WHERE id = 1")["mailed"] == "before email"


def test_fresh_database(tmp_path):
    check_path = tmp_path / "new.db"
    db = DB(check_path)
    db.put("a", 1)
    assert DB(check_path).get("a", 0) == 1
