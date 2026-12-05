"""Who may reach the pages: known host names only, and a write only from our own pages or a
client that sends no browser headers (the phone, curl). Every name here is made up."""

import logging
import os

import pytest
from fastapi.testclient import TestClient
from sakuga import config, sweep
from sakuga.db import DB
from sakuga.web import create_app

HOST = "sakuga.example.test"
OURS = f"https://{HOST}"
PHOTO = "0123456789abcdef01234567.jpg"
CROSS = [
    {"origin": "https://elsewhere.example"},
    {"sec-fetch-site": "cross-site"},
    {"origin": "null"},
]
# Every write there is: the Runs page's Run now button and the phone's Sweep now.
WRITES = ["/runs/now", "/api/v1/sweep"]


def build(tmp_path, monkeypatch, **env):
    """The app with only the given settings: nothing inherited from the shell running the tests."""
    for name in list(os.environ):
        if name.startswith("SAKUGA_") or name in ("APP_VERSION", "APPRISE_URLS"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("SAKUGA_DATA", str(tmp_path))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    s = config.load()
    (s.img_dir / PHOTO).write_bytes(b"\xff\xd8\xff")
    db = DB(s.common.db_path)
    started: list[str] = []
    monkeypatch.setattr(sweep, "start", lambda *a: started.append("manual") or True)
    return create_app(s, db), db, started


@pytest.fixture
def guarded(tmp_path, monkeypatch):
    return build(
        tmp_path, monkeypatch, SAKUGA_PUBLIC_URL=OURS, SAKUGA_ALLOWED_HOSTS="sakuga.internal"
    )


def test_an_unknown_host_is_refused_once_hosts_are_configured(guarded):
    app, _, _ = guarded
    assert TestClient(app, base_url="http://elsewhere.example").get("/today").status_code == 400
    assert TestClient(app, base_url=OURS).get("/today").status_code == 200
    assert TestClient(app, base_url="http://sakuga.internal:8080").get("/today").status_code == 200
    assert TestClient(app, base_url="http://localhost:8080").get("/today").status_code == 200


def test_photos_the_mail_links_to_answer_under_the_public_name_only(guarded):
    app, _, _ = guarded
    assert TestClient(app, base_url=OURS).get(f"/img/{PHOTO}").status_code == 200
    assert (
        TestClient(app, base_url="http://elsewhere.example").get(f"/img/{PHOTO}").status_code == 400
    )


def test_probes_and_the_scrape_answer_under_any_host(guarded):
    client = TestClient(guarded[0], base_url="http://10.0.0.9:8080")
    assert client.get("/health").status_code == 200
    assert client.get("/metrics").status_code == 200
    assert client.get("/today").status_code == 400
    assert client.get("/api/v1/status").status_code == 400


def test_with_no_hosts_configured_any_host_is_answered_and_a_warning_says_so(
    tmp_path, monkeypatch, caplog
):
    with caplog.at_level(logging.WARNING):
        app, _, _ = build(tmp_path, monkeypatch)
    assert "SAKUGA_ALLOWED_HOSTS" in caplog.text
    assert TestClient(app, base_url="http://anything.example").get("/today").status_code == 200


@pytest.mark.parametrize("headers", CROSS)
@pytest.mark.parametrize("path", WRITES)
def test_a_write_another_site_sent_is_refused_and_changes_nothing(guarded, path, headers):
    app, _, started = guarded
    client = TestClient(app, base_url=OURS)
    got = client.post(path, headers=headers, follow_redirects=False)
    assert got.status_code == 403
    assert started == []


def test_a_write_from_our_own_page_is_accepted(guarded):
    app, _, started = guarded
    client = TestClient(app, base_url=OURS)
    ours = {"origin": OURS, "sec-fetch-site": "same-origin"}
    got = client.post("/runs/now", headers=ours, follow_redirects=False)
    assert got.status_code == 303 and got.headers["location"] == "/runs?run=started"
    assert started == ["manual"]


def test_a_write_with_no_browser_headers_is_accepted(guarded):
    """The phone app and curl send no Origin and no Sec-Fetch headers."""
    app, _, started = guarded
    client = TestClient(app, base_url=OURS)
    assert client.post("/api/v1/sweep").status_code == 202
    assert client.post("/runs/now", follow_redirects=False).status_code == 303
    assert started == ["manual", "manual"]
