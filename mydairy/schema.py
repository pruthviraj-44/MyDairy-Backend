"""Relational schema. Money is stored as integer paise; balances are derived from the ledger."""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey, Index, Integer, LargeBinary, String, Text,
    UniqueConstraint, text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

ROLE_ADMIN = "admin"
ROLE_COLLECTOR = "milk_collector"
SHIFTS = ("day", "night")
MILK_TYPES = ("cow", "buffalo")
RECEIPT_CHANNELS = ("whatsapp", "sms")
FARMER_TYPES = ("cow", "buffalo", "both")
# What a manual ledger entry is for ('' = plain payment / adjustment). Kept apart from `type` so older apps keep working.
LEDGER_KINDS = ("", "advance", "receive", "feed", "bill")
PAY_METHODS = ("", "cash", "upi", "bank")
FEED_CATEGORIES = ("feed", "mineral")  # cattle feed (dan, cake, ...) or mineral mix / supplements
FEED_UNITS = ("bag", "kg", "litre", "pack")
FEED_SETTLEMENTS = ("bill", "cash")  # cut from the farmer's balance, or paid in cash on the spot


def utcnow() -> datetime:
    """Naive UTC (consistent across SQLite and PostgreSQL)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_id() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class Dairy(Base):
    __tablename__ = "dairies"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120))
    logo_url: Mapped[str] = mapped_column(String(500), default="")
    state: Mapped[str] = mapped_column(String(60))
    district_code: Mapped[str] = mapped_column(String(10))
    district_name: Mapped[str] = mapped_column(String(120))
    taluka_code: Mapped[str] = mapped_column(String(10))
    taluka_name: Mapped[str] = mapped_column(String(120))
    village_code: Mapped[str] = mapped_column(String(10))
    village_name: Mapped[str] = mapped_column(String(160))
    village_name_mr: Mapped[str] = mapped_column(String(160), default="")
    name_changed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    bill_cycle: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON, see bill_cycle.py; NULL = 10-day cycle
    rev: Mapped[int] = mapped_column(BigInteger, default=0)  # per-dairy change counter used by sync
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    phone: Mapped[str] = mapped_column(String(13), index=True)  # unique among active users only (uq_users_phone_active)
    name: Mapped[str] = mapped_column(String(120), default="")
    role: Mapped[str] = mapped_column(String(20), default=ROLE_ADMIN)
    dairy_id: Mapped[int | None] = mapped_column(ForeignKey("dairies.id"), nullable=True, index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    language: Mapped[str] = mapped_column(String(5), default="en")
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # last API use (at most every few minutes)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (
        CheckConstraint("role in ('admin','milk_collector')", name="ck_users_role"),
        # Exactly one Admin per dairy, enforced by the database.
        Index("uq_one_admin_per_dairy", "dairy_id", unique=True,
              sqlite_where=text("role = 'admin'"), postgresql_where=text("role = 'admin'")),
        # A deactivated collector keeps their row; their number can then be added by another dairy as a new row.
        Index("uq_users_phone_active", "phone", unique=True, sqlite_where=text("active"), postgresql_where=text("active")),
    )


class OtpChallenge(Base):
    __tablename__ = "otp_challenges"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    phone: Mapped[str] = mapped_column(String(13))
    digest: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    ip: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (Index("ix_otp_phone_created", "phone", "created_at"),)


class RefreshSession(Base):
    __tablename__ = "refresh_sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    digest: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    # rotated (before refresh tokens stopped rotating) / replaced / logout / logout_all / reuse / deactivated ("" = ended by a refresh before migration 0011)
    revoked_reason: Mapped[str] = mapped_column(String(20), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Customer(Base):
    __tablename__ = "customers"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # generated on the device (offline-safe)
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"))
    number: Mapped[int] = mapped_column(Integer)  # customer number: user-assigned or next in sequence
    name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str] = mapped_column(String(15), default="")
    village: Mapped[str] = mapped_column(String(160), default="")
    address: Mapped[str] = mapped_column(Text, default="")
    bank_account: Mapped[str] = mapped_column(String(40), default="")
    ifsc: Mapped[str] = mapped_column(String(20), default="")
    # Farmer type: which milk this farmer supplies. Pre-selects the milk type when collecting.
    milk_type: Mapped[str] = mapped_column(String(10), default="cow", server_default="cow")
    active: Mapped[bool] = mapped_column(Boolean, default=True)  # customers are deactivated, never deleted
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    rev: Mapped[int] = mapped_column(BigInteger, default=0)
    __table_args__ = (
        UniqueConstraint("dairy_id", "number", name="uq_customer_number"),
        CheckConstraint("number > 0", name="ck_customer_number_positive"),
        CheckConstraint("milk_type in ('cow','buffalo','both')", name="ck_customer_milk_type"),
        Index("ix_customers_dairy_rev", "dairy_id", "rev"),
        Index("ix_customers_dairy_name", "dairy_id", "name"),
    )


class RateConfigRow(Base):
    __tablename__ = "rate_configs"
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"), primary_key=True)
    config: Mapped[str] = mapped_column(Text)  # JSON of rate_engine.RateConfig
    updated_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    rev: Mapped[int] = mapped_column(BigInteger, default=0)


class Collection(Base):
    __tablename__ = "collections"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # device-generated
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"))
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"))
    date: Mapped[date] = mapped_column(Date)
    shift: Mapped[str] = mapped_column(String(5))
    milk_type: Mapped[str] = mapped_column(String(10), default="cow", server_default="cow")
    qty: Mapped[float] = mapped_column(Float)
    fat: Mapped[float] = mapped_column(Float)
    snf: Mapped[float] = mapped_column(Float)
    rate_paise: Mapped[int] = mapped_column(Integer)
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))  # who recorded it (collection ownership)
    client_created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # collections are voided, not erased
    voided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    # Receipt sent to the farmer from the phone: '' (not sent), 'whatsapp' or 'sms', and when it was last sent.
    receipt_channel: Mapped[str] = mapped_column(String(10), default="", server_default="")
    receipt_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    rev: Mapped[int] = mapped_column(BigInteger, default=0)
    __table_args__ = (
        CheckConstraint("shift in ('day','night')", name="ck_collection_shift"),
        CheckConstraint("milk_type in ('cow','buffalo')", name="ck_collection_milk_type"),
        CheckConstraint("qty > 0", name="ck_collection_qty"),
        CheckConstraint("amount_paise >= 0 and rate_paise >= 0", name="ck_collection_money"),
        Index("ix_collections_dairy_rev", "dairy_id", "rev"),
        Index("ix_collections_dairy_date", "dairy_id", "date", "shift"),
        Index("ix_collections_customer_date", "customer_id", "date"),
        Index("ix_collections_creator", "dairy_id", "created_by", "date"),
    )


class LedgerEntry(Base):
    """Append-only customer ledger. Positive = dairy owes the farmer, negative = farmer owes the dairy."""
    __tablename__ = "ledger_entries"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # transaction ID (device-generated for manual entries)
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"))
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"))
    type: Mapped[str] = mapped_column(String(20))
    amount_paise: Mapped[int] = mapped_column(BigInteger)  # signed
    collection_id: Mapped[str | None] = mapped_column(ForeignKey("collections.id"), nullable=True)
    reason: Mapped[str] = mapped_column(String(300), default="")
    txn_date: Mapped[date] = mapped_column(Date)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    client_created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    kind: Mapped[str] = mapped_column(String(10), default="", server_default="")
    method: Mapped[str] = mapped_column(String(10), default="", server_default="")
    ref_id: Mapped[str | None] = mapped_column(String(36), nullable=True)  # feed issue or bill this entry belongs to
    rev: Mapped[int] = mapped_column(BigInteger, default=0)
    __table_args__ = (
        CheckConstraint(
            "type in ('collection','collection_void','payment','adjustment_credit','adjustment_debit')", name="ck_ledger_type"),
        CheckConstraint("amount_paise != 0 or type in ('collection','collection_void')", name="ck_ledger_nonzero"),
        # A collection can be posted once and reversed once.
        UniqueConstraint("collection_id", "type", name="uq_ledger_collection_type"),
        Index("ix_ledger_dairy_rev", "dairy_id", "rev"),
        Index("ix_ledger_customer", "customer_id", "txn_date"),
    )


class FeedProduct(Base):
    """Cattle feed the dairy sells to farmers (set up once, picked when feed is issued)."""
    __tablename__ = "feed_products"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # device-generated
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"))
    name: Mapped[str] = mapped_column(String(120))
    category: Mapped[str] = mapped_column(String(10))
    unit: Mapped[str] = mapped_column(String(10), default="bag")
    price_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    rev: Mapped[int] = mapped_column(BigInteger, default=0)
    __table_args__ = (
        CheckConstraint("category in ('feed','mineral')", name="ck_feed_product_category"),
        CheckConstraint("unit in ('bag','kg','litre','pack')", name="ck_feed_product_unit"),
        CheckConstraint("price_paise >= 0", name="ck_feed_product_price"),
        Index("ix_feed_products_dairy_rev", "dairy_id", "rev"),
    )


class FeedIssue(Base):
    """Feed given to a farmer. 'bill' = deducted from their balance (a ledger entry), 'cash' = paid on the spot."""
    __tablename__ = "feed_issues"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # device-generated
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"))
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"))
    product_id: Mapped[str | None] = mapped_column(ForeignKey("feed_products.id"), nullable=True)
    product_name: Mapped[str] = mapped_column(String(120))  # as it was when issued
    category: Mapped[str] = mapped_column(String(10))
    unit: Mapped[str] = mapped_column(String(10))
    qty: Mapped[float] = mapped_column(Float)
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    settlement: Mapped[str] = mapped_column(String(10))
    method: Mapped[str] = mapped_column(String(10), default="")
    txn_date: Mapped[date] = mapped_column(Date)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    client_created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    rev: Mapped[int] = mapped_column(BigInteger, default=0)
    __table_args__ = (
        CheckConstraint("qty > 0", name="ck_feed_issue_qty"),
        CheckConstraint("amount_paise > 0", name="ck_feed_issue_amount"),
        CheckConstraint("settlement in ('bill','cash')", name="ck_feed_issue_settlement"),
        Index("ix_feed_issues_dairy_rev", "dairy_id", "rev"),
        Index("ix_feed_issues_customer", "customer_id", "txn_date"),
    )


class Bill(Base):
    """A farmer's bill for one period. Amounts are worked out from the ledger; payments link to it by ref_id.
    A farmer's live (not cancelled) bills never overlap, so no milk or payment is billed twice."""
    __tablename__ = "bills"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # device-generated
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"))
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # cancelled (only while nothing was paid on it)
    voided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    rev: Mapped[int] = mapped_column(BigInteger, default=0)
    __table_args__ = (
        Index("ix_bills_customer_period", "customer_id", "start_date", "end_date"),
        CheckConstraint("end_date >= start_date", name="ck_bill_period"),
        Index("ix_bills_dairy_rev", "dairy_id", "rev"),
    )


