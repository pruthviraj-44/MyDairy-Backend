"""Admin panel data and actions: overview, dairies, plan actions, reminders, ads, notifications, settings, receipts."""
import base64
from datetime import timedelta

import pytest
from conftest import LOC, Api, add_customer, collect, login, uid
from test_staff_admin import ready

from mydairy import billing
from mydairy.schema import Notification, Subscription, utcnow

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64).decode()
TODAY = billing.today()


@pytest.fixture
def boss(client):
    return ready(client, "anita@mydairy.in")


@pytest.fixture
def second(client, admin):
    """A second dairy (id 2) in another district."""
    api = Api(client, login(client, "9811111111")["access_token"])
    loc = {**LOC}
    r = api.post("/setup", {"user_name": "Mahesh", "dairy_name": "Sahyadri Milk", **loc})
    assert r.status_code == 200
    with client.app_ref.state.session_factory() as s:
        from mydairy.schema import Dairy
        d = s.get(Dairy, 2)
        d.district_code, d.district_name = "999", "Sangli"
        s.commit()
    return api


def set_end(client, dairy_id, ends_on):
    with client.app_ref.state.session_factory() as s:
        s.get(Subscription, dairy_id).ends_on = ends_on
        s.commit()


# ---------- overview and dairies ----------
def test_overview_and_dairies(client, boss, admin, second):
    set_end(client, 2, TODAY + timedelta(days=3))
    boss.post("/payments", {"dairy_id": 1, "plan_id": 1, "months": 1, "amount": 599, "method": "upi"})
    ov = boss.get("/overview").json()
    assert ov["total"] == 2 and sum(ov["by_status"].values()) == 2
    assert ov["expiring_count"] >= 1 and ov["revenue"]["this_month"] == 599 and len(ov["revenue"]["months"]) == 12
    assert ov["recent_payments"][0]["amount"] == 599

    listed = boss.get("/dairies").json()
    assert listed["total"] == 2 and listed["counts"]["all"] == 2
    row = next(x for x in listed["items"] if x["id"] == 1)
    assert row["owner"]["name"] == "Asha" and row["collectors"] == {"used": 0, "limit": None}
    assert row["last_seen_at"]  # the owner's app has been used
    assert boss.get("/dairies", q="sahyadri").json()["total"] == 1
    assert boss.get("/dairies", q="98111").json()["items"][0]["id"] == 2  # owner phone
    assert boss.get("/dairies", district_code="999").json()["total"] == 1
    assert [x["id"] for x in boss.get("/dairies", expiring=True).json()["items"]] == [2]
    csv = boss.get("/dairies/export.csv")
    assert csv.status_code == 200 and "Sahyadri Milk" in csv.text and csv.headers["content-type"].startswith("text/csv")


def test_dairy_detail(client, boss, admin):
    c = add_customer(admin)
    assert collect(admin, c["id"], qty=12, date=TODAY.isoformat(), milk_type="cow")["status"] == "applied"
    d = boss.get("/dairies/1").json()
    assert d["name"] == "Shree Dairy" and d["kpis"]["litres_this_month"] == 12 and d["customers"]["active"] == 1
    assert len(d["litres_by_day"]) == 30 and d["litres_by_day"][-1] == {"date": TODAY.isoformat(), "cow": 12.0, "buffalo": 0.0}
    assert d["subscription"]["status"] == "trial" and d["history"][0]["kind"] == "trial_started"
    assert boss.get("/dairies/99").status_code == 404


