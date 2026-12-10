"""Plans, subscriptions, plan enforcement on sync, collectors and payments."""
from datetime import date, timedelta

import pytest
from conftest import LOC, Api, add_customer, collect, login, uid
from sqlalchemy import select

from mydairy import billing
from mydairy.errors import DomainError
from mydairy.schema import Payment, Plan, Subscription, SubscriptionEvent


@pytest.fixture
def db(client):
    with client.app_ref.state.session_factory() as s:
        yield s


def set_sub(db, **values):
    sub = db.get(Subscription, 1)
    for k, v in values.items():
        setattr(sub, k, v)
    db.commit()


def make_plan(db, **values) -> Plan:
    data = {"code": uid()[:8], "name_en": "Test", "price_monthly": 500, "price_yearly": 5000, "grace_days": 7,
            "features": ["bills", "cattle_feed", "analytics"], **values}
    p = billing.save_plan(db, data)
    db.commit()
    return p


def expire(db, days_past_grace=1):
    """Ends the plan so that read-only started `days_past_grace` days ago (1 = since today)."""
    grace = db.get(Plan, db.get(Subscription, 1).plan_id).grace_days
    set_sub(db, ends_on=billing.today() - timedelta(days=grace + days_past_grace))


# ---------- trial and status ----------
def test_setup_starts_default_trial(admin):
    sub = admin.get("/subscription").json()
    assert sub["status"] == "trial" and sub["read_only"] is False
    assert sub["plan"]["code"] == "trial" and sub["days_left"] == 14
    assert sub["usage"] == {"collectors": 0, "customers": 0}
    assert "renew" in sub


def test_collector_gets_status_without_usage(collector):
    sub = collector.get("/subscription").json()
    assert sub["status"] == "trial"
    assert "usage" not in sub and "renew" not in sub


def test_pull_carries_subscription(admin):
    assert admin.get("/sync/pull").json()["subscription"]["status"] == "trial"


def test_grace_period_still_works(admin, db):
    set_sub(db, ends_on=billing.today() - timedelta(days=2))
    assert admin.get("/subscription").json()["status"] == "grace"
    assert add_customer(admin)


# ---------- read-only after grace ----------
def test_expired_refuses_new_entries_until_renewed(admin, db):
    c = add_customer(admin)
    expire(db)
    assert admin.get("/subscription").json()["status"] == "expired"
    op_id = uid()
    payload = {"id": uid(), "customer_id": c["id"], "date": "2025-01-10", "shift": "day", "qty": 10, "fat": 3.5, "snf": 8.0}
    res = admin.op("collection.create", payload, op_id=op_id)
    assert res["status"] == "rejected" and res["error"]["code"] == "subscription_read_only"

    billing.record_payment(db, 1, {"plan_id": 1, "months": 1, "amount": 100, "method": "upi"})
    db.commit()
    res = admin.op("collection.create", payload, op_id=op_id)  # same operation sent again after renewal
    assert res["status"] == "applied", res


def test_read_only_still_settles_farmers(admin, db):
    c = add_customer(admin)
    assert collect(admin, c["id"])["status"] == "applied"
    expire(db)
    pay = admin.op("ledger.payment", {"id": uid(), "customer_id": c["id"], "amount": 50, "date": "2025-01-11", "method": "cash"})
    assert pay["status"] == "applied", pay
    bill = admin.op("bill.create", {"id": uid(), "customer_id": c["id"], "start": "2025-01-01", "end": "2025-01-10"})
    assert bill["status"] == "applied", bill
    assert admin.op("customer.create", {"id": uid(), "name": "New"})["error"]["code"] == "subscription_read_only"


def test_offline_collection_saved_before_cutoff_is_accepted(admin, db):
    c = add_customer(admin)
    expire(db, days_past_grace=1)  # read-only since India midnight today
    cutoff = billing._ist_midnight_utc(billing.today())
    before = (cutoff - timedelta(hours=1)).isoformat() + "Z"
    assert collect(admin, c["id"], client_created_at=before)["status"] == "applied"
    after = (cutoff + timedelta(minutes=1)).isoformat() + "Z"
    assert collect(admin, c["id"], client_created_at=after)["error"]["code"] == "subscription_read_only"


