"""The owner's own verdict on a cel: good, bad or none. The page, the email and the phone all
write through ``put``, so there is one rule."""

from __future__ import annotations

from fieldkit import verdict

from .db import DB

WORDS = {v: verdict.WORDS[v][0] for v in verdict.values()}  # good and bad, the library's words
# A new cel's version starts from the clock (sweep.py), not 0: an id freed by a fold can be
# given to another cel, and a write that read the old one must not land on the new one.
NOT_BAD = "vote IS NOT 'bad'"  # SQL: what a list leaves out once a cel is rated bad
# SQL: a cel folded into another (ids: from, into, from) gives it its verdict, unless it has one
CARRY = (
    "UPDATE cels SET vote = (SELECT vote FROM cels WHERE id = ?), vote_rev = vote_rev + 1"
    " WHERE id = ? AND vote IS NULL AND (SELECT vote FROM cels WHERE id = ?) IS NOT NULL"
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
                "UPDATE cels SET vote = ?, vote_rev = ? WHERE id = ?", (rating or None, rev, cel_id)
            )
        return was, rev
