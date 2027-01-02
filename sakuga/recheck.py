"""Listings judged again after they were stored, and the cels hidden or shown by it."""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from typing import Iterator

from . import catalog, filters
from .alerts import NOTIFY_LOCK, now, price_text
from .config import Settings
from .db import DB
from .filters import FRANCHISES
from .llm import LLM

log = logging.getLogger(__name__)


@contextmanager
def one_listing(listing_id: str, lost: set[str]) -> Iterator[None]:
    """The work on one listing: an error in it is logged, the listing's id goes into lost, and the
    sweep goes on with the next one. A database that cannot be used at all still ends the sweep."""
    try:
        yield
    except sqlite3.OperationalError:  # a full disk, a lock: not about this listing
        raise
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warning("listing %s left out: %s", listing_id, type(e).__name__, exc_info=True)
        lost.add(listing_id)


def reconcile_hidden(db: DB) -> None:
    """A cel is hidden exactly when it has sightings and the LLM rejected all of them.

    Derived once per sweep, so every path that moves listings (relists, late-photo regrouping) agrees.
    """
    with NOTIFY_LOCK:
        db.run(
            "UPDATE cels SET rejected = (EXISTS (SELECT 1 FROM listings l WHERE l.cel_id = cels.id)"
            " AND NOT EXISTS (SELECT 1 FROM listings l WHERE l.cel_id = cels.id AND l.ok = 1)),"
            " kind = CASE WHEN id IN (SELECT cel_id FROM listings WHERE ok = 1 AND kind = 'limited')"
            " THEN 'limited' WHEN kind = 'limited' THEN 'cel' ELSE kind END"
        )


def recheck_wrong_show(db: DB) -> int:
    """Send to backfill every accepted listing whose stored verdict fails catalog.wrong_show.

    Those verdicts came from before that rule, under a prompt that never warned of padded titles, so
    the LLM is asked again rather than taken at its old word; backfill drops the listing if it still
    names another show. Returns the number sent.
    """
    sent = 0
    for r in db.all(
        "SELECT id, franchise, verdict, hinted FROM listings"
        " WHERE ok = 1 AND recheck = 0 AND verdict != ''"
    ):
        try:
            verdict = json.loads(r["verdict"])
        except json.JSONDecodeError:
            continue
        if isinstance(verdict, dict) and catalog.wrong_show(
            r["franchise"], verdict, bool(r["hinted"])
        ):
            db.run("UPDATE listings SET recheck = 1 WHERE id = ?", r["id"])
            sent += 1
    return sent


DB_SERIES = "dragonball_series_rechecked"  # kv: the one-off below has run


def recheck_dragon_ball(db: DB) -> int:
    """Once: Dragon Ball listings the LLM rejected on a second look as another show, under the prompt
    that called every character but Broly, Vegeta and Goku "other", wait hidden for backfill, which
    brings them back if the LLM now names the series. Returns the number sent.

    One rejected on first sight holds no cel and is left as it is: none had been by 2026-11-15 09:30,
    and the rule had stood for under two hours.
    """
    if db.get(DB_SERIES, False):
        return 0
    labels = [FRANCHISES[k]["label"] for k in sorted(catalog.DRAGON_BALL) if k in FRANCHISES]
    rows = [
        r
        for r in db.all("SELECT id, reason FROM listings WHERE ok = 0 AND cel_id IS NOT NULL")
        if any(r["reason"].startswith(f"LLM: not {label},") for label in labels)
    ]
    with NOTIFY_LOCK, db.tx() as con:
        for r in rows:
            con.execute("UPDATE listings SET recheck = 1 WHERE id = ?", (r["id"],))
        con.execute(
            "INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (DB_SERIES, json.dumps(True))
        )
    return len(rows)


MAX_BACKFILL = 50


