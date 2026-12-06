"""Round-2 additions: milk_type on customers/collections, buffalo rate chart,
content endpoint (ads + notifications), and company-token protection."""
from __future__ import annotations

import os
import uuid

import pytest
import requests

from test_public_api import LOC, admin_setup, fresh_phone, op, otp_login, _req, uid, BASE  # noqa: F401


TIMEOUT = 20


@pytest.fixture(scope="module")
def admin_token():
    tok, _, user = otp_login()
    if not user.get("setup_complete"):
        admin_setup(tok)
    return tok


# -------------------------------------------------------- milk_type: customer
class TestCustomerMilkType:
    def test_create_customer_with_each_farmer_type(self, admin_token):
        for mt in ("cow", "buffalo", "both"):
            r = op(admin_token, "customer.create", {"id": uid(), "name": f"TEST_FT_{mt}", "milk_type": mt})
            assert r["status"] == "applied", r
            assert r["data"]["customer"]["milk_type"] == mt

    def test_invalid_farmer_type_rejected(self, admin_token):
        r = op(admin_token, "customer.create", {"id": uid(), "name": "TEST_BadFT", "milk_type": "sheep"})
        assert r["status"] == "rejected" and r["error"]["code"] == "invalid_milk_type"

    def test_update_customer_farmer_type_persists(self, admin_token):
        r = op(admin_token, "customer.create", {"id": uid(), "name": "TEST_UpdFT", "milk_type": "cow"})
        cid = r["data"]["customer"]["id"]
        u = op(admin_token, "customer.update", {"id": cid, "milk_type": "both"})
        assert u["status"] == "applied" and u["data"]["customer"]["milk_type"] == "both"
        # Verify via pull
        pull = _req("GET", "/sync/pull", admin_token, params={"since": 0, "limit": 1000}).json()
        found = next((c for c in pull.get("customers", []) if c["id"] == cid), None)
        assert found and found["milk_type"] == "both"


# -------------------------------------------------- milk_type: collections
class TestCollectionMilkType:
    def _cust(self, tok, milk_type):
        return op(tok, "customer.create", {"id": uid(), "name": f"TEST_Coll_{milk_type}", "milk_type": milk_type})["data"]["customer"]["id"]

    def test_collection_uses_farmer_type_default(self, admin_token):
        cid = self._cust(admin_token, "buffalo")
        r = op(admin_token, "collection.create", {
            "id": uid(), "customer_id": cid, "date": "2025-01-10", "shift": "day",
            "qty": 5, "fat": 3.5, "snf": 8.0,
        })
        assert r["status"] == "applied"
        assert r["data"]["collection"]["milk_type"] == "buffalo"

    def test_collection_both_type_requires_explicit_milk_type(self, admin_token):
        cid = self._cust(admin_token, "both")
        bad = op(admin_token, "collection.create", {
            "id": uid(), "customer_id": cid, "date": "2025-01-10", "shift": "day",
            "qty": 5, "fat": 3.5, "snf": 8.0,
        })
        assert bad["status"] == "rejected" and bad["error"]["code"] == "milk_type_required", bad

        ok = op(admin_token, "collection.create", {
            "id": uid(), "customer_id": cid, "date": "2025-01-10", "shift": "day",
            "qty": 5, "fat": 3.5, "snf": 8.0, "milk_type": "cow",
        })
        assert ok["status"] == "applied" and ok["data"]["collection"]["milk_type"] == "cow"

    def test_payload_milk_type_overrides_farmer_type(self, admin_token):
        cid = self._cust(admin_token, "cow")
        r = op(admin_token, "collection.create", {
            "id": uid(), "customer_id": cid, "date": "2025-01-10", "shift": "night",
            "qty": 3, "fat": 3.5, "snf": 8.0, "milk_type": "buffalo",
        })
        assert r["status"] == "applied" and r["data"]["collection"]["milk_type"] == "buffalo"


