"""Today in its four views, a rating made in the viewer, and the choices kept on Settings."""

import re

from conftest import T
from fastapi.testclient import TestClient
from sakuga.web import create_app
from test_votes import LIVE_GRID, vote


def drawn(page: str, cel_id: int) -> str:
    """The first rating form the page draws for a cel: the viewer's, where there is one."""
    return page.split(f'action="/cel/{cel_id}/vote"')[1].split("</form>")[0]


def sent(form: str, rating: str) -> dict:
    """What a press of ``rating`` in a drawn form posts: its hidden fields and that button."""
    assert f'name="rating" value="{rating}"' in form
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form))
    return fields | {"rating": rating}


def test_today_opens_in_the_viewer_where_a_rating_returns_to_its_place(env):
    s, db = env
    client = TestClient(create_app(s, db), follow_redirects=False)
    home = client.get("/")
    assert (home.status_code, home.headers["location"]) == (302, "/today")
    page = client.get("/today").text
    # the viewer over the cards: each new cel once, with Good, Bad, its place and its version
    assert 'class="loupe loupe-whole"' in page and page.count('name="at"') == 2
    assert "/design/loupe.js" in page and '<a class="mark" href="/"' in page
    assert page.count('<form class="rating"') == 4 and LIVE_GRID not in page
    press = sent(drawn(page, 2), "good")
    at = press["at"]
    assert press == {"return": "/today", "seen": "0", "at": at, "rating": "good"}
    went = client.post("/cel/2/vote", data=press)
    assert (went.status_code, went.headers["location"]) == (303, f"/today?view=viewer#at{at}")
    assert vote(db, 2) == ("good", 1)
    # Bad as the viewer's own button sends it: no reason, and the cel leaves Today
    form = drawn(client.get("/today?view=viewer").text, 2)
    assert 'value="good" data-plain aria-pressed="true"' in form
    went = client.post("/cel/2/vote", data=sent(form, "bad"))
    assert went.headers["location"] == f"/today?view=viewer#at{at}" and vote(db, 2)[0] == "bad"
    assert 'action="/cel/2/vote"' not in client.get("/today").text
    # its own page shows the Bad, and pressing it there takes it off
    form = drawn(client.get("/cel/2").text, 2)
    assert 'value="bad" aria-pressed="true"' in form
    went = client.post("/cel/2/vote", data=sent(form, "bad"))
    assert went.headers["location"] == "/cel/2" and vote(db, 2)[0] is None
    assert 'action="/cel/2/vote"' in client.get("/today").text


def test_a_rating_comes_back_to_the_view_and_the_search_it_was_made_in(env):
    s, db = env
    client = TestClient(create_app(s, db), follow_redirects=False)

    def press(back, at=None, came=""):
        seen = db.one("SELECT vote_rev FROM cels WHERE id = 3")["vote_rev"]
        data = {"rating": "good", "seen": seen, "return": back} | ({"at": at} if at else {})
        headers = {"referer": f"http://testserver{came}"} if came else {}
        return client.post("/cel/3/vote", data=data, headers=headers).headers["location"]

    # the viewer's place, with what was typed on the page before it
    here = int(sent(drawn(client.get("/today").text, 3), "good")["at"])
    came = "/today?q=rei&view=viewer&conflict=9"
    assert press("/today", str(here), came) == f"/today?q=rei&view=viewer#at{here}"
    # a place is a number, and only Today has a viewer
    assert press("/today", "-1") == "/today#c3" and press("/today", "x") == "/today#c3"
    assert press("/catalogue", "1") == "/catalogue#c3" and press("//elsewhere", "1") == "/cel/3"
    # a card or a row comes back in the view it was drawn in
    for view in ("photos", "cards", "list"):
        assert press(f"/today?view={view}") == f"/today?view={view}#c3"
    assert press("/today?view=nope") == "/today#c3"
    assert press("/today?view=list", came="/today?q=rei") == "/today?q=rei&view=list#c3"
    # a press from a viewer gone stale changes nothing and says so there
    stale = {"rating": "bad", "seen": "-1", "return": "/today", "at": str(here)}
    went = client.post("/cel/3/vote", data=stale).headers["location"]
    assert went == f"/today?view=viewer&conflict=3#at{here}"  # on the cel the notice is about
    assert "Your change was not saved." in client.get(went).text
    # a sweep has put a newer cel ahead since the page was drawn: the place follows the cel
    db.run(
        "INSERT INTO cels (id, franchise, kind, title_en, title_jp, first_seen, last_seen)"
        " VALUES (4, 'eva', 'cel', 'Asuka', 'セル画', datetime('now'), datetime('now'))"
    )
    assert press("/today", str(here)) == f"/today?view=viewer#at{here + 1}"
    went = client.post("/cel/3/vote", data=stale).headers["location"]
    assert went.endswith(f"#at{here + 1}")
    # rated bad it has left Today, and the viewer opens where it was
    seen = db.one("SELECT vote_rev FROM cels WHERE id = 3")["vote_rev"]
    gone = {"rating": "bad", "seen": seen, "return": "/today", "at": "7"}
    went = client.post("/cel/3/vote", data=gone).headers["location"]
    assert went == "/today?view=viewer#at7" and vote(db, 3)[0] == "bad"
    # and on the cards, which then save nothing in place until the page is drawn afresh
    stale = {"rating": "bad", "seen": "-1", "return": "/today?view=photos"}
    went = client.post("/cel/3/vote", data=stale).headers["location"]
    assert went == "/today?view=photos&conflict=3" and LIVE_GRID not in client.get(went).text