def test_offline_collection_too_late_is_refused(admin, db):
    c = add_customer(admin)
    expire(db, days_past_grace=billing.LATE_SYNC_DAYS + 1)
    old = (billing._ist_midnight_utc(billing.today()) - timedelta(days=30)).isoformat() + "Z"
    assert collect(admin, c["id"], client_created_at=old)["error"]["code"] == "subscription_read_only"


def test_suspended_dairy_is_read_only(admin, db):
    from mydairy.schema import utcnow
    set_sub(db, suspended_at=utcnow(), suspend_reason="Unpaid")
    res = admin.op("customer.create", {"id": uid(), "name": "X"})
    assert res["error"]["code"] == "subscription_suspended"
    assert admin.get("/subscription").json()["read_only"] is True


# ---------- limits and features ----------
def test_customer_limit(admin, db):
    set_sub(db, plan_id=make_plan(db, max_customers=1).id)
    first = add_customer(admin, "A")
    res = admin.op("customer.create", {"id": uid(), "name": "B"})
    assert res["error"]["code"] == "plan_limit_customers"
    assert admin.op("customer.update", {"id": first["id"], "active": False})["status"] == "applied"
    assert add_customer(admin, "B")  # deactivating frees the place
    res = admin.op("customer.update", {"id": first["id"], "active": True})
    assert res["error"]["code"] == "plan_limit_customers"


def test_feature_not_in_plan(admin, db):
    set_sub(db, plan_id=make_plan(db, features=["bills"]).id)
    res = admin.op("feed.product.save", {"id": uid(), "name": "Dan", "category": "feed", "price": 1200})
    assert res["error"]["code"] == "feature_not_in_plan"


