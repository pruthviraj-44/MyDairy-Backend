"""Admin panel staff sign-in, roles, payments recorded by staff, staff-managed collectors and the activity log."""
from datetime import timedelta

import pytest
from conftest import P
from sqlalchemy import select

from mydairy.schema import StaffSession
from mydairy.staff import StaffService

PW = "first-temp-pass"
NEW_PW = "my-own-pass-123"


class Staff:
    def __init__(self, client, token):
        self.c, self.h = client, {"Authorization": f"Bearer {token}"}

    def get(self, path, **params):
        return self.c.get(P + "/admin" + path, params=params, headers=self.h)

    def post(self, path, body=None):
        return self.c.post(P + "/admin" + path, json=body or {}, headers=self.h)

    def patch(self, path, body):
        return self.c.patch(P + "/admin" + path, json=body, headers=self.h)


def make_staff(client, email, role="super_admin"):
    with client.app_ref.state.session_factory() as s:
        StaffService(client.app_ref.state.settings).create_staff(s, None, {"email": email, "name": email.split("@")[0], "role": role,
                                                                           "password": PW})
        s.commit()


def staff_login(client, email, password=PW):
    return client.post(P + "/admin/auth/login", json={"email": email, "password": password})


def ready(client, email, role="super_admin") -> Staff:
    """A staff member who signed in and chose their own password."""
    make_staff(client, email, role)
    st = Staff(client, staff_login(client, email).json()["token"])
    assert st.post("/auth/password", {"current": PW, "new": NEW_PW}).status_code == 200
    return st


@pytest.fixture
def boss(client):
    return ready(client, "anita@mydairy.in")


# ---------- sign-in ----------
def test_temporary_password_must_be_changed(client):
    make_staff(client, "anita@mydairy.in")
    r = staff_login(client, "Anita@MyDairy.in ")
    assert r.status_code == 200 and r.json()["staff"]["must_change_password"] is True
    st = Staff(client, r.json()["token"])
    assert st.get("/payments").json()["error"]["code"] == "password_change_required"
    assert st.post("/auth/password", {"current": PW, "new": "short"}).json()["error"]["code"] == "weak_password"
    assert st.post("/auth/password", {"current": PW, "new": NEW_PW}).json()["must_change_password"] is False
    assert st.get("/payments").status_code == 200
    assert staff_login(client, "anita@mydairy.in", NEW_PW).status_code == 200


def test_wrong_password_and_lockout(client):
    make_staff(client, "anita@mydairy.in")
    unknown = staff_login(client, "nobody@mydairy.in")
    wrong = staff_login(client, "anita@mydairy.in", "wrong-password")
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json() == wrong.json()  # does not reveal which emails exist
    for _ in range(4):
        staff_login(client, "anita@mydairy.in", "wrong-password")
    assert staff_login(client, "anita@mydairy.in").json()["error"]["code"] == "account_locked"  # even the right one, for now


def test_session_idle_timeout_and_logout(client, boss):
    assert boss.get("/auth/me").status_code == 200
    with client.app_ref.state.session_factory() as s:
        for sess in s.scalars(select(StaffSession)).all():
            sess.last_seen_at -= timedelta(hours=13)
        s.commit()
    assert boss.get("/auth/me").status_code == 401
    st = Staff(client, staff_login(client, "anita@mydairy.in", NEW_PW).json()["token"])
    assert st.post("/auth/logout").status_code == 200
    assert st.get("/auth/me").status_code == 401
    assert Staff(client, "made-up-token").get("/auth/me").status_code == 401
    assert client.get(P + "/admin/auth/me").status_code == 401


def test_dairy_app_token_is_not_a_staff_token(client, admin):
    assert Staff(client, admin.h["Authorization"].split()[1]).get("/auth/me").status_code == 401


# ---------- roles ----------
def test_roles(client, boss, admin):
    support = ready(client, "sneha@mydairy.in", "support")
    finance = ready(client, "rahul@mydairy.in", "finance")
    pay = {"dairy_id": 1, "plan_id": 1, "months": 1, "amount": 100, "method": "upi"}
    assert support.get("/payments").status_code == 200
    assert support.post("/payments", pay).status_code == 403
    assert finance.post("/payments", pay).status_code == 200
    names = finance.get("/staff").json()["items"]  # names for the activity filter, no emails
    assert names and all("email" not in x for x in names)
    assert finance.post("/staff", {"email": "x@mydairy.in", "name": "X", "role": "support", "password": "temp-pass-123"}).status_code == 403
    assert finance.post("/plans", {"code": "x", "name_en": "X"}).status_code == 403
    assert boss.post("/plans", {"code": "pro", "name_en": "Pro", "price_monthly": 1199}).status_code == 200


