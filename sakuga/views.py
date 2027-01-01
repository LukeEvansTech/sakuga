"""What the pages and the phone both show: the catalogue's filters, its cels, and their words."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator, Sequence
from typing import Annotated, Any

from fastapi import Path as InPath
from fieldkit import editions, pages
from fieldkit.find import matches

from . import alerts, votes
from .catalog import BEST_FIRST, ended
from .db import DB
from .filters import FRANCHISES

SOURCES = ["Yahoo", "Mercari", "Mandarake", "Mandarake auction", "eBay"]
KINDS = {"cel": "Cel", "limited": "Limited edition", "genga": "Genga", "douga": "Douga"}
SORTS = {
    "newest": "Newest",
    "longest": "Longest listed",
    "price": "Price, low first",
    "price_desc": "Price, high first",
    "ending": "Ending soonest",
    "match": "Most like your Good",
}
# A cel rated bad is left out of the first two; Everything and Rated bad still show it.
SHOWS = {
    "available": "For sale",
    "gone": "No longer for sale",
    "good": "Rated good",
    "bad": "Rated bad",
    "all": "Everything",
}
CODES = {"Yahoo": "Y", "Mercari": "M", "Mandarake": "S", "Mandarake auction": "A", "eBay": "E"}
# A cel's or a sighting's state: its word and the badge tone, for pages and phone alike.
STATES = {
    "new": {"word": "New", "tone": "ok"},
    "for_sale": {"word": "For sale", "tone": "ok"},
    "gone": {"word": "Gone", "tone": "warn"},
}


# The rest of the words a page shows, for pages and phone alike.
ALL = "All"  # a filter's no-filter choice
NO_PHOTO = "No photo"  # a tile with no picture
NO_PHOTOS = "No photo."  # a cel's page with no photos
GAINAX = "GAINAX"  # on a tile
GAINAX_KIND = "GAINAX limited reproduction"  # after the kind on a cel's page
NO_PRICE = "No price"  # a tile with no price


def details(x) -> str:
    """A sighting's sale terms."""
    return x["info"] or ("auction" if x["auction"] else "fixed price")


def state(available, new: bool = False) -> str:
    return "new" if new else ("for_sale" if available else "gone")


def tile_days(c: dict, new: bool = False) -> str | None:
    """A tile's days on the market; None where the tile shows its New or Gone badge instead.
    ``new`` is the tile's grid flag (new, or new if for sale)."""
    if not c["available"] or new:
        return None
    return " · ".join(p for p in (f"{c['days']}d", c["ends_text"]) if p)


def ends_words(ends: str | None) -> str | None:
    """How long an auction has left, in the largest whole unit; None where there is no end."""
    end = parse_ts(ends)
    if not end:
        return None
    left = int((end - dt.datetime.now(dt.timezone.utc)).total_seconds())
    if left < 60:
        return "ending now"
    for unit, word in ((86400, "d"), (3600, "h"), (60, "min")):
        if left >= unit:
            return f"ends in {left // unit} {word}"
    return None


def parse_ts(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)


def days_between(a: str | None, b: str | None = None) -> int:
    start = parse_ts(a)
    end = parse_ts(b) or dt.datetime.now(dt.timezone.utc)
    return max(0, (end - start).days) if start else 0


def mail_result(stored: str) -> dict[str, Any]:
    """The digest email's last result as its time and its word: mail.py stores
    "<local ISO minute> <result>", the time in the process's own zone."""
    at, _, rest = stored.partition(" ")
    try:
        when = dt.datetime.fromisoformat(at).astimezone()
    except ValueError:
        return {"mail_at": None, "mail_result": stored}
    return {"mail_at": when, "mail_result": rest}


def yen(v) -> str:
    return f"¥{int(v):,}" if v else ""


def gbp(v) -> str:
    return f"£{float(v):,.0f}" if v else ""


FALLBACK_RATE = 199.0  # yen per pound, until any listing has shown both prices