def backfill(
    db: DB, llm: LLM, s: Settings, limit: int = MAX_BACKFILL, lost: set[str] | None = None
) -> int:
    """Ask the LLM again about kept listings it never answered for (a timeout, a cut-off reply),
    or whose further photos arrived after its verdict.

    The verdict counts as it would have on first sight: a Cel Club cel, print or drawing leaves the
    catalogue (its cel is hidden if nothing else holds it), and kind and GAINAX follow the LLM. Returns the number answered.
    The ids of listings that could not be stored are added to lost.
    """
    lost = set() if lost is None else lost
    rows = db.all(
        "SELECT l.id, l.title, l.extra, l.yen, l.gbp, l.image, l.photos, l.franchise, l.cel_id, l.hinted,"
        " c.gainax FROM listings l LEFT JOIN cels c ON c.id = l.cel_id"
        # A rejected listing is asked again only when sent back (recheck_dragon_ball).
        " WHERE (l.ok = 1 AND l.verdict = '' OR l.recheck = 1) AND (l.ok = 1 OR l.cel_id IS NOT NULL)"
        " AND l.image != ''"  # sold ones too: they hold a cel visible
        # Never asked first, newest first; then the longest since the last try, so failures rotate.
        " ORDER BY l.asked IS NOT NULL, l.asked, l.first_seen DESC LIMIT ?",
        limit,
    )

    def ask(r) -> bool:
        db.run("UPDATE listings SET asked = ? WHERE id = ?", now(), r["id"])
        more = json.loads(r["photos"]) if r["photos"] else []
        verdict = llm.classify(
            r["title"],
            r["extra"],
            price_text(r["yen"], r["gbp"]),
            [s.img_dir / f for f in [r["image"], *more]],
        )
        if not verdict:
            return False
        drawing = filters.names_drawing(r["title"], r["extra"])
        kind = filters.stored_kind(r)
        k = catalog.keep(r["franchise"], kind, verdict, bool(r["hinted"]), drawing)
        # One transaction per listing: an interruption leaves the listing and its cel consistent.
        with NOTIFY_LOCK, db.tx() as con:
            if not k.ok:
                con.execute(
                    "UPDATE listings SET verdict=?, ok=0, reason=?, kind=?, recheck=0 WHERE id=?",
                    (json_text(verdict), k.reason, k.kind, r["id"]),
                )
                # Hidden, not deleted: its id stays out of reuse (alert links), and relists still match it.
                con.execute(
                    "UPDATE cels SET rejected = 1 WHERE id = ? AND NOT EXISTS"
                    " (SELECT 1 FROM listings WHERE cel_id = cels.id AND ok = 1)",
                    (r["cel_id"],),
                )
                log.info("listing %s dropped on a second look: %s", r["id"], k.reason)
                return True
            con.execute(
                "UPDATE listings SET verdict=?, kind=?, recheck=0, ok=1, reason='' WHERE id=?",
                (json_text(verdict), k.kind, r["id"]),
            )
            con.execute(
                "UPDATE cels SET title_en = CASE WHEN title_en = '' THEN ? ELSE title_en END,"
                " notes = CASE WHEN notes = '' THEN ? ELSE notes END,"
                " kind = ?, gainax = ? WHERE id = ?",
                (
                    verdict.get("title_en", ""),
                    notes_text(verdict),
                    k.kind,
                    int(k.gainax),  # the LLM decides GAINAX either way, as on first sight
                    r["cel_id"],
                ),
            )
        return True

    answered = 0
    for r in rows:
        with one_listing(r["id"], lost):
            answered += ask(r)
    return answered


def json_text(v) -> str:
    return json.dumps(v, ensure_ascii=False) if v else ""


def notes_text(v: dict) -> str:
    bits = []
    if v.get("characters"):
        bits.append(", ".join(v["characters"]))
    if v.get("episode_cut"):
        bits.append(v["episode_cut"])
    if v.get("background"):
        bits.append("with background")
    if v.get("notes"):
        bits.append(v["notes"])
    return " · ".join(bits)[:400]
