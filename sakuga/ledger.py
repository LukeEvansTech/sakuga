"""The sweep's ledger. Each search is a source of its own there, so a site that is down would be named once
per search in the alert for sources failing for days: here the alert is told of sites instead."""

from __future__ import annotations

from typing import Any

from fieldkit.db import DB
from fieldkit.runs import Ledger

# What a search's name starts with, and the site it reads.
SITES = {
    "buyee": "Yahoo",
    "buyee-cat": "Yahoo",
    "mercari": "Mercari",
    "mandarake-shop": "Mandarake",
    "mandarake-auction": "Mandarake auction",
    "ebay": "eBay",
}
_SITE = (
    "CASE substr(s.name, 1, instr(s.name || ':', ':') - 1)"
    + "".join(f" WHEN '{start}' THEN '{site}'" for start, site in SITES.items())
    + " ELSE s.name END"
)


class SiteLedger(Ledger):
    def failures(self, db: DB, run_id: int) -> list[Any]:
        """As fieldkit's, by site: one fails in a run when none of its searches there read anything.
        A single search that keeps failing is on the Runs page only."""
        return db.all(
            f"WITH site AS (SELECT s.run_id, r.started, {_SITE} AS name,"  # nosec B608
            " MAX(s.count IS NOT NULL AND (s.error IS NULL OR s.count > 0)) AS ok"
            " FROM run_sources s JOIN runs r ON r.id = s.run_id GROUP BY s.run_id, 3),"
            " good AS (SELECT name, MAX(started) AS worked FROM site WHERE ok GROUP BY name)"
            " SELECT site.name, site.started, good.worked FROM site LEFT JOIN good USING (name)"
            " WHERE NOT site.ok AND (good.worked IS NULL OR site.started > good.worked)"
            " AND site.name IN (SELECT name FROM site WHERE run_id = ? AND NOT ok)",
            run_id,
        )
