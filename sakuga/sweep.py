"""One sweep: read every source, catalogue what passes, retire what is gone, alert GAINAX cels now.

The daily digest (alerts.digest()) is separate: it sends the cels first seen since the last digest. A cel is
announced once in its life however often it is relisted, so a cel listed for years never alerts again.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
from pathlib import Path

from fieldkit import notify, runs

from . import catalog, ebay, filters, images, sources, votes
from .alerts import NOTIFY_LOCK, instant, now, price_text
from .config import Settings
from .db import DB
from .filters import DRAWINGS, FRANCHISES
from .ledger import WATCH
from .llm import LLM, TASTE
from .recheck import (
    backfill,
    json_text,
    notes_text,
    one_listing,
    recheck_dragon_ball,
    recheck_wrong_show,
    reconcile_hidden,
)
from .sources import UA, Raw, jobs, mercari_available, more_photos

log = logging.getLogger(__name__)


def search_jobs(s: Settings, client: ebay.Client | None = None) -> list:
    """Every search there is: the browser sites, and eBay when its keys are set."""
    if not (s.ebay_client_id and s.ebay_client_secret):
        return jobs()
    return jobs() + ebay.jobs(client or ebay_client(s))


def ebay_client(s: Settings) -> ebay.Client:
    return ebay.Client(s.ebay_client_id, s.ebay_client_secret, s.ebay_marketplace)


# A show whose drawings were wanted later than its cels reads them quietly once, as a new franchise
# does: its name with this after it stands for them in baselined_franchises.
DRAWN = ":drawings"
DRAWN_KEYS = {k + DRAWN for k, f in FRANCHISES.items() if f["genga"] == "named"}


def hushed(franchise: str, kind: str, quiet: set[str] | frozenset[str] | list[str]) -> bool:
    """Whether what this is has yet to be read once: the franchise, or its drawings."""
    return franchise in quiet or kind in DRAWINGS and franchise + DRAWN in quiet


def franchise_jobs(key: str) -> set[str]:
    """A franchise's own searches, browser and eBay, by job name."""
    key = key.removesuffix(DRAWN)
    return sources.job_names(key) | ebay.job_names(key)


# Seconds before Mandarake's second try and each later one: its 503 outlasted three tries 5 s apart.
# Its two searches only: the same waits on eBay's 80 would run a bad sweep past the digest.
WAITS = (15, 60)


def collect(
    s: Settings, db: DB, run_id: int, check: list[str] | None = None
) -> tuple[list[Raw], set[str], set[str], dict[str, bool | None]]:
    """Every listing from every search; the families with a failed search and with a partial read
    (neither is retired on absence); and, for each Mercari URL in check, whether it is for sale
    (none when a Mercari search failed)."""
    from playwright.sync_api import sync_playwright  # pylint: disable=import-outside-toplevel

    raws: list[Raw] = []
    failed: set[str] = set()
    partial: set[str] = set()
    checked: dict[str, bool | None] = {}
    client = ebay_client(s)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=s.headless)
        try:
            ctx = browser.new_context(
                locale="ja-JP", user_agent=UA, viewport={"width": 1366, "height": 900}
            )
            page = ctx.new_page()
            for name, family, fn in search_jobs(s, client):
                started, got, err = time.monotonic(), None, ""
                for attempt in range(1, s.tries + 1):
                    try:
                        got = fn(page)
                        break
                    except Exception as e:  # pylint: disable=broad-exception-caught
                        err = f"{type(e).__name__}: {str(e)[:200]}"
                        log.warning("%s attempt %d failed: %s", name, attempt, err)
                        if family == "eBay" and client.refused:
                            break
                        if page.is_closed():
                            page = ctx.new_page()
                        if attempt < s.tries:
                            slow = name in MANDARAKE_JOBS
                            time.sleep(WAITS[min(attempt, len(WAITS)) - 1] if slow else 5)
                if got is None:
                    failed.add(family)
                else:
                    raws += got
                    err = ""
                    if not getattr(got, "complete", True):
                        partial.add(family)
                runs.source(
                    db,
                    run_id,
                    name,
                    count=None if got is None else len(got),
                    error=err or None,
                    seconds=time.monotonic() - started,
                    partial=got is not None and not getattr(got, "complete", True),
                )
            log.info("sweep %d: %d eBay calls", run_id, client.calls)
            gather_photos(page, db, raws)
            # retire() leaves a site with a failed search alone, so its page checks would be thrown
            # away, and the same pages would head the queue again next sweep.
            for url in (check or []) if "Mercari" not in failed else []:
                try:
                    checked[url] = mercari_available(page, url)
                except Exception:  # pylint: disable=broad-exception-caught
                    checked[url] = None
        finally:
            browser.close()
    return raws, failed, partial, checked


