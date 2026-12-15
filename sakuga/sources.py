"""Marketplace readers. Each returns a list of raw listings, or raises when the page did not load.

All four work from headless Chromium outside Japan (checked 2026-11-05):
- Yahoo Auctions through Buyee, inside Yahoo's セル画 category (2084005356). Yahoo itself refuses UK
  and EEA visitors. The card text is Google-translated, so the Japanese title is the image's alt.
- Mercari (keyword search, newest first; no cel category, so the filter does the work). Prices
  show in the visitor's currency, GBP from the UK.
- Mandarake shop, cel category 0701. A fresh browser is sent to the splash page until it has the
  `tr_mndrk_user` cookie, which the shop's front page sets.
- Mandarake auctions, category anime_cel. Their keyword search returns nothing, so the whole
  section (493 lots on 2026-12-15) is read page by page and filtered here.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable

from .filters import FRANCHISES, gbp_of, yen_of

log = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0 Safari/537.36"
)

# One entry per item link: the largest ancestor that holds links to that item only.
CARDS_JS = r"""([sel, idre]) => {
  const re = new RegExp(idre); const out = {};
  for (const a of document.querySelectorAll(sel)) {
    if (a.closest('.slick-slide')) continue;
    const m = (a.getAttribute('href') || '').match(re); if (!m) continue;
    const id = m[1]; let n = a;
    while (n.parentElement && [...n.parentElement.querySelectorAll(sel)]
        .every(x => (x.getAttribute('href')||'').match(re)?.[1] === id)) n = n.parentElement;
    const img = n.querySelector('img');
    const text = n.innerText.replace(/\s+/g, ' ').trim();
    if (!out[id] || text.length > out[id].text.length)
      out[id] = {id, href: a.href, text, alt: img ? (img.getAttribute('alt') || '') : '',
                 img: img ? (img.currentSrc || img.src || img.getAttribute('data-src') || '') : ''};
  }
  return Object.values(out);
}"""


PAGE_CAP = 240  # both Mandarake lists show at most this many; a full page may be cut short
AUCTION_PAGES = 6  # pages of Mandarake auction lots read per sweep; more is a partial read


class Results(list):
    """A search's listings; complete is False when the page may not hold every listing."""

    complete = True


@dataclass
class Raw:
    """One listing as a site shows it."""

    id: str
    source: str
    title: str
    url: str
    img_url: str = ""
    extra: str = ""
    yen: int | None = None
    gbp: float | None = None
    info: str = ""
    auction: bool = False
    cel_category: bool = False
    lang: str = "ja"  # "en" where the title is English (eBay)
    # when its row was read, which a time left counts from: a sweep stores it minutes later
    at: str = field(
        default_factory=lambda: dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        compare=False,
    )
    photos: list[str] | None = None  # the listing's further photos; None until gathered
    full: str = ""  # the main photo's full size, where the item page alone names it
    hint: str = ""  # the franchise of the Yahoo category it was found in
    meta: dict = field(default_factory=dict)


def _load(page, url: str, wait_sel: str, settle: int = 2500, required: bool = True) -> None:
    """Open a results page. With required, no result cards is a failed load, never an empty search:
    every search here returns listings, and a failure must not retire live ones."""
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_selector(wait_sel, timeout=20000)
    except Exception as e:  # pylint: disable=broad-exception-caught
        if required:
            raise RuntimeError(f"no results on {page.title()[:60]!r}") from e
    page.wait_for_timeout(settle)


def _scroll_to_bottom(page, rounds: int = 60) -> None:
    """Mercari renders 120 cards but fills in their links only once scrolled into view, so scroll
    one viewport at a time (a bigger jump skips cards) until the bottom, then let them settle."""
    step = int(page.viewport_size["height"] * 0.8) if page.viewport_size else 700
    for _ in range(rounds):
        at_bottom = page.evaluate("() => innerHeight + scrollY >= document.body.scrollHeight - 2")
        if at_bottom:
            break
        page.mouse.wheel(0, step)
        page.wait_for_timeout(250)
    page.wait_for_timeout(800)