def test_staff_management(client, boss):
    r = boss.post("/staff", {"email": "rahul@mydairy.in", "name": "Rahul", "role": "finance", "password": "temp-pass-123"})
    assert r.status_code == 200 and r.json()["must_change_password"] is True
    rahul_id = r.json()["id"]
    assert boss.post("/staff", {"email": "rahul@mydairy.in", "name": "R", "role": "finance",
                                "password": "temp-pass-123"}).json()["error"]["code"] == "email_taken"
    rahul = Staff(client, staff_login(client, "rahul@mydairy.in", "temp-pass-123").json()["token"])
    rahul.post("/auth/password", {"current": "temp-pass-123", "new": NEW_PW})
    assert rahul.get("/plans").status_code == 200
    # a reset signs them out and makes them choose a new password again
    assert boss.patch(f"/staff/{rahul_id}", {"password": "another-temp-1"}).json()["must_change_password"] is True
    assert rahul.get("/plans").status_code == 401
    assert boss.patch(f"/staff/{rahul_id}", {"active": False}).json()["active"] is False
    assert staff_login(client, "rahul@mydairy.in", "another-temp-1").json()["error"]["code"] == "account_disabled"
    me = boss.get("/auth/me").json()
    assert boss.patch(f"/staff/{me['id']}", {"role": "finance"}).json()["error"]["code"] == "last_super_admin"


# ---------- payments by staff ----------
def test_record_payment_extends_and_is_logged(client, boss, admin):
    pro = boss.post("/plans", {"code": "pro", "name_en": "Pro", "price_monthly": 1199, "price_yearly": 11988}).json()
    r = boss.post("/payments", {"dairy_id": 1, "plan_id": pro["id"], "months": 3, "method": "upi", "reference": "UTR434109823411",
                                "note": "Paid via PhonePe"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["payment"]["amount"] == 3597 and body["payment"]["status"] == "paid"
    assert body["subscription"]["plan"]["code"] == "pro" and body["subscription"]["status"] == "active"
    assert admin.get("/subscription").json()["plan"]["code"] == "pro"  # the dairy sees it at once

    listed = boss.get("/payments", q="434109").json()
    assert listed["total"] == 1 and listed["items"][0]["dairy_name"] == "Shree Dairy"
    assert listed["items"][0]["recorded_by_name"] == "anita"
    log = boss.get("/activity", dairy_id=1).json()["items"]
    assert log[0]["action"] == "payment.recorded" and "₹3,597.00" in log[0]["summary"] and log[0]["staff_name"] == "anita"


def test_pending_then_paid_and_refund(client, boss, admin):
    r = boss.post("/payments", {"dairy_id": 1, "plan_id": 1, "months": 1, "amount": 599, "method": "bank", "status": "pending"}).json()
    pid, ends_before = r["payment"]["id"], r["subscription"]["ends_on"]
    assert boss.post(f"/payments/{pid}/status", {"status": "refunded"}).json()["error"]["code"] == "required"  # reason needed
    assert boss.post(f"/payments/{pid}/status", {"status": "refunded", "note": "x"}).json()["error"]["code"] == "invalid_transition"
    paid = boss.post(f"/payments/{pid}/status", {"status": "paid"}).json()
    assert paid["payment"]["status"] == "paid" and paid["subscription"]["ends_on"] != ends_before
    refunded = boss.post(f"/payments/{pid}/status", {"status": "refunded", "note": "Paid twice"}).json()
    assert refunded["payment"]["status"] == "refunded"
    assert boss.post(f"/payments/{pid}/status", {"status": "paid"}).json()["error"]["code"] == "payment_refunded"
    actions = [a["action"] for a in boss.get("/activity").json()["items"]]
    assert actions[:3] == ["payment.refunded", "payment.paid", "payment.recorded"]


def test_payment_errors(boss, admin):
    assert boss.post("/payments", {"dairy_id": 99, "plan_id": 1, "months": 1, "amount": 1, "method": "upi"}).status_code == 404
    assert boss.post("/payments", {"dairy_id": 1, "plan_id": 1, "months": 1, "amount": 1, "method": "cheque"}).status_code == 422


# ---------- collectors by staff ----------
def test_staff_add_collector(client, boss, admin):
    r = boss.post("/dairies/1/collectors", {"phone": "+91 91234 56780", "name": "Amol"})
    assert r.status_code == 200, r.text
    listed = boss.get("/dairies/1/collectors").json()
    assert listed["items"][0]["phone"] == "+919123456780" and listed["seats"]["used"] == 1
    assert admin.get("/dairy/collectors").json()["items"][0]["name"] == "Amol"  # the owner sees the same collector
    assert boss.patch(f"/dairies/1/collectors/{r.json()['id']}", {"active": False}).json()["active"] is False
    assert [a["action"] for a in boss.get("/activity").json()["items"]][:2] == ["collector.updated", "collector.added"]
    assert boss.get("/dairies/99/collectors").status_code == 404


def test_cli_creates_first_super_admin(tmp_path, monkeypatch):
    import io

    from mydairy import staff
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/cli.db")
    monkeypatch.setattr("sys.stdin", io.StringIO("cli-temp-pass-1\n"))
    assert staff._cli(["create", "--email", "boss@mydairy.in", "--name", "Boss", "--password-stdin"]) == 0
    from sqlalchemy import create_engine
    with create_engine(f"sqlite:///{tmp_path}/cli.db").connect() as c:
        assert c.exec_driver_sql("SELECT role, must_change_password FROM staff_users").one() == ("super_admin", 1)