# ---------- collectors ----------
def test_collectors_add_limit_deactivate(client, admin, db):
    set_sub(db, plan_id=make_plan(db, max_collectors=1).id)
    r = admin.post("/dairy/collectors", {"phone": "9123456780", "name": "Amol"})
    assert r.status_code == 200, r.text
    amol = r.json()
    r = admin.post("/dairy/collectors", {"phone": "9123456781", "name": "Rohit"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "plan_limit_collectors"

    # the collector signs in with that number and is a Milk Collector of this dairy
    tok = login(client, "9123456780")
    assert tok["user"]["role"] == "milk_collector" and tok["user"]["dairy_id"] == 1
    col = Api(client, tok["access_token"])
    c = add_customer(admin)
    today = billing.today().isoformat()
    assert col.op("collection.create", {"id": uid(), "customer_id": c["id"], "date": today, "shift": "day",
                                        "qty": 5, "fat": 3.5, "snf": 8.0})["status"] == "applied"
    listed = admin.get("/dairy/collectors").json()
    assert listed["seats"] == {"used": 1, "limit": 1}
    assert listed["items"][0]["today"]["collections"] == 1 and listed["items"][0]["today"]["litres"] == 5

    assert admin.patch(f"/dairy/collectors/{amol['id']}", {"active": False}).json()["active"] is False
    assert col.get("/me").status_code in (401, 403)  # signed out at once
    assert admin.post("/dairy/collectors", {"phone": "9123456781", "name": "Rohit"}).status_code == 200  # seat freed
    r = admin.patch(f"/dairy/collectors/{amol['id']}", {"active": True})
    assert r.status_code == 403 and r.json()["error"]["code"] == "plan_limit_collectors"


def test_collector_rules(client, admin, collector):
    assert collector.get("/dairy/collectors").status_code == 403
    assert collector.post("/dairy/collectors", {"phone": "9000000001", "name": "X"}).status_code == 403
    r = admin.post("/dairy/collectors", {"phone": "9123456780", "name": "Again"})  # the fixture collector's number
    assert r.json()["error"]["code"] == "collector_exists"
    other = Api(client, login(client, "9811111111")["access_token"])
    assert other.post("/setup", {"user_name": "B", "dairy_name": "Other Dairy", **LOC}).status_code == 200
    r = admin.post("/dairy/collectors", {"phone": "9811111111", "name": "Owner elsewhere"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "phone_in_use"
    assert admin.post("/dairy/collectors", {"phone": "12345", "name": "Bad"}).json()["error"]["code"] == "invalid_phone"


def test_expired_dairy_cannot_add_collectors(admin, db):
    expire(db)
    r = admin.post("/dairy/collectors", {"phone": "9123456780", "name": "Amol"})
    assert r.json()["error"]["code"] == "subscription_read_only"


# ---------- payments ----------
def test_payment_extends_and_numbers_receipts(admin, db):
    pro = make_plan(db, code="pro", price_monthly=1199, price_yearly=11988)
    t = billing.today()
    p1 = billing.record_payment(db, 1, {"plan_id": pro.id, "months": 12, "method": "upi", "reference": "UTR1"})
    db.commit()
    assert p1.amount_paise == 11988_00 and p1.status == "paid" and p1.receipt_no == "MD-0001"
    assert p1.period_start == t  # paying during a trial starts today
    sub = db.get(Subscription, 1)
    assert sub.plan_id == pro.id and sub.cycle == "yearly" and sub.ends_on == billing.add_months(t, 12) - timedelta(days=1)

    # a renewal while still paid continues after the last paid day, at the amount actually received
    p2 = billing.record_payment(db, 1, {"plan_id": pro.id, "months": 6, "amount": 6499, "method": "cash"})
    db.commit()
    assert p2.receipt_no == "MD-0002" and p2.amount_paise == 6499_00
    assert p2.period_start == p1.period_end + timedelta(days=1)
    assert db.get(Subscription, 1).ends_on == p2.period_end
    assert admin.get("/subscription").json()["plan"]["code"] == "pro"


def test_pending_payment_extends_only_when_marked_paid(admin, db):
    before = db.get(Subscription, 1).ends_on
    p = billing.record_payment(db, 1, {"plan_id": 1, "months": 3, "amount": 300, "method": "bank", "status": "pending"})
    db.commit()
    assert db.get(Subscription, 1).ends_on == before
    billing.mark_paid(db, p.id)
    billing.mark_paid(db, p.id)  # twice is harmless
    db.commit()
    assert db.get(Subscription, 1).ends_on == p.period_end
    kinds = db.scalars(select(SubscriptionEvent.kind).where(SubscriptionEvent.dairy_id == 1)).all()
    assert kinds.count("payment_applied") == 1 and "trial_started" in kinds


def test_payment_validation(admin, db):
    with pytest.raises(DomainError) as e:
        billing.record_payment(db, 1, {"plan_id": 1, "months": 1, "method": "upi"})  # trial plan list price is ₹0
    assert e.value.code == "invalid_amount"
    for bad in ({"months": 0}, {"months": 37}, {"method": "cheque"}, {"plan_id": 999}):
        with pytest.raises(DomainError):
            billing.record_payment(db, 1, {"plan_id": 1, "months": 1, "amount": 100, "method": "upi", **bad})
    db.rollback()
    assert db.scalar(select(Payment.id)) is None


def test_add_months_clamps_to_month_end():
    assert billing.add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert billing.add_months(date(2026, 12, 8), 3) == date(2027, 3, 8)


# ---------- plans ----------
def test_plan_validation_and_single_default(admin, db):
    with pytest.raises(DomainError) as e:
        billing.save_plan(db, {"code": "x", "name_en": "X", "grace_days": 45})
    assert e.value.code == "out_of_range"
    db.rollback()
    with pytest.raises(DomainError):
        billing.save_plan(db, {"code": "y", "name_en": "Y", "features": ["sms"]})
    db.rollback()
    new = make_plan(db, code="trial2", is_default_trial=True)
    assert db.scalars(select(Plan.code).where(Plan.is_default_trial.is_(True))).all() == ["trial2"]
    with pytest.raises(DomainError) as e:
        billing.save_plan(db, {"archived": True}, new.id)
    assert e.value.code == "plan_is_default"


def test_migration_gives_existing_dairies_a_trial(tmp_path):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    from mydairy.db import BACKEND_DIR
    url = f"sqlite:///{tmp_path}/m.db"
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0006")
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(text("""INSERT INTO dairies (name, logo_url, state, district_code, district_name, taluka_code, taluka_name,
                          village_code, village_name, village_name_mr, rev, created_at, updated_at)
                          VALUES ('Old', '', 'Maharashtra', '1', 'D', '2', 'T', '3', 'V', '', 0, '2026-01-01', '2026-01-01')"""))
    command.upgrade(cfg, "head")
    with eng.connect() as c:
        ends = c.execute(text("SELECT ends_on FROM subscriptions WHERE dairy_id = 1")).scalar()
    assert date.fromisoformat(str(ends)) == billing.today() + timedelta(days=89)
    command.downgrade(cfg, "0006")
    command.upgrade(cfg, "head")


# ---------- gaps closed: customer limit on reactivation, collector numbers ----------
def test_collection_for_inactive_customer_over_limit_keeps_them_inactive(admin, db):
    set_sub(db, plan_id=make_plan(db, max_customers=1).id)
    a = add_customer(admin, "A")
    assert admin.op("customer.update", {"id": a["id"], "active": False})["status"] == "applied"
    add_customer(admin, "B")
    res = collect(admin, a["id"])
    assert res["status"] == "applied"  # the milk is recorded and paid for
    pulled = {c["id"]: c for c in admin.get("/sync/pull").json()["customers"]}
    assert pulled[a["id"]]["active"] is False  # but A does not take a second active place


def test_collection_reactivates_customer_when_plan_has_room(admin):
    a = add_customer(admin, "A")
    admin.op("customer.update", {"id": a["id"], "active": False})
    collect(admin, a["id"])
    assert {c["id"]: c for c in admin.get("/sync/pull").json()["customers"]}[a["id"]]["active"] is True


def test_deactivated_collector_number_can_join_another_dairy(client, admin, db):
    amol = admin.post("/dairy/collectors", {"phone": "9123456780", "name": "Amol"}).json()
    admin.patch(f"/dairy/collectors/{amol['id']}", {"active": False})
    other = Api(client, login(client, "9811111111")["access_token"])
    other.post("/setup", {"user_name": "B", "dairy_name": "Other Dairy", **LOC})
    r = other.post("/dairy/collectors", {"phone": "9123456780", "name": "Amol K"})
    assert r.status_code == 200, r.text
    assert r.json()["id"] != amol["id"]  # a new account; the old one keeps the first dairy's history
    tok = login(client, "9123456780")
    assert tok["user"]["dairy_id"] == 2 and tok["user"]["role"] == "milk_collector"
    old = admin.get("/dairy/collectors").json()["items"]
    assert [(c["name"], c["active"]) for c in old] == [("Amol", False)]
    r = admin.patch(f"/dairy/collectors/{amol['id']}", {"active": True})  # now in use elsewhere
    assert r.status_code == 409 and r.json()["error"]["code"] == "phone_in_use"


def test_reactivating_collector_keeps_same_account(client, admin):
    amol = admin.post("/dairy/collectors", {"phone": "9123456780", "name": "Amol"}).json()
    admin.patch(f"/dairy/collectors/{amol['id']}", {"active": False})
    again = admin.post("/dairy/collectors", {"phone": "9123456780", "name": "Amol"}).json()
    assert again["id"] == amol["id"] and again["active"] is True


def test_unused_signup_number_can_be_added_as_collector(client, admin):
    stray = login(client, "9123456780")  # signed in, never set up a dairy
    r = admin.post("/dairy/collectors", {"phone": "9123456780", "name": "Amol"})
    assert r.status_code == 200, r.text
    assert Api(client, stray["access_token"]).get("/me").status_code in (401, 403)  # the unused account is closed
    tok = login(client, "9123456780")
    assert tok["user"]["role"] == "milk_collector" and tok["user"]["dairy_id"] == 1


def test_removed_collector_signing_in_starts_fresh(client, admin):
    amol = admin.post("/dairy/collectors", {"phone": "9123456780", "name": "Amol"}).json()
    admin.patch(f"/dairy/collectors/{amol['id']}", {"active": False})
    tok = login(client, "9123456780")
    assert "access_token" in tok and tok["user"]["dairy_id"] is None  # not locked out of MyDairy


# ---------- the owner's plan picker and UPI payments sent from the app ----------
def test_owner_sees_buyable_plans_only(admin, collector, db):
    pro = make_plan(db, code="pro", name_en="Pro", price_monthly=499, price_yearly=4990, description_en="For big dairies")
    make_plan(db, code="hidden", visible=False)
    make_plan(db, code="free", price_monthly=0, price_yearly=0)
    items = admin.get("/plans").json()["items"]
    assert [p["code"] for p in items] == ["pro"]  # not the trial, hidden or free plans
    assert items[0]["price_yearly"] == 4990 and items[0]["description_en"] == "For big dairies" and items[0]["id"] == pro.id
    assert collector.get("/plans").status_code == 403
    assert collector.get("/subscription/payments").status_code == 403


def test_owner_sends_upi_reference_then_staff_confirm(admin, collector, db):
    pro = make_plan(db, code="pro", price_monthly=499, price_yearly=4990)
    before = db.get(Subscription, 1).ends_on
    r = admin.post("/subscription/payments", {"plan_id": pro.id, "months": 12, "reference": " 6341 9820 4512 "})
    assert r.status_code == 200, r.text
    pay = r.json()
    assert pay["status"] == "pending" and pay["amount"] == 4990 and pay["reference"] == "634198204512" and pay["method"] == "upi"
    assert "note" not in pay and db.get(Subscription, 1).ends_on == before  # nothing changes until staff check it

    again = admin.post("/subscription/payments", {"plan_id": pro.id, "months": 1, "reference": "999999999999"})
    assert again.status_code == 409 and again.json()["error"]["code"] == "payment_pending"
    assert collector.post("/subscription/payments", {"plan_id": pro.id, "months": 1, "reference": "888888888888"}).status_code == 403

    billing.mark_paid(db, pay["id"])
    db.commit()
    listed = admin.get("/subscription/payments").json()["items"]
    assert len(listed) == 1 and listed[0]["status"] == "paid" and listed[0]["paid_at"]
    assert admin.get("/subscription").json()["plan"]["code"] == "pro"

    dup = admin.post("/subscription/payments", {"plan_id": pro.id, "months": 1, "reference": "634198204512"})
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "reference_used"


def test_owner_payment_validation(admin, db):
    pro = make_plan(db, code="pro", price_monthly=499, price_yearly=0)
    cases = [({"plan_id": 1, "months": 1, "reference": "123456789012"}, "plan_not_found"),  # the free trial
             ({"plan_id": pro.id, "months": 3, "reference": "123456789012"}, "invalid_months"),
             ({"plan_id": pro.id, "months": 12, "reference": "123456789012"}, "plan_not_found"),  # no yearly price
             ({"plan_id": pro.id, "months": 1, "reference": "12-34"}, "invalid_reference"),
             ({"plan_id": pro.id, "months": 1}, "invalid_reference")]
    for body, code in cases:
        r = admin.post("/subscription/payments", body)
        assert r.status_code >= 400 and r.json()["error"]["code"] == code, (body, r.text)
    assert admin.get("/subscription/payments").json()["items"] == []
