"""“Haven't visited in 14 days” — who gets the nudge, and on which day.

Rules (one list feeds both the daily automation and the schedule the owner sees):
  * active plan (not frozen / on hold), plan ends more than 7 days from now (the expiry reminder covers the rest)
  * has checked in before, and the last check-in was 14+ days ago (members who never scanned aren't "away")
  * one message per absence: nobody is nudged again until they come back and then stay away 14 days again
  * nobody who got any WhatsApp message from the gym in the last 2 days
  * small batches: 5 a day (fixed for every gym, gyms can't change it), longest-away first, so 20 people go out over 4 days
  * only for gyms that really use check-ins (30%+ of active members checked in during the last 30 days);
    otherwise nobody looks "away" just because the desk doesn't scan, and the automation pauses itself.
"""
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Gym, GymMember, GymWhatsApp, User, WaMessage
from app.services.rules import load_states
from app.utils import local_midnight_utc, today_in, tz, utcnow

AWAY_DAYS = 14
PER_DAY = 5               # fixed by us, not a gym setting: keeps every gym's number safe
MIN_ENDS_IN = 7          # plan must run longer than this, or the expiry reminder handles them
GAP_DAYS = 2             # no nudge within 2 days of any other message
MIN_USE_PCT = 30         # gym must check members in for "away" to mean anything
USE_WINDOW = 30


def _aware(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=utcnow().tzinfo)


def away_schedule(db: Session, gym: Gym, cfg: GymWhatsApp | None, settings: dict, running: bool = False) -> dict:
    """running=True: called by the automation itself, so today's batch is today's even past the send hour."""
    now = utcnow()
    z = tz(gym.timezone)
    today = today_in(gym.timezone)
    per_day = PER_DAY
    send_hour = int(settings.get("send_hour", 10))
    on = bool(settings["automations"].get("away_nudge"))
    out = {"enabled": on, "per_day": per_day, "send_hour": send_hour, "paused_reason": None,
           "checkin_use_pct": 0.0, "total": 0, "days_needed": 0, "rows": [],
           "rule": f"Active plan, came before, no check-in for {AWAY_DAYS}+ days, plan ends in more than {MIN_ENDS_IN} days. "
                   f"One message per absence, {per_day} a day, longest away first."}

    states = load_states(db, gym)
    live = {mid: s for mid, s in states.items() if s.status in ("active", "expiring") and s.current}
    members = {gm.id: gm for gm in db.scalars(select(GymMember).where(
        GymMember.gym_id == gym.id, GymMember.status == "active", GymMember.id.in_(list(live) or [""])))}
    if not members:
        out["paused_reason"] = "No members with an active plan yet."
        return out
    used = sum(1 for gm in members.values() if gm.last_checkin_at and _aware(gm.last_checkin_at) >= now - timedelta(days=USE_WINDOW))
    pct = round(used / len(members) * 100, 1)
    out["checkin_use_pct"] = pct
    if pct < MIN_USE_PCT:
        out["paused_reason"] = (f"Paused: only {pct:g}% of active members checked in during the last {USE_WINDOW} days. "
                                "Members only count as away when the gym scans check-ins, so nobody is messaged by mistake.")
        return out
    if cfg is not None and cfg.consent_confirmed_at is None:
        out["paused_reason"] = "Paused: tick the consent box below. This is a promotional message."

    cut = now - timedelta(days=AWAY_DAYS)
    cand = [gm for gm in members.values()
            if gm.last_checkin_at and _aware(gm.last_checkin_at) < cut and _aware(gm.created_at) < cut
            and gm.wa_opted_out_at is None and (live[gm.id].current.end_date - today).days > MIN_ENDS_IN]
    if not cand:
        return out
    ids = [gm.id for gm in cand]
    # already nudged this absence (sent, or waiting in the outbox)
    nudged: dict[str, tuple[datetime, str]] = {}
    last_msg: dict[str, datetime] = {}
    for mid, ev, st, at in db.execute(select(WaMessage.member_id, WaMessage.event, WaMessage.status, WaMessage.created_at).where(
            WaMessage.gym_id == gym.id, WaMessage.member_id.in_(ids), WaMessage.status.notin_(("failed", "cancelled")),
            WaMessage.created_at >= now - timedelta(days=400))):
        at = _aware(at)
        if ev == "away_nudge" and (mid not in nudged or at > nudged[mid][0]):
            nudged[mid] = (at, st)
        if mid not in last_msg or at > last_msg[mid]:
            last_msg[mid] = at

    day0 = local_midnight_utc(today, gym.timezone)
    sent_today = sum(1 for at, _ in nudged.values() if at >= day0)
    local_hour = now.astimezone(z).hour
    first = today if running or (on and local_hour <= send_hour) else today + timedelta(days=1)
    room = {first: per_day - (sent_today if first == today else 0)}

    names = {u.id: u.name for u in db.scalars(select(User).where(User.id.in_([gm.user_id for gm in cand])))}
    rows, waiting = [], []
    for gm in sorted(cand, key=lambda g: _aware(g.last_checkin_at)):
        last = _aware(gm.last_checkin_at)
        base = {"member_id": gm.id, "name": gm.display_name or names.get(gm.user_id) or "Member",
                "member_code": gm.member_code, "last_visit": last.astimezone(z).date().isoformat(),
                "days_away": (today - last.astimezone(z).date()).days,
                "plan_ends": live[gm.id].current.end_date.isoformat()}
        if gm.id in nudged and nudged[gm.id][0] >= last:   # this absence is already handled
            at, st = nudged[gm.id]
            if at >= day0:
                rows.append({**base, "status": "sending" if st in ("queued", "sending") else "sent_today",
                             "send_on": today.isoformat()})
            continue
        lm = last_msg.get(gm.id)
        earliest = first if not lm else max(first, lm.astimezone(z).date() + timedelta(days=GAP_DAYS + 1))
        waiting.append((gm, base, earliest))

    for gm, base, earliest in waiting:
        d = earliest
        while room.setdefault(d, per_day) <= 0:
            d += timedelta(days=1)
        room[d] -= 1
        rows.append({**base, "status": "scheduled", "send_on": d.isoformat()})

    sched = [r for r in rows if r["status"] == "scheduled"]
    out["total"] = len(sched)
    out["days_needed"] = len({r["send_on"] for r in sched})
    out["rows"] = sorted(rows, key=lambda r: (r["send_on"], -r["days_away"]))
    return out


def due_today(db: Session, gym: Gym, cfg: GymWhatsApp, settings: dict) -> list[tuple[GymMember, str]]:
    """(member, dedupe key) for today's batch — used by the automation at the gym's send hour."""
    sc = away_schedule(db, gym, cfg, settings, running=True)
    if sc["paused_reason"]:
        return []
    today = today_in(gym.timezone).isoformat()
    pick = [r for r in sc["rows"] if r["status"] == "scheduled" and r["send_on"] == today]
    if not pick:
        return []
    gms = {gm.id: gm for gm in db.scalars(select(GymMember).where(GymMember.id.in_([r["member_id"] for r in pick])))}
    return [(gms[r["member_id"]], f"away:{r['member_id']}:{r['last_visit']}") for r in pick if r["member_id"] in gms]
