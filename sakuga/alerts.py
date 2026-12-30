"""What is announced and when: the instant GAINAX alert, and the daily digest by push and email."""

from __future__ import annotations

import datetime as dt
import logging
import threading
from typing import Iterable

from fieldkit import delivery, notify

from . import catalog, filters, mail, votes
from .config import Settings
from .db import DB

log = logging.getLogger(__name__)
# The digest runs on its own scheduler thread: one lock covers choosing, sending and marking, so a
# GAINAX cel cannot go out both instantly and in the digest.
NOTIFY_LOCK = threading.Lock()
DIGEST_AGAIN = "digest_again"  # kv: how many digests' pushes may not have arrived


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def price_text(yen: int | None, gbp: float | None) -> str:
    if yen:
        return f"¥{yen:,}" + (f" (~£{gbp:,.0f})" if gbp else "")
    return f"£{gbp:,.0f}" if gbp else "price not shown"


def _forget(db: DB, events: Iterable[str]) -> None:
    """Drop the delivery receipts of events that can never be sent again. Only housekeeping: a
    failure is logged and never stops an alert."""
    try:
        delivery.abandon(db, events)
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warning("delivery receipts not removed: %s", type(e).__name__)


def instant(db: DB, s: Settings) -> list[str]:
    """Instant alerts under the notify lock."""
    with NOTIFY_LOCK:
        return _instant(db, s)


def _instant(db: DB, s: Settings) -> list[str]:
    """GAINAX limited cels alert at once (priority 1); everything else waits for the digest.

    Read from the catalogue, not this sweep's new cels, so a send that failed is retried next sweep.
    """
    out = []
    for cel in db.all(
        "SELECT * FROM cels WHERE gainax = 1 AND baseline = 0 AND instant_sent IS NULL AND rejected = 0"
        f" AND digest_id IS NULL AND mailed IS NULL AND {votes.NOT_BAD}"  # mailed: already carried
    ):
        cel_id = cel["id"]
        lst = db.one(
            "SELECT source, yen, gbp FROM listings l WHERE cel_id = ? AND ok = 1"
            f" ORDER BY {catalog.BEST_FIRST} LIMIT 1",  # nosec B608
            cel_id,
        )
        price = price_text(lst["yen"], lst["gbp"]) if lst else ""
        title, body, button = notify.compose(
            "GAINAX limited cel",
            (cel["title_en"] or cel["title_jp"])[:120],
            [price, lst["source"] if lst else "", cel["notes"]],
            "cel",
        )
        # A refused channel is retried for the same discovery without repeating a
        # confirmed phone alert. A reused id with a new discovery is a new event.
        r = delivery.deliver(
            db,
            s.common,
            f"cel/{cel_id}/{cel['instance']}",
            title,
            body,
            s.common.link(f"/cel/{cel_id}"),
            button,
            open=f"cels/{cel_id}",
            collapse=f"cels/{cel_id}",
        ).required
        if r == "sent":  # marked only after the send succeeded
            db.run("UPDATE cels SET instant_sent = ? WHERE id = ?", now(), cel_id)
        out.append(f"cel {cel_id}: {r}")
    # Every announced cel, each sweep (5,000 take 0.3 s): also clears one the digest or email
    # announced, and one kept last time. Not a rejected or badly rated cel: that can be undone,
    # and its alert is then owed.
    announced = db.all(
        "SELECT id, instance FROM cels"
        " WHERE instant_sent IS NOT NULL OR digest_id IS NOT NULL OR mailed IS NOT NULL"
    )
    _forget(db, [f"cel/{c['id']}/{c['instance']}" for c in announced])
    return out


def new_since_digest(db: DB) -> list:
    """Today's discoveries: cels first seen since the last digest. A GAINAX cel alerted instantly
    never joins a digest, so it shows only until the next digest goes out."""
    last = db.one("SELECT MAX(created) t FROM digests")
    since = last["t"] if last and last["t"] else ""
    return db.all(
        "SELECT * FROM cels WHERE digest_id IS NULL AND baseline = 0 AND rejected = 0"
        " AND (instant_sent IS NULL OR instant_sent >= ?) ORDER BY first_seen DESC",
        since,
    )


