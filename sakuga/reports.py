"""The Reports page's figures, as the sections ``fieldkit.reports`` draws and the phone reads.

A cel counts here as the catalogue lists it: not hidden, and not rated bad. Only the ratings
table counts the bad ones. Nothing here knows a sale or a final price: a cel that is gone has no
listing still up, and that is all that is known."""

from __future__ import annotations

import datetime as dt
import sqlite3
import statistics
from typing import Any

from fieldkit import pages
from fieldkit import reports as fk

from . import catalog, views, votes
from .db import DB

KEPT = f"c.rejected = 0 AND c.{votes.NOT_BAD}"  # SQL: the cels the catalogue lists
FEW = 5  # a franchise with fewer priced cels has no median worth showing
YEN = [50_000, 100_000, 200_000, 400_000, 800_000, 1_600_000]  # each band double the last
DAYS = [2, 7, 14, 21, 28]  # a Yahoo auction runs a week at most, so the bands are weeks
LABELS = views.FILTERS["franchise"]


def fixed(con: sqlite3.Connection) -> list[tuple[str, int | None]]:
    """Every cel the catalogue lists, as its franchise and its fixed price in yen, None with no
    such price. An auction's bid is no asking price: one can start at ¥1. Of several fixed
    prices the cel's is the one its card would show, the lowest still up, else the lowest it
    had: ``last_seen`` is when a listing was last there, not when its price was last read."""
    rows = con.execute(
        "SELECT c.franchise, (SELECT l.yen FROM listings l WHERE l.cel_id = c.id AND l.ok = 1"
        f" AND l.auction = 0 AND l.yen > 0 ORDER BY {catalog.BEST_FIRST} LIMIT 1) yen"  # nosec B608
        f" FROM cels c WHERE {KEPT}"
    )
    return [(r["franchise"], r["yen"]) for r in rows]


def glance(
    con: sqlite3.Connection, prices: list[tuple[str, int]], now: dt.datetime
) -> dict[str, Any]:
    """The tiles: for sale, new this week, the typical price, and cels matched across sites."""
    week, fortnight = ((now - dt.timedelta(days=d)).strftime(catalog.TS) for d in (7, 14))
    n = con.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(c.available), 0) up,"
        " COALESCE(SUM(c.baseline = 0 AND c.first_seen >= ?1), 0) new,"
        " COALESCE(SUM(c.baseline = 0 AND c.first_seen >= ?2 AND c.first_seen < ?1), 0) before"
        f" FROM cels c WHERE {KEPT}",  # nosec B608
        (week, fortnight),
    ).fetchone()
    if not n["n"]:
        return fk.stats("Cels", [], empty="No cels catalogued yet.")
    both = con.execute(
        "SELECT COUNT(*) n FROM (SELECT l.cel_id FROM listings l JOIN cels c ON c.id = l.cel_id"
        f" WHERE l.ok = 1 AND {KEPT} GROUP BY l.cel_id HAVING COUNT(DISTINCT l.source) > 1)"  # nosec B608
    ).fetchone()
    price: tuple[Any, ...] = ("Typical asking price", None)
    if prices:
        median = round(statistics.median(yen for _, yen in prices))
        price = (price[0], views.yen(median), f"median of {len(prices):,} fixed prices")
    return fk.stats(
        "Cels",
        [
            ("For sale now", n["up"], f"of {n['n']:,} catalogued"),
            ("New in the last 7 days", n["new"], f"{n['before']:,} in the 7 days before"),
            price,
            ("Seen on more than one site", both["n"], "matched by their photos"),
        ],
        note="Cels rated bad are left out of every figure here except your ratings.",
    )


def typical(prices: list[tuple[str, int]]) -> dict[str, Any]:
    """The median fixed price of each franchise with enough cels for one, dearest first."""
    by: dict[str, list[int]] = {}
    for franchise, yen in prices:
        by.setdefault(franchise, []).append(yen)
    rows = sorted(
        ((round(statistics.median(v)), len(v), f) for f, v in by.items() if len(v) >= FEW),
        reverse=True,
    )
    return fk.bars(
        "Typical asking price by franchise",
        [(LABELS.get(f, f), m, f"{views.yen(m)} · {pages.count(n, 'cel')}") for m, n, f in rows],
        note="The median of each cel's fixed price in yen, for sale or not. A cel listed more than"
        " once counts at its lowest listing still up, else at the lowest last price. Auctions are"
        " left out, as a bid is not an asking price, and so is a franchise with fewer than"
        f" {FEW} such cels.",
        empty=f"No franchise has {FEW} cels with a fixed price yet.",
    )


