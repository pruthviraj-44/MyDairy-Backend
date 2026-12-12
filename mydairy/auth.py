"""Authentication: phone + OTP, short-lived access JWT, long-lived refresh sessions.

The OTP sender is an abstraction (`OtpSender`). The demo sender delivers nothing and the OTP is
echoed back only while DEMO_MODE is on; swap in a real SMS sender without touching the app.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from datetime import timedelta
from typing import Protocol

import jwt
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .config import Settings
from .errors import DomainError
from .permissions import permissions_for
from .schema import ROLE_ADMIN, OtpChallenge, PushToken, RefreshSession, User, new_id, utcnow

log = logging.getLogger("mydairy.auth")
INDIAN_MOBILE = re.compile(r"^(?:\+?91|0)?([6-9]\d{9})$")


def normalize_phone(phone: str) -> str:
    m = INDIAN_MOBILE.match(re.sub(r"[\s-]", "", phone or ""))
    if not m:
        raise DomainError("invalid_phone", "Enter a valid 10-digit Indian mobile number", 422)
    return "+91" + m.group(1)


class OtpSender(Protocol):
    def send(self, phone: str, otp: str) -> None: ...


class DemoOtpSender:
    """Development only: no SMS leaves the server."""

    def send(self, phone: str, otp: str) -> None:
        log.info("Demo OTP issued for ******%s (not sent by SMS)", phone[-4:])


class AuthService:
    def __init__(self, settings: Settings, sender: OtpSender):
        self.cfg, self.sender = settings, sender

    def _digest(self, value: str) -> str:
        return hmac.new(self.cfg.otp_hmac_secret.encode(), value.encode(), hashlib.sha256).hexdigest()

    # ---- OTP ----
    def request_otp(self, s: Session, phone: str, ip: str = "") -> dict:
        phone = normalize_phone(phone)
        cutoff = utcnow() - timedelta(minutes=15)
        recent = s.scalar(select(func.count()).select_from(OtpChallenge).where(OtpChallenge.phone == phone, OtpChallenge.created_at >= cutoff))
        if recent >= self.cfg.otp_max_requests:
            raise DomainError("otp_rate_limited", "Too many OTP requests. Try again in a few minutes.", 429)
        otp = f"{secrets.randbelow(1_000_000):06d}"
        ch = OtpChallenge(phone=phone, digest=self._digest(otp), ip=ip[:64],
                          expires_at=utcnow() + timedelta(seconds=self.cfg.otp_ttl_seconds))
        s.add(ch)
        s.commit()
        self.sender.send(phone, otp)
        out = {"challenge_id": ch.id, "expires_in": self.cfg.otp_ttl_seconds, "demo": self.cfg.demo_mode}
        if self.cfg.demo_mode:
            out["demo_otp"] = otp
        return out

    def verify_otp(self, s: Session, challenge_id: str, otp: str) -> dict:
        bad = DomainError("otp_invalid", "Incorrect or expired OTP", 400)
        ch = s.get(OtpChallenge, challenge_id)
        if not ch or ch.used or ch.expires_at < utcnow() or ch.attempts >= self.cfg.otp_max_attempts:
            raise bad
        ch.attempts += 1
        if not hmac.compare_digest(ch.digest, self._digest(otp or "")):
            s.commit()
            raise bad
        ch.used = True
        # A number has at most one active account. Rows left by deactivated collectors (or closed unused sign-ups) do not
        # block it; a disabled dairy owner does.
        user = s.scalar(select(User).where(User.phone == ch.phone, User.active.is_(True)))
        if not user and s.scalar(select(User.id).where(User.phone == ch.phone, User.role == ROLE_ADMIN, User.dairy_id.is_not(None))):
            s.commit()
            raise DomainError("account_disabled", "This account has been disabled", 403)
        if not user:
            # This is the Admin app: a new number starts as the (future) Admin of a dairy created during setup.
            user = User(phone=ch.phone)
            s.add(user)
            s.flush()
        # One profile, one session: signing in ends the account's sessions on every other phone (they are told why and
        # keep their unsent entries until signed in again), and that phone stops getting this account's pushes.
        self._end_sessions(s, user.id, "replaced")
        s.execute(update(PushToken).where(PushToken.user_id == user.id).values(active=False))
        return self._issue(s, user)

    # ---- sessions ----
    @staticmethod
    def _end_sessions(s: Session, user_id: int, reason: str) -> None:
        s.execute(update(RefreshSession).where(RefreshSession.user_id == user_id, RefreshSession.revoked.is_(False))
                  .values(revoked=True, revoked_reason=reason))

    @staticmethod
    def _elsewhere() -> DomainError:
        return DomainError("signed_in_elsewhere", "This account was signed in on another phone. Sign in again to use it here.", 401)

    def _access(self, user: User, sid: str) -> str:
        now = utcnow()
        return jwt.encode(
            {"sub": str(user.id), "role": user.role, "type": "access", "iat": now, "exp": now + timedelta(minutes=self.cfg.access_minutes),
             "jti": secrets.token_hex(8), "sid": sid},
            self.cfg.jwt_secret, algorithm="HS256")

    def _tokens(self, user: User, sid: str, refresh: str) -> dict:
        return {"access_token": self._access(user, sid), "refresh_token": refresh, "token_type": "bearer",
                "expires_in": self.cfg.access_minutes * 60, "user": user_dict(user)}

    def _issue(self, s: Session, user: User) -> dict:
        sid = new_id()
        refresh = secrets.token_urlsafe(48)
        s.add(RefreshSession(id=sid, user_id=user.id, digest=self._digest(refresh),
                             expires_at=utcnow() + timedelta(days=self.cfg.refresh_days)))
        s.commit()
        return self._tokens(user, sid, refresh)

    def refresh(self, s: Session, refresh_token: str) -> dict:
        """New access token for the same session. The refresh token is not rotated: a phone whose reply was lost (slow
        server start, weak signal, app closed mid-request) still holds a working token, so it is never signed out for
        that. The session lasts `refresh_days` since the phone last refreshed; it ends earlier only by signing in on
        another phone, signing out, or the account being turned off."""
        bad = DomainError("session_expired", "Session expired. Please sign in again.", 401)
        row = s.scalar(select(RefreshSession).where(RefreshSession.digest == self._digest(refresh_token or "")))
        if not row or row.expires_at < utcnow():
            raise bad
        if row.revoked:
            raise self._elsewhere() if row.revoked_reason == "replaced" else bad
        user = s.get(User, row.user_id)
        if not user or not user.active:
            raise bad
        row.expires_at = utcnow() + timedelta(days=self.cfg.refresh_days)
        s.commit()
        return self._tokens(user, row.id, refresh_token)

    def logout(self, s: Session, refresh_token: str) -> None:
        s.execute(update(RefreshSession).where(RefreshSession.digest == self._digest(refresh_token or ""), RefreshSession.revoked.is_(False))
                  .values(revoked=True, revoked_reason="logout"))
        s.commit()

    def logout_all(self, s: Session, user: User) -> None:
        self._end_sessions(s, user.id, "logout_all")
        s.commit()

    def user_from_access(self, s: Session, token: str) -> User:
        bad = DomainError("unauthorized", "Please sign in again", 401)
        try:
            p = jwt.decode(token, self.cfg.jwt_secret, algorithms=["HS256"])
            if p.get("type") != "access":
                raise bad
            user = s.get(User, int(p["sub"]))
            sid = p.get("sid")
        except (jwt.InvalidTokenError, KeyError, ValueError):
            raise bad
        if not user or not user.active:
            raise bad
        if sid:  # tokens from before sessions were checked carry no sid; they expire within ACCESS_TOKEN_MINUTES
            row = s.get(RefreshSession, str(sid))
            # "rotated" (sessions from before refresh tokens stopped rotating) is fine: still within its lifetime
            if not row or row.user_id != user.id or (row.revoked and row.revoked_reason != "rotated"):
                raise self._elsewhere() if row is not None and row.revoked_reason == "replaced" else bad
        return user


def user_dict(u: User) -> dict:
    return {"id": u.id, "phone": u.phone, "name": u.name, "role": u.role, "dairy_id": u.dairy_id, "language": u.language,
            "setup_complete": u.dairy_id is not None, "permissions": sorted(permissions_for(u.role))}
