"""The digest history: a digest row and the cels it carried are stored together or not at all."""

import dataclasses
import sqlite3

import pytest
from fieldkit import notify
from sakuga import alerts, views


def test_a_digest_and_its_cels_are_stored_together(env, monkeypatch):
    s, db = env
    s = dataclasses.replace(
        s, common=dataclasses.replace(s.common, apprise_urls="json://localhost")
    )
    monkeypatch.setattr(notify, "_apprise", lambda *_a: "sent")
    before = db.run(
        "INSERT INTO digests (created, cels, result) VALUES ('2026-01-01 08:00:00', 1, 'sent')"
    )
    db.run("UPDATE cels SET digest_id = ? WHERE id = 1", before)
    # The write for cel 3 fails, after the one for cel 2.
    db.run(
        "CREATE TRIGGER fail_second BEFORE UPDATE OF digest_id ON cels WHEN NEW.id = 3"
        " BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="disk full"):
        alerts.digest(db, s)
    assert [d["id"] for d in db.all("SELECT id FROM digests")] == [before]
    assert {c["id"] for c in alerts.pending(db)} == {2, 3}  # cel 2 is not left half marked
    today = views.today_view(db)
    assert today["digest"]["id"] == before and [c["id"] for c in today["sent"]] == [1]

    db.run("DROP TRIGGER fail_second")
    assert alerts.digest(db, s) == "sent"
    today = views.today_view(db)
    assert today["digest"]["id"] != before and today["digest"]["cels"] == 2
    assert {c["id"] for c in today["sent"]} == {2, 3}
    assert db.one("SELECT COUNT(*) n FROM digests")["n"] == 2 and not alerts.pending(db)
