"""The owner's own verdict on a cel: good, bad or none. The page, the email and the phone all
write through ``put``, so there is one rule."""

from __future__ import annotations

import re

from fieldkit import verdict

from .db import DB

WORDS = {v: verdict.WORDS[v][0] for v in verdict.values()}  # good and bad, the library's words
# A new cel's version starts from the clock (sweep.py), not 0: an id freed by a fold can be
# given to another cel, and a write that read the old one must not land on the new one.
NOT_BAD = "vote IS NOT 'bad'"  # SQL: what a list leaves out once a cel is rated bad
# SQL: a cel folded into another (ids: from, into) gives it its verdict, unless it has one
CARRY = (
    "UPDATE cels SET vote = (SELECT vote FROM cels WHERE id = ?1), vote_rev = vote_rev + 1,"
    " voted = (SELECT voted FROM cels WHERE id = ?1)"
    " WHERE id = ?2 AND vote IS NULL AND (SELECT vote FROM cels WHERE id = ?1) IS NOT NULL"
)


class Stale(Exception):
    """The verdict changed since the caller read it; ``current`` is its version now."""

    def __init__(self, current: int):
        super().__init__("stale")
        self.current = current


def put(db: DB, cel_id: int, rating: str, seen: int | None = None) -> tuple[str, int] | None:
    """Set a cel's verdict ("" for none): (what it replaced, the version it left), or None for
    no such cel. Setting what is already there changes nothing, version included. ``Stale``
    when ``seen`` is given and is no longer the version, checked and written in one transaction.
    """
    if rating not in ("", *WORDS):
        raise ValueError("rating must be good, bad or empty")
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT vote, vote_rev FROM cels WHERE id = ? AND rejected = 0", (cel_id,)
        ).fetchone()
        if not row:
            return None
        was, rev = row["vote"] or "", int(row["vote_rev"])
        if seen is not None and seen != rev:
            raise Stale(rev)
        if was != rating:
            rev += 1
            c.execute(
                "UPDATE cels SET vote = ?, vote_rev = ?, voted = datetime('now') WHERE id = ?",
                (rating or None, rev, cel_id),
            )
        return was, rev


EXAMPLES = 20  # rated cels of each kind told to the model, the latest first
# SQL: how well the model thought a cel matched the taste (0 to 3), or NULL before any rating
LIKED = (
    "(SELECT MAX(json_extract(l.verdict, '$.liked')) FROM listings l"
    " WHERE l.cel_id = c.id AND l.ok = 1 AND json_valid(l.verdict))"
)


def taste(db: DB, template: str) -> str:
    """``template`` ({good}, {bad}) filled with the cels rated each way, or "" when there are
    none: what the model is told so it can say how well a new cel matches."""

    rated = db.all(  # one read, so a vote changing meanwhile cannot land a cel in both lists
        "SELECT vote, title_en, kind, notes FROM cels WHERE vote IS NOT NULL"
        " AND rejected = 0 ORDER BY voted DESC, id DESC"
    )

    def lines(rating: str) -> str:
        return "\n".join(
            # the model's own English title and note, one line each, never the seller's title
            f"- {' '.join((r['title_en'] or 'untitled').split())[:90]}"
            f" ({r['kind']}; {' '.join((r['notes'] or '').split())[:120]})"
            for r in [r for r in rated if r["vote"] == rating][:EXAMPLES]
        )

    good, bad = lines("good"), lines("bad")
    if not good and not bad:
        return ""
    said = {"good": good or "- none yet", "bad": bad or "- none yet"}
    return re.sub(r"\{(good|bad)\}", lambda m: said[m[1]], template)  # a title's braces stay text
