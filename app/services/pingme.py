"""PingMe inside DUMBBEL — check-in-gated 1-to-1 gym messaging.

Core rules:
  * Automatic on check-in: any active member who checks in at a gym is automatically eligible for PingMe
    at that gym for the gym's session window (`avg_session_min`, default 75 min), unless they set
    `pingme_visible = False` (hide/opt out).
  * Strict check-in gate:
      - Only a currently checked-in, visible member can view the gym's live floor or open/send DMs.
      - Both sender and recipient must be currently checked in at the SAME gym and visible to exchange messages.
      - Once either session expires, sending locks immediately; past threads remain read-only until next check-in.
  * Privacy: phone numbers, emails, dues, and membership financials are NEVER returned by PingMe.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from fastapi import WebSocket
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import (
    Checkin,
    Gym,
    GymMember,
    PingMeBlock,
    PingMeMessage,
    PingMeThread,
    User,
)
from app.services import storage
from app.services.core import gym_settings
from app.utils import iso, utcnow

log = logging.getLogger("dumbbel.pingme")

DEFAULT_SESSION_MIN = 75
MAX_MESSAGE_LEN = 2000
PREVIEW_LEN = 120


# ---------------- Real-time WebSocket Hub ----------------
class PingMeHub:
    """In-memory WebSocket connection registry keyed by user_id."""

    def __init__(self) -> None:
        self._conns: dict[str, set[WebSocket]] = defaultdict(set)
        self._loop: asyncio.AbstractEventLoop | None = None

    def connect(self, user_id: str, ws: WebSocket) -> None:
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        self._conns[user_id].add(ws)

    def disconnect(self, user_id: str, ws: WebSocket) -> None:
        bucket = self._conns.get(user_id)
        if not bucket:
            return
        bucket.discard(ws)
        if not bucket:
            self._conns.pop(user_id, None)

    def is_online(self, user_id: str) -> bool:
        return bool(self._conns.get(user_id))

    async def send(self, user_id: str, event: dict[str, Any]) -> int:
        conns = list(self._conns.get(user_id) or ())
        if not conns:
            return 0
        sent = 0
        dead: list[WebSocket] = []
        for ws in conns:
            try:
                await ws.send_json(event)
                sent += 1
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(user_id, ws)
        return sent

    def push_sync(self, user_id: str, event: dict[str, Any]) -> None:
        """Fire-and-forget broadcast from sync FastAPI route handlers."""
        if not self._conns.get(user_id) or not self._loop or self._loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(self.send(user_id, event), self._loop)
        except Exception as e:
            log.debug("pingme ws push failed for %s: %s", user_id, e)


hub = PingMeHub()


# ---------------- Presence & Session helpers ----------------
@dataclass
class ActiveSession:
    gym: Gym
    member: GymMember
    checked_in_at: datetime
    until: datetime

    @property
    def remaining_sec(self) -> int:
        return max(0, int((self.until - utcnow()).total_seconds()))


def session_minutes(gym: Gym) -> int:
    try:
        return max(1, int(gym_settings(gym).get("avg_session_min") or DEFAULT_SESSION_MIN))
    except Exception:
        return DEFAULT_SESSION_MIN


def gym_pingme_enabled(gym: Gym) -> bool:
    return gym.status == "active" and bool(gym_settings(gym).get("pingme_enabled", True))


def blocked_user_ids(db: Session, user_id: str) -> set[str]:
    """Users that `user_id` blocked OR who blocked `user_id` (mutual isolation)."""
    rows = db.execute(
        select(PingMeBlock.blocker_user_id, PingMeBlock.blocked_user_id).where(
            or_(PingMeBlock.blocker_user_id == user_id, PingMeBlock.blocked_user_id == user_id)
        )
    ).all()
    out: set[str] = set()
    for a, b in rows:
        out.add(b if a == user_id else a)
    return out


def is_blocked_between(db: Session, user_a_id: str, user_b_id: str) -> bool:
    return bool(
        db.scalar(
            select(PingMeBlock.id).where(
                or_(
                    (PingMeBlock.blocker_user_id == user_a_id) & (PingMeBlock.blocked_user_id == user_b_id),
                    (PingMeBlock.blocker_user_id == user_b_id) & (PingMeBlock.blocked_user_id == user_a_id),
                )
            ).limit(1)
        )
    )


def active_session_for_member(db: Session, member: GymMember, gym: Gym, now: datetime | None = None) -> ActiveSession | None:
    if not member or not gym or member.gym_id != gym.id or member.status != "active" or member.claim_disputed_at:
        return None
    now = now or utcnow()
    mins = session_minutes(gym)
    cutoff = now - timedelta(minutes=mins)
    latest = db.scalar(
        select(Checkin.at)
        .where(
            Checkin.gym_id == gym.id,
            Checkin.member_id == member.id,
            Checkin.result == "success",
            Checkin.at >= cutoff,
        )
        .order_by(Checkin.at.desc())
        .limit(1)
    )
    if not latest:
        return None
    until = latest + timedelta(minutes=mins)
    if until <= now:
        return None
    return ActiveSession(gym=gym, member=member, checked_in_at=latest, until=until)


def active_session_for_user(
    db: Session, user: User, gym_id: str | None = None, now: datetime | None = None
) -> ActiveSession | None:
    """Return the user's most recent active check-in session (optionally restricted to one gym)."""
    now = now or utcnow()
    q = select(GymMember).where(
        GymMember.user_id == user.id,
        GymMember.status == "active",
        GymMember.claim_disputed_at.is_(None),
    )
    if gym_id:
        q = q.where(GymMember.gym_id == gym_id)
    members = list(db.scalars(q).all())
    if not members:
        return None
    gyms = {g.id: g for g in db.scalars(select(Gym).where(Gym.id.in_([m.gym_id for m in members])))}
    best: ActiveSession | None = None
    for m in members:
        g = gyms.get(m.gym_id)
        if not g:
            continue
        sess = active_session_for_member(db, m, g, now=now)
        if sess and (best is None or sess.checked_in_at > best.checked_in_at):
            best = sess
    return best