def yen_per_gbp(raws: list[Raw], old: float | None) -> float | None:
    """Buyee prints both currencies on every card; their median ratio is the day's rate."""
    r = sorted(
        x.yen / x.gbp
        for x in raws
        if not x.photo_check_failed and x.source == "Yahoo" and x.yen and x.gbp
    )
    return r[len(r) // 2] if r else old


def _same_fn(db: DB, llm: LLM, img_dir: Path, listing_id: str, image: str):
    def same(cel_id: int) -> bool | None:
        hit = db.one("SELECT same FROM same WHERE a = ? AND b = ?", listing_id, str(cel_id))
        if hit:
            return bool(hit["same"])
        cel = db.one("SELECT image FROM cels WHERE id = ?", cel_id)
        if not (cel and cel["image"] and image):
            return None
        v = llm.same(img_dir / image, img_dir / cel["image"])
        if v is not None:
            db.run(
                "INSERT OR REPLACE INTO same (a, b, same) VALUES (?,?,?)",
                listing_id,
                str(cel_id),
                int(v),
            )
        return v

    return same


# The sources of the first release: a catalogue baselined before baselined_sources existed had read them.
FIRST_SOURCES = ("Yahoo", "Mercari", "Mandarake", "Mandarake auction")
QUIET_HELD = "quiet_held"  # kv: hinted listings first seen on a quiet read, not yet stored
QUIET_PENDING = "quiet_pending"  # Franchises on their first read at photo check time.
MAX_HELD = 2000
QUIET_READS = "quiet_reads"  # kv: searches read since a franchise was added
CUT = "cut:"  # before the name of one that stopped at its page cap
MANDARAKE_JOBS = {"mandarake-shop", "mandarake-auction"}
# Likewise the franchises, before baselined_franchises existed.
FIRST_FRANCHISES = ("broly", "fma", "eva", "pokemon")
ALL_SOURCES = (*FIRST_SOURCES, "eBay")


MAX_PHOTO_PAGES = 200  # item pages opened per sweep for photos; the rest wait a sweep


def gather_photos(page, db: DB, raws: list[Raw]) -> None:
    """Find the further photos of each listing the LLM will read: a new one past the title filter,
    or a kept one whose further photos are not all stored yet. raw.photos stays None where unknown.
    """
    # (last tried, listing): new ones first, then the longest waiting
    todo: list[tuple[str, Raw]] = []
    done: set[str] = set()
    lost: set[str] = set()
    for raw in raws:
        raw.photos = raw.photos if raw.source == "eBay" else None
        if raw.id in done:
            continue
        done.add(raw.id)
        with one_listing(raw.id, lost):
            old = db.one("SELECT ok, photos_done, photos_tried FROM listings WHERE id = ?", raw.id)
            if old:
                if old["ok"] and not old["photos_done"]:
                    todo.append((old["photos_tried"] or "0", raw))
            elif (
                c := filters.classify(
                    raw.title,
                    raw.extra,
                    raw.yen,
                    raw.cel_category,
                    raw.auction,
                    raw.lang == "en",
                    raw.hint,
                )
            ) and (c["franchise"] in filters.GHIBLI or not c["hinted"]):
                # A Ghibli edition's certificate is a later photo, so those come before its verdict.
                # Other hinted listings join the queue after a verdict on the main photo,
                # so an unanswered one never holds the page budget sweep after sweep.
                todo.append(("", raw))
    pages = 0
    for _, raw in sorted(todo, key=lambda x: x[0]):
        if raw.source in ("Yahoo", "Mandarake auction"):
            if pages >= MAX_PHOTO_PAGES:
                continue
            pages += 1
            with one_listing(raw.id, lost):
                db.run("UPDATE listings SET photos_tried = ? WHERE id = ?", now(), raw.id)
            if raw.id in lost:
                continue
        try:
            raw.photos = more_photos(page, raw)
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("photos for %s: %s", raw.id, type(e).__name__)
            raw.photos = None
    for raw in raws:  # a listing can occur in several searches
        raw.photo_check_failed = raw.id in lost


def _download_more(raw: Raw, img_dir: Path) -> tuple[list[str], bool]:
    """Store the listing's further photos: the files that arrived, and whether every one was
    settled (fetched, or gone for good). An unsettled set is fetched again on a later sweep."""
    out, settled = [], raw.photos is not None
    for url in raw.photos or []:
        name = images.download_more(url, img_dir, referer=raw.url, guessed=raw.source == "Mercari")
        if name is None:
            settled = False
        elif name and name not in out:
            out.append(name)
    return out, settled


def _full_photo(db: DB, llm: LLM, s: Settings, raw: Raw, old) -> bool:
    """Swap a stored thumbnail for the item page's full photo. False: it has yet to arrive."""
    if not raw.full or raw.full == raw.img_url or raw.full == old["img_url"]:
        return True
    if not old["image"]:  # the thumbnail came this sweep, for want of it
        return False
    got = images.replace(db, raw.id, raw.full, s.img_dir, raw.url)
    if got == "written":
        new = db.one("SELECT image, phash FROM listings WHERE id = ?", raw.id)
        regroup(db, llm, s, raw, old["cel_id"], *new)
    return got != "could not fetch"


def ingest(
    db: DB,
    s: Settings,
    llm: LLM,
    raws: list[Raw],
    rate: float | None,
    baseline: bool,
    quiet: frozenset[str] | set[str] = frozenset(),
    quiet_franchises: frozenset[str] | set[str] = frozenset(),
) -> dict:
    """Store and catalogue one sweep's listings. Returns counts, the new cel ids and, as lost, the
    ids of listings that could not be stored: each is tried again next sweep, and never retired here.

    quiet holds sources, and quiet_franchises franchises, still on their first read: their new cels
    are baseline, never announced (a franchise added later brings years of listings at once)."""
    t = now()
    seen: set[str] = set()
    kept: set[str] = set()
    lost: set[str] = set()
    first_read: set[str] = set()  # new listings on a quiet read
    unsure: set[str] = set()  # a cel or a drawing: waiting for the LLM's answer
    new_cels: list[int] = []
    deferred: dict[str, str] = {}  # listing id -> photo hash
    # Deferred on an earlier quiet read, by id and by photo (a relist under a new id).
    held: dict[str, str] = dict(db.get(QUIET_HELD, []))
    held_ph = [h for h in held.values() if h]
    pending: dict[str, list[str]] = dict(db.get(QUIET_PENDING, []))

    def store(raw: Raw) -> None:
        yen = raw.yen or (round(raw.gbp * rate) if raw.gbp and rate else None)
        gbp = raw.gbp or (raw.yen / rate if raw.yen and rate else None)
        old = db.one(
            "SELECT ok, cel_id, yen, image, img_url, photos, photos_done, active FROM listings"
            " WHERE id = ?",
            raw.id,
        )
        if (
            old
        ):  # already catalogued: the admission filters (a price cut below the floor) do not apply
            seen.add(raw.id)
            db.run(
                "UPDATE listings SET last_seen=?, active=1, yen=?, gbp=?, info=?, ends=? WHERE id=?",
                t,
                yen,
                gbp,
                raw.info,
                (catalog.ends(raw.info, raw.at) or (None,))[0],
                raw.id,
            )
            if yen and yen != old["yen"]:
                db.run(
                    "INSERT OR IGNORE INTO prices (listing_id, seen, yen) VALUES (?,?,?)",
                    raw.id,
                    t,
                    yen,
                )
            large = s.img_dir / images.large_name(old["image"])
            # Back for sale after prune_large took its large copy. The main photo only, as
            # nothing shows the others larger. shortcut: one try; `sakuga pictures` fetches one that failed.
            # From the address stored with the photo: the listing may show another one by now.
            if old["image"] and not old["active"] and old["img_url"] and not large.exists():
                images.fetch_large(old["img_url"], large, raw.url)
            if not old["image"] and (raw.img_url or raw.full):  # it failed to download: try again
                image, ph = images.download_main(raw, s.img_dir)
                if image:
                    db.run(
                        "UPDATE listings SET image=?, phash=?, img_url=?, recheck=ok WHERE id=?",
                        image,
                        ph,
                        raw.img_url,
                        raw.id,
                    )
                    if old["cel_id"]:
                        db.run(
                            "UPDATE cels SET image=?, phash=? WHERE id=? AND image=''",
                            image,
                            ph,
                            old["cel_id"],
                        )
                        regroup(db, llm, s, raw, old["cel_id"], image, ph)
            if old["ok"] and not old["photos_done"] and raw.photos is not None:
                more, settled = _download_more(raw, s.img_dir)
                settled = _full_photo(db, llm, s, raw, old) and settled
                had = json.loads(old["photos"] or "[]")
                new = [f for f in more if f not in had]
                # The LLM judged it without these photos: ask again with them (a Cel Club seal).
                # The ones still missing are fetched again next sweep, and asked about when they come.
                db.run(
                    "UPDATE listings SET photos=?, photos_done=?,"
                    " recheck = CASE WHEN ? THEN 1 ELSE recheck END WHERE id=?",
                    json.dumps(had + new),
                    int(settled),
                    int(bool(new)),
                    raw.id,
                )
            if old["ok"] and old["cel_id"]:
                kept.add(raw.id)
                db.run("UPDATE cels SET last_seen=?, available=1 WHERE id=?", t, old["cel_id"])
            return

        # Converted first, so the minimum price applies to Mercari's pound-only prices too.
        c = filters.classify(
            raw.title,
            raw.extra,
            yen,
            raw.cel_category,
            raw.auction,
            english=raw.lang == "en",
            hint=raw.hint,
        )
        if not c:
            return
        seen.add(raw.id)
        if (
            baseline
            or raw.source in quiet
            or hushed(c["franchise"], c["kind"], quiet_franchises)
            or hushed(c["franchise"], c["kind"], pending.get(raw.id, []))
            or held.get(raw.id) == ""  # A quiet listing still waiting for its first photo.
        ):
            first_read.add(raw.id)
        image, ph = images.download_main(raw, s.img_dir)
        if raw.id in first_read and ph:
            deferred[raw.id] = ph  # keep until the listing and cel commit together
        more, settled = _download_more(raw, s.img_dir)
        verdict = llm.classify(
            raw.title,
            raw.extra,
            price_text(yen, gbp),
            # Never the further photos alone: a douga beside a cel would read as the listing.
            [s.img_dir / f for f in [image, *more]] if image else [],
        )
        v = verdict or {}
        sure = settled or c["franchise"] not in filters.GHIBLI or v.get("ghibli_limited")
        sure = sure or c["kind"] != "reproduction" and v.get("franchise") != "ghibli"
        if not sure or c["hinted"] and (verdict is None or not image):  # a certificate may come
            # Only the LLM, with the photo, can confirm a category's franchise: stored once it has.
            # Seen on a quiet read, it stays quiet when it is stored later.
            if raw.id in first_read or raw.id in held or _held_photo(held_ph, ph):
                deferred[raw.id] = ph or held.get(raw.id, "")  # a failed retry keeps the photo
                if ph:
                    held_ph.append(ph)  # a later listing this sweep may show it too
            return
        drawing = filters.names_drawing(raw.title, raw.extra)
        if (
            verdict is None
            and drawing
            and c["kind"] not in DRAWINGS
            and FRANCHISES[c["franchise"]]["genga"] == "named"
        ):
            # The title says cel and drawing: a guess could part a relisted drawing from its entry, or
            # announce one that was already on sale. Stored once the LLM has said which it is.
            unsure.add(raw.id)
            if quiet_franchises:
                pending[raw.id] = sorted(quiet_franchises.union(pending.get(raw.id, [])))
            if raw.id in first_read or raw.id in held or _held_photo(held_ph, ph):
                deferred[raw.id] = ph or held.get(raw.id, "")
                if ph:
                    held_ph.append(ph)
            return
        k = catalog.keep(c["franchise"], c["kind"], verdict, c["hinted"], drawing)
        if verdict is None and (twin := rejected_twin(db, c["franchise"], ph)):
            # No answer this time, but the same photo was rejected before: a relist of that artwork.
            k = catalog.Keep(False, twin["kind"], False, f"same photo as rejected {twin['id']}")
        if k.ok and (
            hushed(c["franchise"], k.kind, quiet_franchises)
            or hushed(c["franchise"], k.kind, pending.get(raw.id, []))
        ):  # the title said cel too, and the photo shows a drawing
            first_read.add(raw.id)
            if ph:
                deferred[raw.id] = ph
        cel_id = None
        still = False
        if k.ok:
            cands = candidates(db, c["franchise"], kind=k.kind)
            cel_id = catalog.group(
                ph, c["franchise"], cands, _same_fn(db, llm, s.img_dir, raw.id, image), raw.title
            )
            still = raw.id in first_read or raw.id in held or _held_photo(held_ph, ph)
        added = k.ok and cel_id is None
        # One transaction: a listing and its cel are stored together or not at all.
        with db.tx() as con:
            if added:
                cur = con.execute(
                    "INSERT INTO cels (franchise, kind, title_en, title_jp, notes, image, phash, gainax,"
                    " baseline, first_seen, last_seen, vote_rev)"  # from the clock: votes.py
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?, CAST(strftime('%s','now') AS INTEGER))",
                    (
                        c["franchise"],
                        k.kind,
                        v.get("title_en", ""),
                        raw.title[:300],
                        notes_text(v),
                        image,
                        ph,
                        int(k.gainax),
                        int(still),
                        t,
                        t,
                    ),
                )
                cel_id = int(cur.lastrowid or 0)
            elif k.ok:
                # An accepted listing joining a cel hidden on a second look brings it back, as it now reads.
                con.execute(
                    "UPDATE cels SET last_seen=?, available=1,"
                    " kind = CASE WHEN rejected THEN ? ELSE kind END,"
                    " gainax = CASE WHEN rejected THEN ? ELSE gainax END, rejected=0 WHERE id=?",
                    (t, k.kind, int(k.gainax), cel_id),
                )
                if image:
                    con.execute(
                        "UPDATE cels SET image=?, phash=? WHERE id=? AND image=''",
                        (image, ph, cel_id),
                    )
            con.execute(
                "INSERT INTO listings (id, source, cel_id, title, extra, url, img_url, image, phash, yen, gbp,"
                " info, auction, franchise, kind, verdict, ok, reason, first_seen, last_seen, photos,"
                " photos_done, recheck, hinted, ends)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    raw.id,
                    raw.source,
                    cel_id,
                    raw.title[:500],
                    raw.extra[:500],
                    raw.url,
                    raw.img_url,
                    image,
                    ph,
                    yen,
                    gbp,
                    raw.info[:200],
                    int(raw.auction),
                    c["franchise"],
                    k.kind,
                    json_text(verdict),
                    int(k.ok),
                    k.reason,
                    t,
                    t,
                    json.dumps(more),
                    # 0: the missing are tried again
                    int(settled and raw.full in ("", raw.img_url)),
                    # withheld for want of the main photo: asked once it comes
                    int(bool(more) and not image),
                    int(c["hinted"]),
                    (catalog.ends(raw.info, raw.at) or (None,))[0],
                ),
            )
            if yen:
                con.execute(
                    "INSERT OR IGNORE INTO prices (listing_id, seen, yen) VALUES (?,?,?)",
                    (raw.id, t, yen),
                )
        deferred.pop(raw.id, None)
        if k.ok:
            kept.add(raw.id)
        if added and cel_id and not still:
            new_cels.append(cel_id)

    for raw in raws:
        if raw.id in seen:
            continue
        if raw.photo_check_failed:
            lost.add(raw.id)
            if baseline or raw.source in quiet:
                first_read.add(raw.id)
            elif quiet_franchises:
                # Match the franchise once the title and category have been read together.
                pending[raw.id] = sorted(quiet_franchises.union(pending.get(raw.id, [])))
        else:
            with one_listing(raw.id, lost):
                store(raw)
        if raw.id in lost:
            seen.add(raw.id)  # it is on its site: not retired
            if raw.id in first_read:  # stored on a later sweep, it is still not news
                if ph := deferred.setdefault(raw.id, held.get(raw.id, "")):
                    held_ph.append(ph)
    # Held until stored (seen and not deferred again), then forgotten.
    stored = seen - set(deferred) - lost
    still_held = {i: h for i, h in held.items() if i not in stored} | deferred
    db.put(QUIET_HELD, sorted(still_held.items())[-MAX_HELD:])
    if pending:
        waiting = [(i, keys) for i, keys in pending.items() if i not in seen or i in lost | unsure]
        db.put(QUIET_PENDING, sorted(waiting)[-MAX_HELD:])
    return {"seen": seen, "kept": len(kept), "new_cels": new_cels, "lost": lost}


