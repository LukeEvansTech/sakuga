"""Larger photos: the address mapping, the fallback, the two files, the page and the back-fill."""

import io
import json
import urllib.error

import pytest
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin
from sakuga import images, sweep
from sakuga.__main__ import main
from sakuga.db import DB
from sakuga.llm import LLM
from sakuga.sources import Raw
from sakuga.web import create_app

EBAY = "https://i.ebayimg.com/images/g/abcDEF/s-l225.jpg"
EBAY_BIG = "https://i.ebayimg.com/images/g/abcDEF/s-l1600.jpg"
MERC = "https://static.mercdn.net/thumb/item/webp/m12345678901_1.jpg?1700000000"
MERC_BIG = "https://static.mercdn.net/item/detail/orig/photos/m12345678901_1.jpg"


def jpeg(w, h, colour=(200, 40, 40)):
    img = Image.new("RGB", (w, h), colour)
    for x in range(0, w, max(1, w // 7)):  # some structure for the hash
        img.paste((10, 10, 10), (x, 0, x + max(1, w // 20), h))
    out = io.BytesIO()
    img.save(out, "JPEG")
    return out.getvalue()


@pytest.mark.parametrize(
    "url, big",
    [
        (EBAY, EBAY_BIG),
        ("https://i.ebayimg.com/images/g/abcDEF/s-l800.jpg", EBAY_BIG),
        (MERC, MERC_BIG),
        (MERC_BIG, MERC_BIG),
        (
            "https://cdnimg.buyee.jp/item/image/abc.jpg",
            "https://cdnimg.buyee.jp/item/image/abc.jpg",
        ),
        (
            "https://img.mandarake.co.jp/aucimg/9/3/6/5/0002869365.jpeg",
            "https://img.mandarake.co.jp/aucimg/9/3/6/5/0002869365.jpeg",
        ),
        (
            "https://img.mandarake.co.jp/webshopimg/01/00/544/0100563544/s_01005635447.jpg",
            "https://img.mandarake.co.jp/webshopimg/01/00/544/0100563544/01005635447.jpg",
        ),
        (
            "https://assets.mercari-shops-static.com/-/small/plain/2JYS.jpg@webp",
            "https://assets.mercari-shops-static.com/-/large/plain/2JYS.jpg@webp",
        ),
        ("https://example.invalid/s-l225.jpg", "https://example.invalid/s-l225.jpg"),
    ],
)
def test_larger_maps_known_small_addresses_only(url, big):
    assert images.larger(url) == big


def fake_fetch(monkeypatch, answers):
    """answers: url -> bytes, or an exception to raise. Records the urls asked for."""
    asked = []

    def fetch(url, referer=""):  # pylint: disable=unused-argument
        asked.append(url)
        a = answers[url]
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(images, "fetch", fetch)
    return asked


def http(code):
    return urllib.error.HTTPError("u", code, "x", None, None)  # type: ignore[arg-type]


def test_download_takes_the_larger_address_first(tmp_path, monkeypatch):
    asked = fake_fetch(monkeypatch, {EBAY_BIG: jpeg(1600, 1200)})
    name, _ = images.download(EBAY, tmp_path)
    assert asked == [EBAY_BIG] and (tmp_path / images.large_name(name)).exists()


def test_download_falls_back_to_the_address_given(tmp_path, monkeypatch):
    asked = fake_fetch(monkeypatch, {EBAY_BIG: http(404), EBAY: jpeg(225, 225)})
    name, _ = images.download(EBAY, tmp_path)
    assert asked == [EBAY_BIG, EBAY] and (tmp_path / name).exists()
    assert not (tmp_path / images.large_name(name)).exists()  # 225px: no larger copy


def test_a_fallback_keeps_gone_and_try_again_apart(tmp_path, monkeypatch):
    fake_fetch(monkeypatch, {EBAY_BIG: http(404), EBAY: http(404)})
    assert images.download_more(EBAY, tmp_path) == ""  # gone for good
    fake_fetch(monkeypatch, {EBAY_BIG: http(404), EBAY: http(500)})
    assert images.download_more(EBAY, tmp_path) is None  # try again
    fake_fetch(monkeypatch, {EBAY_BIG: http(500), EBAY: jpeg(225, 225)})
    assert images.download_more(EBAY, tmp_path)


def test_two_files_and_the_hash_unchanged(tmp_path):
    raw = jpeg(2000, 1000)
    name, h = images.store(raw, tmp_path)
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    assert h == images.phash(img)
    assert Image.open(tmp_path / name).size == (640, 320)
    assert Image.open(tmp_path / images.large_name(name)).size == (1600, 800)
    assert not list(tmp_path.glob("*.tmp"))
    small, _ = images.store(jpeg(600, 400), tmp_path)
    assert not (tmp_path / images.large_name(small)).exists()


def png_with_comment(w, h):
    text = PngImagePlugin.PngInfo()
    text.add_text("comment", "a short note")
    out = io.BytesIO()
    Image.new("RGB", (w, h), (200, 40, 40)).save(out, "PNG", pnginfo=text)
    return out.getvalue()


def test_a_photo_is_saved_without_the_comment_of_its_source(tmp_path):
    raw = png_with_comment(800, 400)
    assert Image.open(io.BytesIO(raw)).info["comment"] == "a short note"
    name, _ = images.store(raw, tmp_path)
    for file in (name, images.large_name(name)):
        saved = Image.open(tmp_path / file)
        assert saved.format == "JPEG" and "comment" not in saved.info


def test_a_photo_with_a_comment_keeps_its_size(tmp_path):
    name, _ = images.store(png_with_comment(300, 200), tmp_path)
    assert Image.open(tmp_path / name).size == (300, 200)


def test_grid_photos_open_apart_from_cel_links_and_votes(env):
    s, db = env
    big, plain = "a" * 24 + ".jpg", "b" * 24 + ".jpg"
    (s.img_dir / images.large_name(big)).write_bytes(jpeg(960, 1280))
    db.run("UPDATE cels SET image = ? WHERE id = 2", big)
    db.run("UPDATE cels SET image = ? WHERE id = 3", plain)
    selection = [[c["id"], c["instance"]] for c in db.all("SELECT id, instance FROM cels")]
    db.run(
        "INSERT INTO mail_editions (id, created, selection) VALUES (1, datetime('now'), ?)",
        json.dumps(selection),
    )
    client = TestClient(create_app(s, db))
    for path in ("/today", "/catalogue", "/digest/1"):
        page = client.get(path).text
        for cel_id, name, full in ((2, big, images.large_name(big)), (3, plain, plain)):
            tile = page.split(f'id="c{cel_id}"', 1)[1].split("</li>", 1)[0]
            photo, link = tile.split(f'<a class="cell-link" href="/cel/{cel_id}">')
            assert f'popovertarget="fk-zoom-cel-{cel_id}"' in photo
            assert page.count(f'id="fk-zoom-cel-{cel_id}" popover') == 1
            assert f'src="/img/{name}"' in photo and f'src="/img/{full}"' in photo
            text, actions = link.split("</a>")
            assert f"Rei Ayanami {cel_id}" in text and "<button" not in text
            assert (f'action="/cel/{cel_id}/vote"' in actions) == (path != "/digest/1")
    missing = client.get("/catalogue").text.split('id="c1"', 1)[1].split("</li>", 1)[0]
    assert "No photo" in missing and 'href="/cel/1"' in missing and "popovertarget" not in missing


def test_the_cel_page_opens_the_larger_copy(env):
    s, db = env
    big, plain = "a" * 24 + ".jpg", "b" * 24 + ".jpg"
    for n in (big, images.large_name(big), plain):
        (s.img_dir / n).write_bytes(jpeg(10, 10))
    db.run("UPDATE listings SET image = ? WHERE cel_id = 3 AND source = 'Yahoo'", big)
    db.run("UPDATE listings SET image = ? WHERE cel_id = 3 AND source = 'Mercari'", plain)
    c = TestClient(create_app(s, db))
    page = c.get("/cel/3").text
    assert 'popovertarget="fk-zoom-1"' in page and 'popovertarget="fk-zoom-2"' in page
    assert f'src="/img/{images.large_name(big)}"' in page
    assert page.count(f'src="/img/{plain}"') == 3  # small, waiting and full: no larger copy
    assert 'href="/img/' not in page
    assert c.get(f"/img/{images.large_name(big)}").status_code == 200
    assert c.get(f"/img/{big}.tmp").status_code == 404
    # kept by the browser and the phone for a year, never by a shared cache; unchanged is a 304
    got = c.get(f"/img/{big}")
    kept = got.headers["cache-control"]
    assert "private" in kept and "immutable" in kept and "public" not in kept
    assert c.get(f"/img/{big}", headers={"If-None-Match": got.headers["etag"]}).status_code == 304
    cel = c.get("/api/v1/cels/3").json()
    assert dict(zip(cel["photos"], cel["photos_full"])) == {
        f"/img/{big}": f"/img/{images.large_name(big)}",
        f"/img/{plain}": f"/img/{plain}",
    }


def test_backfill_writes_only_large_files_and_runs_twice(env, monkeypatch):
    s, db = env
    old = images.store(jpeg(640, 640), s.img_dir)[0]
    small = images.store(jpeg(240, 240, (0, 90, 0)), s.img_dir)[0]
    db.run("UPDATE listings SET image = ?, img_url = ? WHERE id = 'yahoo:a1'", old, EBAY)
    db.run("UPDATE listings SET image = ?, img_url = ? WHERE id = 'mercari:m3'", small, MERC)
    db.run(
        "UPDATE listings SET image = ?, img_url = 'https://x.invalid/a.jpg' WHERE id = 'yahoo:a2'",
        "c" * 24 + ".jpg",
    )
    monkeypatch.setattr(images.time, "sleep", lambda _s: None)
    rows = [dict(r) for r in db.all("SELECT * FROM listings ORDER BY id")]
    before = sorted(p.name for p in s.img_dir.iterdir())
    asked = fake_fetch(
        monkeypatch,
        {
            EBAY_BIG: jpeg(1600, 1600),
            MERC_BIG: http(403),
            MERC: jpeg(240, 240),
            "https://x.invalid/a.jpg": OSError("down"),
        },
    )
    assert images.backfill(db, s.img_dir, dry_run=True)["would fetch"] == 3 and not asked
    counts = images.backfill(db, s.img_dir)
    assert counts == {"written": 1, "already large": 0, "source no bigger": 1, "could not fetch": 1}
    after = sorted(p.name for p in s.img_dir.iterdir())
    assert set(after) - set(before) == {images.large_name(old)}
    assert [dict(r) for r in db.all("SELECT * FROM listings ORDER BY id")] == rows
    asked.clear()
    again = images.backfill(db, s.img_dir, limit=1)
    assert again["already large"] == 1 and again["written"] == 0 and len(asked) <= 2


def test_a_cel_long_gone_loses_its_large_copies_only(env):
    s, db = env
    names = {}
    for key, colour in (("sale", (200, 0, 0)), ("lately", (0, 200, 0)), ("long", (0, 0, 200))):
        names[key] = images.store(jpeg(900, 900, colour), s.img_dir)[0]
    more = images.store(jpeg(900, 900, (90, 90, 0)), s.img_dir)[0]
    db.run("UPDATE listings SET image = ? WHERE id = 'yahoo:a1'", names["sale"])
    db.run("UPDATE listings SET image = ?, active = 0 WHERE id = 'yahoo:a2'", names["lately"])
    db.run("UPDATE cels SET available = 0, last_seen = datetime('now', '-2 days') WHERE id = 2")
    db.run(
        "UPDATE listings SET image = ?, photos = ?, active = 0 WHERE cel_id = 3",
        names["long"],
        json.dumps([more]),
    )
    db.run("UPDATE cels SET available = 0, last_seen = datetime('now', '-400 days') WHERE id = 3")
    assert images.prune_large(db, s.img_dir) == 2
    left = {p.name for p in s.img_dir.iterdir()}
    assert {*names.values(), more} <= left  # every 640px copy stays
    assert {images.large_name(names["sale"]), images.large_name(names["lately"])} <= left
    assert not {images.large_name(names["long"]), images.large_name(more)} & left
    assert images.prune_large(db, s.img_dir) == 0
    assert images.backfill(db, s.img_dir, dry_run=True).get("would fetch", 0) == 0


def test_a_listing_back_for_sale_gets_its_large_copy_again(env, monkeypatch):
    s, db = env
    name = images.store(jpeg(900, 900), s.img_dir)[0]
    large = s.img_dir / images.large_name(name)
    large.unlink()  # as prune_large left it
    db.run(
        "UPDATE listings SET image = ?, img_url = ?, active = 0 WHERE id = 'yahoo:a2'", name, EBAY
    )
    asked = fake_fetch(monkeypatch, {EBAY_BIG: jpeg(900, 900)})
    # the listing shows another photo by now: the stored one's own address is the one fetched
    back = Raw("yahoo:a2", "Yahoo", "セル画", "https://example.invalid/x", yen=120000, img_url=MERC)
    sweep.ingest(db, s, LLM("", "", "claude"), [back], 200.0, False)
    assert large.exists() and asked == [EBAY_BIG]
    sweep.ingest(db, s, LLM("", "", "claude"), [back], 200.0, False)
    assert asked == [EBAY_BIG]  # for sale all along: not fetched again


@pytest.mark.usefixtures("env")
def test_the_pictures_command_prints_its_counts(capsys):
    assert main(["pictures", "--dry-run"]) == 0
    assert "written: 0" in capsys.readouterr().out


def test_a_stored_thumbnail_is_replaced_by_a_larger_source_only(env, monkeypatch):
    s, db = env
    old = images.store(jpeg(225, 225), s.img_dir)[0]
    db.run("UPDATE listings SET image = '', active = 0")
    db.run(
        "UPDATE listings SET image = ?, img_url = ?, active = 1 WHERE id = 'yahoo:a1'", old, EBAY
    )
    db.run("UPDATE cels SET image = ? WHERE id = 1", old)
    fake_fetch(monkeypatch, {EBAY_BIG: http(404), EBAY: jpeg(200, 200)})

    def swap():
        return images.replace(db, "yahoo:a1", EBAY, s.img_dir)

    assert swap() == "source no bigger"  # never swapped for a smaller one
    fake_fetch(monkeypatch, {EBAY_BIG: b"cut short", EBAY: jpeg(200, 200)})
    assert swap() == "source no bigger"  # a large one that does not decode: the size given is read
    fake_fetch(monkeypatch, {EBAY_BIG: jpeg(500, 400)})
    assert swap() == "written"
    new = db.one("SELECT image FROM listings WHERE id = 'yahoo:a1'")["image"]
    assert new != old and db.one("SELECT image FROM cels WHERE id = 1")["image"] == new
    assert Image.open(s.img_dir / new).size == (500, 400) and (s.img_dir / old).exists()


class _Lot:  # pylint: disable=too-few-public-methods
    """A Mandarake lot page: `urls` is its gallery."""

    def __init__(self, urls):
        self.urls = urls

    def goto(self, *_a, **_k):
        pass

    def eval_on_selector_all(self, *_a):
        return self.urls


def test_a_mandarake_lot_is_shown_by_its_full_photo_not_the_lists_thumbnail(env, monkeypatch):
    s, db = env
    thumb = images.store(jpeg(200, 158), s.img_dir)[0]
    db.run(
        "UPDATE listings SET source = 'Mandarake auction', image = ?, img_url = 'thumb', photos = '[]',"
        " photos_done = 1, first_seen = '2026-12-15 06:15:12' WHERE id = 'yahoo:a1'",
        thumb,
    )
    db.run("UPDATE cels SET image = ? WHERE id = 1", thumb)

    def lot():
        return Raw("yahoo:a1", "Mandarake auction", "セル画", "https://x.invalid", "thumb")

    db.run("DELETE FROM kv WHERE key = 'mandarake_full_photos'")  # as the release before left it
    again = DB(s.common.db_path)  # the next start sends it back to its lot page
    raw = lot()
    sweep.gather_photos(_Lot([]), again, [raw])
    assert raw.photos is None and raw.full == ""  # the page said nothing: tried again
    raw = lot()
    sweep.gather_photos(_Lot(["full", "back"]), again, [raw])
    assert (raw.full, raw.photos) == ("full", ["back"])
    fake_fetch(monkeypatch, {"full": jpeg(1200, 950), "back": jpeg(1200, 900, (0, 0, 9))})
    sweep.ingest(again, s, LLM("", "", "claude"), [raw], 200.0, False)
    row = again.one(
        "SELECT image, img_url, photos_done, recheck FROM listings WHERE id = 'yahoo:a1'"
    )
    assert row["img_url"] == "full" and row["photos_done"] == 1
    assert row["recheck"] == 1  # the model judges it again, by a photo it can read
    assert Image.open(s.img_dir / images.large_name(row["image"])).size == (1200, 950)
    assert again.one("SELECT image FROM cels WHERE id = 1")["image"] == row["image"]
    DB(s.common.db_path)  # a later start leaves it done
    assert again.one("SELECT photos_done d FROM listings WHERE id = 'yahoo:a1'")["d"] == 1


def test_a_lots_full_photo_is_tried_until_it_comes_then_groups_the_cel(env, monkeypatch):
    s, db = env
    full, seal = jpeg(1200, 950), jpeg(900, 900, (0, 0, 9))
    name, ph = images.store(full, s.img_dir)
    db.run("UPDATE cels SET image = ?, phash = ? WHERE id = 1", name, ph)  # the same cel, known

    def lot():
        raw = Raw(
            "ekizo:9", "Mandarake auction", "エヴァンゲリオン セル画", "https://x.invalid", "thumb"
        )
        raw.yen, raw.auction, raw.photos, raw.full = 9000, True, ["seal"], "full"
        return raw

    def sweep_once(raw):
        sweep.ingest(db, s, LLM("", "", "claude"), [raw], 200.0, False)
        return db.one("SELECT image, photos_done, cel_id FROM listings WHERE id = 'ekizo:9'")

    fake_fetch(monkeypatch, {"full": http(500), "seal": seal, "thumb": jpeg(200, 60, (9, 90, 9))})
    for _ in range(2):  # the thumbnail, for now, and its lot page is opened again
        row = sweep_once(lot())
        assert row["image"] and row["photos_done"] == 0 and row["cel_id"] != 1
    db.run("INSERT INTO same (a, b, same) VALUES ('ekizo:9', '1', 0)")  # said of the thumbnail
    fake_fetch(monkeypatch, {"full": full, "seal": seal})
    row = sweep_once(lot())
    assert (row["image"], row["photos_done"], row["cel_id"]) == (name, 1, 1)  # joined the known cel


def test_a_first_photo_that_comes_late_is_judged(env, monkeypatch):
    s, db = env
    db.run("UPDATE listings SET image = '', phash = '', recheck = 0 WHERE id = 'yahoo:a1'")
    raw = Raw("yahoo:a1", "Yahoo", "エヴァンゲリオン セル画", "https://x.invalid", "")
    raw.full = "full"  # its search card had no picture at all
    fake_fetch(monkeypatch, {"full": jpeg(1200, 950)})
    sweep.ingest(db, s, LLM("", "", "claude"), [raw], 200.0, False)
    row = db.one("SELECT image, img_url, recheck FROM listings WHERE id = 'yahoo:a1'")
    assert row["image"] and (row["img_url"], row["recheck"]) == ("full", 1)