def present_members_in_gym(
    db: Session,
    gym: Gym,
    *,
    exclude_user_id: str | None = None,
    blocked_ids: set[str] | None = None,
    now: datetime | None = None,
) -> list[tuple[GymMember, User, datetime, datetime]]:
    """All currently checked-in, visible, non-blocked members at `gym`, ordered by latest check-in first."""
    now = now or utcnow()
    mins = session_minutes(gym)
    cutoff = now - timedelta(minutes=mins)
    rows = db.execute(
        select(Checkin.member_id, func.max(Checkin.at).label("last_at"))
        .where(
            Checkin.gym_id == gym.id,
            Checkin.result == "success",
            Checkin.member_id.is_not(None),
            Checkin.at >= cutoff,
        )
        .group_by(Checkin.member_id)
    ).all()
    if not rows:
        return []
    last_by_mid = {mid: at for mid, at in rows if at and (at + timedelta(minutes=mins)) > now}
    if not last_by_mid:
        return []
    members = list(
        db.scalars(
            select(GymMember).where(
                GymMember.id.in_(list(last_by_mid.keys())),
                GymMember.gym_id == gym.id,
                GymMember.status == "active",
                GymMember.claim_disputed_at.is_(None),
            )
        ).all()
    )
    if not members:
        return []
    users = {
        u.id: u
        for u in db.scalars(
            select(User).where(
                User.id.in_([m.user_id for m in members]),
                User.deleted_at.is_(None),
                User.pingme_visible.is_(True),
            )
        )
    }
    blocked = blocked_ids or set()
    out: list[tuple[GymMember, User, datetime, datetime]] = []
    for m in members:
        if exclude_user_id and m.user_id == exclude_user_id:
            continue
        if m.user_id in blocked:
            continue
        u = users.get(m.user_id)
        if not u:
            continue
        at = last_by_mid[m.id]
        out.append((m, u, at, at + timedelta(minutes=mins)))
    out.sort(key=lambda item: item[2], reverse=True)
    return out


def checkin_pingme_summary(
    db: Session, user: User | None, member: GymMember, gym: Gym, now: datetime | None = None
) -> dict[str, Any]:
    """Lightweight PingMe block embedded in POST /me/checkin success response."""
    now = now or utcnow()
    mins = session_minutes(gym)
    until = now + timedelta(minutes=mins)
    enabled = gym_pingme_enabled(gym)
    visible = bool(user.pingme_visible) if user else True
    people_here = 0
    if enabled and user:
        blocked = blocked_user_ids(db, user.id)
        people_here = len(
            present_members_in_gym(db, gym, exclude_user_id=user.id, blocked_ids=blocked, now=now)
        )
    return {
        "available": enabled,
        "visible": visible,
        "gym_id": gym.id,
        "until": iso(until),
        "remaining_sec": max(0, int((until - now).total_seconds())),
        "people_here": people_here,
    }


# ---------------- Threads & Messaging ----------------
def canonical_pair(member_1_id: str, member_2_id: str) -> tuple[str, str]:
    return (member_1_id, member_2_id) if member_1_id < member_2_id else (member_2_id, member_1_id)


def get_or_create_thread(db: Session, gym_id: str, member_1_id: str, member_2_id: str) -> PingMeThread:
    a, b = canonical_pair(member_1_id, member_2_id)
    th = db.scalar(
        select(PingMeThread).where(
            PingMeThread.gym_id == gym_id,
            PingMeThread.member_a_id == a,
            PingMeThread.member_b_id == b,
        )
    )
    if th:
        return th
    th = PingMeThread(gym_id=gym_id, member_a_id=a, member_b_id=b)
    db.add(th)
    try:
        db.flush()
        return th
    except IntegrityError:
        db.rollback()
        return db.scalar(
            select(PingMeThread).where(
                PingMeThread.gym_id == gym_id,
                PingMeThread.member_a_id == a,
                PingMeThread.member_b_id == b,
            )
        )