KAPAT_KINDS = ("per_litre", "percent")  # ₹ per litre of milk, or % of the milk amount
KAPAT_TYPES = ("kapat", "kapat_void", "bonus")


class KapatRate(Base):
    """The owner's private kapat rate from a date on (one rate for every farmer). Rows are never changed: a new rate is a
    new row, so kapat already worked out keeps the rate it was made with. value 0 = kapat off from that date."""
    __tablename__ = "kapat_rates"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # device-generated
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"))
    kind: Mapped[str] = mapped_column(String(10))
    value: Mapped[int] = mapped_column(Integer)  # per_litre: paise per litre; percent: hundredths of a per cent (100 = 1%)
    from_date: Mapped[date] = mapped_column(Date)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    rev: Mapped[int] = mapped_column(BigInteger, default=0)
    __table_args__ = (
        CheckConstraint("kind in ('per_litre','percent')", name="ck_kapat_rate_kind"),
        CheckConstraint("value >= 0", name="ck_kapat_rate_value"),
        Index("ix_kapat_rates_dairy_from", "dairy_id", "from_date"),
        Index("ix_kapat_rates_dairy_rev", "dairy_id", "rev"),
    )


class KapatEntry(Base):
    """A farmer's private bonus balance, kept apart from the customer ledger and never shown to farmers or Milk Collectors.
    kapat = set aside from a collection (+), kapat_void = taken back when that collection is deleted (−), bonus = paid out (−)."""
    __tablename__ = "kapat_entries"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"))
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"))
    type: Mapped[str] = mapped_column(String(12))
    amount_paise: Mapped[int] = mapped_column(BigInteger)  # signed
    collection_id: Mapped[str | None] = mapped_column(ForeignKey("collections.id"), nullable=True)
    qty: Mapped[float] = mapped_column(Float, default=0)  # litres the kapat came from (0 for a bonus)
    rate_kind: Mapped[str] = mapped_column(String(10), default="")  # the rate used, kept so an edited collection is
    rate_value: Mapped[int] = mapped_column(Integer, default=0)     # worked out again at its own rate, not today's
    note: Mapped[str] = mapped_column(String(120), default="")
    txn_date: Mapped[date] = mapped_column(Date)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    client_created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    rev: Mapped[int] = mapped_column(BigInteger, default=0)
    __table_args__ = (
        CheckConstraint("type in ('kapat','kapat_void','bonus')", name="ck_kapat_type"),
        UniqueConstraint("collection_id", "type", name="uq_kapat_collection_type"),
        Index("ix_kapat_dairy_rev", "dairy_id", "rev"),
        Index("ix_kapat_customer", "customer_id", "txn_date"),
    )


