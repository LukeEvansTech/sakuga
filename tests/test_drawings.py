"""Production drawings of Kiki, Mononoke and Evangelion: kept when the listing itself says so.

Every title here is made up for the test, none is a real listing."""

import dataclasses

import pytest
from sakuga import ebay, sources, sweep
from sakuga.catalog import keep
from sakuga.filters import classify, names_drawing
from sakuga.sources import Raw
from test_web import _Says

SHOWS = {
    "kiki": "魔女の宅急便 キキ",
    "mononoke": "もののけ姫 サン",
    "eva": "エヴァンゲリオン 綾波レイ",
}


def kind(title, extra="", cat=False, english=False, yen=50000):
    c = classify(title, extra, yen, cat, False, english=english)
    return c and (c["franchise"], c["kind"])


@pytest.mark.parametrize("show", SHOWS)
@pytest.mark.parametrize("cat", [True, False])  # Yahoo and Mandarake; Mercari
@pytest.mark.parametrize("word", ["原画", "修正原画", "直筆動画", "動画 3枚", "レイアウト"])
def test_a_title_that_says_drawing_is_kept(show, cat, word):
    assert kind(f"{SHOWS[show]} {word}", cat=cat) == (show, "genga")


@pytest.mark.parametrize("show", SHOWS)
@pytest.mark.parametrize("cat", [True, False])
@pytest.mark.parametrize(
    "words",
    [
        "修正",
        "作監修正",
        "原画展 チケット",
        "レイアウト展 図録",
        "原画集",
        "原画 コピー",
        "動画 VHS",
        "動画 ビデオテープ",
        "動画 DVD",
        "パチスロ実機 動画",
        "動作確認動画",
        "動画あり",
        "動画配信 コード",
        "キーボード 日本語レイアウト",
    ],
)
def test_what_is_no_original_drawing_is_left_out(show, cat, words):
    title = f"{SHOWS[show]} {words}"
    assert not names_drawing(title)
    assert (kind(title, cat=cat) or ("", "cel"))[1] != "genga"


def test_settei_alone_is_no_drawing():
    title = "もののけ姫 設定"
    assert kind(title) is None
    # in a cel category it reads as a cel, as before, and the photo then rejects it
    assert kind(title, cat=True) == ("mononoke", "cel")
    assert not keep("mononoke", "cel", {"kind": "genga"}, False, names_drawing(title)).ok


def test_copies_told_apart_from_originals():
    assert names_drawing("もののけ姫 原画 コピーではありません")
    assert not names_drawing("Princess Mononoke genga photocopy")
    assert names_drawing("Princess Mononoke genga, not a copy")
    assert kind("もののけ姫 複製原画") is None


def test_half_width_letters_count():
    assert kind("もののけ姫 ﾚｲｱｳﾄ") == ("mononoke", "genga")


def test_the_translation_is_not_the_sellers_word():
    # Buyee translates 動画 as video, and may call anything a layout
    assert kind("もののけ姫 サン 動画", "Princess Mononoke San Video", cat=True) == (
        "mononoke",
        "genga",
    )
    assert not names_drawing("もののけ姫 サン", "Princess Mononoke San layout")
    # but a title cut short goes on in the card beside it
    assert names_drawing("もののけ姫 サン 直", "もののけ姫 サン 直筆原画")


def test_english_titles():
    for word in ("Genga", "Douga", "Production Layout"):
        assert kind(f"Princess Mononoke San {word} not Cel", english=True) == ("mononoke", "genga")
    for words in ("Layout Designs Exhibition", "Genga Collection", "Keyboard US Layout", "Settei"):
        assert kind(f"Evangelion {words}", english=True) is None


