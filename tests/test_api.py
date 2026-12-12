from dataclasses import replace
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from conftest import LOC, P, Api, add_customer, collect, login, uid
from mydairy.api import create_app
from mydairy.config import load_settings
from mydairy.rate_engine import RateEngine
from mydairy.schema import utcnow


def test_rate_engine_cumulative():
    e = RateEngine()
    assert e.rate(3.0, 8.0) == 25.0
    assert e.rate(3.5, 8.0) == 27.0
    assert e.rate(4.3, 8.0) == 30.10
    assert e.rate(3.0, 8.6) == 26.10
    assert e.rate(9.0, 8.0) == e.rate(7.0, 8.0)
    with pytest.raises(ValueError):
        e.rate(2.9, 8.0)


class TestAuth:
    def test_health_and_unauthorized(self, client):
        assert client.get(P + "/health").json()["status"] == "ok"
        assert client.get(P + "/me").status_code == 401
        assert client.get(P + "/me", headers={"Authorization": "Bearer junk"}).json()["error"]["code"] == "unauthorized"

    def test_otp_rules(self, client):
        assert client.post(P + "/auth/otp/request", json={"phone": "12345"}).status_code == 422
        r = client.post(P + "/auth/otp/request", json={"phone": "+91 98765-43210"}).json()
        bad = client.post(P + "/auth/otp/verify", json={"challenge_id": r["challenge_id"], "otp": "000000" if r["demo_otp"] != "000000" else "111111"})
        assert bad.status_code == 400 and bad.json()["error"]["code"] == "otp_invalid"
        ok = client.post(P + "/auth/otp/verify", json={"challenge_id": r["challenge_id"], "otp": r["demo_otp"]})
        assert ok.status_code == 200 and ok.json()["user"]["phone"] == "+919876543210"
        # one-time use
        assert client.post(P + "/auth/otp/verify", json={"challenge_id": r["challenge_id"], "otp": r["demo_otp"]}).status_code == 400

    def test_otp_attempt_lockout_and_rate_limit(self, client):
        r = client.post(P + "/auth/otp/request", json={"phone": "9876543210"}).json()
        wrong = "000000" if r["demo_otp"] != "000000" else "111111"
        for _ in range(5):
            client.post(P + "/auth/otp/verify", json={"challenge_id": r["challenge_id"], "otp": wrong})
        assert client.post(P + "/auth/otp/verify", json={"challenge_id": r["challenge_id"], "otp": r["demo_otp"]}).status_code == 400
        for _ in range(4):
            client.post(P + "/auth/otp/request", json={"phone": "9876543210"})
        assert client.post(P + "/auth/otp/request", json={"phone": "9876543210"}).status_code == 429

    def test_no_demo_otp_outside_demo_mode(self, tmp_path):
        cfg = replace(load_settings(), database_url=f"sqlite:///{tmp_path}/p.db", demo_mode=False)
        with TestClient(create_app(cfg)) as c:
            assert "demo_otp" not in c.post(P + "/auth/otp/request", json={"phone": "9876543210"}).json()

    def test_refresh_keeps_token_and_slides_expiry(self, client):
        t = login(client)
        from mydairy.schema import RefreshSession
        with client.app_ref.state.session_factory() as s:
            s.query(RefreshSession).update({"expires_at": utcnow() + timedelta(days=10)})
            s.commit()
        r1 = client.post(P + "/auth/refresh", json={"refresh_token": t["refresh_token"]})
        assert r1.status_code == 200 and r1.json()["refresh_token"] == t["refresh_token"]
        # the 30 days start again from this refresh
        with client.app_ref.state.session_factory() as s:
            assert s.query(RefreshSession).one().expires_at > utcnow() + timedelta(days=29)
        # a reply lost on the way (the phone still holds the same token) does not sign the phone out
        r2 = client.post(P + "/auth/refresh", json={"refresh_token": t["refresh_token"]})
        assert r2.status_code == 200
        assert Api(client, r2.json()["access_token"]).get("/me").status_code == 200

    def test_refresh_after_30_idle_days_is_rejected(self, client):
        t = login(client)
        from mydairy.schema import RefreshSession
        with client.app_ref.state.session_factory() as s:
            s.query(RefreshSession).update({"expires_at": utcnow() - timedelta(minutes=1)})
            s.commit()
        r = client.post(P + "/auth/refresh", json={"refresh_token": t["refresh_token"]})
        assert r.status_code == 401 and r.json()["error"]["code"] == "session_expired"

    def test_one_profile_one_session(self, client):
        old = login(client)
        old_api = Api(client, old["access_token"])
        assert old_api.get("/me").status_code == 200
        assert old_api.post("/push/token", {"token": "ExponentPushToken[oldphone0000000000]"}).status_code == 200

        new = login(client)  # the same number signs in on another phone
        new_api = Api(client, new["access_token"])
        # the old phone is out at once (not when its access token runs out) and is told why
        r = old_api.get("/me")
        assert r.status_code == 401 and r.json()["error"]["code"] == "signed_in_elsewhere"
        r = client.post(P + "/auth/refresh", json={"refresh_token": old["refresh_token"]})
        assert r.status_code == 401 and r.json()["error"]["code"] == "signed_in_elsewhere"
        # ...and that refresh attempt is not mistaken for token theft: the new phone keeps working
        assert new_api.get("/me").status_code == 200
        r = client.post(P + "/auth/refresh", json={"refresh_token": new["refresh_token"]})
        assert r.status_code == 200
        assert Api(client, r.json()["access_token"]).get("/me").status_code == 200
        # the old phone no longer gets this account's pushes
        from mydairy.schema import PushToken
        with client.app_ref.state.session_factory() as s:
            assert s.query(PushToken).filter_by(token="ExponentPushToken[oldphone0000000000]").one().active is False

    def test_refreshed_access_token_still_valid_and_logout_ends_it(self, client):
        t = login(client)
        r = client.post(P + "/auth/refresh", json={"refresh_token": t["refresh_token"]}).json()
        assert Api(client, t["access_token"]).get("/me").status_code == 200  # still within its lifetime after a refresh
        api = Api(client, r["access_token"])
        assert client.post(P + "/auth/logout", json={"refresh_token": r["refresh_token"]}).status_code == 200
        res = api.get("/me")
        assert res.status_code == 401 and res.json()["error"]["code"] == "unauthorized"


