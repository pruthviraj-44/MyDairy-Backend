"""Admin panel API (/api/v1/admin/...): company office staff only, signed in with a staff session token.

Every change is written to the activity log in the same transaction as the change itself.
"""
from __future__ import annotations

import csv
import io
from datetime import date, timedelta
from typing import Any, Callable

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import admin_data, billing, content
from .errors import DomainError
from .schema import AuditLog, Dairy, Payment, Plan, StaffSession, StaffUser, User, ROLE_ADMIN
from .service import DairyService
from .staff import (
    S_CONTENT, S_DAIRY_USERS, S_PAYMENTS, S_PLANS, S_SETTINGS, S_STAFF, S_SUBSCRIPTIONS, S_VIEW, StaffService, audit,
    audit_dict, need, staff_dict,
)

SETTINGS_FIELDS = {"company_name": 160, "support_phone": 20, "support_email": 160, "address": 300, "upi_id": 80, "gstin": 15,
                   "receipt_prefix": 20}


class LoginIn(BaseModel):
    email: str = Field(max_length=160)
    password: str = Field(max_length=200)


class PasswordIn(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(max_length=200)


class ImageIn(BaseModel):
    data: str = Field(max_length=600_000)  # base64 (data: URL allowed), at most 400 KB decoded


def _ip(request: Request) -> str:
    return request.client.host if request.client else ""


def _csv(name: str, header: list[str], rows: list[list]) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",  # BOM: Excel opens Marathi text correctly
                    headers={"Content-Disposition": f'attachment; filename="{name}-{billing.today().isoformat()}.csv"'})


