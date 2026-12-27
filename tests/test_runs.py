"""The run ledger and the sweep lock come from fieldkit.runs; an old volume still opens."""

import sqlite3
import subprocess
import sys
import threading

import pytest
from fastapi.testclient import TestClient
from fieldkit import runs
from sakuga import config, sweep
from sakuga.db import DB, SCHEMA
from sakuga.llm import LLM
from sakuga.web import create_app

# The two tables as origin/main created them, with the stamps its code wrote.
OLD_RUNS = """
CREATE TABLE runs (
    id INTEGER PRIMARY KEY,
    started TEXT NOT NULL,
    finished TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    trigger TEXT NOT NULL DEFAULT 'schedule',
    listings INTEGER NOT NULL DEFAULT 0,
    kept INTEGER NOT NULL DEFAULT 0,
    new_cels INTEGER NOT NULL DEFAULT 0,
    llm_calls INTEGER NOT NULL DEFAULT 0,
    llm_cost REAL NOT NULL DEFAULT 0,
    alerts TEXT NOT NULL DEFAULT '',
    error TEXT
);
CREATE TABLE run_sources (
    run_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    count INTEGER,
    error TEXT,
    seconds REAL NOT NULL DEFAULT 0,
    partial INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, name)
);
"""
KV = "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);\n"
# What origin/main's /metrics said for the rows in old_volume().
OLD_METRICS = """# HELP sakuga_last_success_timestamp_seconds Finish time of the last sweep that read listings.
# TYPE sakuga_last_success_timestamp_seconds gauge
sakuga_last_success_timestamp_seconds 1795163700
# TYPE sakuga_last_run_failed gauge
sakuga_last_run_failed 1
# TYPE sakuga_cels gauge
sakuga_cels 2
# TYPE sakuga_cels_available gauge
sakuga_cels_available 1
"""


def old_volume(path):
    """A database file holding the old-format ledger, with rows and a sweep a restart cut off."""
    con = sqlite3.connect(path)
    # The old runs tables stand in for runs.SCHEMA's; everything else is the current schema.
    con.executescript(KV + OLD_RUNS + SCHEMA)
    for i, (status, fin, listings) in enumerate(
        [
            ("success", "2026-11-20 08:05:00", 120),
            ("partial", "2026-11-20 08:35:00", 90),
            ("running", None, 0),
            ("failed", "2026-11-20 09:05:00", 0),
        ],
        1,
    ):
        con.execute(
            "INSERT INTO runs (id, started, finished, status, listings, kept, new_cels,"
            " llm_calls, llm_cost) VALUES (?, '2026-11-20 08:00:00', ?, ?, ?, 3, 1, 4, 0.0123)",
            (i, fin, status, listings),
        )
    con.execute("INSERT INTO run_sources (run_id, name, count, partial) VALUES (1, 'Yahoo', 60, 1)")
    for avail in (1, 0):
        con.execute(
            "INSERT INTO cels (franchise, kind, first_seen, last_seen, available)"
            " VALUES ('eva', 'cel', 't', 't', ?)",
            (avail,),
        )
    con.commit()
    con.close()


def fake_collect(s, db, run_id, _check=None):
    """collect() as a sweep sees it: two searches read, one failed."""
    del s
    runs.source(db, run_id, "a", count=2, seconds=1.234)
    runs.source(db, run_id, "b", error="Timeout", seconds=0.5)
    return [], {"b"}, set(), {}


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(sweep, "collect", fake_collect)
    monkeypatch.setattr(sweep, "to_check", lambda db: [])