def _held_photo(held: list[str], ph: str) -> bool:
    return bool(ph) and any(images.distance(ph, h) <= catalog.NEAR for h in held)


def rejected_twin(db: DB, franchise: str, ph: str):
    """A listing the LLM rejected whose photo is this one (a relist), or None."""
    if not ph:
        return None
    keys = filters.scope(franchise)
    rows = db.all(
        f"SELECT id, kind, phash FROM listings WHERE franchise IN ({','.join('?' * len(keys))})"
        " AND ok = 0 AND verdict != '' AND phash != ''"
        " AND NOT (recheck = 1 AND cel_id IS NOT NULL)",  # a rejection waiting to be judged again
        *keys,
    )
    return next((r for r in rows if images.distance(ph, r["phash"]) <= catalog.NEAR), None)


def candidates(db: DB, franchise: str, exclude: int = 0, kind: str = "") -> list[catalog.Candidate]:
    """Every known photo of every cel in the franchise: each cel's own, and each of its listings'
    (a relist may reuse any photo the cel was ever shown with, under any title).
    A cel and the drawing it was traced from are two artworks, so kind leaves the other sort out, except
    in Fullmetal Alchemist, whose drawings and cels have always been matched together."""
    keys = filters.scope(franchise)  # Dragon Ball's four share their cels, Ghibli's too
    marks = ",".join("?" * len(keys))
    rows = db.all(
        f"SELECT id AS cel, phash, title_jp AS title, kind FROM cels WHERE franchise IN ({marks})"
        " AND id != ? UNION ALL SELECT l.cel_id, l.phash, l.title, c.kind FROM listings l"
        f" LEFT JOIN cels c ON c.id = l.cel_id WHERE l.franchise IN ({marks}) AND l.ok = 1"
        " AND l.cel_id IS NOT NULL AND l.cel_id != ? AND l.phash != ''",
        *keys,
        exclude,
        *keys,
        exclude,
    )
    together = not kind or FRANCHISES[franchise]["genga"] is True
    return [
        catalog.Candidate(r["cel"], r["phash"], franchise, r["title"])
        for r in rows
        if together or (r["kind"] in DRAWINGS) == (kind in DRAWINGS)
    ]


