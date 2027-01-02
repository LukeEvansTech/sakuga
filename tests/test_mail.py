"""The daily email: what it covers, what it leaves out, and how it joins the digest."""

import dataclasses
import datetime as dt
import io
import re

import pytest
from fastapi.testclient import TestClient
from fieldkit import notify, runs
from PIL import Image
from sakuga import alerts, mail
from sakuga.web import create_app

T = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")


class FakeSMTP:
    sent: list = []
    fail = False

    def __init__(self, host, port, timeout=0):
        self.host, self.port, self.timeout = host, port, timeout

    def __enter__(self):
        if FakeSMTP.fail:
            raise OSError("relay down")
        return self

    def __exit__(self, *a):
        return False

    def ehlo(self):
        pass

    def has_extn(self, _name):
        return False

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)
        return {}


@pytest.fixture
def mailed(env, monkeypatch):  # pylint: disable=redefined-outer-name
    s, db = env
    s = dataclasses.replace(
        s,
        common=dataclasses.replace(
            s.common,
            smtp_host="smtp.example.invalid",
            mail_from="noreply@example.invalid",
            mail_to="me@example.invalid",
            public_url="https://sakuga.example.invalid",
        ),
    )
    FakeSMTP.sent, FakeSMTP.fail = [], False
    monkeypatch.setattr(mail.fkmail.smtplib, "SMTP", FakeSMTP)
    return s, db


def test_off_until_configured(env):  # pylint: disable=redefined-outer-name
    s, db = env
    assert not s.common.mail_on
    assert mail.run(db, s) == ("off", [])
    assert alerts.digest(db, s) == "off"  # no Pushover either: the cels stay pending
    assert len(alerts.pending(db)) == 2


# pylint: disable-next=redefined-outer-name
def test_email_alone_delivers_the_digest(mailed, monkeypatch):
    s, db = mailed
    img = io.BytesIO()
    Image.new("RGB", (800, 600), "white").save(img, "JPEG")
    (s.img_dir / ("a" * 24 + ".jpg")).write_bytes(img.getvalue())
    db.run("UPDATE cels SET image = ? WHERE id = 2", "a" * 24 + ".jpg")

    real_run = mail.run

    def late_cel(db_, s_):  # a sweep adds a cel between pending() and the email
        db_.run(
            "INSERT INTO cels (id, franchise, kind, title_en, first_seen, last_seen)"
            " VALUES (9, 'eva', 'cel', 'Late', ?, ?)",
            T,
            T,
        )
        return real_run(db_, s_)

    monkeypatch.setattr(mail, "run", late_cel)
    assert alerts.digest(db, s) == "sent"
    assert alerts.pending(db) == []  # marked: the email delivered them, the late one too
    monkeypatch.setattr(mail, "run", real_run)
    msg = FakeSMTP.sent[-1]
    assert msg["Subject"] == "Sakuga: 3 new cels (3 Eva)"
    html = msg.get_body(("html",)).get_content()
    assert "Rei Ayanami 2" in html and "Rei Ayanami 3" in html
    assert "Rei Ayanami 1" not in html  # the first sweep's catalogue is not news
    # every link to this app opens the phone app on an iPhone, and the page elsewhere
    ours = re.findall(r'href="https://sakuga\.example\.invalid([^"]+)"', html)
    assert ours and all(at.startswith("/open?to=") and "&amp;phone=" in at for at in ours)
    assert "/open?to=%2Fcel%2F2&amp;phone=cels%2F2" in ours
    assert ours[-1] == "/open?to=%2Fdigest%2F1&amp;phone=digest%2F1"  # "Open Sakuga"
    copy = db.get(mail.LAST_HTML, "")  # the web copy's links stay on the web
    assert all(
        f'href="https://sakuga.example.invalid/{at}"' in copy for at in ("cel/2", "digest/1")
    )
    assert "cid:" in html  # the photo is attached, not linked
    # each sighting still for sale has a linked name and its own price
    assert html.count('href="https://example.invalid/x"') == 2 and ">Buyee</a>" in html
    assert html.count('href="https://example.invalid/m"') == 1 and ">Mercari</a>" in html
    inline = [p for p in msg.walk() if p.get_content_type() == "image/jpeg"]
    # the app's icon and the photo's thumbnail
    assert len(inline) == 2 and all(len(p.get_content()) < 20_000 for p in inline)
    assert 'class="fk-card"' in html and "prefers-color-scheme: light" in html  # the shared mail
    kept = db.all("SELECT title, status FROM fk_notifications")
    assert [(k["title"], k["status"]) for k in kept] == [("Sakuga: 3 new cels (3 Eva)", "sent")]
    row = db.one("SELECT result FROM digests")
    assert row["result"] == "push off, email sent"

    # The next morning: nothing new, but the email still goes, and says so.
    assert alerts.digest(db, s) == "nothing new"
    assert FakeSMTP.sent[-1]["Subject"] == "Sakuga: no new cels, 4 for sale"