class TestSetup:
    def test_setup_required_then_once(self, client):
        api = Api(client, login(client)["access_token"])
        assert api.get("/me").json()["setup_complete"] is False
        assert api.get("/customers").json()["error"]["code"] == "setup_required"
        assert api.post("/setup", {"user_name": "A", "dairy_name": "", **LOC}).status_code == 422
        assert api.post("/setup", {"user_name": "A", "dairy_name": "D", **{**LOC, "village_code": "1"}}).json()["error"]["code"] == "invalid_location"
        assert api.post("/setup", {"user_name": "A", "dairy_name": "D", **{**LOC, "state": "Goa"}}).status_code == 422
        r = api.post("/setup", {"user_name": "Asha", "dairy_name": "Shree Dairy", **LOC}).json()
        assert r["dairy"]["district_name"] == "Ahilyanagar" and r["dairy"]["village_name"] == "Aabitkhind" and r["dairy"]["village_name_mr"]
        assert r["user"]["setup_complete"] and r["user"]["role"] == "admin"
        assert api.post("/setup", {"user_name": "A", "dairy_name": "D2", **LOC}).json()["error"]["code"] == "setup_done"

    def test_locations_chain(self, admin):
        assert admin.get("/locations/states").json()["items"] == [{"name": "Maharashtra"}]
        d = admin.get("/locations/districts").json()["items"]
        assert len(d) == 35 and all(x["code"] and x["name"] for x in d)
        t = admin.get("/locations/talukas", district_code="466").json()["items"]
        assert any(x["code"] == "4201" for x in t)
        v = admin.get("/locations/villages", taluka_code="4201", q="Aabit").json()["items"]
        assert v[0]["name"] == "Aabitkhind"
        assert admin.get("/locations/villages", taluka_code="4201", q="आगार").json()["items"][0]["name"] == "Aagar"

    def test_dairy_name_once_per_month(self, admin):
        assert admin.patch("/dairy", {"name": "New Name"}).status_code == 200
        r = admin.patch("/dairy", {"name": "Another"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "name_change_locked"
        assert admin.get("/dairy").json()["name"] == "New Name" and admin.get("/dairy").json()["name_change_allowed_at"]


class TestCustomersAndCollections:
    def test_customer_numbers(self, admin):
        a, b = add_customer(admin), add_customer(admin, "Suresh")
        assert (a["number"], b["number"]) == (1, 2)
        c = add_customer(admin, "Mina", number=1025)
        assert c["number"] == 1025 and add_customer(admin, "Next")["number"] == 1026
        dup = admin.op("customer.create", {"id": uid(), "name": "X", "number": 1025})
        assert dup["status"] == "rejected" and dup["error"]["code"] == "customer_number_taken"
        assert admin.op("customer.create", {"id": uid(), "name": " "})["error"]["code"] == "required"

    def test_deactivate_not_delete_and_search(self, admin):
        a = add_customer(admin, "Ramesh Patil", village="Akole", phone="9876500001")
        add_customer(admin, "Sita")
        assert admin.op("customer.update", {"id": a["id"], "active": False})["data"]["customer"]["active"] is False
        assert admin.get("/customers").json()["total"] == 2  # still there
        assert admin.get("/customers", active=True).json()["total"] == 1
        # collecting milk from an inactive customer reactivates them, and the change syncs to devices
        assert collect(admin, a["id"])["status"] == "applied"
        assert admin.get("/customers", active=True).json()["total"] == 2
        assert any(c["id"] == a["id"] and c["active"] for c in admin.get("/sync/pull", since=0).json()["customers"])
        for q in ("patil", "1", "akole", "98765"):
            assert admin.get("/customers", q=q).json()["items"][0]["id"] == a["id"], q
        assert admin.get("/customers", q="zzz").json()["total"] == 0

    def test_collection_posts_ledger_and_void_reverses(self, admin):
        c = add_customer(admin)
        r = collect(admin, c["id"], qty=10, fat=3.5, snf=8.0)
        assert r["status"] == "applied" and r["data"]["collection"]["rate"] == 27.0 and r["data"]["collection"]["amount"] == 270.0
        collect(admin, c["id"], qty=5, fat=3.0, snf=8.0)
        led = admin.get(f"/customers/{c['id']}/ledger").json()
        assert led["balance"] == 395.0 and len(led["items"]) == 2
        assert collect(admin, c["id"], fat=2.0)["error"]["code"] == "below_base_quality"
        assert collect(admin, c["id"], qty=-1)["error"]["code"] == "invalid_qty"
        assert collect(admin, c["id"], date="2999-01-01")["error"]["code"] == "future_date"
        cid = r["data"]["collection"]["id"]
        assert admin.op("collection.void", {"id": cid})["data"]["collection"]["voided"] is True
        admin.op("collection.void", {"id": cid})  # voiding twice must not reverse twice
        led = admin.get(f"/customers/{c['id']}/ledger").json()
        assert led["balance"] == 125.0 and [e["type"] for e in led["items"]].count("collection_void") == 1

    def test_owner_edits_collection_and_ledger_follows(self, admin, collector):
        c = add_customer(admin)
        col = collect(admin, c["id"], qty=10, fat=3.5, snf=8.0)["data"]["collection"]  # 10 L x 27 = 270
        # Milk Collectors cannot edit, even their own entries
        assert collector.op("collection.update", {"id": col["id"], "qty": 20})["error"]["code"] == "forbidden"
        r = admin.op("collection.update", {"id": col["id"], "qty": 12})
        assert r["status"] == "applied"
        out = r["data"]["collection"]
        assert out["qty"] == 12 and out["fat"] == 3.5 and out["rate"] == 27.0 and out["amount"] == 324.0
        assert r["data"]["balance"] == 324.0
        led = admin.get(f"/customers/{c['id']}/ledger").json()
        assert led["balance"] == 324.0
        # rate is recalculated on the server and invalid values are refused like on create
        assert admin.op("collection.update", {"id": col["id"], "fat": 2.0})["error"]["code"] == "below_base_quality"
        assert admin.op("collection.update", {"id": col["id"], "qty": 0})["error"]["code"] == "invalid_qty"
        # an edit that does not change the amount adds no ledger lines
        n = len(admin.get(f"/customers/{c['id']}/ledger").json()["items"])
        admin.op("collection.update", {"id": col["id"], "qty": 12})
        assert len(admin.get(f"/customers/{c['id']}/ledger").json()["items"]) == n
        # the edit reaches other phones
        pulled = next(x for x in admin.get("/sync/pull", since=0).json()["collections"] if x["id"] == col["id"])
        assert pulled["qty"] == 12 and pulled["amount"] == 324.0
        # deleting after an edit reverses the edited amount; a deleted entry cannot be edited
        admin.op("collection.void", {"id": col["id"]})
        assert admin.get(f"/customers/{c['id']}/ledger").json()["balance"] == 0
        assert admin.op("collection.update", {"id": col["id"], "qty": 5})["error"]["code"] == "collection_voided"


    def test_receipt_sent_is_recorded_and_synced(self, admin, collector):
        c = add_customer(admin)
        col = collect(admin, c["id"])["data"]["collection"]
        assert col["receipt_channel"] == "" and col["receipt_sent_at"] is None
        r = admin.op("collection.receipt", {"id": col["id"], "channel": "whatsapp", "sent_at": "2025-01-10T06:30:00Z"})
        assert r["status"] == "applied" and r["data"]["collection"]["receipt_channel"] == "whatsapp"
        pulled = next(x for x in admin.get("/sync/pull", since=0).json()["collections"] if x["id"] == col["id"])
        assert pulled["receipt_channel"] == "whatsapp" and pulled["receipt_sent_at"].startswith("2025-01-10T06:30")
        # sending again by SMS replaces the channel
        assert admin.op("collection.receipt", {"id": col["id"], "channel": "sms"})["data"]["collection"]["receipt_channel"] == "sms"
        assert admin.op("collection.receipt", {"id": col["id"], "channel": "email"})["error"]["code"] == "invalid_channel"
        # a Milk Collector can only mark receipts for their own collections
        assert collector.op("collection.receipt", {"id": col["id"], "channel": "sms"})["error"]["code"] == "collection_not_found"
        mine = collect(collector, c["id"])["data"]["collection"]
        assert collector.op("collection.receipt", {"id": mine["id"], "channel": "sms"})["status"] == "applied"


class TestLedgerAndIdempotency:
    def test_adjustments_payments_and_negative_balance(self, admin):
        c = add_customer(admin)
        collect(admin, c["id"])  # +270
        cr = admin.op("ledger.adjust", {"id": uid(), "customer_id": c["id"], "direction": "credit", "amount": 500, "reason": "Bonus correction", "date": "2025-01-11"})
        assert cr["data"]["balance"] == 770.0 and cr["data"]["entry"]["type"] == "adjustment_credit"
        pay = admin.op("ledger.payment", {"id": uid(), "customer_id": c["id"], "amount": 1000, "date": "2025-01-12"})
        assert pay["data"]["balance"] == -230.0  # farmer now owes the dairy
        db = admin.op("ledger.adjust", {"id": uid(), "customer_id": c["id"], "direction": "debit", "amount": 20.5, "reason": "Feed", "date": "2025-01-12"})
        assert db["data"]["balance"] == -250.5
        assert admin.get("/customers", q="1").json()["items"][0]["balance"] == -250.5
        base = {"id": uid(), "customer_id": c["id"], "direction": "credit", "amount": 5, "date": "2025-01-12"}
        assert admin.op("ledger.adjust", base)["error"]["code"] == "required"  # reason is mandatory
        assert admin.op("ledger.adjust", {**base, "reason": "x", "amount": 0})["error"]["code"] == "invalid_amount"
        assert admin.op("ledger.adjust", {**base, "reason": "x", "direction": "up"})["error"]["code"] == "invalid_direction"

    def test_same_operation_is_applied_exactly_once(self, admin):
        c = add_customer(admin)
        op_id, payload = uid(), {"id": uid(), "customer_id": c["id"], "direction": "credit", "amount": 500, "reason": "Advance", "date": "2025-01-11"}
        first = admin.op("ledger.adjust", payload, op_id)
        again = [admin.op("ledger.adjust", payload, op_id) for _ in range(3)]
        assert first["status"] == "applied" and not first["duplicate"]
        assert all(a["status"] == "applied" and a["duplicate"] and a["data"] == first["data"] for a in again)
        led = admin.get(f"/customers/{c['id']}/ledger").json()
        assert led["balance"] == 500.0 and len(led["items"]) == 1
        # a new op that reuses the same transaction ID cannot double-post either
        clash = admin.op("ledger.adjust", payload)
        assert clash["status"] == "rejected" and clash["error"]["code"] == "conflict"
        assert admin.get(f"/customers/{c['id']}/ledger").json()["balance"] == 500.0

    def test_rejections_are_remembered_and_batch_continues(self, admin):
        c = add_customer(admin)
        bad_id = uid()
        ops = [
            {"op_id": bad_id, "type": "collection.create", "payload": {"id": uid(), "customer_id": uid(), "date": "2025-01-10", "shift": "day", "qty": 1, "fat": 4, "snf": 8.5}},
            {"op_id": uid(), "type": "nope", "payload": {}},
            {"op_id": uid(), "type": "collection.create", "payload": {"id": uid(), "customer_id": c["id"], "date": "2025-01-10", "shift": "night", "qty": 2, "fat": 3.0, "snf": 8.0}},
        ]
        res = admin.post("/sync/push", {"ops": ops}).json()["results"]
        assert [r["status"] for r in res] == ["rejected", "rejected", "applied"]
        assert res[0]["error"]["code"] == "customer_not_found" and res[1]["error"]["code"] == "unknown_operation"
        retry = admin.post("/sync/push", {"ops": ops}).json()["results"]
        assert [r["duplicate"] for r in retry] == [True, True, True]
        assert admin.get(f"/customers/{c['id']}/ledger").json()["balance"] == 50.0


class TestSyncPull:
    def test_pull_cursor_and_paging(self, admin):
        c = add_customer(admin)
        for _ in range(5):
            collect(admin, c["id"])
        first = admin.get("/sync/pull", since=0).json()
        assert len(first["customers"]) == 1 and len(first["collections"]) == 5 and len(first["ledger"]) == 5
        assert first["rate_configs"]["cow"]["base_price"] == 25.0 and first["rate_configs"]["buffalo"]["base_price"] == 25.0 and first["balances"] == [{"customer_id": c["id"], "balance": 1350.0}]
        assert admin.get("/sync/pull", since=first["cursor"]).json()["collections"] == []
        collect(admin, c["id"])
        nxt = admin.get("/sync/pull", since=first["cursor"]).json()
        assert len(nxt["collections"]) == 1 and "rate_configs" not in nxt and nxt["balances"][0]["balance"] == 1620.0
        # paging with a tiny limit returns everything exactly once
        seen, cur = [], 0
        for _ in range(50):
            page = admin.get("/sync/pull", since=cur, limit=2).json()
            seen += [x["id"] for x in page["collections"]]
            cur = page["cursor"]
            if not page["has_more"]:
                break
        assert len(seen) == 6 and len(set(seen)) == 6

    def test_rates_save_changes_future_collections_only(self, admin):
        c = add_customer(admin)
        old = collect(admin, c["id"])["data"]["collection"]
        cfg = admin.get("/rates").json()["configs"]["cow"]
        cfg["base_price"] = 30.0
        assert admin.op("rates.save", {"config": cfg})["status"] == "applied"
        assert admin.op("rates.save", {"config": {**cfg, "max_fat": 1}})["error"]["code"] == "invalid_rate_config"
        new = collect(admin, c["id"])["data"]["collection"]
        assert (old["rate"], new["rate"]) == (27.0, 32.0)
        assert admin.get(f"/customers/{c['id']}/ledger").json()["balance"] == 590.0


class TestPermissions:
    def test_collector_can_only_collect_and_see_own(self, admin, collector):
        c = add_customer(admin, "Ramesh", phone="9876500001", bank_account="123")
        collect(admin, c["id"])
        mine = collect(collector, c["id"], qty=2, fat=3.0, snf=8.0)
        assert mine["status"] == "applied"
        # sees only own collections, in list and in sync
        assert [x["id"] for x in collector.get("/collections").json()["items"]] == [mine["data"]["collection"]["id"]]
        pull = collector.get("/sync/pull", since=0).json()
        assert len(pull["collections"]) == 1 and pull["ledger"] == [] and "balances" not in pull
        # basic customer details only: no phone, bank or balance
        row = collector.get("/customers").json()["items"][0]
        assert set(row) == {"id", "number", "name", "village", "milk_type", "active", "rev"} and set(pull["customers"][0]) == set(row)
        assert collector.get("/customers", q="98765").json()["total"] == 0
        # everything else is refused by the server
        assert collector.get(f"/customers/{c['id']}/ledger").status_code == 403
        assert collector.patch("/dairy", {"name": "Hack"}).status_code == 403
        denied = [
            collector.op("customer.create", {"id": uid(), "name": "X"}),
            collector.op("customer.update", {"id": c["id"], "name": "X"}),
            collector.op("collection.void", {"id": mine["data"]["collection"]["id"]}),
            collector.op("ledger.adjust", {"id": uid(), "customer_id": c["id"], "direction": "credit", "amount": 5, "reason": "x", "date": "2025-01-10"}),
            collector.op("ledger.payment", {"id": uid(), "customer_id": c["id"], "amount": 5, "date": "2025-01-10"}),
            collector.op("rates.save", {"config": {}}),
        ]
        assert all(d["status"] == "rejected" and d["error"]["code"] == "forbidden" for d in denied)
        # admin sees both collections and who created each
        allc = admin.get("/collections").json()["items"]
        assert len(allc) == 2 and len({x["created_by"] for x in allc}) == 2
        assert admin.get(f"/customers/{c['id']}/ledger").json()["balance"] == 320.0

    def test_dairies_are_isolated_and_one_admin_enforced(self, client, admin):
        c = add_customer(admin)
        other = Api(client, login(client, "9000000001")["access_token"])
        other.post("/setup", {"user_name": "B", "dairy_name": "Other", **LOC})
        assert other.get("/customers").json()["total"] == 0
        assert collect(other, c["id"])["error"]["code"] == "customer_not_found"
        assert other.get(f"/customers/{c['id']}/ledger").status_code == 404
        from sqlalchemy.exc import IntegrityError
        from mydairy.schema import User
        with client.app_ref.state.session_factory() as s, pytest.raises(IntegrityError):
            s.add(User(phone="+919000000009", role="admin", dairy_id=1))
            s.commit()


class TestMilkTypes:
    def test_farmer_type_selects_milk_type_and_chart(self, admin):
        cow, buf, both = add_customer(admin, "Cow"), add_customer(admin, "Buf", milk_type="buffalo"), add_customer(admin, "Both", milk_type="both")
        assert (cow["milk_type"], buf["milk_type"], both["milk_type"]) == ("cow", "buffalo", "both")
        assert admin.op("customer.create", {"id": uid(), "name": "X", "milk_type": "goat"})["error"]["code"] == "invalid_milk_type"
        # a separate buffalo chart; cow chart untouched
        chart = admin.get("/rates").json()["configs"]["buffalo"]
        assert admin.op("rates.save", {"milk_type": "buffalo", "config": {**chart, "base_price": 40.0}})["status"] == "applied"
        assert admin.op("rates.save", {"milk_type": "goat", "config": chart})["error"]["code"] == "invalid_milk_type"
        cfgs = admin.get("/rates").json()["configs"]
        assert (cfgs["cow"]["base_price"], cfgs["buffalo"]["base_price"]) == (25.0, 40.0)
        a = collect(admin, cow["id"], qty=1, fat=3.0, snf=8.0)["data"]["collection"]
        b = collect(admin, buf["id"], qty=1, fat=3.0, snf=8.0)["data"]["collection"]
        assert (a["milk_type"], a["rate"], b["milk_type"], b["rate"]) == ("cow", 25.0, "buffalo", 40.0)
        # a farmer who supplies both must have the milk type chosen at collection time
        assert collect(admin, both["id"])["error"]["code"] == "milk_type_required"
        assert collect(admin, both["id"], qty=1, fat=3.0, snf=8.0, milk_type="buffalo")["data"]["collection"]["rate"] == 40.0
        assert collect(admin, both["id"], milk_type="goat")["error"]["code"] == "milk_type_required"
        assert admin.op("customer.update", {"id": cow["id"], "milk_type": "both"})["data"]["customer"]["milk_type"] == "both"
        assert admin.get("/sync/pull", since=0).json()["rate_configs"]["buffalo"]["base_price"] == 40.0


class TestContent:
    def test_samples_only_in_demo_and_old_company_api_is_gone(self, admin, client, settings, tmp_path):
        c = admin.get("/content").json()
        assert len(c["ads"]) == 2 and all(a["is_sample"] and a["title_mr"] for a in c["ads"])
        last = c["notifications"][-1]["id"]
        assert len(c["notifications"]) == 2 and admin.get("/content", since_id=last).json()["notifications"] == []
        # the shared-token management API was replaced by the staff-only admin API (/admin/...)
        assert client.post(P + "/company/ads", json={"title_en": "x"}, headers={"X-Company-Token": "x"}).status_code in (404, 405)
        cfg = replace(settings, database_url=f"sqlite:///{tmp_path}/c.db", demo_mode=False)
        sms = CapturingSender()
        with TestClient(create_app(cfg, otp_sender=sms)) as c2:
            ch = c2.post(P + "/auth/otp/request", json={"phone": "9876543210"}).json()
            assert "demo_otp" not in ch
            api = Api(c2, c2.post(P + "/auth/otp/verify", json={"challenge_id": ch["challenge_id"], "otp": sms.last}).json()["access_token"])
            api.post("/setup", {"user_name": "A", "dairy_name": "D", **LOC})
            assert api.get("/content").json() == {"ads": [], "notifications": []}  # no samples outside demo mode


class CapturingSender:
    """Stands in for an SMS provider: proves the sender abstraction is the only way an OTP leaves a non-demo server."""

    def __init__(self):
        self.last = ""

    def send(self, phone, otp):
        self.last = otp