# -------------------------------------------------- rates: separate charts
class TestRateCharts:
    def test_rates_configs_shape(self, admin_token):
        r = _req("GET", "/rates", admin_token).json()
        assert "configs" in r
        assert set(r["configs"].keys()) == {"cow", "buffalo"}
        for cfg in r["configs"].values():
            assert "base_price" in cfg

    def test_buffalo_chart_saves_and_is_used(self, admin_token):
        # Create a dedicated test admin (fresh dairy) so we don't mutate the shared one
        tok, _, user = otp_login()
        if not user.get("setup_complete"):
            admin_setup(tok, dairy_name="TEST_RateDairy")
        before = _req("GET", "/rates", tok).json()["configs"]
        assert before["buffalo"]["base_price"] == before["cow"]["base_price"], "buffalo should fallback to cow until buffalo chart is saved"

        buffalo_cfg = {**before["cow"], "base_price": 40.0}
        save = op(tok, "rates.save", {"milk_type": "buffalo", "config": buffalo_cfg})
        assert save["status"] == "applied"
        assert save["data"]["config"]["base_price"] == 40.0

        after = _req("GET", "/rates", tok).json()["configs"]
        assert after["buffalo"]["base_price"] == 40.0
        assert after["cow"]["base_price"] != 40.0, "cow chart should be unaffected by buffalo save"

        # Collection on a buffalo farmer uses buffalo chart (base 40)
        cid = op(tok, "customer.create", {"id": uid(), "name": "TEST_Buf", "milk_type": "buffalo"})["data"]["customer"]["id"]
        coll = op(tok, "collection.create", {
            "id": uid(), "customer_id": cid, "date": "2025-01-10", "shift": "day",
            "qty": 2, "fat": before["cow"]["base_fat"], "snf": before["cow"]["base_snf"],
        })
        assert coll["status"] == "applied"
        assert coll["data"]["collection"]["rate"] == 40.0, coll

        # Verify persistence via GET /collections
        lst = _req("GET", "/collections", tok, params={"customer_id": cid}).json()["items"]
        c0 = next(c for c in lst if c["id"] == coll["data"]["collection"]["id"])
        assert c0["milk_type"] == "buffalo" and c0["rate"] == 40.0

    def test_rates_save_rejects_invalid_milk_type(self, admin_token):
        r = op(admin_token, "rates.save", {"milk_type": "camel", "config": {}})
        assert r["status"] == "rejected" and r["error"]["code"] == "invalid_milk_type"


# -------------------------------------------------- sync pull exposes rate_configs
class TestSyncPullExposesConfigs:
    def test_pull_has_rate_configs(self, admin_token):
        r = _req("GET", "/sync/pull", admin_token, params={"since": 0, "limit": 10}).json()
        assert "rate_configs" in r
        assert "cow" in r["rate_configs"] and "buffalo" in r["rate_configs"]


# -------------------------------------------------- content endpoint
class TestContent:
    def test_get_content_returns_ads_and_notifications(self, admin_token):
        r = _req("GET", "/content", admin_token)
        assert r.status_code == 200, r.text
        body = r.json()
        assert "ads" in body and "notifications" in body
        assert len(body["ads"]) >= 1, body
        for a in body["ads"]:
            assert "title_en" in a and "title_mr" in a
            assert a.get("is_sample") is True
        assert len(body["notifications"]) >= 1, body
        for n in body["notifications"]:
            assert "title_en" in n and "title_mr" in n
            assert n.get("is_sample") is True

    def test_content_since_id_filters_notifications(self, admin_token):
        body = _req("GET", "/content", admin_token).json()
        last_id = max(n["id"] for n in body["notifications"])
        r = _req("GET", "/content", admin_token, params={"since_id": last_id}).json()
        assert r["notifications"] == []
        # Ads are not filtered by since_id - they should still be present
        assert len(r["ads"]) == len(body["ads"])


# -------------------------------------------------- admin panel API protection
class TestAdminApiProtection:
    """The shared-token /company API was replaced by the staff-only /admin API (staff session tokens)."""

    def test_dairy_app_token_cannot_use_admin_api(self, admin_token):
        r = _req("POST", "/admin/ads", admin_token, json={"title_en": "TEST_Ad"})
        assert r.status_code == 401

    def test_old_company_api_is_gone(self, admin_token):
        r = _req("POST", "/company/ads", admin_token, json={"title_en": "TEST_Ad"}, headers={"X-Company-Token": "x"})
        assert r.status_code in (404, 405)


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
