"""The phone's JSON. ``tests/fixtures/phone/*.json`` are the exact answers to invented data; the
phone app decodes copies of the same files."""

import datetime as dt
import json
import os
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from fieldkit import runs
from sakuga import catalog, config, sweep, views, web
from sakuga.db import DB
from sakuga.web import create_app

FIXTURES = Path(__file__).parent / "fixtures" / "phone"
NOW = "2026-01-03 09:00:00"
NEXT = dt.datetime(2026, 1, 3, 9, 30, tzinfo=dt.timezone.utc)
IMG = "a1b2c3d4e5f6a1b2c3d4e5f6.jpg"
IMG2 = "0123456789abcdef01234567.jpg"


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def cel(db, cel_id, franchise, kind, title, first, last, available=1, image="", **kw):
    row = {
        "id": cel_id,
        "franchise": franchise,
        "kind": kind,
        "title_en": title,
        "title_jp": kw.pop("title_jp", ""),
        "image": image,
        "first_seen": first,
        "last_seen": last,
        "available": available,
        **kw,
    }
    db.run(
        f"INSERT INTO cels ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", *row.values()
    )


def listing(db, lid, source, cel_id, yen, first, last, active=1, gbp=None, image="", **kw):
    row = {
        "id": lid,
        "source": source,
        "cel_id": cel_id,
        "title": "Example listing",
        "url": f"https://shop.example/item/{lid.split(':')[1]}",
        "yen": yen,
        "gbp": gbp,
        "franchise": "eva",
        "kind": "cel",
        "image": image,
        "first_seen": first,
        "last_seen": last,
        "active": active,
        **kw,
    }
    db.run(
        f"INSERT INTO listings ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        *row.values(),
    )


def seed(db):
    """Four invented cels on three invented days, one digest, two sweeps."""
    cel(
        db,
        1,
        "eva",
        "cel",
        "Example pilot in a hangar",
        "2026-01-01 08:00:00",
        NOW,
        image=IMG,
        title_jp="セル画　例",
        notes="A production cel with its background; not a print.",
        digest_id=1,
    )
    listing(
        db,
        "yahoo:x1",
        "Yahoo",
        1,
        120000,
        "2026-01-01 08:00:00",
        NOW,
        image=IMG,
        info="auction · 3 bids",
        auction=1,
    )
    listing(
        db, "mercari:m1", "Mercari", 1, 150000, "2026-01-02 10:00:00", NOW, gbp=750.0, image=IMG2
    )
    db.run(
        "INSERT INTO prices (listing_id, seen, yen) VALUES ('yahoo:x1', ?, 100000)",
        "2026-01-01 08:00:00",
    )
    db.run(
        "INSERT INTO prices (listing_id, seen, yen) VALUES ('yahoo:x1', ?, 120000)",
        "2026-01-02 08:00:00",
    )
    cel(
        db,
        2,
        "fma",
        "genga",
        "Example sketch of a brother",
        "2026-01-01 09:00:00",
        "2026-01-02 09:00:00",
        available=0,
        digest_id=1,
    )
    listing(
        db,
        "ebay:e2",
        "eBay",
        2,
        None,
        "2026-01-01 09:00:00",
        "2026-01-02 09:00:00",
        active=0,
        gbp=40.0,
    )
    cel(db, 3, "eva", "cel", "Example cel of a red unit", "2026-01-03 07:00:00", NOW, gainax=1)
    listing(db, "mandarake:s3", "Mandarake", 3, 30000, "2026-01-03 07:00:00", NOW)
    cel(db, 4, "eva", "cel", "Example cel, hidden", "2026-01-03 07:00:00", NOW, rejected=1)
    db.run(
        "INSERT INTO digests (id, created, cels, result) VALUES (1, ?, 2, 'sent')",
        "2026-01-02 08:00:00",
    )
    db.run(
        "INSERT INTO mail_editions (id, created, selection) VALUES (1, ?, ?)",
        "2026-01-02 08:00:00",
        json.dumps(
            [
                (r["id"], r["instance"])
                for r in db.all("SELECT * FROM cels WHERE id IN (1,2,4) ORDER BY id DESC")
            ]
        ),
    )
    db.run(
        "INSERT INTO runs (id, started, finished, status, trigger, listings, alerts)"
        " VALUES (1, '2026-01-03 07:00:00', '2026-01-03 07:03:10', 'partial', 'schedule', 4, '')"
    )
    db.run(
        "INSERT INTO run_sources (run_id, name, count, seconds) VALUES (1, 'Yahoo eva', 3, 12.5)"
    )
    db.run(
        "INSERT INTO run_sources (run_id, name, count, error, seconds)"
        " VALUES (1, 'Mercari eva', NULL, 'TimeoutError', 30.0)"
    )


