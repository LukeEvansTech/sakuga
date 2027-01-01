"""The Reports page: each section's figures on a small invented catalogue, and its empty words.
``tests/fixtures/phone/reports.json`` is the phone's exact answer to the same catalogue."""

import datetime as dt
import functools
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sakuga import config, reports
from sakuga.db import DB
from sakuga.web import create_app

FIXTURE = Path(__file__).parent / "fixtures" / "phone" / "reports.json"
NOW = dt.datetime(2026, 3, 18, 12, tzinfo=dt.timezone.utc)  # a Wednesday
UP = "2026-03-18 11:00:00"  # seen in the last sweep


def cel(db, cel_id, franchise, first, last=UP, **more):
    row = {"id": cel_id, "franchise": franchise, "kind": "cel", "first_seen": first} | more
    row |= {"last_seen": last, "available": int(last == UP)}
    db.run(
        f"INSERT INTO cels ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", *row.values()
    )


def listing(db, lid, cel_id, yen, last=UP, **more):
    source = {"m": "Mercari", "y": "Yahoo", "e": "eBay"}[lid[0]]
    row = {"id": lid, "source": source, "cel_id": cel_id, "yen": yen, "last_seen": last} | more
    row |= {"title": "Example", "url": "https://shop.example/", "franchise": "eva", "kind": "cel"}
    row |= {"first_seen": "2026-02-17 08:00:00", "auction": int(source == "Yahoo")}
    db.run(
        f"INSERT INTO listings ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        *row.values(),
    )


@pytest.fixture
def blank(tmp_path, monkeypatch):
    monkeypatch.setenv("SAKUGA_DATA", str(tmp_path))
    s = config.load()
    return s, DB(s.common.db_path)


def seed(db):
    """Ten invented cels from Tuesday 17 February: three whole weeks before the one in progress."""
    cel(db, 1, "eva", "2026-02-17 08:00:00", baseline=1)
    listing(db, "m1", 1, 100000)
    listing(db, "y1", 1, 500)  # an auction's bid is in no price figure
    cel(db, 2, "eva", "2026-03-03 08:00:00")
    listing(db, "m2a", 2, 80000, "2026-03-04 08:00:00", active=0)  # relisted dearer
    listing(db, "m2b", 2, 120000)
    cel(db, 3, "eva", "2026-03-04 08:00:00", "2026-03-07 09:00:00", vote="good")
    listing(db, "e3", 3, 300000, "2026-03-06 09:00:00", active=0)
    listing(db, "m3", 3, 350000, "2026-03-07 09:00:00", active=0)  # gone: the lower is the price
    cel(db, 4, "eva", "2026-03-10 08:00:00")
    listing(db, "e4", 4, 200000)
    listing(db, "e4b", 4, None)  # no price read
    cel(db, 5, "eva", "2026-03-12 08:00:00", vote="good")
    listing(db, "e5", 5, 900000)  # up beside the cheaper one, which is the price
    listing(db, "m5", 5, 400000)
    cel(db, 6, "fma", "2026-03-13 08:00:00", "2026-03-14 08:00:00", vote="bad")  # only in ratings
    listing(db, "y6", 6, 1, "2026-03-14 08:00:00", active=0)
    cel(db, 7, "fma", "2026-03-16 08:00:00")  # the week in progress
    listing(db, "m7", 7, 60000)
    cel(db, 8, "eva", "2026-03-05 08:00:00", rejected=1)  # hidden: in nothing
    listing(db, "m8", 8, 9000000, ok=0)
    cel(db, 9, "pokemon", "2026-02-24 08:00:00", "2026-03-17 08:00:00")
    listing(db, "y9", 9, 30000, "2026-03-17 08:00:00", active=0)
    cel(db, 10, "fma", "2026-02-17 08:00:00", "2026-02-20 08:00:00", baseline=1)
    listing(db, "y10", 10, 1000, "2026-02-20 08:00:00", active=0)


@pytest.fixture
def seeded(blank):
    seed(blank[1])
    return blank


def section(db, title):
    return next(s for s in reports.build(db, NOW) if s["title"] == title)


def drawn(one):
    """What a section has to draw, whatever its kind."""
    if one["kind"] == "trend":
        return [p for panel in one["panels"] for p in panel["points"]]
    return one["items"] if one["kind"] == "stats" else one["rows"]


def test_the_tiles(seeded):
    assert section(seeded[1], "Cels")["items"] == [
        {"label": "For sale now", "value": "5", "note": "of 8 catalogued"},
        {"label": "New in the last 7 days", "value": "2", "note": "1 in the 7 days before"},
        {
            "label": "Typical asking price",
            "value": "¥160,000",
            "note": "median of 6 fixed prices",
        },
        {"label": "Seen on more than one site", "value": "3", "note": "matched by their photos"},
    ]


