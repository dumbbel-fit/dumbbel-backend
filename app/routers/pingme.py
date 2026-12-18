"""PingMe inside DUMBBEL — private 1-to-1 gym messaging with Friend Request → Accept."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

import jwt
from fastapi import APIRouter, Depends, Query, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy import desc, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import SessionLocal, get_db
from app.deps import current_user
from app.errors import ApiError, validation
from app.models import (
    Gym,
    GymMember,
    PingMeBlock,
    PingMeFriend,
    PingMeMessage,
    PingMeReport,
    PingMeThread,
    Session as DbSession,
    User,
)
from app.responses import DocRoute, ERRORS
from app.security import decode_access_token
from app.services import storage
from app.services.cache import rate_limit
from app.services.jobs import enqueue
from app.services.pingme import (
    MAX_MESSAGE_LEN,
    active_checkin_map,
    active_session_for_member,
    active_session_for_user,
    are_friends,
    blocked_user_ids,
    canonical_pair,
    evaluate_thread_access,
    friend_status_for,
    get_friendship,
    get_or_create_thread,
    gym_directory_members,
    gym_pingme_enabled,
    hub,
    is_blocked_between,
    lock_error_for_reason,
    make_preview,
    present_members_in_gym,
    resolve_user_gym_member,
    ser_message,
    ser_thread,
    thread_unread_count,
)
from app.services.push import send_push
from app.utils import iso, tz, utcnow

router = APIRouter(prefix="/me/pingme", tags=["PingMe"], route_class=DocRoute, responses=ERRORS)
ws_router = APIRouter(prefix="/me/pingme", tags=["PingMe"])


# ---------------- Request bodies ----------------
class PingMeSettingsIn(BaseModel):
    visible: bool = Field(..., description="Show me on PingMe to members of my gym")


class FriendRequestIn(BaseModel):
    member_id: str = Field(..., description="Target GymMember id in your gym")
    gym_id: str | None = Field(None, description="Optional gym id")


class OpenThreadIn(BaseModel):
    member_id: str = Field(..., description="Target GymMember id (must be accepted friends in the same gym)")
    gym_id: str | None = Field(None, description="Optional gym id")


class SendMessageIn(BaseModel):
    body: str = Field(..., min_length=1, max_length=MAX_MESSAGE_LEN)
    client_id: str | None = Field(None, max_length=64, description="Optional client-side id for retry deduplication")


class BlockIn(BaseModel):
    member_id: str = Field(..., description="GymMember id of the member to block")


class ReportIn(BaseModel):
    member_id: str = Field(..., description="GymMember id of the member being reported")
    reason: Literal["harassment", "spam", "inappropriate", "fake_profile", "other"]
    note: str | None = Field(None, max_length=500)
    thread_id: str | None = None
    message_id: str | None = None
    block: bool = Field(True, description="Also block this member immediately")


# ---------------- Internal helpers ----------------
def _load_thread_for_user(db: Session, thread_id: str, user: User):
    th = db.get(PingMeThread, thread_id)
    if not th:
        raise ApiError(404, "NOT_FOUND", "Chat not found.")
    m_a = db.get(GymMember, th.member_a_id)
    m_b = db.get(GymMember, th.member_b_id)
    if m_a and m_a.user_id == user.id:
        me_member, peer_member = m_a, m_b
    elif m_b and m_b.user_id == user.id:
        me_member, peer_member = m_b, m_a
    else:
        raise ApiError(404, "NOT_FOUND", "Chat not found.")
    gym = db.get(Gym, th.gym_id)
    if not gym:
        raise ApiError(404, "NOT_FOUND", "Chat not found.")
    peer_user = db.get(User, peer_member.user_id) if peer_member else None
    return th, gym, me_member, peer_member, peer_user


def _build_thread_payload(db: Session, th: PingMeThread, gym: Gym, me_user: User, me_member: GymMember,
                          peer_member: GymMember | None, peer_user: User | None, now: datetime) -> dict:
    peer_sess = active_session_for_member(db, peer_member, gym, now=now) if peer_member else None
    blocked = is_blocked_between(db, me_user.id, peer_user.id) if peer_user else False
    is_fr = bool(peer_member and are_friends(db, gym.id, me_member.id, peer_member.id))
    unread = thread_unread_count(db, th, me_member.id)
    return ser_thread(
        db, th, gym=gym, me_user=me_user, me_member=me_member, peer_member=peer_member,
        peer_user=peer_user, peer_session=peer_sess, is_friend=is_fr, blocked=blocked, unread=unread,
    )


def _my_threads_query(db: Session, user: User, gym_id: str | None = None):
    q = select(GymMember).where(GymMember.user_id == user.id)
    if gym_id:
        q = q.where(GymMember.gym_id == gym_id)
    my_members = {m.id: m for m in db.scalars(q).all()}
    if not my_members:
        return [], my_members
    mids = list(my_members.keys())
    tq = select(PingMeThread).where(
        or_(PingMeThread.member_a_id.in_(mids), PingMeThread.member_b_id.in_(mids))
    )
    if gym_id:
        tq = tq.where(PingMeThread.gym_id == gym_id)
    tq = tq.order_by(desc(PingMeThread.last_message_at), desc(PingMeThread.created_at)).limit(100)
    return list(db.scalars(tq).all()), my_members


def _friend_map_for_member(db: Session, gym_id: str, my_member_id: str) -> dict[str, PingMeFriend]:
    rows = db.scalars(
        select(PingMeFriend).where(
            PingMeFriend.gym_id == gym_id,
            or_(PingMeFriend.member_a_id == my_member_id, PingMeFriend.member_b_id == my_member_id),
        )
    ).all()
    out: dict[str, PingMeFriend] = {}
    for fr in rows:
        pid = fr.member_b_id if fr.member_a_id == my_member_id else fr.member_a_id
        out[pid] = fr
    return out


# ---------------- Status & Settings ----------------
@router.get("/status", summary="Current PingMe gym, presence, visibility, unread messages & pending friend requests")
def pingme_status(gym_id: str | None = Query(None), user: User = Depends(current_user), db: Session = Depends(get_db)):
    now = utcnow()
    resolved = resolve_user_gym_member(db, user, gym_id=gym_id, now=now)
    gym_info = None
    inside = None
    blocked = blocked_user_ids(db, user.id)

    if resolved:
        g, m = resolved
        gym_info = {
            "id": g.id,
            "name": g.name,
            "area": g.area,
            "city": g.city,
            "member_id": m.id,
            "enabled": gym_pingme_enabled(g),
        }
        sess = active_session_for_member(db, m, g, now=now)
        if sess and gym_pingme_enabled(g):
            people_here = present_members_in_gym(db, g, exclude_user_id=user.id, blocked_ids=blocked, now=now)
            inside = {
                "gym_id": g.id,
                "gym_name": g.name,
                "area": g.area,
                "city": g.city,
                "member_id": m.id,
                "checked_in_at": iso(sess.checked_in_at),
                "until": iso(sess.until),
                "remaining_sec": max(0, int((sess.until - now).total_seconds())),
                "people_here": len(people_here),
            }

    threads, my_members = _my_threads_query(db, user, gym_id=gym_id)
    my_mids = list(my_members.keys())
    unread_total = 0
    active_threads = 0
    pending_in = 0
    friends_count = 0

    if my_mids:
        fr_rows = db.scalars(
            select(PingMeFriend).where(
                or_(PingMeFriend.member_a_id.in_(my_mids), PingMeFriend.member_b_id.in_(my_mids))
            )
        ).all()
        for fr in fr_rows:
            if fr.status == "accepted":
                friends_count += 1
            elif fr.status == "pending" and fr.requester_member_id not in my_members:
                pending_in += 1

    if threads:
        peer_mids = [th.member_b_id if th.member_a_id in my_members else th.member_a_id for th in threads]
        peer_members = {m.id: m for m in db.scalars(select(GymMember).where(GymMember.id.in_(peer_mids)))}
        peer_users = {
            u.id: u for u in db.scalars(select(User).where(User.id.in_([m.user_id for m in peer_members.values()] or [""])))
        }
        gyms = {g.id: g for g in db.scalars(select(Gym).where(Gym.id.in_({th.gym_id for th in threads})))}
        for th in threads:
            me_m = my_members.get(th.member_a_id) or my_members.get(th.member_b_id)
            if not me_m:
                continue
            unread_total += thread_unread_count(db, th, me_m.id)
            g = gyms.get(th.gym_id)
            peer_m = peer_members.get(th.member_b_id if th.member_a_id == me_m.id else th.member_a_id)
            peer_u = peer_users.get(peer_m.user_id) if peer_m else None
            if g and peer_m and peer_u and peer_u.id not in blocked:
                can, _ = evaluate_thread_access(
                    gym=g, me_user=user, peer_user=peer_u, peer_member=peer_m,
                    is_friend=are_friends(db, g.id, me_m.id, peer_m.id), blocked=False,
                )
                if can:
                    active_threads += 1

    return {
        "visible": bool(user.pingme_visible),
        "gym": gym_info,
        "inside": inside,
        "unread_count": unread_total,
        "pending_requests_count": pending_in,
        "friends_count": friends_count,
        "active_thread_count": active_threads,
    }


@router.patch("/settings", summary="Toggle PingMe visibility on/off")
def patch_settings(body: PingMeSettingsIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    user.pingme_visible = bool(body.visible)
    db.commit()
    return {"visible": bool(user.pingme_visible)}


# ---------------- Gym People Directory & Floor ----------------
@router.get("/people", summary="Browse all PingMe-visible members in your gym (no phone numbers exposed)")
def gym_people(
    gym_id: str | None = Query(None),
    q: str | None = Query(None, description="Search by display name only"),
    checked_in_only: bool = Query(False),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user.pingme_visible:
        raise ApiError(403, "PINGME_HIDDEN", "Turn on PingMe visibility to see members of your gym.")
    now = utcnow()
    resolved = resolve_user_gym_member(db, user, gym_id=gym_id, now=now)
    if not resolved:
        raise ApiError(403, "PINGME_NO_GYM", "Join a gym on DUMBBEL to use PingMe.")
    gym, me_member = resolved
    if not gym_pingme_enabled(gym):
        raise ApiError(403, "PINGME_DISABLED", f"PingMe messaging is turned off at {gym.name}.")

    blocked = blocked_user_ids(db, user.id)
    rows = gym_directory_members(db, gym, exclude_user_id=user.id, blocked_ids=blocked, q=q, now=now)
    if checked_in_only:
        rows = [r for r in rows if r[2] is not None]

    fr_map = _friend_map_for_member(db, gym.id, me_member.id)
    peer_mids = [m.id for m, _, _, _ in rows]
    thread_by_peer: dict[str, str] = {}
    if peer_mids:
        existing = db.scalars(
            select(PingMeThread).where(
                PingMeThread.gym_id == gym.id,
                or_(
                    (PingMeThread.member_a_id == me_member.id) & (PingMeThread.member_b_id.in_(peer_mids)),
                    (PingMeThread.member_b_id == me_member.id) & (PingMeThread.member_a_id.in_(peer_mids)),
                ),
            )
        ).all()
        for th in existing:
            pid = th.member_b_id if th.member_a_id == me_member.id else th.member_a_id
            thread_by_peer[pid] = th.id

    checked_in_count = sum(1 for _, _, at, _ in rows if at is not None)
    return {
        "gym": {"id": gym.id, "name": gym.name, "area": gym.area, "city": gym.city},
        "my_member_id": me_member.id,
        "total": len(rows),
        "checked_in_count": checked_in_count,
        "members": [
            {
                "member_id": m.id,
                "name": m.display_name,
                "photo_url": storage.public_url(u.photo_url),
                "gender": u.gender,
                "is_inside": at is not None,
                "checked_in_at": iso(at),
                "until": iso(until),
                "is_online": hub.is_online(u.id),
                "friend_status": friend_status_for(fr_map.get(m.id), me_member.id),
                "request_id": fr_map[m.id].id if (m.id in fr_map and fr_map[m.id].status == "pending") else None,
                "thread_id": thread_by_peer.get(m.id),
            }
            for m, u, at, until in rows
        ],
    }


@router.get("/floor", summary="Members currently checked in at your gym")
def floor(gym_id: str | None = Query(None), user: User = Depends(current_user), db: Session = Depends(get_db)):
    data = gym_people(gym_id=gym_id, q=None, checked_in_only=True, user=user, db=db)
    return {
        "gym": data["gym"],
        "total_here": data["total"],
        "members": data["members"],
    }


# ---------------- Friend Requests (Send · Accept · Decline · Cancel · Unfriend) ----------------
@router.get("/friends/requests", summary="List incoming and outgoing PingMe friend requests")
def list_friend_requests(gym_id: str | None = Query(None), user: User = Depends(current_user), db: Session = Depends(get_db)):
    now = utcnow()
    q = select(GymMember).where(GymMember.user_id == user.id, GymMember.status == "active", GymMember.claim_disputed_at.is_(None))
    if gym_id:
        q = q.where(GymMember.gym_id == gym_id)
    my_members = {m.id: m for m in db.scalars(q).all()}
    if not my_members:
        return {"incoming": [], "outgoing": []}
    mids = list(my_members.keys())
    pending = list(
        db.scalars(
            select(PingMeFriend)
            .where(
                PingMeFriend.status == "pending",
                or_(PingMeFriend.member_a_id.in_(mids), PingMeFriend.member_b_id.in_(mids)),
            )
            .order_by(PingMeFriend.created_at.desc())
        ).all()
    )
    if not pending:
        return {"incoming": [], "outgoing": []}

    other_mids = [fr.member_b_id if fr.member_a_id in my_members else fr.member_a_id for fr in pending]
    other_members = {m.id: m for m in db.scalars(select(GymMember).where(GymMember.id.in_(other_mids)))}
    other_users = {
        u.id: u for u in db.scalars(select(User).where(User.id.in_([m.user_id for m in other_members.values()] or [""])))
    }
    gyms = {g.id: g for g in db.scalars(select(Gym).where(Gym.id.in_({fr.gym_id for fr in pending})))}
    cmaps = {gid: active_checkin_map(db, g, now=now) for gid, g in gyms.items()}
    blocked = blocked_user_ids(db, user.id)

    incoming, outgoing = [], []
    for fr in pending:
        me_m = my_members.get(fr.member_a_id) or my_members.get(fr.member_b_id)
        peer_m = other_members.get(fr.member_b_id if fr.member_a_id == me_m.id else fr.member_a_id)
        peer_u = other_users.get(peer_m.user_id) if peer_m else None
        g = gyms.get(fr.gym_id)
        if not peer_m or not peer_u or not g or peer_u.deleted_at or peer_u.id in blocked:
            continue
        is_inside = peer_m.id in cmaps.get(g.id, {})
        item = {
            "request_id": fr.id,
            "gym": {"id": g.id, "name": g.name},
            "member": {
                "member_id": peer_m.id,
                "name": peer_m.display_name,
                "photo_url": storage.public_url(peer_u.photo_url),
                "gender": peer_u.gender,
                "is_inside": is_inside,
            },
            "created_at": iso(fr.created_at),
        }
        if fr.requester_member_id == me_m.id:
            outgoing.append(item)
        else:
            incoming.append(item)
    return {"incoming": incoming, "outgoing": outgoing}


@router.post("/friends/request", status_code=201, summary="Send a friend request to a member of your gym")
def send_friend_request(body: FriendRequestIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rate_limit(f"pingme:freq:{user.id}", 30, 60)
    if not user.pingme_visible:
        raise ApiError(403, "PINGME_HIDDEN", "Turn on PingMe visibility to send friend requests.")
    now = utcnow()
    peer_member = db.get(GymMember, body.member_id)
    if not peer_member or peer_member.status != "active" or peer_member.claim_disputed_at:
        raise ApiError(404, "NOT_FOUND", "That member wasn’t found.")
    if body.gym_id and peer_member.gym_id != body.gym_id:
        raise ApiError(404, "NOT_FOUND", "That member isn’t in this gym.")
    if peer_member.user_id == user.id:
        raise ApiError(400, "CANNOT_FRIEND_SELF", "You can’t send a friend request to yourself.")

    # Verify caller is ALSO an active member of the exact same gym
    me_member = db.scalar(
        select(GymMember).where(
            GymMember.gym_id == peer_member.gym_id,
            GymMember.user_id == user.id,
            GymMember.status == "active",
            GymMember.claim_disputed_at.is_(None),
        ).limit(1)
    )
    if not me_member:
        raise ApiError(403, "PINGME_WRONG_GYM", "You can only connect with members of your own gym.")

    gym = db.get(Gym, peer_member.gym_id)
    if not gym or not gym_pingme_enabled(gym):
        raise ApiError(403, "PINGME_DISABLED", "PingMe is turned off at this gym.")

    peer_user = db.get(User, peer_member.user_id)
    if not peer_user or peer_user.deleted_at or not peer_user.pingme_visible:
        raise ApiError(404, "NOT_FOUND", "That member isn’t available on PingMe.")
    if is_blocked_between(db, user.id, peer_user.id):
        raise ApiError(403, "PINGME_BLOCKED", "You can’t send a friend request to this member.")

    a, b = canonical_pair(me_member.id, peer_member.id)
    existing = get_friendship(db, gym.id, me_member.id, peer_member.id)

    if existing:
        if existing.status == "accepted":
            th = get_or_create_thread(db, gym.id, me_member.id, peer_member.id)
            db.commit()
            return {
                "status": "friends",
                "request_id": existing.id,
                "thread": _build_thread_payload(db, th, gym, user, me_member, peer_member, peer_user, now),
            }
        if existing.status == "pending":
            if existing.requester_member_id == me_member.id:
                return {"status": "outgoing_pending", "request_id": existing.id}
            # Mutual request! Auto-accept and open chat
            existing.status = "accepted"
            existing.responded_at = now
            th = get_or_create_thread(db, gym.id, me_member.id, peer_member.id)
            db.commit()
            hub.push_sync(peer_user.id, {"type": "friend.accepted", "thread_id": th.id, "member_id": me_member.id, "name": me_member.display_name})
            enqueue("push.send", send_push, peer_user.id, "member", "PingMe · Request accepted",
                    f"{me_member.display_name} accepted your friend request. Say hi!",
                    {"type": "pingme_friend_accepted", "thread_id": th.id, "gym_id": gym.id})
            return {
                "status": "friends",
                "request_id": existing.id,
                "thread": _build_thread_payload(db, th, gym, user, me_member, peer_member, peer_user, now),
            }
        # Previously declined -> re-open as pending from caller
        existing.requester_member_id = me_member.id
        existing.status = "pending"
        existing.responded_at = None
        existing.created_at = now
        fr = existing
    else:
        fr = PingMeFriend(
            gym_id=gym.id,
            member_a_id=a,
            member_b_id=b,
            requester_member_id=me_member.id,
            status="pending",
        )
        db.add(fr)
    db.commit()

    hub.push_sync(
        peer_user.id,
        {"type": "friend.request", "request_id": fr.id, "gym_id": gym.id, "member_id": me_member.id, "name": me_member.display_name},
    )
    if not hub.is_online(peer_user.id):
        enqueue(
            "push.send",
            send_push,
            peer_user.id,
            "member",
            "PingMe · Friend request",
            f"{me_member.display_name} at {gym.name} wants to chat on PingMe",
            {"type": "pingme_friend_request", "request_id": fr.id, "gym_id": gym.id},
        )
    return {"status": "outgoing_pending", "request_id": fr.id}


@router.post("/friends/requests/{requestId}/accept", summary="Accept an incoming friend request and unlock 1-to-1 chat")
def accept_friend_request(requestId: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    now = utcnow()
    fr = db.get(PingMeFriend, requestId)
    if not fr or fr.status != "pending":
        raise ApiError(404, "NOT_FOUND", "Friend request not found.")
    m_a = db.get(GymMember, fr.member_a_id)
    m_b = db.get(GymMember, fr.member_b_id)
    if m_a and m_a.user_id == user.id:
        me_member, peer_member = m_a, m_b
    elif m_b and m_b.user_id == user.id:
        me_member, peer_member = m_b, m_a
    else:
        raise ApiError(404, "NOT_FOUND", "Friend request not found.")
    if fr.requester_member_id == me_member.id:
        raise ApiError(403, "FORBIDDEN", "You can’t accept your own friend request.")
    if not peer_member:
        raise ApiError(404, "NOT_FOUND", "Member not found.")
    peer_user = db.get(User, peer_member.user_id)
    gym = db.get(Gym, fr.gym_id)
    if not gym or not peer_user or peer_user.deleted_at:
        raise ApiError(404, "NOT_FOUND", "Member not available.")
    if is_blocked_between(db, user.id, peer_user.id):
        raise ApiError(403, "PINGME_BLOCKED", "You can’t connect with this member.")

    fr.status = "accepted"
    fr.responded_at = now
    th = get_or_create_thread(db, gym.id, me_member.id, peer_member.id)
    db.commit()

    hub.push_sync(
        peer_user.id,
        {"type": "friend.accepted", "request_id": fr.id, "thread_id": th.id, "member_id": me_member.id, "name": me_member.display_name},
    )
    if not hub.is_online(peer_user.id):
        enqueue(
            "push.send",
            send_push,
            peer_user.id,
            "member",
            "PingMe · Request accepted",
            f"{me_member.display_name} accepted your friend request. You can chat now!",
            {"type": "pingme_friend_accepted", "thread_id": th.id, "gym_id": gym.id},
        )
    return {
        "status": "friends",
        "thread": _build_thread_payload(db, th, gym, user, me_member, peer_member, peer_user, now),
    }


@router.post("/friends/requests/{requestId}/decline", status_code=204, summary="Decline an incoming friend request")
def decline_friend_request(requestId: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    fr = db.get(PingMeFriend, requestId)
    if not fr or fr.status != "pending":
        raise ApiError(404, "NOT_FOUND", "Friend request not found.")
    m_a = db.get(GymMember, fr.member_a_id)
    m_b = db.get(GymMember, fr.member_b_id)
    me_member = m_a if (m_a and m_a.user_id == user.id) else (m_b if (m_b and m_b.user_id == user.id) else None)
    if not me_member or fr.requester_member_id == me_member.id:
        raise ApiError(404, "NOT_FOUND", "Friend request not found.")
    fr.status = "declined"
    fr.responded_at = utcnow()
    db.commit()
    return Response(status_code=204)


@router.delete("/friends/requests/{requestId}", status_code=204, summary="Cancel an outgoing friend request")
def cancel_friend_request(requestId: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    fr = db.get(PingMeFriend, requestId)
    if not fr or fr.status != "pending":
        raise ApiError(404, "NOT_FOUND", "Friend request not found.")
    req_m = db.get(GymMember, fr.requester_member_id)
    if not req_m or req_m.user_id != user.id:
        raise ApiError(404, "NOT_FOUND", "Friend request not found.")
    db.delete(fr)
    db.commit()
    return Response(status_code=204)


@router.delete("/friends/{memberId}", status_code=204, summary="Remove a friend (chat becomes read-only)")
def remove_friend(memberId: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    peer = db.get(GymMember, memberId)
    if not peer:
        return Response(status_code=204)
    me_m = db.scalar(select(GymMember).where(GymMember.gym_id == peer.gym_id, GymMember.user_id == user.id).limit(1))
    if not me_m:
        return Response(status_code=204)
    fr = get_friendship(db, peer.gym_id, me_m.id, peer.id)
    if fr:
        db.delete(fr)
        db.commit()
    return Response(status_code=204)


# ---------------- Threads & Messages ----------------
@router.get("/threads", summary="List your PingMe 1-to-1 chats")
def list_threads(gym_id: str | None = Query(None), user: User = Depends(current_user), db: Session = Depends(get_db)):
    now = utcnow()
    threads, my_members = _my_threads_query(db, user, gym_id=gym_id)
    if not threads:
        return {"threads": []}

    peer_mids = [th.member_b_id if th.member_a_id in my_members else th.member_a_id for th in threads]
    peer_members = {m.id: m for m in db.scalars(select(GymMember).where(GymMember.id.in_(peer_mids)))}
    peer_users = {
        u.id: u for u in db.scalars(select(User).where(User.id.in_([m.user_id for m in peer_members.values()] or [""])))
    }
    gyms = {g.id: g for g in db.scalars(select(Gym).where(Gym.id.in_({th.gym_id for th in threads})))}
    blocked = blocked_user_ids(db, user.id)

    items = []
    for th in threads:
        g = gyms.get(th.gym_id)
        me_m = my_members.get(th.member_a_id) or my_members.get(th.member_b_id)
        if not g or not me_m:
            continue
        peer_m = peer_members.get(th.member_b_id if th.member_a_id == me_m.id else th.member_a_id)
        peer_u = peer_users.get(peer_m.user_id) if peer_m else None
        peer_s = active_session_for_member(db, peer_m, g, now=now) if peer_m else None
        is_blk = bool(peer_u and peer_u.id in blocked)
        is_fr = bool(peer_m and are_friends(db, g.id, me_m.id, peer_m.id))
        items.append(
            ser_thread(
                db, th, gym=g, me_user=user, me_member=me_m, peer_member=peer_m, peer_user=peer_u,
                peer_session=peer_s, is_friend=is_fr, blocked=is_blk,
                unread=thread_unread_count(db, th, me_m.id),
            )
        )
    return {"threads": items}


@router.post("/threads", summary="Open a 1-to-1 chat with an accepted friend in your gym")
def open_thread(body: OpenThreadIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rate_limit(f"pingme:open:{user.id}", 30, 60)
    if not user.pingme_visible:
        raise ApiError(403, "PINGME_HIDDEN", "Turn on PingMe visibility to start chatting.")
    now = utcnow()
    peer_member = db.get(GymMember, body.member_id)
    if not peer_member or peer_member.status != "active" or peer_member.claim_disputed_at:
        raise ApiError(404, "NOT_FOUND", "That member wasn’t found.")
    if body.gym_id and peer_member.gym_id != body.gym_id:
        raise ApiError(404, "NOT_FOUND", "That member wasn’t found at this gym.")
    if peer_member.user_id == user.id:
        raise ApiError(400, "CANNOT_MESSAGE_SELF", "You can’t start a chat with yourself.")

    me_member = db.scalar(
        select(GymMember).where(
            GymMember.gym_id == peer_member.gym_id,
            GymMember.user_id == user.id,
            GymMember.status == "active",
            GymMember.claim_disputed_at.is_(None),
        ).limit(1)
    )
    if not me_member:
        raise ApiError(403, "PINGME_WRONG_GYM", "You can only chat with members of your own gym.")

    gym = db.get(Gym, peer_member.gym_id)
    peer_user = db.get(User, peer_member.user_id)
    if not gym or not peer_user or peer_user.deleted_at is not None:
        raise ApiError(404, "NOT_FOUND", "That member isn’t available.")

    blocked = is_blocked_between(db, user.id, peer_user.id)
    is_fr = are_friends(db, gym.id, me_member.id, peer_member.id)
    can, reason = evaluate_thread_access(
        gym=gym, me_user=user, peer_user=peer_user, peer_member=peer_member,
        is_friend=is_fr, blocked=blocked,
    )
    if not can:
        raise lock_error_for_reason(reason or "not_friends", gym.name)

    th = get_or_create_thread(db, gym.id, me_member.id, peer_member.id)
    db.commit()
    peer_sess = active_session_for_member(db, peer_member, gym, now=now)
    return {
        "thread": ser_thread(
            db, th, gym=gym, me_user=user, me_member=me_member, peer_member=peer_member,
            peer_user=peer_user, peer_session=peer_sess, is_friend=True, blocked=False,
            unread=thread_unread_count(db, th, me_member.id),
        )
    }


@router.get("/threads/{threadId}/messages", summary="Get messages in a 1-to-1 chat")
def list_messages(
    threadId: str,
    before: datetime | None = Query(None, description="Load older messages created before this ISO timestamp"),
    after: datetime | None = Query(None, description="Poll for newer messages created after this ISO timestamp"),
    limit: int = Query(50, ge=1, le=100),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    now = utcnow()
    th, gym, me_member, peer_member, peer_user = _load_thread_for_user(db, threadId, user)
    conds = [PingMeMessage.thread_id == th.id]
    if before:
        b = before if before.tzinfo else before.replace(tzinfo=tz("UTC"))
        conds.append(PingMeMessage.created_at < b)
    if after:
        a = after if after.tzinfo else after.replace(tzinfo=tz("UTC"))
        conds.append(PingMeMessage.created_at > a)

    if after and not before:
        rows = list(
            db.scalars(select(PingMeMessage).where(*conds).order_by(PingMeMessage.created_at.asc()).limit(limit + 1)).all()
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
    else:
        rows = list(
            db.scalars(select(PingMeMessage).where(*conds).order_by(PingMeMessage.created_at.desc()).limit(limit + 1)).all()
        )
        has_more = len(rows) > limit
        rows = list(reversed(rows[:limit]))

    return {
        "thread": _build_thread_payload(db, th, gym, user, me_member, peer_member, peer_user, now),
        "messages": [ser_message(m, me_member.id) for m in rows],
        "has_more": has_more,
    }


@router.post("/threads/{threadId}/messages", status_code=201,
             summary="Send a 1-to-1 message to an accepted friend in your gym")
def send_message(threadId: str, body: SendMessageIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rate_limit(f"pingme:msg:{user.id}", 30, 60)
    text_body = (body.body or "").strip()
    if not text_body:
        raise validation({"body": "Message can’t be empty."})
    if len(text_body) > MAX_MESSAGE_LEN:
        raise validation({"body": f"Message is too long (max {MAX_MESSAGE_LEN} characters)."})

    now = utcnow()
    th, gym, me_member, peer_member, peer_user = _load_thread_for_user(db, threadId, user)
    peer_sess = active_session_for_member(db, peer_member, gym, now=now) if peer_member else None
    blocked = is_blocked_between(db, user.id, peer_user.id) if peer_user else False
    is_fr = bool(peer_member and are_friends(db, gym.id, me_member.id, peer_member.id))

    can, reason = evaluate_thread_access(
        gym=gym, me_user=user, peer_user=peer_user, peer_member=peer_member,
        is_friend=is_fr, blocked=blocked,
    )
    if not can:
        raise lock_error_for_reason(reason or "not_friends", gym.name)

    if body.client_id:
        dup = db.scalar(
            select(PingMeMessage).where(
                PingMeMessage.thread_id == th.id,
                PingMeMessage.sender_member_id == me_member.id,
                PingMeMessage.client_id == body.client_id,
            ).limit(1)
        )
        if dup:
            return {
                "message": ser_message(dup, me_member.id),
                "thread": ser_thread(
                    db, th, gym=gym, me_user=user, me_member=me_member, peer_member=peer_member,
                    peer_user=peer_user, peer_session=peer_sess, is_friend=True, blocked=False,
                    unread=thread_unread_count(db, th, me_member.id),
                ),
            }

    msg = PingMeMessage(
        thread_id=th.id,
        gym_id=gym.id,
        sender_member_id=me_member.id,
        body=text_body,
        client_id=body.client_id,
        created_at=now,
    )
    db.add(msg)
    th.last_message_at = now
    th.last_message_preview = make_preview(text_body)
    th.last_sender_member_id = me_member.id
    if th.member_a_id == me_member.id:
        th.member_a_read_at = now
    else:
        th.member_b_read_at = now
    db.commit()

    if peer_user and peer_member:
        hub.push_sync(
            peer_user.id,
            {
                "type": "message.new",
                "thread_id": th.id,
                "gym_id": gym.id,
                "message": ser_message(msg, peer_member.id),
            },
        )
        if not hub.is_online(peer_user.id):
            enqueue(
                "push.send",
                send_push,
                peer_user.id,
                "member",
                f"PingMe · {me_member.display_name}",
                make_preview(text_body),
                {"type": "pingme_message", "thread_id": th.id, "gym_id": gym.id, "sender_member_id": me_member.id},
            )
    hub.push_sync(
        user.id,
        {
            "type": "message.new",
            "thread_id": th.id,
            "gym_id": gym.id,
            "message": ser_message(msg, me_member.id),
        },
    )

    return {
        "message": ser_message(msg, me_member.id),
        "thread": ser_thread(
            db, th, gym=gym, me_user=user, me_member=me_member, peer_member=peer_member,
            peer_user=peer_user, peer_session=peer_sess, is_friend=True, blocked=False,
            unread=0,
        ),
    }


@router.post("/threads/{threadId}/read", status_code=204, summary="Mark all messages in a chat as read")
def mark_read(threadId: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    now = utcnow()
    th, _, me_member, _, peer_user = _load_thread_for_user(db, threadId, user)
    if th.member_a_id == me_member.id:
        th.member_a_read_at = now
    else:
        th.member_b_read_at = now
    db.commit()
    if peer_user:
        hub.push_sync(
            peer_user.id,
            {"type": "thread.read", "thread_id": th.id, "reader_member_id": me_member.id, "read_at": iso(now)},
        )
    return Response(status_code=204)


@router.delete("/messages/{messageId}", status_code=204, summary="Unsend / delete your own message")
def delete_message(messageId: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    msg = db.get(PingMeMessage, messageId)
    if not msg:
        raise ApiError(404, "NOT_FOUND", "Message not found.")
    sender = db.get(GymMember, msg.sender_member_id)
    if not sender or sender.user_id != user.id:
        raise ApiError(403, "FORBIDDEN", "You can only delete your own messages.")
    if msg.deleted_at is None:
        now = utcnow()
        msg.deleted_at = now
        th = db.get(PingMeThread, msg.thread_id)
        if th:
            latest = db.scalar(
                select(PingMeMessage)
                .where(PingMeMessage.thread_id == th.id, PingMeMessage.deleted_at.is_(None))
                .order_by(PingMeMessage.created_at.desc())
                .limit(1)
            )
            if latest:
                th.last_message_at = latest.created_at
                th.last_message_preview = make_preview(latest.body)
                th.last_sender_member_id = latest.sender_member_id
            else:
                th.last_message_preview = "Message deleted"
            peer_mid = th.member_b_id if th.member_a_id == sender.id else th.member_a_id
            peer_m = db.get(GymMember, peer_mid)
            if peer_m:
                hub.push_sync(
                    peer_m.user_id,
                    {"type": "message.deleted", "thread_id": th.id, "message_id": msg.id},
                )
        db.commit()
    return Response(status_code=204)


# ---------------- Safety: Block & Report ----------------
@router.get("/blocks", summary="List members you have blocked in PingMe")
def list_blocks(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = list(
        db.scalars(
            select(PingMeBlock).where(PingMeBlock.blocker_user_id == user.id).order_by(PingMeBlock.created_at.desc())
        ).all()
    )
    if not rows:
        return {"blocks": []}
    blocked_uids = [r.blocked_user_id for r in rows]
    users = {u.id: u for u in db.scalars(select(User).where(User.id.in_(blocked_uids)))}
    members = db.scalars(select(GymMember).where(GymMember.user_id.in_(blocked_uids))).all()
    member_by_ug = {(m.user_id, m.gym_id): m for m in members}
    any_member_by_u = {m.user_id: m for m in members}
    items = []
    for r in rows:
        u = users.get(r.blocked_user_id)
        m = member_by_ug.get((r.blocked_user_id, r.gym_id)) or any_member_by_u.get(r.blocked_user_id)
        items.append({
            "id": r.id,
            "member_id": m.id if m else None,
            "name": m.display_name if m else (u.name if u else "Member"),
            "photo_url": storage.public_url(u.photo_url) if u else None,
            "blocked_at": iso(r.created_at),
        })
    return {"blocks": items}


@router.post("/blocks", status_code=201, summary="Block a member in PingMe")
def add_block(body: BlockIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    target = db.get(GymMember, body.member_id)
    if not target:
        raise ApiError(404, "NOT_FOUND", "Member not found.")
    if target.user_id == user.id:
        raise ApiError(400, "CANNOT_BLOCK_SELF", "You can’t block yourself.")
    # Also remove any existing friendship/request in that gym
    me_m = db.scalar(select(GymMember).where(GymMember.gym_id == target.gym_id, GymMember.user_id == user.id).limit(1))
    if me_m:
        fr = get_friendship(db, target.gym_id, me_m.id, target.id)
        if fr:
            db.delete(fr)
    blk = PingMeBlock(blocker_user_id=user.id, blocked_user_id=target.user_id, gym_id=target.gym_id)
    db.add(blk)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
    return {"blocked": True, "member_id": target.id}


@router.delete("/blocks/{memberId}", status_code=204, summary="Unblock a member in PingMe")
def remove_block(memberId: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    target = db.get(GymMember, memberId)
    target_uid = target.user_id if target else memberId
    db.query(PingMeBlock).filter(
        PingMeBlock.blocker_user_id == user.id,
        PingMeBlock.blocked_user_id == target_uid,
    ).delete()
    db.commit()
    return Response(status_code=204)


@router.post("/reports", status_code=201, summary="Report a member or message in PingMe")
def add_report(body: ReportIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rate_limit(f"pingme:report:{user.id}", 10, 300)
    target = db.get(GymMember, body.member_id)
    if not target:
        raise ApiError(404, "NOT_FOUND", "Member not found.")
    if target.user_id == user.id:
        raise ApiError(400, "CANNOT_REPORT_SELF", "You can’t report yourself.")
    rep = PingMeReport(
        gym_id=target.gym_id,
        reporter_user_id=user.id,
        reported_user_id=target.user_id,
        thread_id=body.thread_id,
        message_id=body.message_id,
        reason=body.reason,
        note=(body.note or "").strip() or None,
    )
    db.add(rep)
    blocked_now = False
    if body.block:
        me_m = db.scalar(select(GymMember).where(GymMember.gym_id == target.gym_id, GymMember.user_id == user.id).limit(1))
        if me_m:
            fr = get_friendship(db, target.gym_id, me_m.id, target.id)
            if fr:
                db.delete(fr)
        db.add(PingMeBlock(blocker_user_id=user.id, blocked_user_id=target.user_id, gym_id=target.gym_id))
        blocked_now = True
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        db.add(rep)
        db.commit()
        blocked_now = body.block
    return {"id": rep.id, "blocked": blocked_now}


# ---------------- WebSocket (real-time delivery, typing, read receipts) ----------------
def _ws_authenticate(token: str | None) -> str | None:
    if not token:
        return None
    try:
        claims = decode_access_token(token)
    except jwt.PyJWTError:
        return None
    with SessionLocal() as db:
        sess = db.get(DbSession, claims.get("sid"))
        if not sess or sess.revoked_at or sess.expires_at < utcnow() or sess.user_id != claims.get("sub"):
            return None
        user = db.get(User, claims.get("sub"))
        if not user or user.deleted_at:
            return None
        return user.id


@ws_router.websocket("/ws")
async def pingme_ws(ws: WebSocket, token: str | None = Query(None)):
    raw_token = token
    if not raw_token:
        auth_hdr = ws.headers.get("authorization") or ""
        if auth_hdr.lower().startswith("bearer "):
            raw_token = auth_hdr[7:].strip()
    user_id = _ws_authenticate(raw_token)
    if not user_id:
        await ws.close(code=4401, reason="Unauthenticated")
        return

    await ws.accept()
    hub.connect(user_id, ws)
    try:
        await ws.send_json({"type": "connected", "user_id": user_id})
        while True:
            data = await ws.receive_json()
            if not isinstance(data, dict):
                continue
            ev_type = data.get("type")
            if ev_type == "ping":
                await ws.send_json({"type": "pong", "at": iso(utcnow())})
            elif ev_type in ("typing", "thread.read"):
                tid = data.get("thread_id")
                if not tid:
                    continue
                with SessionLocal() as db:
                    u = db.get(User, user_id)
                    if not u:
                        continue
                    try:
                        th, gym, me_m, peer_m, peer_u = _load_thread_for_user(db, tid, u)
                    except ApiError:
                        continue
                    if not peer_u or not peer_m or is_blocked_between(db, u.id, peer_u.id):
                        continue
                    if ev_type == "typing":
                        can, _ = evaluate_thread_access(
                            gym=gym, me_user=u, peer_user=peer_u, peer_member=peer_m,
                            is_friend=are_friends(db, gym.id, me_m.id, peer_m.id), blocked=False,
                        )
                        if can:
                            await hub.send(
                                peer_u.id,
                                {"type": "typing", "thread_id": th.id, "member_id": me_m.id, "is_typing": bool(data.get("is_typing", True))},
                            )
                    elif ev_type == "thread.read":
                        now = utcnow()
                        if th.member_a_id == me_m.id:
                            th.member_a_read_at = now
                        else:
                            th.member_b_read_at = now
                        db.commit()
                        await hub.send(
                            peer_u.id,
                            {"type": "thread.read", "thread_id": th.id, "reader_member_id": me_m.id, "read_at": iso(now)},
                        )
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        hub.disconnect(user_id, ws)