def test_failed_email_keeps_its_start(mailed, monkeypatch):  # pylint: disable=redefined-outer-name
    s, db = mailed
    FakeSMTP.fail = True
    assert alerts.digest(db, s) == "failed: OSError"
    assert len(alerts.pending(db)) == 2
    assert db.one("SELECT COUNT(*) n FROM cels WHERE mailed IS NOT NULL")["n"] == 0

    # Pushover delivers while the relay is down: the cels are digested, and still emailed later.
    s2 = dataclasses.replace(
        s, common=dataclasses.replace(s.common, apprise_urls="json://localhost")
    )
    monkeypatch.setattr(notify, "channel_result", lambda *a: "sent")
    assert alerts.digest(db, s2) == "sent"
    assert alerts.pending(db) == []
    FakeSMTP.fail = False
    assert mail.run(db, s)[0] == "sent"
    assert FakeSMTP.sent[-1]["Subject"].startswith("Sakuga: 2 new cels")

    # A quiet day whose email fails is a failure, not "nothing new".
    FakeSMTP.fail = True
    assert alerts.digest(db, s) == "failed: OSError"


def test_new_cel_after_an_email(mailed):  # pylint: disable=redefined-outer-name
    s, db = mailed
    assert mail.run(db, s)[0] == "sent"
    db.run(
        "INSERT INTO cels (id, franchise, kind, title_en, title_jp, gainax, first_seen, last_seen)"
        " VALUES (4, 'eva', 'cel', 'Kaworu', 'カヲル', 1, ?, ?)",
        T,
        T,
    )
    g = mail.gather(db)
    assert [c["id"] for c in g["cels"]] == [4]
    # A cel GAINAX's instant alert announced is not news again; nor is a reused id's old cel.
    db.run("UPDATE cels SET instant_sent = ? WHERE id = 4", T)
    assert mail.gather(db)["cels"] == []
    db.run("DELETE FROM listings WHERE cel_id = 3")
    db.run("DELETE FROM cels WHERE id = 3")
    db.run(
        "INSERT INTO cels (id, franchise, kind, title_en, first_seen, last_seen)"
        " VALUES (3, 'eva', 'cel', 'Asuka', ?, ?)",
        T,
        T,
    )
    assert [c["id"] for c in mail.gather(db)["cels"]] == [3]
    # An older discovery joined cel 2. Cel 3's replacement shares its old timestamp.
    db.run("UPDATE cels SET first_seen = '2025-01-01 10:00:00' WHERE id = 2")
    web = TestClient(create_app(s, db), base_url=s.common.public_url)
    assert [c["id"] for c in web.get("/api/v1/digest/1").json()["cels"]] == [2]
    page = web.get("/digest/1").text
    assert 'data-find="cels"' in page and 'id="cels"' in page  # its search box names its list
    assert "Rei Ayanami 2" in page and "Asuka" not in page


def test_migration_marks_what_pushover_announced(tmp_path):
    import sqlite3

    from sakuga.db import DB

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE cels (id INTEGER PRIMARY KEY, franchise TEXT NOT NULL, kind TEXT NOT NULL,"
        " title_en TEXT NOT NULL DEFAULT '', title_jp TEXT NOT NULL DEFAULT '',"
        " notes TEXT NOT NULL DEFAULT '', image TEXT NOT NULL DEFAULT '',"
        " phash TEXT NOT NULL DEFAULT '', gainax INTEGER NOT NULL DEFAULT 0,"
        " baseline INTEGER NOT NULL DEFAULT 0, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,"
        " available INTEGER NOT NULL DEFAULT 1, digest_id INTEGER, instant_sent TEXT,"
        " rejected INTEGER NOT NULL DEFAULT 0);"
        "INSERT INTO cels (id, franchise, kind, baseline, digest_id, first_seen, last_seen) VALUES"
        " (1, 'eva', 'cel', 1, NULL, 't', 't'), (2, 'eva', 'cel', 0, 5, 't', 't'),"
        " (3, 'eva', 'cel', 0, NULL, 't', 't');"
    )
    con.close()
    db = DB(path)
    assert [c["id"] for c in mail.gather(db)["cels"]] == [3]
    assert db.one("SELECT mailed FROM cels WHERE id = 1")["mailed"] is None  # can still regroup


