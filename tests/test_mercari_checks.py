"""Mercari's own item pages, opened to see whether a stale listing sold: only when the answer counts."""

import dataclasses
from unittest.mock import MagicMock

from sakuga import sweep
from sakuga.llm import LLM

OLD = "2026-01-01 09:00:00"


def test_no_page_is_checked_while_a_mercari_search_fails(env, monkeypatch):
    s, db = env
    s = dataclasses.replace(s, tries=1)
    db.run("DELETE FROM listings")
    for n in range(13):  # one more than a sweep checks
        db.run(
            "INSERT INTO listings (id, source, cel_id, title, url, franchise, kind, first_seen,"
            " last_seen) VALUES (?, 'Mercari', 3, 'セル画', ?, 'eva', 'cel', ?, ?)",
            f"mercari:m{n}",
            f"https://example.invalid/{n}",
            OLD,
            OLD,
        )
    down, opened = [True], []

    def second(_page):
        if down[0]:
            raise RuntimeError("no results")
        return []

    def sold(_page, url):
        opened.append(url)
        return False

    monkeypatch.setattr("playwright.sync_api.sync_playwright", MagicMock())
    monkeypatch.setattr(
        sweep,
        "jobs",
        lambda: [("mercari:a", "Mercari", lambda _p: []), ("mercari:b", "Mercari", second)],
    )
    monkeypatch.setattr(sweep.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sweep, "mercari_available", sold)

    def swept():
        """The pages one sweep opened, and how many listings are still for sale after it."""
        opened.clear()
        assert sweep.run(db, s, notify_on=False, llm=LLM("", "", ""))
        left = db.one("SELECT COUNT(*) n FROM listings WHERE active = 1")
        return len(set(opened)), left["n"]

    assert [swept(), swept()] == [(0, 13), (0, 13)]
    assert not db.all("SELECT id FROM listings WHERE checked IS NOT NULL")  # still first in line
    down[0] = False
    assert [swept(), swept()] == [(12, 1), (1, 0)]
