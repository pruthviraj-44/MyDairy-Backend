"""Read models for the admin panel: dairies directory, overview figures, dairy detail, and audiences for ads and
notifications.

Status depends on dates and each plan's grace days, so it is worked out in Python over all dairies at once (a few
thousand rows at most); filters and tab counts are applied to that list.
"""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import billing
from .errors import DomainError
from .schema import (
    ROLE_ADMIN, ROLE_COLLECTOR, Collection, Customer, Dairy, Payment, Plan, Subscription, User, utcnow,
)

STATUSES = ("active", "trial", "grace", "expired", "suspended")


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() + "Z" if d else None


def _month_start(d: date) -> date:
    return d.replace(day=1)


def dairy_rows(s: Session, dairy_ids: list[int] | None = None) -> list[dict]:
    """One row per dairy with owner, plan, status, seats and usage."""
    cond = [Dairy.id.in_(dairy_ids)] if dairy_ids is not None else []
    rows = s.execute(select(Dairy, Subscription, Plan).outerjoin(Subscription, Subscription.dairy_id == Dairy.id)
                     .outerjoin(Plan, Plan.id == Subscription.plan_id).where(*cond).order_by(Dairy.name)).all()
    ids = [d.id for d, _, _ in rows]
    if not ids:
        return []
    owners = {u.dairy_id: u for u in s.scalars(select(User).where(User.role == ROLE_ADMIN, User.dairy_id.in_(ids)))}
    collectors = dict(s.execute(select(User.dairy_id, func.count()).where(User.role == ROLE_COLLECTOR, User.active.is_(True),
                                                                          User.dairy_id.in_(ids)).group_by(User.dairy_id)).all())
    customers = dict(s.execute(select(Customer.dairy_id, func.count()).where(Customer.active.is_(True), Customer.dairy_id.in_(ids))
                               .group_by(Customer.dairy_id)).all())
    seen = dict(s.execute(select(User.dairy_id, func.max(User.last_seen_at)).where(User.dairy_id.in_(ids)).group_by(User.dairy_id)).all())
    plans = {p.id: p for p in s.scalars(select(Plan))}
    t = billing.today()
    out = []
    for d, sub, plan in rows:
        if sub is None:  # cannot happen after migration 0007; repaired on first look
            ent = billing.entitlements(s, d.id)
            sub, plan = ent.sub, ent.plan
        status = billing._status(sub, plan, t)
        ent = billing.Entitlements(sub=sub, plan=plan, status=status, features=billing._features(plan))
        owner = owners.get(d.id)
        nxt = plans.get(sub.next_plan_id) if sub.next_plan_id else None
        out.append({
            "id": d.id, "name": d.name, "village": d.village_name, "taluka": d.taluka_name, "district": d.district_name,
            "district_code": d.district_code, "taluka_code": d.taluka_code,
            "owner": {"id": owner.id, "name": owner.name, "phone": owner.phone} if owner else None,
            "plan": {"id": plan.id, "code": plan.code, "name_en": plan.name_en, "name_mr": plan.name_mr},
            "next_plan": {"id": nxt.id, "name_en": nxt.name_en} if nxt else None,
            "cycle": sub.cycle, "status": status, "expiring": ent.expiring, "days_left": ent.days_left,
            "ends_on": sub.ends_on.isoformat(), "grace_ends_on": ent.grace_ends_on.isoformat(),
            "suspended_at": _iso(sub.suspended_at), "suspend_reason": sub.suspend_reason,
            "collectors": {"used": collectors.get(d.id, 0), "limit": plan.max_collectors},
            "customers": {"active": customers.get(d.id, 0), "limit": plan.max_customers},
            "last_seen_at": _iso(seen.get(d.id)), "created_at": _iso(d.created_at),
        })
    return out


def _matches(r: dict, q: str) -> bool:
    t = q.strip().lower()
    if not t:
        return True
    digits = "".join(ch for ch in t if ch.isdigit())
    owner = r["owner"] or {}
    hay = " ".join([r["name"], r["village"], r["taluka"], r["district"], owner.get("name", "")]).lower()
    return t in hay or (len(digits) >= 4 and digits in (owner.get("phone") or ""))


