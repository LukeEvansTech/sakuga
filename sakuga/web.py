"""Web UI and the phone's JSON under /api/v1. An email opens its own digest, an instant alert opens
/cel/<id>. No login here: the gateway in front signs people in."""

from __future__ import annotations

import datetime as dt
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Callable
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, HTTPException
from fastapi import Path as InPath
from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.templating import Jinja2Templates
from fieldkit import api, design, editions, guard
from fieldkit import images as fkimages
from fieldkit import mail as fkmail
from fieldkit import metrics, pages, runs, scheduler
from fieldkit.find import matches
from pydantic import BaseModel

from . import mail, sweep, votes
from .catalog import BEST_FIRST, ended, site
from .config import Settings
from .db import DB
from .filters import FRANCHISES
from .images import full

HERE = Path(__file__).resolve().parent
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
TABS = [
    ("today", "Today", "/today"),
    ("catalogue", "Catalogue", "/catalogue"),
    ("runs", "Runs", "/runs"),
    ("notifications", "Notifications", "/notifications"),
]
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


def cel_view(db: DB, row) -> dict:
    """A cel with what its card needs: best current listing, every source, days on the market."""
    listings = [
        dict(r)
        for r in db.all(
            f"SELECT * FROM listings l WHERE cel_id = ? AND ok = 1 ORDER BY {BEST_FIRST}",  # nosec B608
            row["id"],
        )
    ]
    live = [x for x in listings if x["active"]]
    running = [x for x in live if not ended(x["info"], x["ends"])]
    best = listings[0] if listings else {}
    c = dict(row)
    c.update(
        listings=listings,
        best=best,
        sources=sorted({x["source"] for x in live}),
        days=days_between(row["first_seen"], None if row["available"] else row["last_seen"]),
        label=FRANCHISES.get(row["franchise"], {}).get("label", row["franchise"]),
        title=row["title_en"] or row["title_jp"],
        code=f"{CODES.get(best.get('source', ''), '–')}-{row['id']:04d}",
    )
    ends = min((x["ends"] for x in running if x["ends"]), default=None)
    c["ends_text"] = "end time passed" if live and not running else ends_words(ends)
    c.update(
        tile_kind=None if row["kind"] == "cel" else row["kind"],  # a plain cel says nothing
        gainax_word=GAINAX if row["gainax"] else None,
        kind_text=row["kind"].capitalize() + (f", {GAINAX_KIND}" if row["gainax"] else ""),
        on_market=" · ".join(
            p for p in (pages.count(c["days"], "day"), row["available"] and c["ends_text"]) if p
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
    cels = (cel_view(db, r) for r in catalogue_rows(db, f))
    return [c for c in cels if matches(q, cel_words(c))]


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


def today_view(db: DB) -> dict:
    """What Today shows: cels new since the digest, the last digest and what it carried."""
    fresh = [cel_view(db, r) for r in sweep.new_since_digest(db) if r["vote"] != "bad"]
    last = db.one("SELECT * FROM digests ORDER BY id DESC LIMIT 1")
    sent = []
    if last:
        sent = [
            cel_view(db, r)
            for r in db.all(
                "SELECT * FROM cels WHERE digest_id = ? AND rejected = 0"
                f" AND {votes.NOT_BAD} ORDER BY first_seen DESC",
                last["id"],
            )
        ]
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
        "cels": [cel_view(db, row) for row in edition.rows],
    }


def mail_vote(db: DB):
    """``act`` and ``undo`` for ``pages.mail_action``: a Good or Bad pressed in the email, set
    through the write the page and the phone use. Undo puts back what the press replaced, and
    only while the verdict is still as the press left it."""

    def settle(fields: dict[str, str], back: bool) -> tuple:
        asked, rating = fields.get("cel", ""), fields.get("rating", "")
        if not asked.isdecimal() or len(asked) > 12 or rating not in votes.WORDS:
            raise HTTPException(400)
        row = db.one("SELECT title_en, title_jp FROM cels WHERE id = ?", int(asked))
        name, there = (row["title_en"] or row["title_jp"]) if row else "", f"/cel/{asked}"
        try:
            if not back:
                done = votes.put(db, int(asked), rating)
            else:
                left = fields.get("version", fields.get("left", ""))  # left: a page from 0.21
                done = votes.put(
                    db, int(asked), fields.get("was", ""), int(left) if left.isdecimal() else -1
                )
        except (votes.Stale, ValueError):
            return "Left as it is", f"{name} has changed since, so nothing was changed.", there
        if done is None:
            raise HTTPException(404)
        if not back:
            word = votes.WORDS[rating].lower()
            return (
                f"Rated {word}",
                f"{name} is rated {word}.",
                there,
                {"was": done[0], "version": str(done[1])},
            )
        if fields.get("was"):
            return "Rating put back", f"{name} is rated {fields['was']} again.", there
        return "Rating removed", f"{name} is unrated again.", there

    return (lambda fields: settle(fields, False)), (lambda fields: settle(fields, True))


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


def stays_on_list(path: str, filters: dict, rating: str) -> bool:
    """Can the page update just the buttons? On a rating filter even a repeat clears the vote."""
    if path == "/today":
        return rating == "good"
    if path != "/catalogue":
        return False
    show = filters.get("show", DEFAULTS["show"])
    return show == "all" or (show in ("available", "gone") and rating == "good")


def rating_notices(db: DB, conflict: int, shown: list[dict]) -> list[tuple[str, str]]:
    """Prefer the rating displayed on the page. A newer Bad vote may have hidden the cel."""
    if not 0 < conflict <= 10**12:
        return []
    current = next((c for c in shown if c["id"] == conflict), None) or db.one(
        "SELECT title_en, title_jp, vote FROM cels WHERE id = ? AND rejected = 0", conflict
    )
    if not current:
        return [("bad", "Your change was not saved. This cel is no longer available.")]
    name = current["title_en"] or current["title_jp"] or f"Cel {conflict}"
    choice = (current["vote"] or "no rating").capitalize()
    return [
        (
            "bad",
            f"Your change was not saved. {name} now shows {choice}. Review the current rating before trying again.",
        )
    ]


def create_app(s: Settings, db: DB | None = None, start_scheduler: bool = False) -> FastAPI:
    db = db or DB(s.common.db_path)
    app = FastAPI(
        title="sakuga",
        docs_url=None,
        redoc_url=None,
        # No login here, so no CSRF cookie: a write another site made the browser send is refused.
        dependencies=[Depends(guard.same_origin)],
    )
    hosts = guard.allowed_hosts(s.allowed_hosts, s.common.public_url)
    guard.warn_if_open(hosts, setting="SAKUGA_ALLOWED_HOSTS")
    app.add_middleware(guard.HostGuard, hosts=hosts)
    design.mount(app)
    tpl = Jinja2Templates(directory=HERE / "templates")
    rate: dict[str, float | None] = {"v": FALLBACK_RATE, "at": None}  # None: read on first use

    def in_gbp(yen_v, gbp_v=None) -> str:
        """A price in pounds: the site's own figure, else the yen at the sites' current rate."""
        if gbp_v:
            return gbp(gbp_v)
        if not yen_v:
            return ""
        at = rate["at"]
        if at is None or time.monotonic() - at > 600:
            rate.update(v=yen_per_gbp(db), at=time.monotonic())
        return gbp(yen_v / (rate["v"] or FALLBACK_RATE))

    tpl.env.filters.update(yen=yen, gbp=gbp, in_gbp=in_gbp, cel_words=cel_words)
    pages.register(tpl.env, "sakuga", TABS, home="/today", tz=s.common.timezone)
    # the first phone app that opens the link; until one calls, the page opens
    fkmail.open_page(app, tpl, db=db, since="0.5.0")  # the email's "Open in Sakuga"
    tpl.env.globals.update(
        states=STATES,
        tile_days=tile_days,
        all_label=ALL,
        no_photo=NO_PHOTO,
        no_photos=NO_PHOTOS,
        no_price=NO_PRICE,
        site=site,
        details=details,
        full=lambda name: full(s.img_dir, name),
        state=state,
        version=s.common.version,
        franchises=FRANCHISES,
        defaults=DEFAULTS,
        schedule=pages.schedule_words(s.schedule),
        digest_schedule=pages.schedule_words(s.digest_schedule),
        tz=s.common.timezone,
        sign_out_url=s.common.sign_out_url,
    )
    pages.errors(app, tpl, version=s.common.version)

    def page(request: Request, name: str, nav: str, **ctx) -> HTMLResponse:
        last = db.one("SELECT * FROM runs WHERE status != 'running' ORDER BY id DESC LIMIT 1")
        running = runs.busy(db)
        return tpl.TemplateResponse(
            request, name, {"nav": nav, "last_run": last, "running": running, **ctx}
        )

    def next_time(expr: str):
        return scheduler.next_time(expr, s.common.timezone) if start_scheduler else None

    def start(trigger: str) -> bool | str:
        return sweep.start(db, s, trigger)

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/today", status_code=302)

    @app.get("/today", response_class=HTMLResponse)
    def today(request: Request, conflict: int = 0):
        view = today_view(db)
        notices = rating_notices(db, conflict, view["fresh"] + view["sent"])
        return page(request, "today.html", "today", notices=notices, **view)

    @app.get("/catalogue", response_class=HTMLResponse)
    def catalogue(
        request: Request,
        franchise: str = "",
        source: str = "",
        kind: str = "",
        sort: str = "newest",
        show: str = "available",
        q: str = "",
        conflict: int = 0,
    ):
        f = {"franchise": franchise, "source": source, "kind": kind, "sort": sort, "show": show}
        cels = catalogue_cels(db, f, q)
        return page(
            request,
            "catalogue.html",
            "catalogue",
            cels=cels,
            notices=rating_notices(db, conflict, cels),
            counts=franchise_counts(db),
            f=f,
            q=q.strip(),
            sources=SOURCES,
            kinds=KINDS,
            sorts=SORTS,
            shows=SHOWS,
        )

    @app.get("/cel/{cel_id}", response_class=HTMLResponse)
    def cel(request: Request, cel_id: int, conflict: int = 0):
        d = cel_detail(db, cel_id)
        if not d:
            raise pages.not_found("Cel not found", "Open the Catalogue", "/catalogue")
        notices = rating_notices(db, cel_id, [d["c"]]) if conflict == cel_id else []
        return page(request, "cel.html", "catalogue", notices=notices, **d)

    @app.post("/cel/{cel_id}/vote")
    async def vote(request: Request, cel_id: CelId):
        form = dict(parse_qsl((await request.body())[:4096].decode("utf-8", "replace")))
        rating = form.get("rating", "")
        if rating not in votes.WORDS:
            raise HTTPException(400, "rating must be good or bad")
        # the version the page was drawn with: a press from a page gone stale changes nothing
        seen = int(form["seen"]) if form.get("seen", "").isdecimal() else -1
        path, _, query = form.get("return", "").partition("?")
        listed = path in ("/today", "/catalogue")
        if not listed:
            path = f"/cel/{cel_id}"
        filters = {}
        if path == "/catalogue":
            filters = {k: v for k, v in parse_qsl(query) if k in (*DEFAULTS, "q")}
        elif path == "/today":
            # its search never leaves the page, so only the address the press came from has the words
            came = request.headers.get("referer", "").partition("?")[2]
            filters = {k: v for k, v in parse_qsl(came) if k == "q"}
        live = request.headers.get("accept") == "application/json"
        if live and not stays_on_list(path, filters, rating):
            # FieldKit resubmits as a normal form to redraw the page. Decline before writing.
            return Response(status_code=406)
        try:
            result = await run_in_threadpool(votes.put, db, cel_id, rating, seen)
            if result and result[0] == rating:  # pressed again, the button lets go
                rating = ""
                result = await run_in_threadpool(votes.put, db, cel_id, rating, result[1])
        except votes.Stale:
            if live:
                return Response(status_code=409)
            return RedirectResponse(pages.href(path, filters, conflict=cel_id), status_code=303)
        if not result:
            raise pages.not_found("Cel not found", "Open the Catalogue", "/catalogue")
        if live:
            # FieldKit keeps the version as text, including clock values beyond JS precision.
            said = f"Rated {votes.WORDS[rating]}." if rating else "Rating removed."
            return JSONResponse({"rating": rating, "version": str(result[1]), "said": said})
        target = pages.href(path, filters) + (f"#c{cel_id}" if listed else "")
        return RedirectResponse(target, status_code=303)

    act, undo = mail_vote(db)
    pages.mail_action(app, tpl, db=db, path=mail.VOTE, act=act, undo=undo)

    def runs_context(_request: Request) -> dict:
        """The Runs page's own panels: digests and LLM spend, after the table."""
        return {
            "nav": "runs",
            "digests": db.all("SELECT * FROM digests ORDER BY id DESC LIMIT 14"),
            "spend": db.one(
                "SELECT COALESCE(SUM(llm_cost),0) c, COALESCE(SUM(llm_calls),0) n FROM runs"
                " WHERE started >= datetime('now','-30 days')"
            ),
            "mail_on": s.common.mail_on,
            **mail_result(db.get(mail.LAST_RESULT, "")),
            "mail_sent": bool(db.get(mail.LAST_HTML, "")),
            "next_digest": next_time(s.digest_schedule),
        }

    pages.runs_page(
        app,
        tpl,
        db=db,
        columns=[("Kept", "kept"), ("New", "new_cels"), ("LLM", "llm_calls")],
        schedule=s.schedule,
        tz=s.common.timezone,
        template="runs.html",
        context=runs_context,
        source_seconds=True,
    )
    pages.run_now(app, start=start)
    pages.notifications_page(app, tpl, db=db, context=lambda _r: {"nav": "notifications"})

    @app.get("/log", include_in_schema=False)
    def old_log(request: Request):
        query = request.url.query
        return RedirectResponse("/runs" + (f"?{query}" if query else ""), status_code=301)

    @app.get("/digest/last", response_class=HTMLResponse)
    def digest_last():
        html = db.get(mail.LAST_HTML, "")
        if not html:
            raise pages.not_found("No digest email sent yet", "Open Runs", "/runs")
        return HTMLResponse(html)

    @app.get("/digest/{key}", response_class=HTMLResponse)
    def edition(request: Request, key: str):
        found = edition_view(db, key, s.common.timezone)
        if found is None:
            raise pages.not_found("No such digest", "Open Today", "/today")
        return page(request, "digest.html", "today", **found)

    # a name is the hash of the photo's original bytes, the larger copy's too: never new content
    fkimages.mount(app, s.img_dir)

    def gauges() -> dict:
        last = db.one("SELECT status FROM runs WHERE status != 'running' ORDER BY id DESC LIMIT 1")
        cels = db.one(
            "SELECT COUNT(*) n, COALESCE(SUM(available),0) a FROM cels WHERE rejected = 0"
        )
        return {
            "last_run_failed": 1 if last and last["status"] == "failed" else 0,
            "cels": cels["n"] if cels else 0,
            "cels_available": cels["a"] if cels else 0,
        }

    mount_phone(app, s, db, in_gbp, start_scheduler, start)

    # A sweep counts only when it read something; a run that searched nothing is not a success.
    metrics.mount(
        app,
        "sakuga",
        s.common.version,
        lambda: runs.last_success(db),
        gauges,
        what="Finish time of the last sweep that read listings.",
        db=db,
        schedule=s.schedule,
        tz=s.common.timezone,
    )

    if start_scheduler:
        scheduler.start(s.schedule, s.common.timezone, lambda: sweep.run(db, s), "sweep")
        scheduler.start(s.digest_schedule, s.common.timezone, lambda: sweep.digest(db, s), "digest")
        if scheduler.missed(s.schedule, s.common.timezone, runs.last_started(db)):
            # A fresh volume, or a restart that cost the last scheduled sweep: run it now.
            threading.Thread(target=sweep.run, args=(db, s, "start"), daemon=True).start()
    return app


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


class VoteForm(BaseModel):
    rating: str | None  # "good", "bad", or null for none
    seen: int  # the vote_version the phone last read


def read_filters(request: Request) -> dict[str, str]:
    """The catalogue's filter from the query; an unknown value is a 400, never ignored."""
    f = dict(DEFAULTS)
    for key, known in FILTERS.items():
        value = request.query_params.get(key)
        if value is None or (value == "" and DEFAULTS[key] == ""):
            continue
        if value not in known:
            raise api.Problem(400, f"{key} must be one of: {', '.join(known)}")
        f[key] = value
    return f


def mount_phone(  # pylint: disable=too-many-locals
    app: FastAPI,
    s: Settings,
    db: DB,
    in_gbp: Callable[..., str],
    scheduled: bool,
    start: Callable[[str], bool | str],
) -> None:
    """The JSON a phone app reads, under /api/v1: the same queries and words as the pages. No
    sign-in here; the gateway checks the phone's token before a request arrives."""

    def price(yen_v, gbp_v) -> dict[str, Any]:
        return {
            "yen": yen_v or None,
            "gbp": gbp_v or None,
            "text": yen(yen_v) or gbp(gbp_v) or NO_PRICE,
            "gbp_text": in_gbp(yen_v, gbp_v) if yen_v else None,
        }

    def picture(name: str) -> str | None:
        return f"/img/{name}" if name else None

    def picture_full(name: str) -> str | None:
        return picture(full(s.img_dir, name)) if name else None

    def card(c: dict, new: bool = False) -> dict[str, Any]:
        st = state(c["available"], new)
        return {
            "id": c["id"],
            "code": c["code"],
            "title": c["title"],
            "title_jp": c["title_jp"] or None,
            "franchise": c["franchise"],
            "franchise_label": c["label"],
            "kind": c["kind"],
            "kind_label": KINDS.get(c["kind"], c["kind"]),
            "gainax": bool(c["gainax"]),
            "available": bool(c["available"]),
            "state": st,
            "state_word": STATES[st]["word"],
            "tone": STATES[st]["tone"],
            "days": c["days"],
            "days_label": tile_days(c, new),
            "tile_kind": c["tile_kind"],
            "gainax_word": c["gainax_word"],
            "sources": c["sources"],
            "search_words": cel_words(c),
            "first_seen_at": api.iso(c["first_seen"]),
            "last_seen_at": api.iso(c["last_seen"]),
            "picture": picture(c["image"]),
            "picture_full": picture_full(c["image"]),
            "no_picture_text": None if c["image"] else NO_PHOTO,
            "price": price(c["best"].get("yen"), c["best"].get("gbp")),
            "vote": c["vote"],  # "good", "bad" or null
            "vote_version": c["vote_rev"],  # sent back as `seen` with a new verdict
        }

    def seen_words(x) -> str:
        """A sighting's details and when it was seen and gone, as the cel page's table says them."""
        parts = [details(x), f"seen {pages.local(x['first_seen'], s.common.timezone)}"]
        if not x["active"]:
            parts.append(f"gone {pages.local(x['last_seen'], s.common.timezone)}")
        return " · ".join(p for p in parts if p)

    @app.get("/api/v1/today")
    def today() -> dict[str, Any]:
        v = today_view(db)
        d = v["digest"]
        return {
            "fresh": [card(c, new=True) for c in v["fresh"]],
            "digest": (
                {
                    "created_at": api.iso(d["created"]),
                    "cels": d["cels"],
                    "result": d["result"],
                    "title": f"In the digest of {pages.local(d['created'], s.common.timezone)}",
                }
                if d
                else None
            ),
            "sent": [card(c, new=bool(c["available"])) for c in v["sent"]],
            "available": v["available"],
        }

    @app.get("/api/v1/digest/{key}")
    def edition(key: str) -> dict[str, Any]:
        found = edition_view(db, key, s.common.timezone)
        if found is None:
            raise api.Problem(404, "No such digest.")
        return {**found, "cels": [card(c) for c in found["cels"]]}

    @app.get("/api/v1/filters")
    def filters() -> dict[str, Any]:
        counts = franchise_counts(db)
        out: dict[str, Any] = {
            key: [{"value": k, "label": v} for k, v in known.items()]
            for key, known in FILTERS.items()
        }
        for x in out["franchise"]:
            x["for_sale"] = counts.get(x["value"], 0)
        out["defaults"] = DEFAULTS
        out["all_labels"] = {k: ALL for k, v in DEFAULTS.items() if v == ""}
        return out

    @app.get("/api/v1/cels")
    def cels(request: Request, q: str = "") -> dict[str, Any]:
        f = read_filters(request)
        page = api.page_number(request)
        start = (page - 1) * api.PER_PAGE
        if q.strip():
            found = catalogue_cels(db, f, q)
            shown, total = found[start : start + api.PER_PAGE], len(found)
        else:
            shown = [cel_view(db, r) for r in catalogue_rows(db, f, api.PER_PAGE, start)]
            total = catalogue_count(db, f)
        items = [card(c) for c in shown]
        # the count as the page's heading says it, so the phone words no number
        return api.paged(items, page, total) | {"summary": pages.count(total, "cel", sep=True)}

    @app.get("/api/v1/cels/{cel_id}")
    def cel(cel_id: str) -> dict[str, Any]:
        if not cel_id.isascii() or not cel_id.isdigit() or len(cel_id) > 12:
            raise api.Problem(404, "No such cel.")
        d = cel_detail(db, int(cel_id))
        if not d:
            raise api.Problem(404, "No such cel.")
        c = d["c"]
        out = card(c)
        out["notes"] = c["notes"] or None
        out["photos"] = [picture(p) for p in d["photos"]]
        out["photos_full"] = [picture_full(p) for p in d["photos"]]
        out["no_photos_text"] = None if d["photos"] else NO_PHOTOS
        out["kind_text"] = c["kind_text"]
        out["on_market_label"] = c["on_market"]
        out["sightings"] = [
            {
                "id": x["id"],
                "source": x["source"],
                "site": site(x["source"]),
                "url": x["url"],
                "active": bool(x["active"]),
                "state": state(x["active"]),
                "state_word": STATES[state(x["active"])]["word"],
                "tone": STATES[state(x["active"])]["tone"],
                "details": details(x),
                "subtitle": seen_words(x),
                "first_seen_at": api.iso(x["first_seen"]),
                "last_seen_at": api.iso(x["last_seen"]),
                "price": price(x["yen"], x["gbp"]),
                "history": [
                    {"seen_at": api.iso(p["seen"]), "price": price(p["yen"], None)}
                    for p in d["history"].get(x["id"], [])
                ],
            }
            for x in c["listings"]
        ]
        return out

    @app.put("/api/v1/cels/{cel_id}/vote")
    def save_vote(cel_id: CelId, form: VoteForm) -> dict[str, Any]:
        try:
            done = votes.put(db, cel_id, form.rating or "", form.seen)
        except votes.Stale as e:
            api.check_seen(form.seen, e.current)
            raise
        except ValueError as e:
            raise api.Problem(422, str(e)) from e
        if done is None:
            raise api.Problem(404, "No such cel.")
        return {"vote": form.rating or None, "vote_version": done[1]}

    @app.post("/api/v1/sweep", status_code=202)
    def sweep_now() -> Any:
        if start("manual") is not True:
            return api.problem(422, "A sweep is already running.")
        return JSONResponse({"started": True}, status_code=202)

    api.mount(
        app,
        name="sakuga",
        version=s.common.version,
        db=db,
        next_run=(
            (lambda: scheduler.next_time(s.schedule, s.common.timezone)) if scheduled else None
        ),
        common=s.common,  # a crash the phone app reports is told
    )
