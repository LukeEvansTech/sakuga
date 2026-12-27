"""A listing that cannot be stored is left out, and the rest of the sweep goes on."""

import sqlite3
from unittest.mock import MagicMock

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


@pytest.mark.parametrize("same_sweep", [True, False])
@pytest.mark.parametrize("retry", [False, True])
def test_a_first_read_keeps_its_photo_after_a_failed_insert(env, monkeypatch, same_sweep, retry):
    s, db = env
    llm = LLM("", "", "claude")
    first = _two_new()[0]
    relist = Raw("yahoo:again", "Yahoo", first.title, first.url, yen=first.yen)
    photo = "0f" * 8
    monkeypatch.setattr(sweep.images, "download_main", lambda *_: ("photo.jpg", photo))
    monkeypatch.setattr(sweep, "json_text", _fails_once(sweep.json_text))
    raws = [first, relist] if same_sweep else [first]
    if retry:
        db.put(sweep.QUIET_HELD, [[first.id, ""]])
    quiet = set() if retry else {"Mercari"}
    got = sweep.ingest(db, s, llm, raws, 200.0, False, quiet=quiet)
    assert got["lost"] == {first.id} and not got["new_cels"]
    assert dict(db.get(sweep.QUIET_HELD, []))[first.id] == photo
    if not same_sweep:
        got = sweep.ingest(db, s, llm, [relist], 200.0, False)
        assert not got["new_cels"]
    assert db.one("SELECT baseline FROM cels WHERE franchise = 'pokemon'")["baseline"] == 1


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


def test_photo_checks_leave_out_only_the_listing_that_failed(env, monkeypatch):
    s, db = env
    first, second = _two_new()
    jobs = [("shop", "Mercari", lambda _: [first, second])]
    monkeypatch.setattr("playwright.sync_api.sync_playwright", MagicMock())
    monkeypatch.setattr(sweep, "search_jobs", lambda *_: jobs)
    monkeypatch.setattr(sweep, "to_check", lambda _: [])
    monkeypatch.setattr(sweep.filters, "classify", _fails_once(sweep.filters.classify))
    alert = MagicMock(return_value=[])
    monkeypatch.setattr(sweep, "instant", alert)
    rid = sweep.run(db, s, llm=LLM("", "", "claude"))
    assert db.one("SELECT status FROM runs WHERE id = ?", rid)["status"] == "partial"
    assert not db.one("SELECT id FROM listings WHERE id = ?", first.id)
    assert db.one("SELECT id FROM listings WHERE id = ?", second.id)
    assert first.id in dict(db.get(sweep.QUIET_HELD, []))
    alert.assert_called_once_with(db, s)


def test_photo_checks_still_report_a_database_outage(env, monkeypatch):
    _, db = env

    def offline(*_):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "one", offline)
    with pytest.raises(sqlite3.OperationalError):
        sweep.gather_photos(None, db, _two_new())


@pytest.mark.parametrize(("franchise", "baseline"), [("pokemon", True), ("fma", False)])
def test_a_photo_retry_observes_the_first_read(env, monkeypatch, franchise, baseline):
    s, db = env
    llm = LLM("", "", "claude")
    raw = _two_new()[0]
    monkeypatch.setattr(sweep.filters, "classify", _fails_once(sweep.filters.classify))
    sweep.gather_photos(None, db, [raw])
    got = sweep.ingest(db, s, llm, [raw], 200.0, False, quiet_franchises={franchise})
    assert got["lost"] == {raw.id}

    sweep.gather_photos(None, db, [raw])
    got = sweep.ingest(db, s, llm, [raw], 200.0, False)
    assert not got["lost"] and bool(got["new_cels"]) != baseline
    assert db.one("SELECT baseline FROM cels WHERE franchise = 'pokemon'")["baseline"] == baseline
    assert db.get(sweep.QUIET_PENDING, []) == []
