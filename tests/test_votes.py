"""The owner's Good or Bad on a cel: one write behind the page, the email's links and the phone."""

import asyncio
import re
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient
from fieldkit import verdict
from sakuga import alerts, llm, mail, votes
from sakuga.web import create_app
from test_mail import mailed  # noqa: F401  pylint: disable=unused-import

PRESS = {"sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}
LIVE_GRID = " data-live>"  # the grid's own mark; the filter form names what a search changes
LIVE = {
    "accept": "application/json",
    "origin": "http://testserver",
    "sec-fetch-site": "same-origin",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
}


def vote(db, cel_id):
    r = db.one("SELECT vote, vote_rev FROM cels WHERE id = ?", cel_id)
    return r["vote"], r["vote_rev"]


def test_put_sets_once_and_refuses_a_stale_write(env):
    _, db = env
    assert votes.put(db, 2, "good") == ("", 1)
    assert votes.put(db, 2, "good") == ("good", 1)  # the same again changes nothing
    with pytest.raises(votes.Stale) as e:
        votes.put(db, 2, "bad", seen=0)
    assert e.value.current == 1 and vote(db, 2) == ("good", 1)
    assert votes.put(db, 2, "", seen=1) == ("good", 2) and vote(db, 2) == (None, 2)
    assert votes.put(db, 99, "good") is None
    with pytest.raises(ValueError):
        votes.put(db, 2, "maybe")


@pytest.mark.parametrize(
    "back", ["/today?view=photos", "/catalogue?franchise=eva&sort=match", "/catalogue?show=all"]
)
def test_good_toggles_in_place_with_the_exact_next_version(env, back):
    s, db = env
    client = TestClient(create_app(s, db), follow_redirects=False)
    start = 2**55  # a clock-based version can exceed JavaScript's safe integer range
    db.run("UPDATE cels SET vote_rev = ? WHERE id = 2", start)
    page = client.get(back).text
    assert LIVE_GRID in page and 'class="cell item" id="c2"' in page
    tile = page.split('id="c2"', 1)[1].split("</li>", 1)[0]
    assert "data-said" in tile and f'name="seen" value="{start}"' in tile
    form = {"rating": "good", "seen": str(start), "return": back}
    for n, rating in enumerate(("good", ""), 1):
        response = client.post("/cel/2/vote", data=form, headers=LIVE)
        assert response.status_code == 200
        answer = response.json()
        assert answer["rating"] == rating and answer["version"] == str(start + n)
        assert answer["said"] and vote(db, 2) == (rating or None, start + n)
        form["seen"] = answer["version"]


@pytest.mark.parametrize("back", ["/today", "/catalogue", "/catalogue?show=gone"])
def test_bad_that_removes_a_card_is_written_only_by_the_fallback_form(env, back):
    s, db = env
    client = TestClient(create_app(s, db))
    if "gone" in back:
        db.run("UPDATE cels SET available = 0 WHERE id = 2")
    assert 'id="c2"' in client.get(back).text
    form = {"rating": "bad", "seen": "0", "return": back}
    assert client.post("/cel/2/vote", data=form, headers=LIVE).status_code == 406
    assert vote(db, 2) == (None, 0)
    assert 'id="c2"' not in client.post("/cel/2/vote", data=form).text
    assert vote(db, 2) == ("bad", 1)
    assert LIVE_GRID not in client.get("/catalogue?show=bad").text


def test_clearing_good_on_the_rated_good_list_needs_a_fresh_list(env):
    s, db = env
    client = TestClient(create_app(s, db))
    votes.put(db, 2, "good")
    back = "/catalogue?show=good"
    page = client.get(back).text
    assert 'id="c2"' in page and LIVE_GRID not in page
    form = {"rating": "good", "seen": "1", "return": back}
    assert client.post("/cel/2/vote", data=form, headers=LIVE).status_code == 406
    assert vote(db, 2) == ("good", 1)
    assert 'id="c2"' not in client.post("/cel/2/vote", data=form).text
    assert vote(db, 2) == (None, 2)


@pytest.mark.parametrize("back", ["", "/cel/2", "//elsewhere"])
def test_live_vote_outside_a_grid_declines_before_writing(env, back):
    s, db = env
    client = TestClient(create_app(s, db), follow_redirects=False)
    form = {"rating": "good", "seen": "0", "return": back}
    assert client.post("/cel/2/vote", data=form, headers=LIVE).status_code == 406
    assert vote(db, 2) == (None, 0)


def test_missing_cel_does_not_return_a_live_rating(env):
    s, db = env
    client = TestClient(create_app(s, db))
    form = {"rating": "good", "seen": "0", "return": "/catalogue"}
    response = client.post("/cel/99/vote", data=form, headers=LIVE)
    assert response.status_code == 404 and "rating" not in response.json()


@pytest.mark.parametrize("back", ["/today", "/catalogue?show=all"])
def test_live_vote_conflict_keeps_the_newer_rating_and_shows_the_notice(env, back):
    s, db = env
    client = TestClient(create_app(s, db))
    votes.put(db, 2, "bad")
    form = {"rating": "good", "seen": "0", "return": back}
    assert client.post("/cel/2/vote", data=form, headers=LIVE).status_code == 409
    page = client.post("/cel/2/vote", data=form).text
    assert "now shows Bad" in page and LIVE_GRID not in page
    # a live search would leave the notice up, so a search reads the whole page
    assert 'data-live="results"' not in page
    assert 'data-live="results"' in client.get("/catalogue").text
    assert vote(db, 2) == ("bad", 1)


@pytest.mark.parametrize("back", ["/today", "/catalogue?show=good&sort=price", "", "//elsewhere"])
def test_a_stale_button_shows_the_latest_rating_even_when_the_cel_has_left_the_list(env, back):
    s, db = env
    client = TestClient(create_app(s, db))
    votes.put(db, 2, "good")
    votes.put(db, 2, "bad")
    for old in ("good", "bad"):
        result = client.post("/cel/2/vote", data={"rating": old, "seen": "1", "return": back})
        assert result.history[0].status_code == 303 and vote(db, 2) == ("bad", 2)
        assert "Your change was not saved." in result.text and "now shows Bad" in result.text
        if back.startswith(("/today", "/catalogue")):
            assert result.history[0].headers["location"].startswith(back)
            assert 'id="c2"' not in result.text
        else:
            assert result.url.path == "/cel/2"
    fresh = client.post(
        "/cel/2/vote",
        data={"rating": "bad", "seen": "2", "return": "/catalogue?show=all&conflict=2"},
    )
    assert fresh.history[0].headers["location"] == "/catalogue?show=all#c2"
    assert "Your change was not saved" not in fresh.text and vote(db, 2) == (None, 3)


def test_a_cel_rated_bad_leaves_the_lists(env):
    s, db = env
    c = TestClient(create_app(s, db))
    assert 'id="c2"' in c.get("/today").text and 'id="c2"' in c.get("/catalogue").text
    c.post("/cel/2/vote", data={"rating": "bad", "seen": "7"})  # a page drawn before a change
    assert vote(db, 2) == (None, 0)
    r = c.post(
        "/cel/2/vote",
        data={"rating": "bad", "return": "/today", "seen": "0"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/today#c2"
    assert vote(db, 2)[0] == "bad"
    assert 'id="c2"' not in c.get("/today").text
    assert 'id="c2"' not in c.get("/catalogue").text
    assert 'id="c2"' in c.get("/catalogue?show=bad").text
    assert 'id="c2"' in c.get("/catalogue?show=all").text
    assert 'aria-pressed="true"' in c.get("/cel/2").text
    # pressed again, it lets go; a return to anywhere else goes to the cel's page
    r = c.post(
        "/cel/2/vote", data={"rating": "bad", "return": "//x", "seen": "1"}, follow_redirects=False
    )
    assert r.headers["location"] == "/cel/2" and vote(db, 2)[0] is None
    c.post("/cel/3/vote", data={"rating": "good", "seen": "0"})
    page = c.get("/catalogue?show=good").text
    assert 'id="c3"' in page and 'id="c2"' not in page
    assert c.post("/cel/2/vote", data={"rating": "maybe", "seen": "2"}).status_code == 400


def test_a_vote_larger_than_a_press_is_refused_unread(env):
    s, db = env
    app = create_app(s, db)
    client = TestClient(app)
    before = vote(db, 2)
    read, said = [], []

    async def receive():  # 64 KB in chunks, with no length to refuse it by
        read.append(1024)
        body = b"rating=good&seen=0&x=".ljust(1024, b"x")
        return {"type": "http.request", "body": body, "more_body": len(read) < 64}

    async def send(message):
        said.append(message)

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/cel/2/vote",
        "raw_path": b"/cel/2/vote",
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
    }
    asyncio.run(app(scope, receive, send))
    assert said[0]["status"] == 413 and sum(read) == 5 * 1024  # stopped as it passed 4 KB
    long = {"rating": "good", "seen": "0", "x": "x" * 4096}
    assert client.post("/cel/2/vote", data=long).status_code == 413
    assert vote(db, 2) == before
    # a press from the longest search the page takes still fits
    back = "/catalogue?" + urlencode({"q": "綾" * 100, "show": "all", "sort": "price_desc"})
    press = {"rating": "good", "seen": str(before[1]), "return": back}
    assert client.post("/cel/2/vote", data=press, follow_redirects=False).status_code == 303
    assert vote(db, 2)[0] == "good"


# pylint: disable-next=redefined-outer-name
def test_a_vote_pressed_in_the_email_is_recorded_once_and_undone(mailed):  # noqa: F811
    s, db = mailed
    c = TestClient(create_app(s, db), base_url=s.common.public_url)
    assert mail.run(db, s)[0] == "sent"
    assert "/mail/vote" not in db.get(mail.LAST_HTML, "")  # new emails carry none; old ones work
    links = [(x[1], x[0]) for n in (2, 3) for x in verdict.mail(db, s.common, mail.VOTE, cel=n)]
    bad = next(u for u, w in links if w == "Bad" and "cel=2" in u).replace("&amp;", "&")
    path = bad[bad.index("/mail/vote") :]
    # a fetch that is no press (a preview, a scanner) records nothing
    c.get(path)
    assert vote(db, 2) == (None, 0)
    # a link the app did not sign is refused
    assert c.get(path.replace("cel=2", "cel=3"), headers=PRESS).status_code == 400
    done = c.get(path, headers=PRESS).text
    assert "Rated bad" in done and vote(db, 2) == ("bad", 1)
    c.get(path, headers=PRESS)  # pressed again: nothing is written
    assert vote(db, 2) == ("bad", 1)
    form = dict(re.findall(r'name="(\w+)" value="([^"]*)"', done)) | {"undo": "1"}
    assert "Rating removed" in c.post("/mail/vote", data=form).text and vote(db, 2)[0] is None
    # Good over a bad, changed elsewhere before Undo: Undo leaves it; unchanged, it puts bad back
    votes.put(db, 3, "bad")
    good = next(u for u, w in links if w == "Good" and "cel=3" in u).replace("&amp;", "&")
    done = c.get(good[good.index("/mail/vote") :], headers=PRESS).text
    form = dict(re.findall(r'name="(\w+)" value="([^"]*)"', done)) | {"undo": "1"}
    votes.put(db, 3, "")
    assert "Left as it is" in c.post("/mail/vote", data=form).text and vote(db, 3)[0] is None
    db.run("UPDATE cels SET vote = 'good', vote_rev = ? WHERE id = 3", int(form["version"]))
    assert "Rating put back" in c.post("/mail/vote", data=form).text and vote(db, 3)[0] == "bad"


def test_the_phone_reads_and_writes_the_vote(env):
    s, db = env
    c = TestClient(create_app(s, db))
    got = c.get("/api/v1/cels/2").json()
    assert got["vote"] is None and got["vote_version"] == 0
    r = c.put("/api/v1/cels/2/vote", json={"rating": "good", "seen": 0})
    assert r.status_code == 200 and r.json() == {"vote": "good", "vote_version": 1}
    stale = c.put("/api/v1/cels/2/vote", json={"rating": "bad", "seen": 0})
    assert stale.status_code == 409 and stale.json()["current"] == 1 and vote(db, 2)[0] == "good"
    assert c.put("/api/v1/cels/2/vote", json={"rating": None, "seen": 1}).json()["vote"] is None
    assert c.put("/api/v1/cels/2/vote", json={"rating": "meh", "seen": 2}).status_code == 422
    assert c.put("/api/v1/cels/99/vote", json={"rating": "good", "seen": 0}).status_code == 404
    huge = c.put(f"/api/v1/cels/{'9' * 40}/vote", json={"rating": "good", "seen": 0})
    assert huge.status_code == 422
    c.put("/api/v1/cels/2/vote", json={"rating": "bad", "seen": 2})
    assert [x["id"] for x in c.get("/api/v1/cels").json()["items"]] == [3, 1]
    assert [x["id"] for x in c.get("/api/v1/cels?show=bad").json()["items"]] == [2]


def test_the_model_is_told_the_votes_and_its_guess_ranks(env, monkeypatch):
    s, db = env
    assert votes.taste(db, llm.TASTE) == ""  # nothing rated: the model is asked nothing more
    votes.put(db, 1, "good")
    votes.put(db, 2, "bad")
    told = votes.taste(db, llm.TASTE)
    assert "Rated good:\n- Rei Ayanami 1 (cel; )" in told and "Rated bad:\n- Rei Ayanami 2" in told
    m = llm.LLM("http://llm.invalid", "", "claude")
    m.taste, asked = told, []
    monkeypatch.setattr(
        m, "_ask", lambda content: asked.append(content) or {"kind": "cel", "liked": 3}
    )
    assert m.classify("t", "", "", [])["liked"] == 3 and told in asked[0][0]["text"]
    for wrong in ("very", False, 7):
        monkeypatch.setattr(m, "_ask", lambda content, w=wrong: {"kind": "cel", "liked": w})
        assert "liked" not in m.classify("t", "", "", [])
    # the guess orders the catalogue's match sort, under his own Good, and never hides a cel
    votes.put(db, 2, "")
    db.run("""UPDATE listings SET verdict = '{"liked": 0}' WHERE cel_id = 3""")
    db.run("""UPDATE listings SET verdict = '{"liked": 3}' WHERE cel_id = 2""")
    c = TestClient(create_app(s, db))
    assert [x["id"] for x in c.get("/api/v1/cels?sort=match").json()["items"]] == [1, 2, 3]


def test_a_cel_rated_bad_before_its_digest_is_not_announced(env, monkeypatch):
    s, db = env
    votes.put(db, 3, "bad")
    assert [c["id"] for c in mail.gather(db)["cels"]] == [2]
    votes.put(db, 2, "bad")
    db.run("UPDATE cels SET gainax = 1 WHERE id = 2")
    sent = []
    monkeypatch.setattr(alerts.delivery, "deliver", lambda *a, **k: sent.append(a))
    alerts._instant(db, s)  # pylint: disable=protected-access
    assert alerts.digest(db, s) == "nothing new" and not sent
    assert len(alerts.pending(db)) == 2  # still owed, should the vote be taken back
