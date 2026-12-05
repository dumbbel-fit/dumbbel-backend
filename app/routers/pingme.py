"""PingMe link: member opt-in and login hand-off (/me/pingme…), and the presence API PingMe's servers call
(/pingme/…, authenticated with the shared PINGME_SECRET). Members' phone numbers never leave DUMBBEL."""
import hmac
from datetime import timedelta

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.deps import current_user
from app.errors import ApiError
from app.models import Checkin, Gym, GymMember, User
from app.services import pingme as pm
from app.services.storage import public_url
from app.utils import iso, utcnow

me = APIRouter(tags=["PingMe"])
service = APIRouter(tags=["PingMe"])

CONSENT = ("PingMe gets your name, photo, gender (if you set it) and the gyms you train at, and sees when you check in. "
           "Your phone number is never shared. You can stop any time.")


def _off():
    if not pm.enabled():
        raise ApiError(404, "PINGME_OFF", "PingMe isn’t available yet.")


@me.get("/me/pingme", summary="PingMe for this member: available? opted in? who's training at their gym right now")
def status(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not pm.enabled():
        return {"enabled": False}
    here = pm.inside_now(db, user)
    return {"enabled": True, "opted_in": bool(user.pingme_opted_in_at), "consent": CONSENT,
            "inside": {"gym_id": here[0].id, "gym_name": here[0].name, "training_now": pm.count_inside(db, here[0])} if here else None}


class LinkIn(BaseModel):
    to: str | None = Field(None, pattern=r"^(floor|home)$", description="Where PingMe should open: the gym's Live Floor or home")
    gym_id: str | None = None


@me.post("/me/pingme/opt-in", summary="Member agrees to share their gym identity and presence with PingMe; returns the login link")
def opt_in(body: LinkIn | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _off()
    user.pingme_opted_in_at = user.pingme_opted_in_at or utcnow()
    db.commit()
    b = body or LinkIn()
    return {"opted_in": True, "url": pm.login_url(db, user, b.to, b.gym_id)}


@me.post("/me/pingme/link", summary="A fresh 5-minute login link into PingMe (opted-in members only)")
def link(body: LinkIn | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _off()
    if not user.pingme_opted_in_at:
        raise ApiError(409, "PINGME_NOT_OPTED_IN", "Turn on PingMe first.")
    b = body or LinkIn()
    return {"url": pm.login_url(db, user, b.to, b.gym_id)}


@me.post("/me/pingme/opt-out", status_code=204, summary="Stop sharing with PingMe (PingMe is told to drop this member)")
def opt_out(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.pingme_opted_in_at:
        user.pingme_opted_in_at = None
        db.commit()
        pm.opted_out(user)


# ---------------------------------------------------------------- called by PingMe's servers
def pingme_service(x_pingme_key: str | None = Header(None)):
    if not pm.enabled() or not x_pingme_key or not hmac.compare_digest(x_pingme_key, settings.pingme_secret):
        raise ApiError(401, "UNAUTHENTICATED", "Bad PingMe key.")


@service.get("/pingme/gyms/{gymId}/present", dependencies=[Depends(pingme_service)],
             summary="Who is training at this gym right now (opted-in members only) and how many in total",
             description="For PingMe's Live Floor. `members` lists only members who opted in to PingMe; "
                         "`training_now` counts everyone inside (a number, no names).")
def present(gymId: str, db: Session = Depends(get_db)):
    gym = db.get(Gym, gymId)
    if not gym or gym.status != "active" or gym.is_test:
        raise ApiError(404, "NOT_FOUND", "That gym wasn’t found.")
    mins = pm.session_min(gym)
    since = utcnow() - timedelta(minutes=mins)
    rows = db.execute(select(User, Checkin.at).join(GymMember, GymMember.user_id == User.id)
                      .join(Checkin, Checkin.member_id == GymMember.id)
                      .where(Checkin.gym_id == gym.id, Checkin.result == "success", Checkin.at >= since,
                             User.pingme_opted_in_at.is_not(None), User.deleted_at.is_(None))
                      .order_by(Checkin.at.desc())).all()
    seen, members = set(), []
    for u, at in rows:
        if u.id in seen:
            continue
        seen.add(u.id)
        members.append({"member": pm.member_ref(u.id), "name": (u.name or "").strip() or "Member",
                        "photo": public_url(u.photo_url) if u.photo_url else None, "gender": u.gender,
                        "since": iso(at), "until": iso(pm._aware(at) + timedelta(minutes=mins))})
    return {"gym": pm._gym_card(gym), "training_now": pm.count_inside(db, gym), "members": members}