def yen_per_gbp(db: DB) -> float:
    """The rate the sites themselves quote: the median of yen/pound over the latest listings that show
    both (Buyee and Mercari give a pound figure). Used for a price with no pound figure of its own.
    """
    rows = db.all(
        "SELECT yen * 1.0 / gbp r FROM listings WHERE yen > 0 AND gbp > 0"
        " ORDER BY last_seen DESC LIMIT 101"
    )
    rates = sorted(r["r"] for r in rows)
    return rates[len(rates) // 2] if rates else FALLBACK_RATE


def _cards(db: DB, rows: Sequence) -> Iterator[dict]:
    """Read sightings together. Yield in the catalogue's order with its search words ready."""
    for start in range(0, len(rows), 500):
        batch = rows[start : start + 500]
        groups: dict[int, list[dict]] = {row["id"]: [] for row in batch}
        for listing in db.all(
            "SELECT l.* FROM listings l WHERE l.cel_id IN (SELECT value FROM json_each(?))"
            f" AND l.ok = 1 ORDER BY l.cel_id, {BEST_FIRST}",  # nosec B608
            json.dumps(list(groups)),
        ):
            groups[listing["cel_id"]].append(dict(listing))
        for row in batch:
            sightings = groups[row["id"]]
            best = sightings[0] if sightings else {}
            yield dict(
                row,
                listings=sightings,
                best=best,
                sources=sorted({x["source"] for x in sightings if x["active"]}),
                label=FRANCHISES.get(row["franchise"], {}).get("label", row["franchise"]),
                code=f"{CODES.get(best.get('source', ''), '–')}-{row['id']:04d}",
                tile_kind=None if row["kind"] == "cel" else row["kind"],
                gainax_word=GAINAX if row["gainax"] else None,
            )


def cel_view(db: DB, row) -> dict:
    """A single cel, with the same sightings and ordering as the catalogue."""
    return _display(next(_cards(db, [row])))


def _display(c: dict) -> dict:
    """Only format dates, durations and labels for cards that will be shown."""
    live = [x for x in c["listings"] if x["active"]]
    running = [x for x in live if not ended(x["info"], x["ends"])]
    c["days"] = days_between(c["first_seen"], None if c["available"] else c["last_seen"])
    c["title"] = c["title_en"] or c["title_jp"]
    ends = min((x["ends"] for x in running if x["ends"]), default=None)
    c["ends_text"] = "end time passed" if live and not running else ends_words(ends)
    c.update(
        kind_text=c["kind"].capitalize() + (f", {GAINAX_KIND}" if c["gainax"] else ""),
        on_market=" · ".join(
            p for p in (pages.count(c["days"], "day"), c["available"] and c["ends_text"]) if p
        ),
    )
    return c


def cel_words(c: dict) -> str:
    """What a cel is searched by: what its card says but the price, its franchise and kind in full,
    and the note on it. The phone is sent the same words."""
    keys = ("code", "title_en", "title_jp", "label", "tile_kind", "gainax_word", "notes")
    # one no longer for sale names no site on its card, but the site filter still finds it there
    sites = c["sources"] or {x["source"] for x in c["listings"]}
    full = [FRANCHISES.get(c["franchise"], {}).get("name", "")]
    if c["tile_kind"]:
        full.append(KINDS.get(c["kind"], ""))
    return " ".join([*(c[k] or "" for k in keys), *full, *sorted(sites)])


def catalogue_where(f: dict) -> tuple[str, list]:
    """The catalogue's filter as SQL. Values outside the known sets are ignored here; the phone's
    route refuses them before this."""
    where, args = ["c.rejected = 0"], []
    if f["franchise"] in FRANCHISES:
        where.append("c.franchise = ?")
        args.append(f["franchise"])
    if f["kind"] in KINDS:
        where.append("c.kind = ?")
        args.append(f["kind"])
    if f["show"] == "available":
        where.append(f"c.available = 1 AND c.{votes.NOT_BAD}")
    elif f["show"] == "gone":
        where.append(f"c.available = 0 AND c.{votes.NOT_BAD}")
    elif f["show"] in votes.WORDS:
        where.append("c.vote = ?")
        args.append(f["show"])
    if f["source"] in SOURCES:
        where.append(
            "EXISTS (SELECT 1 FROM listings l WHERE l.cel_id = c.id AND l.ok = 1"
            " AND l.source = ?" + (" AND l.active = 1" if f["show"] == "available" else "") + ")"
        )
        args.append(f["source"])
    return " AND ".join(where), args


def catalogue_rows(db: DB, f: dict, limit: int = -1, offset: int = 0) -> list:
    """The cels the catalogue shows for filter ``f``, in its sort; ``limit`` -1 is all."""
    where, args = catalogue_where(f)
    # The price the card shows, so none where it shows none.
    price = (
        "(SELECT l.yen FROM listings l WHERE l.cel_id = c.id AND l.ok = 1"
        f" ORDER BY {BEST_FIRST} LIMIT 1)"
    )
    ends = (
        "(SELECT MIN(l.ends) FROM listings l WHERE l.cel_id = c.id AND l.ok = 1 AND l.active = 1"
        " AND NOT ended(l.info, l.ends))"
    )
    order = {
        "newest": "c.first_seen DESC",
        "longest": "c.first_seen ASC",
        "price": f"{price} IS NULL, {price} ASC",
        "price_desc": f"{price} DESC",
        "ending": f"{ends} IS NULL, {ends} ASC",  # no end (a fixed price, or over) comes last
        # your own Good first, then the model's guess; one it never scored counts as "cannot tell"
        "match": f"(c.vote IS 'good') DESC, (c.vote IS 'bad'), COALESCE({votes.LIKED}, 1) DESC, c.first_seen DESC",
    }.get(f["sort"], "c.first_seen DESC")
    return db.all(
        f"SELECT c.* FROM cels c WHERE {where} ORDER BY {order}, c.id DESC LIMIT ? OFFSET ?",
        *args,
        limit,
        offset,
    )  # nosec B608


def catalogue_cels(db: DB, f: dict, q: str = "") -> list[dict]:
    """The catalogue's cards for filter ``f`` whose words hold every word of ``q``."""
    return catalogue_page(db, f, q)[0]


def catalogue_page(
    db: DB, f: dict, q: str, limit: int = -1, offset: int = 0
) -> tuple[list[dict], int]:
    """A whole web catalogue or a phone page. Count every match, even beyond the page."""
    if not q.strip():
        rows = catalogue_rows(db, f, limit, offset)
        total = len(rows) if limit == -1 else catalogue_count(db, f)
        return [_display(c) for c in _cards(db, rows)], total
    shown: list[dict] = []
    total = 0
    for card in _cards(db, catalogue_rows(db, f)):
        if matches(q, cel_words(card)):
            if total >= offset and (limit == -1 or len(shown) < limit):
                shown.append(_display(card))
            total += 1
    return shown, total


def catalogue_count(db: DB, f: dict) -> int:
    where, args = catalogue_where(f)
    return int(db.one(f"SELECT COUNT(*) n FROM cels c WHERE {where}", *args)["n"])  # nosec B608


def franchise_counts(db: DB) -> dict[str, int]:
    return {
        r["franchise"]: r["n"]
        for r in db.all(
            "SELECT franchise, COUNT(*) n FROM cels WHERE available = 1 AND rejected = 0"
            f" AND {votes.NOT_BAD} GROUP BY franchise"
        )
    }


def today_rows(db: DB) -> tuple[list, list, Any]:
    """Today's cels in the order it draws them, and the digest they follow: those new since it,
    then the ones it carried."""
    new = [r for r in alerts.new_since_digest(db) if r["vote"] != "bad"]
    last = db.one("SELECT * FROM digests ORDER BY id DESC LIMIT 1")
    sent = []
    if last:
        sent = db.all(
            "SELECT * FROM cels WHERE digest_id = ? AND rejected = 0"
            f" AND {votes.NOT_BAD} ORDER BY first_seen DESC",
            last["id"],
        )
    return new, sent, last


def today_view(db: DB) -> dict:
    """What Today shows: cels new since the digest, the last digest and what it carried."""
    new, rows, last = today_rows(db)
    fresh = [_display(c) for c in _cards(db, new)]
    sent = [_display(c) for c in _cards(db, rows)]
    total = db.one(
        f"SELECT COUNT(*) n FROM cels WHERE available = 1 AND rejected = 0 AND {votes.NOT_BAD}"
    )
    return {"fresh": fresh, "sent": sent, "digest": last, "available": total["n"] if total else 0}


def edition_view(db: DB, key: str, timezone: str) -> dict | None:
    """The email's own selection, in order, with current availability and prices."""
    edition = editions.read(
        db,
        key,
        "SELECT c.* FROM json_each(?) e JOIN cels c ON c.id = json_extract(e.value, '$[0]')"
        " AND c.instance = json_extract(e.value, '$[1]') WHERE c.rejected = 0 ORDER BY e.key",
    )
    if edition is None:
        return None
    missing = edition.missing
    notice = ""
    if missing:
        verb = "is" if missing == 1 else "are"
        notice = f"{pages.count(missing, 'cel')} from this email {verb} no longer in the catalogue."
    elif not edition.selection:
        notice = "There were no new cels in this email."
    return {
        "title": f"Digest of {pages.local(edition.created, timezone)}",
        "notice": notice,
        "cels": [_display(c) for c in _cards(db, edition.rows)],
    }


def cel_detail(db: DB, cel_id: int) -> dict | None:
    """One cel with every sighting's price history and the distinct photos; None if unknown."""
    row = db.one("SELECT * FROM cels WHERE id = ?", cel_id)
    if not row:
        return None
    c = cel_view(db, row)
    history = {}
    for x in c["listings"]:
        history[x["id"]] = [
            dict(p)
            for p in db.all(
                "SELECT seen, yen FROM prices WHERE listing_id = ? ORDER BY seen", x["id"]
            )
        ]
    photos = []
    for x in c["listings"]:
        if x["image"] and x["image"] not in photos:
            photos.append(x["image"])
    return {"c": c, "history": history, "photos": photos}


# Each filter the catalogue takes, with its values and their words; "" is "All".
FILTERS: dict[str, dict[str, str]] = {
    "franchise": {k: v.get("label", k) for k, v in FRANCHISES.items()},
    "source": {x: x for x in SOURCES},
    "kind": KINDS,
    "show": SHOWS,
    "sort": SORTS,
}
DEFAULTS = {"franchise": "", "source": "", "kind": "", "show": "available", "sort": "newest"}


CelId = Annotated[int, InPath(ge=1, le=10**12)]  # a number SQLite can hold
