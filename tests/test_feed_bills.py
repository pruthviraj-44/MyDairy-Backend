"""Cattle feed, bills and payment kinds/methods (payments, advances, receipts)."""
from conftest import add_customer, collect, uid


def _pull(api):
    r = api.get("/sync/pull", since=0)
    assert r.status_code == 200, r.text
    return r.json()


def test_payment_kinds_and_methods(admin):
    c = add_customer(admin)
    adv = admin.op("ledger.payment", {"id": uid(), "customer_id": c["id"], "amount": 500, "date": "2025-01-10", "kind": "advance", "method": "cash"})
    assert adv["status"] == "applied", adv
    assert adv["data"]["entry"]["kind"] == "advance" and adv["data"]["entry"]["method"] == "cash"
    assert adv["data"]["balance"] == -500
    rec = admin.op("ledger.adjust", {"id": uid(), "customer_id": c["id"], "direction": "credit", "amount": 200,
                                     "reason": "Payment received", "date": "2025-01-10", "kind": "receive", "method": "upi"})
    assert rec["status"] == "applied" and rec["data"]["balance"] == -300
    bad = admin.op("ledger.adjust", {"id": uid(), "customer_id": c["id"], "direction": "debit", "amount": 1, "reason": "x",
                                     "date": "2025-01-10", "kind": "receive"})
    assert bad["status"] == "rejected" and bad["error"]["code"] == "invalid_kind"
    bad = admin.op("ledger.payment", {"id": uid(), "customer_id": c["id"], "amount": 1, "date": "2025-01-10", "method": "cheque"})
    assert bad["error"]["code"] == "invalid_method"
    kinds = {e["kind"] for e in _pull(admin)["ledger"]}
    assert {"advance", "receive"} <= kinds


def test_feed_issue_cut_in_bill_and_cash(admin):
    c = add_customer(admin)
    pid = uid()
    r = admin.op("feed.product.save", {"id": pid, "name": "Amul Dan", "category": "feed", "unit": "bag", "price": 1225})
    assert r["status"] == "applied" and r["data"]["product"]["price"] == 1225
    # editing keeps the same id
    r = admin.op("feed.product.save", {"id": pid, "name": "Amul Dan 50kg", "category": "feed", "unit": "bag", "price": 1250})
    assert r["data"]["product"]["name"] == "Amul Dan 50kg"
    # older apps still send cow / buffalo: saved as plain cattle feed
    old = admin.op("feed.product.save", {"id": uid(), "name": "Cake", "category": "buffalo", "price": 900})
    assert old["status"] == "applied" and old["data"]["product"]["category"] == "feed"
    tonic = admin.op("feed.product.save", {"id": uid(), "name": "Calcium tonic", "category": "mineral", "unit": "litre", "price": 180})
    assert tonic["status"] == "applied" and tonic["data"]["product"]["unit"] == "litre"
    pack = admin.op("feed.product.save", {"id": uid(), "name": "Mineral mix 1kg", "category": "mineral", "unit": "pack", "price": 95})
    assert pack["data"]["product"]["unit"] == "pack"
    bad = admin.op("feed.product.save", {"id": uid(), "name": "X", "category": "goat", "price": 1})
    assert bad["error"]["code"] == "invalid_category"

    lid = uid()
    cut = admin.op("feed.issue", {"id": uid(), "ledger_id": lid, "customer_id": c["id"], "product_id": pid, "qty": 2,
                                  "amount": 2500, "settlement": "bill", "date": "2025-01-10"})
    assert cut["status"] == "applied", cut
    assert cut["data"]["entry"]["id"] == lid and cut["data"]["entry"]["kind"] == "feed" and cut["data"]["balance"] == -2500
    cash = admin.op("feed.issue", {"id": uid(), "customer_id": c["id"], "product_id": pid, "qty": 1, "amount": 1250,
                                   "settlement": "cash", "method": "cash", "date": "2025-01-10"})
    assert cash["status"] == "applied" and "entry" not in cash["data"]

    p = _pull(admin)
    assert len(p["feed_issues"]) == 2 and {f["name"] for f in p["feed_products"]} == {"Amul Dan 50kg", "Cake", "Calcium tonic", "Mineral mix 1kg"}
    assert {f["category"] for f in p["feed_issues"]} == {"feed"}
    assert [e for e in p["ledger"] if e["kind"] == "feed"][0]["amount"] == -2500


def test_bill_create_and_pay(admin):
    c = add_customer(admin)
    assert collect(admin, c["id"])["status"] == "applied"
    bid = uid()
    r = admin.op("bill.create", {"id": bid, "customer_id": c["id"], "start": "2025-01-01", "end": "2025-01-10"})
    assert r["status"] == "applied", r
    dup = admin.op("bill.create", {"id": uid(), "customer_id": c["id"], "start": "2025-01-01", "end": "2025-01-10"})
    assert dup["error"]["code"] == "bill_exists"
    pay = admin.op("ledger.payment", {"id": uid(), "customer_id": c["id"], "amount": 100, "date": "2025-01-11",
                                      "kind": "bill", "bill_id": bid, "method": "bank"})
    assert pay["status"] == "applied" and pay["data"]["entry"]["ref_id"] == bid
    other = add_customer(admin, "Suresh")
    wrong = admin.op("ledger.payment", {"id": uid(), "customer_id": other["id"], "amount": 1, "date": "2025-01-11", "kind": "bill", "bill_id": bid})
    assert wrong["error"]["code"] == "bill_not_found"
    assert _pull(admin)["bills"][0]["id"] == bid


