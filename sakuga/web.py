"""Web UI and the phone's JSON under /api/v1. An email opens its own digest, an instant alert opens
/cel/<id>. No login here: the gateway in front signs people in."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.templating import Jinja2Templates
from fieldkit import design, guard
from fieldkit import images as fkimages
from fieldkit import mail as fkmail
from fieldkit import metrics, pages, people
from fieldkit import reports as fkreports
from fieldkit import runs, scheduler, uploads
from fieldkit import views as opening

from . import alerts, catalog, mail, phone, reports, sweep, views, votes
from .config import Settings
from .db import DB
from .filters import FRANCHISES
from .images import full
from .ledger import WATCH

HERE = Path(__file__).resolve().parent
TABS = [
    ("today", "Today", "/today"),
    ("catalogue", "Catalogue", "/catalogue"),
    ("reports", "Reports", "/reports"),
    ("runs", "Runs", "/runs"),
    ("notifications", "Notifications", "/notifications"),
    ("settings", "Settings", "/settings"),
]
# Today opens in the viewer until Settings says otherwise; the Catalogue keeps its one grid.
BROWSE = [("today", "Today", "viewer", opening.BROWSE)]
HOMES = [("/today", "Today"), ("/catalogue", "Catalogue")]  # the pages / may open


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


def stays_on_list(path: str, filters: dict, rating: str) -> bool:
    """Can the page update just the buttons? On a rating filter even a repeat clears the vote."""
    if path == "/today":
        return rating == "good"
    if path != "/catalogue":
        return False
    show = filters.get("show", views.DEFAULTS["show"])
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


def viewer_place(db: DB, cel_id: int, at: int) -> str:
    """Where Today's viewer opens again after a vote: on the cel itself while Today shows it (a
    sweep may have put others ahead of it since the page was drawn), else where it was."""
    new, sent, _ = views.today_rows(db)
    ids = [row["id"] for row in (*new, *sent)]
    return f"#at{ids.index(cel_id) if cel_id in ids else at}"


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
    # at None: read on first use
    rate: dict[str, float | None] = {"v": views.FALLBACK_RATE, "at": None}

    def in_gbp(yen_v, gbp_v=None) -> str:
        """A price in pounds: the site's own figure, else the yen at the sites' current rate."""
        if gbp_v:
            return views.gbp(gbp_v)
        if not yen_v:
            return ""
        at = rate["at"]
        if at is None or time.monotonic() - at > 600:
            rate.update(v=views.yen_per_gbp(db), at=time.monotonic())
        return views.gbp(yen_v / (rate["v"] or views.FALLBACK_RATE))

    tpl.env.filters.update(yen=views.yen, gbp=views.gbp, in_gbp=in_gbp, cel_words=views.cel_words)
    pages.register(tpl.env, "sakuga", TABS, tz=s.common.timezone)
    # the first phone app that opens the link; until one calls, the page opens
    fkmail.open_page(app, tpl, db=db, since="0.5.0")  # the email's "Open in Sakuga"
    tpl.env.globals.update(
        states=views.STATES,
        tile_days=views.tile_days,
        all_label=views.ALL,
        no_photo=views.NO_PHOTO,
        no_photos=views.NO_PHOTOS,
        no_price=views.NO_PRICE,
        site=catalog.site,
        details=views.details,
        full=lambda name: full(s.img_dir, name),
        state=views.state,
        version=s.common.version,
        franchises=FRANCHISES,
        defaults=views.DEFAULTS,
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
        return RedirectResponse(opening.home(db, HOMES), status_code=302)

    @app.get("/today", response_class=HTMLResponse)
    def today(request: Request, conflict: int = 0):
        view = views.today_view(db)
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
        cels = views.catalogue_cels(db, f, q)
        return page(
            request,
            "catalogue.html",
            "catalogue",
            cels=cels,
            notices=rating_notices(db, conflict, cels),
            counts=views.franchise_counts(db),
            f=f,
            q=q.strip(),
            sources=views.SOURCES,
            kinds=views.KINDS,
            sorts=views.SORTS,
            shows=views.SHOWS,
        )

    @app.get("/cel/{cel_id}", response_class=HTMLResponse)
    def cel(request: Request, cel_id: int, conflict: int = 0):
        d = views.cel_detail(db, cel_id)
        if not d:
            raise pages.not_found("Cel not found", "Open the Catalogue", "/catalogue")
        notices = rating_notices(db, cel_id, [d["c"]]) if conflict == cel_id else []
        return page(request, "cel.html", "catalogue", notices=notices, **d)

    @app.post("/cel/{cel_id}/vote")
    async def vote(request: Request, cel_id: views.CelId):
        body = await uploads.read(request, uploads.SMALL)  # refused before the rest is read
        form = dict(parse_qsl(body.decode("utf-8", "replace")))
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
            filters = {k: v for k, v in parse_qsl(query) if k in (*views.DEFAULTS, "q")}
        elif path == "/today":
            # its search never leaves the page, so only the address the press came from has the words
            came = request.headers.get("referer", "").partition("?")[2]
            filters = {k: v for k, v in parse_qsl(came) if k == "q"}
            # a card comes back in the view it was drawn in
            drawn = dict(parse_qsl(query)).get("view")
            if drawn in dict(opening.BROWSE):
                filters["view"] = drawn
        # the viewer sends the cel's place, and opens there again
        at = form.get("at", "")
        placed = path == "/today" and at.isdecimal() and len(at) < 7
        if placed:
            filters["view"] = "viewer"

        async def place() -> str:
            """Read after the vote: a Bad has taken the cel off Today."""
            return await run_in_threadpool(viewer_place, db, cel_id, int(at)) if placed else ""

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
            # the viewer opens on the cel the notice is about, not on its first
            target = pages.href(path, filters, conflict=cel_id) + await place()
            return RedirectResponse(target, status_code=303)
        if not result:
            raise pages.not_found("Cel not found", "Open the Catalogue", "/catalogue")
        if live:
            # FieldKit keeps the version as text, including clock values beyond JS precision.
            said = f"Rated {votes.WORDS[rating]}." if rating else "Rating removed."
            return JSONResponse({"rating": rating, "version": str(result[1]), "said": said})
        mark = await place() or (f"#c{cel_id}" if listed else "")
        return RedirectResponse(pages.href(path, filters) + mark, status_code=303)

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
            "mail_on": people.ready(s.common),
            "opted_in": people.addressed(db, s.common).mail_on,
            **views.mail_result(db.get(mail.LAST_RESULT, "")),
            "mail_sent": bool(db.get(mail.LAST_HTML, "")),
            "next_digest": next_time(s.digest_schedule),
        }

    fkreports.mount(
        app,
        tpl,
        build=lambda con: reports.build(con, s.common.timezone),
        db=db,  # one read transaction for the page, so every section counts the same catalogue
        context=lambda _r: {"nav": "reports"},
    )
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
        sources=WATCH,
    )
    pages.run_now(app, start=start)
    pages.notifications_page(app, tpl, db=db, context=lambda _r: {"nav": "notifications"})
    # everybody gets the mail until they turn it off; the page itself is the one below
    people.mount(app, db=db, common=s.common, default=True)
    opening.mount(
        app, tpl, db=db, pages=BROWSE, homes=HOMES, context=lambda _r: {"nav": "settings"}
    )

    @app.get("/log", include_in_schema=False)
    def old_log(request: Request):
        query = request.url.query
        return RedirectResponse("/runs" + (f"?{query}" if query else ""), status_code=301)

    @app.get("/digest/last", response_class=HTMLResponse)
    def digest_last():
        html = db.get(mail.LAST_HTML, "")
        if not html:
            raise pages.not_found("No digest web copy available yet", "Open Runs", "/runs")
        return HTMLResponse(html)

    @app.get("/digest/{key}", response_class=HTMLResponse)
    def edition(request: Request, key: str):
        found = views.edition_view(db, key, s.common.timezone)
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

    phone.mount(app, s, db, in_gbp, start_scheduler, start)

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
        sources=WATCH,
    )

    if start_scheduler:
        # Waits for a sweep someone started by hand, instead of losing the scheduled one.
        # Giving up is a failed sweep like any other: one alert, then none until a sweep works.
        scheduler.start(
            s.schedule,
            s.common.timezone,
            lambda: runs.scheduled(
                db, s.common, s.schedule, lambda t: sweep.run(db, s, t) is not False
            ),
            "sweep",
        )
        scheduler.start(
            s.digest_schedule, s.common.timezone, lambda: alerts.digest(db, s), "digest"
        )
        if scheduler.missed(s.schedule, s.common.timezone, runs.last_started(db)):
            # A fresh volume, or a restart that cost the last scheduled sweep: run it now.
            threading.Thread(target=sweep.run, args=(db, s, "start"), daemon=True).start()
    return app
