"""A listing that cannot be stored is left out, and the rest of the sweep goes on."""

import sqlite3

import pytest
from sakuga import sweep
from sakuga.llm import LLM
from sakuga.sources import Raw


def _fails_once(real):
    """real, except that its first call raises."""
    calls = []

    def fake(*a, **k):
        calls.append(a)
        if len(calls) == 1:
            raise ValueError("not this one")
        return real(*a, **k)

    return fake


def _two_new():
    return [
        Raw("mercari:n1", "Mercari", "ポケモン ピカチュウ セル画", "https://x.invalid/1", yen=9000),
        Raw("mercari:n2", "Mercari", "魔女の宅急便 キキ セル画", "https://x.invalid/2", yen=9000),
    ]


def test_a_listing_that_cannot_be_stored_is_left_out_and_tried_again(env, monkeypatch):
    s, db = env
    llm = LLM("", "", "claude")
    monkeypatch.setattr(sweep, "json_text", _fails_once(sweep.json_text))
    got = sweep.ingest(db, s, llm, _two_new(), 200.0, False)
    assert got["lost"] == {"mercari:n1"} and got["seen"] == {"mercari:n1", "mercari:n2"}
    assert got["kept"] == 1 and len(got["new_cels"]) == 1
    assert db.one("SELECT id FROM listings WHERE id = 'mercari:n1'") is None
    assert db.one("SELECT COUNT(*) AS n FROM cels")["n"] == 4  # no cel without its listing
    got = sweep.ingest(db, s, llm, _two_new(), 200.0, False)
    assert not got["lost"] and got["kept"] == 2 and len(got["new_cels"]) == 1


def test_a_listing_left_out_of_a_quiet_read_stays_quiet(env, monkeypatch):
    s, db = env
    llm = LLM("", "", "claude")
    monkeypatch.setattr(sweep, "json_text", _fails_once(sweep.json_text))
    sweep.ingest(db, s, llm, _two_new(), 200.0, False, quiet={"Mercari"})
    got = sweep.ingest(db, s, llm, _two_new(), 200.0, False)
    assert not got["lost"] and not got["new_cels"]
    assert db.one("SELECT baseline FROM cels WHERE franchise = 'pokemon'")["baseline"] == 1
    assert db.get(sweep.QUIET_HELD, None) == []


def test_backfill_goes_on_after_a_listing_that_cannot_be_stored(env, monkeypatch):
    s, db = env
    db.run("UPDATE listings SET image = 'a.jpg'")
    llm = LLM("", "", "claude")
    verdict = {"kind": "cel", "franchise": "eva"}
    monkeypatch.setattr(llm, "classify", _fails_once(lambda *_a, **_k: verdict))
    lost: set[str] = set()
    assert sweep.backfill(db, llm, s, lost=lost) == 3
    assert len(lost) == 1
    assert sweep.backfill(db, llm, s) == 1  # asked again


def test_a_database_that_cannot_be_written_ends_the_sweep(env, monkeypatch):
    s, db = env

    def full(*_a):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(sweep, "json_text", full)
    with pytest.raises(sqlite3.OperationalError):
        sweep.ingest(db, s, LLM("", "", "claude"), _two_new(), 200.0, False)
