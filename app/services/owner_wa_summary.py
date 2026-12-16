"""Automatic Daily (6:00 PM IST) and Monthly (1st of month, 9:00 AM IST) gym owner summaries via WhatsApp.

Safety rules (zero disruption to existing WhatsApp connections):
- Only runs for gyms with an active, connected WhatsApp link (provider='web', status='connected').
- Compares the gym owner's mobile number with the gym's connected WhatsApp number (last 10 digits).
  If they are the SAME number (or either is missing), skips silently so a number never messages itself.
- Enqueues through the standard `wa_messages` outbox with a unique `dedupe_key` per day/month, so the
  existing queue worker handles pacing (12-35 s gap), daily cap, quiet hours, and reconnect backoff.
"""
import logging
import re
from collections import Counter
from datetime import date, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.db import session_scope
from app.models import (Checkin, Gym, GymMember, GymWhatsApp, Membership, Payment, UpiPaymentRequest, User, WaMessage)
from app.services.rules import PLAN_DENIALS, load_states
from app.utils import local_midnight_utc, rupees, today_in, utcnow

log = logging.getLogger("dumbbel.wa.owner_summary")

OWNER_DIGEST_EVENTS = ("owner_daily_summary", "owner_monthly_summary")


def _digits10(phone: str | None) -> str | None:
    d = re.sub(r"\D", "", phone or "")
    return d[-10:] if len(d) >= 10 else None


def same_phone(owner_phone: str | None, wa_phone: str | None) -> bool:
    """True when both numbers are the same mobile number, or when either is missing (safe-skip)."""
    a, b = _digits10(owner_phone), _digits10(wa_phone)
    if not a or not b:
        return True
    return a == b


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    start = date(year, month, 1)
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    return start, nxt


def _prev_month(d: date) -> tuple[int, int]:
    return (d.year - 1, 12) if d.month == 1 else (d.year, d.month - 1)


def _method_breakdown(db: Session, gym_id: str, start_utc, end_utc) -> dict[str, int]:
    rows = db.execute(select(Payment.method, func.coalesce(func.sum(Payment.amount_paise), 0))
                      .where(Payment.gym_id == gym_id, Payment.status == "recorded",
                             Payment.paid_at >= start_utc, Payment.paid_at < end_utc)
                      .group_by(Payment.method)).all()
    return {m: int(s or 0) for m, s in rows if int(s or 0) > 0}