def weekly(con: sqlite3.Connection, today: dt.date) -> dict[str, Any]:
    """New cels in each whole week, Monday to Sunday. The week tracking began and the week in
    progress are part weeks, and a cel of a first read was for sale before anyone looked."""
    monday = "date({}, 'weekday 0', '-6 days')"
    # tracking began with the first sweep that read a site, which may have catalogued nothing
    began = con.execute(
        f"SELECT {monday.format('MIN(t)')} week FROM"  # nosec B608
        " (SELECT MIN(started) t FROM runs WHERE listings > 0"
        " UNION ALL SELECT MIN(first_seen) FROM cels)"
    ).fetchone()
    counts = {
        r["week"]: r["n"]
        for r in con.execute(
            f"SELECT {monday.format('c.first_seen')} week, COUNT(*) n FROM cels c"  # nosec B608
            f" WHERE {KEPT} AND c.baseline = 0 GROUP BY 1"
        )
    }
    points = []
    # shortcut: every whole week since tracking began is a dot, bound it to the last year or two
    # once the chart is crowded.
    this_week = today - dt.timedelta(days=today.weekday())
    if began["week"]:
        week = dt.date.fromisoformat(began["week"]) + dt.timedelta(days=7)
        while week < this_week:
            points.append((week, counts.get(week.isoformat(), 0), "in the week from that Monday"))
            week += dt.timedelta(days=7)
    return fk.trend(
        "New cels each week",
        points,
        # the three whole weeks to last Sunday against the three before: an odd number each, so
        # the median is a whole number of cels
        days=21,
        now=this_week - dt.timedelta(days=1),
        what="Median new cels a week",
        noun="week",
        note="Cels first seen in each whole week, Monday to Sunday. Those already for sale when a"
        " franchise or site was first read are left out, and so is the week in progress.",
        empty="No whole week of tracking yet.",
    )


def spread(prices: list[tuple[str, int]], total: int) -> dict[str, Any]:
    """How the fixed prices are spread, and how much of the catalogue has one."""
    note = (
        f"The fixed price in yen of {len(prices):,} of the {total:,} cels catalogued, for sale or"
        " not. The rest show none: an auction's bid is not an asking price."
    )
    return fk.bars(
        "Asking prices",
        # bands of nothing would draw every band at 0 in place of the empty words
        fk.bands([yen for _, yen in prices], YEN, money="¥") if prices else [],
        note=note if prices else "",
        empty="No cel with a fixed price in yen yet.",
    )


def sites(con: sqlite3.Connection) -> dict[str, Any]:
    rows = con.execute(
        "SELECT l.source, COUNT(DISTINCT l.cel_id) n FROM listings l JOIN cels c ON c.id = l.cel_id"
        f" WHERE l.ok = 1 AND {KEPT} GROUP BY l.source ORDER BY n DESC, l.source"  # nosec B608
    )
    return fk.bars(
        "Where cels appear",
        [(r["source"], r["n"]) for r in rows],
        note="Every cel seen on each site, for sale or not. One listed on two sites counts on both.",
        empty="No cels catalogued yet.",
    )


def ratings(con: sqlite3.Connection) -> dict[str, Any]:
    """The owner's Good and Bad by franchise. The one section that counts the cels rated bad."""
    rows = con.execute(
        "SELECT franchise, COUNT(*) n, COALESCE(SUM(vote IS 'good'), 0) good,"
        " COALESCE(SUM(vote IS 'bad'), 0) bad FROM cels WHERE rejected = 0"
        " GROUP BY franchise ORDER BY good + bad DESC, franchise"
    ).fetchall()
    rated = sum(r["good"] + r["bad"] for r in rows)
    return fk.table(
        "Your ratings by franchise",
        ["Franchise", "Good", "Bad", "Share good"],
        [
            (
                LABELS.get(r["franchise"], r["franchise"]),
                r["good"],
                r["bad"],
                f"{round(100 * r['good'] / (r['good'] + r['bad']))}%",
            )
            for r in rows
            if r["good"] + r["bad"]
        ],
        note=(
            f"{rated:,} of {sum(r['n'] for r in rows):,} cels rated. Share good is of those rated"
            " in the franchise."
            if rated
            else ""
        ),
        empty="No cel rated yet.",
    )


def time_on_sale(con: sqlite3.Connection) -> dict[str, Any]:
    """Days a cel stayed listed, for those with no listing left. Gone is not sold."""
    days = [
        r["d"]
        for r in con.execute(
            "SELECT CAST(julianday(c.last_seen) - julianday(c.first_seen) AS INTEGER) d"
            f" FROM cels c WHERE {KEPT} AND c.available = 0 AND c.baseline = 0"  # nosec B608
        )
    ]
    note = (
        f"Days from first seen to last seen, for the {pages.count(len(days), 'cel')} no longer"
        " listed anywhere. That is not a sale: a listing can end or be withdrawn unsold. Cels"
        " already for sale when tracking began are left out, as their first day is not known."
    )
    return fk.bars(
        "Time on sale",
        fk.bands(days, DAYS, unit=" days") if days else [],
        note=note if days else "",
        empty="No cel first seen since tracking began has left every site yet.",
    )


def build(db: DB, now: dt.datetime | None = None) -> list[dict[str, Any]]:
    """Every section, the most telling first. ``now`` is for a test that must not hang on the clock."""
    now = now or dt.datetime.now(dt.timezone.utc)
    with db.tx() as con:
        con.execute(
            "BEGIN"
        )  # one snapshot: a vote or a sweep between reads cannot split the figures
        cels = fixed(con)
        prices = [(franchise, yen) for franchise, yen in cels if yen]
        return [
            glance(con, prices, now),
            typical(prices),
            weekly(con, now.date()),
            spread(prices, len(cels)),
            sites(con),
            ratings(con),
            time_on_sale(con),
        ]
