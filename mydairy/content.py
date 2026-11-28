"""Company-managed content: private ad slides and notifications (stored on the server, cached by the app)."""
from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .errors import DomainError
from .schema import Ad, Notification, User, utcnow

AD_FIELDS = ("title_en", "title_mr", "body_en", "body_mr", "image_url", "cta_label_en", "cta_label_mr", "cta_url", "sort", "active")
NOTE_FIELDS = ("dairy_id", "category", "title_en", "title_mr", "body_en", "body_mr")
CATEGORIES = ("announcement", "update", "subscription", "alert")


def _iso(d):
    return d.isoformat() + "Z" if d else None


def ad_dict(a: Ad) -> dict:
    return {**{f: getattr(a, f) for f in AD_FIELDS}, "id": a.id, "is_sample": a.is_sample}


def note_dict(n: Notification) -> dict:
    return {"id": n.id, "category": n.category, "title_en": n.title_en, "title_mr": n.title_mr, "body_en": n.body_en,
            "body_mr": n.body_mr, "is_sample": n.is_sample, "created_at": _iso(n.created_at)}


def content_for(s: Session, user: User, since_id: int = 0) -> dict:
    """Active ads plus notifications newer than `since_id` addressed to this user's dairy or to everyone."""
    now = utcnow()
    ads = s.scalars(select(Ad).where(Ad.active.is_(True), or_(Ad.starts_at.is_(None), Ad.starts_at <= now),
                                     or_(Ad.ends_at.is_(None), Ad.ends_at >= now)).order_by(Ad.sort, Ad.id).limit(10)).all()
    notes = s.scalars(select(Notification).where(Notification.id > since_id,
                                                 or_(Notification.dairy_id.is_(None), Notification.dairy_id == user.dairy_id))
                      .order_by(Notification.id).limit(200)).all()
    return {"ads": [ad_dict(a) for a in ads], "notifications": [note_dict(n) for n in notes]}


def save_ad(s: Session, data: dict, ad_id: int | None = None) -> dict:
    ad = s.get(Ad, ad_id) if ad_id else Ad()
    if not ad:
        raise DomainError("not_found", "Ad not found", 404)
    for f in AD_FIELDS:
        if f in data:
            setattr(ad, f, data[f])
    if not (ad.title_en or ad.image_url):
        raise DomainError("required", "An ad needs a title or an image", 422)
    s.add(ad)
    s.commit()
    return ad_dict(ad)


def create_notification(s: Session, data: dict) -> dict:
    if not str(data.get("title_en", "")).strip():
        raise DomainError("required", "title_en is required", 422)
    if data.get("category", "announcement") not in CATEGORIES:
        raise DomainError("invalid_category", "Unknown category", 422)
    n = Notification(**{f: data[f] for f in NOTE_FIELDS if f in data})
    s.add(n)
    s.commit()
    return note_dict(n)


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