def test_an_upgrade_leaves_an_older_web_copy_out(mailed):  # pylint: disable=redefined-outer-name
    s, db = mailed
    db.put("mail_last_html", "<p>Earlier edition</p>")
    db.put(mail.LAST_RESULT, "sent")
    c = TestClient(create_app(s, db), base_url=s.common.public_url)
    response = c.get("/digest/last")
    assert response.status_code == 404 and "Earlier edition" not in response.text
    assert 'href="/digest/last"' not in c.get("/runs").text
    assert db.get(mail.LAST_RESULT, "") == "sent" and not FakeSMTP.sent


def test_web_copy(mailed):  # pylint: disable=redefined-outer-name
    s, db = mailed
    # The host check is on: the public URL is set for the mail's links.
    c = TestClient(create_app(s, db), base_url=s.common.public_url)
    assert c.get("/digest/last").status_code == 404
    assert "Not sent yet" in c.get("/runs").text
    mail.run(db, s)
    r = c.get("/digest/last")
    assert r.status_code == 200 and "Rei Ayanami 2" in r.text and "cid:" not in r.text
    assert "last one" in c.get("/runs").text


def test_cut_off_marking_is_reconciled(mailed):  # pylint: disable=redefined-outer-name
    s, db = mailed
    db.run("UPDATE cels SET mailed = ? WHERE id = 2", T)  # emailed, then the pod restarted
    assert alerts.digest(db, s) == "sent"  # the email carries cel 3 only
    assert alerts.pending(db) == []
    assert db.one("SELECT cels FROM digests")["cels"] == 2


def test_each_site_says_its_own_price_and_how_it_sells():
    # a cheaper fixed price beside an auction: the auction's bid is not shown as a price to pay
    row = {"source": "Mercari", "url": "u", "yen": 20000, "gbp": 100, "auction": 0}
    assert mail.place(row) == ("Mercari", "¥20,000 ~£100", "u", "fixed price")
    row.update(source="Yahoo", gbp=None, auction=1)
    assert mail.place(row) == ("Buyee", "¥20,000", "u", "auction")
    assert mail.place({**row, "source": "Mandarake auction"})[3] == ""  # its name says it
    row.update(yen=None)
    assert mail.place(row)[1:] == ("", "u", "auction")


def test_a_busy_days_photos_shrink_until_they_all_fit(mailed, monkeypatch):
    s, db = mailed
    sides, sent = [], []
    monkeypatch.setattr(mail, "PHOTO_BYTES", 2000)
    monkeypatch.setattr(mail.fkmail, "thumb", lambda _p, side: sides.append(side) or b"x" * side)
    monkeypatch.setattr(mail.fkmail, "send", lambda *a: sent.append(a[7]) or "sent")
    g = mail.gather(db)
    cel = g["cels"][0]
    g["cels"] = [{**cel, "image": "0.jpg"}]
    assert mail.send(s, g) == "sent"
    assert sides == [1116]  # a quiet day keeps the full size
    sides.clear()
    g["cels"] = [{**cel, "image": f"{n}.jpg"} for n in (0, 0, 1, 2)]
    assert mail.send(s, g) == "sent"
    assert sides == [1116] * 3 + [930] * 3 + [744] * 3 + [558] * 3
    assert len(sent[1].parts) == 1 + 3  # the icon and every photo
    assert {len(data) for _cid, data in list(sent[1].parts.values())[1:]} == {558}


def test_the_emails_button_opens_today_in_the_app_or_on_the_page(mailed):
    s, db = mailed
    html, _ = mail.render(s, mail.gather(db), lambda _k: "")
    assert "Open in Sakuga" in html
    path = re.search(r'href="[^"]*?(/open\?[^"]+)"', html)[1].replace("&amp;", "&")
    web = TestClient(create_app(s, db), base_url=s.common.public_url, follow_redirects=False)
    assert web.get(path).headers["location"] == "/today"
    safari = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 27_2)"}
    for version in ("0.4.0", "0.5.0"):
        web.get("/api/v1/status", headers={"User-Agent": f"Sakuga/{version} (14; iOS 27.2)"})
        assert web.get(path, headers=safari).headers["location"] == "/today?fk_open=today"


