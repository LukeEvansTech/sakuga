"""One sweep: read every source, catalogue what passes, retire what is gone, alert GAINAX cels now.

The daily digest (digest()) is separate: it sends the cels first seen since the last digest. A cel is
announced once in its life however often it is relisted, so a cel listed for years never alerts again.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from pathlib import Path

from fieldkit import delivery, notify, runs

from . import catalog, ebay, filters, images, mail, sources, votes
from .config import Settings
from .db import DB
from .filters import FRANCHISES
from .ledger import SiteLedger
from .llm import LLM, TASTE
from .sources import UA, Raw, jobs, mercari_available, more_photos

log = logging.getLogger(__name__)
# The digest runs on its own scheduler thread: one lock covers choosing, sending and marking, so a
# GAINAX cel cannot go out both instantly and in the digest.
NOTIFY_LOCK = threading.Lock()


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def search_jobs(s: Settings, client: ebay.Client | None = None) -> list:
    """Every search there is: the browser sites, and eBay when its keys are set."""
    if not (s.ebay_client_id and s.ebay_client_secret):
        return jobs()
    return jobs() + ebay.jobs(client or ebay_client(s))


def ebay_client(s: Settings) -> ebay.Client:
    return ebay.Client(s.ebay_client_id, s.ebay_client_secret, s.ebay_marketplace)


def franchise_jobs(key: str) -> set[str]:
    """A franchise's own searches, browser and eBay, by job name."""
    return sources.job_names(key) | ebay.job_names(key)


def collect(
    s: Settings, db: DB, run_id: int, check: list[str] | None = None
) -> tuple[list[Raw], set[str], set[str], dict[str, bool | None]]:
    """Every listing from every search; the families with a failed search and with a partial read
    (neither is retired on absence); and, for each Mercari URL in check, whether it is for sale."""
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
                        time.sleep(5)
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
            for url in check or []:
                try:
                    checked[url] = mercari_available(page, url)
                except Exception:  # pylint: disable=broad-exception-caught
                    checked[url] = None
        finally:
            browser.close()
    return raws, failed, partial, checked