CEL_CATEGORY = "2084005356"  # Yahoo's セル画
BUYEE_PAGE = 100  # cards on one Buyee results page
BUYEE_PAGES = 5  # pages read per search; more is a partial read
NOT_FOUND = ".bidNotfound_middle"  # Buyee's no-results panel (checked 2026-11-08)
MERCARI_EMPTY = '[data-testid="item-grid-empty-state"]'  # "出品された商品がありません" (2026-11-08)


def _buyee_page(page, url: str) -> list[dict]:
    """One results page's cards. Buyee's own "商品が見つかりませんでした" panel is an empty search
    (Bebop's category holds four, and may hold none); a page with neither is a failed load."""
    _load(page, url, f"li.itemCard, {NOT_FOUND}")
    if "Buyee" not in page.title():
        raise RuntimeError(f"not a Buyee page: {page.title()[:80]!r}")
    if not page.query_selector("li.itemCard"):
        return []
    return page.evaluate("""() => [...document.querySelectorAll('li.itemCard')].map(li => {
      const a = li.querySelector('.itemCard__itemName a'); const img = li.querySelector('img');
      return {href: a && a.href, jp: img ? (img.getAttribute('alt') || '') : '', en: a ? a.innerText.trim() : '',
              img: img ? (img.getAttribute('data-src') || img.src || '') : '',
              price: (li.querySelector('.g-price')||{}).textContent || '',
              fx: (li.querySelector('.g-priceFx')||{}).textContent || '',
              info: [...li.querySelectorAll('.itemCard__infoItem')]
                .map(x => x.textContent.trim().replace(/\\s+/g,' ')).join(' · ')}})""")


def buyee_rows(rows: list[dict], hint: str = "") -> list[Raw]:
    """Buyee result cards as listings; hint is the franchise a category search implies."""
    out = []
    for r in rows:
        if not r["href"]:
            continue
        m = re.search(r"/([A-Za-z0-9]+)(?:\?|$)", r["href"])  # last path segment: the Yahoo id
        info = re.sub(r"Time Remaining\s*", "", r["info"]).replace("Number of Bids", "bids")
        out.append(
            Raw(
                id="yahoo:" + (m.group(1) if m else r["href"]),
                source="Yahoo",
                title=r["jp"],
                extra=r["en"],
                url=r["href"].split("?")[0],
                img_url=r["img"],
                yen=yen_of(r["price"]),
                gbp=gbp_of(r["fx"]),
                info=info.strip(" ·"),
                auction=True,
                cel_category=True,
                hint=hint,
            )
        )
    return out


def buyee(page, q: str = "", category: str = CEL_CATEGORY, hint: str = "") -> Results:
    """A keyword search inside セル画, or (no q) one franchise's sub-category, every page of it.

    Searches past one page (悟空 holds 137) are read page by page; past BUYEE_PAGES the read is partial.
    """
    path = f"query/{urllib.parse.quote(q)}/category/{category}" if q else f"category/{category}"
    out = Results()
    for n in range(1, BUYEE_PAGES + 1):
        rows = _buyee_page(page, f"https://buyee.jp/item/search/{path}?sort=end&order=d&page={n}")
        got = buyee_rows(rows, hint)
        if rows and not got:
            raise RuntimeError("Buyee cards held no readable item links")
        out += got
        if len(rows) < BUYEE_PAGE:
            return out
    out.complete = False
    return out


def mercari(page, q: str) -> list[Raw]:
    url = (
        f"https://jp.mercari.com/search?keyword={urllib.parse.quote(q)}"
        "&status=on_sale&sort=created_time&order=desc"
    )
    _load(page, url, f'li[data-testid="item-cell"], {MERCARI_EMPTY}')
    if not page.query_selector('li[data-testid="item-cell"]'):
        return []  # Mercari's own empty-grid notice: an empty search, not a failed load
    _scroll_to_bottom(page)
    rows = page.evaluate("""() => [...document.querySelectorAll('li[data-testid="item-cell"]')]
      .map(li => { const a = li.querySelector('a'); const img = li.querySelector('img');
        return {href: a && a.href, text: li.innerText, alt: img ? (img.getAttribute('alt') || '') : '',
                img: img ? (img.currentSrc || img.src || '') : ''}})""")
    if not any(r["href"] for r in rows):
        raise RuntimeError(f"no Mercari items read ({page.title()[:60]!r})")
    out = []
    for r in rows:
        if not r["href"]:
            continue
        parts = [p.strip() for p in r["text"].split("\n") if p.strip()]
        title = parts[-1] if parts else re.sub(r"のサムネイル$", "", r["alt"])
        out.append(
            Raw(
                id="mercari:" + r["href"].rstrip("/").split("/")[-1],
                source="Mercari",
                title=title,
                url=r["href"].split("?")[0],
                img_url=r["img"],
                yen=yen_of(r["text"]),
                gbp=gbp_of(r["text"].replace("\n", " ")),
                info="fixed price",
            )
        )
    return out


