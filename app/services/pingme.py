"""PingMe link: the separate PingMe messaging app gets a verified gym identity and live gym presence for members
who opted in, so people training at the same gym can talk without sharing phone numbers (PingMe "Live Floor").

What PingMe receives (and never more):
  * a pseudonymous member ref (HMAC of our user id: stable, not reversible, not our id), name, photo, gender if set,
    and the gyms they hold an active plan at;
  * "checked in at gym X at T, probably inside until T+session" events;
  * never the phone number, payments, dues, health or food data.
Everything is off until PINGME_URL and PINGME_SECRET are set. Members who haven't opted in are never sent, only counted.
See docs/pingme-integration.md for the PingMe side."""
import hashlib
import hmac
import json
import logging
import time
from datetime import timedelta

import httpx
import jwt
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Checkin, Gym, GymMember, Membership, User
from app.utils import iso, today_in, utcnow

log = logging.getLogger("dumbbel.pingme")
TOKEN_MIN = 5          # login tokens are single-hop and short-lived
ISSUER, AUDIENCE = "dumbbel.fit", "pingme"


def enabled() -> bool:
    return bool(settings.pingme_url and settings.pingme_secret)


def member_ref(user_id: str) -> str:
    return hmac.new(settings.pingme_secret.encode(), f"pingme-member:{user_id}".encode(), hashlib.sha256).hexdigest()[:32]


def session_min(gym: Gym) -> int:
    from app.services.core import gym_settings
    try:
        return int(gym_settings(gym).get("avg_session_min") or 75)
    except Exception:
        return 75


def _active_gyms(db: Session, user: User) -> list[Gym]:
    """Gyms where this person has a live (not cancelled, not ended) plan and an active member record."""
    rows = db.execute(select(Gym, Membership.end_date).join(GymMember, GymMember.gym_id == Gym.id)
                      .join(Membership, Membership.member_id == GymMember.id)
                      .where(GymMember.user_id == user.id, GymMember.status == "active", Gym.status == "active",
                             Gym.is_test.is_(False), Membership.state != "cancelled")).all()
    out = {}
    for g, end in rows:
        if end is not None and end >= today_in(g.timezone):
            out[g.id] = g
    return list(out.values())


def inside_now(db: Session, user: User) -> tuple[Gym, object] | None:
    """The gym this person checked in at within its usual session length, with the check-in time."""
    since = utcnow() - timedelta(minutes=240)
    row = db.execute(select(Checkin.gym_id, Checkin.at).join(GymMember, GymMember.id == Checkin.member_id)
                     .where(GymMember.user_id == user.id, Checkin.result == "success", Checkin.at >= since)
                     .order_by(Checkin.at.desc()).limit(1)).first()
    if not row:
        return None
    g = db.get(Gym, row[0])
    if not g or utcnow() - _aware(row[1]) > timedelta(minutes=session_min(g)):
        return None
    return g, row[1]


def _aware(dt):
    from datetime import timezone
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def count_inside(db: Session, gym: Gym) -> int:
    """Everyone inside right now (a number only: it includes people who never opted in)."""
    since = utcnow() - timedelta(minutes=session_min(gym))
    return int(db.scalar(select(func.count(func.distinct(Checkin.member_id))).where(
        Checkin.gym_id == gym.id, Checkin.result == "success", Checkin.at >= since)) or 0)


def _gym_card(g: Gym) -> dict:
    return {"id": g.id, "name": g.name, "city": g.city, "area": getattr(g, "area", None)}


def login_token(db: Session, user: User, to: str | None = None, gym_id: str | None = None) -> str:
    from app.services.storage import public_url
    now = int(time.time())
    here = inside_now(db, user)
    claims = {"iss": ISSUER, "aud": AUDIENCE, "iat": now, "exp": now + TOKEN_MIN * 60, "sub": member_ref(user.id),
              "name": (user.name or "").strip() or "Member", "photo": public_url(user.photo_url) if user.photo_url else None,
              "gender": user.gender, "verified": True,
              "gyms": [_gym_card(g) for g in _active_gyms(db, user)],
              "inside": {"gym": _gym_card(here[0]), "since": iso(here[1]),
                         "until": iso(_aware(here[1]) + timedelta(minutes=session_min(here[0])))} if here else None,
              "to": to, "gym_id": gym_id}
    return jwt.encode(claims, settings.pingme_secret, algorithm="HS256")


def login_url(db: Session, user: User, to: str | None = None, gym_id: str | None = None) -> str:
    return f"{settings.pingme_url.rstrip('/')}/sso?token={login_token(db, user, to, gym_id)}"


# ---------------------------------------------------------------- events to PingMe (signed, best effort)
def sign(body: bytes, ts: str) -> str:
    return "sha256=" + hmac.new(settings.pingme_secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()


def _post(event: dict):
    if not (enabled() and settings.pingme_webhook_url):
        return
    body = json.dumps(event, separators=(",", ":")).encode()
    for attempt in range(3):
        ts = str(int(time.time()))
        try:
            r = httpx.post(settings.pingme_webhook_url, content=body, timeout=5,
                           headers={"Content-Type": "application/json", "X-Dumbbel-Timestamp": ts,
                                    "X-Dumbbel-Signature": sign(body, ts)})
            if r.status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1.5 * (attempt + 1))
    log.warning("pingme event %s not delivered", event.get("type"))


def on_checkin(db: Session, member: GymMember, gym: Gym, at) -> None:
    """Called after a successful check-in. Only opted-in members are sent. Never raises."""
    try:
        if not (enabled() and settings.pingme_webhook_url) or gym.is_test:
            return
        user = db.get(User, member.user_id)
        if not user or not user.pingme_opted_in_at:
            return
        ev = {"type": "checkin", "member": member_ref(user.id), "gym": _gym_card(gym), "at": iso(at),
              "until": iso(_aware(at) + timedelta(minutes=session_min(gym)))}
        from app.services.jobs import enqueue
        enqueue("pingme.event", _post, ev)
    except Exception as e:
        log.warning("pingme checkin hook failed: %s", type(e).__name__)


def opted_out(user: User) -> None:
    if enabled() and settings.pingme_webhook_url:
        from app.services.jobs import enqueue
        enqueue("pingme.event", _post, {"type": "opt_out", "member": member_ref(user.id), "at": iso(utcnow())})