def list_dairies(s: Session, *, q: str = "", status: str = "", plan_id: int | None = None, district_code: str = "",
                 taluka_code: str = "", joined_days: int | None = None, expiring: bool = False, sort: str = "name",
                 limit: int = 50, offset: int = 0) -> dict:
    rows = dairy_rows(s)
    since = utcnow() - timedelta(days=joined_days) if joined_days else None
    base = [r for r in rows if _matches(r, q) and (not plan_id or r["plan"]["id"] == plan_id)
            and (not district_code or r["district_code"] == district_code) and (not taluka_code or r["taluka_code"] == taluka_code)
            and (not since or (r["created_at"] or "") >= since.isoformat())]
    counts = {"all": len(base), **{st: sum(1 for r in base if r["status"] == st) for st in STATUSES},
              "expiring": sum(1 for r in base if r["expiring"])}
    items = [r for r in base if (not status or r["status"] == status) and (not expiring or r["expiring"])]
    keys = {"name": lambda r: r["name"].lower(), "ends_on": lambda r: r["ends_on"], "joined": lambda r: r["created_at"] or ""}
    items.sort(key=keys.get(sort, keys["name"]), reverse=sort == "joined")
    districts = sorted({(r["district_code"], r["district"]) for r in rows}, key=lambda x: x[1])
    talukas = sorted({(r["district_code"], r["taluka_code"], r["taluka"]) for r in rows}, key=lambda x: x[2])
    return {"items": items[offset:offset + limit], "total": len(items), "counts": counts, "limit": limit, "offset": offset,
            "filters": {"districts": [{"code": c, "name": n} for c, n in districts],
                        "talukas": [{"district_code": dc, "code": c, "name": n} for dc, c, n in talukas]}}


def dairies_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Dairy", "Village", "Taluka", "District", "Owner", "Phone", "Plan", "Status", "Ends on", "Collectors", "Customers",
                "Last seen", "Joined"])
    for r in rows:
        o = r["owner"] or {}
        w.writerow([r["name"], r["village"], r["taluka"], r["district"], o.get("name", ""), o.get("phone", ""), r["plan"]["name_en"],
                    r["status"], r["ends_on"], r["collectors"]["used"], r["customers"]["active"], r["last_seen_at"] or "",
                    (r["created_at"] or "")[:10]])
    return buf.getvalue()


def overview(s: Session) -> dict:
    rows = dairy_rows(s)
    t = billing.today()
    by_status = {st: sum(1 for r in rows if r["status"] == st) for st in STATUSES}
    by_plan: dict[str, int] = defaultdict(int)
    for r in rows:
        by_plan[r["plan"]["name_en"]] += 1
    expiring = sorted((r for r in rows if r["expiring"]), key=lambda r: r["ends_on"])

    # revenue: paid payments by India month, last 12 months
    first = billing.add_months(_month_start(t), -11)
    paid = s.execute(select(Payment.paid_at, Payment.amount_paise).where(Payment.status == "paid",
                                                                          Payment.paid_at >= billing._ist_midnight_utc(first))).all()
    months = [billing.add_months(first, i) for i in range(12)]
    totals = {m: 0 for m in months}
    for at, amt in paid:
        m = _month_start((at + billing.IST).date())
        if m in totals:
            totals[m] += amt
    this, prev = totals[months[-1]], totals[months[-2]]
    pending = s.execute(select(func.count(), func.coalesce(func.sum(Payment.amount_paise), 0)).where(Payment.status == "pending")).one()
    failed = s.scalar(select(func.count()).select_from(Payment).where(Payment.status == "failed",
                                                                       Payment.created_at >= billing._ist_midnight_utc(first)))
    signups = sorted(rows, key=lambda r: r["created_at"] or "", reverse=True)[:5]
    return {
        "total": len(rows), "by_status": by_status, "expiring_count": len(expiring), "by_plan": dict(by_plan),
        "expiring": expiring[:10], "new_signups": signups,
        "revenue": {"months": [{"month": m.isoformat()[:7], "amount": totals[m] / 100} for m in months],
                    "this_month": this / 100, "previous_month": prev / 100,
                    "change_pct": round((this - prev) * 100 / prev, 1) if prev else None},
        "pending": {"count": pending[0], "amount": pending[1] / 100}, "failed_12m": failed,
        "recent_payments": billing.list_payments(s, limit=5)["items"],
    }