def regroup(db: DB, llm: LLM, s: Settings, raw: Raw, cel_id: int, image: str, ph: str) -> None:
    """A photo that arrived late may show a cel already catalogued: if this listing's cel holds
    only this listing and has not been announced, fold it into the matching cel. Held under the
    notify lock so a cel is never merged away while a digest is sending it."""
    with NOTIFY_LOCK:
        cel = db.one("SELECT * FROM cels WHERE id = ?", cel_id)
        n = db.one("SELECT COUNT(*) n FROM listings WHERE cel_id = ?", cel_id)
        announced = cel and (cel["digest_id"] or cel["instant_sent"] or cel["mailed"])
        if not cel or not n or n["n"] != 1 or announced:
            return
        match = catalog.group(
            ph,
            cel["franchise"],
            candidates(db, cel["franchise"], cel_id, cel["kind"]),
            _same_fn(db, llm, s.img_dir, raw.id, image),
            raw.title,
        )
        if match is None:
            return
        with db.tx() as con:
            con.execute("UPDATE listings SET cel_id = ? WHERE id = ?", (match, raw.id))
            # Keep the earlier discovery: a baseline cel stays baseline, never announced as new.
            con.execute(
                "UPDATE cels SET last_seen = ?, available = 1, first_seen = MIN(first_seen, ?),"
                " baseline = MAX(baseline, ?) WHERE id = ?",
                (now(), cel["first_seen"], cel["baseline"], match),
            )
            con.execute(votes.CARRY, (cel_id, match))  # its verdict goes with it
            con.execute("DELETE FROM cels WHERE id = ?", (cel_id,))
    log.info("listing %s joined cel %d (its photo arrived late)", raw.id, match)


