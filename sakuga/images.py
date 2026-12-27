"""Listing photos: download once, keep a 640px copy on the volume (and a 1600px `-l` copy when the
source is larger, until the cel is no longer for sale and GONE_DAYS unseen), and a perceptual hash
for grouping.

Marketplace image URLs expire with the listing and some refuse hotlinking, so the pages serve the
local copy. The pHash (DCT of a 32x32 greyscale, top-left 8x8 against its median) survives the
resizing, recompression and small crops a relist goes through; a different cel of the same character
lands far away (measured on real relists in tests/test_catalog.py).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image

log = logging.getLogger(__name__)
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0 Safari/537.36"
)
MAX_SIDE = 640
LARGE_SIDE = 1600  # the `-l` copy a page opens when a picture is clicked
# A cel no longer for sale and last seen this long ago loses its `-l` copies. Counted from the last
# sighting, not from retiring: a source that retires only after days unseen has waited already.
GONE_DAYS = 365
# A listing whose photos keep their `-l` copy: for sale, or its cel seen only lately.
KEPT = (
    "(l.active = 1 OR EXISTS (SELECT 1 FROM cels c WHERE c.id = l.cel_id"
    " AND (c.available = 1 OR c.last_seen >= ?)))"
)


def _dct_matrix(n: int) -> np.ndarray:
    k = np.arange(n)
    m = np.cos(np.pi * (2 * k[None, :] + 1) * k[:, None] / (2 * n))
    m[0] *= 1 / np.sqrt(2)
    return m * np.sqrt(2 / n)


_D32 = _dct_matrix(32)


def phash(img: Image.Image) -> str:
    """64-bit perceptual hash as 16 hex characters."""
    g = np.asarray(img.convert("L").resize((32, 32), Image.Resampling.LANCZOS), dtype=np.float64)
    low = (_D32 @ g @ _D32.T)[:8, :8].flatten()
    bits = low[1:] > np.median(low[1:])  # the DC term carries brightness, not structure
    bits = np.concatenate([[low[0] > 0], bits])
    return f"{int(''.join('1' if b else '0' for b in bits), 2):016x}"


def distance(a: str, b: str) -> int:
    """Hamming distance between two hashes; 64 when either is missing."""
    if not a or not b:
        return 64
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def fetch(url: str, referer: str = "") -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": referer or url})
    for last in (False, True):
        try:
            with urllib.request.urlopen(
                req, timeout=30
            ) as r:  # nosec B310: marketplace image URLs only
                return r.read(8_000_000)
        except OSError as e:
            # once more, as the next sweep is after the email: a cel with no photo matches no relist
            if last or getattr(e, "code", 500) < 500:
                raise
            time.sleep(2)
    raise AssertionError("unreachable")


def larger(url: str) -> str:
    """The same photo at a larger size where its address names the size; else the address as given."""
    url = re.sub(r"^(https://i\.ebayimg\.com/.*/s-l)\d+\.", r"\g<1>1600.", url)
    url = re.sub(r"^(https://assets\.mercari-shops-static\.com/-/)small/", r"\g<1>large/", url)
    url = re.sub(r"^(https://img\.mandarake\.co\.jp/(?:web)?shopimg/.*/)s_", r"\g<1>", url)
    m = re.match(r"https://static\.mercdn\.net/thumb/item/webp/([^/?]+)\.jpg", url)
    return f"https://static.mercdn.net/item/detail/orig/photos/{m[1]}.jpg" if m else url


def fetch_larger(url: str, referer: str = "") -> bytes:
    """The larger address first; on any failure the address as given, whose error is the one raised."""
    big = larger(url)
    if big != url:
        try:
            raw = fetch(big, referer)
            _open(raw)  # one that does not decode is a failure too
            return raw
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.info("image %s: %s, using the size given", big[:120], type(e).__name__)
    return fetch(url, referer)


def large_name(name: str) -> str:
    return name.removesuffix(".jpg") + "-l.jpg"


def full(img_dir: Path, name: str) -> str:
    """The best copy kept of a photo: its `-l` one when there is one, else itself."""
    big = large_name(name)
    return big if (img_dir / big).exists() else name


def _save(img: Image.Image, path: Path, quality: int = 85) -> None:
    if not path.exists():
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")  # the sweep and a back-fill may race
        # Pillow would copy the source image's comment; no page reads it
        img.save(tmp, "JPEG", quality=quality, comment=b"")
        tmp.replace(path)


def _open(raw: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(raw))
    img.load()
    return img.convert("RGB")


def save_large(img: Image.Image, path: Path) -> bool:
    """Write the `-l` copy (longest side 1600px) when the photo is larger than the 640px one."""
    if max(img.size) <= MAX_SIDE:
        return False
    big = img.copy()
    big.thumbnail((LARGE_SIDE, LARGE_SIDE))
    _save(big, path, 95)
    return True


def store(raw: bytes, img_dir: Path) -> tuple[str, str]:
    """Save a JPEG copy (longest side 640px), and the `-l` copy when larger; returns (file name, phash)."""
    img = _open(raw)
    h = phash(img)
    name = hashlib.sha256(raw).hexdigest()[:24] + ".jpg"
    save_large(img, img_dir / large_name(name))
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    _save(img, img_dir / name)
    return name, h


def download(url: str, img_dir: Path, referer: str = "") -> tuple[str, str]:
    """(file, phash), or ('', '') when the photo cannot be fetched: the listing is kept either way."""
    if not url:
        return "", ""
    try:
        return store(fetch_larger(url, referer), img_dir)
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warning("image %s: %s", url[:120], type(e).__name__)
        return "", ""


def download_main(raw, img_dir: Path) -> tuple[str, str]:
    """A listing's main photo at its full size, else as its search page shows it, so the cel is never
    without one to be grouped by. ``raw.img_url`` is left as the address that was used."""
    if raw.full:
        got = download(raw.full, img_dir, raw.url)
        if got[0]:
            raw.img_url = raw.full
            return got
    return download(raw.img_url, img_dir, raw.url)


def download_more(url: str, img_dir: Path, referer: str = "", guessed: bool = False) -> str | None:
    """A further photo's file; '' when the site says there is no such photo, None when it could not
    be fetched this time (worth another try). A guessed URL (Mercari's photo 3) answers 403 when
    the listing has fewer photos; elsewhere a 403 may be a passing block, so it is tried again."""
    try:
        return store(fetch_larger(url, referer), img_dir)[0]
    except urllib.error.HTTPError as e:
        if e.code in (404, 410) or (guessed and e.code == 403):
            return ""
        log.warning("image %s: HTTP %s", url[:120], e.code)
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warning("image %s: %s", url[:120], type(e).__name__)
    return None


def _gone_since() -> str:
    t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=GONE_DAYS)
    return t.strftime("%Y-%m-%d %H:%M:%S")


def prune_large(db, img_dir: Path, lost: set[str] | None = None) -> int:
    """Delete the `-l` copy of every photo no kept listing shows: the cel is no longer for sale and
    was last seen GONE_DAYS ago. The 640px copy stays, as grouping, the LLM and the pages read it.
    """
    keep: set[str] = set()
    unreadable: set[str] = set()
    for r in db.all(
        f"SELECT id, image, photos FROM listings l WHERE {KEPT}", _gone_since()
    ):  # nosec B608
        keep.add(r["image"])
        try:
            photos = json.loads(r["photos"] or "[]")
            if not isinstance(photos, list) or not all(isinstance(p, str) for p in photos):
                raise ValueError("expected photo names")
            keep.update(photos)
        except (ValueError, TypeError, RecursionError):
            log.warning("listing %s: could not read the photo list", r["id"])
            unreadable.add(r["id"])
    if unreadable:  # Until every name is known, any large copy may still be needed.
        if lost is not None:
            lost.update(unreadable)
        return 0
    gone = [p for p in img_dir.glob("*-l.jpg") if p.name.replace("-l.jpg", ".jpg") not in keep]
    for p in gone:
        p.unlink(missing_ok=True)
    return len(gone)


def fetch_large(url: str, path: Path, referer: str = "") -> str:
    """Fetch a stored photo again for its `-l` copy at `path`; says how it went, in backfill's words."""
    try:
        img = _open(fetch_larger(url, referer))
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warning("image %s: %s", url[:120], type(e).__name__)
        return "could not fetch"
    return "written" if save_large(img, path) else "source no bigger"


def _side(path: Path) -> int:
    """A stored photo's longest side; 0 when there is no readable file."""
    try:
        with Image.open(path) as img:
            return max(img.size)
    except OSError:
        return 0


def replace(db, listing: str, url: str, img_dir: Path, referer: str = "") -> str:
    """Put the photo at `url` in place of a listing's main photo, and of its cel's when that shows the
    same one, when it is larger; says how it went, in backfill's words. The old file stays."""
    row = db.one("SELECT image, cel_id FROM listings WHERE id = ?", listing)
    old = row["image"]
    try:
        raw = fetch_larger(url, referer)
        if max(_open(raw).size) <= _side(img_dir / full(img_dir, old)):
            return "source no bigger"
        name, ph = store(raw, img_dir)
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warning("image %s: %s", url[:120], type(e).__name__)
        return "could not fetch"
    with db.tx() as c:
        c.execute(
            "UPDATE listings SET image = ?, phash = ?, img_url = ?, recheck = MAX(recheck, ok) WHERE id = ?",
            (name, ph, url, listing),
        )
        c.execute(
            "UPDATE cels SET image = ?, phash = ? WHERE id = ? AND image = ?",
            (name, ph, row["cel_id"], old),
        )
        # what the model said of the thumbnail: it is asked again, of a photo it can read
        c.execute("DELETE FROM same WHERE a = ? OR b = ?", (listing, str(row["cel_id"])))
    return "written"


def backfill(db, img_dir: Path, limit: int | None = None, dry_run: bool = False) -> dict[str, int]:
    """Write the `-l` copy beside each stored main photo that has none, newest listings first. Only
    files are written: names, hashes and rows stay. Further photos keep no source address, so only
    main photos are done, and only those prune_large would keep. Safe beside a running sweep and to
    run again."""
    counts = {"written": 0, "already large": 0, "source no bigger": 0, "could not fetch": 0}
    done: set[str] = set()
    fetched = 0
    rows = db.all(
        "SELECT image, img_url, url FROM listings l WHERE image != '' AND img_url != ''"
        f" AND {KEPT} ORDER BY first_seen DESC",  # nosec B608
        _gone_since(),
    )
    for r in rows:
        if r["image"] in done:
            continue
        done.add(r["image"])
        path = img_dir / large_name(r["image"])
        if path.exists():
            counts["already large"] += 1
            continue
        if limit is not None and fetched >= limit:
            break
        fetched += 1
        if dry_run:
            counts["would fetch"] = counts.get("would fetch", 0) + 1
            continue
        if fetched > 1:
            time.sleep(0.5)
        counts[fetch_large(r["img_url"], path, r["url"])] += 1
    return counts
