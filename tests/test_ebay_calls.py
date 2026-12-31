"""What eBay refusing a search (429) does to the rest of the sweep."""

import dataclasses
import io
import logging
import urllib.error
from unittest.mock import MagicMock

import pytest
from fieldkit import runs
from sakuga import ebay, sweep


# a 500 costs one more call, the retry
@pytest.mark.parametrize("code, calls, read", [(429, 2, 1), (500, 69, 68)])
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
    # the searches never asked are failures, so no listing is retired
    assert (len(rows), sum(r["count"] is not None for r in rows)) == (68, read)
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


def test_a_failing_search_waits_longer_before_each_try_and_not_after_the_last(env, monkeypatch):
    s, db = env
    s = dataclasses.replace(s, tries=4)
    waits: list[float] = []

    def down(_page):
        raise RuntimeError("no results on '503 Service Unavailable'")

    monkeypatch.setattr("playwright.sync_api.sync_playwright", MagicMock())
    found = [("mandarake-shop", "Mandarake", down), ("buyee:x", "Buyee", down)]
    monkeypatch.setattr(sweep, "search_jobs", lambda *_a: found)
    monkeypatch.setattr(sweep, "gather_photos", lambda *a: None)
    monkeypatch.setattr(sweep.time, "sleep", waits.append)
    _, failed, _, _ = sweep.collect(s, db, runs.start(db))
    assert failed == {"Mandarake", "Buyee"}
    assert waits == [15, 60, 60, 5, 5, 5]