def build_daily_summary(db: Session, gym: Gym, today: date | None = None) -> str:
    """Build a crisp, readable end-of-day WhatsApp report for the gym owner."""
    today = today or today_in(gym.timezone)
    day_start = local_midnight_utc(today, gym.timezone)
    day_end = local_midnight_utc(today + timedelta(days=1), gym.timezone)
    m_start = local_midnight_utc(today.replace(day=1), gym.timezone)

    # Money today & month-to-date
    pay_today_n, pay_today_sum = db.execute(
        select(func.count(), func.coalesce(func.sum(Payment.amount_paise), 0))
        .where(Payment.gym_id == gym.id, Payment.status == "recorded",
               Payment.paid_at >= day_start, Payment.paid_at < day_end)).one()
    pay_today_n, pay_today_sum = int(pay_today_n or 0), int(pay_today_sum or 0)
    by_method = _method_breakdown(db, gym.id, day_start, day_end)
    month_sum = int(db.scalar(
        select(func.coalesce(func.sum(Payment.amount_paise), 0))
        .where(Payment.gym_id == gym.id, Payment.status == "recorded",
               Payment.paid_at >= m_start, Payment.paid_at < day_end)) or 0)

    # Activity today
    visits_today = int(db.scalar(
        select(func.count()).select_from(Checkin)
        .where(Checkin.gym_id == gym.id, Checkin.local_date == today, Checkin.result == "success")) or 0)
    unique_today = int(db.scalar(
        select(func.count(func.distinct(Checkin.member_id)))
        .where(Checkin.gym_id == gym.id, Checkin.local_date == today, Checkin.result == "success")) or 0)
    denied_today = int(db.scalar(
        select(func.count(func.distinct(Checkin.member_id)))
        .where(Checkin.gym_id == gym.id, Checkin.local_date == today, Checkin.result.in_(PLAN_DENIALS))) or 0)
    new_today = int(db.scalar(
        select(func.count()).select_from(GymMember)
        .where(GymMember.gym_id == gym.id, GymMember.status == "active", GymMember.source != "import",
               GymMember.created_at >= day_start, GymMember.created_at < day_end)) or 0)

    from app.routers.staff import first_plan_at
    today_ms = db.execute(
        select(Membership.member_id, Membership.created_at)
        .join(GymMember, GymMember.id == Membership.member_id)
        .where(Membership.gym_id == gym.id, GymMember.status == "active",
               Membership.created_at >= day_start, Membership.created_at < day_end,
               Membership.source != "import", Membership.state != "cancelled")).all()
    fp = first_plan_at(db, list({mid for mid, _ in today_ms}))
    renewals_today = len({mid for mid, created in today_ms if fp.get(mid) is not None and fp[mid] < created})

    # Live member snapshot & dues
    member_ids = db.scalars(select(GymMember.id).where(GymMember.gym_id == gym.id, GymMember.status == "active")).all()
    states = load_states(db, gym, member_ids) if member_ids else {}
    sc = Counter(s.status for s in states.values())
    active_members = sc.get("active", 0) + sc.get("expiring", 0)
    expiring_7d = sc.get("expiring", 0)
    dues_members = sum(1 for s in states.values() if s.due_paise > 0)
    dues_paise = sum(s.due_paise for s in states.values() if s.due_paise > 0)
    upi_pending = int(db.scalar(
        select(func.count()).select_from(UpiPaymentRequest)
        .where(UpiPaymentRequest.gym_id == gym.id, or_(
            UpiPaymentRequest.status == "claimed",
            and_(UpiPaymentRequest.auto_confirmed.is_(True), UpiPaymentRequest.status == "verified",
                 UpiPaymentRequest.checked_at.is_(None))))) or 0)

    # Format cleanly for WhatsApp
    method_parts = [f"{k.upper()} {rupees(v)}" for k, v in sorted(by_method.items(), key=lambda x: -x[1])]
    pay_line = f"• Collected today: *{rupees(pay_today_sum)}*"
    if pay_today_n:
        pay_line += f" ({pay_today_n} payment{'s' if pay_today_n != 1 else ''}"
        if method_parts:
            pay_line += f" · {', '.join(method_parts)}"
        pay_line += ")"
    else:
        pay_line += " (no payments yet)"

    checkin_line = f"• Check-ins: *{visits_today}*" + (f" ({unique_today} unique)" if visits_today > unique_today else "")

    lines = [
        f"*{gym.name} — Daily Summary*",
        f"_{today.strftime('%a, %d %b %Y')}_",
        "",
        "*💰 Money*",
        pay_line,
        f"• {today.strftime('%b')} so far: *{rupees(month_sum)}*",
        f"• Pending dues: *{rupees(dues_paise)}*" + (f" ({dues_members} member{'s' if dues_members != 1 else ''})" if dues_members else " (all clear)"),
        "",
        "*🏋️ Today’s Activity*",
        checkin_line,
        f"• New joins: *{new_today}*  |  Renewals: *{renewals_today}*",
        f"• Active members: *{active_members}*",
    ]

    alerts = []
    if expiring_7d:
        alerts.append(f"• *{expiring_7d}* plan{'s' if expiring_7d != 1 else ''} ending in the next 7 days")
    if denied_today:
        alerts.append(f"• *{denied_today}* member{'s' if denied_today != 1 else ''} tried to check in on an expired plan today")
    if upi_pending:
        alerts.append(f"• *{upi_pending}* UPI payment{'s' if upi_pending != 1 else ''} waiting to verify")
    if alerts:
        lines += ["", "*⚡ Needs Attention*", *alerts]

    lines += ["", "Open dashboard: https://dumbbel.fit/admin"]
    return "\n".join(lines)