# How a listing missing from this sweep's results retires:
# - Mandarake shop and auctions are read whole (when the read was complete), so it is gone.
# - Yahoo (Buyee) searches show a window of results; auctions end within a week and a relist gets
#   a new ID, so STALE_DAYS unseen means gone.
# - Mercari is fixed price and can sit unsold for months outside the search window, so a stale
#   listing is checked on its own page and retires only when the page says it is sold or removed.
# Searches that return every match (eBay: each under one page), so absence means the listing ended.
READ_WHOLE = {"Mandarake", "Mandarake auction", "eBay"}
STALE_DAYS = 3
# Yahoo auctions run up to seven days, so one can leave the search window and still be running.
# A Mandarake auction lot a partial read left out is judged the same way (they end too).
STALE_DAYS_BY_SOURCE = {"Yahoo": 8, "Mandarake auction": 8}
MAX_CHECKS = 12


def _cutoff(source: str = "") -> str:
    days = STALE_DAYS_BY_SOURCE.get(source, STALE_DAYS)
    t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    return t.strftime("%Y-%m-%d %H:%M:%S")


def to_check(db: DB) -> list[str]:
    """Stale Mercari listings whose own page decides whether they retire: never checked first, then
    the longest since their last check, so an inconclusive page does not hold the queue."""
    rows = db.all(
        "SELECT url FROM listings WHERE active = 1 AND source = 'Mercari' AND last_seen < ?"
        " ORDER BY checked IS NOT NULL, checked, last_seen LIMIT ?",
        _cutoff(),
        MAX_CHECKS,
    )
    return [r["url"] for r in rows]