def yen_per_gbp(raws: list[Raw], old: float | None) -> float | None:
    """Buyee prints both currencies on every card; their median ratio is the day's rate."""
    r = sorted(x.yen / x.gbp for x in raws if x.source == "Yahoo" and x.yen and x.gbp)
    return r[len(r) // 2] if r else old


def price_text(yen: int | None, gbp: float | None) -> str:
    if yen:
        return f"¥{yen:,}" + (f" (~£{gbp:,.0f})" if gbp else "")
    return f"£{gbp:,.0f}" if gbp else "price not shown"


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
MAX_HELD = 2000
QUIET_READS = "quiet_reads"  # kv: searches read whole since a franchise was added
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
    for raw in raws:
        raw.photos = raw.photos if raw.source == "eBay" else None
        if raw.id in done:
            continue
        done.add(raw.id)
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
            # Any other hinted one waits for its verdict on the main photo; once stored it joins the queue,
            # so an unanswered one never holds the page budget sweep after sweep.
            todo.append(("", raw))
    pages = 0
    for _, raw in sorted(todo, key=lambda x: x[0]):
        if raw.source in ("Yahoo", "Mandarake auction"):
            if pages >= MAX_PHOTO_PAGES:
                continue
            pages += 1
            db.run("UPDATE listings SET photos_tried = ? WHERE id = ?", now(), raw.id)
        try:
            raw.photos = more_photos(page, raw)
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("photos for %s: %s", raw.id, type(e).__name__)
            raw.photos = None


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
    """Store and catalogue one sweep's listings. Returns counts and the new cel ids.

    quiet holds sources, and quiet_franchises franchises, still on their first read: their new cels
    are baseline, never announced (a franchise added later brings years of listings at once)."""
    t = now()
    seen: set[str] = set()
    kept, new_cels = 0, []
    deferred: dict[str, str] = {}  # listing id -> photo hash
    # Deferred on an earlier quiet read, by id and by photo (a relist under a new id).
    held: dict[str, str] = dict(db.get(QUIET_HELD, []))
    held_ph = [h for h in held.values() if h]
    for raw in raws:
        if raw.id in seen:
            continue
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
            # Back for sale after prune_large took its large copy. shortcut: the main photo only
            # (further photos keep no address) and one try; `sakuga pictures` fetches one that failed.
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
                kept += 1
                db.run("UPDATE cels SET last_seen=?, available=1 WHERE id=?", t, old["cel_id"])
            continue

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
            continue
        seen.add(raw.id)
        image, ph = images.download_main(raw, s.img_dir)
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
            if (
                baseline
                or raw.source in quiet
                or c["franchise"] in quiet_franchises
                or raw.id in held
                or _held_photo(held_ph, ph)
            ):
                deferred[raw.id] = ph or held.get(raw.id, "")  # a failed retry keeps the photo
                if ph:
                    held_ph.append(ph)  # a later listing this sweep may show it too
            continue
        k = catalog.keep(c["franchise"], c["kind"], verdict, c["hinted"])
        if verdict is None and (twin := rejected_twin(db, c["franchise"], ph)):
            # No answer this time, but the same photo was rejected before: a relist of that artwork.
            k = catalog.Keep(False, twin["kind"], False, f"same photo as rejected {twin['id']}")
        cel_id = None
        if k.ok:
            kept += 1
            cands = candidates(db, c["franchise"])
            cel_id = catalog.group(
                ph, c["franchise"], cands, _same_fn(db, llm, s.img_dir, raw.id, image), raw.title
            )
            still = (
                baseline
                or raw.source in quiet
                or c["franchise"] in quiet_franchises
                or raw.id in held
                or _held_photo(held_ph, ph)
            )
            if cel_id is None:
                cel_id = db.run(
                    "INSERT INTO cels (franchise, kind, title_en, title_jp, notes, image, phash, gainax,"
                    " baseline, first_seen, last_seen, vote_rev)"  # from the clock: votes.py
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?, CAST(strftime('%s','now') AS INTEGER))",
                    c["franchise"],
                    k.kind,
                    v.get("title_en", ""),
                    raw.title[:300],
                    _notes(v),
                    image,
                    ph,
                    int(k.gainax),
                    int(still),
                    t,
                    t,
                )
                if not still:
                    new_cels.append(cel_id)
            else:
                # An accepted listing joining a cel hidden on a second look brings it back, as it now reads.
                db.run(
                    "UPDATE cels SET last_seen=?, available=1,"
                    " kind = CASE WHEN rejected THEN ? ELSE kind END,"
                    " gainax = CASE WHEN rejected THEN ? ELSE gainax END, rejected=0 WHERE id=?",
                    t,
                    k.kind,
                    int(k.gainax),
                    cel_id,
                )
                if image:
                    db.run(
                        "UPDATE cels SET image=?, phash=? WHERE id=? AND image=''",
                        image,
                        ph,
                        cel_id,
                    )
        db.run(
            "INSERT INTO listings (id, source, cel_id, title, extra, url, img_url, image, phash, yen, gbp,"
            " info, auction, franchise, kind, verdict, ok, reason, first_seen, last_seen, photos,"
            " photos_done, recheck, hinted, ends)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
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
            _json(verdict),
            int(k.ok),
            k.reason,
            t,
            t,
            json.dumps(more),
            int(settled and raw.full in ("", raw.img_url)),  # 0: the missing are tried again
            int(
                bool(more) and not image
            ),  # withheld for want of the main photo: asked once it comes
            int(c["hinted"]),
            (catalog.ends(raw.info, raw.at) or (None,))[0],
        )
        if yen:
            db.run(
                "INSERT OR IGNORE INTO prices (listing_id, seen, yen) VALUES (?,?,?)",
                raw.id,
                t,
                yen,
            )
        # Held until stored (seen and not deferred again), then forgotten.
    stored = seen - set(deferred)
    still_held = {i: h for i, h in held.items() if i not in stored} | deferred
    db.put(QUIET_HELD, sorted(still_held.items())[-MAX_HELD:])
    return {"seen": seen, "kept": kept, "new_cels": new_cels}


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


