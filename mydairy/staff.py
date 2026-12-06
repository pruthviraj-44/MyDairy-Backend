"""Company office staff: admin panel sign-in, roles, and the activity log.

Sign-in gives the panel a random session token that it sends as `Authorization: Bearer <token>`; the server stores only
its SHA-256. Bearer tokens (not cookies) because the panel and the API are on different sites (Cloudflare and Render).

Create the first super admin on the server:  python -m mydairy.staff create --email you@example.com --name "Your Name"
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .config import Settings
from .errors import DomainError
from .schema import STAFF_ROLES, AuditLog, StaffSession, StaffUser, utcnow

# ---------- roles ----------
S_VIEW = "view"
S_PAYMENTS = "payments.manage"            # record payments, mark paid / failed / refunded
S_SUBSCRIPTIONS = "subscriptions.manage"  # change plan, extend, suspend
S_DAIRY_USERS = "dairy_users.manage"      # add / deactivate a dairy's collectors
S_PLANS = "plans.manage"
S_CONTENT = "content.manage"              # ads and notifications
S_STAFF = "staff.manage"
S_SETTINGS = "settings.manage"

_FINANCE = frozenset({S_VIEW, S_PAYMENTS, S_SUBSCRIPTIONS, S_DAIRY_USERS})
STAFF_PERMISSIONS: dict[str, frozenset[str]] = {
    "super_admin": _FINANCE | {S_PLANS, S_CONTENT, S_STAFF, S_SETTINGS},
    "finance": _FINANCE,
    "support": frozenset({S_VIEW}),
}

MIN_PASSWORD = 10
MAX_FAILED = 5
LOCK_MINUTES = 15
IP_FAILURES_PER_15MIN = 30


# ---------- passwords (scrypt, standard library) ----------
_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${_N}${_R}${_P}${b64(salt)}${b64(h)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, h = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(got, base64.b64decode(h))
    except (ValueError, TypeError):
        return False


_DUMMY_HASH = hash_password(secrets.token_hex(8))  # same work for unknown emails, so timing does not reveal accounts


def _check_new_password(password: str, email: str) -> str:
    password = password or ""
    if len(password) < MIN_PASSWORD:
        raise DomainError("weak_password", f"Use at least {MIN_PASSWORD} characters", 422)
    if len(password) > 200:
        raise DomainError("too_long", "Password is too long", 422)
    if password.lower() == email.lower() or password.lower() in ("password123", "mydairy1234", "1234567890"):
        raise DomainError("weak_password", "Choose a harder password", 422)
    return password


def _email(v) -> str:
    e = str(v or "").strip().lower()
    if len(e) > 160 or "@" not in e or e.startswith("@") or e.endswith("@") or " " in e:
        raise DomainError("invalid_email", "Enter a valid email address", 422)
    return e


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def staff_dict(u: StaffUser) -> dict:
    return {"id": u.id, "email": u.email, "name": u.name, "role": u.role, "active": u.active,
            "must_change_password": u.must_change_password, "permissions": sorted(STAFF_PERMISSIONS.get(u.role, ())),
            "last_login_at": u.last_login_at.isoformat() + "Z" if u.last_login_at else None,
            "created_at": u.created_at.isoformat() + "Z" if u.created_at else None}


class _IpLimiter:
    """Failed sign-ins per IP in the last 15 minutes (in memory; the per-account lock is the main protection)."""

    def __init__(self, limit: int):
        self.limit, self.hits, self.lock = limit, defaultdict(deque), threading.Lock()

    def blocked(self, ip: str) -> bool:
        with self.lock:
            q, cutoff = self.hits[ip], time.monotonic() - 900
            while q and q[0] < cutoff:
                q.popleft()
            return len(q) >= self.limit

    def fail(self, ip: str) -> None:
        with self.lock:
            self.hits[ip].append(time.monotonic())


class StaffService:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self.ip_limiter = _IpLimiter(IP_FAILURES_PER_15MIN)

    # ---------- sign-in ----------
    def login(self, s: Session, email: str, password: str, ip: str = "", user_agent: str = "") -> dict:
        bad = DomainError("invalid_login", "Email or password is incorrect", 401)
        if self.ip_limiter.blocked(ip):
            raise DomainError("too_many_attempts", "Too many attempts. Try again in 15 minutes.", 429)
        u = s.scalar(select(StaffUser).where(StaffUser.email == str(email or "").strip().lower()))
        ok = verify_password(password or "", u.password_hash if u else _DUMMY_HASH)
        now = utcnow()
        if u and u.locked_until and u.locked_until > now:
            raise DomainError("account_locked", "Too many wrong passwords. Try again in 15 minutes.", 429)
        if not u or not ok:
            self.ip_limiter.fail(ip)
            if u:
                u.failed_logins += 1
                if u.failed_logins >= MAX_FAILED:
                    u.failed_logins, u.locked_until = 0, now + timedelta(minutes=LOCK_MINUTES)
                    audit(s, u, "staff.locked", summary="Locked after wrong passwords", ip=ip)
                s.commit()
            raise bad
        if not u.active:
            raise DomainError("account_disabled", "This staff account is disabled", 403)
        token = secrets.token_urlsafe(32)
        s.add(StaffSession(staff_id=u.id, digest=_digest(token), created_at=now, last_seen_at=now,
                           expires_at=now + timedelta(days=self.cfg.staff_session_days), ip=ip[:45], user_agent=(user_agent or "")[:200]))
        u.failed_logins, u.locked_until, u.last_login_at = 0, None, now
        audit(s, u, "staff.login", ip=ip)
        s.commit()
        return {"token": token, "staff": staff_dict(u), "idle_hours": self.cfg.staff_idle_hours}

    def session_staff(self, s: Session, token: str) -> tuple[StaffUser, StaffSession]:
        expired = DomainError("unauthorized", "Please sign in again", 401)
        sess = s.scalar(select(StaffSession).where(StaffSession.digest == _digest(token or "")))
        now = utcnow()
        if (not sess or sess.revoked_at is not None or sess.expires_at <= now
                or sess.last_seen_at + timedelta(hours=self.cfg.staff_idle_hours) <= now):
            raise expired
        u = s.get(StaffUser, sess.staff_id)
        if not u or not u.active:
            raise expired
        if now - sess.last_seen_at > timedelta(minutes=1):
            sess.last_seen_at = now
            s.commit()
        return u, sess

    def logout(self, s: Session, sess: StaffSession) -> None:
        sess.revoked_at = utcnow()
        s.commit()

    def change_password(self, s: Session, u: StaffUser, sess: StaffSession, current: str, new: str, ip: str = "") -> dict:
        if not verify_password(current or "", u.password_hash):
            raise DomainError("invalid_login", "Current password is incorrect", 401)
        if verify_password(new or "", u.password_hash):
            raise DomainError("same_password", "Choose a new password, not the current one", 422)
        u.password_hash, u.must_change_password = hash_password(_check_new_password(new, u.email)), False
        _revoke(s, u.id, keep=sess.id)  # other browsers are signed out
        audit(s, u, "staff.password_changed", ip=ip)
        s.commit()
        return staff_dict(u)

    # ---------- staff accounts (super admin) ----------
    def list_staff(self, s: Session) -> dict:
        return {"items": [staff_dict(u) for u in s.scalars(select(StaffUser).order_by(StaffUser.active.desc(), StaffUser.name)).all()]}

    def create_staff(self, s: Session, by: StaffUser | None, data: dict, ip: str = "") -> StaffUser:
        email = _email(data.get("email"))
        if s.scalar(select(StaffUser.id).where(StaffUser.email == email)):
            raise DomainError("email_taken", "A staff account with this email already exists", 409)
        role = data.get("role")
        if role not in STAFF_ROLES:
            raise DomainError("invalid_role", "Role must be super_admin, finance or support", 422)
        name = str(data.get("name") or "").strip()
        if not name or len(name) > 120:
            raise DomainError("required", "Name is required", 422)
        u = StaffUser(email=email, name=name, role=role, active=True, must_change_password=True, failed_logins=0,
                      password_hash=hash_password(_check_new_password(data.get("password"), email)))
        s.add(u)
        s.flush()
        audit(s, by, "staff.created", target=("staff", u.id), summary=f"Added {role.replace('_', ' ')} {email}", ip=ip)
        return u

    def update_staff(self, s: Session, by: StaffUser, staff_id: int, data: dict, ip: str = "") -> StaffUser:
        u = s.get(StaffUser, staff_id)
        if not u:
            raise DomainError("staff_not_found", "Staff account not found", 404)
        changes = {}
        if "name" in data:
            name = str(data["name"] or "").strip()
            if not name or len(name) > 120:
                raise DomainError("required", "Name is required", 422)
            changes["name"], u.name = name, name
        new_role = data.get("role", u.role)
        if new_role not in STAFF_ROLES:
            raise DomainError("invalid_role", "Role must be super_admin, finance or support", 422)
        new_active = bool(data.get("active", u.active))
        if u.role == "super_admin" and (new_role != "super_admin" or not new_active) and self._super_admins(s) <= 1:
            raise DomainError("last_super_admin", "Keep at least one active super admin", 409)
        if new_role != u.role:
            changes["role"], u.role = new_role, new_role
        if new_active != u.active:
            changes["active"], u.active = new_active, new_active
            if not new_active:
                _revoke(s, u.id)
        if "password" in data:  # reset by a super admin: a temporary password, changed at next sign-in
            u.password_hash, u.must_change_password = hash_password(_check_new_password(data["password"], u.email)), True
            u.failed_logins, u.locked_until = 0, None
            _revoke(s, u.id)
            changes["password"] = "reset"
        if changes:
            audit(s, by, "staff.updated", target=("staff", u.id), summary=f"Updated {u.email}: {', '.join(changes)}",
                  details={k: v for k, v in changes.items() if k != "password"}, ip=ip)
        s.flush()
        return u

    @staticmethod
    def _super_admins(s: Session) -> int:
        return s.scalar(select(func.count()).select_from(StaffUser).where(StaffUser.role == "super_admin", StaffUser.active.is_(True)))


def _revoke(s: Session, staff_id: int, keep: str | None = None) -> None:
    cond = [StaffSession.staff_id == staff_id, StaffSession.revoked_at.is_(None)]
    if keep:
        cond.append(StaffSession.id != keep)
    s.execute(update(StaffSession).where(*cond).values(revoked_at=utcnow()))


def can(u: StaffUser, permission: str) -> bool:
    return permission in STAFF_PERMISSIONS.get(u.role, frozenset())


def need(u: StaffUser, permission: str) -> None:
    if not can(u, permission):
        raise DomainError("forbidden", "Your staff role cannot do this", 403)


# ---------- activity log ----------
def audit(s: Session, by: StaffUser | None, action: str, dairy_id: int | None = None, target: tuple[str, object] | None = None,
          summary: str = "", details: dict | None = None, ip: str = "") -> None:
    s.add(AuditLog(staff_id=by.id if by else None, action=action[:40], dairy_id=dairy_id,
                   target_type=target[0][:20] if target else "", target_id=str(target[1])[:40] if target else "",
                   summary=summary[:300], details=json.dumps(details or {}, default=str), ip=(ip or "")[:45]))


def audit_dict(a: AuditLog, staff_name: str = "", dairy_name: str = "") -> dict:
    return {"id": a.id, "at": a.created_at.isoformat() + "Z", "staff_id": a.staff_id, "staff_name": staff_name, "action": a.action,
            "dairy_id": a.dairy_id, "dairy_name": dairy_name, "target_type": a.target_type, "target_id": a.target_id,
            "summary": a.summary, "details": json.loads(a.details or "{}"), "ip": a.ip}


# ---------- command line: first super admin ----------
def _cli(argv: list[str] | None = None) -> int:
    import argparse
    import getpass
    import sys

    from .config import load_settings
    from .db import make_engine, make_session_factory, run_migrations

    ap = argparse.ArgumentParser(prog="python -m mydairy.staff", description="Manage admin panel staff accounts")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="create a staff account (asks for a temporary password)")
    c.add_argument("--email", required=True)
    c.add_argument("--name", required=True)
    c.add_argument("--role", default="super_admin", choices=STAFF_ROLES)
    c.add_argument("--password-stdin", action="store_true", help="read the password from standard input")
    args = ap.parse_args(argv)

    cfg = load_settings()
    run_migrations(cfg.database_url)
    password = sys.stdin.readline().rstrip("\n") if args.password_stdin else getpass.getpass("Temporary password: ")
    if not args.password_stdin and getpass.getpass("Repeat it: ") != password:
        print("Passwords do not match", file=sys.stderr)
        return 1
    with make_session_factory(make_engine(cfg.database_url))() as s:
        try:
            u = StaffService(cfg).create_staff(s, None, {"email": args.email, "name": args.name, "role": args.role, "password": password})
            s.commit()
        except DomainError as e:
            print(e.message, file=sys.stderr)
            return 1
    print(f"Created {u.role} {u.email}. They must choose a new password at first sign-in.")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