def retire(
    db: DB,
    seen: set[str],
    failed: set[str],
    partial: frozenset[str] | set[str] = frozenset(),
    checked: dict[str, bool | None] | None = None,
) -> None:
    """Retire listings that are gone; never on a site whose search failed this sweep."""
    checked = checked or {}
    for r in db.all("SELECT id, source, url, last_seen, info, ends FROM listings WHERE active = 1"):
        src = r["source"]
        if r["id"] in seen or src in failed:
            continue
        if src in READ_WHOLE and src not in partial:
            gone = True
        elif src in ("Mandarake", "eBay"):
            gone = False  # a truncated read proves nothing about what it left out
        elif src == "Mercari":
            verdict = checked.get(r["url"])
            if r["url"] in checked:
                db.run("UPDATE listings SET checked = ? WHERE id = ?", now(), r["id"])
            if verdict:  # still for sale outside the search window
                db.run("UPDATE listings SET last_seen = ? WHERE id = ?", now(), r["id"])
                db.run(
                    "UPDATE cels SET last_seen = ? WHERE id = (SELECT cel_id FROM listings WHERE id = ?)",
                    now(),
                    r["id"],
                )
            gone = verdict is False
        else:
            gone = r["last_seen"] < _cutoff(src) or catalog.ended(r["info"], r["ends"])
        if gone:
            db.run("UPDATE listings SET active = 0 WHERE id = ?", r["id"])
    db.run(
        "UPDATE cels SET available = EXISTS (SELECT 1 FROM listings l WHERE l.cel_id = cels.id"
        " AND l.active = 1 AND l.ok = 1)"
    )