# ---------- plan actions ----------
def test_change_plan_now_and_at_renewal(client, boss, admin):
    pro = boss.post("/plans", {"code": "pro", "name_en": "Pro", "price_monthly": 1199, "max_customers": 500}).json()
    r = boss.post("/dairies/1/change-plan", {"plan_id": pro["id"], "when": "now"})
    assert r.status_code == 422  # a note is required
    d = boss.post("/dairies/1/change-plan", {"plan_id": pro["id"], "when": "now", "note": "Upgrade on call"}).json()
    assert d["plan"]["code"] == "pro" and admin.get("/subscription").json()["plan"]["code"] == "pro"
    basic = boss.post("/plans", {"code": "basic", "name_en": "Basic", "price_monthly": 599}).json()
    d = boss.post("/dairies/1/change-plan", {"plan_id": basic["id"], "when": "renewal", "note": "Downgrade next time"}).json()
    assert d["plan"]["code"] == "pro" and d["next_plan"]["name_en"] == "Basic"
    boss.post("/payments", {"dairy_id": 1, "plan_id": basic["id"], "months": 1, "method": "cash"})
    d = boss.get("/dairies/1").json()
    assert d["plan"]["code"] == "basic" and d["next_plan"] is None
    assert boss.get("/activity", dairy_id=1).json()["items"][-1]["action"] == "plan.changed"


def test_extend(client, boss, admin):
    end = TODAY + timedelta(days=13)
    d = boss.post("/dairies/1/extend", {"days": 7, "reason": "Diwali offer"}).json()
    assert d["ends_on"] == (end + timedelta(days=7)).isoformat()
    d = boss.post("/dairies/1/extend", {"months": 1, "reason": "Goodwill"}).json()
    assert d["ends_on"] == billing.add_months(end + timedelta(days=7), 1).isoformat()
    set_end(client, 1, TODAY - timedelta(days=60))  # long expired: extended from today
    d = boss.post("/dairies/1/extend", {"days": 7, "reason": "Restart"}).json()
    assert d["ends_on"] == (TODAY + timedelta(days=6)).isoformat() and d["status"] == "trial"
    assert boss.post("/dairies/1/extend", {"days": 7}).status_code == 422  # reason required
    assert "Extended plan to" in boss.get("/activity").json()["items"][0]["summary"]


def test_suspend_resume_affects_app(client, boss, admin):
    assert boss.post("/dairies/1/suspend", {"reason": "Unpaid"}).json()["status"] == "suspended"
    assert admin.op("customer.create", {"id": uid(), "name": "X"})["error"]["code"] == "subscription_suspended"
    assert boss.post("/dairies/1/suspend", {"reason": "Again"}).status_code == 409
    assert boss.post("/dairies/1/resume", {}).json()["status"] == "trial"
    assert add_customer(admin)


def test_bulk_extend_and_reminder(client, boss, admin, second):
    r = boss.post("/dairies/bulk/extend", {"dairy_ids": [1, 2], "days": 10, "reason": "Server outage"})
    assert r.json() == {"ok": True, "count": 2}
    assert all(x["ends_on"] == (TODAY + timedelta(days=23)).isoformat() for x in boss.get("/dairies").json()["items"])
    before = admin.get("/content").json()["notifications"]
    assert boss.post("/dairies/remind", {"dairy_ids": [1]}).json()["count"] == 1
    got = admin.get("/content", since_id=before[-1]["id"] if before else 0).json()["notifications"]
    assert [n["category"] for n in got] == ["subscription"] and got[0]["title_mr"]
    assert second.get("/content", since_id=before[-1]["id"] if before else 0).json()["notifications"] == []  # not dairy 2


def test_support_cannot_change_subscriptions(client, boss, admin):
    support = ready(client, "sneha@mydairy.in", "support")
    assert support.get("/dairies").status_code == 200
    for path, body in (("/dairies/1/extend", {"days": 1, "reason": "x"}), ("/dairies/1/suspend", {"reason": "x"}),
                       ("/dairies/remind", {"dairy_ids": [1]}), ("/notifications", {"title_en": "x"}), ("/ads", {"title_en": "x"})):
        assert support.post(path, body).status_code == 403, path


