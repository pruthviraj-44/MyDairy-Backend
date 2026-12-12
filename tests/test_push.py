"""Phone push notifications: token registration, who receives a push, once-only sending, dead tokens, language."""
from datetime import timedelta

import pytest
from conftest import P, collector  # noqa: F401  (fixture)
from test_admin_pages import second  # noqa: F401  (fixture)
from test_staff_admin import ready

from mydairy import push
from mydairy.schema import Notification, PushToken, utcnow

TOKEN_A = "ExponentPushToken[aaaaaaaaaaaaaaaaaaaaaa]"
TOKEN_B = "ExponentPushToken[bbbbbbbbbbbbbbbbbbbbbb]"
TOKEN_C = "ExponentPushToken[cccccccccccccccccccccc]"


class FakeExpo:
    def __init__(self, dead=()):
        self.sent: list[dict] = []
        self.dead = set(dead)

    def __call__(self, messages):
        self.sent.extend(messages)
        return [{"status": "error", "details": {"error": "DeviceNotRegistered"}} if m["to"] in self.dead
                else {"status": "ok", "id": "x"} for m in messages]


@pytest.fixture
def boss(client):
    return ready(client, "anita@mydairy.in")


def deliver(client, sender):
    return push.deliver_due(client.app_ref.state.session_factory, sender)


def register(api, token, lang="en"):
    return api.post("/push/token", {"token": token, "platform": "android", "lang": lang})


def test_register_validates_and_moves_phone_between_users(client, admin, second):
    assert register(admin, "not-a-token").json()["error"]["code"] == "invalid_push_token"
    assert register(admin, TOKEN_A).status_code == 200
    assert register(admin, TOKEN_A).status_code == 200  # same phone again: still one row
    assert register(second, TOKEN_A).status_code == 200  # another account signs in on that phone
    with client.app_ref.state.session_factory() as s:
        rows = s.query(PushToken).all()
        assert len(rows) == 1 and rows[0].user_id == 2
    assert client.post(P + "/push/token", json={"token": TOKEN_B}).status_code == 401


def test_sample_and_old_notifications_are_not_pushed(client, admin):
    register(admin, TOKEN_A)
    fake = FakeExpo()
    deliver(client, fake)  # demo-mode samples exist: claimed, never pushed
    assert fake.sent == []


def test_push_to_everyone_once_in_each_phones_language(client, boss, admin, second, collector):
    register(admin, TOKEN_A, "mr")
    register(second, TOKEN_B)
    register(collector, TOKEN_C)  # collectors see company notifications too
    deliver(client, FakeExpo())
    r = boss.post("/notifications", {"title_en": "Rates changed", "title_mr": "दर बदलले", "body_en": "Sync today", "audience": "all"})
    assert r.status_code == 200
    fake = FakeExpo()
    assert deliver(client, fake) == 1
    by_token = {m["to"]: m for m in fake.sent}
    assert set(by_token) == {TOKEN_A, TOKEN_B, TOKEN_C}
    assert by_token[TOKEN_A]["title"] == "दर बदलले" and by_token[TOKEN_A]["body"] == "Sync today"  # no Marathi body: English
    assert by_token[TOKEN_B]["title"] == "Rates changed"
    assert by_token[TOKEN_A]["data"] == {"type": "notification", "id": r.json()["seq"]}
    assert deliver(client, FakeExpo()) == 0  # never twice
    note = boss.get("/notifications").json()["items"][0]
    assert note["push_count"] == 3 and note["pushed_at"]


def test_targeted_notification_only_reaches_that_dairy(client, boss, admin, second):
    register(admin, TOKEN_A)
    register(second, TOKEN_B)
    deliver(client, FakeExpo())
    boss.post("/notifications", {"title_en": "For you", "audience": "dairies", "audience_values": [2]})
    fake = FakeExpo()
    deliver(client, fake)
    assert [m["to"] for m in fake.sent] == [TOKEN_B]