def run(
    db: DB, s: Settings, trigger: str = "schedule", notify_on: bool = True, llm: LLM | None = None
) -> int:
    """One sweep. Returns the run id, 0 when it crashed before it had one, or exactly False when
    another sweep is already running."""
    with runs.only(db) as mine:  # a file lock: holds against a command run by hand too
        if not mine:
            if trigger != "schedule":  # that one asks every few seconds, and logs if it gives up
                log.info("sweep already running; skipped")
            return False
        return _sweep(db, s, trigger, notify_on, llm)


def start(db: DB, s: Settings, trigger: str = "manual") -> bool | str:
    """Sweep now, in the background, for Run now on the page or the phone. True once this sweep
    holds the lock, False when another sweep does: the lock decides, so two presses start one."""
    return runs.begin(db, lambda t: run(db, s, t) > 0, trigger)


def _sweep(db: DB, s: Settings, trigger: str, notify_on: bool, llm: LLM | None) -> int:
    model = llm or LLM(s.common.llm_url, s.common.llm_key, s.common.llm_model)
    run_id = 0
    try:
        run_id = runs.start(db, trigger)
        model.taste = votes.taste(db, TASTE)  # the cels rated good and bad, for the model's "liked"
        raws, failed, partial, checked = collect(s, db, run_id, to_check(db))
        tried = db.all("SELECT name, count, partial FROM run_sources WHERE run_id = ?", run_id)
        read_ok = {r["name"] for r in tried if r["count"] is not None}
        rate = yen_per_gbp(raws, db.get("yen_per_gbp", None))
        if rate:
            db.put("yen_per_gbp", rate)
        baseline = not db.get("baselined", False)
        # A source added later gets its own quiet first read, as the whole catalogue did.
        families = {family for _, family, _ in search_jobs(s)}
        known = db.get("baselined_sources", None)
        if known is None:
            known = list(FIRST_SOURCES) if not baseline else []
        quiet = families - set(known)
        # Likewise a franchise added later, until each of its own searches has read once.
        known_f = db.get("baselined_franchises", None)
        if known_f is None:
            known_f = list(FIRST_FRANCHISES) if not baseline else []
        quiet_f = (set(FRANCHISES) | DRAWN_KEYS) - set(known_f)
        recheck_dragon_ball(db)  # before ingest, so no relist inherits a rejection it reverses
        got = ingest(db, s, model, raws, rate, baseline, quiet, quiet_f)
        recheck_wrong_show(db)
        backfill(db, model, s, lost=got["lost"])
        reconcile_hidden(db)
        # A source not searched at all (eBay without keys) proves nothing about its listings.
        unsearched = set(ALL_SOURCES) - families
        retire(db, got["seen"], failed | unsearched, partial, checked)
        if pruned := images.prune_large(db, s.img_dir, lost=got["lost"]):
            log.info("deleted the large copy of %d photos of cels long gone", pruned)
        alerts = instant(db, s) if notify_on else []
        if baseline and read_ok:
            db.put("baselined", True)
        # As the whole catalogue always has: a source is baselined by its first sweep with any read.
        done = {family for name, family, _ in search_jobs(s) if name in read_ok} & quiet
        if done or db.get("baselined_sources", None) is None:
            db.put("baselined_sources", sorted(set(known) | done))
        # Only whole reads count: a search stopped at its page cap left listings unseen.
        whole = {r["name"] for r in tried if r["count"] is not None and not r["partial"]}
        names = {name for name, _, _ in search_jobs(s)}
        # Mandarake's two lists hold every franchise's cels and often stop at their cap, so for them
        # a read is enough: requiring a whole one would keep a new franchise quiet for good.
        # Reads add up across sweeps while any franchise is quiet: one failing search a sweep is enough.
        reads = set(db.get(QUIET_READS, [])) | whole | (MANDARAKE_JOBS & read_ok)
        # Nor for drawings: Evangelion's Yahoo search may always stop at its cap, and its drawings would
        # never be news. Kept under a mark, so that a franchise still waits for the whole read.
        reads |= {CUT + name for name in read_ok - whole}

        def was_read(key: str) -> bool:
            need = (franchise_jobs(key) | MANDARAKE_JOBS) & names
            if key in DRAWN_KEYS:
                need = {name for name in need if CUT + name not in reads}
            return need <= reads

        done_f = {k for k in quiet_f if was_read(k)}
        db.put(QUIET_READS, sorted(reads) if quiet_f - done_f else [])
        if done_f or db.get("baselined_franchises", None) is None:
            db.put("baselined_franchises", sorted(set(known_f) | done_f))
        db.run(
            "UPDATE runs SET kept=?, new_cels=?, llm_calls=?, llm_cost=? WHERE id=?",
            got["kept"],
            len(got["new_cels"]),
            model.usage.calls,
            round(model.usage.cost, 4),
            run_id,
        )
        # The alert's words: a search's own error can quote an address.
        why = None if read_ok else f"none of the {len(tried)} searches worked"
        told, sent = s.common if notify_on else None, "; ".join(alerts)
        state = None  # from the searches
        if read_ok and got["lost"]:
            state, why = "partial", f"{runs.count(len(got['lost']))} left out: see the log"
        status = runs.finish(
            db, run_id, state, alerts=sent, error=why, common=told, noun="sweep", sources=WATCH
        )
        log.info(
            "sweep %d %s: %d listings, %d kept, %d new cels, %d LLM calls",
            run_id,
            status,
            len(raws),
            got["kept"],
            len(got["new_cels"]),
            model.usage.calls,
        )
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.exception("sweep %d crashed", run_id)
        if notify_on:  # before the write below, which a full disk would fail
            log.info("crash alert: %s", notify.crashed(db, s.common, e))  # its type, never its text
        why = f"{type(e).__name__}: {e}"[:500]
        runs.finish(db, run_id, status="failed", error=why, noun="sweep")
    return run_id
