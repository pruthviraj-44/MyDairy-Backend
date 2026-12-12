"""Subscriptions: plans, what a dairy may do on its plan, and payments that extend it.

Status is worked out from dates (India time), never stored:
  trial / active  -> today is on or before ends_on (expiring = 7 days or fewer left)
  grace           -> up to plan.grace_days after ends_on: everything works, the app shows a renewal banner
  expired         -> after the grace period: read-only (balances, bills and farmer payments still work)
  suspended       -> set by company staff: read-only
"""
from __future__ import annotations

import calendar
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .errors import DomainError
from .schema import (
    PAYMENT_METHODS, PAYMENT_SOURCES, PLAN_FEATURES, ROLE_COLLECTOR, CompanySettings, Customer, Payment, Plan, Subscription,
    SubscriptionEvent, User, utcnow,
)

IST = timedelta(hours=5, minutes=30)
EXPIRING_DAYS = 7
LATE_SYNC_DAYS = 3  # a collection saved offline before read-only began is still accepted this long after
MAX_PRICE_PAISE = 10_00_000_00  # ₹10 lakh
# Still allowed when read-only: settling with farmers must never be blocked.
READ_ONLY_ALLOWED = frozenset({"bill.create", "bill.void", "ledger.payment", "collection.receipt", "bonus.give"})
FEATURE_OPS = {"feed.product.save": "cattle_feed", "feed.issue": "cattle_feed", "bill.create": "bills", "bill.void": "bills",
               "bill.cycle.save": "bills"}


def today() -> date:
    return (utcnow() + IST).date()


def add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _ist_midnight_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day) - IST


@dataclass
class Entitlements:
    sub: Subscription
    plan: Plan
    status: str  # trial | active | grace | expired | suspended
    features: frozenset[str]

    @property
    def read_only(self) -> bool:
        return self.status in ("expired", "suspended")

    @property
    def grace_ends_on(self) -> date:
        return self.sub.ends_on + timedelta(days=self.plan.grace_days)

    @property
    def read_only_from(self) -> date:
        return self.grace_ends_on + timedelta(days=1)

    @property
    def days_left(self) -> int:
        return (self.sub.ends_on - today()).days + 1

    @property
    def expiring(self) -> bool:
        return self.status in ("trial", "active") and self.days_left <= EXPIRING_DAYS


def _status(sub: Subscription, plan: Plan, on: date) -> str:
    if sub.suspended_at is not None:
        return "suspended"
    if on <= sub.ends_on:
        return "trial" if sub.cycle == "trial" else "active"
    if on <= sub.ends_on + timedelta(days=plan.grace_days):
        return "grace"
    return "expired"


def _features(plan: Plan) -> frozenset[str]:
    try:
        return frozenset(f for f in json.loads(plan.features or "[]") if f in PLAN_FEATURES)
    except ValueError:
        return frozenset()


def _event(s: Session, dairy_id: int, kind: str, staff_id: int | None = None, payment_id: int | None = None, **details) -> None:
    s.add(SubscriptionEvent(dairy_id=dairy_id, kind=kind, staff_id=staff_id, payment_id=payment_id,
                            details=json.dumps(details, default=str)))


def default_trial_plan(s: Session) -> Plan:
    plan = s.scalar(select(Plan).where(Plan.is_default_trial.is_(True), Plan.archived_at.is_(None)))
    if not plan:
        raise DomainError("no_trial_plan", "No trial plan is set up. Contact MyDairy support.", 503)
    return plan


def start_trial(s: Session, dairy_id: int) -> Subscription:
    """A new dairy starts on the default trial plan (trial_days, counted from today)."""
    plan = default_trial_plan(s)
    t = today()
    sub = Subscription(dairy_id=dairy_id, plan_id=plan.id, cycle="trial", starts_on=t,
                       ends_on=t + timedelta(days=plan.trial_days - 1), suspend_reason="")
    s.add(sub)
    _event(s, dairy_id, "trial_started", days=plan.trial_days, plan=plan.code)
    s.flush()
    return sub


def entitlements(s: Session, dairy_id: int) -> Entitlements:
    sub = s.get(Subscription, dairy_id) or start_trial(s, dairy_id)
    plan = s.get(Plan, sub.plan_id)
    return Entitlements(sub=sub, plan=plan, status=_status(sub, plan, today()), features=_features(plan))


