"""Catalogue rules, pure so they can be tested: what to keep, and which cel a listing belongs to."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Callable

from .filters import DRAWINGS, FRANCHISES, GHIBLI
from .images import distance

# pHash Hamming distances, measured on real listing photos (2026-11-05): a relist's re-upload, half
# size or JPEG q50 lands at 0-4; a 5% crop, padding or brightening at 4-30; two different cels of the
# same franchise were never closer than 14. At or under NEAR it is the same cel; up to MAYBE the LLM
# compares the photos. A re-photographed cel is not close in pHash at all, so a near-identical title
# also sends the pair to the LLM.
NEAR = 8
MAYBE = 20
TITLE_SIM = 0.6
MAX_ASKS = 4


@dataclass
class Keep:
    ok: bool
    kind: str
    gainax: bool
    reason: str = ""


def drawing_wanted(franchise: str, named: str, drawing: bool) -> bool:
    """Whether a drawing of this franchise is kept; drawing says the title itself called it one.

    named is the show the LLM saw: any Ghibli cel stands under any Ghibli entry, but a drawing from a
    film whose cels alone are wanted does not.
    """
    wanted = FRANCHISES[franchise]["genga"]
    if wanted != "named":
        return bool(wanted)
    return drawing and bool(FRANCHISES.get(named, {"genga": True})["genga"])


def keep(
    franchise: str,
    regex_kind: str,
    verdict: dict | None,
    hinted: bool = False,
    drawing: bool = False,
) -> Keep:
    """Combine the regex first pass (which already passed) with the LLM's reading of the photo.

    The regex finds the franchise; the LLM may only narrow: another show, a print or Cel Club, a
    reproduction that is neither GAINAX's nor Ghibli's own limited edition, or drawings where the franchise wants cels only
    (or wants those the title names, and it does not: drawing is filters.names_drawing).
    The caller keeps a hinted listing with no verdict out of the catalogue until it gets one.
    """
    gainax = regex_kind == "gainax-limited"
    if not verdict:
        return Keep(True, "cel" if gainax else regex_kind, gainax)
    if reason := wrong_show(franchise, verdict, hinted):
        return Keep(False, verdict.get("kind", ""), False, reason)
    kind = verdict.get("kind", "")
    if verdict.get("cel_club") is True:
        return Keep(False, "print", False, "LLM: Cel Club")
    if verdict.get("ghibli_limited") is True and franchise in GHIBLI and kind != "not_art":
        return Keep(True, "limited", False)
    # The LLM, having seen the photo, decides GAINAX either way: the title pattern is broad.
    gainax = bool(verdict.get("gainax_limited")) and franchise == "eva"
    if kind in ("print", "not_art"):
        return Keep(False, kind, False, f"LLM: {kind.replace('_', ' ')}")
    no_cels = verdict.get("franchise") == "ghibli"  # its films used none
    if (no_cels or "reproduction" in (kind, regex_kind)) and not gainax:
        return Keep(False, kind, False, "LLM: reproduction")
    if kind in DRAWINGS and not drawing_wanted(franchise, verdict.get("franchise") or "", drawing):
        some = FRANCHISES[franchise]["genga"] and not drawing
        why = "the title does not say so" if some else "cels only for this franchise"
        return Keep(False, kind, False, f"LLM: {kind}, {why}")
    if gainax:
        return Keep(True, "cel", True)
    return Keep(True, "cel" if kind == "reproduction" else kind, False)


# The check is the series, never the character: any Dragon Ball cel stands under Broly, Vegeta, Goku or Trunks.
DRAGON_BALL = {"broly", "dragonball"} | {k for k, f in FRANCHISES.items() if f.get("dragonball")}


def wrong_show(franchise: str, verdict: dict, hinted: bool = False) -> str:
    """Why the LLM says this listing is not of its franchise, or "" when it agrees.

    Yahoo sellers stuff titles with every show a voice actor or animator worked on ("エヴァンゲリオン綾波レイ役
    林原めぐみ出演 ... 七つの海のティコ", 2026-11-15), so a franchise named in the title stands only when the LLM,
    having seen the photos, names it too. Any Dragon Ball cel stands under any of its four franchises,
    whichever characters it shows, and any Ghibli film's under any of Ghibli's. A verdict from before
    the field existed has no say on a title match; a hinted franchise (the Yahoo category's alone) needs
    the LLM to name it or another of its family.
    """
    named = verdict.get("franchise") or ""
    if named == franchise or not (named or hinted):
        return ""
    if any({named, franchise} <= family for family in (DRAGON_BALL, GHIBLI)):
        return ""
    label = FRANCHISES[franchise]["label"]
    return (
        f"LLM: not {label}, though filed there"
        if hinted
        else f"LLM: not {label}, whatever the title says"
    )


@dataclass
class Candidate:
    cel_id: int
    phash: str
    franchise: str
    title: str = ""


def _bigrams(t: str) -> set[str]:
    t = re.sub(r"[\s\u3000【】「」()（）・,，、。!！?？★☆♪/／|]+", "", t.lower())
    return {t[i : i + 2] for i in range(len(t) - 1)}


def title_sim(a: str, b: str) -> float:
    """Jaccard similarity of character bigrams: 1.0 for the same title, about 0.2 for two cel listings."""
    x, y = _bigrams(a), _bigrams(b)
    return len(x & y) / len(x | y) if x and y else 0.0


def group(
    phash: str,
    franchise: str,
    candidates: list[Candidate],
    same: Callable[[int], bool | None] | None = None,
    title: str = "",
) -> int | None:
    """The cel this listing shows, or None for a new cel.

    same(cel_id) asks the LLM about a borderline pair and may return None (no LLM, or no answer),
    which counts as different: a duplicate on the Catalogue page is cheaper than a lost new cel.
    """
    pool = [c for c in candidates if c.franchise == franchise]
    scored = sorted((distance(phash, c.phash) if phash else 64, c.cel_id, c.title) for c in pool)
    if scored and scored[0][0] <= NEAR:
        return scored[0][1]
    asks = [cel_id for d, cel_id, _ in scored if NEAR < d <= MAYBE]
    if title:
        asks += [
            cel_id for d, cel_id, t in scored if d > MAYBE and title_sim(title, t) >= TITLE_SIM
        ]
    asks = list(dict.fromkeys(asks))  # one cel may have several known photos
    for cel_id in asks[:MAX_ASKS]:
        if same and same(cel_id):
            return cel_id
    return None


# Buyee's card in Japanese ("残り時間 11時間") or in English ("11 hours", its label already cut)
LEFT = re.compile(r"(?:残り時間\s*|^)(\d+)\s*(日|時間|分|day|hour|min)")
UNIT = {"日": 86400, "時間": 3600, "分": 60, "day": 86400, "hour": 3600, "min": 60}
TS = "%Y-%m-%d %H:%M:%S"


def ends(info: str | None, seen: str) -> tuple[str, str] | None:
    """When an auction ends, from the time left its search row showed at ``seen``: the earliest and
    the latest moment, since the row gives whole days, hours or minutes. None when it shows none."""
    m = LEFT.search(info or "")
    if not m:
        return None
    t, n, unit = dt.datetime.strptime(seen, TS), int(m[1]), UNIT[m[2]]
    return (
        (t + dt.timedelta(seconds=n * unit)).strftime(TS),
        (t + dt.timedelta(seconds=(n + 1) * unit)).strftime(TS),
    )


def ended(info: str | None, earliest: str | None) -> bool:
    """Whether an auction out of the search is past its end: its stored earliest end, the one unit
    its time left rounds by, and an hour over for late bids, which extend it."""
    m = LEFT.search(info or "")
    if not m or not earliest:
        return False
    latest = dt.datetime.strptime(earliest, TS) + dt.timedelta(seconds=UNIT[m[2]] + 3600)
    return latest < dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


# A cel's listings, as SQL, the one every page, alert and email quotes first: the cheapest running one, then an auction past its
# end (it stays until the next sweep, up to twelve hours), then one no longer for sale.
BEST_FIRST = "l.active DESC, l.active AND ended(l.info, l.ends), l.yen IS NULL, l.yen"


def site(source: str) -> str:
    """Where a sighting's link opens: Yahoo's listings open on Buyee."""
    return "Buyee" if source == "Yahoo" else source
