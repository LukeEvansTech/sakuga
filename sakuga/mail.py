"""The daily email: every cel first seen since the last email, with its photo, and sweep health.

It goes out with the digest each morning, even when nothing is new, so a quiet day reads as quiet
rather than broken. Photos are embedded as inline attachments (Outlook blocks remote images) from
the catalogue's own copies, full width with the words underneath. Each cel it carries is marked (cels.mailed), so a
cel is emailed once, and one the email missed while the relay was down goes in the next one.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections import Counter
from pathlib import Path

from fieldkit import design
from fieldkit import mail as fkmail
from fieldkit import notify
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, select_autoescape

from . import images, votes
from .catalog import site
from .config import Settings
from .db import DB
from .filters import FRANCHISES

log = logging.getLogger(__name__)

LAST_RUN = "mail_last_run"  # kv: the newest finished run the last sent email covered
LAST_HTML = "mail_last_html"  # kv: the last sent email, with web photo links
LAST_RESULT = "mail_last_result"
MAX_PHOTOS = 60  # photos per email; later cels are listed without one
PHOTO = 1116  # px, longest side: twice the 558 the email draws, for a phone's screen
PHOTO_BYTES = 15_000_000  # all the photos: a relay stops at 25 MB, and encoding adds a third
VOTE = "/mail/vote"  # a Good or Bad in an email sent before 2026-12-16; drop after 2027-01-15
CODES = {
    "Yahoo": "Y",
    "Mercari": "M",
    "Mandarake": "S",
    "Mandarake auction": "A",
    "eBay": "E",
}
HERE = Path(__file__).resolve().parent
ENV = Environment(
    loader=ChoiceLoader([FileSystemLoader(HERE / "templates"), FileSystemLoader(design.PATH)]),
    autoescape=select_autoescape(["html"]),
)


def _view(db: DB, row) -> dict:
    live = db.one(
        "SELECT source, yen, gbp, auction FROM listings WHERE cel_id = ? AND ok = 1"
        " ORDER BY active DESC, yen IS NULL, yen LIMIT 1",
        row["id"],
    )
    listed = db.all(
        "SELECT source, url, yen, gbp, auction FROM listings WHERE cel_id = ? AND ok = 1 AND active = 1"
        " ORDER BY source, yen IS NULL, yen",
        row["id"],
    )
    c = dict(row)
    src = live["source"] if live else ""
    c.update(
        code=f"{CODES.get(src, '–')}-{row['id']:04d}",
        title=row["title_en"] or row["title_jp"],
        label=FRANCHISES.get(row["franchise"], {}).get("label", row["franchise"]),
        yen=live["yen"] if live else None,
        gbp=live["gbp"] if live else None,
        auction=bool(live["auction"]) if live else False,
        # each sighting still for sale: its site, price, address and how it sells
        places=[place(r) for r in listed if r["url"]],
    )
    return c


def gather(db: DB, now: dt.datetime | None = None) -> dict:
    """What the email would say right now; ``last_run`` is where the next one's sweeps start.
    A cel GAINAX's instant alert announced is not repeated here (announced once, as in pending()).
    """
    rows = db.all(
        "SELECT * FROM cels c WHERE mailed IS NULL AND baseline = 0 AND rejected = 0"
        f" AND instant_sent IS NULL AND {votes.NOT_BAD}"  # one already rated bad is not announced
        f" ORDER BY COALESCE({votes.LIKED}, 1) DESC, id DESC"  # closest to his taste first
    )
    cels = [_view(db, r) for r in rows]

    newest = db.one("SELECT MAX(id) n FROM runs WHERE status != 'running'")
    last_run = int(newest["n"] or 0) if newest else 0
    after_run = db.get(LAST_RUN, None)
    if after_run is None:  # first email: the last day of sweeps
        day_ago = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        first = db.one("SELECT MIN(id) n FROM runs WHERE started >= ?", day_ago)
        after_run = (first["n"] - 1) if first and first["n"] else last_run
    runs = db.all(
        "SELECT id, status, llm_cost FROM runs WHERE id > ? AND id <= ? AND status != 'running'",
        after_run,
        last_run,
    )
    failed_sources = db.all(
        "SELECT name, COUNT(*) n FROM run_sources WHERE run_id > ? AND run_id <= ?"
        " AND count IS NULL GROUP BY name ORDER BY n DESC",
        after_run,
        last_run,
    )
    by: dict[str, int] = {}
    for c in cels:
        by[c["label"]] = by.get(c["label"], 0) + 1
    avail = db.one(
        f"SELECT COUNT(*) n FROM cels WHERE available = 1 AND rejected = 0 AND {votes.NOT_BAD}"
    )
    return {
        "now": now or dt.datetime.now(),
        "cels": cels,
        "by": sorted(by.items(), key=lambda x: -x[1]),
        "available": avail["n"] if avail else 0,
        "runs": len(runs),
        # cut off by a restart counts as a problem too: it may not have read everything
        "bad_runs": sum(1 for r in runs if r["status"] in ("failed", "interrupted")),
        "failed_sources": [(r["name"], r["n"]) for r in failed_sources],
        "cost": sum(r["llm_cost"] or 0 for r in runs),
        "last_run": last_run,
    }


def subject(g: dict) -> str:
    n = len(g["cels"])
    if not n:
        return f"Sakuga: no new cels, {g['available']} for sale"
    parts = ", ".join(f"{k} {label}" for label, k in g["by"][:4])
    return f"Sakuga: {n} new cel{'s' if n != 1 else ''} ({parts})"


def _price(c: dict) -> str:
    if c["yen"]:
        return f"¥{c['yen']:,}" + (f" ~£{c['gbp']:,.0f}" if c["gbp"] else "")
    return f"£{c['gbp']:,.0f}" if c["gbp"] else "No price"


def place(r) -> tuple[str, str, str, str]:
    """A sighting as the email's row: (site, price, address, how it sells); only the price is bold."""
    price = _price(r) if r["yen"] or r["gbp"] else ""
    sells = "auction" if r["auction"] else "fixed price"
    where = site(r["source"])
    return (where, price, r["url"], "" if where.endswith(sells) else sells)