@pytest.fixture
def made(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith(("SAKUGA_", "EBAY_")) or name in ("APPRISE_URLS", "APP_VERSION"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("SAKUGA_DATA", str(tmp_path))
    days = views.days_between
    monkeypatch.setattr(views, "days_between", lambda a, b=None: days(a, b or NOW))
    monkeypatch.setattr(web.scheduler, "start", lambda *a, **k: None)
    monkeypatch.setattr(web.scheduler, "missed", lambda *a, **k: False)
    monkeypatch.setattr(web.scheduler, "next_time", lambda *a: NEXT)
    s = config.load()
    db = DB(s.common.db_path)
    seed(db)
    return TestClient(create_app(s, db, start_scheduler=True)), db


@pytest.mark.parametrize(
    "path, name",
    [
        ("/api/v1/status", "status.json"),
        ("/api/v1/runs", "runs.json"),
        ("/api/v1/today", "today.json"),
        ("/api/v1/digest/1", "digest.json"),
        ("/api/v1/filters", "filters.json"),
        ("/api/v1/cels", "cels.json"),
        ("/api/v1/cels?show=all&sort=price_desc&kind=genga", "cels-gone-genga.json"),
        ("/api/v1/cels/1", "cel.json"),
    ],
)
def test_answers_match_their_fixtures(made, path, name):
    c, _ = made
    r = c.get(path)
    assert r.status_code == 200, r.text
    assert r.json() == fixture(name)


def test_rare_note_and_second_page_use_batched_sightings(made, monkeypatch):
    client, db = made
    with db.tx() as conn:
        conn.executemany(
            "INSERT INTO cels (id,franchise,kind,title_en,notes,first_seen,last_seen)"
            " VALUES (?, 'eva', 'cel', 'Invented', ?, ?, ?)",
            [(i, "rareword" if i == 9 else "", NOW, NOW) for i in range(5, 1005)],
        )
        conn.executemany(
            "INSERT INTO listings (id,source,cel_id,title,url,yen,franchise,kind,first_seen,last_seen)"
            " VALUES (?, 'Yahoo', ?, 'Sample', 'https://shop.example/', 1000, 'eva', 'cel', ?, ?)",
            [(f"y:{i}", i, NOW, NOW) for i in range(5, 1005)],
        )
    reads = []
    original = db.all

    def counted(sql, *args):
        if "FROM listings l" in sql:
            reads.append(sql)
        return original(sql, *args)

    monkeypatch.setattr(db, "all", counted)
    rare = client.get("/api/v1/cels?q=rareword").json()
    assert rare["total"] == 1 and rare["items"][0]["id"] == 9
    assert len(reads) == 3
    reads.clear()
    broad = client.get("/api/v1/cels?q=Invented&page=2").json()
    assert broad["total"] == 1000
    assert [x["id"] for x in broad["items"]] == list(range(954, 904, -1))
    assert len(reads) == 3
    reads.clear()
    past = client.get("/api/v1/cels?q=Invented&page=21").json()
    assert past["items"] == [] and past["total"] == 1000 and past["pages"] == 20
    assert len(reads) == 3
    reads.clear()
    assert client.get("/api/v1/cels").status_code == 200
    assert len(reads) == 1
    reads.clear()
    assert 'href="/cel/9"' in client.get("/catalogue?q=rareword").text
    assert len(reads) == 3


def test_web_detail_distinguishes_current_and_last_listed_prices(made):
    client, _ = made
    live = client.get("/cel/1").text
    assert "Price now" in live and "Last listed price" not in live
    assert "¥100,000 → ¥120,000" in live and "<summary>Earlier prices</summary>" in live
    gone = client.get("/cel/2").text
    assert "Last listed price" in gone and "Price now" not in gone


def test_the_catalogue_pages_in_the_same_order_as_the_page(made):
    c, db = made
    for i in range(5, 60):
        cel(db, i, "eva", "cel", f"Example filler {i}", "2025-12-01 00:00:00", NOW)
    one, two = c.get("/api/v1/cels").json(), c.get("/api/v1/cels?page=2").json()
    assert (one["total"], one["pages"], len(one["items"]), len(two["items"])) == (57, 2, 50, 7)
    ids = [x["id"] for x in one["items"] + two["items"]]
    assert len(set(ids)) == 57
    page = c.get("/catalogue").text
    positions = [page.index(f'href="/cel/{i}"') for i in ids]
    assert positions == sorted(positions)  # the phone's order is the page's
    past = c.get("/api/v1/cels?page=9").json()
    assert past["items"] == [] and past["pages"] == 2


@pytest.mark.parametrize(
    "path, error",
    [
        ("/api/v1/cels?page=0", "Page must be a whole number from 1."),
        ("/api/v1/cels?page=x", "Page must be a whole number from 1."),
        ("/api/v1/cels?franchise=nope", "Franchise must be one of: "),
        ("/api/v1/cels?source=Amazon", "Source must be one of: Yahoo, Mercari, "),
        ("/api/v1/cels?show=", "Show must be one of: available, gone, good, bad, all"),
        ("/api/v1/cels?sort=cheapest", "Sort must be one of: "),
        ("/api/v1/runs?page=-1", "Page must be a whole number from 1."),
    ],
)
def test_a_bad_filter_or_page_is_a_400(made, path, error):
    r = made[0].get(path)
    assert r.status_code == 400 and r.json()["error"].startswith(error), r.text


def test_an_empty_filter_is_all(made):
    c, _ = made
    assert c.get("/api/v1/cels?franchise=&source=&kind=").json() == fixture("cels.json")


@pytest.mark.parametrize("cel_id", ["99", "4x", "١", "9" * 40])
def test_an_unknown_cel_is_a_404(made, cel_id):
    r = made[0].get(f"/api/v1/cels/{cel_id}")
    assert r.status_code == 404 and r.json() == {"error": "No such cel."}


def test_unknown_route_and_method_keep_the_error_shape(made):
    c, _ = made
    assert c.get("/api/v1/nothing").json() == {"error": "Not Found."}
    r = c.get("/api/v1/sweep")
    assert r.status_code == 405 and r.json() == {"error": "Method Not Allowed."}


def test_sweep_now_starts_one_and_refuses_a_second(made, monkeypatch):
    c, db = made
    inside, release = threading.Event(), threading.Event()

    def slow(*_a):
        inside.set()
        release.wait(5)
        return 1

    monkeypatch.setattr(sweep, "_sweep", slow)
    first = c.post("/api/v1/sweep")
    assert first.status_code == 202 and first.json() == {"started": True}
    assert inside.wait(5)
    try:
        assert c.get("/api/v1/status").json()["running"] is True
        second = c.post("/api/v1/sweep")
        assert second.status_code == 422
        assert second.json() == fixture("refused.json")
        pressed = c.post("/runs/now", follow_redirects=False)  # the page's button
        assert pressed.headers["location"] == "/runs?run=busy"
    finally:
        release.set()
    for _ in range(250):
        if not runs.busy(db):
            break
        threading.Event().wait(0.02)
    assert not runs.busy(db)


@pytest.mark.usefixtures("made")
def test_no_secret_reaches_the_phone(monkeypatch, tmp_path):
    monkeypatch.setenv("APPRISE_URLS", "pover://user-secret@token-secret")
    monkeypatch.setenv("SAKUGA_LLM_KEY", "key-secret")
    monkeypatch.setenv("EBAY_CLIENT_SECRET", "ebay-secret")
    monkeypatch.setenv("SAKUGA_DATA", str(tmp_path / "other"))
    s = config.load()
    db = DB(s.common.db_path)
    seed(db)
    c = TestClient(create_app(s, db))
    for path in (
        "/api/v1/status",
        "/api/v1/runs",
        "/api/v1/today",
        "/api/v1/filters",
        "/api/v1/cels",
        "/api/v1/cels/1",
    ):
        assert "secret" not in c.get(path).text, path


def test_pictures_are_the_pages_own_image_route(made):
    c, _ = made
    s = config.load()
    (s.img_dir / IMG).write_bytes(b"\xff\xd8 invented")
    body = c.get("/api/v1/cels/1").json()
    assert body["picture"] == f"/img/{IMG}"
    assert body["photos"] == [f"/img/{IMG}", f"/img/{IMG2}"]
    assert c.get(body["picture"]).content == b"\xff\xd8 invented"


def test_pages_show_the_words_the_phone_is_sent(made):
    c, _ = made
    catalogue = c.get("/catalogue?show=all").text
    for card in c.get("/api/v1/cels?show=all").json()["items"]:
        line = card["franchise_label"]
        line += f" · {card['tile_kind']}" if card["tile_kind"] else ""
        line += f" · {card['gainax_word']}" if card["gainax_word"] else ""
        assert f'<span class="muted">{line}</span>' in catalogue, line
        if card["days_label"]:
            assert f'<span class="muted num">{card["days_label"]}</span>' in catalogue
    assert '<span class="no-ph">No photo</span>' in catalogue
    for cel_id in (1, 2, 3):
        body = c.get(f"/api/v1/cels/{cel_id}").json()
        page = c.get(f"/cel/{cel_id}").text
        assert f"<dd>{body['kind_text']}</dd>" in page
        assert f'<dd class="num">{body["on_market_label"]}</dd>' in page
        assert (body["no_photos_text"] is None) == (body["photos"] != [])
        if body["no_photos_text"]:
            assert f'<p class="muted">{body["no_photos_text"]}</p>' in page
    assert c.get("/catalogue").text.count('<option value="" selected>All</option>') == 3
    assert c.get("/api/v1/filters").json()["all_labels"] == {
        "franchise": "All",
        "source": "All",
        "kind": "All",
    }


def test_price_site_and_terms_words_come_from_one_place(made, monkeypatch):
    _, db = made
    cel(db, 9, "eva", "cel", "Invented cel with no price", NOW, NOW)
    monkeypatch.setattr(views, "NO_PRICE", "Price not known")
    monkeypatch.setattr(catalog, "site", lambda source: f"Site {source}")
    monkeypatch.setattr(views, "details", lambda _x: "Terms here")
    c = TestClient(create_app(config.load(), db))
    card = next(x for x in c.get("/api/v1/cels?show=all").json()["items"] if x["id"] == 9)
    assert card["price"]["text"] == "Price not known"
    assert "Price not known" in c.get("/catalogue?show=all").text
    body, page = c.get("/api/v1/cels/1").json(), c.get("/cel/1").text
    assert body["sightings"]
    for x in body["sightings"]:
        assert x["site"] == f"Site {x['source']}" and f"Open on Site {x['source']}" in page
        assert x["details"] == "Terms here"
    assert "Terms here" in page


def test_the_runs_page_shows_run_lengths_with_their_seconds(made):
    c, _ = made
    page = c.get("/runs").text
    assert "3 min 10 s" in page  # the run, 07:00:00 to 07:03:10
    assert '<details class="fold">' in page and "Sources" in page
    assert "Yahoo eva: ok, 3 listings" in page and "Mercari eva: FAILED (TimeoutError)" in page
