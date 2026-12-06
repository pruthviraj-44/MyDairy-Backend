import sys
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mydairy.api import create_app  # noqa: E402
from mydairy.config import load_settings  # noqa: E402
from mydairy.schema import ROLE_COLLECTOR, User  # noqa: E402

P = "/api/v1"
LOC = {"state": "Maharashtra", "district_code": "466", "taluka_code": "4201", "village_code": "557293"}


def uid() -> str:
    return str(uuid.uuid4())


class Api:
    """Small helper around TestClient bound to one signed-in user."""

    def __init__(self, client: TestClient, token: str = ""):
        self.c, self.h = client, {"Authorization": f"Bearer {token}"} if token else {}

    def get(self, path, **params):
        return self.c.get(P + path, params=params, headers=self.h)

    def post(self, path, body=None):
        return self.c.post(P + path, json=body or {}, headers=self.h)

    def patch(self, path, body):
        return self.c.patch(P + path, json=body, headers=self.h)

    def op(self, type_, payload, op_id=None):
        r = self.post("/sync/push", {"ops": [{"op_id": op_id or uid(), "type": type_, "payload": payload}]})
        assert r.status_code == 200, r.text
        return r.json()["results"][0]


@pytest.fixture
def settings(tmp_path):
    return replace(load_settings(), database_url=f"sqlite:///{tmp_path}/t.db", demo_mode=True, env="test", otp_max_requests=5)


@pytest.fixture
def client(settings):
    app = create_app(settings)
    with TestClient(app) as c:
        c.app_ref = app
        yield c


def login(client, phone="9876543210") -> dict:
    r = client.post(P + "/auth/otp/request", json={"phone": phone}).json()
    return client.post(P + "/auth/otp/verify", json={"challenge_id": r["challenge_id"], "otp": r["demo_otp"]}).json()


@pytest.fixture
def admin(client) -> Api:
    api = Api(client, login(client)["access_token"])
    r = api.post("/setup", {"user_name": "Asha", "dairy_name": "Shree Dairy", **LOC})
    assert r.status_code == 200, r.text
    return api


@pytest.fixture
def collector(client, admin) -> Api:
    """A Milk Collector in the admin's dairy (created directly; employee screens come later)."""
    tok = login(client, "9123456780")
    with client.app_ref.state.session_factory() as s:
        u = s.get(User, tok["user"]["id"])
        u.role, u.dairy_id = ROLE_COLLECTOR, 1
        s.commit()
    return Api(client, tok["access_token"])


def add_customer(api: Api, name="Ramesh", **extra) -> dict:
    res = api.op("customer.create", {"id": uid(), "name": name, **extra})
    assert res["status"] == "applied", res
    return res["data"]["customer"]


def collect(api: Api, customer_id, qty=10, fat=3.5, snf=8.0, **extra) -> dict:
    return api.op("collection.create", {"id": uid(), "customer_id": customer_id, "date": "2025-01-10", "shift": "day",
                                        "qty": qty, "fat": fat, "snf": snf, **extra})