def test_old_volume_opens_reads_and_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("SAKUGA_DATA", str(tmp_path))
    s = config.load()
    old_volume(s.common.db_path)
    db = DB(s.common.db_path)
    c = TestClient(create_app(s, db))
    assert c.get("/runs").status_code == 200  # reads the old stamps
    assert c.get("/metrics").text.startswith(OLD_METRICS)  # its own series, as the old code served
    assert db.one("SELECT status, finished FROM runs WHERE id = 3")["status"] == "interrupted"
    assert runs.last_success(db) == runs.parse("2026-11-20 08:35:00").timestamp()
    rid = runs.start(db, "cli")
    runs.source(db, rid, "x", count=1)
    assert runs.finish(db, rid) == "success"
    old = db.one("SELECT kept, new_cels, llm_calls, llm_cost FROM runs WHERE id = 1")
    assert tuple(old) == (3, 1, 4, 0.0123)  # the old row is as it was


@pytest.mark.usefixtures("quiet")
def test_sweep_writes_its_counters(env):
    s, db = env
    rid = sweep.run(db, s, notify_on=False, llm=LLM("", "", "claude"))
    row = db.one("SELECT * FROM runs WHERE id = ?", rid)
    assert (row["status"], row["listings"], row["trigger"]) == ("partial", 2, "schedule")
    assert (row["kept"], row["new_cels"], row["llm_calls"], row["llm_cost"]) == (0, 0, 0, 0)
    assert row["finished"] and runs.parse(row["finished"])
    b = db.one("SELECT * FROM run_sources WHERE run_id = ? AND name = 'b'", rid)
    assert (b["count"], b["error"], b["partial"]) == (None, "Timeout", 0)
    llm = LLM("", "", "claude")
    llm.usage.calls, llm.usage.cost = 5, 0.25
    rid = sweep.run(db, s, notify_on=False, llm=llm)
    row = db.one("SELECT llm_calls, llm_cost FROM runs WHERE id = ?", rid)
    assert (row["llm_calls"], row["llm_cost"]) == (5, 0.25)


@pytest.mark.usefixtures("quiet")
def test_a_sweep_is_refused_while_another_holds_the_lock(env):
    s, db = env
    with runs.only(db) as mine:
        assert mine
        assert sweep.run(db, s, notify_on=False, llm=LLM("", "", "claude")) == 0
    assert db.one("SELECT COUNT(*) n FROM runs")["n"] == 0
    assert sweep.run(db, s, notify_on=False, llm=LLM("", "", "claude")) > 0
    assert not runs.busy(db)  # let go when it ends


@pytest.mark.usefixtures("quiet")
def test_the_lock_holds_against_another_process(env):
    s, db = env
    code = """
import sys, time
from fieldkit import runs
from sakuga.db import DB

db = DB(sys.argv[1])
with runs.only(db):
    print("held", flush=True)
    time.sleep(30)
"""
    with subprocess.Popen(
        [sys.executable, "-c", code, str(s.common.db_path)], stdout=subprocess.PIPE, text=True
    ) as p:
        assert p.stdout.readline().strip() == "held"
        try:
            assert runs.busy(db)
            assert sweep.run(db, s, notify_on=False, llm=LLM("", "", "claude")) == 0
        finally:
            p.kill()


def test_a_restart_marks_the_cut_off_sweep(env):
    s, db = env
    db.run("INSERT INTO runs (started, status) VALUES ('2026-11-20 08:00:00', 'running')")
    DB(s.common.db_path)  # the next start
    row = db.one("SELECT status, finished FROM runs")
    assert (row["status"], row["finished"]) == ("interrupted", "2026-11-20 08:00:00")


def test_opening_the_database_leaves_a_live_sweep_alone(env):
    s, db = env
    with runs.only(db):  # a sweep alive in another holder
        db.run("INSERT INTO runs (started, status) VALUES ('2026-11-20 08:00:00', 'running')")
        DB(s.common.db_path)  # a command run by hand opens the same file
        assert db.one("SELECT status FROM runs")["status"] == "running"
    DB(s.common.db_path)
    assert db.one("SELECT status FROM runs")["status"] == "interrupted"


