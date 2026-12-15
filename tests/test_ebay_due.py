"""eBay is searched every two hours, and a sweep that leaves it out is a whole sweep."""

import dataclasses
import io
import logging
import urllib.error
from unittest.mock import MagicMock

import pytest
from fieldkit import runs
from sakuga import ebay, mail, sweep
from sakuga.llm import LLM

ITEM = {
    "itemId": "v1|9|0",
    "title": "Evangelion Rei production cel",
    "itemWebUrl": "https://www.ebay.co.uk/itm/9",
    "price": {"value": "100.00", "currency": "GBP"},
    "buyingOptions": ["FIXED_PRICE"],
}


@pytest.mark.parametrize(
    "clock, started, status, due",
    [
        ("2026-12-16 14:00:00", "2026-12-16 12:00:00", "success", True),
        ("2026-12-16 14:30:00", "2026-12-16 14:00:00", "success", False),
        ("2026-12-16 15:30:00", "2026-12-16 14:00:00", "partial", False),  # refused: still asked
        ("2026-12-16 14:30:00", "2026-12-16 14:00:00", "interrupted", True),
        ("2026-12-16 14:30:00", "2026-12-16 13:30:00", "success", True),  # 14:00 was missed
        ("2026-07-01 13:00:00", "2026-07-01 11:00:00", "success", True),  # 14:00 in London
        ("2026-07-01 14:00:00", "2026-07-01 13:00:00", "success", False),
    ],
)
def test_due_once_from_each_even_hour(env, clock, started, status, due):
    _, db = env
    before = runs.start(db)
    runs.source(db, before, "ebay:goku cel:1529", error="429" if status == "partial" else None)
    db.run("UPDATE runs SET started = ?, status = ? WHERE id = ?", started, status, before)
    this = runs.start(db)
    db.run("UPDATE runs SET started = ? WHERE id = ?", clock, this)
    runs.source(db, this, "ebay:goku cel:1529", count=1)  # its own searches do not count
    assert ebay.due(db, this, "Europe/London") is due


def test_a_sweep_without_ebay_is_whole(env, monkeypatch, caplog):
    s, db = env
    s = dataclasses.replace(s, ebay_client_id="id", ebay_client_secret="secret")
    db.put("baselined", True)
    db.put("baselined_sources", list(sweep.ALL_SOURCES))
    db.put("baselined_franchises", [k for k in sweep.FRANCHISES if k != "bebop"])

    def search(self, q, category, _next=""):
        self.calls += 1
        return {"itemSummaries": [ITEM] if (q, category) == ("evangelion cel", "1529") else []}

    asked = iter([False, True, False])
    others = [(name, "Yahoo", lambda _page: []) for name in sweep.sources.job_names("bebop")]
    others += [(name, "Mandarake", lambda _page: []) for name in sweep.MANDARAKE_JOBS]
    monkeypatch.setattr("playwright.sync_api.sync_playwright", MagicMock())
    monkeypatch.setattr(sweep, "jobs", lambda: others)
    monkeypatch.setattr(sweep, "gather_photos", lambda *a: None)
    monkeypatch.setattr(sweep, "to_check", lambda db: [])
    monkeypatch.setattr(sweep.images, "download", lambda *a, **k: ("", ""))
    monkeypatch.setattr(ebay.Client, "search", search)
    monkeypatch.setattr(ebay, "due", lambda *a: next(asked))
    caplog.set_level(logging.INFO, logger="sakuga.sweep")

    def run():
        caplog.clear()
        rid = sweep.run(db, s, notify_on=False, llm=LLM("", "", "claude"))
        assert db.one("SELECT status FROM runs WHERE id = ?", rid)["status"] == "success"
        n = db.one(
            "SELECT COUNT(*) n FROM run_sources WHERE run_id = ? AND name LIKE 'ebay:%'", rid
        )["n"]
        assert f"sweep {rid}: {n} eBay calls" in caplog.text
        return n

    assert run() == 0
    # a new franchise stays quiet until eBay has read it too, or its old cels there read as new
    assert "bebop" not in db.get("baselined_franchises", [])
    assert run() == 48
    assert "bebop" in db.get("baselined_franchises", [])
    assert run() == 0
    assert db.one("SELECT active FROM listings WHERE id = 'ebay:9'")["active"] == 1
    g = mail.gather(db)
    assert not g["failed_sources"] and not g["bad_runs"]
    assert mail.health_text(g) == "3 sweeps ran."


# a 500 costs one more call, the retry
@pytest.mark.parametrize("code, calls, read", [(429, 2, 1), (500, 49, 48)])
def test_a_429_ends_ebay_for_the_sweep(env, monkeypatch, caplog, code, calls, read):
    s, db = env
    s = dataclasses.replace(s, ebay_client_id="id", ebay_client_secret="secret", tries=3)
    asked = []

    def urlopen(req, timeout=0):
        del timeout
        asked.append(req.full_url)
        if len(asked) == 2:
            raise urllib.error.HTTPError(req.full_url, code, "no", {}, None)
        return io.BytesIO(b"{}")

    monkeypatch.setattr("playwright.sync_api.sync_playwright", MagicMock())
    monkeypatch.setattr(sweep, "jobs", lambda: [])
    monkeypatch.setattr(sweep, "gather_photos", lambda *a: None)
    monkeypatch.setattr(sweep.time, "sleep", lambda _s: None)
    monkeypatch.setattr(ebay.Client, "_get_token", lambda _self: "token")
    monkeypatch.setattr(ebay.urllib.request, "urlopen", urlopen)
    caplog.set_level(logging.INFO, logger="sakuga.sweep")
    rid = runs.start(db)
    _, failed, _, _ = sweep.collect(s, db, rid)
    rows = db.all("SELECT count FROM run_sources WHERE run_id = ?", rid)
    # the searches never asked are failures, so no listing is retired and the email says so
    assert (len(rows), sum(r["count"] is not None for r in rows)) == (48, read)
    assert failed == ({"eBay"} if code == 429 else set())
    assert len(asked) == calls
    assert f"{len(asked)} eBay calls" in caplog.text


def test_a_429_at_sign_in_is_not_retried(monkeypatch):
    def urlopen(req, timeout=0):
        del timeout
        raise urllib.error.HTTPError(req.full_url, 429, "no", {}, None)

    monkeypatch.setattr(ebay.urllib.request, "urlopen", urlopen)
    client = ebay.Client("id", "secret")
    with pytest.raises(urllib.error.HTTPError):
        client.search("goku cel", "1529")
    assert client.refused and client.calls == 0