def dairy_detail(s: Session, dairy_id: int) -> dict:
    rows = dairy_rows(s, [dairy_id])
    if not rows:
        raise DomainError("dairy_not_found", "Dairy not found", 404)
    t = billing.today()
    month = _month_start(t)
    live = [Collection.dairy_id == dairy_id, Collection.voided_at.is_(None)]
    litres_month = s.scalar(select(func.coalesce(func.sum(Collection.qty), 0)).where(*live, Collection.date >= month))
    new_customers = s.scalar(select(func.count()).select_from(Customer).where(
        Customer.dairy_id == dairy_id, Customer.created_at >= billing._ist_midnight_utc(month)))
    start = t - timedelta(days=29)
    daily: dict[str, dict[str, float]] = {(start + timedelta(days=i)).isoformat(): {"cow": 0.0, "buffalo": 0.0} for i in range(30)}
    for day, milk, qty in s.execute(select(Collection.date, Collection.milk_type, func.sum(Collection.qty))
                                    .where(*live, Collection.date >= start, Collection.date <= t)
                                    .group_by(Collection.date, Collection.milk_type)).all():
        key = day.isoformat() if isinstance(day, date) else str(day)
        if key in daily and milk in ("cow", "buffalo"):
            daily[key][milk] = round(float(qty or 0), 2)
    days_so_far = (t - month).days + 1
    return {
        **rows[0],
        "kpis": {"customers_new_this_month": new_customers, "litres_this_month": round(float(litres_month), 2),
                 "litres_per_day": round(float(litres_month) / days_so_far, 1)},
        "litres_by_day": [{"date": k, **v} for k, v in daily.items()],
        "subscription": billing.subscription_dict(s, dairy_id, full=True),
        "history": billing.events(s, dairy_id),
    }


# ---------- audiences ----------
AUDIENCES = ("all", "district", "plan", "dairies", "expiring", "status")
AD_AUDIENCES = ("all", "district", "plan", "dairies")


def resolve_audience(s: Session, audience: str, values: list) -> tuple[list[int] | None, str]:
    """Dairies a notification goes to: None means every dairy (also those that join later)."""
    if audience not in AUDIENCES:
        raise DomainError("invalid_audience", f"Audience must be one of: {', '.join(AUDIENCES)}", 422)
    if audience == "all":
        return None, f"All dairies ({s.scalar(select(func.count()).select_from(Dairy))})"
    values = values if isinstance(values, list) else []
    rows = dairy_rows(s)
    if audience == "district":
        keep = {str(v) for v in values}
        picked = [r for r in rows if r["district_code"] in keep]
        label = "District: " + ", ".join(sorted({r["district"] for r in picked})) if picked else "District"
    elif audience == "plan":
        keep = {int(v) for v in values if str(v).isdigit()}
        picked = [r for r in rows if r["plan"]["id"] in keep]
        names = sorted({p.name_en for p in s.scalars(select(Plan).where(Plan.id.in_(keep)))})
        label = "Plan: " + ", ".join(names)
    elif audience == "dairies":
        keep = {int(v) for v in values if str(v).isdigit()}
        picked = [r for r in rows if r["id"] in keep]
        label = picked[0]["name"] if len(picked) == 1 else "Selected dairies"
    elif audience == "expiring":
        picked = [r for r in rows if r["expiring"]]
        label = "Expiring in 7 days"
    else:
        keep = {str(v) for v in values} & set(STATUSES)
        picked = [r for r in rows if r["status"] in keep]
        label = "Status: " + ", ".join(sorted(keep))
    if not picked:
        raise DomainError("empty_audience", "No dairies match this audience", 422)
    return [r["id"] for r in picked], f"{label} ({len(picked)})"


def ad_audience_ok(audience: str, values: list, *, dairy_id: int | None, district_code: str, plan_id: int | None) -> bool:
    """Ads follow their audience as dairies change plan or district (checked each time the app refreshes)."""
    if audience == "all":
        return True
    if dairy_id is None:
        return False
    vals = {str(v) for v in values}
    return {"district": district_code in vals, "plan": str(plan_id) in vals, "dairies": str(dairy_id) in vals}.get(audience, False)