def test_a_cel_reads_as_before():
    for show, title in SHOWS.items():
        for words in ("セル画", "セル画 動画付き", "セル画と原画", "セル画 修正"):
            assert kind(f"{title} {words}", cat=True) == (show, "cel")
        assert kind(title, cat=True) == (show, "cel")
    for title in ("ドラゴンボール ベジータ 原画", "トトロ 原画", "カウボーイビバップ 動画"):
        assert kind(title, cat=True) is None  # shows whose drawings are not wanted


def test_the_photo_still_decides():
    assert keep("eva", "cel", {"kind": "genga", "franchise": "eva"}, drawing=True).kind == "genga"
    assert not keep("eva", "cel", {"kind": "genga", "franchise": "eva"}).ok  # title says cel only
    for seen in ("print", "not_art", "reproduction"):
        assert not keep("kiki", "genga", {"kind": seen, "franchise": "kiki"}, drawing=True).ok
    assert not keep("kiki", "genga", {"kind": "genga", "franchise": "other"}, drawing=True).ok
    # a Totoro cel may stand under Kiki, its drawing may not
    assert not keep("kiki", "genga", {"kind": "genga", "franchise": "totoro"}, drawing=True).ok
    assert keep("kiki", "genga", {"kind": "douga", "franchise": "mononoke"}, drawing=True).ok


def test_ebay_searches_for_drawings_and_the_sites_search_as_before():
    for show in SHOWS:
        assert sum(q.endswith(("genga", "douga")) for q in ebay.queries(show)) == 2
    assert not any("原画" in n for n, _, _ in sources.jobs() if "鋼" not in n)


def _raw(n, title, **more):
    raw = Raw(f"yahoo:z{n}", "Yahoo", title, "https://example.invalid/z", yen=50000, auction=True)
    return dataclasses.replace(raw, cel_category=True, **more)


@pytest.mark.parametrize("title", ["魔女の宅急便 原画", "魔女の宅急便 セル画なし 原画"])
def test_drawings_are_read_quietly_once_and_cels_stay_news(env, monkeypatch, title):
    s, db = env
    photos = iter(["00ff00ff00ff00ff", "0f0f0f0f0f0f0f0f", "3333333333333333"])
    monkeypatch.setattr(sweep.images, "download_main", lambda *_: ("z.jpg", next(photos)))
    drawn = _Says({"kind": "genga", "franchise": "kiki"})
    quiet = {"kiki" + sweep.DRAWN}
    got = sweep.ingest(db, s, drawn, [_raw(1, title)], 200.0, False, quiet_franchises=quiet)
    assert got["kept"] == 1 and not got["new_cels"]
    cel = _Says({"kind": "cel", "franchise": "kiki"})
    raw = _raw(2, "魔女の宅急便 セル画と動画")
    assert sweep.ingest(db, s, cel, [raw], 200.0, False, quiet_franchises=quiet)["new_cels"]
    assert sweep.ingest(db, s, drawn, [_raw(3, title)], 200.0, False)["new_cels"]
    assert db.get(sweep.QUIET_HELD, []) == []


BOTH = "魔女の宅急便 セル画なし 原画"


@pytest.mark.parametrize("kind, news", [("genga", 0), ("cel", 1)])
def test_an_unanswered_cel_or_drawing_waits_and_an_old_drawing_stays_quiet(
    env, monkeypatch, kind, news
):
    s, db = env
    monkeypatch.setattr(sweep.images, "download_main", lambda *_: ("z.jpg", "00ff00ff00ff00ff"))
    quiet = {"kiki" + sweep.DRAWN}
    got = sweep.ingest(db, s, _Says(None), [_raw(1, BOTH)], 200.0, False, quiet_franchises=quiet)
    assert "yahoo:z1" in got["seen"] and not got["kept"]
    assert not db.one("SELECT 1 FROM listings WHERE id = 'yahoo:z1'")
    sweep.ingest(db, s, _Says(None), [_raw(1, BOTH)], 200.0, False)  # no answer again
    says = _Says({"kind": kind, "franchise": "kiki"})  # the drawings have been read by now
    got = sweep.ingest(db, s, says, [_raw(1, BOTH)], 200.0, False)
    assert got["kept"] == 1 and len(got["new_cels"]) == news
    assert not db.get(sweep.QUIET_PENDING, []) and not db.get(sweep.QUIET_HELD, [])


