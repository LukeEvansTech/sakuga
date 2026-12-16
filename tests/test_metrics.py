"""/metrics and /health from fieldkit.metrics read the same as the routes they replaced."""

# pylint: disable=redefined-outer-name

import pytest
from fastapi.testclient import TestClient
from sakuga import config
from sakuga.db import DB
from sakuga.web import create_app

# The text origin/main served for each fixture below, captured from that code before the change.
GOLDEN = {
    "success": """# HELP sakuga_last_success_timestamp_seconds Finish time of the last sweep that read listings.
# TYPE sakuga_last_success_timestamp_seconds gauge
sakuga_last_success_timestamp_seconds 1795161900
# TYPE sakuga_last_run_failed gauge
sakuga_last_run_failed 0
# TYPE sakuga_cels gauge
sakuga_cels 2
# TYPE sakuga_cels_available gauge
sakuga_cels_available 1
""",
    "partial": """# HELP sakuga_last_success_timestamp_seconds Finish time of the last sweep that read listings.
# TYPE sakuga_last_success_timestamp_seconds gauge
sakuga_last_success_timestamp_seconds 1795163700
# TYPE sakuga_last_run_failed gauge
sakuga_last_run_failed 0
# TYPE sakuga_cels gauge
sakuga_cels 2
# TYPE sakuga_cels_available gauge
sakuga_cels_available 1
""",
    "failed": """# HELP sakuga_last_success_timestamp_seconds Finish time of the last sweep that read listings.
# TYPE sakuga_last_success_timestamp_seconds gauge
sakuga_last_success_timestamp_seconds 1795161900
# TYPE sakuga_last_run_failed gauge
sakuga_last_run_failed 1
# TYPE sakuga_cels gauge
sakuga_cels 2
# TYPE sakuga_cels_available gauge
sakuga_cels_available 1
""",
    "empty": """# HELP sakuga_last_success_timestamp_seconds Finish time of the last sweep that read listings.
# TYPE sakuga_last_success_timestamp_seconds gauge
sakuga_last_success_timestamp_seconds 0
# TYPE sakuga_last_run_failed gauge
sakuga_last_run_failed 0
# TYPE sakuga_cels gauge
sakuga_cels 0
# TYPE sakuga_cels_available gauge
sakuga_cels_available 0
""",
}

RUNS = {
    "success": [("success", "2026-11-20 08:05:00", 120)],
    "partial": [("partial", "2026-11-20 08:35:00", 90)],
    "failed": [("success", "2026-11-20 08:05:00", 120), ("failed", "2026-11-20 09:05:00", 0)],
    "empty": [],
}


@pytest.fixture(params=sorted(RUNS))
def served(request, tmp_path, monkeypatch):
    monkeypatch.setenv("SAKUGA_DATA", str(tmp_path))
    s = config.load()
    db = DB(s.common.db_path)
    for status, fin, listings in RUNS[request.param]:
        db.run(
            "INSERT INTO runs (started, finished, status, listings) VALUES (?, ?, ?, ?)",
            "2026-11-20 08:00:00",
            fin,
            status,
            listings,
        )
    if RUNS[request.param]:
        for avail in (1, 0):
            db.run(
                "INSERT INTO cels (franchise, kind, first_seen, last_seen, available)"
                " VALUES ('eva', 'cel', 't', 't', ?)",
                avail,
            )
    return request.param, TestClient(create_app(s, db)), s


def test_own_metrics_are_byte_for_byte_the_old_text(served):
    name, c, _ = served
    r = c.get("/metrics")
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text.startswith(GOLDEN[name])  # the shared fieldkit_* series follow its own
    assert 'fieldkit_build_info{app="sakuga"' in r.text
    # twelve hours, or thirteen over the autumn clock change
    assert "fieldkit_schedule_interval_seconds 4" in r.text
    if RUNS[name]:  # a crashed sweep is in the shared metrics the cluster alerts on
        assert "fieldkit_run_last_status" in r.text
    if name == "failed":
        assert "fieldkit_run_last_failure_timestamp_seconds" in r.text


def test_health_body_is_unchanged(served):
    _, c, s = served
    r = c.get("/health")
    assert (r.status_code, r.json()) == (200, {"ok": True, "version": s.common.version})
