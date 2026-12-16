"""The alert for a source failing for days names the site, not each of its searches."""

import datetime as dt

from fieldkit import notify, runs
from sakuga import ebay, sources
from sakuga.config import Settings
from sakuga.db import DB
from sakuga.ledger import SITES, SiteLedger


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
    common = Settings().common
    stuck = "mercari:魔女の宅急便 セル画"  # one search alone is not a dead site
    _run(db, 4)
    for days_ago in (2, 1):
        SiteLedger().finish(db, _run(db, days_ago, {"eBay"}, stuck), common=common)
    assert not sent
    SiteLedger().finish(db, _run(db, 0, {"eBay"}, stuck), common=common)
    assert [t for t, _ in sent] == ["Problem: eBay has failed for 3 days"]
    assert "http" not in sent[0][1]
    SiteLedger().finish(db, _run(db, 0, {"eBay"}), common=common)
    assert len(sent) == 1  # told once
    # Two sites down share one alert, still by name.
    db = DB(tmp_path / "two.db")
    for days_ago in (2, 1, 0):
        SiteLedger().finish(db, _run(db, days_ago, {"eBay", "Yahoo"}), common=common)
    title, body = sent[1]
    assert title == "Problem: 2 sources have failed for 3 days" and body.startswith("Yahoo, eBay.")