def admin_router(db: Callable, staff: StaffService, dairy: DairyService, base_url: Callable[[Request], str],
                 wake_push: Callable[[], None] = lambda: None) -> APIRouter:
    r = APIRouter(prefix="/admin")

    def session(authorization: str = Header(default=""), s: Session = Depends(db)) -> tuple[StaffUser, StaffSession]:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise DomainError("unauthorized", "Please sign in again", 401)
        return staff.session_staff(s, token)

    def me(ctx=Depends(session)) -> StaffUser:
        """Signed-in staff who have chosen their own password (a temporary one only allows changing it)."""
        u, _ = ctx
        if u.must_change_password:
            raise DomainError("password_change_required", "Choose a new password first", 403)
        return u

    def _dairy(s: Session, dairy_id: int) -> Dairy:
        d = s.get(Dairy, dairy_id)
        if not d:
            raise DomainError("dairy_not_found", "Dairy not found", 404)
        return d

    def _ids(body: dict) -> list[int]:
        ids = body.get("dairy_ids")
        if not isinstance(ids, list) or not ids or len(ids) > 1000:
            raise DomainError("required", "Choose 1 to 1000 dairies", 422)
        try:
            return sorted({int(i) for i in ids})
        except (TypeError, ValueError):
            raise DomainError("invalid_id", "Dairy ids must be numbers", 422)

    # ---------- sign-in ----------
    @r.post("/auth/login")
    def login(body: LoginIn, request: Request, s: Session = Depends(db)):
        return staff.login(s, body.email, body.password, _ip(request), request.headers.get("user-agent", ""))

    @r.post("/auth/logout")
    def logout(ctx=Depends(session), s: Session = Depends(db)):
        staff.logout(s, ctx[1])
        return {"ok": True}

    @r.get("/auth/me")
    def whoami(ctx=Depends(session)):
        return staff_dict(ctx[0])

    @r.post("/auth/password")
    def change_password(body: PasswordIn, request: Request, ctx=Depends(session), s: Session = Depends(db)):
        return staff.change_password(s, ctx[0], ctx[1], body.current, body.new, _ip(request))

    # ---------- overview ----------
    @r.get("/overview")
    def overview(u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        out = admin_data.overview(s)
        s.commit()
        return out

    # ---------- dairies ----------
    @r.get("/dairies")
    def list_dairies(q: str = Query("", max_length=60), status: str = Query("", max_length=10), plan_id: int | None = None,
                     district_code: str = Query("", max_length=10), taluka_code: str = Query("", max_length=10),
                     joined_days: int | None = Query(None, ge=1, le=3650), expiring: bool = False,
                     sort: str = Query("name", max_length=10), limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                     u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        return admin_data.list_dairies(s, q=q, status=status, plan_id=plan_id, district_code=district_code, taluka_code=taluka_code,
                                       joined_days=joined_days, expiring=expiring, sort=sort, limit=limit, offset=offset)

    @r.get("/dairies/export.csv")
    def export_dairies(request: Request, q: str = Query("", max_length=60), status: str = Query("", max_length=10),
                       plan_id: int | None = None, district_code: str = Query("", max_length=10),
                       taluka_code: str = Query("", max_length=10), expiring: bool = False, ids: str = Query("", max_length=8000),
                       u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        rows = admin_data.list_dairies(s, q=q, status=status, plan_id=plan_id, district_code=district_code, taluka_code=taluka_code,
                                       expiring=expiring, limit=100_000)["items"]
        if ids:
            keep = {int(i) for i in ids.split(",") if i.strip().isdigit()}
            rows = [x for x in rows if x["id"] in keep]
        audit(s, u, "dairies.exported", summary=f"Exported dairies CSV ({len(rows)} rows)", ip=_ip(request))
        s.commit()
        text = admin_data.dairies_csv(rows)
        return Response("﻿" + text, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="dairies-{billing.today().isoformat()}.csv"'})

    @r.get("/dairies/{dairy_id}")
    def dairy_detail(dairy_id: int, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        out = admin_data.dairy_detail(s, dairy_id)
        s.commit()
        return out

    # registered before /dairies/{dairy_id}/... so 'bulk' is not read as a dairy id
    @r.post("/dairies/bulk/extend")
    def bulk_extend(body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_SUBSCRIPTIONS)
        ids = _ids(body)
        for dairy_id in ids:
            _dairy(s, dairy_id)
            billing.extend(s, dairy_id, body, u.id)
            audit(s, u, "subscription.extended", dairy_id, ("dairy", dairy_id), f"Bulk extension: {body.get('reason', '')}",
                  {k: body.get(k) for k in ("days", "months", "until", "reason")}, _ip(request))
        s.commit()
        return {"ok": True, "count": len(ids)}

    def _sub_action(action: str, fn, summary: Callable[[dict, Dairy], str]):
        def handler(dairy_id: int, body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
            need(u, S_SUBSCRIPTIONS)
            d = _dairy(s, dairy_id)
            before = s.get(billing.Subscription, d.id)
            old_end = before.ends_on if before else None
            fn(s, d.id, body, u.id)
            sub = s.get(billing.Subscription, d.id)
            audit(s, u, action, d.id, ("dairy", d.id), summary({**body, "_old_end": old_end, "_new_end": sub.ends_on}, d),
                  {k: v for k, v in body.items() if k in ("plan_id", "when", "days", "months", "until", "note", "reason")}, _ip(request))
            s.commit()
            return admin_data.dairy_detail(s, d.id)
        return handler

    def _plan_name(s: Session, plan_id) -> str:
        p = s.get(Plan, int(plan_id)) if str(plan_id).isdigit() else None
        return p.name_en if p else "?"

    @r.post("/dairies/{dairy_id}/change-plan")
    def change_plan(dairy_id: int, body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_SUBSCRIPTIONS)
        d = _dairy(s, dairy_id)
        old = billing.entitlements(s, d.id).plan.name_en
        billing.change_plan(s, d.id, body, u.id)
        new = _plan_name(s, body.get("plan_id"))
        when = "from today" if body.get("when", "now") == "now" else "at next renewal"
        audit(s, u, "plan.changed", d.id, ("dairy", d.id), f"Changed plan {old} → {new} ({when})",
              {"note": body.get("note"), "when": body.get("when", "now")}, _ip(request))
        s.commit()
        return admin_data.dairy_detail(s, d.id)

    r.post("/dairies/{dairy_id}/extend")(_sub_action(
        "subscription.extended", billing.extend,
        lambda b, d: f"Extended plan to {b['_new_end'].strftime('%d %b %Y')} (was {b['_old_end'].strftime('%d %b %Y')}): {b.get('reason', '')}"))
    r.post("/dairies/{dairy_id}/suspend")(_sub_action(
        "dairy.suspended", billing.suspend, lambda b, d: f"Suspended dairy: {b.get('reason', '')}"))
    r.post("/dairies/{dairy_id}/resume")(_sub_action(
        "dairy.resumed", billing.resume, lambda b, d: "Resumed dairy"))

    @r.post("/dairies/remind")
    def remind(body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        """In-app renewal reminder to one or more dairies."""
        need(u, S_SUBSCRIPTIONS)
        ids = _ids(body)
        for dairy_id in ids:
            _dairy(s, dairy_id)
        n = content.renewal_reminder(s, ids, u.id)
        audit(s, u, "reminder.sent", ids[0] if len(ids) == 1 else None, ("notification", n.id),
              f"Sent renewal reminder ({len(ids)} {'dairy' if len(ids) == 1 else 'dairies'})", {"dairy_ids": ids}, _ip(request))
        s.commit()
        content.release_due(s)
        wake_push()
        return {"ok": True, "count": len(ids)}

    # ---------- staff accounts ----------
    @r.get("/staff")
    def list_staff(u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        out = staff.list_staff(s)
        if not any(p == S_STAFF for p in staff_dict(u)["permissions"]):  # names only for those who cannot manage staff
            out["items"] = [{"id": x["id"], "name": x["name"], "role": x["role"], "active": x["active"]} for x in out["items"]]
        return out

    @r.post("/staff")
    def create_staff(body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_STAFF)
        new = staff.create_staff(s, u, body, _ip(request))
        s.commit()
        return staff_dict(new)

    @r.patch("/staff/{staff_id}")
    def update_staff(staff_id: int, body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_STAFF)
        out = staff.update_staff(s, u, staff_id, body, _ip(request))
        s.commit()
        return staff_dict(out)

    # ---------- plans ----------
    @r.get("/plans")
    def list_plans(include_archived: bool = False, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        cond = [] if include_archived else [Plan.archived_at.is_(None)]
        counts = dict(s.execute(select(billing.Subscription.plan_id, func.count()).group_by(billing.Subscription.plan_id)).all())
        return {"items": [{**billing.plan_dict(p), "dairies": counts.get(p.id, 0)}
                          for p in s.scalars(select(Plan).where(*cond).order_by(Plan.sort, Plan.id)).all()]}

    @r.post("/plans")
    def create_plan(body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_PLANS)
        p = billing.save_plan(s, body)
        audit(s, u, "plan.created", target=("plan", p.id), summary=f"Created plan {p.name_en}", details=body, ip=_ip(request))
        s.commit()
        return billing.plan_dict(p)

    @r.patch("/plans/{plan_id}")
    def update_plan(plan_id: int, body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_PLANS)
        p = billing.save_plan(s, body, plan_id)
        audit(s, u, "plan.updated", target=("plan", p.id), summary=f"Edited plan {p.name_en}", details=body, ip=_ip(request))
        s.commit()
        return billing.plan_dict(p)

    # ---------- payments ----------
    def _payment_filters(status, method, dairy_id, plan_id, q, start, end):
        return dict(status=status, method=method, dairy_id=dairy_id, plan_id=plan_id, q=q, start=start, end=end)

    @r.get("/payments")
    def list_payments(status: str = Query("", max_length=10), method: str = Query("", max_length=10), dairy_id: int | None = None,
                      plan_id: int | None = None, q: str = Query("", max_length=60), start: date | None = None, end: date | None = None,
                      limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                      u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        out = billing.list_payments(s, **_payment_filters(status, method, dairy_id, plan_id, q, start, end), limit=limit, offset=offset)
        t = billing.today()
        month = billing._ist_midnight_utc(t.replace(day=1))
        out["summary"] = {
            "collected_this_month": (s.scalar(select(func.coalesce(func.sum(Payment.amount_paise), 0))
                                              .where(Payment.status == "paid", Payment.paid_at >= month)) or 0) / 100,
            "pending": {"count": s.scalar(select(func.count()).select_from(Payment).where(Payment.status == "pending")),
                        "amount": (s.scalar(select(func.coalesce(func.sum(Payment.amount_paise), 0))
                                            .where(Payment.status == "pending")) or 0) / 100},
            "failed_this_month": s.scalar(select(func.count()).select_from(Payment).where(Payment.status == "failed",
                                                                                           Payment.created_at >= month)),
            "renewals_due_7d": sum(1 for x in admin_data.dairy_rows(s) if x["expiring"]),
        }
        return out

    @r.get("/payments/export.csv")
    def export_payments(request: Request, status: str = Query("", max_length=10), method: str = Query("", max_length=10),
                        dairy_id: int | None = None, plan_id: int | None = None, q: str = Query("", max_length=60),
                        start: date | None = None, end: date | None = None, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        items = billing.list_payments(s, **_payment_filters(status, method, dairy_id, plan_id, q, start, end), limit=100_000)["items"]
        audit(s, u, "payments.exported", summary=f"Exported payments CSV ({len(items)} rows)", ip=_ip(request))
        s.commit()
        return _csv("payments", ["Date", "Receipt no.", "Dairy", "Plan", "Months", "Period start", "Period end", "Amount", "Method",
                                 "Status", "Reference", "Recorded by"],
                    [[p["created_at"][:10], p["receipt_no"], p["dairy_name"], p["plan_name"], p["months"], p["period_start"],
                      p["period_end"], p["amount"], p["method"], p["status"], p["reference"], p["recorded_by_name"]] for p in items])

    @r.get("/payments/{payment_id}")
    def payment_receipt(payment_id: int, u: StaffUser = Depends(me), s: Session = Depends(db)):
        """A payment with everything its printed receipt shows."""
        need(u, S_VIEW)
        p = s.get(Payment, payment_id)
        if not p:
            raise DomainError("payment_not_found", "Payment not found", 404)
        d = s.get(Dairy, p.dairy_id)
        owner = s.scalar(select(User).where(User.dairy_id == d.id, User.role == ROLE_ADMIN))
        by = s.get(StaffUser, p.recorded_by) if p.recorded_by else None
        cs = billing.company_settings(s)
        return {"payment": billing.payment_dict(p), "recorded_by_name": by.name if by else ("Auto" if p.source != "manual" else ""),
                "dairy": {"id": d.id, "name": d.name, "village": d.village_name, "taluka": d.taluka_name, "district": d.district_name,
                          "owner_name": owner.name if owner else "", "owner_phone": owner.phone if owner else ""},
                "company": {k: getattr(cs, k) for k in SETTINGS_FIELDS}}

    @r.post("/payments")
    def record_payment(body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_PAYMENTS)
        d = _dairy(s, int(body.get("dairy_id") or 0))
        pay = billing.record_payment(s, d.id, {**body, "source": "manual"}, staff_id=u.id)
        audit(s, u, "payment.recorded", d.id, ("payment", pay.receipt_no),
              f"Recorded {pay.method.upper()} payment ₹{pay.amount_paise / 100:,.2f} ({pay.status}), {pay.plan_name} {pay.months} mo",
              {"receipt_no": pay.receipt_no, "period_end": pay.period_end}, _ip(request))
        s.commit()
        return {"payment": billing.payment_dict(pay), "subscription": billing.subscription_dict(s, d.id, full=True)}

    @r.post("/payments/{payment_id}/status")
    def payment_status(payment_id: int, body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_PAYMENTS)
        status = str(body.get("status") or "")
        note = str(body.get("note") or "")[:200]
        if status in ("failed", "refunded") and not note.strip():
            raise DomainError("required", "Reason is required", 422)
        pay = billing.set_payment_status(s, payment_id, status, u.id, note)
        audit(s, u, f"payment.{status}", pay.dairy_id, ("payment", pay.receipt_no),
              f"Marked {pay.receipt_no} {status} (₹{pay.amount_paise / 100:,.2f})", {"note": note}, _ip(request))
        s.commit()
        return {"payment": billing.payment_dict(pay), "subscription": billing.subscription_dict(s, pay.dairy_id, full=True)}

    # ---------- a dairy's collectors ----------
    @r.get("/dairies/{dairy_id}/collectors")
    def collectors(dairy_id: int, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        d = _dairy(s, dairy_id)
        out = dairy.collectors(s, d.id)
        owner = s.scalar(select(User).where(User.dairy_id == d.id, User.role == ROLE_ADMIN))
        out["owner"] = {"id": owner.id, "name": owner.name, "phone": owner.phone} if owner else None
        s.commit()
        return out

    @r.post("/dairies/{dairy_id}/collectors")
    def add_collector(dairy_id: int, body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_DAIRY_USERS)
        d = _dairy(s, dairy_id)
        c = dairy.add_collector_to(s, d.id, body)
        audit(s, u, "collector.added", d.id, ("user", c.id), f"Added collector {c.name} ({c.phone})", ip=_ip(request))
        s.commit()
        return {"id": c.id, "name": c.name, "phone": c.phone, "active": c.active}

    @r.patch("/dairies/{dairy_id}/collectors/{collector_id}")
    def update_collector(dairy_id: int, collector_id: int, body: dict[str, Any], request: Request,
                         u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_DAIRY_USERS)
        d = _dairy(s, dairy_id)
        c = dairy.update_collector_of(s, d.id, collector_id, body)
        what = "Reactivated" if body.get("active") is True else "Deactivated" if body.get("active") is False else "Updated"
        audit(s, u, "collector.updated", d.id, ("user", c.id), f"{what} collector {c.name} ({c.phone})",
              {k: v for k, v in body.items() if k in ("name", "active")}, _ip(request))
        s.commit()
        return {"id": c.id, "name": c.name, "phone": c.phone, "active": c.active}

    # ---------- ads ----------
    @r.get("/ads")
    def list_ads(request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        return content.list_ads(s, base_url(request))

    @r.post("/ads")
    def create_ad(body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_CONTENT)
        ad = content.save_ad(s, body, None, u.id, base_url(request))
        audit(s, u, "ad.created", target=("ad", ad["id"]), summary=f"Created ad \"{ad['title_en']}\"", ip=_ip(request))
        s.commit()
        return ad

    @r.patch("/ads/{ad_id}")
    def update_ad(ad_id: int, body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_CONTENT)
        ad = content.save_ad(s, body, ad_id, u.id, base_url(request))
        what = "Paused" if body.get("active") is False else "Published" if body.get("active") is True else "Edited"
        audit(s, u, "ad.updated", target=("ad", ad_id), summary=f"{what} ad \"{ad['title_en']}\"", ip=_ip(request))
        s.commit()
        return ad

    @r.post("/ads/reorder")
    def reorder_ads(body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_CONTENT)
        ids = body.get("ids")
        if not isinstance(ids, list) or not all(str(i).isdigit() for i in ids):
            raise DomainError("invalid_order", "Send the ad ids in their new order", 422)
        content.reorder_ads(s, [int(i) for i in ids])
        audit(s, u, "ads.reordered", summary="Changed the order of home screen ads", ip=_ip(request))
        s.commit()
        return content.list_ads(s, base_url(request))

    @r.post("/media")
    def upload_image(body: ImageIn, request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_CONTENT)
        m = content.save_image(s, body.data, u.id)
        s.commit()
        return {"id": m.id, "url": f"{base_url(request)}/api/v1/media/{m.id}", "size": m.size, "content_type": m.content_type}

    # ---------- notifications ----------
    @r.get("/notifications")
    def list_notifications(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                           u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        return content.list_notifications(s, limit, offset)

    @r.post("/notifications/preview-audience")
    def preview_audience(body: dict[str, Any], u: StaffUser = Depends(me), s: Session = Depends(db)):
        """How many dairies an audience reaches right now (for the compose form)."""
        need(u, S_VIEW)
        ids, label = admin_data.resolve_audience(s, body.get("audience", "all"), body.get("audience_values") or [])
        return {"label": label, "count": s.scalar(select(func.count()).select_from(Dairy)) if ids is None else len(ids)}

    @r.post("/notifications")
    def send_notification(body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_CONTENT)
        n = content.send_notification(s, body, u.id)
        when = f"scheduled for {n.scheduled_at.isoformat()}Z" if n.scheduled_at else "sent"
        audit(s, u, "notification.sent", target=("notification", n.id),
              summary=f"\"{n.title_en}\" {when} · {n.audience_label}", ip=_ip(request))
        s.commit()
        content.release_due(s)
        wake_push()
        return content.note_admin_dict(s.get(type(n), n.id), u.name)

    @r.post("/notifications/{note_id}/cancel")
    def cancel_notification(note_id: int, request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_CONTENT)
        n = content.cancel_scheduled(s, note_id)
        audit(s, u, "notification.cancelled", target=("notification", note_id), summary=f"Cancelled scheduled \"{n.title_en}\"",
              ip=_ip(request))
        s.commit()
        return {"ok": True}

    # ---------- company settings ----------
    @r.get("/settings")
    def get_settings(u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        cs = billing.company_settings(s)
        s.commit()
        return {k: getattr(cs, k) for k in SETTINGS_FIELDS}

    @r.patch("/settings")
    def update_settings(body: dict[str, Any], request: Request, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_SETTINGS)
        cs = billing.company_settings(s)
        changed = {}
        for k, n in SETTINGS_FIELDS.items():
            if k in body:
                v = str(body[k] or "").strip()
                if len(v) > n:
                    raise DomainError("too_long", f"{k} is too long", 422)
                if k == "gstin" and v and (len(v) != 15 or not v.isalnum()):
                    raise DomainError("invalid_gstin", "GSTIN has 15 letters and digits", 422)
                if getattr(cs, k) != v:
                    changed[k] = v
                    setattr(cs, k, v.upper() if k == "gstin" else v)
        if changed:
            audit(s, u, "settings.updated", summary=f"Updated company settings: {', '.join(changed)}", details=changed, ip=_ip(request))
        s.commit()
        return {k: getattr(cs, k) for k in SETTINGS_FIELDS}

    # ---------- activity log ----------
    def _activity(s: Session, staff_id, dairy_id, action, start, end, limit, offset) -> dict:
        cond = []
        if staff_id:
            cond.append(AuditLog.staff_id == staff_id)
        if dairy_id:
            cond.append(AuditLog.dairy_id == dairy_id)
        if action:
            cond.append(AuditLog.action.startswith(action))
        if start:
            cond.append(AuditLog.created_at >= billing._ist_midnight_utc(start))
        if end:
            cond.append(AuditLog.created_at < billing._ist_midnight_utc(end + timedelta(days=1)))
        base = select(AuditLog, StaffUser.name, Dairy.name).outerjoin(StaffUser, StaffUser.id == AuditLog.staff_id) \
            .outerjoin(Dairy, Dairy.id == AuditLog.dairy_id).where(*cond)
        total = s.scalar(select(func.count()).select_from(base.subquery()))
        rows = s.execute(base.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit).offset(offset)).all()
        return {"items": [audit_dict(a, sn or "", dn or "") for a, sn, dn in rows], "total": total, "limit": limit, "offset": offset}

    @r.get("/activity")
    def activity(staff_id: int | None = None, dairy_id: int | None = None, action: str = Query("", max_length=40),
                 start: date | None = None, end: date | None = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                 u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        return _activity(s, staff_id, dairy_id, action, start, end, limit, offset)

    @r.get("/activity/export.csv")
    def export_activity(staff_id: int | None = None, dairy_id: int | None = None, action: str = Query("", max_length=40),
                        start: date | None = None, end: date | None = None, u: StaffUser = Depends(me), s: Session = Depends(db)):
        need(u, S_VIEW)
        items = _activity(s, staff_id, dairy_id, action, start, end, 100_000, 0)["items"]
        return _csv("activity", ["Time (UTC)", "Staff member", "Action", "Dairy", "Details", "IP address"],
                    [[a["at"], a["staff_name"], a["action"], a["dairy_name"], a["summary"], a["ip"]] for a in items])

    return r