def build_monthly_summary(db: Session, gym: Gym, year: int, month: int) -> str:
    """Build a complete previous-month performance report for the gym owner."""
    m_start_d, m_end_d = _month_bounds(year, month)
    m_start = local_midnight_utc(m_start_d, gym.timezone)
    m_end = local_midnight_utc(m_end_d, gym.timezone)
    py, pm = _prev_month(m_start_d)
    p_start_d, p_end_d = _month_bounds(py, pm)
    p_start = local_midnight_utc(p_start_d, gym.timezone)
    p_end = local_midnight_utc(p_end_d, gym.timezone)

    rev_paise = int(db.scalar(
        select(func.coalesce(func.sum(Payment.amount_paise), 0))
        .where(Payment.gym_id == gym.id, Payment.status == "recorded", Payment.source != "import",
               Payment.paid_at >= m_start, Payment.paid_at < m_end)) or 0)
    prev_rev_paise = int(db.scalar(
        select(func.coalesce(func.sum(Payment.amount_paise), 0))
        .where(Payment.gym_id == gym.id, Payment.status == "recorded", Payment.source != "import",
               Payment.paid_at >= p_start, Payment.paid_at < p_end)) or 0)
    by_method = _method_breakdown(db, gym.id, m_start, m_end)

    new_members = int(db.scalar(
        select(func.count()).select_from(GymMember)
        .where(GymMember.gym_id == gym.id, GymMember.status == "active", GymMember.source != "import",
               GymMember.created_at >= m_start, GymMember.created_at < m_end)) or 0)

    from app.routers.staff import first_plan_at
    month_ms = db.execute(
        select(Membership.member_id, Membership.created_at)
        .join(GymMember, GymMember.id == Membership.member_id)
        .where(Membership.gym_id == gym.id, GymMember.status == "active",
               Membership.created_at >= m_start, Membership.created_at < m_end,
               Membership.source != "import", Membership.state != "cancelled")).all()
    fp = first_plan_at(db, list({mid for mid, _ in month_ms}))
    renewals = len({mid for mid, created in month_ms if fp.get(mid) is not None and fp[mid] < created})

    visits = int(db.scalar(
        select(func.count()).select_from(Checkin)
        .where(Checkin.gym_id == gym.id, Checkin.result == "success",
               Checkin.local_date >= m_start_d, Checkin.local_date < m_end_d)) or 0)
    unique_visitors = int(db.scalar(
        select(func.count(func.distinct(Checkin.member_id)))
        .where(Checkin.gym_id == gym.id, Checkin.result == "success",
               Checkin.local_date >= m_start_d, Checkin.local_date < m_end_d)) or 0)

    member_ids = db.scalars(select(GymMember.id).where(GymMember.gym_id == gym.id, GymMember.status == "active")).all()
    states = load_states(db, gym, member_ids) if member_ids else {}
    sc = Counter(s.status for s in states.values())
    active_members = sc.get("active", 0) + sc.get("expiring", 0)
    expiring_7d = sc.get("expiring", 0)
    dues_members = sum(1 for s in states.values() if s.due_paise > 0)
    dues_paise = sum(s.due_paise for s in states.values() if s.due_paise > 0)

    score_line = None
    focus_tip = None
    try:
        from app.services.gym_score import gym_score
        gs = gym_score(db, gym)
        if gs.get("score") is not None:
            chg = gs.get("change")
            chg_txt = f" ({'+' if chg > 0 else ''}{chg} vs prior)" if chg else ""
            score_line = f"• Gym score: *{gs['score']}/100* ({gs['grade']}){chg_txt}"
            if gs.get("focus"):
                fp_part = next((p for p in gs["parts"] if p["key"] == gs["focus"]), None)
                if fp_part:
                    focus_tip = f"• Focus on *{fp_part['label'].lower()}*: {fp_part['tip']}"
    except Exception:
        pass

    delta_txt = ""
    if prev_rev_paise:
        pct = round((rev_paise - prev_rev_paise) / prev_rev_paise * 100)
        delta_txt = f" ({'+' if pct >= 0 else ''}{pct}% vs {p_start_d.strftime('%b')})"
    method_parts = [f"{k.upper()} {rupees(v)}" for k, v in sorted(by_method.items(), key=lambda x: -x[1])]

    lines = [
        f"*{gym.name} — {m_start_d.strftime('%B %Y')} Summary*",
        "",
        "*💰 Revenue*",
        f"• Total collected: *{rupees(rev_paise)}*{delta_txt}",
    ]
    if method_parts:
        lines.append(f"• Breakdown: {', '.join(method_parts)}")
    lines.append(f"• Pending dues now: *{rupees(dues_paise)}*" + (f" ({dues_members} member{'s' if dues_members != 1 else ''})" if dues_members else " (all clear)"))

    lines += [
        "",
        "*👥 Members & Growth*",
        f"• Active members: *{active_members}*",
        f"• New joins: *{new_members}*  |  Renewals: *{renewals}*",
        "",
        "*🏋️ Engagement*",
        f"• Total check-ins: *{visits}* ({unique_visitors} unique members)",
    ]
    if score_line:
        lines.append(score_line)

    next_steps = []
    if expiring_7d:
        next_steps.append(f"• *{expiring_7d}* plan{'s' if expiring_7d != 1 else ''} ending in the next 7 days")
    if focus_tip:
        next_steps.append(focus_tip)
    if next_steps:
        lines += ["", "*🎯 Focus for This Month*", *next_steps]

    lines += ["", "Full report: https://dumbbel.fit/admin/reports"]
    return "\n".join(lines)