def test_a_franchise_needs_five_fixed_prices_for_its_median(seeded):
    one = section(seeded[1], "Typical asking price by franchise")
    assert one["rows"] == [
        {"label": "Eva", "value": 200000, "text": "¥200,000 · 5 cels", "share": 1.0}
    ]
    assert "fewer than 5" in one["note"]


def test_new_cels_are_counted_in_whole_weeks(seeded):
    (panel,) = section(seeded[1], "New cels each week")["panels"]
    assert [(p["at"], p["value"]) for p in panel["points"]] == [
        ("2026-02-23", 1.0),
        ("2026-03-02", 2.0),  # the hidden cel of that week is not one
        ("2026-03-09", 2.0),  # nor the one rated bad
    ]
    assert panel["sentence"] == (
        "Median new cels a week over the last 21 days is 2 (3 weeks);"
        " too few weeks in the 21 days before to compare (0)."
    )


def test_weeks_count_from_the_first_sweep_that_read_a_site(blank):
    _, db = blank
    db.run(  # the sweep that failed the week before read nothing: tracking had not begun
        "INSERT INTO runs (started, status, listings) VALUES"
        " ('2026-02-12 07:00:00', 'failed', 0), ('2026-02-17 07:00:00', 'success', 40)"
    )
    cel(db, 1, "eva", "2026-03-03 08:00:00")
    (panel,) = reports.build(db, NOW)[2]["panels"]
    assert [(p["at"], p["value"]) for p in panel["points"]] == [
        ("2026-02-23", 0.0),
        ("2026-03-02", 1.0),  # the first cel's week is a whole one, not the week tracking began
        ("2026-03-09", 0.0),
    ]


def test_asking_prices_fall_in_their_bands(seeded):
    one = section(seeded[1], "Asking prices")
    assert [(r["label"], r["value"]) for r in one["rows"]] == [
        ("Under ¥50,000", 0),
        ("¥50,000 to ¥100,000", 1),
        ("¥100,000 to ¥200,000", 2),
        ("¥200,000 to ¥400,000", 2),
        ("¥400,000 to ¥800,000", 1),
        ("¥800,000 to ¥1,600,000", 0),
        ("¥1,600,000 or more", 0),
    ]
    assert one["note"].startswith("The fixed price in yen of 6 of the 8 cels catalogued")


def test_a_cel_counts_on_each_site_it_was_seen_on(seeded):
    rows = section(seeded[1], "Where cels appear")["rows"]
    assert [(r["label"], r["value"]) for r in rows] == [("Mercari", 5), ("Yahoo", 3), ("eBay", 3)]


def test_ratings_count_the_bad_ones_too(seeded):
    one = section(seeded[1], "Your ratings by franchise")
    assert one["rows"] == [["Eva", "2", "0", "100%"], ["FMA", "0", "1", "0%"]]
    assert one["note"].startswith("3 of 9 cels rated. Share good is of those rated")


def test_time_on_sale_is_for_cels_that_left_and_were_not_there_at_the_start(seeded):
    one = section(seeded[1], "Time on sale")
    assert [(r["label"], r["value"]) for r in one["rows"]] == [
        ("Under 2 days", 0),
        ("2 to 7 days", 1),
        ("7 to 14 days", 0),
        ("14 to 21 days", 0),
        ("21 to 28 days", 1),
        ("28 days or more", 0),
    ]
    assert "the 2 cels no longer listed anywhere" in one["note"]
    assert "not a sale" in one["note"]


def test_an_empty_catalogue_says_so_in_every_section(blank):
    s, db = blank
    sections = reports.build(db, NOW)
    assert [drawn(one) for one in sections] == [[]] * 7
    page = TestClient(create_app(s, db)).get("/reports")
    assert page.status_code == 200
    for one in sections:
        assert one["empty"] != "Nothing to show yet." and one["empty"] in page.text


def test_the_page_has_its_tab_and_the_phone_is_sent_the_same_sections(seeded, monkeypatch):
    s, db = seeded
    monkeypatch.setattr(reports, "build", functools.partial(reports.build, now=NOW))
    c = TestClient(create_app(s, db))
    page = c.get("/reports")
    assert page.status_code == 200
    assert page.text.index('href="/catalogue"') < page.text.index('href="/reports"')
    assert page.text.index('href="/reports"') < page.text.index('href="/runs"')
    marked = page.text[page.text.index('aria-current="page"') - 80 :][:200]
    assert "/reports" in marked
    assert "¥200,000 · 5 cels" in page.text and "3 of 9 cels rated. " in page.text
    sent = c.get("/api/v1/reports").json()
    assert dt.datetime.fromisoformat(sent.pop("generated"))
    assert sent == {"sections": reports.build(db)}
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert sent["sections"] == fixture["sections"]