def pending(db: DB) -> list:
    """Cels first seen since the last digest (the first sweep's catalogue is not news)."""
    return db.all(
        "SELECT * FROM cels WHERE digest_id IS NULL AND baseline = 0 AND instant_sent IS NULL AND rejected = 0"
        " ORDER BY first_seen DESC"
    )


def digest(db: DB, s: Settings, notify_on: bool = True) -> str:
    """The daily digest under the notify lock."""
    with NOTIFY_LOCK:
        return _digest(db, s, notify_on)


def _digest(db: DB, s: Settings, notify_on: bool = True) -> str:
    """The daily alert: one Pushover message for every cel first seen since the last one (nothing
    new, no message), and the daily email, which goes every day. The cels are marked as digested
    once either channel delivered them."""
    email, mailed = mail.run(db, s) if notify_on else ("off", [])
    owed = pending(db)
    cels = [c for c in owed if c["vote"] != "bad" or c["id"] in mailed]  # bad: not announced
    if not cels:
        log.info("digest: nothing new (email %s)", email)
        return email if email.startswith("failed") else "nothing new"
    by: dict[str, int] = {}
    for c in cels:
        by[c["franchise"]] = by.get(c["franchise"], 0) + 1
    label = {k: f["label"] for k, f in filters.FRANCHISES.items()}
    counts = ", ".join(f"{n} {label.get(k, k)}" for k, n in sorted(by.items(), key=lambda x: -x[1]))
    facts = []
    for c in cels[:3]:
        lst = db.one(
            "SELECT source, yen, gbp FROM listings l WHERE cel_id = ? AND ok = 1"
            f" ORDER BY {catalog.BEST_FIRST} LIMIT 1",  # nosec B608
            c["id"],
        )
        name = (c["title_en"] or c["title_jp"])[:60]
        facts.append(f"{name} {price_text(lst['yen'], lst['gbp'])}" if lst else name)
    n = len(cels)
    if n > 3:
        facts.append(f"{n - 3} more")
    title, body, button = notify.compose(
        "New cels" if n != 1 else "New cel", counts, facts, "today"
    )
    # One event per set of discoveries: a retry of the same set goes only to what refused it, and
    # a new cel makes a new event. `instance`, as a cel's row number can be used again.
    # deliver() never repeats an unknown outcome, so while these cels are owed the next digest asks
    # as a new event, on every path: an alert that comes twice is better than one that never comes.
    again = db.get(DIGEST_AGAIN, 0)
    event = f"digest/{again}/" + "/".join(sorted(c["instance"] for c in cels))
    told = (
        delivery.deliver(
            db,
            s.common,
            event,
            title,
            body,
            s.common.link("/today"),
            button,
            priority=notify.QUIET,  # a digest is quiet, as every app's is
        )
        if notify_on
        else delivery.Result((), "off")
    )
    push = told.required
    asks_again = push != "sent" and "unknown" in (*told.channels, told.phone)
    if asks_again:
        db.put(DIGEST_AGAIN, again + 1)
    # "sent" if either channel delivered; "off" (both off) keeps them pending
    r = "sent" if "sent" in (push, email) else push if push != "off" else email
    # Only what a channel delivered: Pushover sent `cels`, the email its own list. A cel emailed
    # earlier whose marking was cut off (a restart) is caught here too.
    # pending() is read after the email, so every cel it newly carried is in `cels`.
    done = {
        c["id"]
        for c in owed  # one rated bad after an earlier email went is marked too, never pushed
        if (c in cels and push == "sent")
        or c["id"] in mailed
        or c["mailed"] not in (None, "before email")
    }
    if done:
        # One transaction, after the sends: Today reads the newest digest, so a row must never be
        # there without the cels it counts.
        with db.tx() as con:
            did = con.execute(
                "INSERT INTO digests (created, cels, result) VALUES (?,?,?)",
                (now(), len(done), f"push {push}, email {email}"),
            ).lastrowid
            con.executemany(
                "UPDATE cels SET digest_id = ? WHERE id = ? AND digest_id IS NULL",
                [(did, i) for i in sorted(done)],
            )
    # The counter only rises and a digested cel is never pending, so this event cannot come round
    # again. Any other can: a cel that joins the set may be rejected before the next digest.
    if asks_again or any(c["id"] in done for c in cels):
        _forget(db, [event])
    log.info("digest of %d cels: %s", n, r)
    return r
