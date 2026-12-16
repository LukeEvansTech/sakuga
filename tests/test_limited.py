"""Studio Ghibli's limited editions: a title that says reproduction needs the edition confirmed."""

from sakuga import sweep
from sakuga.llm import LLM
from sakuga.sources import Raw


def _says(monkeypatch, verdict):
    llm = LLM("", "", "claude")
    monkeypatch.setattr(llm, "classify", lambda *_a: verdict)
    return llm


def test_a_reproduction_waits_for_its_photos_before_it_is_turned_down(env, monkeypatch):
    s, db = env
    monkeypatch.setattr(sweep.images, "download", lambda *a, **k: ("r.jpg", "0f0f0f0f0f0f0f0f"))
    raw = Raw("yahoo:r1", "Yahoo", "魔女の宅急便 複製セル", "https://example.invalid/r", yen=90000)
    no = _says(monkeypatch, {"kind": "reproduction", "franchise": "kiki"})
    raw.photos = None  # its page did not load
    sweep.ingest(db, s, no, [raw], 200.0, False)
    assert db.one("SELECT ok FROM listings WHERE id = 'yahoo:r1'") is None
    raw.photos = []
    sweep.ingest(db, s, no, [raw], 200.0, False)
    assert db.one("SELECT ok FROM listings WHERE id = 'yahoo:r1'")["ok"] == 0


def test_a_film_that_used_no_cels_waits_for_its_certificate_too(env, monkeypatch):
    s, db = env
    monkeypatch.setattr(sweep.images, "download", lambda *a, **k: ("h.jpg", "0f0f0f0f0f0f0f0f"))
    raw = Raw("ebay:h1", "eBay", "Studio Ghibli Howl & Sophie Cel", "https://example.invalid/h")
    raw.yen, raw.lang, raw.photos = 90000, "en", None
    no = _says(monkeypatch, {"kind": "cel", "franchise": "ghibli"})
    sweep.ingest(db, s, no, [raw], 200.0, False)
    assert db.one("SELECT ok FROM listings WHERE id = 'ebay:h1'") is None
    raw.photos = []
    sweep.ingest(db, s, no, [raw], 200.0, False)
    assert db.one("SELECT ok FROM listings WHERE id = 'ebay:h1'")["ok"] == 0


def test_a_second_look_still_needs_the_edition_confirmed(env, monkeypatch):
    s, db = env
    db.run(
        "UPDATE listings SET image = 'a.jpg', franchise = 'kiki', title = '魔女の宅急便 複製セル',"
        " kind = 'limited', recheck = 1, hinted = 1 WHERE id = 'yahoo:a2'"
    )
    sweep.backfill(db, _says(monkeypatch, {"kind": "cel", "franchise": "kiki"}), s, limit=1)
    row = db.one("SELECT ok, reason FROM listings WHERE id = 'yahoo:a2'")
    assert (row["ok"], row["reason"]) == (0, "LLM: reproduction")
