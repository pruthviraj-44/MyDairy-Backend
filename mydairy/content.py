"""Company-managed content: private ad slides and notifications (stored on the server, cached by the app).

Ads follow their audience each time the app refreshes. A notification's dairies are fixed when it is sent
(notification_targets). Apps page notifications by `seq`, which they see as the id: it is given when a notification
becomes visible, so a scheduled one released later still comes after everything an app has already read.
"""
from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlsplit

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .admin_data import AD_AUDIENCES, ad_audience_ok, resolve_audience
from .errors import DomainError
from .schema import Ad, Dairy, Media, Notification, NotificationTarget, StaffUser, Subscription, User, utcnow

AD_FIELDS = ("title_en", "title_mr", "body_en", "body_mr", "image_url", "cta_label_en", "cta_label_mr", "cta_url", "sort", "active")
AD_LIMITS = {"title_en": 120, "title_mr": 120, "body_en": 300, "body_mr": 300, "image_url": 500, "cta_label_en": 40,
             "cta_label_mr": 40, "cta_url": 500}
AD_DATES = ("starts_at", "ends_at")
CATEGORIES = ("announcement", "update", "subscription", "alert", "offer")
# screens an ad or notification button may open inside the app, with the params each one takes:
# mydairy://<screen>?<param>=<value>. "update" opens the app's store page. Same list as frontend/src/utils/appLink.ts.
APP_LINKS: dict[str, tuple[str, ...]] = {
    "home": (), "notifications": (), "subscription": (), "plans": (), "checkout": ("plan", "months"), "invoices": (),
    "bill-settings": ("cycle",), "collectors": (), "rates": ("milk", "basePrice", "baseFat", "baseSnf"),
    "bills": ("filter", "cycle", "generate"), "payments": (), "feed": ("give", "add", "name", "category", "unit", "price"),
    "customers": (), "collect": (), "analytics": (), "pending": (), "update": (),
    # actions instead of screens: phone dialer, WhatsApp chat
    "call": ("phone",), "whatsapp": ("phone", "text"),
}
_NUM = r"\d{1,6}(\.\d{1,2})?"
# allowed values per param (full match); params not listed take any text up to 200 characters
LINK_VALUES: dict[str, str] = {
    "plan": r"\d{1,9}", "months": r"1|12", "filter": r"unpaid|paid", "generate": r"1", "give": r"1", "add": r"1",
    "category": r"feed|mineral", "unit": r"bag|kg|litre|pack", "price": _NUM, "milk": r"cow|buffalo",
    "basePrice": _NUM, "baseFat": _NUM, "baseSnf": _NUM, "phone": r"\+?\d{10,13}",
}
_CYCLE_FOR = {"bills": r"prev", "bill-settings": r"10|15|month|week"}


def check_link(url: str) -> None:
    """A button link must be https://… or an app screen from APP_LINKS with only that screen's params."""
    if url.startswith("https://"):
        if " " in url or len(url) < 12:
            raise DomainError("invalid_url", "That web link does not look right", 422)
        return
    if not url.startswith("mydairy://"):
        raise DomainError("invalid_url", "The link must start with https:// or mydairy://", 422)
    parts = urlsplit(url)
    screen = (parts.netloc + parts.path).strip("/")
    if screen not in APP_LINKS:
        raise DomainError("invalid_url", f"Unknown app screen '{screen}'. Use one of: {', '.join(APP_LINKS)}", 422)
    try:
        params = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=bool(parts.query))
    except ValueError:
        raise DomainError("invalid_url", "The link's parameters are not written as name=value&name=value", 422)
    bad = [k for k, _ in params if k not in APP_LINKS[screen]]
    if bad:
        allowed = ", ".join(APP_LINKS[screen]) or "none"
        raise DomainError("invalid_url", f"'{screen}' does not take {', '.join(bad)} (it takes: {allowed})", 422)
    for k, v in params:
        rule = _CYCLE_FOR[screen] if k == "cycle" else LINK_VALUES.get(k)
        if (rule and not re.fullmatch(rule, v)) or len(v) > 200:
            raise DomainError("invalid_url", f"'{v}' is not a valid {k}", 422)
    if screen in ("call", "whatsapp") and not dict(params).get("phone"):
        raise DomainError("invalid_url", "Add the phone number to call", 422)
