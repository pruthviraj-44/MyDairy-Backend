"""Phone push notifications through Expo's push service (which delivers through Firebase on Android).

Phones register their Expo push token after sign-in. When a company notification becomes visible (sent now, or a
scheduled one whose time has come), the push worker sends it once to the phones of the users it is for: the same
users who see it in the app's notification list. Each notification is claimed (pushed_at set) before sending, so it is
pushed at most once even with several server processes. A failed send is not retried; the message is still in the
app's list, and the app's background check picks it up.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import urllib.request
from typing import Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import content
from .errors import DomainError
from .schema import Notification, NotificationTarget, PushToken, User, utcnow

log = logging.getLogger("mydairy.push")

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
BATCH = 100  # Expo accepts at most 100 messages per request
CHANNEL = "announcements"  # Android notification channel the app creates
# categories a phone may turn off for phone notifications; alerts always come through
MUTABLE = ("announcement", "update", "subscription", "offer")
TOKEN_RE = re.compile(r"^(ExponentPushToken|ExpoPushToken)\[[A-Za-z0-9_\-]{10,180}\]$")

Sender = Callable[[list[dict]], list[dict]]  # messages -> one ticket per message, in order


def expo_sender(messages: list[dict]) -> list[dict]:
    req = urllib.request.Request(EXPO_PUSH_URL, data=json.dumps(messages).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read()).get("data") or []


# ---------- phones ----------
def register(s: Session, user: User, data: dict) -> dict:
    token = str(data.get("token") or "").strip()
    if not TOKEN_RE.match(token):
        raise DomainError("invalid_push_token", "Not an Expo push token", 422)
    platform = data.get("platform") if data.get("platform") in ("android", "ios") else "android"
    lang = data.get("lang") if data.get("lang") in ("en", "mr") else "en"
    muted = data.get("muted") or []
    muted = ",".join(c for c in MUTABLE if isinstance(muted, list) and c in muted)
    row = s.scalar(select(PushToken).where(PushToken.token == token))
    if not row:
        row = PushToken(token=token, created_at=utcnow())
        s.add(row)
    # a phone belongs to whoever signed in on it last
    row.user_id, row.platform, row.lang, row.active, row.updated_at = user.id, platform, lang, True, utcnow()
    if "muted" in data:  # older apps do not send it: keep what the phone chose before
        row.muted = muted
    s.commit()
    return {"ok": True}


def unregister(s: Session, user: User, token: str) -> dict:
    s.execute(update(PushToken).where(PushToken.token == str(token or ""), PushToken.user_id == user.id).values(active=False))
    s.commit()
    return {"ok": True}


# ---------- sending ----------
def _tokens_for(s: Session, n: Notification) -> list[PushToken]:
    """Phones of active users who see this notification (same rule as content.content_for)."""
    q = select(PushToken).join(User, User.id == PushToken.user_id).where(
        PushToken.active.is_(True), User.active.is_(True), User.dairy_id.is_not(None))
    if n.audience == "all":
        if n.dairy_id is not None:
            q = q.where(User.dairy_id == n.dairy_id)
    else:
        q = q.where(User.dairy_id.in_(select(NotificationTarget.dairy_id).where(NotificationTarget.notification_id == n.id)))
    # the owner may turn categories off per phone; the notice still reaches the app's list
    return [t for t in s.scalars(q).all() if n.category not in (t.muted or "").split(",")]


def _message(n: Notification, t: PushToken) -> dict:
    mr = t.lang == "mr"
    title = (mr and n.title_mr) or n.title_en
    body = (mr and n.body_mr) or n.body_en
    msg = {"to": t.token, "title": title, "sound": "default", "priority": "high", "channelId": CHANNEL,
           "data": {"type": "notification", "id": n.seq}}
    if body:
        msg["body"] = body
    return msg


def deliver_due(sf: Callable[[], Session], sender: Sender = expo_sender) -> int:
    """Releases due notifications and pushes each new one once. Returns how many notifications were pushed."""
    with sf() as s:
        content.release_due(s)
        ids = s.scalars(select(Notification.id).where(Notification.seq.is_not(None), Notification.pushed_at.is_(None))
                        .order_by(Notification.seq)).all()
    done = 0
    for note_id in ids:
        with sf() as s:
            claimed = s.execute(update(Notification).where(Notification.id == note_id, Notification.pushed_at.is_(None))
                                .values(pushed_at=utcnow())).rowcount
            s.commit()
            if not claimed:
                continue  # another process took it
            n = s.get(Notification, note_id)
            if n.is_sample:
                continue
            tokens = _tokens_for(s, n)
            accepted, dead = 0, []
            for i in range(0, len(tokens), BATCH):
                chunk = tokens[i:i + BATCH]
                try:
                    tickets = sender([_message(n, t) for t in chunk])
                except Exception as e:  # network or Expo outage: the app's background check still finds it
                    log.warning("push of notification %s failed: %s", n.id, e)
                    continue
                for t, ticket in zip(chunk, tickets):
                    if ticket.get("status") == "ok":
                        accepted += 1
                    elif (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
                        dead.append(t.id)  # app uninstalled or notifications turned off
            if dead:
                s.execute(update(PushToken).where(PushToken.id.in_(dead)).values(active=False))
            n.push_count = accepted
            s.commit()
            done += 1
            log.info("pushed notification %s to %s of %s phones", n.id, accepted, len(tokens))
    return done


class PushWorker:
    """Background thread: pushes new notifications every `interval` seconds, or at once after wake()."""

    def __init__(self, sf: Callable[[], Session], sender: Sender = expo_sender, interval: float = 30):
        self.sf, self.sender, self.interval = sf, sender, interval
        self._wake, self._stop = threading.Event(), threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="push-worker", daemon=True)
            self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                deliver_due(self.sf, self.sender)
            except Exception:
                log.exception("push worker run failed")
            self._wake.wait(self.interval)
            self._wake.clear()