def evaluate_thread_access(
    *,
    gym: Gym,
    me_user: User,
    peer_user: User | None,
    peer_member: GymMember | None,
    me_session: ActiveSession | None,
    peer_session: ActiveSession | None,
    blocked: bool,
) -> tuple[bool, str | None]:
    """Single source of truth for whether `me_user` can send a message in this thread right now."""
    if blocked:
        return False, "blocked"
    if not gym_pingme_enabled(gym):
        return False, "gym_disabled"
    if not me_user.pingme_visible:
        return False, "hidden"
    if me_session is None:
        return False, "checkin_required"
    if (
        not peer_user
        or peer_user.deleted_at is not None
        or not peer_user.pingme_visible
        or not peer_member
        or peer_member.status != "active"
        or peer_member.claim_disputed_at is not None
        or peer_session is None
    ):
        return False, "peer_left"
    return True, None


def lock_error_for_reason(reason: str, gym_name: str) -> ApiError:
    if reason == "blocked":
        return ApiError(403, "PINGME_BLOCKED", "You can’t message this member.")
    if reason == "gym_disabled":
        return ApiError(403, "PINGME_DISABLED", f"PingMe messaging is turned off at {gym_name}.")
    if reason == "hidden":
        return ApiError(403, "PINGME_HIDDEN", "Turn on PingMe visibility to chat with people at the gym.")
    if reason == "checkin_required":
        return ApiError(
            403,
            "PINGME_SESSION_EXPIRED",
            f"Your check-in session at {gym_name} has ended. Check in again to continue chatting.",
        )
    return ApiError(
        403,
        "PINGME_PEER_LEFT",
        "This member isn’t checked in at the gym right now. You can chat again when you’re both checked in.",
    )


def thread_unread_count(db: Session, thread: PingMeThread, my_member_id: str) -> int:
    read_at = thread.member_a_read_at if thread.member_a_id == my_member_id else thread.member_b_read_at
    conds = [
        PingMeMessage.thread_id == thread.id,
        PingMeMessage.sender_member_id != my_member_id,
        PingMeMessage.deleted_at.is_(None),
    ]
    if read_at is not None:
        conds.append(PingMeMessage.created_at > read_at)
    return int(db.scalar(select(func.count()).select_from(PingMeMessage).where(*conds)) or 0)


def ser_message(msg: PingMeMessage, my_member_id: str) -> dict[str, Any]:
    deleted = msg.deleted_at is not None
    return {
        "id": msg.id,
        "thread_id": msg.thread_id,
        "sender_member_id": msg.sender_member_id,
        "is_mine": msg.sender_member_id == my_member_id,
        "body": None if deleted else msg.body,
        "deleted": deleted,
        "client_id": msg.client_id,
        "created_at": iso(msg.created_at),
    }


def ser_thread(
    db: Session,
    thread: PingMeThread,
    *,
    gym: Gym,
    me_user: User,
    me_member: GymMember,
    peer_member: GymMember | None,
    peer_user: User | None,
    me_session: ActiveSession | None,
    peer_session: ActiveSession | None,
    blocked: bool,
    unread: int,
) -> dict[str, Any]:
    can_send, lock_reason = evaluate_thread_access(
        gym=gym,
        me_user=me_user,
        peer_user=peer_user,
        peer_member=peer_member,
        me_session=me_session,
        peer_session=peer_session,
        blocked=blocked,
    )
    peer_visible_inside = bool(
        not blocked
        and peer_session is not None
        and peer_user is not None
        and peer_user.deleted_at is None
        and peer_user.pingme_visible
    )
    return {
        "id": thread.id,
        "gym": {"id": gym.id, "name": gym.name, "area": gym.area, "city": gym.city},
        "my_member_id": me_member.id,
        "peer": {
            "member_id": peer_member.id if peer_member else None,
            "name": peer_member.display_name if peer_member else "Former member",
            "photo_url": storage.public_url(peer_user.photo_url) if (peer_user and not blocked) else None,
            "gender": peer_user.gender if (peer_user and not blocked) else None,
            "is_inside": peer_visible_inside,
            "until": iso(peer_session.until) if peer_visible_inside and peer_session else None,
            "is_online": bool(peer_visible_inside and peer_user and hub.is_online(peer_user.id)),
        },
        "can_send": can_send,
        "lock_reason": lock_reason,
        "my_session_until": iso(me_session.until) if me_session else None,
        "last_message_at": iso(thread.last_message_at),
        "last_message_preview": thread.last_message_preview,
        "last_sender_member_id": thread.last_sender_member_id,
        "unread_count": unread,
        "created_at": iso(thread.created_at),
    }


def make_preview(body: str) -> str:
    clean = " ".join(body.split())
    return clean if len(clean) <= PREVIEW_LEN else clean[: PREVIEW_LEN - 1] + "…"
