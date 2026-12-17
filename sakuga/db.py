"""SQLite storage. One connection per unit of work; WAL lets the web UI read while a sweep writes.

A **listing** is one sighting on one site (a Yahoo auction id, a Mercari item). A **cel** is the
artwork: relists and copies of the same cel on other sites join it, so it is announced once.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from fieldkit import db as fkdb
from fieldkit import runs
from fieldkit.db import add_column, columns

from . import catalog

SCHEMA = runs.SCHEMA + """
CREATE TABLE IF NOT EXISTS cels (
    id INTEGER PRIMARY KEY,
    franchise TEXT NOT NULL,
    kind TEXT NOT NULL,
    title_en TEXT NOT NULL DEFAULT '',
    title_jp TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    image TEXT NOT NULL DEFAULT '',
    phash TEXT NOT NULL DEFAULT '',
    gainax INTEGER NOT NULL DEFAULT 0,
    baseline INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    available INTEGER NOT NULL DEFAULT 1,
    digest_id INTEGER,
    instant_sent TEXT,
    rejected INTEGER NOT NULL DEFAULT 0,
    mailed TEXT
);
CREATE INDEX IF NOT EXISTS cels_first ON cels (first_seen);
CREATE TABLE IF NOT EXISTS listings (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    cel_id INTEGER REFERENCES cels(id),
    title TEXT NOT NULL,
    extra TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    img_url TEXT NOT NULL DEFAULT '',
    image TEXT NOT NULL DEFAULT '',
    phash TEXT NOT NULL DEFAULT '',
    yen INTEGER,
    gbp REAL,
    info TEXT NOT NULL DEFAULT '',
    auction INTEGER NOT NULL DEFAULT 0,
    franchise TEXT NOT NULL,
    kind TEXT NOT NULL,
    verdict TEXT NOT NULL DEFAULT '',
    ok INTEGER NOT NULL DEFAULT 1,
    reason TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    checked TEXT,
    asked TEXT,
    photos TEXT,
    recheck INTEGER NOT NULL DEFAULT 0,
    photos_tried TEXT,
    photos_done INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS listings_cel ON listings (cel_id);
CREATE TABLE IF NOT EXISTS prices (
    listing_id TEXT NOT NULL,
    seen TEXT NOT NULL,
    yen INTEGER,
    PRIMARY KEY (listing_id, seen)
);
CREATE TABLE IF NOT EXISTS same (
    a TEXT NOT NULL,
    b TEXT NOT NULL,
    same INTEGER NOT NULL,
    PRIMARY KEY (a, b)
);
-- The email can carry a different selection from the pushed digest, including none.
CREATE TABLE IF NOT EXISTS mail_editions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created TEXT NOT NULL DEFAULT (datetime('now')),
    selection TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS digests (
    id INTEGER PRIMARY KEY,
    created TEXT NOT NULL,
    cels INTEGER NOT NULL,
    result TEXT NOT NULL
);
"""


def migrate(c: sqlite3.Connection) -> None:
    """Columns added after the first release of the schema, and their backfills."""
    cels = columns(c, "cels")
    add_column(c, "listings", "checked", "TEXT")
    # hidden by a later LLM verdict; kept for its id and history
    add_column(c, "cels", "rejected", "INTEGER NOT NULL DEFAULT 0")
    # Regrouping may move first_seen backwards, and deleting the newest cel frees
    # its row number. A discovery keeps this identity through every merge it survives.
    add_column(c, "cels", "instance", "TEXT")
    c.execute(
        "CREATE TRIGGER IF NOT EXISTS assign_cel_instance AFTER INSERT ON cels"
        " WHEN NEW.instance IS NULL BEGIN"
        " UPDATE cels SET instance = hex(randomblob(16)) WHERE id = NEW.id; END"
    )
    c.execute("UPDATE cels SET instance = hex(randomblob(16)) WHERE instance IS NULL")
    add_column(c, "cels", "vote", "TEXT")  # the owner's verdict: good, bad or none
    add_column(c, "cels", "vote_rev", "INTEGER NOT NULL DEFAULT 0")  # counts its changes
    add_column(c, "cels", "voted", "TEXT")  # when the verdict last changed
    if "mailed" not in cels:  # when the daily email carried it
        # One transaction: the column must never exist without its backfill, or the
        # first email would announce what Pushover already did.
        c.commit()
        c.execute("BEGIN")
        c.execute("ALTER TABLE cels ADD COLUMN mailed TEXT")
        c.execute(
            "UPDATE cels SET mailed = 'before email'"
            " WHERE digest_id IS NOT NULL OR instant_sent IS NOT NULL"
        )
        c.execute("COMMIT")
    add_column(c, "listings", "asked", "TEXT")  # when backfill last asked the LLM
    # Older versions could leave the column in place without its backfill. A marker,
    # committed with the schema change and all rows, also covers those catalogues.
    c.commit()
    c.execute("BEGIN IMMEDIATE")
    if not c.execute("SELECT 1 FROM kv WHERE key = 'auction_ends_v1'").fetchone():
        add_column(c, "listings", "ends", "TEXT")
        rows = c.execute(
            "SELECT id, info, last_seen FROM listings"
            " WHERE active = 1 AND auction = 1 AND ends IS NULL ORDER BY id"
        ).fetchall()
        for r in rows:
            e = catalog.ends(r[1], r[2])
            if e:
                c.execute("UPDATE listings SET ends = ? WHERE id = ?", (e[0], r[0]))
        c.execute("INSERT INTO kv (key, value) VALUES ('auction_ends_v1', 'true')")
    c.commit()
    add_column(c, "listings", "photos", "TEXT")  # further photo files stored so far (JSON)
    add_column(c, "listings", "recheck", "INTEGER NOT NULL DEFAULT 0")  # new photos: ask again
    add_column(c, "listings", "photos_tried", "TEXT")  # item page last opened for photos
    add_column(c, "listings", "photos_done", "INTEGER NOT NULL DEFAULT 0")  # all photos stored
    # Mandarake auctions were stored with the list's 200px thumbnail: once, open every lot again
    if not c.execute("SELECT 1 FROM kv WHERE key = 'mandarake_full_photos'").fetchone():
        c.execute("UPDATE listings SET photos_done = 0 WHERE source = 'Mandarake auction'")
        c.execute("INSERT INTO kv (key, value) VALUES ('mandarake_full_photos', 'true')")
    # franchise from a Yahoo category alone: the LLM must agree
    add_column(c, "listings", "hinted", "INTEGER NOT NULL DEFAULT 0")
    # The app's own counters beside the ledger's columns.
    add_column(c, "runs", "kept", "INTEGER NOT NULL DEFAULT 0")
    add_column(c, "runs", "new_cels", "INTEGER NOT NULL DEFAULT 0")
    add_column(c, "runs", "llm_calls", "INTEGER NOT NULL DEFAULT 0")
    add_column(c, "runs", "llm_cost", "REAL NOT NULL DEFAULT 0")
    add_column(c, "run_sources", "partial", "INTEGER NOT NULL DEFAULT 0")  # hit its page cap


class DB(fkdb.DB):
    def __init__(self, path: Path):
        super().__init__(path, SCHEMA, migrate)
        # A sweep a restart cut off never finishes; mark it so pages stop saying "Sweeping".
        # Taking the lock first leaves a sweep alive in another process alone.
        with runs.only(self):
            pass

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with super().tx() as c:
            c.create_function("ended", 2, catalog.ended)  # a query's rule is the sweep's own
            yield c
