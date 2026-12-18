"""PingMe inside DUMBBEL — private 1-to-1 gym messaging with Friend Request → Accept.

Core rules:
  * Gym-scoped discovery: any active member of a gym (with `pingme_visible = True`) can discover
    other active, visible members of their SAME gym — both people currently checked in and all
    other members of that gym.
  * Friend request → Accept before chatting:
      - To start a 1-to-1 chat, a member sends a friend request; once accepted, both can message
        each other 1-to-1 anytime inside PingMe.
      - Unfriending or blocking locks the thread (read-only).
  * Strict privacy: phone numbers, emails, dues, and membership financials are NEVER returned or
    searchable anywhere in PingMe. Members depend solely on PingMe to connect and chat.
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
    PingMeFriend,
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


# ---------------- Presence & Gym Membership helpers ----------------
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


def resolve_user_gym_member(
    db: Session, user: User, gym_id: str | None = None, now: datetime | None = None
) -> tuple[Gym, GymMember] | None:
    """Resolve which gym + GymMember the user is operating in for PingMe.
    Prefers explicit `gym_id`, then currently checked-in gym, then most recent active membership."""
    now = now or utcnow()
    if gym_id:
        m = db.scalar(
            select(GymMember).where(
                GymMember.user_id == user.id,
                GymMember.gym_id == gym_id,
                GymMember.status == "active",
                GymMember.claim_disputed_at.is_(None),
            ).limit(1)
        )
        g = db.get(Gym, gym_id) if m else None
        return (g, m) if (g and m) else None
    sess = active_session_for_user(db, user, now=now)
    if sess:
        return sess.gym, sess.member
    members = list(
        db.scalars(
            select(GymMember)
            .where(
                GymMember.user_id == user.id,
                GymMember.status == "active",
                GymMember.claim_disputed_at.is_(None),
            )
            .order_by(GymMember.created_at.desc())
        ).all()
    )
    if not members:
        return None
    gyms = {g.id: g for g in db.scalars(select(Gym).where(Gym.id.in_([m.gym_id for m in members])))}
    for m in members:
        g = gyms.get(m.gym_id)
        if g and g.status == "active":
            return g, m
    g = gyms.get(members[0].gym_id)
    return (g, members[0]) if g else None


def active_checkin_map(db: Session, gym: Gym, now: datetime | None = None) -> dict[str, tuple[datetime, datetime]]:
    """Map of member_id -> (checked_in_at, until) for everyone currently checked in at `gym`."""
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
    out: dict[str, tuple[datetime, datetime]] = {}
    for mid, at in rows:
        if at and (at + timedelta(minutes=mins)) > now:
            out[mid] = (at, at + timedelta(minutes=mins))
    return out


def present_members_in_gym(
    db: Session,
    gym: Gym,
    *,
    exclude_user_id: str | None = None,
    blocked_ids: set[str] | None = None,
    now: datetime | None = None,
) -> list[tuple[GymMember, User, datetime, datetime]]:
    """Currently checked-in, visible, non-blocked members at `gym`, ordered by latest check-in first."""
    now = now or utcnow()
    cmap = active_checkin_map(db, gym, now=now)
    if not cmap:
        return []
    members = list(
        db.scalars(
            select(GymMember).where(
                GymMember.id.in_(list(cmap.keys())),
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
        at, until = cmap[m.id]
        out.append((m, u, at, until))
    out.sort(key=lambda item: item[2], reverse=True)
    return out


def gym_directory_members(
    db: Session,
    gym: Gym,
    *,
    exclude_user_id: str | None = None,
    blocked_ids: set[str] | None = None,
    q: str | None = None,
    now: datetime | None = None,
    limit: int = 200,
) -> list[tuple[GymMember, User, datetime | None, datetime | None]]:
    """All active, visible, non-blocked members of `gym` (checked-in members sorted first, then A–Z).
    Search `q` matches ONLY display_name — never phone numbers."""
    now = now or utcnow()
    cmap = active_checkin_map(db, gym, now=now)
    stmt = select(GymMember).where(
        GymMember.gym_id == gym.id,
        GymMember.status == "active",
        GymMember.claim_disputed_at.is_(None),
    )
    if exclude_user_id:
        stmt = stmt.where(GymMember.user_id != exclude_user_id)
    if q and q.strip():
        needle = f"%{q.strip().lower()}%"
        stmt = stmt.where(func.lower(GymMember.display_name).like(needle))
    members = list(db.scalars(stmt.order_by(GymMember.display_name.asc()).limit(limit)).all())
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
    out: list[tuple[GymMember, User, datetime | None, datetime | None]] = []
    for m in members:
        if m.user_id in blocked:
            continue
        u = users.get(m.user_id)
        if not u:
            continue
        at, until = cmap.get(m.id, (None, None))
        out.append((m, u, at, until))
    out.sort(key=lambda item: (item[2] is None, -(item[2].timestamp()) if item[2] else 0, (item[0].display_name or "").lower()))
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


# ---------------- Friendships & Threads ----------------
def canonical_pair(member_1_id: str, member_2_id: str) -> tuple[str, str]:
    return (member_1_id, member_2_id) if member_1_id < member_2_id else (member_2_id, member_1_id)


def get_friendship(db: Session, gym_id: str, member_1_id: str, member_2_id: str) -> PingMeFriend | None:
    a, b = canonical_pair(member_1_id, member_2_id)
    return db.scalar(
        select(PingMeFriend).where(
            PingMeFriend.gym_id == gym_id,
            PingMeFriend.member_a_id == a,
            PingMeFriend.member_b_id == b,
        )
    )


def are_friends(db: Session, gym_id: str, member_1_id: str, member_2_id: str) -> bool:
    fr = get_friendship(db, gym_id, member_1_id, member_2_id)
    return bool(fr and fr.status == "accepted")


def friend_status_for(fr: PingMeFriend | None, my_member_id: str) -> str:
    if not fr or fr.status == "declined":
        return "none"
    if fr.status == "accepted":
        return "friends"
    return "outgoing_pending" if fr.requester_member_id == my_member_id else "incoming_pending"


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
    is_friend: bool,
    blocked: bool,
) -> tuple[bool, str | None]:
    """Single source of truth for whether `me_user` can send a message in this thread right now."""
    if blocked:
        return False, "blocked"
    if not gym_pingme_enabled(gym):
        return False, "gym_disabled"
    if not me_user.pingme_visible:
        return False, "hidden"
    if (
        not peer_user
        or peer_user.deleted_at is not None
        or not peer_member
        or peer_member.status != "active"
        or peer_member.claim_disputed_at is not None
    ):
        return False, "peer_unavailable"
    if not is_friend:
        return False, "not_friends"
    return True, None


def lock_error_for_reason(reason: str, gym_name: str) -> ApiError:
    if reason == "blocked":
        return ApiError(403, "PINGME_BLOCKED", "You can’t message this member.")
    if reason == "gym_disabled":
        return ApiError(403, "PINGME_DISABLED", f"PingMe messaging is turned off at {gym_name}.")
    if reason == "hidden":
        return ApiError(403, "PINGME_HIDDEN", "Turn on PingMe visibility to chat with gym members.")
    if reason == "not_friends":
        return ApiError(
            403,
            "PINGME_NOT_FRIENDS",
            "Send a friend request and wait for them to accept before messaging.",
        )
    return ApiError(403, "PINGME_PEER_UNAVAILABLE", "This member isn’t available on PingMe right now.")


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
    peer_session: ActiveSession | None,
    is_friend: bool,
    blocked: bool,
    unread: int,
) -> dict[str, Any]:
    can_send, lock_reason = evaluate_thread_access(
        gym=gym,
        me_user=me_user,
        peer_user=peer_user,
        peer_member=peer_member,
        is_friend=is_friend,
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
            "is_online": bool(not blocked and peer_user and hub.is_online(peer_user.id)),
        },
        "is_friend": is_friend,
        "can_send": can_send,
        "lock_reason": lock_reason,
        "last_message_at": iso(thread.last_message_at),
        "last_message_preview": thread.last_message_preview,
        "last_sender_member_id": thread.last_sender_member_id,
        "unread_count": unread,
        "created_at": iso(thread.created_at),
    }


def make_preview(body: str) -> str:
    clean = " ".join(body.split())
    return clean if len(clean) <= PREVIEW_LEN else clean[: PREVIEW_LEN - 1] + "…"