MAX_IMAGE_BYTES = 400 * 1024
IMAGE_TYPES = {b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg", b"RIFF": "image/webp"}


def _iso(d):
    return d.isoformat() + "Z" if d else None


def _image_url(a: Ad, base_url: str) -> str:
    return f"{base_url}/api/v1/media/{a.image_id}" if a.image_id else a.image_url


def ad_dict(a: Ad, base_url: str = "") -> dict:
    return {**{f: getattr(a, f) for f in AD_FIELDS}, "image_url": _image_url(a, base_url), "id": a.id, "is_sample": a.is_sample}


def ad_admin_dict(a: Ad, base_url: str = "") -> dict:
    now = utcnow()
    state = ("paused" if not a.active else "scheduled" if a.starts_at and a.starts_at > now
             else "ended" if a.ends_at and a.ends_at < now else "live")
    return {**ad_dict(a, base_url), **{f: _iso(getattr(a, f)) for f in AD_DATES}, "image_id": a.image_id, "state": state,
            "audience": a.audience, "audience_values": json.loads(a.audience_values or "[]")}


def _utc(value, field: str) -> datetime | None:
    """Parses an ISO date-time to the naive UTC the database stores. No offset means UTC; null clears the date."""
    if value is None or value == "":
        return None
    try:
        d = datetime.fromisoformat(value)
        return d.astimezone(timezone.utc).replace(tzinfo=None) if d.tzinfo else d
    except (TypeError, ValueError, OverflowError):
        raise DomainError("invalid_date", f"{field} must be an ISO date-time", 422) from None


def list_ads(s: Session, base_url: str = "") -> dict:
    """Every ad, including paused, scheduled and ended ones (company back office)."""
    return {"items": [ad_admin_dict(a, base_url) for a in s.scalars(select(Ad).order_by(Ad.sort, Ad.id))]}


def note_dict(n: Notification) -> dict:
    return {"id": n.seq, "category": n.category, "title_en": n.title_en, "title_mr": n.title_mr, "body_en": n.body_en,
            "body_mr": n.body_mr, "is_sample": n.is_sample, "created_at": _iso(n.scheduled_at or n.created_at),
            "cta_label_en": n.cta_label_en, "cta_label_mr": n.cta_label_mr, "cta_url": n.cta_url}


def release_due(s: Session) -> None:
    """Gives a seq to notifications whose time has come (sent now, or scheduled and now due)."""
    now = utcnow()
    due = s.scalars(select(Notification).where(Notification.seq.is_(None),
                                               or_(Notification.scheduled_at.is_(None), Notification.scheduled_at <= now))
                    .order_by(func.coalesce(Notification.scheduled_at, Notification.created_at), Notification.id)).all()
    if not due:
        return
    try:
        top = s.scalar(select(func.coalesce(func.max(Notification.seq), 0)))
        for i, n in enumerate(due, 1):
            n.seq = top + i
        s.commit()
    except IntegrityError:  # another request released them at the same moment
        s.rollback()


def content_for(s: Session, user: User, since_id: int = 0, base_url: str = "") -> dict:
    """Ads for this dairy's audience, plus notifications newer than `since_id` sent to this dairy or to everyone."""
    release_due(s)
    now = utcnow()
    district, plan_id = "", None
    if user.dairy_id is not None:
        d = s.get(Dairy, user.dairy_id)
        sub = s.get(Subscription, user.dairy_id)
        district, plan_id = d.district_code, sub.plan_id if sub else None
    ads = s.scalars(select(Ad).where(Ad.active.is_(True), or_(Ad.starts_at.is_(None), Ad.starts_at <= now),
                                     or_(Ad.ends_at.is_(None), Ad.ends_at >= now)).order_by(Ad.sort, Ad.id).limit(50)).all()
    ads = [a for a in ads if ad_audience_ok(a.audience, json.loads(a.audience_values or "[]"), dairy_id=user.dairy_id,
                                            district_code=district, plan_id=plan_id)][:10]
    # 'all' rows: to everyone (dairy_id NULL) or, from the older API, to one dairy (dairy_id set)
    to_me = or_(Notification.dairy_id.is_(None), Notification.dairy_id == user.dairy_id)
    mine = and_(Notification.audience == "all", to_me)
    if user.dairy_id is not None:
        mine = or_(mine, exists().where(NotificationTarget.notification_id == Notification.id,
                                        NotificationTarget.dairy_id == user.dairy_id))
    notes = s.scalars(select(Notification).where(Notification.seq.is_not(None), Notification.seq > since_id, mine)
                      .order_by(Notification.seq).limit(200)).all()
    return {"ads": [ad_dict(a, base_url) for a in ads], "notifications": [note_dict(n) for n in notes]}


# ---------- ads (admin panel) ----------
def save_ad(s: Session, data: dict, ad_id: int | None = None, staff_id: int | None = None, base_url: str = "") -> dict:
    ad = s.get(Ad, ad_id) if ad_id else Ad(audience="all", audience_values="[]", created_by=staff_id)
    if not ad:
        raise DomainError("not_found", "Ad not found", 404)
    for f in AD_FIELDS:
        if f in data:
            v = data[f]
            if f in AD_LIMITS:
                v = "" if v is None else str(v).strip()
                if len(v) > AD_LIMITS[f]:
                    raise DomainError("too_long", f"{f} is too long", 422)
            elif f == "sort":
                v = int(v or 0)
            elif f == "active":
                v = bool(v)
            setattr(ad, f, v)
    for f in AD_DATES:
        if f in data:
            setattr(ad, f, _utc(data[f], f))
    if ad.starts_at and ad.ends_at and ad.ends_at < ad.starts_at:
        raise DomainError("invalid_period", "The end date is before the start date", 422)
    if "audience" in data:
        if data["audience"] not in AD_AUDIENCES:
            raise DomainError("invalid_audience", "Audience must be all, district, plan or dairies", 422)
        values = data.get("audience_values") or []
        if data["audience"] != "all" and (not isinstance(values, list) or not values):
            raise DomainError("empty_audience", "Choose who sees this ad", 422)
        ad.audience, ad.audience_values = data["audience"], json.dumps([str(v) for v in values] if data["audience"] != "all" else [])
    if "image_id" in data:
        if data["image_id"] and not s.get(Media, str(data["image_id"])):
            raise DomainError("image_not_found", "Upload the image again", 422)
        ad.image_id = data["image_id"] or None
    if not (ad.title_en or ad.image_url or ad.image_id):
        raise DomainError("required", "An ad needs a title or an image", 422)
    if ad.cta_url:
        check_link(ad.cta_url)
    if not ad_id and "sort" not in data:
        ad.sort = (s.scalar(select(func.max(Ad.sort))) or 0) + 1
    s.add(ad)
    s.flush()
    return ad_admin_dict(ad, base_url)


def reorder_ads(s: Session, ids: list[int]) -> None:
    for i, ad_id in enumerate(ids, 1):
        s.execute(update(Ad).where(Ad.id == int(ad_id)).values(sort=i))
    s.flush()


def save_image(s: Session, data_base64: str, staff_id: int | None = None) -> Media:
    try:
        raw = base64.b64decode(data_base64.split(",", 1)[-1], validate=True)
    except (ValueError, TypeError):
        raise DomainError("invalid_image", "The image could not be read", 422)
    if len(raw) > MAX_IMAGE_BYTES:
        raise DomainError("image_too_large", "Use an image under 400 KB", 422)
    kind = next((t for sig, t in IMAGE_TYPES.items() if raw.startswith(sig)), None)
    if kind == "image/webp" and raw[8:12] != b"WEBP":
        kind = None
    if not kind:
        raise DomainError("invalid_image", "Use a PNG, JPG or WebP image", 422)
    m = Media(content_type=kind, data=raw, size=len(raw), created_by=staff_id)
    s.add(m)
    s.flush()
    return m


# ---------- notifications ----------
def _text(data: dict, field: str, n: int, required: bool = False) -> str:
    v = str(data.get(field) or "").strip()
    if required and not v:
        raise DomainError("required", f"{field} is required", 422)
    if len(v) > n:
        raise DomainError("too_long", f"{field} must be at most {n} characters", 422)
    return v


def send_notification(s: Session, data: dict, staff_id: int | None = None) -> Notification:
    """Sends now or at `scheduled_at`. The audience is resolved to dairies now ('all' also reaches dairies that join later)."""
    category = data.get("category", "announcement")
    if category not in CATEGORIES:
        raise DomainError("invalid_category", "Unknown category", 422)
    when = _utc(data.get("scheduled_at"), "scheduled_at")
    now = utcnow()
    if when and when <= now + timedelta(minutes=1):
        when = None  # "schedule" for now or the past = send now
    if when and when > now + timedelta(days=60):
        raise DomainError("invalid_date", "Schedule at most 60 days ahead", 422)
    targets, label = resolve_audience(s, data.get("audience", "all"), data.get("audience_values") or [])
    cta_url = _text(data, "cta_url", 500)
    cta_label_en, cta_label_mr = _text(data, "cta_label_en", 40), _text(data, "cta_label_mr", 40)
    if cta_url:
        check_link(cta_url)
        if not cta_label_en:
            raise DomainError("required", "cta_label_en is required when the button has a link", 422)
    elif cta_label_en or cta_label_mr:
        raise DomainError("required", "cta_url is required when the button has a label", 422)
    n = Notification(category=category, title_en=_text(data, "title_en", 80, True), title_mr=_text(data, "title_mr", 80),
                     body_en=_text(data, "body_en", 240), body_mr=_text(data, "body_mr", 240), is_sample=False,
                     audience="all" if targets is None else "targets", audience_label=label, scheduled_at=when,
                     recipient_count=s.scalar(select(func.count()).select_from(Dairy)) if targets is None else len(targets),
                     created_by=staff_id, cta_label_en=cta_label_en, cta_label_mr=cta_label_mr, cta_url=cta_url)
    s.add(n)
    s.flush()
    for dairy_id in targets or []:
        s.add(NotificationTarget(notification_id=n.id, dairy_id=dairy_id))
    s.flush()
    return n


def note_admin_dict(n: Notification, staff_name: str = "") -> dict:
    return {**note_dict(n), "id": n.id, "seq": n.seq, "status": "sent" if n.seq is not None else "scheduled",
            "audience": n.audience, "audience_label": n.audience_label or ("All dairies" if n.audience == "all" else ""),
            "recipient_count": n.recipient_count, "scheduled_at": _iso(n.scheduled_at), "created_by_name": staff_name,
            "pushed_at": _iso(n.pushed_at), "push_count": n.push_count}


def list_notifications(s: Session, limit: int = 50, offset: int = 0) -> dict:
    release_due(s)
    q = select(Notification, StaffUser.name).outerjoin(StaffUser, StaffUser.id == Notification.created_by)
    total = s.scalar(select(func.count()).select_from(Notification))
    rows = s.execute(q.order_by(func.coalesce(Notification.scheduled_at, Notification.created_at).desc(), Notification.id.desc())
                     .limit(limit).offset(offset)).all()
    return {"items": [note_admin_dict(n, name or "") for n, name in rows], "total": total, "limit": limit, "offset": offset}


def cancel_scheduled(s: Session, note_id: int) -> Notification:
    n = s.get(Notification, note_id)
    if not n:
        raise DomainError("not_found", "Notification not found", 404)
    if n.seq is not None:
        raise DomainError("already_sent", "This notification has already been sent", 409)
    s.execute(NotificationTarget.__table__.delete().where(NotificationTarget.notification_id == n.id))
    s.delete(n)
    s.flush()
    return n


def renewal_reminder(s: Session, dairy_ids: list[int], staff_id: int | None = None) -> Notification:
    """In-app reminder, in English and Marathi, to the chosen dairies."""
    return send_notification(s, {
        "category": "subscription", "audience": "dairies", "audience_values": dairy_ids,
        "title_en": "Renew your MyDairy plan", "title_mr": "तुमचा MyDairy प्लॅन नूतनीकरण करा",
        "body_en": "Your plan ends soon. Renew it to keep adding collections. Open You → Subscription.",
        "body_mr": "तुमचा प्लॅन लवकरच संपत आहे. नवीन संकलन सुरू ठेवण्यासाठी नूतनीकरण करा. तुम्ही → सदस्यता उघडा.",
        "cta_label_en": "Renew now", "cta_label_mr": "आता नूतनीकरण करा", "cta_url": "mydairy://subscription",
    }, staff_id)


def seed_samples(s: Session) -> None:
    """Demo server only: clearly labelled sample content so the screens can be seen working."""
    if s.scalar(select(func.count()).select_from(Ad)) == 0:
        s.add_all([
            Ad(title_en="Sample: Cattle feed offer", title_mr="नमुना: पशुखाद्य ऑफर", body_en="This is a sample slide. Your company's promotions will appear here.",
               body_mr="ही एक नमुना स्लाइड आहे. तुमच्या कंपनीच्या जाहिराती येथे दिसतील.", sort=1, is_sample=True),
            Ad(title_en="Sample: Milk testing kits", title_mr="नमुना: दूध तपासणी किट", body_en="Sample slide with an action button.",
               body_mr="कृती बटणासह नमुना स्लाइड.", cta_label_en="Learn more", cta_label_mr="अधिक माहिती", cta_url="https://example.com", sort=2, is_sample=True),
        ])
    if s.scalar(select(func.count()).select_from(Notification)) == 0:
        s.add_all([
            Notification(category="announcement", title_en="Sample: Welcome to MyDairy", title_mr="नमुना: MyDairy मध्ये स्वागत",
                         body_en="This is a sample announcement from the demo server.", body_mr="हा डेमो सर्व्हरवरील नमुना संदेश आहे.", is_sample=True),
            Notification(category="update", title_en="Sample: App update available", title_mr="नमुना: अ‍ॅप अपडेट उपलब्ध",
                         body_en="Sample update notice. Real update messages will be sent by the company.", body_mr="नमुना अपडेट सूचना.", is_sample=True),
        ])
    s.commit()
    release_due(s)
