"""Private kapat and festival bonus: owner only, kept apart from the farmer's balance, a rate change never alters saved kapat."""
from datetime import date, datetime, timedelta, timezone

from conftest import add_customer, collect, uid

IST = timedelta(hours=5, minutes=30)


def today() -> str:
    return (datetime.now(timezone.utc) + IST).date().isoformat()


def _pull(api, since=0):
    r = api.get("/sync/pull", since=since)
    assert r.status_code == 200, r.text
    return r.json()


def _rate(api, kind="per_litre", value=0.5, start=None, **extra):
    return api.op("kapat.rate.save", {"id": uid(), "kind": kind, "value": value, "from": start or today(), **extra})


def _bonus(api, customer_id) -> float:
    return round(sum(e["amount"] for e in _pull(api)["kapat_entries"] if e["customer_id"] == customer_id), 2)


def test_kapat_per_litre_is_private_and_off_the_balance(admin, collector):
    c = add_customer(admin)
    before = collect(admin, c["id"], date=today())
    assert before["status"] == "applied" and _bonus(admin, c["id"]) == 0  # no rate yet: nothing set aside
    assert _rate(admin)["status"] == "applied"
    col = collect(admin, c["id"], qty=10, date=today())
    assert col["status"] == "applied" and "kapat" not in str(col["data"])
    # the farmer's balance is only the milk
    assert col["data"]["balance"] == before["data"]["collection"]["amount"] + col["data"]["collection"]["amount"]
    p = _pull(admin)
    (k,) = p["kapat_entries"]
    assert k["type"] == "kapat" and k["amount"] == 5.0 and k["qty"] == 10 and k["collection_id"] == col["data"]["collection"]["id"]
    assert not [e for e in p["ledger"] if "kapat" in e["type"]]
    # a Milk Collector's collection still sets kapat aside, but they never receive it
    mine = collect(collector, c["id"], qty=4, date=today())
    assert mine["status"] == "applied" and "kapat" not in str(mine["data"])
    cp = _pull(collector)
    assert "kapat_entries" not in cp and "kapat_rates" not in cp
    assert _bonus(admin, c["id"]) == 7.0
    # and cannot change the rate or give a bonus
    assert _rate(collector)["error"]["code"] == "forbidden"
    assert collector.op("bonus.give", {"items": [{"id": uid(), "customer_id": c["id"], "amount": 1}], "date": today()})["error"]["code"] == "forbidden"


def test_percent_and_rate_change_keeps_old_kapat(admin):
    c = add_customer(admin)
    _rate(admin, value=1)  # ₹1 per litre
    first = collect(admin, c["id"], qty=10, date=today())
    assert _bonus(admin, c["id"]) == 10.0
    assert _rate(admin, kind="percent", value=2)["status"] == "applied"
    second = collect(admin, c["id"], qty=10, date=today())
    amount = second["data"]["collection"]["amount"]
    assert _bonus(admin, c["id"]) == round(10 + amount * 0.02, 2)  # the first kapat was not touched
    # editing the first collection works its kapat out again at its own ₹1 per litre, not at today's 2%
    assert admin.op("collection.update", {"id": first["data"]["collection"]["id"], "qty": 12})["status"] == "applied"
    entries = {e["collection_id"]: e for e in _pull(admin)["kapat_entries"]}
    assert entries[first["data"]["collection"]["id"]]["amount"] == 12.0 and entries[first["data"]["collection"]["id"]]["qty"] == 12
    # rate 0 turns kapat off
    _rate(admin, value=0)
    collect(admin, c["id"], qty=10, date=today())
    assert len(_pull(admin)["kapat_entries"]) == 2
    rates = _pull(admin)["kapat_rates"]
    assert [r["value"] for r in rates] == [1.0, 2.0, 0.0] and rates[1]["kind"] == "percent"


def test_deleted_collection_takes_its_kapat_back(admin):
    c = add_customer(admin)
    _rate(admin)
    col = collect(admin, c["id"], qty=8, date=today())
    assert _bonus(admin, c["id"]) == 4.0
    assert admin.op("collection.void", {"id": col["data"]["collection"]["id"]})["status"] == "applied"
    assert admin.op("collection.void", {"id": col["data"]["collection"]["id"]})["status"] == "applied"  # twice: taken back once
    types = sorted(e["type"] for e in _pull(admin)["kapat_entries"])
    assert types == ["kapat", "kapat_void"] and _bonus(admin, c["id"]) == 0


def test_rate_rules(admin):
    yesterday = (date.fromisoformat(today()) - timedelta(days=1)).isoformat()
    assert _rate(admin, start=yesterday)["error"]["code"] == "kapat_past_date"
    assert _rate(admin, kind="flat")["error"]["code"] == "invalid_kapat_kind"
    assert _rate(admin, value=-1)["error"]["code"] == "invalid_kapat_rate"
    assert _rate(admin, kind="percent", value=51)["error"]["code"] == "invalid_kapat_rate"
    # set offline yesterday and synced today: counts from the day it was set
    at = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    assert _rate(admin, start=yesterday, client_created_at=at)["status"] == "applied"
    # a future rate waits for its date
    c = add_customer(admin)
    nxt = (date.fromisoformat(today()) + timedelta(days=5)).isoformat()
    assert _rate(admin, value=3, start=nxt)["status"] == "applied"
    collect(admin, c["id"], qty=10, date=today())
    assert _bonus(admin, c["id"]) == 5.0


def test_give_bonus(admin):
    a, b = add_customer(admin, "A"), add_customer(admin, "B")
    _rate(admin, value=2)
    collect(admin, a["id"], qty=10, date=today())  # ₹20
    collect(admin, b["id"], qty=5, date=today())   # ₹10
    over = admin.op("bonus.give", {"items": [{"id": uid(), "customer_id": a["id"], "amount": 20.5}], "date": today()})
    assert over["error"]["code"] == "bonus_over_balance"
    dup = admin.op("bonus.give", {"items": [{"id": uid(), "customer_id": a["id"], "amount": 1}, {"id": uid(), "customer_id": a["id"], "amount": 1}],
                                  "date": today()})
    assert dup["error"]["code"] == "duplicate_id"
    bal_before = _pull(admin)["balances"]
    r = admin.op("bonus.give", {"items": [{"id": uid(), "customer_id": a["id"], "amount": 15}, {"id": uid(), "customer_id": b["id"], "amount": 10}],
                                "date": today(), "note": "Diwali"})
    assert r["status"] == "applied", r
    assert {g["customer_id"]: g["bonus_balance"] for g in r["data"]["given"]} == {a["id"]: 5.0, b["id"]: 0.0}
    p = _pull(admin)
    bonus = [e for e in p["kapat_entries"] if e["type"] == "bonus"]
    assert len(bonus) == 2 and {e["note"] for e in bonus} == {"Diwali"} and sorted(e["amount"] for e in bonus) == [-15.0, -10.0]
    assert p["balances"] == bal_before  # the farmer's normal balance did not move
    assert admin.op("bonus.give", {"items": [], "date": today()})["error"]["code"] == "invalid_items"