def mandarake_shop(page) -> list[Raw]:
    page.goto(
        "https://order.mandarake.co.jp/order/?lang=ja", wait_until="domcontentloaded", timeout=60000
    )
    _load(
        page,
        "https://order.mandarake.co.jp/order/listPage/list?categoryCode=0701&soldOut=1"
        "&sort=arrival&sortOrder=1&dispCount=240",
        "div.thum",
    )
    rows = page.evaluate(CARDS_JS, ["a[href*='itemCode=']", r"itemCode=(\d+)"])
    if not rows:
        raise RuntimeError(f"no Mandarake shop items (page {page.url[:80]})")
    out = Results()
    out.complete = len(rows) < PAGE_CAP
    for r in rows:
        m = re.search(r"([\d,]+)円\s*\(税込\s*([\d,]+)円\)", r["text"])
        yen = int(m.group(2).replace(",", "")) if m else yen_of(r["text"])
        out.append(
            Raw(
                id="mandarake:" + r["id"],
                source="Mandarake",
                title=r["text"],
                extra=r["alt"],
                url=f"https://order.mandarake.co.jp/order/detailPage/item?itemCode={r['id']}",
                img_url=r["img"],
                yen=yen,
                info="shop" + (" (stock to confirm)" if "在庫確認" in r["text"] else ""),
                cel_category=True,
            )
        )
    return out


def _auction_option(page, name: str, key: str, value: int) -> None:
    """Change the auction list's page size or page number (counted from 0), as its own links do."""
    with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
        page.evaluate(f"setSearchOption('{name}', '{key}', {value})")
    page.wait_for_selector("a[id^=goItemInfo]", timeout=20000)
    page.wait_for_timeout(2000)


def _auction_cards(page) -> list[dict]:
    return page.evaluate(CARDS_JS, ["a[href*='itemInfoJa.html?index=']", r"index=(\d+)"])


def _auction_total(page) -> float:
    """How many lots the list says it holds; without end when it does not say."""
    m = re.search(r"検索結果\s*([\d,]+)\s*件", page.inner_text("body"))
    return int(m.group(1).replace(",", "")) if m else float("inf")


def mandarake_auction(page) -> list[Raw]:
    _load(
        page,
        "https://ekizo.mandarake.co.jp/auction/item/itemsListJa.html?category=anime_cel",
        "a[id^=goItemInfo]",
    )
    found: dict[str, dict] = {}
    whole = False
    try:
        _auction_option(page, "doSetListCount", "listCount", PAGE_CAP)
        for n in range(1, AUCTION_PAGES + 1):
            found |= {r["id"]: r for r in _auction_cards(page)}
            # a lot that ends mid-read shifts the rest up a page: only a full count is a whole read
            whole = len(found) >= _auction_total(page)
            if whole or n == AUCTION_PAGES:
                break
            _auction_option(page, "doSetSearchListIndex", "searchListIndex", n)
    except Exception as e:  # pylint: disable=broad-exception-caught
        # what was read still counts, but is not the whole section
        log.warning("Mandarake auction stopped at %d lots: %s", len(found), type(e).__name__)
    rows = list((found or {r["id"]: r for r in _auction_cards(page)}).values())
    if not rows:
        raise RuntimeError("no Mandarake auction lots")
    out = Results()
    out.complete = whole
    for r in rows:
        m = re.search(r"\[\d+\]\s*(.+?)\s*\|?\s*Watch", r["text"])
        left = re.search(r"(ライブ開始まで|残り)\s*([\d日時間分秒]+)", r["text"])
        out.append(
            Raw(
                id="ekizo:" + r["id"],
                source="Mandarake auction",
                title=m.group(1) if m else r["text"][:160],
                url=f"https://ekizo.mandarake.co.jp/auction/item/itemInfoJa.html?index={r['id']}",
                img_url=r["img"],
                yen=yen_of(r["text"]),
                info=left.group(0) if left else "auction",
                auction=True,
                cel_category=True,
            )
        )
    return out