def test_signed_out_and_dead_phones_stop_receiving(client, boss, admin, second):
    register(admin, TOKEN_A)
    register(second, TOKEN_B)
    deliver(client, FakeExpo())
    boss.post("/notifications", {"title_en": "One"})
    deliver(client, FakeExpo(dead={TOKEN_B}))  # TOKEN_B's app was uninstalled
    assert admin.post("/push/unregister", {"token": TOKEN_A}).status_code == 200  # signed out
    boss.post("/notifications", {"title_en": "Two"})
    fake = FakeExpo()
    deliver(client, fake)
    assert fake.sent == []


def test_scheduled_notification_is_pushed_when_due(client, boss, admin):
    register(admin, TOKEN_A)
    deliver(client, FakeExpo())
    when = (utcnow() + timedelta(hours=2)).isoformat() + "Z"
    r = boss.post("/notifications", {"title_en": "Later", "scheduled_at": when})
    fake = FakeExpo()
    deliver(client, fake)
    assert fake.sent == []  # not yet
    with client.app_ref.state.session_factory() as s:
        s.get(Notification, r.json()["id"]).scheduled_at = utcnow() - timedelta(minutes=1)
        s.commit()
    deliver(client, fake)
    assert [m["title"] for m in fake.sent] == ["Later"]


def test_send_failure_does_not_break_or_retry(client, boss, admin):
    register(admin, TOKEN_A)
    deliver(client, FakeExpo())
    boss.post("/notifications", {"title_en": "Down"})

    def broken(_):
        raise OSError("expo unreachable")
    assert deliver(client, broken) == 1  # claimed; the app's background check still shows it
    fake = FakeExpo()
    deliver(client, fake)
    assert fake.sent == []


def test_phone_can_turn_categories_off_but_not_alerts(client, boss, admin, second):
    admin.post("/push/token", {"token": TOKEN_A, "platform": "android", "lang": "en", "muted": ["offer", "alert", "junk"]})
    register(second, TOKEN_B)
    deliver(client, FakeExpo())
    boss.post("/notifications", {"title_en": "Feed offer", "category": "offer", "audience": "all"})
    fake = FakeExpo()
    deliver(client, fake)
    assert {m["to"] for m in fake.sent} == {TOKEN_B}  # turned off on A
    boss.post("/notifications", {"title_en": "Server down tonight", "category": "alert", "audience": "all"})
    fake = FakeExpo()
    deliver(client, fake)
    assert {m["to"] for m in fake.sent} == {TOKEN_A, TOKEN_B}  # alerts cannot be turned off
    register(admin, TOKEN_A)  # an older app without "muted" keeps the choice
    with client.app_ref.state.session_factory() as s:
        assert s.query(PushToken).filter_by(token=TOKEN_A).one().muted == "offer"


def test_notification_button_is_checked_and_reaches_the_app(client, boss, admin):
    bad = boss.post("/notifications", {"title_en": "x", "cta_label_en": "Open", "cta_url": "http://evil.example"})
    assert bad.json()["error"]["code"] == "invalid_url"
    assert boss.post("/notifications", {"title_en": "x", "cta_url": "mydairy://nowhere", "cta_label_en": "Go"}).json()["error"]["code"] == "invalid_url"
    assert boss.post("/notifications", {"title_en": "x", "cta_url": "https://example.com"}).json()["error"]["code"] == "required"
    assert boss.post("/notifications", {"title_en": "x", "cta_label_en": "Go"}).json()["error"]["code"] == "required"
    ok = boss.post("/notifications", {"title_en": "Renew", "category": "subscription", "cta_label_en": "Renew now",
                                      "cta_label_mr": "नूतनीकरण", "cta_url": "mydairy://subscription"})
    assert ok.status_code == 200
    mine = [n for n in admin.get("/content").json()["notifications"] if n["title_en"] == "Renew"][0]
    assert mine["cta_url"] == "mydairy://subscription" and mine["cta_label_mr"] == "नूतनीकरण"