class ProcessedOp(Base):
    """Idempotency record: every device operation is applied at most once."""
    __tablename__ = "processed_ops"
    op_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    type: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(10))  # applied | rejected
    error_code: Mapped[str] = mapped_column(String(60), default="")
    error_message: Mapped[str] = mapped_column(String(300), default="")
    result: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (CheckConstraint("status in ('applied','rejected')", name="ck_op_status"),)


class Ad(Base):
    """Private promotional slide managed by the company (no third-party ad network)."""
    __tablename__ = "ads"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title_en: Mapped[str] = mapped_column(String(120), default="")
    title_mr: Mapped[str] = mapped_column(String(120), default="")
    body_en: Mapped[str] = mapped_column(String(300), default="")
    body_mr: Mapped[str] = mapped_column(String(300), default="")
    image_url: Mapped[str] = mapped_column(String(500), default="")
    cta_label_en: Mapped[str] = mapped_column(String(40), default="")
    cta_label_mr: Mapped[str] = mapped_column(String(40), default="")
    cta_url: Mapped[str] = mapped_column(String(500), default="")
    sort: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_sample: Mapped[bool] = mapped_column(Boolean, default=False)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    audience: Mapped[str] = mapped_column(String(20), default="all")  # all | district | plan | dairies
    audience_values: Mapped[str] = mapped_column(Text, default="[]")  # JSON: district codes, plan ids or dairy ids
    image_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    __table_args__ = (Index("ix_ads_active_sort", "active", "sort"),)