def active_customers(s: Session, dairy_id: int) -> int:
    return s.scalar(select(func.count()).select_from(Customer).where(Customer.dairy_id == dairy_id, Customer.active.is_(True)))


def active_collectors(s: Session, dairy_id: int) -> int:
    return s.scalar(select(func.count()).select_from(User).where(User.dairy_id == dairy_id, User.role == ROLE_COLLECTOR,
                                                                  User.active.is_(True)))


def _refuse(code: str, message: str, status: int = 403) -> DomainError:
    return DomainError(code, message, status, final=False)


def ensure_writable(ent: Entitlements) -> None:
    if ent.read_only:
        if ent.status == "suspended":
            raise _refuse("subscription_suspended", "This dairy's account is suspended. Contact MyDairy support.")
        raise _refuse("subscription_read_only", "Your plan has expired. Renew it to add new entries.", 402)


def _late_offline_entry(ent: Entitlements, payload: dict) -> bool:
    """A collection saved on the phone before read-only began, synced up to LATE_SYNC_DAYS later."""
    if ent.status != "expired":
        return False
    try:
        saved = datetime.fromisoformat(str(payload.get("client_created_at") or "").replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return False
    cutoff = _ist_midnight_utc(ent.read_only_from)
    return saved < cutoff and utcnow() < cutoff + timedelta(days=LATE_SYNC_DAYS)


def check_op(s: Session, dairy_id: int, op_type: str, payload: dict) -> None:
    """Refuses a device operation the dairy's plan does not allow. Refusals are not final (see DomainError)."""
    ent = entitlements(s, dairy_id)
    if ent.read_only and op_type not in READ_ONLY_ALLOWED and not (op_type == "collection.create" and _late_offline_entry(ent, payload)):
        ensure_writable(ent)
    feature = FEATURE_OPS.get(op_type)
    if feature and feature not in ent.features:
        raise _refuse("feature_not_in_plan", "Your plan does not include this feature. Upgrade to use it.")
    limit = ent.plan.max_customers
    if limit is None:
        return
    adds_customer = op_type == "customer.create" and payload.get("active", True) is not False
    if op_type == "customer.update" and payload.get("active") is True:
        c = s.get(Customer, str(payload.get("id")))
        adds_customer = bool(c and c.dairy_id == dairy_id and not c.active)
    if adds_customer and active_customers(s, dairy_id) >= limit:
        raise _refuse("plan_limit_customers", f"Your plan allows {limit} active customers. Upgrade to add more.")


def check_collector_seat(s: Session, dairy_id: int) -> None:
    ent = entitlements(s, dairy_id)
    ensure_writable(ent)
    limit = ent.plan.max_collectors
    if limit is not None and active_collectors(s, dairy_id) >= limit:
        raise _refuse("plan_limit_collectors", f"Your plan allows {limit} collectors. Upgrade to add more.")


# ---------- serializers ----------
def plan_dict(p: Plan, full: bool = True) -> dict:
    out = {"id": p.id, "code": p.code, "name_en": p.name_en, "name_mr": p.name_mr, "max_collectors": p.max_collectors,
           "max_customers": p.max_customers, "features": sorted(_features(p))}
    if full:
        out.update(description_en=p.description_en, description_mr=p.description_mr, color=p.color,
                   price_monthly=p.price_monthly_paise / 100, price_yearly=p.price_yearly_paise / 100, trial_days=p.trial_days,
                   grace_days=p.grace_days, visible=p.visible, is_default_trial=p.is_default_trial, sort=p.sort,
                   archived=p.archived_at is not None)
    return out


def subscription_dict(s: Session, dairy_id: int, full: bool) -> dict:
    """What the app shows and enforces offline. Milk Collectors get the status only, without prices or usage."""
    ent = entitlements(s, dairy_id)
    out = {"status": ent.status, "read_only": ent.read_only, "expiring": ent.expiring, "days_left": ent.days_left,
           "ends_on": ent.sub.ends_on.isoformat(), "grace_ends_on": ent.grace_ends_on.isoformat(),
           "plan": plan_dict(ent.plan, full=False)}
    if full:
        cs = company_settings(s)
        nxt = s.get(Plan, ent.sub.next_plan_id) if ent.sub.next_plan_id else None
        out.update(cycle=ent.sub.cycle, starts_on=ent.sub.starts_on.isoformat(), suspend_reason=ent.sub.suspend_reason,
                   suspended_at=ent.sub.suspended_at.isoformat() + "Z" if ent.sub.suspended_at else None,
                   next_plan=plan_dict(nxt, full=False) if nxt else None,
                   usage={"collectors": active_collectors(s, dairy_id), "customers": active_customers(s, dairy_id)},
                   renew={"upi_id": cs.upi_id, "support_phone": cs.support_phone, "company_name": cs.company_name})
    return out


def payment_dict(p: Payment) -> dict:
    return {"id": p.id, "receipt_no": p.receipt_no, "dairy_id": p.dairy_id, "plan_id": p.plan_id, "plan_name": p.plan_name,
            "amount": p.amount_paise / 100, "months": p.months, "period_start": p.period_start.isoformat(),
            "period_end": p.period_end.isoformat(), "method": p.method, "status": p.status, "source": p.source,
            "reference": p.reference, "note": p.note, "recorded_by": p.recorded_by,
            "paid_at": p.paid_at.isoformat() + "Z" if p.paid_at else None, "created_at": p.created_at.isoformat() + "Z"}


# ---------- company settings ----------
def company_settings(s: Session) -> CompanySettings:
    cs = s.get(CompanySettings, 1)
    if not cs:
        cs = CompanySettings(id=1)
        s.add(cs)
        s.flush()
    return cs


def _next_receipt_no(s: Session) -> str:
    company_settings(s)
    s.execute(update(CompanySettings).where(CompanySettings.id == 1).values(next_receipt_no=CompanySettings.next_receipt_no + 1))
    cs = s.get(CompanySettings, 1)
    s.refresh(cs)
    return f"{cs.receipt_prefix}{cs.next_receipt_no - 1:04d}"


# ---------- plans ----------
def _int(v, field: str, lo: int, hi: int, nullable: bool = False) -> int | None:
    if v is None and nullable:
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise DomainError("invalid_number", f"{field} must be a whole number", 422)
    if not lo <= n <= hi:
        raise DomainError("out_of_range", f"{field} must be between {lo} and {hi}", 422)
    return n


def _price(v, field: str) -> int:
    try:
        p = round(float(v) * 100)
    except (TypeError, ValueError):
        raise DomainError("invalid_number", f"{field} must be a number", 422)
    if not 0 <= p <= MAX_PRICE_PAISE:
        raise DomainError("invalid_amount", f"Enter a valid {field.lower()}", 422)
    return p


def _str(v, field: str, n: int, required: bool = False) -> str:
    v = "" if v is None else str(v).strip()
    if required and not v:
        raise DomainError("required", f"{field} is required", 422)
    if len(v) > n:
        raise DomainError("too_long", f"{field} is too long", 422)
    return v


def save_plan(s: Session, data: dict, plan_id: int | None = None) -> Plan:
    """Create or edit a plan. Changing limits applies to every dairy on the plan; nothing they already have is removed."""
    p = s.get(Plan, plan_id) if plan_id else Plan(features="[]")
    if not p:
        raise DomainError("plan_not_found", "Plan not found", 404)
    if "code" in data or not plan_id:
        code = _str(data.get("code"), "Code", 40, required=True).lower()
        if not all(ch.isalnum() or ch in "-_" for ch in code):
            raise DomainError("invalid_code", "Code may use letters, numbers, - and _ only", 422)
        if s.scalar(select(Plan.id).where(Plan.code == code, Plan.id != (plan_id or 0))):
            raise DomainError("plan_code_taken", "Another plan already uses this code", 409)
        p.code = code
    if "name_en" in data or not plan_id:
        p.name_en = _str(data.get("name_en"), "English name", 60, required=True)
    for k, n in (("name_mr", 60), ("description_en", 300), ("description_mr", 300), ("color", 9)):
        if k in data or not plan_id:
            setattr(p, k, _str(data.get(k), k, n))
    for k, field in (("price_monthly", "Monthly price"), ("price_yearly", "Yearly price")):
        if k in data or not plan_id:
            setattr(p, f"{k}_paise", _price(data.get(k, 0), field))
    if "trial_days" in data or not plan_id:
        p.trial_days = _int(data.get("trial_days", 0), "Trial days", 0, 90)
    if "grace_days" in data or not plan_id:
        p.grace_days = _int(data.get("grace_days", 7), "Grace days", 0, 30)
    for k, field in (("max_collectors", "Max collectors"), ("max_customers", "Max customers")):
        if k in data or not plan_id:
            setattr(p, k, _int(data.get(k), field, 0, 1_000_000, nullable=True))
    if "features" in data or not plan_id:
        feats = data.get("features") or []
        if not isinstance(feats, list) or any(f not in PLAN_FEATURES for f in feats):
            raise DomainError("invalid_features", f"Features must be from: {', '.join(PLAN_FEATURES)}", 422)
        p.features = json.dumps(sorted(set(feats)))
    for k in ("visible",):
        if k in data or not plan_id:
            setattr(p, k, bool(data.get(k, True)))
    if "sort" in data or not plan_id:
        p.sort = _int(data.get("sort", 0), "Order", 0, 1000)
    if data.get("is_default_trial"):
        s.execute(update(Plan).where(Plan.id != (plan_id or 0)).values(is_default_trial=False))
        p.is_default_trial = True
    if "archived" in data:
        if data["archived"] and p.is_default_trial:
            raise DomainError("plan_is_default", "Choose another default trial plan before archiving this one", 409)
        p.archived_at = (p.archived_at or utcnow()) if data["archived"] else None
    if not plan_id:
        s.add(p)
    s.flush()
    return p


# ---------- payments ----------
def list_price_paise(plan: Plan, months: int) -> int:
    if months % 12 == 0 and plan.price_yearly_paise:
        return plan.price_yearly_paise * (months // 12)
    return plan.price_monthly_paise * months


def record_payment(s: Session, dairy_id: int, data: dict, staff_id: int | None = None) -> Payment:
    """Records money received for a plan period. A paid payment extends the subscription at once; a pending one when marked
    paid. Amount defaults to the plan's list price and may be changed (discounts, part payments)."""
    ent = entitlements(s, dairy_id)
    plan = s.get(Plan, _int(data.get("plan_id"), "Plan", 1, 10**9))
    if not plan or plan.archived_at is not None:
        raise DomainError("plan_not_found", "Choose an available plan", 404)
    months = _int(data.get("months"), "Duration", 1, 36)
    amount = _price(data["amount"], "Amount") if data.get("amount") not in (None, "") else list_price_paise(plan, months)
    if amount <= 0:
        raise DomainError("invalid_amount", "Enter the amount received", 422)
    method = data.get("method")
    if method not in PAYMENT_METHODS:
        raise DomainError("invalid_method", f"Method must be one of: {', '.join(PAYMENT_METHODS)}", 422)
    status = data.get("status", "paid")
    if status not in ("paid", "pending"):
        raise DomainError("invalid_status", "A new payment is paid or pending", 422)
    source = data.get("source", "manual")
    if source not in PAYMENT_SOURCES:
        raise DomainError("invalid_source", "Unknown payment source", 422)
    if data.get("start_on"):
        try:
            start = date.fromisoformat(str(data["start_on"]))
        except ValueError:
            raise DomainError("invalid_date", "Start date must be YYYY-MM-DD", 422)
    else:  # a paid plan still running continues after its last day; otherwise the new period starts today
        t = today()
        start = ent.sub.ends_on + timedelta(days=1) if ent.sub.cycle != "trial" and ent.sub.ends_on >= t else t
    pay = Payment(receipt_no=_next_receipt_no(s), dairy_id=dairy_id, plan_id=plan.id, plan_name=plan.name_en, amount_paise=amount,
                  months=months, period_start=start, period_end=add_months(start, months) - timedelta(days=1), method=method,
                  status="pending", source=source, reference=_str(data.get("reference"), "Reference", 60),
                  note=_str(data.get("note"), "Note", 500), gateway_order_id=data.get("gateway_order_id") or None,
                  gateway_payload="", recorded_by=staff_id)
    s.add(pay)
    s.flush()
    _event(s, dairy_id, "payment_recorded", staff_id, pay.id, receipt_no=pay.receipt_no, amount=amount / 100, status=status)
    if status == "paid":
        mark_paid(s, pay.id, staff_id)
    return pay


def mark_paid(s: Session, payment_id: int, staff_id: int | None = None) -> Payment:
    """Marks a payment paid and extends the dairy's subscription to the end of its period. Safe to call twice."""
    pay = s.get(Payment, payment_id)
    if not pay:
        raise DomainError("payment_not_found", "Payment not found", 404)
    if pay.status == "paid":
        return pay
    if pay.status == "refunded":
        raise DomainError("payment_refunded", "A refunded payment cannot be marked paid", 409)
    pay.status, pay.paid_at = "paid", utcnow()
    sub = entitlements(s, pay.dairy_id).sub
    old = {"plan_id": sub.plan_id, "ends_on": sub.ends_on.isoformat()}
    sub.plan_id, sub.next_plan_id = pay.plan_id, None
    sub.cycle = "yearly" if pay.months % 12 == 0 else "monthly"
    if pay.period_end > sub.ends_on:
        sub.starts_on, sub.ends_on = pay.period_start, pay.period_end
    _event(s, pay.dairy_id, "payment_applied", staff_id, pay.id, before=old,
           after={"plan_id": sub.plan_id, "ends_on": sub.ends_on.isoformat()})
    s.flush()
    return pay


def set_payment_status(s: Session, payment_id: int, status: str, staff_id: int | None = None, note: str = "") -> Payment:
    """paid: extends the plan (see mark_paid). failed: a pending payment that did not arrive. refunded: money given back;
    the plan is not shortened automatically, so staff decide the new end date (Extend / Change plan)."""
    pay = s.get(Payment, payment_id)
    if not pay:
        raise DomainError("payment_not_found", "Payment not found", 404)
    if status == "paid":
        return mark_paid(s, payment_id, staff_id)
    allowed = {"failed": ("pending",), "refunded": ("paid",)}
    if status not in allowed:
        raise DomainError("invalid_status", "Status must be paid, failed or refunded", 422)
    if pay.status == status:
        return pay
    if pay.status not in allowed[status]:
        raise DomainError("invalid_transition", f"A {pay.status} payment cannot be marked {status}", 409)
    pay.status = status
    if note:
        pay.note = _str(f"{pay.note}\n{note}".strip(), "Note", 500)
    _event(s, pay.dairy_id, f"payment_{status}", staff_id, pay.id, receipt_no=pay.receipt_no, note=note)
    s.flush()
    return pay


def list_payments(s: Session, *, status: str = "", method: str = "", dairy_id: int | None = None, plan_id: int | None = None,
                  q: str = "", start: date | None = None, end: date | None = None, limit: int = 50, offset: int = 0) -> dict:
    from .schema import Dairy, StaffUser
    cond = []
    if status:
        cond.append(Payment.status == status)
    if method:
        cond.append(Payment.method == method)
    if dairy_id:
        cond.append(Payment.dairy_id == dairy_id)
    if plan_id:
        cond.append(Payment.plan_id == plan_id)
    if start:
        cond.append(Payment.created_at >= _ist_midnight_utc(start))
    if end:
        cond.append(Payment.created_at < _ist_midnight_utc(end + timedelta(days=1)))
    t = q.strip().lower()
    if t:
        like = f"%{t}%"
        cond.append(func.lower(Payment.receipt_no).like(like) | func.lower(Payment.reference).like(like) | func.lower(Dairy.name).like(like))
    base = select(Payment, Dairy.name, StaffUser.name).join(Dairy, Dairy.id == Payment.dairy_id) \
        .outerjoin(StaffUser, StaffUser.id == Payment.recorded_by).where(*cond)
    total = s.scalar(select(func.count()).select_from(base.subquery()))
    rows = s.execute(base.order_by(Payment.created_at.desc(), Payment.id.desc()).limit(limit).offset(offset)).all()
    items = [{**payment_dict(p), "dairy_name": dn, "recorded_by_name": sn or ("Auto" if p.source != "manual" else "")}
             for p, dn, sn in rows]
    return {"items": items, "total": total, "limit": limit, "offset": offset}


# ---------- the owner's side (app) ----------
APP_PAYMENT_NOTE = "Sent from the app: check the UPI reference before marking paid."
OWNER_MONTHS = (1, 12)


def _buyable(p: Plan) -> bool:
    return p.visible and p.archived_at is None and not p.is_default_trial and (p.price_monthly_paise > 0 or p.price_yearly_paise > 0)


def owner_plan_dict(p: Plan) -> dict:
    """A plan as the app's plan picker shows it: limits, features, descriptions and list prices (rupees)."""
    return {**plan_dict(p, full=False), "description_en": p.description_en, "description_mr": p.description_mr, "color": p.color,
            "price_monthly": p.price_monthly_paise / 100, "price_yearly": p.price_yearly_paise / 100}


def owner_plans(s: Session) -> list[dict]:
    """Plans a dairy owner can buy: visible, not archived, not the free trial, with a price."""
    rows = s.scalars(select(Plan).order_by(Plan.sort, Plan.id)).all()
    return [owner_plan_dict(p) for p in rows if _buyable(p)]


def owner_payment_dict(p: Payment) -> dict:
    """A payment as the dairy owner sees it (no staff notes or gateway data)."""
    return {"id": p.id, "receipt_no": p.receipt_no, "plan_id": p.plan_id, "plan_name": p.plan_name, "amount": p.amount_paise / 100,
            "months": p.months, "period_start": p.period_start.isoformat(), "period_end": p.period_end.isoformat(),
            "method": p.method, "status": p.status, "reference": p.reference,
            "paid_at": p.paid_at.isoformat() + "Z" if p.paid_at else None, "created_at": p.created_at.isoformat() + "Z"}


def owner_payments(s: Session, dairy_id: int, limit: int = 100) -> list[dict]:
    rows = s.scalars(select(Payment).where(Payment.dairy_id == dairy_id)
                     .order_by(Payment.created_at.desc(), Payment.id.desc()).limit(limit)).all()
    return [owner_payment_dict(p) for p in rows]


def request_payment(s: Session, dairy_id: int, data: dict) -> Payment:
    """The owner paid the company by UPI and sends the UPI reference (UTR) from the app. It is recorded as a pending
    payment at the plan's list price; staff check the bank statement and mark it paid (that extends the plan) or failed.
    One pending payment per dairy at a time, and a reference can be sent only once."""
    plan = s.get(Plan, _int(data.get("plan_id"), "Plan", 1, 10**9))
    if not plan or not _buyable(plan):
        raise DomainError("plan_not_found", "Choose an available plan", 404)
    months = _int(data.get("months"), "Duration", 1, 36)
    if months not in OWNER_MONTHS:
        raise DomainError("invalid_months", "Choose 1 month or 1 year", 422)
    price = plan.price_yearly_paise if months == 12 else plan.price_monthly_paise
    if price <= 0:
        raise DomainError("plan_not_found", "This plan cannot be bought for that period", 404)
    ref = "".join(str(data.get("reference") or "").split()).upper()
    if not (6 <= len(ref) <= 30) or not ref.isalnum():
        raise DomainError("invalid_reference", "Enter the UPI reference number (UTR) from your payment app", 422)
    if s.scalar(select(Payment.id).where(Payment.dairy_id == dairy_id, Payment.status == "pending").limit(1)):
        raise DomainError("payment_pending", "A payment is already waiting to be checked. MyDairy will confirm it soon.", 409)
    if s.scalar(select(Payment.id).where(func.upper(Payment.reference) == ref, Payment.status.in_(("pending", "paid"))).limit(1)):
        raise DomainError("reference_used", "This UPI reference was already sent", 409)
    pay = record_payment(s, dairy_id, {"plan_id": plan.id, "months": months, "amount": price / 100, "method": "upi",
                                       "status": "pending", "reference": ref, "note": APP_PAYMENT_NOTE})
    return pay


# ---------- staff actions on a dairy's subscription ----------
def _reason(v, field: str = "Reason") -> str:
    return _str(v, field, 300, required=True)


def change_plan(s: Session, dairy_id: int, data: dict, staff_id: int | None = None) -> Subscription:
    """'now': the dairy moves to the plan today and keeps its end date (no payment). 'renewal': the plan is noted as
    the next plan; it applies when the next payment is recorded (the payment form suggests it)."""
    ent = entitlements(s, dairy_id)
    plan = s.get(Plan, _int(data.get("plan_id"), "Plan", 1, 10**9))
    if not plan or plan.archived_at is not None:
        raise DomainError("plan_not_found", "Choose an available plan", 404)
    note = _reason(data.get("note"), "Note")
    when = data.get("when", "now")
    if when not in ("now", "renewal"):
        raise DomainError("invalid_when", "Choose from today or at next renewal", 422)
    old = ent.plan
    if when == "now":
        if plan.id == old.id:
            raise DomainError("same_plan", "The dairy is already on this plan", 409)
        ent.sub.plan_id, ent.sub.next_plan_id = plan.id, None
    else:
        ent.sub.next_plan_id = plan.id
    _event(s, dairy_id, "plan_changed" if when == "now" else "plan_change_planned", staff_id, before=old.name_en,
           after=plan.name_en, when=when, note=note)
    s.flush()
    return ent.sub


def extend(s: Session, dairy_id: int, data: dict, staff_id: int | None = None) -> Subscription:
    """A free extension (no payment): +days, +months, or until a date. A plan that already ended is extended from today."""
    ent = entitlements(s, dairy_id)
    reason = _reason(data.get("reason"))
    base = max(ent.sub.ends_on, today() - timedelta(days=1))
    if data.get("until"):
        try:
            new_end = date.fromisoformat(str(data["until"]))
        except ValueError:
            raise DomainError("invalid_date", "End date must be YYYY-MM-DD", 422)
    elif data.get("months"):
        new_end = add_months(base, _int(data["months"], "Months", 1, 24))
    else:
        new_end = base + timedelta(days=_int(data.get("days"), "Days", 1, 366))
    if new_end <= ent.sub.ends_on:
        raise DomainError("invalid_date", "The new end date must be after the current one", 422)
    if new_end > today() + timedelta(days=3 * 366):
        raise DomainError("invalid_date", "Extend by at most 3 years", 422)
    old = ent.sub.ends_on
    ent.sub.ends_on = new_end
    _event(s, dairy_id, "extended", staff_id, before=old.isoformat(), after=new_end.isoformat(), days=(new_end - old).days,
           reason=reason)
    s.flush()
    return ent.sub


def suspend(s: Session, dairy_id: int, data: dict, staff_id: int | None = None) -> Subscription:
    ent = entitlements(s, dairy_id)
    if ent.sub.suspended_at is not None:
        raise DomainError("already_suspended", "This dairy is already suspended", 409)
    ent.sub.suspended_at, ent.sub.suspend_reason = utcnow(), _reason(data.get("reason"))
    _event(s, dairy_id, "suspended", staff_id, reason=ent.sub.suspend_reason)
    s.flush()
    return ent.sub


def resume(s: Session, dairy_id: int, data: dict, staff_id: int | None = None) -> Subscription:
    ent = entitlements(s, dairy_id)
    if ent.sub.suspended_at is None:
        raise DomainError("not_suspended", "This dairy is not suspended", 409)
    since = ent.sub.suspended_at
    ent.sub.suspended_at, ent.sub.suspend_reason = None, ""
    _event(s, dairy_id, "resumed", staff_id, suspended_since=since.isoformat(), note=_str(data.get("note"), "Note", 300))
    s.flush()
    return ent.sub


def events(s: Session, dairy_id: int, limit: int = 100) -> list[dict]:
    from .schema import StaffUser
    rows = s.execute(select(SubscriptionEvent, StaffUser.name).outerjoin(StaffUser, StaffUser.id == SubscriptionEvent.staff_id)
                     .where(SubscriptionEvent.dairy_id == dairy_id)
                     .order_by(SubscriptionEvent.created_at.desc(), SubscriptionEvent.id.desc()).limit(limit)).all()
    return [{"id": e.id, "kind": e.kind, "details": json.loads(e.details or "{}"), "staff_name": name or "",
             "payment_id": e.payment_id, "at": e.created_at.isoformat() + "Z"} for e, name in rows]
