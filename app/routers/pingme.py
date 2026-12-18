"""PingMe inside DUMBBEL — check-in-gated 1-to-1 gym messaging REST & WebSocket API."""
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
    active_session_for_member,
    active_session_for_user,
    blocked_user_ids,
    evaluate_thread_access,
    get_or_create_thread,
    gym_pingme_enabled,
    hub,
    is_blocked_between,
    lock_error_for_reason,
    make_preview,
    present_members_in_gym,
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
    visible: bool = Field(..., description="Show me on PingMe when I check in at a gym")


class OpenThreadIn(BaseModel):
    member_id: str = Field(..., description="Target GymMember id of someone currently checked in at the same gym")
    gym_id: str | None = Field(None, description="Optional gym id (defaults to your currently checked-in gym)")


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
    me_sess = active_session_for_member(db, me_member, gym, now=now)
    peer_sess = active_session_for_member(db, peer_member, gym, now=now) if peer_member else None
    blocked = is_blocked_between(db, me_user.id, peer_user.id) if peer_user else False
    unread = thread_unread_count(db, th, me_member.id)
    return ser_thread(
        db, th, gym=gym, me_user=me_user, me_member=me_member, peer_member=peer_member,
        peer_user=peer_user, me_session=me_sess, peer_session=peer_sess, blocked=blocked, unread=unread,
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


# ---------------- Endpoints ----------------
@router.get("/status", summary="Current PingMe check-in presence, visibility, and unread count")
def pingme_status(user: User = Depends(current_user), db: Session = Depends(get_db)):
    now = utcnow()
    sess = active_session_for_user(db, user, now=now)
    inside = None
    if sess and gym_pingme_enabled(sess.gym):
        blocked = blocked_user_ids(db, user.id)
        people = present_members_in_gym(db, sess.gym, exclude_user_id=user.id, blocked_ids=blocked, now=now)
        inside = {
            "gym_id": sess.gym.id,
            "gym_name": sess.gym.name,
            "area": sess.gym.area,
            "city": sess.gym.city,
            "member_id": sess.member.id,
            "checked_in_at": iso(sess.checked_in_at),
            "until": iso(sess.until),
            "remaining_sec": max(0, int((sess.until - now).total_seconds())),
            "people_here": len(people),
        }

    threads, my_members = _my_threads_query(db, user)
    unread_total = 0
    active_threads = 0
    if threads:
        peer_mids = [
            th.member_b_id if th.member_a_id in my_members else th.member_a_id
            for th in threads
        ]
        peer_members = {m.id: m for m in db.scalars(select(GymMember).where(GymMember.id.in_(peer_mids)))}
        peer_users = {
            u.id: u for u in db.scalars(select(User).where(User.id.in_([m.user_id for m in peer_members.values()] or [""])))
        }
        gyms = {g.id: g for g in db.scalars(select(Gym).where(Gym.id.in_({th.gym_id for th in threads})))}
        blocked = blocked_user_ids(db, user.id)
        for th in threads:
            me_m = my_members.get(th.member_a_id) or my_members.get(th.member_b_id)
            if not me_m:
                continue
            unread_total += thread_unread_count(db, th, me_m.id)
            g = gyms.get(th.gym_id)
            peer_m = peer_members.get(th.member_b_id if th.member_a_id == me_m.id else th.member_a_id)
            peer_u = peer_users.get(peer_m.user_id) if peer_m else None
            if g and peer_m and peer_u and peer_u.id not in blocked:
                me_s = active_session_for_member(db, me_m, g, now=now)
                peer_s = active_session_for_member(db, peer_m, g, now=now)
                can, _ = evaluate_thread_access(
                    gym=g, me_user=user, peer_user=peer_u, peer_member=peer_m,
                    me_session=me_s, peer_session=peer_s, blocked=False,
                )
                if can:
                    active_threads += 1

    return {
        "visible": bool(user.pingme_visible),
        "inside": inside,
        "unread_count": unread_total,
        "active_thread_count": active_threads,
    }


@router.patch("/settings", summary="Toggle PingMe visibility on/off")
def patch_settings(body: PingMeSettingsIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    user.pingme_visible = bool(body.visible)
    db.commit()
    return {"visible": bool(user.pingme_visible)}


@router.get("/floor", summary="People currently checked in at your gym (requires active check-in)")
def floor(gym_id: str | None = Query(None), user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.pingme_visible:
        raise ApiError(403, "PINGME_HIDDEN", "Turn on PingMe visibility to see who’s checked in at the gym.")
    now = utcnow()
    sess = active_session_for_user(db, user, gym_id=gym_id, now=now)
    if not sess:
        raise ApiError(
            403,
            "PINGME_CHECKIN_REQUIRED",
            "Check in at your gym first to see and chat with people who are checked in right now.",
        )
    if not gym_pingme_enabled(sess.gym):
        raise ApiError(403, "PINGME_DISABLED", f"PingMe messaging is turned off at {sess.gym.name}.")

    blocked = blocked_user_ids(db, user.id)
    present = present_members_in_gym(db, sess.gym, exclude_user_id=user.id, blocked_ids=blocked, now=now)

    # Map existing 1-to-1 thread ids so the UI can jump straight into an existing chat
    peer_mids = [m.id for m, _, _, _ in present]
    thread_by_peer: dict[str, str] = {}
    if peer_mids:
        existing = db.scalars(
            select(PingMeThread).where(
                PingMeThread.gym_id == sess.gym.id,
                or_(
                    (PingMeThread.member_a_id == sess.member.id) & (PingMeThread.member_b_id.in_(peer_mids)),
                    (PingMeThread.member_b_id == sess.member.id) & (PingMeThread.member_a_id.in_(peer_mids)),
                ),
            )
        ).all()
        for th in existing:
            pid = th.member_b_id if th.member_a_id == sess.member.id else th.member_a_id
            thread_by_peer[pid] = th.id

    return {
        "gym": {"id": sess.gym.id, "name": sess.gym.name, "area": sess.gym.area, "city": sess.gym.city},
        "my_session": {
            "member_id": sess.member.id,
            "checked_in_at": iso(sess.checked_in_at),
            "until": iso(sess.until),
            "remaining_sec": max(0, int((sess.until - now).total_seconds())),
        },
        "total_here": len(present),
        "members": [
            {
                "member_id": m.id,
                "name": m.display_name,
                "photo_url": storage.public_url(u.photo_url),
                "gender": u.gender,
                "checked_in_at": iso(at),
                "until": iso(until),
                "is_online": hub.is_online(u.id),
                "thread_id": thread_by_peer.get(m.id),
            }
            for m, u, at, until in present
        ],
    }


@router.get("/threads", summary="List your PingMe 1-to-1 chats (past chats stay read-only after check-in expires)")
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
        me_s = active_session_for_member(db, me_m, g, now=now)
        peer_s = active_session_for_member(db, peer_m, g, now=now) if peer_m else None
        is_blk = bool(peer_u and peer_u.id in blocked)
        items.append(
            ser_thread(
                db, th, gym=g, me_user=user, me_member=me_m, peer_member=peer_m, peer_user=peer_u,
                me_session=me_s, peer_session=peer_s, blocked=is_blk,
                unread=thread_unread_count(db, th, me_m.id),
            )
        )
    return {"threads": items}


@router.post("/threads", summary="Start or open a 1-to-1 chat with someone currently checked in at your gym")
def open_thread(body: OpenThreadIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rate_limit(f"pingme:open:{user.id}", 30, 60)
    if not user.pingme_visible:
        raise ApiError(403, "PINGME_HIDDEN", "Turn on PingMe visibility to start chatting.")
    now = utcnow()
    sess = active_session_for_user(db, user, gym_id=body.gym_id, now=now)
    if not sess:
        raise ApiError(
            403,
            "PINGME_CHECKIN_REQUIRED",
            "Check in at your gym first to chat with people who are checked in.",
        )
    if not gym_pingme_enabled(sess.gym):
        raise ApiError(403, "PINGME_DISABLED", f"PingMe messaging is turned off at {sess.gym.name}.")

    peer_member = db.get(GymMember, body.member_id)
    if not peer_member or peer_member.gym_id != sess.gym.id:
        raise ApiError(404, "NOT_FOUND", "That member wasn’t found at this gym.")
    if peer_member.user_id == user.id:
        raise ApiError(400, "CANNOT_MESSAGE_SELF", "You can’t start a chat with yourself.")
    peer_user = db.get(User, peer_member.user_id)
    if not peer_user or peer_user.deleted_at is not None:
        raise ApiError(404, "NOT_FOUND", "That member isn’t available.")
    if is_blocked_between(db, user.id, peer_user.id):
        raise ApiError(403, "PINGME_BLOCKED", "You can’t message this member.")

    peer_sess = active_session_for_member(db, peer_member, sess.gym, now=now)
    can, reason = evaluate_thread_access(
        gym=sess.gym, me_user=user, peer_user=peer_user, peer_member=peer_member,
        me_session=sess, peer_session=peer_sess, blocked=False,
    )
    if not can:
        raise lock_error_for_reason(reason or "peer_left", sess.gym.name)

    th = get_or_create_thread(db, sess.gym.id, sess.member.id, peer_member.id)
    db.commit()
    return {
        "thread": ser_thread(
            db, th, gym=sess.gym, me_user=user, me_member=sess.member, peer_member=peer_member,
            peer_user=peer_user, me_session=sess, peer_session=peer_sess, blocked=False,
            unread=thread_unread_count(db, th, sess.member.id),
        )
    }


@router.get("/threads/{threadId}/messages", summary="Get messages in a 1-to-1 chat (works read-only after session expires)")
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
             summary="Send a 1-to-1 message (requires both members to be checked in at the same gym)")
def send_message(threadId: str, body: SendMessageIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rate_limit(f"pingme:msg:{user.id}", 30, 60)
    text_body = (body.body or "").strip()
    if not text_body:
        raise validation({"body": "Message can’t be empty."})
    if len(text_body) > MAX_MESSAGE_LEN:
        raise validation({"body": f"Message is too long (max {MAX_MESSAGE_LEN} characters)."})

    now = utcnow()
    th, gym, me_member, peer_member, peer_user = _load_thread_for_user(db, threadId, user)
    me_sess = active_session_for_member(db, me_member, gym, now=now)
    peer_sess = active_session_for_member(db, peer_member, gym, now=now) if peer_member else None
    blocked = is_blocked_between(db, user.id, peer_user.id) if peer_user else False

    can, reason = evaluate_thread_access(
        gym=gym, me_user=user, peer_user=peer_user, peer_member=peer_member,
        me_session=me_sess, peer_session=peer_sess, blocked=blocked,
    )
    if not can:
        raise lock_error_for_reason(reason or "checkin_required", gym.name)

    # Dedupe retries by client_id if supplied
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
                    peer_user=peer_user, me_session=me_sess, peer_session=peer_sess, blocked=False,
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

    # Real-time delivery via WebSocket to peer (and sender's other devices)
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
            peer_user=peer_user, me_session=me_sess, peer_session=peer_sess, blocked=False,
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
        db.add(PingMeBlock(blocker_user_id=user.id, blocked_user_id=target.user_id, gym_id=target.gym_id))
        blocked_now = True
    try:
        db.commit()
    except IntegrityError:
        # Block already existed; still record the report cleanly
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
                    if not peer_u or is_blocked_between(db, u.id, peer_u.id):
                        continue
                    if ev_type == "typing":
                        me_s = active_session_for_member(db, me_m, gym)
                        peer_s = active_session_for_member(db, peer_m, gym) if peer_m else None
                        can, _ = evaluate_thread_access(
                            gym=gym, me_user=u, peer_user=peer_u, peer_member=peer_m,
                            me_session=me_s, peer_session=peer_s, blocked=False,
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