# ---------- ads ----------
def test_ads_audience_image_and_order(client, boss, admin, second):
    pro = boss.post("/plans", {"code": "pro", "name_en": "Pro", "price_monthly": 1199}).json()
    img = boss.post("/media", {"data": "data:image/png;base64," + PNG}).json()
    assert client.get(img["url"].split("testserver")[-1]).content.startswith(b"\x89PNG")
    assert boss.post("/media", {"data": base64.b64encode(b"<svg/>").decode()}).json()["error"]["code"] == "invalid_image"

    everyone = boss.post("/ads", {"title_en": "Feed offer", "title_mr": "ऑफर", "cta_url": "https://mydairy.in/offer",
                                  "image_id": img["id"]}).json()
    assert everyone["state"] == "live" and everyone["image_url"].endswith(img["id"])
    upgrade = boss.post("/ads", {"title_en": "Go Pro", "audience": "plan", "audience_values": [1]}).json()  # trial plan only
    boss.post("/ads", {"title_en": "Sangli camp", "audience": "district", "audience_values": ["999"]})
    assert boss.post("/ads", {"title_en": "Bad", "cta_url": "javascript:alert(1)"}).status_code == 422

    def titles(api):
        return [a["title_en"] for a in api.get("/content").json()["ads"] if not a["is_sample"]]
    assert titles(admin) == ["Feed offer", "Go Pro"]
    assert titles(second) == ["Feed offer", "Go Pro", "Sangli camp"]
    boss.post("/dairies/1/change-plan", {"plan_id": pro["id"], "note": "upgrade"})
    assert titles(admin) == ["Feed offer"]  # the upgrade ad follows the plan
    boss.post("/ads/reorder", {"ids": [upgrade["id"], everyone["id"]]})
    assert titles(second)[:2] == ["Go Pro", "Feed offer"]
    boss.patch(f"/ads/{everyone['id']}", {"active": False})
    assert "Feed offer" not in titles(second)
    future = (utcnow() + timedelta(days=2)).isoformat()
    assert boss.patch(f"/ads/{upgrade['id']}", {"starts_at": future}).json()["state"] == "scheduled"


# ---------- notifications ----------
def test_notifications_audience_schedule_cancel(client, boss, admin, second):
    last = max([n["id"] for n in admin.get("/content").json()["notifications"]] or [0])
    preview = boss.post("/notifications/preview-audience", {"audience": "district", "audience_values": ["999"]}).json()
    assert preview["count"] == 1 and "Sangli" in preview["label"]
    boss.post("/notifications", {"title_en": "Sangli only", "audience": "district", "audience_values": ["999"], "category": "offer"})
    later = (utcnow() + timedelta(hours=3)).isoformat()
    sched = boss.post("/notifications", {"title_en": "Tonight", "title_mr": "आज रात्री", "scheduled_at": later}).json()
    assert sched["status"] == "scheduled"
    boss.post("/notifications", {"title_en": "Everyone now"})
    assert [n["title_en"] for n in admin.get("/content", since_id=last).json()["notifications"]] == ["Everyone now"]
    seen = admin.get("/content", since_id=last).json()["notifications"][-1]["id"]

    with client.app_ref.state.session_factory() as s:  # the scheduled time arrives
        s.get(Notification, sched["id"]).scheduled_at = utcnow() - timedelta(minutes=1)
        s.commit()
    got = admin.get("/content", since_id=seen).json()["notifications"]
    assert [n["title_en"] for n in got] == ["Tonight"] and got[0]["id"] > seen  # not skipped by the app's cursor
    assert [n["title_en"] for n in second.get("/content", since_id=last).json()["notifications"]] == ["Sangli only", "Everyone now", "Tonight"]

    other = boss.post("/notifications", {"title_en": "Cancel me", "scheduled_at": later}).json()
    assert boss.post(f"/notifications/{other['id']}/cancel").json() == {"ok": True}
    assert boss.post(f"/notifications/{sched['id']}/cancel").status_code == 409  # already sent
    hist = boss.get("/notifications").json()["items"]
    assert "Cancel me" not in [n["title_en"] for n in hist]
    assert next(n for n in hist if n["title_en"] == "Sangli only")["recipient_count"] == 1
    assert boss.post("/notifications", {"title_en": "x", "audience": "district", "audience_values": ["000"]}).status_code == 422