class Notification(Base):
    """Company message. dairy_id NULL = sent to every dairy."""
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dairy_id: Mapped[int | None] = mapped_column(ForeignKey("dairies.id"), nullable=True, index=True)
    category: Mapped[str] = mapped_column(String(20), default="announcement")
    title_en: Mapped[str] = mapped_column(String(160))
    title_mr: Mapped[str] = mapped_column(String(160), default="")
    body_en: Mapped[str] = mapped_column(Text, default="")
    body_mr: Mapped[str] = mapped_column(Text, default="")
    is_sample: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # 'all', or the dairies fixed at sending in notification_targets ('dairy' = the single dairy_id above)
    audience: Mapped[str] = mapped_column(String(20), default="all")
    audience_label: Mapped[str] = mapped_column(String(160), default="")
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    seq: Mapped[int | None] = mapped_column(Integer, nullable=True)  # the id apps see; set when it becomes visible
    recipient_count: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("staff_users.id"), nullable=True)
    # phone push: set when the push was sent (claimed), and how many phones Expo accepted it for
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    push_count: Mapped[int] = mapped_column(Integer, default=0)
    # optional action button: https:// link, or mydairy://<screen> for a screen in the app
    cta_label_en: Mapped[str] = mapped_column(String(40), default="")
    cta_label_mr: Mapped[str] = mapped_column(String(40), default="")
    cta_url: Mapped[str] = mapped_column(String(500), default="")
    __table_args__ = (
        CheckConstraint("category in ('announcement','update','subscription','alert','offer')", name="ck_notification_category"),
        Index("uq_notifications_seq", "seq", unique=True),
    )


