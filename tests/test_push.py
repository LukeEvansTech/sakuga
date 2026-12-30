"""Alerts on the phone app: the device routes, the pushes beside Pushover, push-test and the fixture."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
import dataclasses
import functools
import json
import sqlite3
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from fieldkit import push
from sakuga import __main__ as cli
from sakuga import alerts, config, sweep
from sakuga.web import create_app

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "phone" / "push_cel.json"
OURS = "https://sakuga.example"
URLS = "pover://user@token"
TOKEN = "ab" * 32
APNS = ("APNS_KEY_ID", "APNS_TEAM_ID", "APNS_TOPIC", "APNS_PRIVATE_KEY", "APNS_PRIVATE_KEY_B64")


class Apple:
    """Apple's push service as a mock transport: records each request, answers ``status``, or
    cannot be reached while ``down``."""

    def __init__(self, status=200):
        self.status, self.requests, self.down = status, [], False

    def __call__(self, request):
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("no route", request=request)
        return httpx.Response(
            self.status, json={} if self.status == 200 else {"reason": "BadTopic"}
        )

    def sent(self):
        return [(json.loads(r.content), r.headers.get("apns-collapse-id")) for r in self.requests]


@pytest.fixture
def app(env, monkeypatch):
    """Settings, database and client, with push on; ``app(apns=False)`` for push off."""
    _, db = env
    # An invented cel, so the fixture the phone team reads names nothing real.
    db.run("UPDATE cels SET title_en = 'Mossling key frame', notes = 'Sheet A-12' WHERE id = 2")
    db.run("UPDATE cels SET gainax = 1 WHERE id = 2")

    def build(apns=True):
        for name in APNS + ("APPRISE_URLS",):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("SAKUGA_PUBLIC_URL", OURS)
        monkeypatch.setenv("APPRISE_URLS", URLS)
        if apns:
            pem = (
                ec.generate_private_key(ec.SECP256R1())
                .private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
                .decode()
            )
            monkeypatch.setenv("APNS_KEY_ID", "KEY1234567")
            monkeypatch.setenv("APNS_TEAM_ID", "TEAM123456")
            monkeypatch.setenv("APNS_TOPIC", "com.example.sakuga")
            monkeypatch.setenv("APNS_PRIVATE_KEY", pem)
        push.reset()
        s = config.load()
        return s, db, TestClient(create_app(s, db), base_url=OURS)

    return build


def apple_answers(monkeypatch, status=200):
    apple = Apple(status)
    real = push.send
    monkeypatch.setattr(push, "send", functools.partial(real, transport=httpx.MockTransport(apple)))
    return apple


def pushover(monkeypatch, answer="sent"):
    sent = []
    # The channels only: notify.send itself runs, so its push to the phones is the real one.
    monkeypatch.setattr(sweep.notify, "_apprise", lambda *a, **k: sent.append((a, k)) or answer)
    monkeypatch.setattr(alerts.mail, "run", lambda *_a: ("off", []))
    return sent


def devices(db):
    with db.tx() as c:
        c.executescript(push.SCHEMA)
    return [dict(x) for x in db.all("SELECT token, environment FROM fk_devices")]


def test_the_requirements_install_the_push_extra():
    assert "fieldkit[web,push] @" in (ROOT / "requirements.in").read_text()
    pins = (ROOT / "requirements.txt").read_text()
    assert "\nh2==" in pins and "\ncryptography==" in pins


def test_a_phone_registers_and_forgets_its_device(app):
    _, db, client = app()
    assert (
        client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "sandbox"}).status_code == 204
    )
    assert devices(db) == [{"token": TOKEN, "environment": "sandbox"}]
    assert client.delete(f"/api/v1/devices/{TOKEN}").status_code == 204
    assert not devices(db)


def test_a_bad_device_token_or_environment_is_refused_as_json(app):
    _, db, client = app()
    r = client.put("/api/v1/devices/nothex", json={"environment": "production"})
    assert r.status_code == 400 and "hexadecimal" in r.json()["error"]
    r = client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "elsewhere"})
    assert r.status_code == 400 and "error" in r.json()
    assert not devices(db)


def test_another_site_or_host_cannot_register_a_device(app):
    _, db, client = app()
    r = client.put(
        f"/api/v1/devices/{TOKEN}",
        json={"environment": "production"},
        headers={"origin": "https://evil.example", "sec-fetch-site": "cross-site"},
    )
    assert r.status_code == 403
    r = client.put(
        f"/api/v1/devices/{TOKEN}", json={"environment": "production"}, headers={"host": "evil"}
    )
    assert r.status_code == 400
    assert not devices(db)


def test_each_alert_goes_to_the_phones_with_the_same_words(app, monkeypatch):
    s, db, client = app()
    sent = pushover(monkeypatch)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    assert alerts.instant(db, s) == ["cel 2: sent"]
    assert alerts.digest(db, s) == "sent"
    phones = apple.sent()
    assert [(p["aps"]["alert"]["title"], p["aps"]["alert"]["body"]) for p, _ in phones] == [
        a[1:3] for a, _ in sent
    ]
    cel, summary = phones  # one push for each alert: never none, never two
    assert cel[0]["open"] == "cels/2" and cel[1] == "cels/2"
    assert "open" not in summary[0] and summary[1] is None
    # the digest is quiet on the phone too: no sound; the cel alert keeps its own
    assert "sound" not in summary[0]["aps"] and cel[0]["aps"]["sound"] == "default"
    # The open path is the phone API's cel route.
    assert client.get(f"/api/v1/{cel[0]['open']}").status_code == 200
    assert apple.requests[0].url.path == f"/3/device/{TOKEN}"


def test_no_notify_sends_nothing_to_the_phones(app, monkeypatch):
    s, db, client = app()
    pushover(monkeypatch)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    assert alerts.digest(db, s, notify_on=False) == "off"
    assert not apple.requests


def test_with_apns_unset_nothing_reaches_apple_and_pushover_is_unchanged(app, monkeypatch):
    s, db, client = app(apns=False)
    sent = pushover(monkeypatch)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    alerts.instant(db, s)
    alerts.digest(db, s)
    assert not apple.requests
    assert [a for a, _ in sent] == [
        (
            URLS,
            "GAINAX limited cel: Mossling key frame",
            "¥120,000 · Yahoo · Sheet A-12",
            f"{OURS}/cel/2",
            "Open cel",
            0,
        ),
        (
            URLS,
            sent[1][0][1],  # wording pinned in test_web
            sent[1][0][2],
            f"{OURS}/today",
            "Open today",
            sweep.notify.QUIET,  # a digest is quiet
        ),
    ]
    assert all(k == {} for _, k in sent)


@pytest.mark.parametrize("how", ["raises", "refused", "unreachable"])
def test_a_failed_push_never_fails_the_alert(app, monkeypatch, how):
    s, db, client = app()
    sent = pushover(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    if how == "raises":

        def boom(*_a, **_k):
            raise RuntimeError("apple down")

        monkeypatch.setattr(push, "send", boom)
    elif how == "refused":
        apple_answers(monkeypatch, status=403)
    else:

        def unreachable(request):
            raise httpx.ConnectError("no route", request=request)

        monkeypatch.setattr(
            push, "send", functools.partial(push.send, transport=httpx.MockTransport(unreachable))
        )
    assert alerts.instant(db, s) == ["cel 2: sent"]
    assert db.one("SELECT instant_sent FROM cels WHERE id = 2")["instant_sent"]
    assert alerts.digest(db, s) == "sent"
    assert not alerts.pending(db)
    assert len(sent) == 2


def test_an_alert_is_marked_sent_on_the_channels_answer_not_the_phones(app, monkeypatch):
    s, db, client = app()
    refused = "failed: a channel refused the message"
    pushover(monkeypatch, refused)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    assert alerts.instant(db, s) == ["cel 2: failed"]
    assert db.one("SELECT instant_sent FROM cels WHERE id = 2")["instant_sent"] is None
    assert alerts.digest(db, s) == "failed"
    assert alerts.pending(db)
    assert len(apple.requests) == 2  # the phone took both, and neither is marked
    db.run("UPDATE cels SET first_seen = '2025-12-31 09:00:00' WHERE id = 2")
    retried = pushover(monkeypatch)
    assert alerts.instant(db, s) == ["cel 2: sent"]
    assert len(retried) == 1 and len(apple.requests) == 2
    assert not alerts.instant(db, s)
    assert db.one("SELECT instant_sent FROM cels WHERE id = 2")["instant_sent"]


def test_a_retried_digest_goes_only_to_what_refused_it(app, monkeypatch):
    s, db, client = app()
    good, bad = "pover://good@token", "pover://bad@token"
    s = dataclasses.replace(s, common=dataclasses.replace(s.common, apprise_urls=f"{good},{bad}"))
    refusing, sent = {bad}, []
    monkeypatch.setattr(alerts.mail, "run", lambda *_a: ("off", []))

    def channel(urls, *_a):
        sent.extend(urls.split(","))
        return sweep.notify.REFUSED if refusing & set(urls.split(",")) else "sent"

    monkeypatch.setattr(sweep.notify, "_apprise", channel)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})

    alerts.digest(db, s)
    assert sent == [good, bad] and len(apple.requests) == 1
    assert len(alerts.pending(db)) == 2  # one channel refused: still owed
    refusing.clear()
    assert alerts.digest(db, s) == "sent"
    assert sent == [good, bad, bad] and len(apple.requests) == 1
    assert not alerts.pending(db)

    # The same row number, a new discovery: everyone is told.
    db.run("UPDATE cels SET digest_id = NULL, instance = 'new' WHERE id = 3")
    assert alerts.digest(db, s) == "sent"
    assert sent[3:] == [good, bad] and len(apple.requests) == 2


def test_a_digest_that_may_not_have_arrived_is_sent_again(app, monkeypatch):
    s, db, client = app()
    phone_only = dataclasses.replace(s, common=dataclasses.replace(s.common, apprise_urls=""))
    monkeypatch.setattr(alerts.mail, "run", lambda *_a: ("off", []))
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    apple = apple_answers(monkeypatch)

    apple.down = True
    assert alerts.digest(db, phone_only) == "unknown"
    assert len(alerts.pending(db)) == 2  # Apple could not be reached: still owed
    apple.down = False
    assert alerts.digest(db, phone_only) == "sent"
    assert len(apple.requests) == 2 and not alerts.pending(db)

    # With channels, every path is told again: one alert too many, not one too few.
    db.run("UPDATE cels SET digest_id = NULL, instance = instance || 'b' WHERE id IN (2, 3)")
    sent = pushover(monkeypatch, "failed: ReadTimeout")
    assert alerts.digest(db, s) == "unknown"
    assert len(sent) == 1 and len(apple.requests) == 3
    sent = pushover(monkeypatch)
    assert alerts.digest(db, s) == "sent"
    assert len(sent) == 1 and len(apple.requests) == 4
    assert not alerts.pending(db)


def test_a_phone_out_of_reach_is_tried_again_while_a_channel_refuses(app, monkeypatch):
    s, db, client = app()
    pushover(monkeypatch, sweep.notify.REFUSED)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    apple = apple_answers(monkeypatch)
    apple.down = True
    assert alerts.digest(db, s) == "failed"
    apple.down = False
    assert alerts.digest(db, s) == "failed"
    assert len(apple.requests) == 2  # Apple is back: the phone is told
    assert alerts.digest(db, s) == "failed"
    assert len(apple.requests) == 2  # and told once, while the channel still refuses
    assert len(alerts.pending(db)) == 2


def test_a_new_cel_makes_the_next_digest_a_new_alert(app, monkeypatch):
    s, db, _ = app()
    db.run("UPDATE cels SET baseline = 1 WHERE id = 3")
    pushover(monkeypatch)
    alerts.digest(db, s)
    db.run("UPDATE cels SET digest_id = NULL WHERE id = 2")  # sent, but its marking was lost
    db.run("UPDATE cels SET baseline = 0 WHERE id = 3")  # a cel found since
    sent = pushover(monkeypatch)
    assert alerts.digest(db, s) == "sent"
    assert len(sent) == 1 and sent[0][0][1].startswith("New cels: 2 ")
    assert not alerts.pending(db)


def test_a_digest_not_marked_after_its_send_is_not_sent_twice(app, monkeypatch):
    s, db, client = app()
    sent = pushover(monkeypatch)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    db.run(
        "CREATE TRIGGER full BEFORE UPDATE OF digest_id ON cels"
        " BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        alerts.digest(db, s)
    assert len(alerts.pending(db)) == 2
    db.run("DROP TRIGGER full")
    assert alerts.digest(db, s) == "sent"
    assert len(sent) == 1 and len(apple.requests) == 1
    assert not alerts.pending(db)


def receipts(db):
    rows = db.all("SELECT value FROM kv WHERE key LIKE 'fk_delivery:%'")
    return [sorted(json.loads(r["value"]).values()) for r in rows]


def test_an_announced_cel_leaves_no_receipt_though_the_phone_refused(app, monkeypatch):
    s, db, client = app()
    sent = pushover(monkeypatch)
    apple = apple_answers(monkeypatch, status=403)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    assert alerts.instant(db, s) == ["cel 2: sent"]
    assert not receipts(db)
    assert not alerts.instant(db, s)
    assert len(sent) == 1 and len(apple.requests) == 1


def test_a_refused_cel_alert_keeps_its_receipt_until_it_is_sent(app, monkeypatch):
    s, db, client = app()
    pushover(monkeypatch, sweep.notify.REFUSED)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    assert alerts.instant(db, s) == ["cel 2: failed"]
    assert receipts(db) == [["failed", "sent"]]
    retried = pushover(monkeypatch)
    assert alerts.instant(db, s) == ["cel 2: sent"]
    assert len(retried) == 1 and len(apple.requests) == 1  # the phone is not told twice
    assert not receipts(db)


@pytest.mark.parametrize(
    "hidden, back", [("rejected = 1", "rejected = 0"), ("vote = 'bad'", "vote = NULL")]
)
def test_a_hidden_cel_keeps_its_receipt_as_it_may_come_back(app, monkeypatch, hidden, back):
    s, db, client = app()
    pushover(monkeypatch, sweep.notify.REFUSED)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    alerts.instant(db, s)
    db.run(f"UPDATE cels SET {hidden} WHERE id = 2")
    assert not alerts.instant(db, s)
    assert receipts(db) == [["failed", "sent"]]
    db.run(f"UPDATE cels SET {back} WHERE id = 2")
    pushover(monkeypatch)
    assert alerts.instant(db, s) == ["cel 2: sent"]
    assert len(apple.requests) == 1


@pytest.mark.parametrize(
    "mark", ["instant_sent = 'x'", "digest_id = 1", "mailed = 'x'", "digest_id = 1, gainax = 0"]
)
def test_a_sweep_clears_the_receipts_of_cels_announced_before(app, monkeypatch, mark):
    s, db, _ = app()
    pushover(monkeypatch, sweep.notify.REFUSED)
    alerts.instant(db, s)
    assert len(receipts(db)) == 1
    db.run(f"UPDATE cels SET {mark} WHERE id = 2")
    assert not alerts.instant(db, s)
    assert not receipts(db)


def test_a_digest_leaves_a_receipt_only_while_it_is_owed(app, monkeypatch):
    s, db, _ = app()
    pushover(monkeypatch, sweep.notify.REFUSED)
    assert alerts.digest(db, s) == "failed"
    assert len(receipts(db)) == 1
    pushover(monkeypatch)
    assert alerts.digest(db, s) == "sent"
    assert not receipts(db) and not alerts.pending(db)


def test_a_digest_asked_again_as_a_new_event_leaves_no_old_receipt(app, monkeypatch):
    s, db, _ = app()
    pushover(monkeypatch, "failed: ReadTimeout")
    assert alerts.digest(db, s) == "unknown"
    assert not receipts(db) and len(alerts.pending(db)) == 2
    sent = pushover(monkeypatch)
    assert alerts.digest(db, s) == "sent"
    assert len(sent) == 1 and not receipts(db)


def test_a_digest_set_that_comes_round_again_is_not_repeated(app, monkeypatch):
    s, db, client = app()
    pushover(monkeypatch, sweep.notify.REFUSED)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    for rejected, told in ((1, 1), (0, 2), (1, 2)):  # cel 3 joins, then is rejected
        db.run("UPDATE cels SET rejected = ? WHERE id = 3", rejected)
        assert alerts.digest(db, s) == "failed"
        assert len(apple.requests) == told


def test_receipts_that_cannot_be_removed_stop_no_alert(app, monkeypatch, caplog):
    s, db, _ = app()
    pushover(monkeypatch)

    def broken(*_a):
        raise sqlite3.OperationalError("secret address")

    with monkeypatch.context() as m:
        m.setattr(alerts.delivery, "abandon", broken)
        assert alerts.instant(db, s) == ["cel 2: sent"]
        assert alerts.digest(db, s) == "sent"
    assert not alerts.pending(db) and len(receipts(db)) == 2
    assert "OperationalError" in caplog.text and "secret address" not in caplog.text
    assert not alerts.instant(db, s)
    assert len(receipts(db)) == 1  # the next sweep clears the cel's; a digest has one chance


def test_an_alert_sent_once_is_in_the_history_once(app, monkeypatch):
    s, db, client = app()
    pushover(monkeypatch)
    apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    alerts.instant(db, s)
    alerts.digest(db, s)
    r = client.get("/api/v1/notifications")
    assert r.status_code == 200
    assert [(n["title"], n["open"], n["state_label"]) for n in r.json()["items"]] == [
        (r.json()["items"][0]["title"], None, "Sent"),
        ("GAINAX limited cel: Mossling key frame", "cels/2", "Sent"),
    ]


def test_push_test_with_no_devices(app, capsys):
    app()
    assert cli.main(["push-test"]) == 0
    assert capsys.readouterr().out.strip() == "No devices registered."


def test_push_test_when_every_device_has_expired(app, monkeypatch, capsys):
    monkeypatch.setenv("APNS_KEEP_DAYS", "90")
    _, db, _ = app()
    push.register(db, TOKEN, "production", now=0)
    apple = apple_answers(monkeypatch)
    assert cli.main(["push-test"]) == 0
    assert capsys.readouterr().out.strip() == "No devices registered."
    assert not apple.requests and not push.phones(db)


def test_an_unsent_test_with_a_current_device_fails(app, monkeypatch):
    _, db, _ = app()
    push.register(db, TOKEN, "production")
    monkeypatch.setattr(push, "test", lambda *_: [])
    assert cli.main(["push-test"]) == 1


@pytest.mark.parametrize("status,code", [(200, 0), (403, 1)])
def test_push_test_reports_each_device(app, monkeypatch, capsys, status, code):
    _, db, _ = app()
    push.register(db, TOKEN, "production")
    apple = apple_answers(monkeypatch, status)
    assert cli.main(["push-test"]) == code
    out = capsys.readouterr().out
    assert out.startswith(TOKEN[:8]) and TOKEN not in out
    body = json.loads(apple.requests[0].content)
    assert body["aps"]["alert"] == {"title": "Test alert", "body": "Sakuga can reach this phone."}


def test_push_forget_removes_the_one_phone_that_matches(app, capsys):
    _, db, _ = app()
    twin, other = TOKEN[:8] + "ef" * 28, "cd" * 32
    for token in (TOKEN, twin, other):
        push.register(db, token, "production")

    def left():
        return {d["token"] for d in devices(db)}

    for device in (TOKEN[:8], "ffff", ""):  # two phones, none, no characters
        assert cli.main(["push-forget", device]) == 1
        assert capsys.readouterr().out.startswith("failed: ")
        assert left() == {TOKEN, twin, other}
    assert cli.main(["push-forget", other[:8]]) == 0
    assert capsys.readouterr().out.strip() == "removed"
    assert left() == {TOKEN, twin}


def test_the_cel_alert_fixture_is_what_a_cel_alert_sends(app, monkeypatch):
    s, db, client = app()
    pushover(monkeypatch)
    apple = apple_answers(monkeypatch)
    client.put(f"/api/v1/devices/{TOKEN}", json={"environment": "production"})
    alerts.instant(db, s)
    assert json.loads(apple.requests[0].content) == json.loads(FIXTURE.read_text())
