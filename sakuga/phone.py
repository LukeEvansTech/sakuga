"""The phone's JSON under /api/v1."""

from __future__ import annotations

from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fieldkit import api, pages, scheduler
from pydantic import BaseModel

from . import catalog, views, votes
from .config import Settings
from .db import DB
from .images import full


class VoteForm(BaseModel):
    rating: str | None  # "good", "bad", or null for none
    seen: int  # the vote_version the phone last read


def read_filters(request: Request) -> dict[str, str]:
    """The catalogue's filter from the query; an unknown value is a 400, never ignored."""
    f = dict(views.DEFAULTS)
    for key, known in views.FILTERS.items():
        value = request.query_params.get(key)
        if value is None or (value == "" and views.DEFAULTS[key] == ""):
            continue
        if value not in known:
            raise api.Problem(400, f"{key} must be one of: {', '.join(known)}")
        f[key] = value
    return f


def mount(  # pylint: disable=too-many-locals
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
            "text": views.yen(yen_v) or views.gbp(gbp_v) or views.NO_PRICE,
            "gbp_text": in_gbp(yen_v, gbp_v) if yen_v else None,
        }

    def picture(name: str) -> str | None:
        return f"/img/{name}" if name else None

    def picture_full(name: str) -> str | None:
        return picture(full(s.img_dir, name)) if name else None

    def card(c: dict, new: bool = False) -> dict[str, Any]:
        st = views.state(c["available"], new)
        return {
            "id": c["id"],
            "code": c["code"],
            "title": c["title"],
            "title_jp": c["title_jp"] or None,
            "franchise": c["franchise"],
            "franchise_label": c["label"],
            "kind": c["kind"],
            "kind_label": views.KINDS.get(c["kind"], c["kind"]),
            "gainax": bool(c["gainax"]),
            "available": bool(c["available"]),
            "state": st,
            "state_word": views.STATES[st]["word"],
            "tone": views.STATES[st]["tone"],
            "days": c["days"],
            "days_label": views.tile_days(c, new),
            "tile_kind": c["tile_kind"],
            "gainax_word": c["gainax_word"],
            "sources": c["sources"],
            "search_words": views.cel_words(c),
            "first_seen_at": api.iso(c["first_seen"]),
            "last_seen_at": api.iso(c["last_seen"]),
            "picture": picture(c["image"]),
            "picture_full": picture_full(c["image"]),
            "no_picture_text": None if c["image"] else views.NO_PHOTO,
            "price": price(c["best"].get("yen"), c["best"].get("gbp")),
            "vote": c["vote"],  # "good", "bad" or null
            "vote_version": c["vote_rev"],  # sent back as `seen` with a new verdict
        }

    def seen_words(x) -> str:
        """A sighting's details and when it was seen and gone, as the cel page's table says them."""
        parts = [views.details(x), f"seen {pages.local(x['first_seen'], s.common.timezone)}"]
        if not x["active"]:
            parts.append(f"gone {pages.local(x['last_seen'], s.common.timezone)}")
        return " · ".join(p for p in parts if p)

    @app.get("/api/v1/today")
    def today() -> dict[str, Any]:
        v = views.today_view(db)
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
        found = views.edition_view(db, key, s.common.timezone)
        if found is None:
            raise api.Problem(404, "No such digest.")
        return {**found, "cels": [card(c) for c in found["cels"]]}

    @app.get("/api/v1/filters")
    def filters() -> dict[str, Any]:
        counts = views.franchise_counts(db)
        out: dict[str, Any] = {
            key: [{"value": k, "label": v} for k, v in known.items()]
            for key, known in views.FILTERS.items()
        }
        for x in out["franchise"]:
            x["for_sale"] = counts.get(x["value"], 0)
        out["defaults"] = views.DEFAULTS
        out["all_labels"] = {k: views.ALL for k, v in views.DEFAULTS.items() if v == ""}
        return out

    @app.get("/api/v1/cels")
    def cels(request: Request, q: str = "") -> dict[str, Any]:
        f = read_filters(request)
        page = api.page_number(request)
        start = (page - 1) * api.PER_PAGE
        if q.strip():
            found = views.catalogue_cels(db, f, q)
            shown, total = found[start : start + api.PER_PAGE], len(found)
        else:
            shown = [
                views.cel_view(db, r) for r in views.catalogue_rows(db, f, api.PER_PAGE, start)
            ]
            total = views.catalogue_count(db, f)
        items = [card(c) for c in shown]
        # the count as the page's heading says it, so the phone words no number
        return api.paged(items, page, total) | {"summary": pages.count(total, "cel", sep=True)}

    @app.get("/api/v1/cels/{cel_id}")
    def cel(cel_id: str) -> dict[str, Any]:
        if not cel_id.isascii() or not cel_id.isdigit() or len(cel_id) > 12:
            raise api.Problem(404, "No such cel.")
        d = views.cel_detail(db, int(cel_id))
        if not d:
            raise api.Problem(404, "No such cel.")
        c = d["c"]
        out = card(c)
        out["notes"] = c["notes"] or None
        out["photos"] = [picture(p) for p in d["photos"]]
        out["photos_full"] = [picture_full(p) for p in d["photos"]]
        out["no_photos_text"] = None if d["photos"] else views.NO_PHOTOS
        out["kind_text"] = c["kind_text"]
        out["on_market_label"] = c["on_market"]
        out["sightings"] = [
            {
                "id": x["id"],
                "source": x["source"],
                "site": catalog.site(x["source"]),
                "url": x["url"],
                "active": bool(x["active"]),
                "state": views.state(x["active"]),
                "state_word": views.STATES[views.state(x["active"])]["word"],
                "tone": views.STATES[views.state(x["active"])]["tone"],
                "details": views.details(x),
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
    def save_vote(cel_id: views.CelId, form: VoteForm) -> dict[str, Any]:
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