def test_collector_cannot_see_or_write_feed_and_bills(admin, collector):
    c = add_customer(admin)
    r = collector.op("feed.product.save", {"id": uid(), "name": "X", "category": "feed", "price": 1})
    assert r["error"]["code"] == "forbidden"
    r = collector.op("bill.create", {"id": uid(), "customer_id": c["id"], "start": "2025-01-01", "end": "2025-01-10"})
    assert r["error"]["code"] == "forbidden"
    p = _pull(collector)
    assert p["feed_products"] == [] and p["feed_issues"] == [] and p["bills"] == []


def _bill(api, cid, start, end):
    bid = uid()
    return bid, api.op("bill.create", {"id": bid, "customer_id": cid, "start": start, "end": end})


def test_bills_never_overlap_for_a_farmer(admin):
    c = add_customer(admin)
    other = add_customer(admin, "Suresh")
    _, r = _bill(admin, c["id"], "2025-01-01", "2025-01-10")
    assert r["status"] == "applied" and r["data"]["bill"]["voided"] is False
    for start, end in [("2025-01-05", "2025-01-15"), ("2024-12-25", "2025-01-01"), ("2025-01-03", "2025-01-04"), ("2024-12-01", "2025-02-01")]:
        clash = _bill(admin, c["id"], start, end)[1]
        assert clash["status"] == "rejected" and clash["error"]["code"] == "bill_overlaps", (start, end, clash)
    # the next period, and the same dates for another farmer, are fine
    assert _bill(admin, c["id"], "2025-01-11", "2025-01-20")[1]["status"] == "applied"
    assert _bill(admin, other["id"], "2025-01-05", "2025-01-15")[1]["status"] == "applied"
    bad = _bill(admin, c["id"], "2025-02-10", "2025-02-01")[1]
    assert bad["error"]["code"] == "invalid_period"


def test_cancel_bill_frees_its_dates_unless_paid(admin):
    c = add_customer(admin)
    bid, _ = _bill(admin, c["id"], "2025-01-01", "2025-01-10")
    v = admin.op("bill.void", {"id": bid})
    assert v["status"] == "applied" and v["data"]["bill"]["voided"] is True
    assert admin.op("bill.void", {"id": bid})["status"] == "applied"  # already cancelled: no error
    late = admin.op("ledger.payment", {"id": uid(), "customer_id": c["id"], "amount": 10, "date": "2025-01-11", "kind": "bill", "bill_id": bid})
    assert late["error"]["code"] == "bill_voided"
    # the cancelled bill no longer blocks the same dates (and a corrected period)
    again, r = _bill(admin, c["id"], "2025-01-01", "2025-01-10")
    assert r["status"] == "applied"
    pay = admin.op("ledger.payment", {"id": uid(), "customer_id": c["id"], "amount": 50, "date": "2025-01-11", "kind": "bill", "bill_id": again})
    assert pay["status"] == "applied"
    refused = admin.op("bill.void", {"id": again})
    assert refused["error"]["code"] == "bill_has_payments"
    bills = {b["id"]: b for b in _pull(admin)["bills"]}
    assert bills[bid]["voided"] is True and bills[again]["voided"] is False


def test_bill_cycle_set_by_owner(admin, collector):
    assert _pull(admin)["dairy"]["bill_cycle"] == {"kind": "days", "starts": [1, 11, 21]}  # default: 10-day cycle
    r = admin.op("bill.cycle.save", {"cycle": {"kind": "days", "starts": [16, 1]}})
    assert r["status"] == "applied" and r["data"]["bill_cycle"] == {"kind": "days", "starts": [1, 16]}
    assert _pull(admin)["dairy"]["bill_cycle"] == {"kind": "days", "starts": [1, 16]}
    assert admin.get("/dairy").json()["bill_cycle"] == {"kind": "days", "starts": [1, 16]}
    r = admin.op("bill.cycle.save", {"cycle": {"kind": "weekly", "weekday": 0}})
    assert r["data"]["bill_cycle"] == {"kind": "weekly", "weekday": 0}
    for bad in [{"kind": "days", "starts": []}, {"kind": "days", "starts": [1, 29]}, {"kind": "days", "starts": [1, 1]},
                {"kind": "days", "starts": [True]}, {"kind": "weekly", "weekday": 7}, {"kind": "yearly"}, None]:
        r = admin.op("bill.cycle.save", {"cycle": bad})
        assert r["status"] == "rejected" and r["error"]["code"] == "invalid_bill_cycle", bad
    assert collector.op("bill.cycle.save", {"cycle": {"kind": "days", "starts": [1]}})["error"]["code"] == "forbidden"