class NotificationTarget(Base):
    __tablename__ = "notification_targets"
    notification_id: Mapped[int] = mapped_column(ForeignKey("notifications.id"), primary_key=True)
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"), primary_key=True, index=True)


class PushToken(Base):
    """A phone's Expo push token. One row per phone; it follows whoever signed in on that phone last."""
    __tablename__ = "push_tokens"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token: Mapped[str] = mapped_column(String(200), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    platform: Mapped[str] = mapped_column(String(10), default="android")
    lang: Mapped[str] = mapped_column(String(5), default="en")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # notification categories the owner turned off on this phone, comma separated (alerts cannot be turned off)
    muted: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Media(Base):
    """Small images (ad banners), served publicly at /api/v1/media/{id}; ids are random."""
    __tablename__ = "media"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    content_type: Mapped[str] = mapped_column(String(30))
    data: Mapped[bytes] = mapped_column(LargeBinary)
    size: Mapped[int] = mapped_column(Integer)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("staff_users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------- company back office: plans, subscriptions, payments ----------
PLAN_FEATURES = ("bills", "cattle_feed", "analytics")  # milk collection and the customer ledger are in every plan
SUB_CYCLES = ("trial", "monthly", "yearly")
PAYMENT_METHODS = ("upi", "cash", "bank", "card")
PAYMENT_STATUSES = ("pending", "paid", "failed", "refunded")
PAYMENT_SOURCES = ("manual", "cashfree")
STAFF_ROLES = ("super_admin", "finance", "support")


class StaffUser(Base):
    """Company office staff who sign in to the admin panel (not dairy users)."""
    __tablename__ = "staff_users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(160), unique=True)  # stored lower-case
    name: Mapped[str] = mapped_column(String(120), default="")
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (CheckConstraint("role in ('super_admin','finance','support')", name="ck_staff_role"),)


class Plan(Base):
    """A subscription plan. NULL max_* = unlimited. Prices are list prices; each payment keeps its own amount."""
    __tablename__ = "plans"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(40), unique=True)
    name_en: Mapped[str] = mapped_column(String(60))
    name_mr: Mapped[str] = mapped_column(String(60), default="")
    description_en: Mapped[str] = mapped_column(String(300), default="")
    description_mr: Mapped[str] = mapped_column(String(300), default="")
    color: Mapped[str] = mapped_column(String(9), default="")
    price_monthly_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    price_yearly_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    trial_days: Mapped[int] = mapped_column(Integer, default=0)
    grace_days: Mapped[int] = mapped_column(Integer, default=7)
    max_collectors: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_customers: Mapped[int | None] = mapped_column(Integer, nullable=True)
    features: Mapped[str] = mapped_column(Text, default="[]")  # JSON list of PLAN_FEATURES keys
    visible: Mapped[bool] = mapped_column(Boolean, default=True)
    is_default_trial: Mapped[bool] = mapped_column(Boolean, default=False)  # the plan a new dairy starts on
    sort: Mapped[int] = mapped_column(Integer, default=0)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (
        CheckConstraint("price_monthly_paise >= 0 and price_yearly_paise >= 0", name="ck_plan_prices"),
        CheckConstraint("trial_days between 0 and 90", name="ck_plan_trial_days"),
        CheckConstraint("grace_days between 0 and 30", name="ck_plan_grace_days"),
        CheckConstraint("(max_collectors is null or max_collectors >= 0) and (max_customers is null or max_customers >= 0)",
                        name="ck_plan_limits"),
        Index("uq_one_default_trial_plan", "is_default_trial", unique=True,
              sqlite_where=text("is_default_trial"), postgresql_where=text("is_default_trial")),
    )


class Subscription(Base):
    """A dairy's current plan and paid-up period (one row per dairy). Status is worked out from the dates."""
    __tablename__ = "subscriptions"
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"), primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"), index=True)
    next_plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id", name="fk_subscriptions_next_plan"), nullable=True)
    cycle: Mapped[str] = mapped_column(String(10), default="trial")
    starts_on: Mapped[date] = mapped_column(Date)
    ends_on: Mapped[date] = mapped_column(Date)  # last day of service (India date), inclusive
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    suspend_reason: Mapped[str] = mapped_column(String(300), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (
        CheckConstraint("cycle in ('trial','monthly','yearly')", name="ck_subscription_cycle"),
        Index("ix_subscriptions_ends_on", "ends_on"),
    )


class Payment(Base):
    """Money a dairy paid the company for a plan period. Recorded by staff (manual) or later by a payment gateway."""
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    receipt_no: Mapped[str] = mapped_column(String(30), unique=True)
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"), index=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"))
    plan_name: Mapped[str] = mapped_column(String(60))  # as it was when paid
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    months: Mapped[int] = mapped_column(Integer)
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    method: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(10), default="pending")
    source: Mapped[str] = mapped_column(String(10), default="manual")
    reference: Mapped[str] = mapped_column(String(60), default="")  # UTR / cheque / gateway payment id
    note: Mapped[str] = mapped_column(String(500), default="")
    gateway_order_id: Mapped[str | None] = mapped_column(String(80), unique=True, nullable=True)
    gateway_payload: Mapped[str] = mapped_column(Text, default="")
    recorded_by: Mapped[int | None] = mapped_column(ForeignKey("staff_users.id"), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (
        CheckConstraint("amount_paise > 0", name="ck_payment_amount"),
        CheckConstraint("months between 1 and 36", name="ck_payment_months"),
        CheckConstraint("period_end >= period_start", name="ck_payment_period"),
        CheckConstraint("method in ('upi','cash','bank','card')", name="ck_payment_method"),
        CheckConstraint("status in ('pending','paid','failed','refunded')", name="ck_payment_status"),
        CheckConstraint("source in ('manual','cashfree')", name="ck_payment_source"),
        Index("ix_payments_created", "created_at"),
    )


class SubscriptionEvent(Base):
    """Append-only history of a dairy's subscription (trial started, payment applied, plan changed, suspended...)."""
    __tablename__ = "subscription_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dairy_id: Mapped[int] = mapped_column(ForeignKey("dairies.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    details: Mapped[str] = mapped_column(Text, default="{}")  # JSON
    staff_id: Mapped[int | None] = mapped_column(ForeignKey("staff_users.id"), nullable=True)
    payment_id: Mapped[int | None] = mapped_column(ForeignKey("payments.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CompanySettings(Base):
    """Single row (id 1): company details shown on receipts and in the app's renewal screen."""
    __tablename__ = "company_settings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_name: Mapped[str] = mapped_column(String(160), default="")
    support_phone: Mapped[str] = mapped_column(String(20), default="")
    support_email: Mapped[str] = mapped_column(String(160), default="")
    address: Mapped[str] = mapped_column(String(300), default="")
    upi_id: Mapped[str] = mapped_column(String(80), default="")
    gstin: Mapped[str] = mapped_column(String(15), default="")
    receipt_prefix: Mapped[str] = mapped_column(String(20), default="MD-")
    next_receipt_no: Mapped[int] = mapped_column(BigInteger, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class StaffSession(Base):
    """Admin panel sign-in. The panel holds the random token; only its SHA-256 is stored."""
    __tablename__ = "staff_sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    staff_id: Mapped[int] = mapped_column(ForeignKey("staff_users.id"), index=True)
    digest: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    ip: Mapped[str] = mapped_column(String(45), default="")
    user_agent: Mapped[str] = mapped_column(String(200), default="")
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AuditLog(Base):
    """Activity log of the admin panel: who changed what, for which dairy, from where."""
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    staff_id: Mapped[int | None] = mapped_column(ForeignKey("staff_users.id"), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(40))
    dairy_id: Mapped[int | None] = mapped_column(ForeignKey("dairies.id"), nullable=True, index=True)
    target_type: Mapped[str] = mapped_column(String(20), default="")
    target_id: Mapped[str] = mapped_column(String(40), default="")
    summary: Mapped[str] = mapped_column(String(300), default="")
    details: Mapped[str] = mapped_column(Text, default="{}")
    ip: Mapped[str] = mapped_column(String(45), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