def backfill(db: DB, llm: LLM, s: Settings, limit: int = MAX_BACKFILL) -> int:
    """Ask the LLM again about kept listings it never answered for (a timeout, a cut-off reply),
    or whose further photos arrived after its verdict.

    The verdict counts as it would have on first sight: a Cel Club cel, print or drawing leaves the
    catalogue (its cel is hidden if nothing else holds it), and kind and GAINAX follow the LLM. Returns the number answered.
    """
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
    answered = 0
    for r in rows:
        db.run("UPDATE listings SET asked = ? WHERE id = ?", now(), r["id"])
        more = json.loads(r["photos"]) if r["photos"] else []
        verdict = llm.classify(
            r["title"],
            r["extra"],
            price_text(r["yen"], r["gbp"]),
            [s.img_dir / f for f in [r["image"], *more]],
        )
        if not verdict:
            continue
        answered += 1
        k = catalog.keep(r["franchise"], filters.stored_kind(r), verdict, bool(r["hinted"]))
        # One transaction per listing: an interruption leaves the listing and its cel consistent.
        with NOTIFY_LOCK, db.tx() as con:
            if not k.ok:
                con.execute(
                    "UPDATE listings SET verdict=?, ok=0, reason=?, kind=?, recheck=0 WHERE id=?",
                    (_json(verdict), k.reason, k.kind, r["id"]),
                )
                # Hidden, not deleted: its id stays out of reuse (alert links), and relists still match it.
                con.execute(
                    "UPDATE cels SET rejected = 1 WHERE id = ? AND NOT EXISTS"
                    " (SELECT 1 FROM listings WHERE cel_id = cels.id AND ok = 1)",
                    (r["cel_id"],),
                )
                log.info("listing %s dropped on a second look: %s", r["id"], k.reason)
                continue
            con.execute(
                "UPDATE listings SET verdict=?, kind=?, recheck=0, ok=1, reason='' WHERE id=?",
                (_json(verdict), k.kind, r["id"]),
            )
            con.execute(
                "UPDATE cels SET title_en = CASE WHEN title_en = '' THEN ? ELSE title_en END,"
                " notes = CASE WHEN notes = '' THEN ? ELSE notes END,"
                " kind = ?, gainax = ? WHERE id = ?",
                (
                    verdict.get("title_en", ""),
                    _notes(verdict),
                    k.kind,
                    int(k.gainax),  # the LLM decides GAINAX either way, as on first sight
                    r["cel_id"],
                ),
            )
    return answered


def candidates(db: DB, franchise: str, exclude: int = 0) -> list[catalog.Candidate]:
    """Every known photo of every cel in the franchise: each cel's own, and each of its listings'
    (a relist may reuse any photo the cel was ever shown with, under any title)."""
    keys = filters.scope(franchise)  # Dragon Ball's four share their cels, Ghibli's too
    marks = ",".join("?" * len(keys))
    rows = db.all(
        f"SELECT id AS cel, phash, title_jp AS title FROM cels WHERE franchise IN ({marks})"
        " AND id != ? UNION ALL SELECT cel_id, phash, title FROM listings"
        f" WHERE franchise IN ({marks}) AND ok = 1 AND cel_id IS NOT NULL AND cel_id != ?"
        " AND phash != ''",
        *keys,
        exclude,
        *keys,
        exclude,
    )
    return [catalog.Candidate(r["cel"], r["phash"], franchise, r["title"]) for r in rows]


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
            candidates(db, cel["franchise"], cel_id),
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


def _json(v) -> str:
    return json.dumps(v, ensure_ascii=False) if v else ""


def _notes(v: dict) -> str:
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
            f"cel/{cel_id}/{cel['first_seen']}",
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
    return out


def run(
    db: DB, s: Settings, trigger: str = "schedule", notify_on: bool = True, llm: LLM | None = None
) -> int:
    """One sweep. Returns the run id, or 0 when another sweep is already running."""
    with runs.only(db) as mine:  # a file lock: holds against a command run by hand too
        if not mine:
            log.info("sweep already running; skipped")
            return 0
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
        quiet_f = set(FRANCHISES) - set(known_f)
        recheck_dragon_ball(db)  # before ingest, so no relist inherits a rejection it reverses
        got = ingest(db, s, model, raws, rate, baseline, quiet, quiet_f)
        recheck_wrong_show(db)
        backfill(db, model, s)
        reconcile_hidden(db)
        # A source not searched at all (eBay without keys) proves nothing about its listings.
        unsearched = set(ALL_SOURCES) - families
        retire(db, got["seen"], failed | unsearched, partial, checked)
        if pruned := images.prune_large(db, s.img_dir):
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
        done_f = {k for k in quiet_f if ((franchise_jobs(k) | MANDARAKE_JOBS) & names) <= reads}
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
        status = SiteLedger().finish(db, run_id, alerts=sent, error=why, common=told, noun="sweep")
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
    push = (
        notify.send(
            s.common.apprise_urls,
            title,
            body,
            s.common.link("/today"),
            button,
            notify.QUIET,  # a digest is quiet, as every app's is
            db=db,
            common=s.common,
        )
        if notify_on
        else "off"
    )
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
        did = db.run(
            "INSERT INTO digests (created, cels, result) VALUES (?,?,?)",
            now(),
            len(done),
            f"push {push}, email {email}",
        )
        with db.tx() as con:
            con.executemany(
                "UPDATE cels SET digest_id = ? WHERE id = ? AND digest_id IS NULL",
                [(did, i) for i in sorted(done)],
            )
    log.info("digest of %d cels: %s", n, r)
    return r