def test_pages_show_a_sweep_holding_the_lock(env):
    s, db = env
    c = TestClient(create_app(s, db))
    assert "Sweeping now" not in c.get("/today").text
    assert "Running now" not in c.get("/runs").text
    with runs.only(db):  # a sweep in this process or another: the lock decides
        assert "Sweeping now" in c.get("/today").text
        assert "Running now" in c.get("/runs").text


SAME = {"origin": "http://testserver", "sec-fetch-site": "same-origin"}


@pytest.mark.usefixtures("quiet")
def test_the_runs_page_has_the_sweep_columns(env):
    s, db = env
    sweep.run(db, s, notify_on=False, llm=LLM("", "", "claude"))
    db.run("UPDATE runs SET kept = 1234, new_cels = 2, llm_calls = 7")
    page = TestClient(create_app(s, db)).get("/runs").text
    assert "<th>Kept</th><th>New</th><th>LLM</th>" in page
    assert '<td data-label="Kept">1,234</td>' in page and '<td data-label="LLM">7</td>' in page
    assert 'aria-current="page">Runs' in page and "Digests" in page and "LLM, last 30 days" in page


@pytest.mark.usefixtures("quiet")
def test_each_source_line_says_how_long_its_search_took(env):
    s, db = env
    sweep.run(db, s, notify_on=False, llm=LLM("", "", "claude"))
    db.run("UPDATE run_sources SET seconds = 75 WHERE name = 'a'")
    page = TestClient(create_app(s, db)).get("/runs").text
    assert "a: ok, 2 listings, 1 min 15 s" in page
    assert "b: FAILED (Timeout), 0 s" in page


def test_the_old_log_path_moves_for_good(env):
    s, db = env
    c = TestClient(create_app(s, db))
    got = c.get("/log?page=2", follow_redirects=False)
    assert got.status_code == 301 and got.headers["location"] == "/runs?page=2"
    assert c.get("/log", follow_redirects=False).headers["location"] == "/runs"
    assert c.post("/sweep", headers=SAME).status_code in (404, 405)  # the old button is gone


def test_run_now_starts_a_sweep_or_says_one_is_going(env, monkeypatch):
    s, db = env
    inside, release = threading.Event(), threading.Event()

    def slow(*_a):
        inside.set()
        release.wait(5)
        return 1

    monkeypatch.setattr(sweep, "_sweep", slow)
    c = TestClient(create_app(s, db))
    got = c.post("/runs/now", headers=SAME, follow_redirects=False)
    assert got.status_code == 303 and got.headers["location"] == "/runs?run=started"
    assert inside.wait(5)
    try:
        again = c.post("/runs/now", headers=SAME, follow_redirects=False)
        assert again.headers["location"] == "/runs?run=busy"
        assert "A run is already going." in c.get("/runs?run=busy").text
    finally:
        release.set()


def test_start_is_false_while_another_sweep_holds_the_lock(env):
    s, db = env
    with runs.only(db):
        assert sweep.start(db, s) is False
    assert db.one("SELECT COUNT(*) n FROM runs")["n"] == 0


def test_a_cross_site_run_now_starts_nothing(env, monkeypatch):
    s, db = env
    started: list[str] = []
    monkeypatch.setattr(sweep, "start", lambda *a: started.append("x") or True)
    c = TestClient(create_app(s, db))
    got = c.post("/runs/now", headers={"origin": "https://elsewhere.example"})
    assert got.status_code == 403 and not started


@pytest.mark.usefixtures("quiet")
def test_a_crashed_sweep_says_so_in_an_alert(env, monkeypatch):
    s, db = env

    def crash(*_a, **_k):
        raise RuntimeError("the address of a source")

    def send(_u, *a, **_k):
        assert db.one("SELECT status FROM runs ORDER BY id DESC LIMIT 1")["status"] == "running"
        sent.append(a)  # before the write that closes the run, which a full disk would fail
        return "sent"

    sent = []
    monkeypatch.setattr(sweep, "ingest", crash)
    monkeypatch.setattr(sweep.notify, "send", send)
    rid = sweep.run(db, s, llm=LLM("", "", "claude"))
    assert db.one("SELECT status FROM runs WHERE id = ?", rid)["status"] == "failed"
    assert [(t, b, btn) for t, b, _link, btn in sent] == [
        ("Problem: the sweep crashed", "RuntimeError", "Open the runs")  # the type, not the message
    ]
    sent.clear()
    sweep.run(db, s, notify_on=False, llm=LLM("", "", "claude"))
    assert not sent


