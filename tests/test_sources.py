"""The Buyee reader pages through a search and tags a category's listings with its franchise."""

import pytest
from sakuga import ebay, sources, sweep
from sakuga.filters import FRANCHISES


def card(i: int) -> dict:
    return {
        "href": f"https://buyee.jp/item/yahoo/auction/x{i}?conversionType=x",
        "jp": f"エゥンゲリオン セル画 {i}",
        "en": "",
        "img": "",
        "price": "12,000 円",
        "fx": "£60.00",
        "info": "Number of Bids 3",
    }


def test_buyee_pages_until_a_short_page(monkeypatch):
    pages = {1: [card(i) for i in range(100)], 2: [card(i) for i in range(100, 142)]}
    seen = []

    def fake(_page, url):
        seen.append(url)
        return pages[int(url.rsplit("page=", 1)[1])]

    monkeypatch.setattr(sources, "_buyee_page", fake)
    got = sources.buyee(None, category="2084034853", hint="eva")
    assert len(got) == 142 and got.complete
    assert got[0].hint == "eva" and got[0].id == "yahoo:x0" and got[0].yen == 12000
    assert seen[0] == "https://buyee.jp/item/search/category/2084034853?sort=end&order=d&page=1"
    monkeypatch.setattr(sources, "_buyee_page", lambda _p, _u: [card(i) for i in range(100)])
    assert not sources.buyee(None, "悟空").complete  # five full pages: a partial read
    monkeypatch.setattr(sources, "_buyee_page", lambda _p, _u: [])
    empty = sources.buyee(None, "カウボーイビバップ")
    assert empty == [] and empty.complete  # Buyee's own no-results panel: an empty search


def test_category_jobs_and_franchise_job_names():
    names = {n for n, _, _ in sources.jobs()}
    assert {"buyee-cat:eva", "buyee-cat:kiki", "buyee-cat:mononoke", "buyee-cat:bebop"} <= names
    assert "buyee-cat:goku" not in names  # Dragon Ball's category is too big to read whole
    for key in FRANCHISES:
        assert sources.job_names(key) <= names
    assert "ebay:cowboy bebop cell:1529" in sweep.franchise_jobs("bebop")
    assert sweep.franchise_jobs("bebop") & {n for n, _, _ in ebay.jobs(ebay.Client("i", "s"))}


def test_mandarake_auction_reads_every_page(monkeypatch):
    """Lots past the first page were never read, and kept their thumbnails."""
    at, totals = [0], {0: 493, 1: 493, 2: 493}

    def option(_page, name, _key, value):
        at[0] = value if name == "doSetSearchListIndex" else 0
        if at[0] not in totals:
            raise TimeoutError

    def cards(_page):
        ids = range(at[0] * 240, min(at[0] * 240 + 240, 493))
        return [{"id": str(i), "text": f"[{i}] セル Watch 残り 2日", "img": ""} for i in ids]

    monkeypatch.setattr(sources, "_load", lambda *_a: None)
    monkeypatch.setattr(sources, "_auction_option", option)
    monkeypatch.setattr(sources, "_auction_cards", cards)
    monkeypatch.setattr(sources, "_auction_total", lambda _p: totals[at[0]])
    got = sources.mandarake_auction(None)
    assert len({r.id for r in got}) == 493 and got.complete
    totals[2] = 492  # one ended mid-read, so one may have been skipped: nothing may retire
    assert not sources.mandarake_auction(None).complete
    totals.update({1: 492, 2: 493})  # one ended and another was added
    assert not sources.mandarake_auction(None).complete
    totals[1] = 480  # the last page emptied mid-read: it is not asked for
    got = sources.mandarake_auction(None)
    assert len(got) == 480 and not got.complete
    totals[1] = 493
    totals[1] = 721  # a page with no lots it should hold is a failed search
    totals[2] = totals[3] = 721
    with pytest.raises(RuntimeError):
        sources.mandarake_auction(None)
    totals[1] = 493
    del totals[2]  # a page that fails is a failed search, never a short one
    with pytest.raises(TimeoutError):
        sources.mandarake_auction(None)


class _Page:
    """A results page that is loaded, with these cards on it."""

    url = "https://example.invalid/"

    def __init__(self, cards):
        self.cards = cards

    def goto(self, *_a, **_k):
        return None

    def query_selector(self, _sel):
        return True

    def evaluate(self, *_a):
        return self.cards


def test_mercari_reads_the_price_above_the_title(monkeypatch):
    monkeypatch.setattr(sources, "_load", lambda *_a: None)
    monkeypatch.setattr(sources, "_scroll_to_bottom", lambda _p: None)
    href = "https://jp.mercari.com/item/m1"
    card_text = {
        "£\n60.00\nエヴァ セル画": (None, 60.0),
        "12,000円\nエヴァ セル画": (12000, None),
        "£\n60.00\nエヴァ セル画 定価500円": (None, 60.0),
        "エヴァ セル画 £5": (None, None),
    }
    for text, price in card_text.items():
        (got,) = sources.mercari(_Page([{"href": href, "text": text, "alt": "", "img": ""}]), "x")
        assert (got.yen, got.gbp) == price, text
        assert got.title == text.rsplit("\n", maxsplit=1)[-1]


def test_the_mandarake_shop_price_is_the_one_with_tax(monkeypatch):
    monkeypatch.setattr(sources, "_load", lambda *_a: None)
    cards = [
        {"id": "1", "text": "セル画 5,000円 (税込 5,500円)", "alt": "", "img": ""},
        {"id": "2", "text": "セル画 7,000円", "alt": "", "img": ""},
    ]
    assert [r.yen for r in sources.mandarake_shop(_Page(cards))] == [5500, 7000]