def _enqueue_for_gym(db: Session, gym: Gym, cfg: GymWhatsApp, event: str, dedupe_key: str, body: str) -> bool:
    from app.services.whatsapp import wa_number
    owner = db.get(User, gym.owner_user_id) if gym.owner_user_id else None
    if not owner or not owner.phone:
        return False
    # CRITICAL: never send to the gym's own connected WhatsApp number
    if same_phone(owner.phone, cfg.display_phone):
        log.info("owner wa summary skipped for gym=%s (%s): owner phone matches connected WA number", gym.id, event)
        return False
    to_phone = wa_number(owner.phone)
    if not to_phone:
        return False
    exists = db.scalar(select(WaMessage.id).where(WaMessage.gym_id == gym.id, WaMessage.dedupe_key == dedupe_key).limit(1))
    if exists:
        return False
    db.add(WaMessage(
        gym_id=gym.id,
        member_id=None,
        membership_id=None,
        phone=to_phone,
        event=event,
        category="UTILITY",
        template_key=event,
        vars={},
        body=body,
        status="queued",
        next_attempt_at=utcnow(),
        dedupe_key=dedupe_key,
        trigger="auto",
    ))
    return True


def run_owner_daily_summaries() -> int:
    """Queue 6:00 PM IST daily WhatsApp summaries for eligible connected gyms."""
    from app.services.whatsapp import is_connected
    queued = 0
    with session_scope() as db:
        cfgs = db.scalars(select(GymWhatsApp).where(GymWhatsApp.status == "connected", GymWhatsApp.provider == "web")).all()
        gym_ids = [c.gym_id for c in cfgs]
    for gid in gym_ids:
        try:
            with session_scope() as db:
                gym = db.get(Gym, gid)
                cfg = db.get(GymWhatsApp, gid)
                if not gym or gym.status != "active" or not is_connected(cfg) or cfg.provider != "web":
                    continue
                if (cfg.settings or {}).get("owner_daily_summary") is False:
                    continue
                today = today_in(gym.timezone)
                dedupe = f"owner_daily:{today.isoformat()}"
                # Skip building expensive queries if already queued or same phone
                owner = db.get(User, gym.owner_user_id) if gym.owner_user_id else None
                if not owner or same_phone(owner.phone, cfg.display_phone):
                    continue
                if db.scalar(select(WaMessage.id).where(WaMessage.gym_id == gid, WaMessage.dedupe_key == dedupe).limit(1)):
                    continue
                body = build_daily_summary(db, gym, today)
                if _enqueue_for_gym(db, gym, cfg, "owner_daily_summary", dedupe, body):
                    queued += 1
        except Exception as e:
            log.error("owner daily wa summary failed for gym=%s: %s", gid, e)
    if queued:
        log.info("queued %d daily owner WhatsApp summary(s)", queued)
    return queued


def run_owner_monthly_summaries() -> int:
    """Queue 1st-of-month 9:00 AM IST monthly WhatsApp summaries for eligible connected gyms."""
    from app.services.whatsapp import is_connected
    queued = 0
    with session_scope() as db:
        cfgs = db.scalars(select(GymWhatsApp).where(GymWhatsApp.status == "connected", GymWhatsApp.provider == "web")).all()
        gym_ids = [c.gym_id for c in cfgs]
    for gid in gym_ids:
        try:
            with session_scope() as db:
                gym = db.get(Gym, gid)
                cfg = db.get(GymWhatsApp, gid)
                if not gym or gym.status != "active" or not is_connected(cfg) or cfg.provider != "web":
                    continue
                if (cfg.settings or {}).get("owner_monthly_summary") is False:
                    continue
                today = today_in(gym.timezone)
                yr, mo = _prev_month(today)
                dedupe = f"owner_monthly:{yr}-{mo:02d}"
                owner = db.get(User, gym.owner_user_id) if gym.owner_user_id else None
                if not owner or same_phone(owner.phone, cfg.display_phone):
                    continue
                if db.scalar(select(WaMessage.id).where(WaMessage.gym_id == gid, WaMessage.dedupe_key == dedupe).limit(1)):
                    continue
                body = build_monthly_summary(db, gym, yr, mo)
                if _enqueue_for_gym(db, gym, cfg, "owner_monthly_summary", dedupe, body):
                    queued += 1
        except Exception as e:
            log.error("owner monthly wa summary failed for gym=%s: %s", gid, e)
    if queued:
        log.info("queued %d monthly owner WhatsApp summary(s)", queued)
    return queued