@pytest.mark.parametrize("compact", [True, False])
def test_each_email_keeps_its_own_selection_on_the_web_and_phone(mailed, monkeypatch, compact):
    s, db = mailed
    if compact:
        monkeypatch.setattr(mail.fkmail, "CLIPPED", 1000)
    assert alerts.digest(db, s) == "sent"
    db.run(
        "INSERT INTO cels (id, franchise, kind, title_en, first_seen, last_seen)"
        " VALUES (9, 'eva', 'cel', 'Late', ?, ?)",
        T,
        T,
    )
    assert alerts.digest(db, s) == "sent"
    assert alerts.digest(db, s) == "nothing new"
    web = TestClient(create_app(s, db), base_url=s.common.public_url, follow_redirects=False)
    for key, ids in [(3, []), (2, [9]), (1, [3, 2])]:
        msg = FakeSMTP.sent[key - 1]
        html = msg.get_body(("html",)).get_content()
        path = re.search(r'href="[^"]*?(/open\?[^"]+)"', html)[1].replace("&amp;", "&")
        target = f"/digest/{key}"
        if compact:
            edition = re.search(r'<a href="([^"]+)"[^>]*>Read the full edition</a>', html)
            assert edition[1].replace("&amp;", "&") == s.common.link(path)
            assert edition.end() < html.index('class="fk-line"')
            assert f"Compact view · {len(ids)} item" in html
            assert "Compact view" not in db.get(mail.LAST_HTML, "")
        assert s.common.link(target) in msg.get_body(("plain",)).get_content()
        assert web.get(path).headers["location"] == target
        mobile = web.get(path, headers={"user-agent": "iPhone"}).headers["location"]
        assert mobile == f"{target}?fk_open=digest%2F{key}"
        page = web.get(mobile)
        assert page.status_code == 200 and 'href="/today"' in page.text
        assert f'href="sakuga://open?path=digest%2F{key}"' in page.text
        assert [int(i) for i in re.findall(r'id="c(\d+)"', page.text)] == ids
        assert "/vote" not in page.text
        phone = web.get("/api/v1" + target).json()
        assert [c["id"] for c in phone["cels"]] == ids
        assert phone["title"] in page.text and phone["notice"] in page.text
    assert not db.one("SELECT id FROM cels WHERE vote_rev != 0")
    db.run("UPDATE cels SET rejected = 1 WHERE id = 3")
    missing = web.get("/api/v1/digest/1").json()
    assert [c["id"] for c in missing["cels"]] == [2]
    assert "no longer in the catalogue" in missing["notice"]
    assert missing["notice"] in web.get("/digest/1").text
    assert web.get("/digest/999").status_code == web.get("/api/v1/digest/999").status_code == 404
    assert "Open in Sakuga" in web.get("/digest/last").text


def test_the_email_says_nothing_of_sweeps_or_searches(mailed):
    s, db = mailed
    rid = runs.start(db)
    runs.source(db, rid, "ebay:pokemon cel:1529", error="429")
    runs.finish(db, rid, status="failed", error="none of the searches worked")
    for part in mail.render(s, mail.gather(db), lambda _k: ""):
        words = re.sub(r"<style>.*?</style>|<[^>]+>", " ", part, flags=re.S).lower()
        assert not re.search(r"sweep|search|fail|llm", words)


def test_a_failed_email_sends_one_alert_until_one_goes(mailed, monkeypatch):
    s, db = mailed
    told_of = []
    monkeypatch.setattr(notify, "send", lambda _u, *a, **_k: told_of.append(a[:2]) or "sent")
    FakeSMTP.fail = True
    alerts.digest(db, s)
    (title, body), *_ = told_of
    assert title == "Problem: the mail failed" and "OSError" in body and "relay down" not in body

    def told():
        return sum(t == title for t, _ in told_of)

    mail.run(db, s)
    assert told() == 1  # said already
    FakeSMTP.fail = False
    mail.run(db, s)
    assert told() == 1
    FakeSMTP.fail = True
    mail.run(db, s)
    assert told() == 2


def test_a_replacement_cel_is_neither_shown_nor_marked_as_mailed(mailed, monkeypatch):
    s, db = mailed

    def replace(_settings, gathered):
        assert db.one("SELECT id FROM mail_editions WHERE id = ?", gathered["edition"])
        db.run("UPDATE cels SET instance = 'replacement' WHERE id = 3")
        return "sent"

    monkeypatch.setattr(mail, "send", replace)
    assert mail.run(db, s) == ("sent", [2])
    assert db.one("SELECT mailed FROM cels WHERE id = 3")["mailed"] is None
    web = TestClient(create_app(s, db), base_url=s.common.public_url)
    saved = web.get("/api/v1/digest/1").json()
    assert [c["id"] for c in saved["cels"]] == [2]
    assert "1 cel" in saved["notice"]