def test_today_draws_the_same_cels_in_each_view_and_settings_keeps_the_choices(env):
    s, db = env
    client = TestClient(create_app(s, db), follow_redirects=False)
    photos = client.get("/today?view=photos").text
    assert '<ul class="grid grid-big" id="fresh"' in photos and LIVE_GRID in photos
    assert "loupe-whole" not in photos and photos.count('<form class="rating"') == 2
    assert 'name="return" value="/today?view=photos"' in photos
    cards = client.get("/today?view=cards").text  # an overview: nothing is rated on it
    assert '<ul class="grid" id="fresh"' in cards and '<form class="rating"' not in cards
    rows = client.get("/today?view=list").text
    assert '<div class="scroll" tabindex="0" role="region" aria-label="New cels">' in rows
    assert '<table class="wide-table" id="fresh" data-sort="off">' in rows
    assert LIVE_GRID not in rows and '<td class="key" data-label="Cel"><a href="/cel/3">' in rows
    assert rows.count('<form class="rating"') == 2 and 'value="/today?view=list"' in rows
    assert rows.count("No photo") == 2  # every row carries its photo, or says it has none
    assert rows.count('<span class="badge ok">New</span>') == 2
    for page in (photos, cards, rows):
        assert 'id="c2"' in page and 'id="c3"' in page and 'id="c1"' not in page
    # the last digest's cels come after the new ones, under their own heading in every view
    db.run("INSERT INTO digests (id, created, cels, result) VALUES (1, ?, 1, 'sent')", T)
    db.run("UPDATE cels SET digest_id = 1, available = 0, image = 'a.jpg' WHERE id = 2")
    viewer = client.get("/today?view=viewer").text
    assert [sent(drawn(viewer, n), "good")["at"] for n in (3, 2)] == ["0", "1"]
    # the viewer says which of them is no longer for sale, and the list shows the photo
    new, gone = viewer.split('class="loupe-slide"')[1:3]
    assert "badge warn" not in new and '<span class="badge warn">Gone</span>' in gone
    row = client.get("/today?view=list").text.split('<tr id="c2"')[1].split("</tr>")[0]
    assert 'popovertarget="fk-zoom-cel-2"' in row and 'class="thumb"' in row
    # a new cel that has already gone says so in its row, where no photo is dimmed
    db.run("UPDATE cels SET available = 0 WHERE id = 3")
    row = client.get("/today?view=list").text.split('<tr id="c3"')[1].split("</tr>")[0]
    assert '<span class="badge warn">Gone</span>' in row and "badge ok" not in row
    for view in ("viewer", "photos", "cards", "list"):
        page = client.get(f"/today?view={view}").text
        assert page.count("In the digest of") == 1 and 'id="sent"' in page, view
    # the switch keeps what was typed, and its first link is the view Today opens in
    switch = client.get("/today?q=rei&view=cards").text
    assert 'href="/today?q=rei"' in switch and 'href="/today?q=rei&amp;view=list"' in switch
    settings = client.get("/settings").text
    assert "Home page" in settings and ">Viewer</option>" in settings
    assert ">Catalogue</option>" in settings and 'aria-current="page"' in settings
    saved = client.post("/settings", data={"today": "list", "_home": "/catalogue"})
    assert saved.status_code == 303
    assert client.get("/").headers["location"] == "/catalogue"
    assert "<table" in client.get("/today").text
    assert "loupe-whole" in client.get("/today?view=viewer").text
    # a home that is not one of the two is not kept
    client.post("/settings", data={"_home": "/", "today": "nope"})
    assert client.get("/").headers["location"] == "/catalogue"
    assert "<table" in client.get("/today").text
