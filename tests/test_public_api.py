"""Public URL integration tests for MyDairy backend.

Run against the public preview URL (what the mobile app sees). Uses fresh
phone numbers in the 97000xxxxx range so we don't collide with the seeded
accounts (9811100001 Admin, 97xxx test numbers may already exist - we use
random high-entropy phones each run).
"""
from __future__ import annotations

import concurrent.futures
import os
import random
import uuid

import pytest
import requests

BASE = os.environ["EXPO_PUBLIC_BACKEND_URL"].rstrip("/") + "/api/v1"
TIMEOUT = 20
LOC = {"state": "Maharashtra", "district_code": "466", "taluka_code": "4201", "village_code": "557238"}


def uid() -> str:
    return str(uuid.uuid4())


def fresh_phone() -> str:
    # 97 prefix, 8 random digits -> 10-digit Indian mobile starting with 9
    return "97" + "".join(random.choices("0123456789", k=8))


def _req(method: str, path: str, token: str = "", **kw) -> requests.Response:
    headers = kw.pop("headers", {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return requests.request(method, BASE + path, headers=headers, timeout=TIMEOUT, **kw)


def otp_login(phone: str | None = None) -> tuple[str, str, dict]:
    phone = phone or fresh_phone()
    r = _req("POST", "/auth/otp/request", json={"phone": phone}).json()
    assert "demo_otp" in r, r
    v = _req("POST", "/auth/otp/verify", json={"challenge_id": r["challenge_id"], "otp": r["demo_otp"]})
    assert v.status_code == 200, v.text
    body = v.json()
    return body["access_token"], body["refresh_token"], body["user"]


def admin_setup(token: str, dairy_name: str = "TEST_Dairy") -> dict:
    r = _req("POST", "/setup", token, json={"user_name": "TEST_User", "dairy_name": dairy_name, **LOC})
    assert r.status_code in (200, 409), r.text
    return r.json()


def op(token: str, type_: str, payload: dict, op_id: str | None = None) -> dict:
    r = _req("POST", "/sync/push", token, json={"ops": [{"op_id": op_id or uid(), "type": type_, "payload": payload}]})
    assert r.status_code == 200, r.text
    return r.json()["results"][0]


# ------------------------------------------------------------------ fixtures
@pytest.fixture(scope="module")
def admin_token():
    tok, _, user = otp_login()
    if not user.get("setup_complete"):
        admin_setup(tok)
    return tok


# -------------------------------------------------------------- health / auth
class TestHealthAndAuth:
    def test_health(self):
        r = _req("GET", "/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"

    def test_unauthorized_shape(self):
        r = _req("GET", "/me")
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "unauthorized"
        r = _req("GET", "/me", "junk-token-xyz")
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "unauthorized"

    def test_otp_invalid_phone_422(self):
        assert _req("POST", "/auth/otp/request", json={"phone": "12345"}).status_code == 422

    def test_otp_wrong_otp_then_reuse_challenge(self):
        phone = fresh_phone()
        r = _req("POST", "/auth/otp/request", json={"phone": phone}).json()
        bad_otp = "000000" if r["demo_otp"] != "000000" else "111111"
        bad = _req("POST", "/auth/otp/verify", json={"challenge_id": r["challenge_id"], "otp": bad_otp})
        assert bad.status_code == 400 and bad.json()["error"]["code"] == "otp_invalid"
        ok = _req("POST", "/auth/otp/verify", json={"challenge_id": r["challenge_id"], "otp": r["demo_otp"]})
        assert ok.status_code == 200
        # Replay same challenge -> 400
        again = _req("POST", "/auth/otp/verify", json={"challenge_id": r["challenge_id"], "otp": r["demo_otp"]})
        assert again.status_code == 400

    def test_refresh_rotation_and_reuse_revokes(self):
        _, refresh, _ = otp_login()
        r1 = _req("POST", "/auth/refresh", json={"refresh_token": refresh})
        assert r1.status_code == 200
        new_refresh = r1.json()["refresh_token"]
        # Reuse OLD -> 401
        assert _req("POST", "/auth/refresh", json={"refresh_token": refresh}).status_code == 401
        # Newer one should also be revoked by reuse detection
        assert _req("POST", "/auth/refresh", json={"refresh_token": new_refresh}).status_code == 401


# -------------------------------------------------------------- setup gating
class TestSetupGating:
    def test_fresh_user_needs_setup(self):
        tok, _, user = otp_login()
        assert user["setup_complete"] is False
        r = _req("GET", "/me", tok).json()
        assert r["setup_complete"] is False
        g = _req("GET", "/customers", tok)
        assert g.status_code == 409 and g.json()["error"]["code"] == "setup_required"

    def test_invalid_village_and_wrong_state(self):
        tok, _, _ = otp_login()
        bad = _req("POST", "/setup", tok, json={"user_name": "A", "dairy_name": "D", **{**LOC, "village_code": "1"}})
        assert bad.status_code == 422 and bad.json()["error"]["code"] == "invalid_location"
        wrong_state = _req("POST", "/setup", tok, json={"user_name": "A", "dairy_name": "D", **{**LOC, "state": "Goa"}})
        assert wrong_state.status_code == 422

    def test_setup_once_then_blocked(self):
        tok, _, _ = otp_login()
        r1 = _req("POST", "/setup", tok, json={"user_name": "TEST_A", "dairy_name": "TEST_D1", **LOC})
        assert r1.status_code == 200
        r2 = _req("POST", "/setup", tok, json={"user_name": "TEST_A", "dairy_name": "TEST_D2", **LOC})
        assert r2.status_code == 409 and r2.json()["error"]["code"] == "setup_done"


# -------------------------------------------------------------- locations
class TestLocations:
    def test_locations_chain(self, admin_token):
        d = _req("GET", "/locations/districts", admin_token).json()["items"]
        assert len(d) == 35
        t = _req("GET", "/locations/talukas", admin_token, params={"district_code": "466"}).json()["items"]
        assert any(x["code"] == "4201" for x in t)
        v = _req("GET", "/locations/villages", admin_token, params={"taluka_code": "4201", "q": "Aag"}).json()["items"]
        assert any("aag" in x["name"].lower() for x in v)
        # Marathi search
        v_mr = _req("GET", "/locations/villages", admin_token, params={"taluka_code": "4201", "q": "आगार"}).json()["items"]
        assert len(v_mr) >= 1

    def test_talukas_require_valid_parent(self, admin_token):
        empty = _req("GET", "/locations/talukas", admin_token, params={"district_code": "99999"}).json()["items"]
        assert empty == []


# -------------------------------------------------------------- idempotency
class TestIdempotency:
    def test_same_op_id_multiple_times_sequential_and_batched(self, admin_token):
        cust = op(admin_token, "customer.create", {"id": uid(), "name": "TEST_Idem"})
        assert cust["status"] == "applied"
        cid = cust["data"]["customer"]["id"]

        op_id = uid()
        txn_id = uid()
        payload = {"id": txn_id, "customer_id": cid, "direction": "credit", "amount": 500, "reason": "TEST", "date": "2025-01-11"}

        first = op(admin_token, "ledger.adjust", payload, op_id)
        assert first["status"] == "applied" and first["duplicate"] is False

        for _ in range(3):
            r = op(admin_token, "ledger.adjust", payload, op_id)
            assert r["status"] == "applied" and r["duplicate"] is True
            assert r["data"] == first["data"]

        # Same op_id twice in one batch
        batch = _req("POST", "/sync/push", admin_token, json={"ops": [
            {"op_id": op_id, "type": "ledger.adjust", "payload": payload},
            {"op_id": op_id, "type": "ledger.adjust", "payload": payload},
        ]}).json()["results"]
        assert all(b["status"] == "applied" and b["duplicate"] is True for b in batch)

        # Different op_id reusing the same txn id -> conflict, no double-post
        clash = op(admin_token, "ledger.adjust", payload)
        assert clash["status"] == "rejected" and clash["error"]["code"] == "conflict"

        bal = _req("GET", f"/customers/{cid}/ledger", admin_token).json()
        assert bal["balance"] == 500.0
        assert len(bal["items"]) == 1

    def test_same_op_id_concurrent(self, admin_token):
        cust = op(admin_token, "customer.create", {"id": uid(), "name": "TEST_Concurrent"})
        cid = cust["data"]["customer"]["id"]
        op_id = uid()
        payload = {"id": uid(), "customer_id": cid, "direction": "credit", "amount": 100, "reason": "TEST", "date": "2025-01-11"}

        def send():
            return _req("POST", "/sync/push", admin_token, json={"ops": [
                {"op_id": op_id, "type": "ledger.adjust", "payload": payload},
            ]}).json()["results"][0]

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(lambda _: send(), range(8)))

        applied = [r for r in results if r.get("status") == "applied"]
        assert len(applied) == 8, results
        duplicates = sum(1 for r in applied if r.get("duplicate"))
        assert duplicates == 7, f"expected exactly 1 non-duplicate, got {8 - duplicates}"
        bal = _req("GET", f"/customers/{cid}/ledger", admin_token).json()["balance"]
        assert bal == 100.0

    def test_rejected_op_remembered(self, admin_token):
        op_id = uid()
        # unknown_operation -> rejection
        r1 = op(admin_token, "nope.nope", {}, op_id)
        assert r1["status"] == "rejected" and r1["duplicate"] is False
        r2 = op(admin_token, "nope.nope", {}, op_id)
        assert r2["status"] == "rejected" and r2["duplicate"] is True


# -------------------------------------------------------------- balance math
class TestBalanceMath:
    def test_collect_credit_payment_void(self, admin_token):
        c = op(admin_token, "customer.create", {"id": uid(), "name": "TEST_Bal"})
        cid = c["data"]["customer"]["id"]
        coll = op(admin_token, "collection.create", {
            "id": uid(), "customer_id": cid, "date": "2025-01-10", "shift": "day",
            "qty": 10, "fat": 3.5, "snf": 8.0,
        })
        assert coll["status"] == "applied"
        assert coll["data"]["collection"]["rate"] == 27.0
        assert coll["data"]["collection"]["amount"] == 270.0

        cr = op(admin_token, "ledger.adjust", {
            "id": uid(), "customer_id": cid, "direction": "credit", "amount": 500, "reason": "TEST_bonus", "date": "2025-01-11",
        })
        assert cr["data"]["balance"] == 770.0

        pay = op(admin_token, "ledger.payment", {
            "id": uid(), "customer_id": cid, "amount": 1000, "date": "2025-01-12",
        })
        assert pay["data"]["balance"] == -230.0  # negative allowed

        # Void twice; only one reversal
        col_id = coll["data"]["collection"]["id"]
        v1 = op(admin_token, "collection.void", {"id": col_id})
        assert v1["status"] == "applied"
        v2 = op(admin_token, "collection.void", {"id": col_id})
        assert v2["status"] == "applied"  # new op_id but internally no-op on already voided
        led = _req("GET", f"/customers/{cid}/ledger", admin_token).json()
        void_rows = [e for e in led["items"] if e["type"] == "collection_void"]
        assert len(void_rows) == 1, led
        assert led["balance"] == -500.0  # 500 credit - 1000 payment = -500 after void

    def test_customer_numbering_and_duplicate(self, admin_token):
        a = op(admin_token, "customer.create", {"id": uid(), "name": "TEST_NumA"})
        assert a["status"] == "applied"
        a_num = a["data"]["customer"]["number"]
        # user-assigned number
        taken = a_num + 10_000
        b = op(admin_token, "customer.create", {"id": uid(), "name": "TEST_NumB", "number": taken})
        assert b["status"] == "applied" and b["data"]["customer"]["number"] == taken
        dup = op(admin_token, "customer.create", {"id": uid(), "name": "TEST_Dup", "number": taken})
        assert dup["status"] == "rejected" and dup["error"]["code"] == "customer_number_taken"

    def test_collection_reactivates_inactive_customer(self, admin_token):
        c = op(admin_token, "customer.create", {"id": uid(), "name": "TEST_Deact"})
        cid = c["data"]["customer"]["id"]
        upd = op(admin_token, "customer.update", {"id": cid, "active": False})
        assert upd["data"]["customer"]["active"] is False
        coll = op(admin_token, "collection.create", {
            "id": uid(), "customer_id": cid, "date": "2025-01-10", "shift": "day",
            "qty": 5, "fat": 3.5, "snf": 8.0,
        })
        assert coll["status"] == "applied"
        all_items = _req("GET", "/customers", admin_token, params={"q": "TEST_Deact"}).json()["items"]
        assert any(x["id"] == cid and x["active"] for x in all_items)


# -------------------------------------------------------------- validation
class TestValidation:
    @pytest.fixture(scope="class")
    def cid(self, admin_token):
        r = op(admin_token, "customer.create", {"id": uid(), "name": "TEST_Val"})
        return r["data"]["customer"]["id"]

    @pytest.mark.parametrize("qty,code", [(-1, "invalid_qty"), (0, "invalid_qty"), ("nan", "invalid_number"), (99999, "invalid_qty")])
    def test_bad_qty(self, admin_token, cid, qty, code):
        r = op(admin_token, "collection.create", {
            "id": uid(), "customer_id": cid, "date": "2025-01-10", "shift": "day",
            "qty": qty, "fat": 3.5, "snf": 8.0,
        })
        assert r["status"] == "rejected" and r["error"]["code"] == code, r

    def test_future_date(self, admin_token, cid):
        r = op(admin_token, "collection.create", {
            "id": uid(), "customer_id": cid, "date": "2999-01-01", "shift": "day",
            "qty": 5, "fat": 3.5, "snf": 8.0,
        })
        assert r["error"]["code"] == "future_date"

    def test_below_base_quality(self, admin_token, cid):
        r = op(admin_token, "collection.create", {
            "id": uid(), "customer_id": cid, "date": "2025-01-10", "shift": "day",
            "qty": 5, "fat": 2.0, "snf": 8.0,
        })
        assert r["error"]["code"] == "below_base_quality"

    def test_bad_shift(self, admin_token, cid):
        r = op(admin_token, "collection.create", {
            "id": uid(), "customer_id": cid, "date": "2025-01-10", "shift": "noon",
            "qty": 5, "fat": 3.5, "snf": 8.0,
        })
        assert r["error"]["code"] == "invalid_shift"

    def test_non_uuid_ids(self, admin_token):
        r = op(admin_token, "customer.create", {"id": "not-a-uuid", "name": "X"})
        assert r["error"]["code"] == "invalid_id"

    def test_unknown_op_type(self, admin_token):
        r = op(admin_token, "wut.wut", {})
        assert r["error"]["code"] == "unknown_operation"

    def test_push_over_200_ops(self, admin_token):
        ops = [{"op_id": uid(), "type": "customer.update", "payload": {"id": uid()}} for _ in range(201)]
        r = _req("POST", "/sync/push", admin_token, json={"ops": ops})
        assert r.status_code == 422

    def test_very_long_strings(self, admin_token):
        r = op(admin_token, "customer.create", {"id": uid(), "name": "x" * 500})
        assert r["status"] == "rejected" and r["error"]["code"] == "too_long"


# -------------------------------------------------------------- isolation
class TestIsolation:
    def test_second_dairy_cannot_see_first(self, admin_token):
        c = op(admin_token, "customer.create", {"id": uid(), "name": "TEST_Secret"})
        cid = c["data"]["customer"]["id"]

        tok2, _, user2 = otp_login()
        if not user2.get("setup_complete"):
            r = _req("POST", "/setup", tok2, json={"user_name": "TEST_Other", "dairy_name": "TEST_Other_Dairy", **LOC})
            assert r.status_code == 200, r.text

        # Other dairy must not see first dairy's customer
        search = _req("GET", "/customers", tok2, params={"q": "TEST_Secret"}).json()
        assert not any(x["id"] == cid for x in search["items"])

        # Collections against another dairy's customer -> customer_not_found
        coll = op(tok2, "collection.create", {
            "id": uid(), "customer_id": cid, "date": "2025-01-10", "shift": "day",
            "qty": 5, "fat": 3.5, "snf": 8.0,
        })
        assert coll["status"] == "rejected" and coll["error"]["code"] == "customer_not_found"

        ledger = _req("GET", f"/customers/{cid}/ledger", tok2)
        assert ledger.status_code == 404


# -------------------------------------------------------------- sync pull
class TestSyncPull:
    def test_pull_cursor_paging(self, admin_token):
        first = _req("GET", "/sync/pull", admin_token, params={"since": 0, "limit": 2}).json()
        assert "cursor" in first and "has_more" in first
        seen = set()
        cur = 0
        for _ in range(200):
            page = _req("GET", "/sync/pull", admin_token, params={"since": cur, "limit": 2}).json()
            for col in page.get("collections", []):
                assert col["id"] not in seen, f"duplicate collection {col['id']} across pages"
                seen.add(col["id"])
            if not page["has_more"]:
                assert page["cursor"] >= cur
                break
            assert page["cursor"] > cur, "cursor must advance when has_more is true"
            cur = page["cursor"]


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
