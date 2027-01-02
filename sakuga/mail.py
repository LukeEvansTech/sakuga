"""The daily email: every cel first seen since the last email, with its photo.

It goes out with the digest each morning, even when nothing is new, so a quiet day reads as quiet
rather than broken. It says nothing of sweeps or searches: /runs does. Photos are embedded as inline
attachments (Outlook blocks remote images) from the catalogue's own copies, full width with the words
underneath. Each cel it carries is marked (cels.mailed), so a cel is emailed once, and one the email
missed while the relay was down goes in the next one.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import replace
from pathlib import Path

from fieldkit import design, editions
from fieldkit import mail as fkmail
from fieldkit import notify, people
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, select_autoescape

from . import images, votes
from .catalog import BEST_FIRST, site
from .config import Settings
from .db import DB
from .filters import FRANCHISES

log = logging.getLogger(__name__)

LAST_HTML = "mail_last_html_v2"  # Only web copies rendered with the current link rules.
LAST_RESULT = "mail_last_result"
MAX_PHOTOS = 60  # photos per email; later cels are listed without one
# px, longest side: twice the 558 the email draws, for a phone's screen, then less on a busy day.
# shortcut: the 60 heaviest real photos fit at 420 px; add a smaller side if MAX_PHOTOS grows
SIDES = (1116, 930, 744, 558, 420, 300, 200)
# All the photos. Microsoft takes 4 MB a message, and the photos are encoded twice on the way, which
# adds over three quarters. The relay says yes before it asks Microsoft, so too big would be lost.
PHOTO_BYTES = 1_900_000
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
        "SELECT source, yen, gbp, auction FROM listings l WHERE cel_id = ? AND ok = 1"
        f" ORDER BY {BEST_FIRST} LIMIT 1",  # nosec B608
        row["id"],
    )
    listed = db.all(
        "SELECT source, url, yen, gbp, auction FROM listings WHERE cel_id = ? AND ok = 1 AND active = 1"
        " AND NOT ended(info, ends) ORDER BY source, yen IS NULL, yen",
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
    """What the email would say right now.
    A cel GAINAX's instant alert announced is not repeated here (announced once, as in pending()).
    """
    rows = db.all(
        "SELECT * FROM cels c WHERE mailed IS NULL AND baseline = 0 AND rejected = 0"
        f" AND instant_sent IS NULL AND {votes.NOT_BAD}"  # one already rated bad is not announced
        f" ORDER BY COALESCE({votes.LIKED}, 1) DESC, id DESC"  # closest to the rated-good ones first
    )
    cels = [_view(db, r) for r in rows]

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


def render(s: Settings, g: dict, src, *, web: bool = False) -> tuple[str, str]:
    """(html, plain text). ``src(key)`` returns a photo's address, or '' for none."""
    title = subject(g)
    n = len(g["cels"])
    path = f"/digest/{g['edition']}" if "edition" in g else "/today"
    opens = fkmail.open_link(s.common, path, path[1:])

    def cel_link(cel_id: int) -> str:
        at = f"/cel/{cel_id}"
        # the phone app opens it from the email; the web copy stays on the web
        return s.common.link(at) if web else fkmail.open_link(s.common, at, f"cels/{cel_id}")

    template = ENV.get_template("mail.html")
    context = {
        "d": design.mail("sakuga"),
        "g": g,
        "src": src,
        "cel_link": cel_link,
        "open": opens,
        "foot": s.common.link(path) if web else opens,
        "subject": title,
        "heading": f"{n} new cel{'s' if n != 1 else ''}" if n else "No new cels",
        "summary": "".join(f"{k} {label}, " for label, k in g["by"])[:-2]
        + (". " if g["by"] else "")
        + f"{g['available']} for sale in all.",
        "price": _price,
        "facts": _facts,
    }
    html = (
        template.render(**context)
        if web
        else fkmail.render(template, count=n, edition=opens if "edition" in g else "", **context)
    )
    lines = [title, ""]
    for c in g["cels"]:
        price = f"¥{c['yen']:,}" if c["yen"] else (f"£{c['gbp']:,.0f}" if c["gbp"] else "")
        url = s.common.link(f"/cel/{c['id']}")
        lines.append(f"{c['code']}  {c['title']}  {price}  {url}")
    lines += ["", s.common.link(path)]
    return html, "\n".join(lines)


def send(s: Settings, g: dict) -> str:
    """Send the email; 'sent' or 'failed: <reason>'."""
    c = s.common
    photos = fkmail.Photos(domain="sakuga", limit=MAX_PHOTOS + 1)
    photos.add("icon", design.icon_jpeg("sakuga"))
    names = list(dict.fromkeys(cel["image"] for cel in g["cels"] if cel["image"]))[:MAX_PHOTOS]
    jpegs: dict[str, bytes | None] = {}
    for side in SIDES:  # all of them smaller, rather than some cels without a photo
        jpegs = {n: fkmail.thumb(s.img_dir / images.full(s.img_dir, n), side) for n in names}
        if sum(len(j or b"") for j in jpegs.values()) <= PHOTO_BYTES:
            break
    for name, jpeg in jpegs.items():
        photos.add(name, jpeg)
    html, text = render(s, g, photos.src)
    return fkmail.send(
        c.smtp_host, c.smtp_port, c.mail_from, c.mail_to, subject(g), html, text, photos, "Sakuga"
    )


def run(db: DB, s: Settings) -> tuple[str, list[int]]:
    """Gather, send, and mark what it carried only when the email went. Off when unconfigured.
    Returns the result and the ids of the cels the email delivered."""
    s = replace(s, common=people.addressed(db, s.common))  # whoever opted in, as of now
    if not s.common.mail_on:
        return "off", []
    from zoneinfo import ZoneInfo  # pylint: disable=import-outside-toplevel

    g = gather(db, dt.datetime.now(ZoneInfo(s.common.timezone)))
    # Commit the ordered selection before handing the message to the relay. A restart
    # between acceptance and marking must not break a link already in an inbox.
    selection = [(c["id"], c["instance"]) for c in g["cels"]]
    g["edition"] = editions.save(db, selection)
    delivered = []
    res = send(s, g)
    # in the history, and an alert when it failed: the digest is not a run, so nothing else tells
    link = f"/digest/{g['edition']}" if res == "sent" else "/runs"
    notify.keep(db, subject(g), "", res, link=s.common.link(link), common=s.common)
    if res == "sent":
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with db.tx() as con:
            for cel_id, instance in selection:
                marked = con.execute(
                    "UPDATE cels SET mailed = ? WHERE id = ? AND instance = ?",
                    (stamp, cel_id, instance),
                )
                if marked.rowcount:
                    delivered.append(cel_id)
        # The web copy: photos by address, and no icon (the page is the app's own).
        web = render(
            s,
            g,
            lambda key: (
                s.common.link(f"/img/{images.full(s.img_dir, key)}")
                if key and key != "icon"
                else ""
            ),
            web=True,
        )[0]
        db.put(LAST_HTML, web)
    db.put(LAST_RESULT, f"{dt.datetime.now().isoformat(timespec='minutes')} {res}")
    log.info("digest email of %d cels: %s", len(g["cels"]), res)
    return res, delivered
