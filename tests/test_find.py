"""The search boxes, on the pages and the phone, on the small catalogue of invented cels."""

import re
from html import unescape

import pytest
from fastapi.testclient import TestClient
from fieldkit import api
from sakuga.web import create_app


@pytest.fixture
def app(env):
    s, db = env
    db.run("UPDATE cels SET title_en = 'Élan in the rain', notes = 'Trimmed edges' WHERE id = 1")
    db.run("UPDATE cels SET kind = 'genga' WHERE id = 3")
    db.run("UPDATE cels SET kind = 'limited' WHERE id = 2")
    return TestClient(create_app(s, db)), db


def shown(page):
    return sorted(int(n) for n in re.findall(r'id="c(\d+)"', page))


@pytest.mark.parametrize(
    "q, ids",
    [
        ("  ", [1, 2, 3]),
        ("ELAN rain", [1]),
        ("trimmed", [1]),
        ("綾波 genga", [3]),
        ("rei 2", [2]),
        ("elan genga", []),
        ("evangelion", [1, 2, 3]),
        ("limited edition", [2]),
        ("120", []),  # a price is not searched
    ],
)
def test_every_typed_word_is_somewhere_on_the_cel(app, q, ids):
    client, _ = app
    page = client.get("/catalogue", params={"q": q}).text
    assert shown(page) == ids and 'id="results"' in page
    found = client.get("/api/v1/cels", params={"q": q}).json()
    assert (sorted(c["id"] for c in found["items"]), found["total"]) == (ids, len(ids))


def test_a_match_past_the_first_page_is_found_with_the_filters_in_force(app, monkeypatch):
    client, _ = app
    monkeypatch.setattr(api, "PER_PAGE", 1)
    first = client.get("/api/v1/cels").json()
    last = first["items"][0]["id"]
    q = {1: "rei 3", 2: "elan", 3: "elan"}[last]
    found = client.get("/api/v1/cels", params={"q": q}).json()
    assert found["total"] == 1 and found["items"][0]["id"] != last
    assert found["summary"] == "1 cel"
    assert client.get("/api/v1/cels?q=elan&kind=genga").json()["items"] == []


def test_a_search_with_no_match_names_it_and_keeps_it_in_the_way_out(app):
    client, _ = app
    page = unescape(client.get("/catalogue?q=nowhere&kind=cel").text)
    assert "No cels match “nowhere”" in page and 'id="results"' in page
    assert re.search(r'href="/catalogue\?[^"]*kind=cel[^"]*show=all[^"]*q=nowhere', page)


def test_a_rating_saved_in_place_is_still_there_after_a_search_and_a_bad_one_keeps_the_search(app):
    client, db = app
    back = "/catalogue?q=rei"

    def press(rating, **headers):
        seen = db.one("SELECT vote_rev FROM cels WHERE id = 2")["vote_rev"]
        data = {"rating": rating, "seen": seen, "return": back}
        return client.post("/cel/2/vote", data=data, headers=headers, follow_redirects=False)

    assert press("good", accept="application/json").json()["rating"] == "good"
    cel = client.get(back).text.split('id="c2"')[1].split("</li>")[0]
    version = db.one("SELECT vote_rev FROM cels WHERE id = 2")["vote_rev"]
    assert re.search(r'value="good" aria-pressed="true"', cel) and f'value="{version}"' in cel
    assert unescape(cel).count(f'value="{back}"') == 1
    assert press("bad", accept="application/json").status_code == 406
    assert press("bad").headers["location"] == back + "#c2"
    assert shown(client.get(back).text) == [3]


def test_today_is_searched_on_the_page(app):
    client, db = app
    for view in ("photos", "cards", "list"):
        today = client.get(f"/today?view={view}").text
        assert 'data-find="fresh sent"' in today and 'id="fresh"' in today
        assert "セル画" in today.split('data-q="')[1].split('"')[0]
    assert "data-find" not in client.get("/today").text  # it would not filter the viewer
    db.run("UPDATE cels SET vote = 'bad'")
    assert "data-find" not in client.get("/today?view=photos").text


def test_a_cel_no_longer_for_sale_is_found_by_the_site_it_was_on(app):
    client, db = app
    site = db.one("SELECT source FROM listings WHERE cel_id = 1 AND ok = 1")["source"]
    db.run("UPDATE listings SET active = 0 WHERE cel_id = 1")
    db.run("UPDATE cels SET available = 0 WHERE id = 1")
    page = client.get("/catalogue", params={"show": "gone", "q": f"elan {site}"}).text
    assert shown(page) == [1]


def test_a_bad_rating_on_today_keeps_what_was_typed_there(app):
    client, db = app
    came = {"referer": "http://testserver/today?q=rei+2&conflict=9"}

    def press(seen, **headers):
        data = {"rating": "bad", "seen": seen, "return": "/today"}
        r = client.post("/cel/2/vote", data=data, headers=headers, follow_redirects=False)
        return r.headers["location"]

    seen = db.one("SELECT vote_rev FROM cels WHERE id = 2")["vote_rev"]
    assert press(seen, **came) == "/today?q=rei+2#c2"
    assert press(-1) == "/today?conflict=2"
    assert press(-1, **came) == "/today?q=rei+2&conflict=2"