def _facts(c: dict) -> str:
    """One line under the title: code, show, kind and the LLM's note (where it is for sale, at
    what price and how, is a line of its own per site)."""
    # with no listing still up, the one price shown is the lowest seen: say how that one sold
    sold = "" if c["places"] else "auction" if c["auction"] else "fixed price"
    parts = [c["code"], c["label"], c["kind"] if c["kind"] != "cel" else "", sold, c["notes"]]
    return " · ".join(p for p in parts if p)


def render(s: Settings, g: dict, src) -> tuple[str, str]:
    """(html, plain text). ``src(key)`` returns a photo's address, or '' for none."""
    title = subject(g)
    n = len(g["cels"])
    health = health_text(g)
    html = ENV.get_template("mail.html").render(
        d=design.mail("sakuga"),
        g=g,
        src=src,
        link=s.common.link,
        open=fkmail.open_link(s.common, "/today", "today"),
        subject=title,
        heading=f"{n} new cel{'s' if n != 1 else ''}" if n else "No new cels",
        summary="".join(f"{k} {label}, " for label, k in g["by"])[:-2]
        + (". " if g["by"] else "")
        + f"{g['available']} for sale in all.",
        health=health,
        coverage=[health + (f" LLM ${g['cost']:.2f}." if g["cost"] else "")],
        price=_price,
        facts=_facts,
    )
    lines = [title, ""]
    for c in g["cels"]:
        price = f"¥{c['yen']:,}" if c["yen"] else (f"£{c['gbp']:,.0f}" if c["gbp"] else "")
        url = s.common.link(f"/cel/{c['id']}")
        lines.append(f"{c['code']}  {c['title']}  {price}  {url}")
    lines += ["", health, "", s.common.link("/today")]
    return html, "\n".join(lines)


def health_text(g: dict) -> str:
    if not g["runs"]:
        return "No sweeps ran since the last email."
    out = f"{g['runs']} sweep{'s' if g['runs'] != 1 else ''} ran"
    if g["bad_runs"]:
        out += f", {g['bad_runs']} failed or cut off"
    if g["failed_sources"]:
        # per site: one refused sweep names every search of that site, and /runs lists them
        sites: Counter[str] = Counter()
        for name, k in g["failed_sources"]:
            key = name.split(":")[0].split("-")[0]
            sites["eBay" if key == "ebay" else key.title()] += k
        out += "; searches that failed: " + ", ".join(f"{n} {k}" for n, k in sites.most_common())
    return out + "."


def send(s: Settings, g: dict) -> str:
    """Send the email; 'sent' or 'failed: <reason>'."""
    c = s.common
    photos = fkmail.Photos(domain="sakuga", limit=MAX_PHOTOS + 1)
    photos.add("icon", design.icon_jpeg("sakuga"))
    used = 0
    for image in dict.fromkeys(cel["image"] for cel in g["cels"] if cel["image"]):
        best = s.img_dir / images.full(s.img_dir, image)
        # past half the room the rest are drawn smaller; one that does not fit is left out
        jpeg = fkmail.thumb(best, PHOTO if used < PHOTO_BYTES / 2 else PHOTO // 2) or b""
        if used + len(jpeg) <= PHOTO_BYTES and photos.add(image, jpeg):
            used += len(jpeg)
    html, text = render(s, g, photos.src)
    return fkmail.send(
        c.smtp_host, c.smtp_port, c.mail_from, c.mail_to, subject(g), html, text, photos, "Sakuga"
    )


def run(db: DB, s: Settings) -> tuple[str, list[int]]:
    """Gather, send, and mark what it carried only when the email went. Off when unconfigured.
    Returns the result and the ids of the cels the email delivered."""
    if not s.common.mail_on:
        return "off", []
    from zoneinfo import ZoneInfo  # pylint: disable=import-outside-toplevel

    g = gather(db, dt.datetime.now(ZoneInfo(s.common.timezone)))
    res = send(s, g)
    # in the history, and an alert when it failed: the digest is not a run, so nothing else tells
    notify.keep(db, subject(g), "", res, link=s.common.link("/digest/last"), common=s.common)
    if res == "sent":
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with db.tx() as con:
            con.executemany(
                "UPDATE cels SET mailed = ? WHERE id = ?", [(stamp, c["id"]) for c in g["cels"]]
            )
        db.put(LAST_RUN, g["last_run"])
        # The web copy: photos by address, and no icon (the page is the app's own).
        web = render(
            s,
            g,
            lambda key: (
                s.common.link(f"/img/{images.full(s.img_dir, key)}")
                if key and key != "icon"
                else ""
            ),
        )[0]
        db.put(LAST_HTML, web)
    db.put(LAST_RESULT, f"{dt.datetime.now().isoformat(timespec='minutes')} {res}")
    log.info("digest email of %d cels: %s", len(g["cels"]), res)
    return res, [c["id"] for c in g["cels"]] if res == "sent" else []
