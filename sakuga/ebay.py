"""eBay through the Browse API: an app token from client credentials, no user sign-in.

Searched on the UK marketplace, so every price comes back in pounds (converted for sellers
abroad). eBay's search for a franchise and "cel" spreads over many categories; the cels sit in
Animation Art (1529) and Other Animation Merchandise (69528), and a search takes one category,
so each search runs in each of the two (48 searches, in one sweep every two hours: see ``due``).
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from fieldkit import runs

from .db import DB
from .filters import FRANCHISES
from .sources import MORE_PHOTOS, Raw, Results

API = "https://api.ebay.com"
CATEGORIES = ("1529", "69528")


def queries(key: str) -> list[str]:
    """A franchise's searches: as "cel" and "cell", and as genga and douga where drawings are wanted
    (their titles may not say cel)."""
    f = FRANCHISES[key]
    words = ("cel", "cell", "genga", "douga") if f["genga"] else ("cel", "cell")
    return [f"{name} {w}" for name in (f["ebay"], *f.get("ebay_also", ())) for w in words]


QUERIES = [q for key in FRANCHISES for q in queries(key)]
LIMIT = 200  # the most one page holds
MAX_PAGES = 5  # every search here fitted one page on 2026-11-05; more than 1,000 is a partial read
# Without this filter the Browse API returns Buy It Now listings only (checked 2026-11-05).
BUYING = "buyingOptions:{AUCTION|FIXED_PRICE}"
HOURS = 2  # the key allows 5,000 calls a day and another app uses it too


def due(db: DB, run_id: int, timezone: str) -> bool:
    """Whether this sweep searches eBay: the first one since the last even hour does. A sweep cut
    off by a restart may not have stored what it read, so the next one searches again."""
    row = db.one("SELECT started FROM runs WHERE id = ?", run_id)
    t = runs.parse(row["started"]).astimezone(ZoneInfo(timezone))
    slot = t.replace(hour=t.hour - t.hour % HOURS, minute=0, second=0, microsecond=0)
    return not db.one(
        "SELECT 1 FROM runs r JOIN run_sources s ON s.run_id = r.id WHERE r.id != ?"
        " AND s.name LIKE 'ebay:%' AND r.status != 'interrupted' AND r.started >= ? LIMIT 1",
        run_id,
        slot.astimezone(dt.timezone.utc).strftime(runs.FORMAT),
    )


class Client:
    def __init__(self, client_id: str, secret: str, marketplace: str = "EBAY_GB"):
        self.client_id, self.secret, self.marketplace = client_id, secret, marketplace
        self._token, self._expires = "", 0.0
        self.calls = 0  # searches asked for, refused ones and retries included
        self.refused = False  # eBay answered 429: the day's allowance is used up, so ask no more

    def _get_token(self) -> str:
        if self._token and time.time() < self._expires - 300:
            return self._token
        basic = base64.b64encode(f"{self.client_id}:{self.secret}".encode()).decode()
        req = urllib.request.Request(
            f"{API}/identity/v1/oauth2/token",
            data=urllib.parse.urlencode(
                {
                    "grant_type": "client_credentials",
                    "scope": "https://api.ebay.com/oauth/api_scope",
                }
            ).encode(),
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as r:  # nosec B310: fixed eBay endpoint
            d = json.load(r)
        self._token, self._expires = d["access_token"], time.time() + int(d["expires_in"])
        return self._token

    def search(self, q: str, category: str, next_url: str = "") -> dict:
        """One page: the first for q in category, or the page at the previous response's next link."""
        if self.refused:
            raise RuntimeError("not asked: eBay refused an earlier search (429)")
        url = next_url or f"{API}/buy/browse/v1/item_summary/search?" + urllib.parse.urlencode(
            {"q": q, "category_ids": category, "limit": LIMIT, "filter": BUYING}
        )
        if not url.startswith(f"{API}/"):
            raise ValueError("next link outside the eBay API")
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "Authorization": f"Bearer {self._get_token()}",
                    "X-EBAY-C-MARKETPLACE-ID": self.marketplace,
                },
            )
            self.calls += 1
            with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310: fixed eBay endpoint
                return json.load(r)
        except urllib.error.HTTPError as e:
            self.refused = e.code == 429
            raise


def _gbp(price: dict | None) -> float | None:
    if not price or price.get("currency") != "GBP":
        return None
    try:
        return float(price["value"])
    except (KeyError, TypeError, ValueError):
        return None


def _more(it: dict) -> list[str]:
    """The listing's further photos at their largest (the API gives 225px): the LLM reads a seal on
    the 640px copy, a page opens the 1600px one."""
    urls = [i.get("imageUrl", "") for i in it.get("additionalImages") or []]
    return [re.sub(r"/s-l\d+\.", "/s-l1600.", u) for u in urls if u][:MORE_PHOTOS]


def parse(data: dict) -> Results:
    """One search response as listings; complete when the page held every match."""
    out = Results()
    items = data.get("itemSummaries") or []
    for it in items:
        parts = str(it.get("itemId", "")).split("|")
        legacy = parts[1] if len(parts) > 1 else it.get("legacyItemId", "")
        # v1|<listing>|<variation>: variations of one listing can be different cels.
        variation = parts[2] if len(parts) > 2 and parts[2] != "0" else ""
        if not legacy or not it.get("title") or not it.get("itemWebUrl"):
            continue
        options = it.get("buyingOptions") or []
        auction = "AUCTION" in options
        gbp = _gbp(it.get("currentBidPrice") if auction else it.get("price")) or _gbp(
            it.get("price")
        )
        where = (it.get("itemLocation") or {}).get("country", "")
        if auction:
            bids = it.get("bidCount", 0)
            info = f"Auction · {bids} bid{'' if bids == 1 else 's'}"
        else:
            info = "Buy it now" + (" · offers" if "BEST_OFFER" in options else "")
        out.append(
            Raw(
                id=f"ebay:{legacy}" + (f"-{variation}" if variation else ""),
                source="eBay",
                title=it["title"],
                url=it["itemWebUrl"] if variation else it["itemWebUrl"].split("?")[0],
                img_url=(it.get("image") or {}).get("imageUrl", ""),
                gbp=gbp,
                info=f"{info} · from {where}" if where else info,
                auction=auction,
                # Not a cel category: eBay's "cell" search brings phones and CDs, so the title must say it.
                cel_category=False,
                lang="en",
                photos=_more(it),
            )
        )
    out.complete = int(data.get("total", 0)) <= len(items)
    return out


def read(client: Client, q: str, category: str) -> Results:
    """Every page of one search; complete only when all the matches were read."""
    out, next_url = Results(), ""
    for _ in range(MAX_PAGES):
        data = client.search(q, category, next_url)
        out += parse(data)
        next_url = data.get("next") or ""
        if not next_url:  # eBay's own word that this was the last page; total is only an estimate
            out.complete = True
            return out
    out.complete = False
    return out


def job_names(key: str) -> set[str]:
    """The names of a franchise's eBay jobs, as jobs() names them."""
    return {f"ebay:{q}:{cat}" for q in queries(key) for cat in CATEGORIES}


def jobs(client: Client) -> list:
    """(name, family, fn) per search, in the shape sources.jobs uses; fn ignores the browser page."""
    return [
        (f"ebay:{q}:{cat}", "eBay", lambda _page, q=q, cat=cat: read(client, q, cat))
        for q in QUERIES
        for cat in CATEGORIES
    ]
