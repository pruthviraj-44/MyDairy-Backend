"""Dairy business logic: setup, customers, rates, collections and the customer ledger.

Every write is a device *operation* (`apply_op`) carrying a unique op_id, so the same code path
serves online requests and offline sync, and each operation is applied at most once.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import bill_cycle, billing
from .auth import normalize_phone
from .errors import DomainError
from .locations import STATE, LocationService
from .permissions import (
    P_BALANCES_MODIFY, P_BALANCES_VIEW, P_COLLECTIONS_CREATE, P_COLLECTIONS_DELETE, P_COLLECTIONS_EDIT, P_COLLECTIONS_VIEW_ALL,
    P_CUSTOMERS_MANAGE, P_EMPLOYEES_MANAGE, P_KAPAT_MANAGE, P_RATES_MANAGE, P_SETTINGS_MANAGE, can,
)
from .rate_engine import RateConfig, RateEngine
from .schema import (
    FARMER_TYPES, FEED_CATEGORIES, FEED_SETTLEMENTS, FEED_UNITS, KAPAT_KINDS, MILK_TYPES, PAY_METHODS, RECEIPT_CHANNELS, ROLE_ADMIN,
    ROLE_COLLECTOR, SHIFTS, Bill, Collection, Customer, Dairy, FeedIssue, FeedProduct, KapatEntry, KapatRate, LedgerEntry, ProcessedOp,
    RateConfigRow, RefreshSession, User, new_id, utcnow,
)

log = logging.getLogger("mydairy.service")
NAME_CHANGE_DAYS = 30
MAX_QTY = 5000.0
MAX_AMOUNT_PAISE = 10_00_00_000  # ₹1 crore per manual transaction
MAX_KAPAT = {"per_litre": 50_00, "percent": 50_00}  # at most ₹50 per litre, or 50% of the milk amount
MAX_BONUS_ITEMS = 5000


# ---------- helpers ----------
def _need(user: User, perm: str) -> None:
    if not can(user.role, perm):
        raise DomainError("forbidden", "You do not have permission for this action", 403)


def _dairy_id(user: User) -> int:
    if user.dairy_id is None:
        raise DomainError("setup_required", "Complete the dairy setup first", 409)
    return user.dairy_id


def _next_rev(s: Session, dairy_id: int) -> int:
    """Atomically bump the dairy change counter (row-locked until commit)."""
    s.execute(update(Dairy).where(Dairy.id == dairy_id).values(rev=Dairy.rev + 1))
    return s.scalar(select(Dairy.rev).where(Dairy.id == dairy_id))


def _text(v, field: str, max_len: int, required: bool = False) -> str:
    v = "" if v is None else str(v).strip()
    if required and not v:
        raise DomainError("required", f"{field} is required", 422)
    if len(v) > max_len:
        raise DomainError("too_long", f"{field} is too long", 422)
    return v


def _num(v, field: str) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise DomainError("invalid_number", f"{field} must be a number", 422)
    if f != f or f in (float("inf"), float("-inf")):
        raise DomainError("invalid_number", f"{field} must be a number", 422)
    return f


def _uuid(v, field: str = "id") -> str:
    import uuid
    try:
        return str(uuid.UUID(str(v)))
    except (ValueError, TypeError):
        raise DomainError("invalid_id", f"{field} must be a UUID", 422)


def _date(v, field: str = "date") -> date:
    try:
        d = date.fromisoformat(str(v))
    except ValueError:
        raise DomainError("invalid_date", f"{field} must be YYYY-MM-DD", 422)
    if d > utcnow().date() + timedelta(days=1):
        raise DomainError("future_date", "Date cannot be in the future", 422)
    return d


def _dt(v) -> datetime | None:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).replace(tzinfo=None) if v else None
    except ValueError:
        return None


def _paise(v, field: str = "amount") -> int:
    p = round(_num(v, field) * 100)
    if p <= 0 or p > MAX_AMOUNT_PAISE:
        raise DomainError("invalid_amount", "Enter a valid amount", 422)
    return p


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() + "Z" if d else None


# ---------- serializers ----------
def dairy_dict(d: Dairy) -> dict:
    next_change = d.name_changed_at + timedelta(days=NAME_CHANGE_DAYS) if d.name_changed_at else None
    return {
        "id": d.id, "name": d.name, "logo_url": d.logo_url, "state": d.state,
        "district_code": d.district_code, "district_name": d.district_name,
        "taluka_code": d.taluka_code, "taluka_name": d.taluka_name,
        "village_code": d.village_code, "village_name": d.village_name, "village_name_mr": d.village_name_mr,
        "name_change_allowed_at": _iso(next_change) if next_change and next_change > utcnow() else None,
        "bill_cycle": bill_cycle.load(d.bill_cycle),
        "created_at": _iso(d.created_at),
    }


def collector_dict(u: User) -> dict:
    return {"id": u.id, "name": u.name, "phone": u.phone, "active": u.active, "created_at": _iso(u.created_at)}


def customer_dict(c: Customer, full: bool) -> dict:
    out = {"id": c.id, "number": c.number, "name": c.name, "village": c.village, "milk_type": c.milk_type, "active": c.active, "rev": c.rev}
    if full:  # Milk Collectors only ever receive the basic fields above
        out.update(phone=c.phone, address=c.address, bank_account=c.bank_account, ifsc=c.ifsc,
                   created_at=_iso(c.created_at), updated_at=_iso(c.updated_at))
    return out


def collection_dict(c: Collection) -> dict:
    return {"id": c.id, "customer_id": c.customer_id, "date": c.date.isoformat(), "shift": c.shift, "milk_type": c.milk_type, "qty": c.qty,
            "fat": c.fat, "snf": c.snf, "rate": c.rate_paise / 100, "amount": c.amount_paise / 100,
            "created_by": c.created_by, "created_at": _iso(c.created_at), "voided": c.voided_at is not None,
            "receipt_channel": c.receipt_channel or "", "receipt_sent_at": _iso(c.receipt_sent_at), "rev": c.rev}


def ledger_dict(e: LedgerEntry) -> dict:
    return {"id": e.id, "customer_id": e.customer_id, "type": e.type, "amount": e.amount_paise / 100,
            "collection_id": e.collection_id, "reason": e.reason, "date": e.txn_date.isoformat(),
            "kind": e.kind or "", "method": e.method or "", "ref_id": e.ref_id,
            "created_by": e.created_by, "created_at": _iso(e.created_at), "rev": e.rev}


def feed_product_dict(f: FeedProduct) -> dict:
    return {"id": f.id, "name": f.name, "category": f.category, "unit": f.unit, "price": f.price_paise / 100,
            "active": f.active, "rev": f.rev}


def feed_issue_dict(f: FeedIssue) -> dict:
    return {"id": f.id, "customer_id": f.customer_id, "product_id": f.product_id, "product_name": f.product_name,
            "category": f.category, "unit": f.unit, "qty": f.qty, "amount": f.amount_paise / 100, "settlement": f.settlement,
            "method": f.method or "", "date": f.txn_date.isoformat(), "created_at": _iso(f.created_at), "rev": f.rev}


def bill_dict(b: Bill) -> dict:
    return {"id": b.id, "customer_id": b.customer_id, "start": b.start_date.isoformat(), "end": b.end_date.isoformat(),
            "created_at": _iso(b.created_at), "voided": b.voided_at is not None, "rev": b.rev}


def kapat_rate_dict(r: KapatRate) -> dict:
    return {"id": r.id, "kind": r.kind, "value": r.value / 100, "from": r.from_date.isoformat(), "created_at": _iso(r.created_at), "rev": r.rev}


def kapat_entry_dict(e: KapatEntry) -> dict:
    return {"id": e.id, "customer_id": e.customer_id, "type": e.type, "amount": e.amount_paise / 100, "collection_id": e.collection_id,
            "qty": e.qty, "rate_kind": e.rate_kind, "rate_value": e.rate_value / 100, "note": e.note, "date": e.txn_date.isoformat(),
            "created_at": _iso(e.created_at), "rev": e.rev}


def _kapat_paise(kind: str, value: int, qty: float, amount_paise: int) -> int:
    """Kapat for one collection: value is paise per litre, or hundredths of a per cent of the milk amount."""
    return round(qty * value) if kind == "per_litre" else round(amount_paise * value / 10000)


def _category(v) -> str | None:
    """Feed type. 'cow'/'buffalo' come from older app versions: both are plain cattle feed now."""
    c = "feed" if v in ("cow", "buffalo") else v
    return c if c in FEED_CATEGORIES else None


def _method(v) -> str:
    m = "" if v is None else str(v)
    if m not in PAY_METHODS:
        raise DomainError("invalid_method", "Payment method must be cash, upi or bank", 422)
    return m


class DairyService:
    def __init__(self, locations: LocationService):
        self.locations = locations

    # ---------- setup & dairy profile ----------
    def _location(self, p: dict) -> dict:
        if p.get("state") != STATE:
            raise DomainError("invalid_location", "Only Maharashtra is supported", 422)
        loc = self.locations.resolve(str(p.get("district_code", "")), str(p.get("taluka_code", "")), str(p.get("village_code", "")))
        if not loc:
            raise DomainError("invalid_location", "Select a valid district, taluka and village", 422)
        return {"state": STATE, "district_code": str(p["district_code"]), "taluka_code": str(p["taluka_code"]),
                "village_code": str(p["village_code"]), **loc}

    def setup(self, s: Session, user: User, p: dict) -> dict:
        """Mandatory first-run setup: creates the dairy and makes this user its one Admin."""
        if user.dairy_id is not None:
            raise DomainError("setup_done", "Setup is already complete", 409)
        if user.role != ROLE_ADMIN:
            raise DomainError("forbidden", "Only an Admin can set up a dairy", 403)
        user_name = _text(p.get("user_name"), "Your name", 120, required=True)
        dairy = Dairy(name=_text(p.get("dairy_name"), "Dairy name", 120, required=True), **self._location(p))
        s.add(dairy)
        s.flush()
        user.name, user.dairy_id = user_name, dairy.id
        if p.get("language") in ("en", "mr"):
            user.language = p["language"]
        s.add(RateConfigRow(dairy_id=dairy.id, config=json.dumps(RateConfig().to_dict()), updated_by=user.id, rev=_next_rev(s, dairy.id)))
        billing.start_trial(s, dairy.id)
        s.commit()
        return dairy_dict(dairy)

    def get_dairy(self, s: Session, user: User) -> dict:
        return dairy_dict(s.get(Dairy, _dairy_id(user)))

    def update_dairy(self, s: Session, user: User, p: dict) -> dict:
        _need(user, P_SETTINGS_MANAGE)
        d = s.get(Dairy, _dairy_id(user))
        if "name" in p:
            name = _text(p["name"], "Dairy name", 120, required=True)
            if name != d.name:
                # Online-only and checked on the server, so the monthly limit cannot be bypassed offline.
                if d.name_changed_at and d.name_changed_at + timedelta(days=NAME_CHANGE_DAYS) > utcnow():
                    raise DomainError("name_change_locked", "The dairy name can be changed only once a month", 409)
                d.name, d.name_changed_at = name, utcnow()
        if any(k in p for k in ("district_code", "taluka_code", "village_code")):
            for k, v in self._location({"state": STATE, **p}).items():
                setattr(d, k, v)
        s.commit()
        return dairy_dict(d)

    def update_profile(self, s: Session, user: User, p: dict) -> User:
        if "name" in p:
            user.name = _text(p["name"], "Name", 120, required=True)
        if "language" in p:
            if p["language"] not in ("en", "mr"):
                raise DomainError("invalid_language", "Unsupported language", 422)
            user.language = p["language"]
        s.commit()
        return user

    # ---------- rates ----------
    @staticmethod
    def _charts(row: RateConfigRow | None) -> dict:
        """Stored charts by milk type. A milk type without its own chart uses the cow chart."""
        data = json.loads(row.config) if row else RateConfig().to_dict()
        return {"cow": data} if "base_fat" in data else data

    def rate_config(self, s: Session, dairy_id: int, milk_type: str = "cow") -> RateConfig:
        charts = self._charts(s.get(RateConfigRow, dairy_id))
        return RateConfig.from_dict(charts.get(milk_type) or charts["cow"])

    def rate_configs(self, s: Session, dairy_id: int) -> dict:
        return {m: self.rate_config(s, dairy_id, m).to_dict() for m in MILK_TYPES}

    def _op_rates_save(self, s: Session, user: User, p: dict) -> dict:
        _need(user, P_RATES_MANAGE)
        milk_type = p.get("milk_type", "cow")
        if milk_type not in MILK_TYPES:
            raise DomainError("invalid_milk_type", "Milk type must be cow or buffalo", 422)
        try:
            cfg = RateConfig.from_dict(p.get("config") or {})
            nums = [cfg.base_fat, cfg.base_snf, cfg.base_price, cfg.max_fat, cfg.max_snf]
            nums += [x for sl in cfg.fat_slabs + cfg.snf_slabs for x in (sl.upto, sl.increment)]
            ok = all(isinstance(n, (int, float)) and 0 <= n < 10000 for n in nums) and cfg.max_fat >= cfg.base_fat and cfg.max_snf >= cfg.base_snf
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise DomainError("invalid_rate_config", "Rate configuration is not valid", 422)
        row = s.get(RateConfigRow, user.dairy_id)
        charts = {**self._charts(row), milk_type: cfg.to_dict()}
        row.config, row.updated_by, row.rev = json.dumps(charts), user.id, _next_rev(s, user.dairy_id)
        return {"milk_type": milk_type, "config": cfg.to_dict()}

    # ---------- customers ----------
    def _customer(self, s: Session, user: User, cid) -> Customer:
        c = s.get(Customer, _uuid(cid, "customer_id"))
        if not c or c.dairy_id != user.dairy_id:
            raise DomainError("customer_not_found", "Customer not found", 404)
        return c

    def _customer_fields(self, p: dict, c: Customer) -> None:
        if "name" in p:
            c.name = _text(p["name"], "Name", 120, required=True)
        if "phone" in p:
            phone = _text(p["phone"], "Mobile", 15)
            if phone and not (len(phone) == 10 and phone.isdigit() and phone[0] in "6789"):
                raise DomainError("invalid_phone", "Enter a valid 10-digit mobile number", 422)
            c.phone = phone
        if "milk_type" in p:
            if p["milk_type"] not in FARMER_TYPES:
                raise DomainError("invalid_milk_type", "Farmer type must be cow, buffalo or both", 422)
            c.milk_type = p["milk_type"]
        for k, n in (("village", 160), ("address", 500), ("bank_account", 40), ("ifsc", 20)):
            if k in p:
                setattr(c, k, _text(p[k], k, n))

    def _op_customer_create(self, s: Session, user: User, p: dict) -> dict:
        _need(user, P_CUSTOMERS_MANAGE)
        cid = _uuid(p.get("id"))
        if s.get(Customer, cid):
            raise DomainError("duplicate_id", "This customer already exists", 409)
        nxt = (s.scalar(select(func.max(Customer.number)).where(Customer.dairy_id == user.dairy_id)) or 0) + 1
        number = nxt
        if p.get("number") not in (None, ""):
            number = int(_num(p["number"], "Customer number"))
            if number <= 0 or number > 9_999_999:
                raise DomainError("invalid_customer_number", "Enter a valid customer number", 422)
            if s.scalar(select(Customer.id).where(Customer.dairy_id == user.dairy_id, Customer.number == number)):
                raise DomainError("customer_number_taken", f"Customer number {number} is already in use", 409)
        c = Customer(id=cid, dairy_id=user.dairy_id, number=number, name="", milk_type="cow", created_by=user.id)
        self._customer_fields({"name": p.get("name"), **p}, c)
        c.rev = _next_rev(s, user.dairy_id)
        s.add(c)
        return {"customer": customer_dict(c, True)}

    def _op_customer_update(self, s: Session, user: User, p: dict) -> dict:
        _need(user, P_CUSTOMERS_MANAGE)
        c = self._customer(s, user, p.get("id"))
        self._customer_fields(p, c)
        if "active" in p:
            c.active = bool(p["active"])
        c.rev = _next_rev(s, user.dairy_id)
        return {"customer": customer_dict(c, True)}

    # ---------- collections ----------
    def _post(self, s: Session, user: User, *, id: str, customer_id: str, type: str, amount_paise: int, txn_date: date,
              reason: str = "", collection_id: str | None = None, client_created_at=None,
              kind: str = "", method: str = "", ref_id: str | None = None) -> LedgerEntry:
        e = LedgerEntry(id=id, dairy_id=user.dairy_id, customer_id=customer_id, type=type, amount_paise=amount_paise,
                        txn_date=txn_date, reason=reason, collection_id=collection_id, created_by=user.id,
                        client_created_at=client_created_at, kind=kind, method=method, ref_id=ref_id,
                        rev=_next_rev(s, user.dairy_id))
        s.add(e)
        return e

    def _op_collection_create(self, s: Session, user: User, p: dict) -> dict:
        _need(user, P_COLLECTIONS_CREATE)
        cid = _uuid(p.get("id"))
        if s.get(Collection, cid):
            raise DomainError("duplicate_id", "This collection already exists", 409)
        cust = self._customer(s, user, p.get("customer_id"))
        if p.get("shift") not in SHIFTS:
            raise DomainError("invalid_shift", "Shift must be day or night", 422)
        # Milk type: sent by the device, otherwise taken from the farmer type.
        milk_type = p.get("milk_type") or (cust.milk_type if cust.milk_type in MILK_TYPES else None)
        m = self._measure(s, user, milk_type, p.get("qty"), p.get("fat"), p.get("snf"))
        when = _dt(p.get("client_created_at"))
        col = Collection(id=cid, dairy_id=user.dairy_id, customer_id=cust.id, date=_date(p.get("date")), shift=p["shift"],
                         created_by=user.id, client_created_at=when, rev=_next_rev(s, user.dairy_id), **m)
        s.add(col)
        if not cust.active:
            # Supplying milk again reactivates an inactive customer, if the plan has room for one more active customer.
            # Otherwise the milk is still recorded and the customer stays inactive; the new rev sends that back to phones
            # that had already shown them as active.
            limit = billing.entitlements(s, user.dairy_id).plan.max_customers
            if limit is None or billing.active_customers(s, user.dairy_id) < limit:
                cust.active = True
            cust.rev = _next_rev(s, user.dairy_id)
        s.flush()
        self._post(s, user, id=new_id(), customer_id=cust.id, type="collection", amount_paise=col.amount_paise,
                   txn_date=col.date, collection_id=col.id, client_created_at=when)
        self._kapat_add(s, user, col)  # private: never part of the reply, which Milk Collectors receive too
        return self._with_balance(s, user, col)

    def _measure(self, s: Session, user: User, milk_type, qty, fat, snf) -> dict:
        """Validated milk type, quantity and quality of a collection, with its rate and amount from the server's rate chart."""
        qty, fat, snf = _num(qty, "Quantity"), _num(fat, "Fat"), _num(snf, "SNF")
        if not (0 < qty <= MAX_QTY):
            raise DomainError("invalid_qty", "Enter a valid quantity", 422)
        if milk_type not in MILK_TYPES:
            raise DomainError("milk_type_required", "Select cow or buffalo milk", 422)
        try:  # the server's rate chart is authoritative
            rate = RateEngine(self.rate_config(s, user.dairy_id, milk_type)).rate(fat, snf)
        except ValueError:
            raise DomainError("below_base_quality", "Fat/SNF is below the base quality", 422)
        rate_paise = round(rate * 100)
        return {"milk_type": milk_type, "qty": round(qty, 2), "fat": round(fat, 2), "snf": round(snf, 2),
                "rate_paise": rate_paise, "amount_paise": round(round(qty, 2) * rate_paise)}

    def _op_collection_update(self, s: Session, user: User, p: dict) -> dict:
        """Owner (Admin) only: corrects milk type, quantity, fat or SNF of a saved collection. The rate is worked out
        again from the current rate chart, and the collection's ledger line is corrected to the new amount."""
        _need(user, P_COLLECTIONS_EDIT)
        col = s.get(Collection, _uuid(p.get("id")))
        if not col or col.dairy_id != user.dairy_id:
            raise DomainError("collection_not_found", "Collection not found", 404)
        if col.voided_at is not None:
            raise DomainError("collection_voided", "A deleted collection cannot be edited", 409)
        m = self._measure(s, user, p.get("milk_type", col.milk_type), p.get("qty", col.qty), p.get("fat", col.fat), p.get("snf", col.snf))
        old_amount = col.amount_paise
        for k, v in m.items():
            setattr(col, k, v)
        col.rev = _next_rev(s, user.dairy_id)
        s.flush()
        if col.amount_paise != old_amount:
            # A collection has exactly one ledger line: it is corrected to the new amount and synced to every phone.
            e = s.scalar(select(LedgerEntry).where(LedgerEntry.collection_id == col.id, LedgerEntry.type == "collection"))
            e.amount_paise = col.amount_paise
            e.reason = _text(p.get("reason"), "Reason", 300) or f"Edited (was ₹{old_amount / 100:.2f})"
            e.rev = _next_rev(s, user.dairy_id)
        k = s.scalar(select(KapatEntry).where(KapatEntry.collection_id == col.id, KapatEntry.type == "kapat"))
        if k:  # worked out again at the rate it was made with, never at today's rate
            amount = _kapat_paise(k.rate_kind, k.rate_value, col.qty, col.amount_paise)
            if (amount, k.qty) != (k.amount_paise, col.qty):
                k.amount_paise, k.qty, k.rev = amount, col.qty, _next_rev(s, user.dairy_id)
        return self._with_balance(s, user, col)

    def _with_balance(self, s: Session, user: User, col: Collection) -> dict:
        out = {"collection": collection_dict(col)}
        if can(user.role, P_BALANCES_VIEW):  # Milk Collectors never receive financial information
            s.flush()
            out["balance"] = self.balance(s, col.customer_id)
        return out

    def _op_collection_void(self, s: Session, user: User, p: dict) -> dict:
        _need(user, P_COLLECTIONS_DELETE)
        col = s.get(Collection, _uuid(p.get("id")))
        if not col or col.dairy_id != user.dairy_id:
            raise DomainError("collection_not_found", "Collection not found", 404)
        if col.voided_at is None:
            col.voided_at, col.voided_by, col.rev = utcnow(), user.id, _next_rev(s, user.dairy_id)
            s.flush()
            self._post(s, user, id=new_id(), customer_id=col.customer_id, type="collection_void", amount_paise=-col.amount_paise,
                       txn_date=col.date, collection_id=col.id, reason=_text(p.get("reason"), "Reason", 300))
            k = s.scalar(select(KapatEntry).where(KapatEntry.collection_id == col.id, KapatEntry.type == "kapat"))
            if k:
                s.add(KapatEntry(id=new_id(), dairy_id=col.dairy_id, customer_id=col.customer_id, type="kapat_void",
                                 amount_paise=-k.amount_paise, collection_id=col.id, qty=k.qty, rate_kind=k.rate_kind,
                                 rate_value=k.rate_value, txn_date=col.date, created_by=user.id, rev=_next_rev(s, user.dairy_id)))
        return self._with_balance(s, user, col)

    def _op_collection_receipt(self, s: Session, user: User, p: dict) -> dict:
        """Records that a receipt for this collection was sent to the farmer by WhatsApp or SMS."""
        _need(user, P_COLLECTIONS_CREATE)
        col = s.get(Collection, _uuid(p.get("id")))
        if not col or col.dairy_id != user.dairy_id or (not can(user.role, P_COLLECTIONS_VIEW_ALL) and col.created_by != user.id):
            raise DomainError("collection_not_found", "Collection not found", 404)
        channel = p.get("channel")
        if channel not in RECEIPT_CHANNELS:
            raise DomainError("invalid_channel", "Channel must be whatsapp or sms", 422)
        col.receipt_channel, col.receipt_sent_at = channel, _dt(p.get("sent_at")) or utcnow()
        col.rev = _next_rev(s, user.dairy_id)
        return {"collection": collection_dict(col)}

    # ---------- manual ledger transactions (Admin only) ----------
    def _op_ledger_adjust(self, s: Session, user: User, p: dict) -> dict:
        _need(user, P_BALANCES_MODIFY)
        direction = p.get("direction")
        if direction not in ("credit", "debit"):
            raise DomainError("invalid_direction", "Direction must be credit or debit", 422)
        kind = p.get("kind") or ""
        if kind not in ("", "receive") or (kind == "receive" and direction != "credit"):
            raise DomainError("invalid_kind", "This kind of entry is not allowed here", 422)
        amt = _paise(p.get("amount"))
        cust = self._customer(s, user, p.get("customer_id"))
        e = self._post(s, user, id=_uuid(p.get("id")), customer_id=cust.id, type=f"adjustment_{direction}",
                       amount_paise=amt if direction == "credit" else -amt, txn_date=_date(p.get("date")),
                       reason=_text(p.get("reason"), "Reason", 300, required=True), client_created_at=_dt(p.get("client_created_at")),
                       kind=kind, method=_method(p.get("method")))
        s.flush()
        return {"entry": ledger_dict(e), "balance": self.balance(s, cust.id)}

    def _op_ledger_payment(self, s: Session, user: User, p: dict) -> dict:
        """Money paid by the dairy to the farmer (reduces what the dairy owes): a payment, an advance, or a bill payment."""
        _need(user, P_BALANCES_MODIFY)
        cust = self._customer(s, user, p.get("customer_id"))
        kind = p.get("kind") or ""
        if kind not in ("", "advance", "bill"):
            raise DomainError("invalid_kind", "This kind of payment is not allowed", 422)
        ref_id = None
        if kind == "bill":
            bill = s.get(Bill, _uuid(p.get("bill_id"), "bill_id"))
            if not bill or bill.dairy_id != user.dairy_id or bill.customer_id != cust.id:
                raise DomainError("bill_not_found", "Bill not found", 404)
            if bill.voided_at:
                raise DomainError("bill_voided", "This bill was cancelled", 409)
            ref_id = bill.id
        e = self._post(s, user, id=_uuid(p.get("id")), customer_id=cust.id, type="payment", amount_paise=-_paise(p.get("amount")),
                       txn_date=_date(p.get("date")), reason=_text(p.get("reason"), "Note", 300), client_created_at=_dt(p.get("client_created_at")),
                       kind=kind, method=_method(p.get("method")), ref_id=ref_id)
        s.flush()
        return {"entry": ledger_dict(e), "balance": self.balance(s, cust.id)}

    # ---------- cattle feed (Admin only) ----------
    def _op_feed_product_save(self, s: Session, user: User, p: dict) -> dict:
        """Create or edit a feed product (same id = edit)."""
        _need(user, P_BALANCES_MODIFY)
        fid = _uuid(p.get("id"))
        f = s.get(FeedProduct, fid)
        if f and f.dairy_id != user.dairy_id:
            raise DomainError("duplicate_id", "This feed already exists", 409)
        category = _category(p.get("category"))
        if not category:
            raise DomainError("invalid_category", "Feed type must be feed or mineral", 422)
        if (p.get("unit") or "bag") not in FEED_UNITS:
            raise DomainError("invalid_unit", "Unit must be bag, kg, litre or pack", 422)
        price = round(_num(p.get("price", 0), "Price") * 100)
        if price < 0 or price > MAX_AMOUNT_PAISE:
            raise DomainError("invalid_amount", "Enter a valid price", 422)
        if not f:
            f = FeedProduct(id=fid, dairy_id=user.dairy_id)
            s.add(f)
        f.name = _text(p.get("name"), "Feed name", 120, required=True)
        f.category, f.unit, f.price_paise = category, p.get("unit") or "bag", price
        f.active = bool(p.get("active", True))
        f.rev = _next_rev(s, user.dairy_id)
        return {"product": feed_product_dict(f)}

    def _op_feed_issue(self, s: Session, user: User, p: dict) -> dict:
        """Feed given to a farmer. Cut in bill: also deducts the amount from their balance (ledger id from the device)."""
        _need(user, P_BALANCES_MODIFY)
        iid = _uuid(p.get("id"))
        if s.get(FeedIssue, iid):
            raise DomainError("duplicate_id", "This feed entry already exists", 409)
        cust = self._customer(s, user, p.get("customer_id"))
        product = None
        if p.get("product_id"):
            product = s.get(FeedProduct, _uuid(p.get("product_id"), "product_id"))
            if not product or product.dairy_id != user.dairy_id:
                raise DomainError("feed_not_found", "Feed not found", 404)
        category = _category(p.get("category") or (product.category if product else None))
        unit = p.get("unit") or (product.unit if product else "bag")
        if category not in FEED_CATEGORIES or unit not in FEED_UNITS:
            raise DomainError("invalid_category", "Select a valid feed", 422)
        qty = _num(p.get("qty"), "Quantity")
        if not (0 < qty <= MAX_QTY):
            raise DomainError("invalid_qty", "Enter a valid quantity", 422)
        settlement = p.get("settlement")
        if settlement not in FEED_SETTLEMENTS:
            raise DomainError("invalid_settlement", "Choose cut in bill or cash paid", 422)
        amount = _paise(p.get("amount"))
        when, day = _dt(p.get("client_created_at")), _date(p.get("date"))
        name = _text(p.get("product_name") or (product.name if product else ""), "Feed name", 120, required=True)
        f = FeedIssue(id=iid, dairy_id=user.dairy_id, customer_id=cust.id, product_id=product.id if product else None, product_name=name,
                      category=category, unit=unit, qty=round(qty, 2), amount_paise=amount, settlement=settlement,
                      method=_method(p.get("method")) if settlement == "cash" else "", txn_date=day, created_by=user.id,
                      client_created_at=when, rev=_next_rev(s, user.dairy_id))
        s.add(f)
        s.flush()
        out = {"issue": feed_issue_dict(f)}
        if settlement == "bill":
            e = self._post(s, user, id=_uuid(p.get("ledger_id"), "ledger_id"), customer_id=cust.id, type="adjustment_debit",
                           amount_paise=-amount, txn_date=day, reason=name, client_created_at=when, kind="feed", ref_id=f.id)
            s.flush()
            out.update(entry=ledger_dict(e), balance=self.balance(s, cust.id))
        return out

    # ---------- bills (Admin only) ----------
    def _op_bill_create(self, s: Session, user: User, p: dict) -> dict:
        """Saves a farmer's bill for a period. A farmer's live bills may not overlap, so nothing is billed twice."""
        _need(user, P_BALANCES_MODIFY)
        bid = _uuid(p.get("id"))
        if s.get(Bill, bid):
            raise DomainError("duplicate_id", "This bill already exists", 409)
        cust = self._customer(s, user, p.get("customer_id"))
        try:  # a cycle's end may still be ahead (e.g. 1–10 Dec billed on the 5th)
            start, end = date.fromisoformat(str(p.get("start"))), date.fromisoformat(str(p.get("end")))
        except ValueError:
            raise DomainError("invalid_date", "Bill dates must be YYYY-MM-DD", 422)
        if end < start:
            raise DomainError("invalid_period", "The bill period ends before it starts", 422)
        if start > utcnow().date() + timedelta(days=1) or (end - start).days > 92:
            raise DomainError("invalid_period", "Choose a bill period that has started and is at most 3 months", 422)
        clash = s.scalars(select(Bill).where(Bill.customer_id == cust.id, Bill.voided_at.is_(None),
                                             Bill.start_date <= end, Bill.end_date >= start).limit(1)).first()
        if clash and (clash.start_date, clash.end_date) == (start, end):
            raise DomainError("bill_exists", "A bill for this farmer and period already exists", 409)
        if clash:
            raise DomainError("bill_overlaps", f"This farmer already has a bill for {clash.start_date.isoformat()} to "
                                               f"{clash.end_date.isoformat()}, which overlaps these dates", 409)
        b = Bill(id=bid, dairy_id=user.dairy_id, customer_id=cust.id, start_date=start, end_date=end, created_by=user.id,
                 rev=_next_rev(s, user.dairy_id))
        s.add(b)
        return {"bill": bill_dict(b)}

    def _op_bill_void(self, s: Session, user: User, p: dict) -> dict:
        """Cancels a bill nothing was paid on (e.g. made for the wrong dates). It stays for history; its dates can be billed again."""
        _need(user, P_BALANCES_MODIFY)
        b = s.get(Bill, _uuid(p.get("id")))
        if not b or b.dairy_id != user.dairy_id:
            raise DomainError("bill_not_found", "Bill not found", 404)
        if b.voided_at:
            return {"bill": bill_dict(b)}
        paid = s.scalar(select(func.count()).select_from(LedgerEntry).where(LedgerEntry.ref_id == b.id, LedgerEntry.kind == "bill"))
        if paid:
            raise DomainError("bill_has_payments", "A bill with payments cannot be cancelled", 409)
        b.voided_at, b.voided_by, b.rev = utcnow(), user.id, _next_rev(s, user.dairy_id)
        return {"bill": bill_dict(b)}

    def _op_bill_cycle_save(self, s: Session, user: User, p: dict) -> dict:
        """The owner's bill cycle (see bill_cycle.py). Bills already made keep their own dates."""
        _need(user, P_SETTINGS_MANAGE)
        cycle = bill_cycle.parse(p.get("cycle"))
        d = s.get(Dairy, _dairy_id(user))
        d.bill_cycle = json.dumps(cycle)
        _next_rev(s, d.id)
        return {"bill_cycle": cycle}

    # ---------- private kapat and festival bonus (owner only) ----------
    def _kapat_add(self, s: Session, user: User, col: Collection) -> None:
        """Sets aside this collection's kapat at the rate in force on its date. Saved once and never changed by a later rate."""
        rate = s.scalar(select(KapatRate).where(KapatRate.dairy_id == col.dairy_id, KapatRate.from_date <= col.date)
                        .order_by(KapatRate.from_date.desc(), KapatRate.rev.desc()).limit(1))
        if not rate or not rate.value:
            return
        amount = _kapat_paise(rate.kind, rate.value, col.qty, col.amount_paise)
        if amount <= 0:
            return
        s.add(KapatEntry(id=new_id(), dairy_id=col.dairy_id, customer_id=col.customer_id, type="kapat", amount_paise=amount,
                         collection_id=col.id, qty=col.qty, rate_kind=rate.kind, rate_value=rate.value, txn_date=col.date,
                         created_by=user.id, client_created_at=col.client_created_at, rev=_next_rev(s, col.dairy_id)))

    def bonus_balance(self, s: Session, customer_id: str) -> int:
        return int(s.scalar(select(func.coalesce(func.sum(KapatEntry.amount_paise), 0)).where(KapatEntry.customer_id == customer_id)) or 0)

    def _op_kapat_rate_save(self, s: Session, user: User, p: dict) -> dict:
        """A new kapat rate from a date on. It cannot start before the day it was set, so kapat already saved never changes."""
        _need(user, P_KAPAT_MANAGE)
        rid = _uuid(p.get("id"))
        if s.get(KapatRate, rid):
            raise DomainError("duplicate_id", "This rate already exists", 409)
        kind = p.get("kind")
        if kind not in KAPAT_KINDS:
            raise DomainError("invalid_kapat_kind", "Kapat must be per litre or a per cent of the milk amount", 422)
        value = round(_num(p.get("value"), "Rate") * 100)
        if not 0 <= value <= MAX_KAPAT[kind]:
            raise DomainError("invalid_kapat_rate", "Enter a valid kapat rate", 422)
        try:
            start = date.fromisoformat(str(p.get("from")))
        except ValueError:
            raise DomainError("invalid_date", "from must be YYYY-MM-DD", 422)
        saved = _dt(p.get("client_created_at"))  # set offline: counts from the day the owner set it, not the day it synced
        first = min(billing.today(), (saved + billing.IST).date()) if saved else billing.today()
        if start < first:
            raise DomainError("kapat_past_date", "A new kapat rate cannot start before today", 422)
        if start > billing.today() + timedelta(days=366):
            raise DomainError("future_date", "Choose a date within the next year", 422)
        r = KapatRate(id=rid, dairy_id=user.dairy_id, kind=kind, value=value, from_date=start, created_by=user.id,
                      rev=_next_rev(s, user.dairy_id))
        s.add(r)
        s.flush()
        return {"rate": kapat_rate_dict(r)}

    def _op_bonus_give(self, s: Session, user: User, p: dict) -> dict:
        """Festival bonus paid out of farmers' private bonus balances: one farmer or many in one go, never more than a balance."""
        _need(user, P_KAPAT_MANAGE)
        items = p.get("items")
        if not isinstance(items, list) or not 0 < len(items) <= MAX_BONUS_ITEMS:
            raise DomainError("invalid_items", "Choose at least one farmer", 422)
        when, note, client_at = _date(p.get("date")), _text(p.get("note"), "Note", 120), _dt(p.get("client_created_at"))
        seen: set[str] = set()
        out = []
        for it in items:
            it = it if isinstance(it, dict) else {}
            eid, cust = _uuid(it.get("id")), self._customer(s, user, it.get("customer_id"))
            if cust.id in seen or s.get(KapatEntry, eid):
                raise DomainError("duplicate_id", "This bonus was already given", 409)
            seen.add(cust.id)
            amount = _paise(it.get("amount"))
            if amount > self.bonus_balance(s, cust.id):
                raise DomainError("bonus_over_balance", f"Bonus for {cust.name} is more than the bonus balance", 422)
            s.add(KapatEntry(id=eid, dairy_id=user.dairy_id, customer_id=cust.id, type="bonus", amount_paise=-amount, note=note,
                             txn_date=when, created_by=user.id, client_created_at=client_at, rev=_next_rev(s, user.dairy_id)))
            out.append({"id": eid, "customer_id": cust.id})
        s.flush()
        return {"given": [{**o, "bonus_balance": self.bonus_balance(s, o["customer_id"]) / 100} for o in out]}

    OPS = {
        "customer.create": "_op_customer_create", "customer.update": "_op_customer_update",
        "collection.create": "_op_collection_create", "collection.void": "_op_collection_void", "collection.update": "_op_collection_update",
        "collection.receipt": "_op_collection_receipt",
        "ledger.adjust": "_op_ledger_adjust", "ledger.payment": "_op_ledger_payment", "rates.save": "_op_rates_save",
        "feed.product.save": "_op_feed_product_save", "feed.issue": "_op_feed_issue", "bill.create": "_op_bill_create",
        "bill.void": "_op_bill_void", "bill.cycle.save": "_op_bill_cycle_save",
        "kapat.rate.save": "_op_kapat_rate_save", "bonus.give": "_op_bonus_give",
    }

    # ---------- idempotent operation processing ----------
    def apply_op(self, s: Session, user: User, op: dict) -> dict:
        """Apply one device operation exactly once. Returns {op_id, status, duplicate, data|error}."""
        dairy_id = _dairy_id(user)
        try:
            op_id = _uuid(op.get("op_id"), "op_id")
        except DomainError as e:
            return {"op_id": str(op.get("op_id")), "status": "rejected", "duplicate": False, "error": {"code": e.code, "message": e.message}}
        prev = s.get(ProcessedOp, op_id)
        if prev:
            return self._replay(prev, user)
        op_type, handler = op.get("type"), self.OPS.get(op.get("type") or "")
        try:
            if not handler:
                raise DomainError("unknown_operation", "Unsupported operation", 422)
            billing.check_op(s, dairy_id, op_type, op.get("payload") or {})
            data = getattr(self, handler)(s, user, op.get("payload") or {})
            s.add(ProcessedOp(op_id=op_id, dairy_id=dairy_id, user_id=user.id, type=op_type, status="applied", result=json.dumps(data)))
            s.commit()
            return {"op_id": op_id, "status": "applied", "duplicate": False, "data": data}
        except DomainError as e:
            s.rollback()
            if not e.final:  # refused by the plan: not remembered, so it goes through once the plan is renewed or upgraded
                log.info("op %s (%s) refused by plan: %s", op_id, op_type, e.code)
                return {"op_id": op_id, "status": "rejected", "duplicate": False, "error": {"code": e.code, "message": e.message}}
            # A business rejection is final: remember it so retries get the same answer and nothing is half-applied.
            s.add(ProcessedOp(op_id=op_id, dairy_id=dairy_id, user_id=user.id, type=str(op_type)[:40], status="rejected",
                              error_code=e.code, error_message=e.message[:300]))
            try:
                s.commit()
            except IntegrityError:
                s.rollback()
            log.warning("op %s (%s) rejected: %s", op_id, op_type, e.code)
            return {"op_id": op_id, "status": "rejected", "duplicate": False, "error": {"code": e.code, "message": e.message}}
        except IntegrityError:
            s.rollback()
            prev = s.get(ProcessedOp, op_id)
            if prev:  # the same operation was committed concurrently
                return self._replay(prev, user)
            log.exception("op %s (%s) hit a constraint", op_id, op_type)
            s.add(ProcessedOp(op_id=op_id, dairy_id=dairy_id, user_id=user.id, type=str(op_type)[:40], status="rejected",
                              error_code="conflict", error_message="This record conflicts with existing data"))
            s.commit()
            return {"op_id": op_id, "status": "rejected", "duplicate": False,
                    "error": {"code": "conflict", "message": "This record conflicts with existing data"}}

    @staticmethod
    def _replay(prev: ProcessedOp, user: User) -> dict:
        if prev.user_id != user.id:
            return {"op_id": prev.op_id, "status": "rejected", "duplicate": True,
                    "error": {"code": "op_id_conflict", "message": "Operation ID already used"}}
        if prev.status == "applied":
            return {"op_id": prev.op_id, "status": "applied", "duplicate": True, "data": json.loads(prev.result)}
        return {"op_id": prev.op_id, "status": "rejected", "duplicate": True,
                "error": {"code": prev.error_code, "message": prev.error_message}}

    # ---------- reads ----------
    def balance(self, s: Session, customer_id: str) -> float:
        total_paise = s.scalar(select(func.coalesce(func.sum(LedgerEntry.amount_paise), 0)).where(LedgerEntry.customer_id == customer_id))
        return int(total_paise or 0) / 100

    def balances(self, s: Session, dairy_id: int, customer_ids: list[str]) -> dict[str, float]:
        if not customer_ids:
            return {}
        rows = s.execute(select(LedgerEntry.customer_id, func.sum(LedgerEntry.amount_paise))
                         .where(LedgerEntry.dairy_id == dairy_id, LedgerEntry.customer_id.in_(customer_ids)).group_by(LedgerEntry.customer_id)).all()
        return {cid: int(total or 0) / 100 for cid, total in rows}

    def list_customers(self, s: Session, user: User, q: str = "", active: bool | None = None, limit: int = 50, offset: int = 0) -> dict:
        dairy_id = _dairy_id(user)
        full = can(user.role, P_CUSTOMERS_MANAGE)
        cond = [Customer.dairy_id == dairy_id]
        if active is not None:
            cond.append(Customer.active == active)
        t = q.strip()
        if t:
            like = f"%{t.lower()}%"
            match = [func.lower(Customer.name).like(like), func.lower(Customer.village).like(like)]
            if full:
                match.append(Customer.phone.like(f"%{t}%"))
            if t.isdigit():
                match.append(Customer.number == int(t))
            cond.append(or_(*match))
        total = s.scalar(select(func.count()).select_from(Customer).where(*cond))
        rows = s.scalars(select(Customer).where(*cond).order_by(Customer.number).limit(limit).offset(offset)).all()
        items = [customer_dict(c, full) for c in rows]
        if can(user.role, P_BALANCES_VIEW):
            bal = self.balances(s, dairy_id, [c.id for c in rows])
            for it in items:
                it["balance"] = bal.get(it["id"], 0.0)
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def customer_ledger(self, s: Session, user: User, customer_id: str, limit: int = 100, offset: int = 0) -> dict:
        _need(user, P_BALANCES_VIEW)
        c = self._customer(s, user, customer_id)
        rows = s.scalars(select(LedgerEntry).where(LedgerEntry.customer_id == c.id)
                         .order_by(LedgerEntry.txn_date.desc(), LedgerEntry.created_at.desc()).limit(limit).offset(offset)).all()
        return {"customer_id": c.id, "balance": self.balance(s, c.id), "items": [ledger_dict(e) for e in rows], "limit": limit, "offset": offset}

    def list_collections(self, s: Session, user: User, start: date | None = None, end: date | None = None,
                         customer_id: str | None = None, limit: int = 100, offset: int = 0) -> dict:
        cond = [Collection.dairy_id == _dairy_id(user)]
        if not can(user.role, P_COLLECTIONS_VIEW_ALL):
            cond.append(Collection.created_by == user.id)  # Milk Collectors only see their own entries
        if start:
            cond.append(Collection.date >= start)
        if end:
            cond.append(Collection.date <= end)
        if customer_id:
            cond.append(Collection.customer_id == customer_id)
        rows = s.scalars(select(Collection).where(*cond).order_by(Collection.date.desc(), Collection.created_at.desc()).limit(limit).offset(offset)).all()
        return {"items": [collection_dict(c) for c in rows], "limit": limit, "offset": offset}

    # ---------- sync pull ----------
    def pull(self, s: Session, user: User, since: int = 0, limit: int = 500) -> dict:
        """Changes after cursor `since`, scoped to what this role may see. Page until has_more is false."""
        dairy_id = _dairy_id(user)
        dairy = s.get(Dairy, dairy_id)
        upper = dairy.rev
        admin_money = can(user.role, P_BALANCES_VIEW)
        full = can(user.role, P_CUSTOMERS_MANAGE)
        owner = can(user.role, P_KAPAT_MANAGE)  # the private kapat and bonus balances go to the owner's phones only

        def page(model, *extra):
            return s.scalars(select(model).where(model.dairy_id == dairy_id, model.rev > since, model.rev <= upper, *extra)
                             .order_by(model.rev).limit(limit)).all()

        own = [] if can(user.role, P_COLLECTIONS_VIEW_ALL) else [Collection.created_by == user.id]
        sets = {"customers": page(Customer), "collections": page(Collection, *own), "ledger": page(LedgerEntry) if admin_money else [],
                "feed_products": page(FeedProduct) if admin_money else [], "feed_issues": page(FeedIssue) if admin_money else [],
                "bills": page(Bill) if admin_money else [],
                "kapat_rates": page(KapatRate) if owner else [], "kapat_entries": page(KapatEntry) if owner else []}
        full_pages = [rows[-1].rev for rows in sets.values() if len(rows) == limit]
        cursor = min(full_pages) if full_pages else upper
        sets = {k: [r for r in rows if r.rev <= cursor] for k, rows in sets.items()}
        out = {
            "cursor": cursor, "has_more": bool(full_pages), "dairy": dairy_dict(dairy),
            "customers": [customer_dict(c, full) for c in sets["customers"]],
            "collections": [collection_dict(c) for c in sets["collections"]],
            "ledger": [ledger_dict(e) for e in sets["ledger"]],
            "feed_products": [feed_product_dict(f) for f in sets["feed_products"]],
            "feed_issues": [feed_issue_dict(f) for f in sets["feed_issues"]],
            "bills": [bill_dict(b) for b in sets["bills"]],
        }
        if owner:
            out["kapat_rates"] = [kapat_rate_dict(r) for r in sets["kapat_rates"]]
            out["kapat_entries"] = [kapat_entry_dict(e) for e in sets["kapat_entries"]]
        rate = s.get(RateConfigRow, dairy_id)
        if rate and since < rate.rev <= cursor:
            out["rate_configs"] = self.rate_configs(s, dairy_id)
        if admin_money:
            touched = {e.customer_id for e in sets["ledger"]} | {c.id for c in sets["customers"]}
            bal = self.balances(s, dairy_id, list(touched))
            out["balances"] = [{"customer_id": cid, "balance": bal.get(cid, 0.0)} for cid in sorted(touched)]
        out["subscription"] = billing.subscription_dict(s, dairy_id, full=can(user.role, P_SETTINGS_MANAGE))
        return out

    # ---------- subscription & collectors (online only) ----------
    def subscription(self, s: Session, user: User) -> dict:
        out = billing.subscription_dict(s, _dairy_id(user), full=can(user.role, P_SETTINGS_MANAGE))
        s.commit()
        return out

    def plans(self, s: Session, user: User) -> dict:
        _need(user, P_SETTINGS_MANAGE)
        _dairy_id(user)
        return {"items": billing.owner_plans(s)}

    def subscription_payments(self, s: Session, user: User) -> dict:
        _need(user, P_SETTINGS_MANAGE)
        return {"items": billing.owner_payments(s, _dairy_id(user))}

    def request_payment(self, s: Session, user: User, p: dict) -> dict:
        _need(user, P_SETTINGS_MANAGE)
        pay = billing.request_payment(s, _dairy_id(user), p)
        s.commit()
        return billing.owner_payment_dict(pay)

    def _collector(self, s: Session, dairy_id: int, collector_id: int) -> User:
        u = s.get(User, collector_id)
        if not u or u.dairy_id != dairy_id or u.role != ROLE_COLLECTOR:
            raise DomainError("collector_not_found", "Collector not found", 404)
        return u

    def collectors(self, s: Session, dairy_id: int) -> dict:
        """A dairy's collectors with today's collections (India date). Shared by the app and the admin panel."""
        rows = s.scalars(select(User).where(User.dairy_id == dairy_id, User.role == ROLE_COLLECTOR)
                         .order_by(User.active.desc(), User.name)).all()
        stats = {uid: (n, qty, last) for uid, n, qty, last in s.execute(
            select(Collection.created_by, func.count(), func.coalesce(func.sum(Collection.qty), 0), func.max(Collection.created_at))
            .where(Collection.dairy_id == dairy_id, Collection.date == billing.today(), Collection.voided_at.is_(None))
            .group_by(Collection.created_by)).all()}
        items = []
        for u in rows:
            n, qty, last = stats.get(u.id, (0, 0, None))
            items.append({**collector_dict(u), "today": {"collections": n, "litres": round(float(qty), 2), "last_at": _iso(last)}})
        ent = billing.entitlements(s, dairy_id)
        return {"items": items, "seats": {"used": billing.active_collectors(s, dairy_id), "limit": ent.plan.max_collectors}}

    def list_collectors(self, s: Session, user: User) -> dict:
        _need(user, P_EMPLOYEES_MANAGE)
        return self.collectors(s, _dairy_id(user))

    @staticmethod
    def _free_number(s: Session, phone: str, dairy_id: int) -> None:
        """The number must not be in use by an active account. An account that signed in but never set up a dairy is
        not using it: it is closed (and signed out) so the number can join this dairy."""
        active = s.scalar(select(User).where(User.phone == phone, User.active.is_(True)))
        if not active:
            return
        if active.dairy_id == dairy_id and active.role == ROLE_COLLECTOR:
            raise DomainError("collector_exists", "This number is already a collector of your dairy", 409)
        if active.dairy_id is not None:
            raise DomainError("phone_in_use", "This number is already used by another dairy account", 409)
        active.active = False
        s.execute(update(RefreshSession).where(RefreshSession.user_id == active.id, RefreshSession.revoked.is_(False))
                  .values(revoked=True, revoked_reason="deactivated"))
        s.flush()

    def add_collector_to(self, s: Session, dairy_id: int, p: dict) -> User:
        """Adds a Milk Collector by mobile number. They sign in with it and see only Collect and Customers.
        A collector this dairy deactivated earlier is reactivated (same account, same history). No commit."""
        phone = normalize_phone(str(p.get("phone") or ""))
        name = _text(p.get("name"), "Name", 120, required=True)
        self._free_number(s, phone, dairy_id)
        billing.check_collector_seat(s, dairy_id)
        u = s.scalar(select(User).where(User.phone == phone, User.dairy_id == dairy_id, User.role == ROLE_COLLECTOR))
        if not u:
            u = User(phone=phone, role=ROLE_COLLECTOR, dairy_id=dairy_id)
            s.add(u)
        u.name, u.active = name, True
        s.flush()
        return u

    def update_collector_of(self, s: Session, dairy_id: int, collector_id: int, p: dict) -> User:
        """Rename, deactivate (signed out everywhere at once) or reactivate a collector. No commit."""
        u = self._collector(s, dairy_id, collector_id)
        if "name" in p:
            u.name = _text(p["name"], "Name", 120, required=True)
        if "active" in p and bool(p["active"]) != u.active:
            if p["active"]:
                self._free_number(s, u.phone, dairy_id)
                billing.check_collector_seat(s, dairy_id)
                u.active = True
            else:
                u.active = False
                s.execute(update(RefreshSession).where(RefreshSession.user_id == u.id, RefreshSession.revoked.is_(False))
                          .values(revoked=True, revoked_reason="deactivated"))
        s.flush()
        return u

    def add_collector(self, s: Session, user: User, p: dict) -> dict:
        _need(user, P_EMPLOYEES_MANAGE)
        u = self.add_collector_to(s, _dairy_id(user), p)
        s.commit()
        return collector_dict(u)

    def update_collector(self, s: Session, user: User, collector_id: int, p: dict) -> dict:
        _need(user, P_EMPLOYEES_MANAGE)
        u = self.update_collector_of(s, _dairy_id(user), collector_id, p)
        s.commit()
        return collector_dict(u)
