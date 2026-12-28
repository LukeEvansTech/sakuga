"""Who gets the email: everybody who has not turned it off on the Settings page."""

from fastapi.testclient import TestClient
from fieldkit import people
from sakuga import mail
from sakuga.web import create_app
from test_mail import FakeSMTP, mailed  # noqa: F401  # pylint: disable=unused-import

ME = {people.ACCOUNT: "me", people.EMAIL: "me@example.invalid"}
KIT = {people.ACCOUNT: "kit", people.EMAIL: "kit@example.test"}


def test_the_email_goes_to_everybody_who_has_it_on(mailed):  # noqa: F811
    s, db = mailed
    client = TestClient(create_app(s, db), base_url="https://sakuga.example.invalid")
    page = client.get("/settings", headers=ME).text
    assert "Opt in to newsletter" in page and "Sent to me@example.invalid." in page
    assert 'href="/settings"' in client.get("/notifications", headers=ME).text
    kits = client.get("/settings", headers=KIT).text
    assert "Sent to kit@example.test." in kits  # on from the first visit
    assert mail.run(db, s)[0] == "sent"
    client.post("/settings/newsletter", headers=ME)  # an unticked box sends nothing
    assert mail.run(db, s)[0] == "sent"
    assert [m["To"] for m in FakeSMTP.sent] == [
        "me@example.invalid",
        "kit@example.test",  # each their own
        "kit@example.test",
    ]
    client.put("/api/v1/email", json={"on": False}, headers=KIT)
    assert mail.run(db, s) == ("off", []) and len(FakeSMTP.sent) == 3
    assert "Nobody opted in" in client.get("/runs").text