def test_a_sweep_that_left_a_listing_out_is_partial(env, monkeypatch):
    s, db = env

    def collect(_s, db, run_id, _check=None):
        runs.source(db, run_id, "a", count=2)
        return [], set(), set(), {}

    lost = {"yahoo:x1"}
    got = {"seen": set(), "kept": 1, "new_cels": [], "lost": lost}
    monkeypatch.setattr(sweep, "collect", collect)
    monkeypatch.setattr(sweep, "ingest", lambda *_a, **_k: got)

    def last():
        rid = sweep.run(db, s, notify_on=False, llm=LLM("", "", "claude"))
        return tuple(db.one("SELECT status, error FROM runs WHERE id = ?", rid))

    assert last() == ("partial", "1 listing left out: see the log")
    lost.clear()
    assert last() == ("success", None)


def test_a_sweep_that_read_nothing_says_so_once(env, monkeypatch):
    s, db = env
    works = False

    def collect(_s, db, run_id, _check=None):
        err = None if works else "TimeoutError: https://example.invalid/secret"
        for name in ("a", "b"):
            runs.source(db, run_id, name, count=1 if works else None, error=err)
        return [], set() if works else set(sweep.ALL_SOURCES), set(), {}

    sent = []
    monkeypatch.setattr(sweep, "collect", collect)
    monkeypatch.setattr(sweep, "to_check", lambda db: [])
    monkeypatch.setattr(sweep.notify, "send", lambda _u, *a, **_k: sent.append(a[:2]) or "sent")

    def run(notify_on=True):
        sent.clear()
        rid = sweep.run(db, s, notify_on=notify_on, llm=LLM("", "", "claude"))
        return db.one("SELECT status FROM runs WHERE id = ?", rid)["status"], len(sent)

    assert run(notify_on=False) == ("failed", 0)  # told to be quiet
    assert run() == ("failed", 1)
    title, body = sent[0]
    assert title == "Problem: the sweep failed"
    assert "none of the 2 searches worked" in body and "example.invalid" not in body
    assert run() == ("failed", 0)  # said already
    works = True
    assert run(notify_on=False) == ("success", 0)  # a good sweep clears it, quiet or not
    works = False
    assert run() == ("failed", 1)


def test_an_unreadable_photo_list_defers_cleanup_and_allows_alerts(env, monkeypatch):
    s, db = env
    db.run("UPDATE listings SET image = 'a.jpg', photos = '[' WHERE id = 'yahoo:a1'")
    pending = s.img_dir / "pending-l.jpg"
    pending.touch()
    alerts = []

    def collect(_s, db, run_id, _check=None):
        runs.source(db, run_id, "shop", count=1)
        return [], set(), set(), {}

    def instant(db, _s):
        alerts.append(db.one("SELECT id FROM listings WHERE id = 'yahoo:a2'")["id"])
        return []

    monkeypatch.setattr(sweep, "collect", collect)
    monkeypatch.setattr(sweep, "instant", instant)
    rid = sweep.run(db, s, llm=LLM("", "", "claude"))
    assert db.one("SELECT status FROM runs WHERE id = ?", rid)["status"] == "partial"
    assert alerts == ["yahoo:a2"] and pending.exists()
    db.run("UPDATE listings SET photos = '[]' WHERE id = 'yahoo:a1'")
    assert sweep.images.prune_large(db, s.img_dir) == 1
    assert not pending.exists()
