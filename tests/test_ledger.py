"""The alert for a source failing for days names the site, not each of its searches."""

import datetime as dt

from fastapi.testclient import TestClient
from fieldkit import notify, runs
from sakuga import ebay, sources
from sakuga.config import Settings
from sakuga.db import DB
from sakuga.ledger import SITES, WATCH
from sakuga.web import create_app


def _run(db, days_ago, dead=(), one_dead=""):
    run_id = runs.start(db)
    when = dt.datetime(2026, 1, 10, 12) - dt.timedelta(days=days_ago)  # midday: no clock change
    db.run("UPDATE runs SET started = ? WHERE id = ?", when.strftime("%Y-%m-%d %H:%M:%S"), run_id)
    for name, family, _ in sources.jobs() + ebay.jobs(ebay.Client("a", "b")):
        bad = family in dead or name == one_dead
        runs.source(db, run_id, name, None if bad else 5, "HTTPError: https://x" if bad else None)
    return run_id


def test_every_search_belongs_to_its_site():
    for name, family, _ in sources.jobs() + ebay.jobs(ebay.Client("a", "b")):
        assert SITES[name.split(":")[0]] == family, name


def test_a_dead_site_is_one_name_in_the_alert(tmp_path, monkeypatch):
    db = DB(tmp_path / "t.db")
    sent = []
    monkeypatch.setattr(
        notify, "_send", lambda _u, title, body, *a: sent.append((title, body)) or ("sent", True)
    )
    monkeypatch.setattr(runs, "now", lambda: "2026-01-10 13:00:00")
    common = Settings().common
    stuck = "mercari:魔女の宅急便 セル画"  # one search alone is not a dead site
    _run(db, 4)
    for days_ago in (2, 1):
        runs.finish(db, _run(db, days_ago, {"eBay"}, stuck), common=common, sources=WATCH)
    assert not sent
    runs.finish(db, _run(db, 0, {"eBay"}, stuck), common=common, sources=WATCH)
    assert [t for t, _ in sent] == ["Problem: eBay has failed for 3 days"]
    assert "http" not in sent[0][1]
    runs.finish(db, _run(db, 0, {"eBay"}), common=common, sources=WATCH)
    assert len(sent) == 1  # told once
    # Two sites down share one alert, still by name.
    db = DB(tmp_path / "two.db")
    for days_ago in (2, 1, 0):
        runs.finish(db, _run(db, days_ago, {"eBay", "Yahoo"}), common=common, sources=WATCH)
    title, body = sent[1]
    assert title == "Problem: 2 sources need a look"
    assert "Yahoo: It could not be read, for 3 days." in body and "eBay: " in body


def test_every_site_says_whether_it_works(tmp_path):
    db = DB(tmp_path / "t.db")
    runs.finish(db, _run(db, 0, {"eBay"}), sources=WATCH)
    db.run("UPDATE runs SET started = finished")
    client = TestClient(create_app(Settings(), db))
    assert "See each source" in client.get("/runs").text
    page = client.get("/runs/sources").text
    assert all(site in page for site in SITES.values()) and "buyee" not in page
    found = client.get("/api/v1/source-health").json()["items"]
    assert {i["name"]: i["state"] for i in found}["eBay"] == "check"
    assert len(found) == len(set(SITES.values()))
    assert 'fieldkit_source_state{source="Mercari",state="ok"} 1' in client.get("/metrics").text