# ---------- settings and receipts ----------
def test_settings_and_receipt(client, boss, admin):
    assert boss.patch("/settings", {"gstin": "123"}).json()["error"]["code"] == "invalid_gstin"
    s = boss.patch("/settings", {"company_name": "MyDairy Agritech Pvt. Ltd.", "gstin": "27aabcm4829k1z5", "upi_id": "mydairy@icici",
                                 "receipt_prefix": "MD-2026-"}).json()
    assert s["gstin"] == "27AABCM4829K1Z5"
    assert admin.get("/subscription").json()["renew"]["upi_id"] == "mydairy@icici"  # the app's renewal screen
    pay = boss.post("/payments", {"dairy_id": 1, "plan_id": 1, "months": 1, "amount": 599, "method": "upi", "reference": "UTR9"}).json()
    assert pay["payment"]["receipt_no"] == "MD-2026-0001"
    rec = boss.get(f"/payments/{pay['payment']['id']}").json()
    assert rec["company"]["gstin"] == "27AABCM4829K1Z5" and rec["dairy"]["owner_name"] == "Asha" and rec["recorded_by_name"] == "anita"
    summary = boss.get("/payments").json()["summary"]
    assert summary["collected_this_month"] == 599
    assert "MD-2026-0001" in boss.get("/payments/export.csv").text
    assert "settings.updated" in boss.get("/activity/export.csv").text or "Updated company settings" in boss.get("/activity/export.csv").text


def test_ad_links_open_app_screens_with_params(client, admin):
    boss = ready(client, "anita@mydairy.in")
    code = lambda r: r.json().get("error", {}).get("code")  # noqa: E731
    ok = boss.post("/ads", {"title_en": "Pro yearly", "cta_label_en": "Buy", "cta_url": "mydairy://checkout?plan=2&months=12"})
    assert ok.status_code == 200 and ok.json()["cta_url"] == "mydairy://checkout?plan=2&months=12"
    assert boss.post("/ads", {"title_en": "Bills", "cta_url": "mydairy://bills?cycle=prev&generate=1"}).status_code == 200
    assert code(boss.post("/ads", {"title_en": "x", "cta_url": "mydairy://admin-secret"})) == "invalid_url"
    assert code(boss.post("/ads", {"title_en": "x", "cta_url": "mydairy://plans?plan=2"})) == "invalid_url"  # plans takes no params
    assert code(boss.post("/ads", {"title_en": "x", "cta_url": "mydairy://checkout?plan"})) == "invalid_url"
    assert code(boss.post("/ads", {"title_en": "x", "cta_url": "http://example.com"})) == "invalid_url"
    note = boss.post("/notifications", {"title_en": "Feed day", "cta_label_en": "Give feed", "cta_url": "mydairy://feed?give=1"})
    assert note.status_code == 200 and note.json()["cta_url"] == "mydairy://feed?give=1"


def test_links_can_fill_forms_with_checked_values(client, admin):
    boss = ready(client, "anita@mydairy.in")
    code = lambda r: r.json().get("error", {}).get("code")  # noqa: E731
    good = ["mydairy://feed?add=1&name=Godrej%20Feed&category=feed&unit=bag&price=1350",
            "mydairy://rates?milk=buffalo&basePrice=52.5&baseFat=6.0&baseSnf=9",
            "mydairy://bill-settings?cycle=15", "mydairy://call?phone=9876543210",
            "mydairy://whatsapp?phone=919876543210&text=Hello%20MyDairy"]
    for url in good:
        assert boss.post("/notifications", {"title_en": "x", "cta_label_en": "Open", "cta_url": url}).status_code == 200, url
    bad = ["mydairy://feed?unit=tonne", "mydairy://rates?basePrice=abc", "mydairy://bill-settings?cycle=prev",
           "mydairy://bills?cycle=15", "mydairy://call", "mydairy://call?phone=12", "mydairy://checkout?months=6"]
    for url in bad:
        assert code(boss.post("/notifications", {"title_en": "x", "cta_label_en": "Open", "cta_url": url})) == "invalid_url", url
