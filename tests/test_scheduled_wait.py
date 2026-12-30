"""A scheduled sweep that finds another one going waits for it; one started by hand does not."""

import datetime as dt
import threading

import pytest
from fastapi.testclient import TestClient
from fieldkit import runs
from sakuga import sweep, web

SAME = {"origin": "http://testserver", "sec-fetch-site": "same-origin"}


@pytest.fixture(name="client")
def _client(env, monkeypatch):
    """The app with its schedules caught instead of started: ``client.jobs`` by name."""
    s, db = env
    jobs = {}
    far = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=8)  # the wait is a part of this
    monkeypatch.setattr(runs, "EVERY", 0.02)
    monkeypatch.setattr(web.scheduler, "next_time", lambda *_: far)
    monkeypatch.setattr(web.scheduler, "start", lambda _e, _tz, job, name: jobs.update({name: job}))
    monkeypatch.setattr(web.scheduler, "missed", lambda *_: False)
    client = TestClient(web.create_app(s, db, start_scheduler=True))
    client.jobs = jobs
    return client


def test_a_scheduled_sweep_waits_for_the_lock_and_run_now_is_refused_at_once(
    env, client, monkeypatch
):
    _, db = env
    swept = []
    monkeypatch.setattr(sweep, "_sweep", lambda _db, _s, trigger, *_: swept.append(trigger) or 1)
    due = threading.Thread(target=client.jobs["sweep"], daemon=True)
    with runs.only(db) as mine:
        assert mine
        due.start()
        due.join(0.5)
        assert due.is_alive()  # refused, and still waiting
        pressed = client.post("/runs/now", headers=SAME, follow_redirects=False)
        assert pressed.headers["location"] == "/runs?run=busy"
        assert not swept
    due.join(10)
    assert not due.is_alive() and swept == ["schedule"]


def test_a_sweep_that_crashes_before_its_row_is_not_tried_again(client, monkeypatch):
    """It has no run ID to give, and its 0 must not read as refused, or it would sweep again."""
    tries = []
    monkeypatch.setattr(sweep, "_sweep", lambda *_: tries.append(1) or 0)
    due = threading.Thread(target=client.jobs["sweep"], daemon=True)
    due.start()
    due.join(10)
    assert not due.is_alive() and tries == [1]