def mercari_available(page, url: str) -> bool | None:
    """Whether a Mercari item is still for sale: True, False, or None when the page did not say.

    The item page's buy box reads 今すぐBuyeeで購入 while it is for sale and "See more items!" once
    sold; a removed item answers HTTP 404 with 見つかりません (all checked 2026-11-05). Anything else
    (an error, a bot check) is inconclusive, never proof of removal.
    """
    resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
    if resp is not None and resp.status == 404:
        page.wait_for_timeout(1500)
        return False if "見つかりません" in page.content() else None
    try:
        page.wait_for_selector('[data-testid="checkout-button-container"]', timeout=15000)
    except Exception:  # pylint: disable=broad-exception-caught
        return None
    text = page.inner_text('[data-testid="checkout-button-container"]')
    if "購入" in text:
        return True
    if "See more items" in text or "売り切れ" in text:
        return False
    return None


MORE_PHOTOS = 2  # photos beyond the main one that the LLM sees: a Cel Club seal is rarely the first


def more_photos(page, raw: Raw) -> list[str] | None:
    """URLs of the listing's photos after the main one (at most MORE_PHOTOS), or None when the item
    page did not say. The Mandarake shop answers [] (its main photo only). A Mandarake auction's list
    shows 200px thumbnails under numbers of their own: its lot page names the full photos, so
    ``raw.full`` is set to the first of them."""
    if raw.source == "eBay":
        return raw.photos  # in the search results already
    if raw.source == "Mercari":
        m = re.fullmatch(r"mercari:(m\d+)", raw.id)  # Mercari Shops items use other photo URLs
        if not m:
            return []
        base = "https://static.mercdn.net/item/detail/orig/photos/"
        return [f"{base}{m.group(1)}_{n}.jpg" for n in range(2, 2 + MORE_PHOTOS)]
    if raw.source == "Yahoo":  # Yahoo refuses UK visitors; Buyee's item page shows the gallery
        page.goto(raw.url, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_selector("a.js-smartPhoto", timeout=15000)
        except Exception:  # pylint: disable=broad-exception-caught
            return None
        urls = page.eval_on_selector_all("a.js-smartPhoto", "els => els.map(a => a.href)")
        seen = list(dict.fromkeys(u for u in urls if u))
        return seen[1 : 1 + MORE_PHOTOS]  # the first is the main photo
    if raw.source == "Mandarake auction":
        page.goto(raw.url, wait_until="domcontentloaded", timeout=60000)
        urls = page.eval_on_selector_all("#itemImageUrlItems img", "els => els.map(i => i.src)")
        seen = list(dict.fromkeys(u for u in urls if u))
        if not seen:
            return None
        raw.full = seen[0]
        return seen[1 : 1 + MORE_PHOTOS]
    return []


Job = tuple[str, str, Callable]  # (name, family, fn(page) -> list[Raw])


def job_names(key: str) -> set[str]:
    """The names of a franchise's own browser searches, as jobs() names them."""
    f = FRANCHISES[key]
    names = {f"buyee:{q}" for q in f["buyee"]} | {f"mercari:{q}" for q in f["mercari"]}
    return names | ({f"buyee-cat:{key}"} if f.get("category") else set())


def jobs() -> list[Job]:
    """Every search one sweep runs. The family groups a site's searches for deactivation."""
    out: list[Job] = []
    for key, f in FRANCHISES.items():
        for q in f["buyee"]:
            out.append((f"buyee:{q}", "Yahoo", lambda p, q=q: buyee(p, q)))
        if f.get("category"):  # found here, a title that names no franchise is taken as this one
            cat = f["category"]
            out.append(
                (f"buyee-cat:{key}", "Yahoo", lambda p, c=cat, k=key: buyee(p, category=c, hint=k))
            )
    for f in FRANCHISES.values():
        for q in f["mercari"]:
            out.append((f"mercari:{q}", "Mercari", lambda p, q=q: mercari(p, q)))
    out.append(("mandarake-shop", "Mandarake", mandarake_shop))
    out.append(("mandarake-auction", "Mandarake auction", mandarake_auction))
    return out
