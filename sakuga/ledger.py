"""Each search is a source of its own in the sweep's ledger, so a site that is down would be named once
per search. Whether a source works is asked of sites instead: one fails in a sweep when none of its
searches there read anything. A single search that keeps failing is on the Runs page only."""

from __future__ import annotations

from fieldkit import health

# What a search's name starts with, and the site it reads.
SITES = {
    "buyee": "Yahoo",
    "buyee-cat": "Yahoo",
    "mercari": "Mercari",
    "mandarake-shop": "Mandarake",
    "mandarake-auction": "Mandarake auction",
    "ebay": "eBay",
}


def site(search: str) -> str:
    return SITES.get(search.split(":")[0], search)


WATCH = health.Watch(shown=site, items=("listing", "listings"))