def test_an_unanswered_relist_still_finds_its_drawing(env, monkeypatch):
    s, db = env
    monkeypatch.setattr(sweep.images, "download_main", lambda *_: ("z.jpg", "00ff00ff00ff00ff"))
    drawn = _Says({"kind": "genga", "franchise": "kiki"})
    assert sweep.ingest(db, s, drawn, [_raw(1, BOTH)], 200.0, False)["new_cels"]
    for says in (_Says(None), drawn):
        assert not sweep.ingest(db, s, says, [_raw(2, BOTH)], 200.0, False)["new_cels"]
    rows = db.all("SELECT DISTINCT cel_id FROM listings WHERE id IN ('yahoo:z1', 'yahoo:z2')")
    assert len(rows) == 1
    assert db.one("SELECT 1 FROM listings WHERE id = 'yahoo:z2'")


def test_a_cel_never_joins_a_drawing(env, monkeypatch):
    s, db = env
    monkeypatch.setattr(sweep.images, "download_main", lambda *_: ("z.jpg", "00ff00ff00ff00ff"))
    drawn = _Says({"kind": "genga", "franchise": "mononoke"})
    cel = _Says({"kind": "cel", "franchise": "mononoke"})
    assert sweep.ingest(db, s, drawn, [_raw(1, "もののけ姫 原画")], 200.0, False)["new_cels"]
    assert sweep.ingest(db, s, cel, [_raw(2, "もののけ姫 セル画")], 200.0, False)["new_cels"]
    for n, says, title in ((3, drawn, "もののけ姫 原画"), (4, cel, "もののけ姫 セル画")):
        assert not sweep.ingest(db, s, says, [_raw(n, title)], 200.0, False)["new_cels"]  # relists


def test_a_drawing_keeps_its_place_on_a_second_look(env):
    s, db = env
    db.run("UPDATE listings SET image = 'a.jpg', title = 'エヴァ 原画' WHERE id = 'yahoo:a1'")
    db.run("UPDATE listings SET image = 'a.jpg', title = 'エヴァ 修正' WHERE id = 'yahoo:a2'")
    sweep.backfill(db, _Says({"kind": "genga", "franchise": "eva"}), s)
    got = {r["id"]: r["ok"] for r in db.all("SELECT id, ok FROM listings WHERE verdict != ''")}
    assert got == {"yahoo:a1": 1, "yahoo:a2": 0}


def test_drawings_become_news_after_a_read_that_stopped_at_its_cap(env, monkeypatch):
    s, db = env
    db.put("baselined", True)
    db.put("baselined_sources", list(sweep.ALL_SOURCES))
    db.put("baselined_franchises", sorted(sweep.FRANCHISES))
    monkeypatch.setattr(sweep, "backfill", lambda *a, **k: 0)
    down = {"buyee:もののけ姫"}

    def collect(_s, db_, run_id, _check=None):
        for name, _, _ in sweep.search_jobs(_s):
            db_.run(
                "INSERT INTO run_sources (run_id, name, count, partial) VALUES (?,?,?,?)",
                run_id,
                name,
                None if name in down else 0,
                int(name == "buyee:エヴァ"),
            )
        return [], set(), set(), {}

    monkeypatch.setattr(sweep, "collect", collect)
    sweep.run(db, s, notify_on=False, llm=_Says(None))
    done = set(db.get("baselined_franchises", []))
    assert {"eva:drawings", "kiki:drawings"} <= done and "mononoke:drawings" not in done
    down.clear()
    sweep.run(db, s, notify_on=False, llm=_Says(None))
    assert sweep.DRAWN_KEYS <= set(db.get("baselined_franchises", []))
