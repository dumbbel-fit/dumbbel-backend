"""Extra context for Ask DUMBBEL (all counts and ₹ totals — never member names), member lists answered locally,
and the follow-ups / dashboard links shown under each answer."""
import re
from collections import Counter
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.rules import LIVE, load_states
from app.utils import local_midnight_utc, rupees, today_in, utcnow

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _hour(h: int) -> str:
    return f"{(h % 12) or 12} {'am' if h < 12 else 'pm'}"


def more_facts(db: Session, gym) -> dict:
    """A fuller picture of the gym for the AI: today, the last 6 months, plans, payments, visits, app, staff, automation."""
    g, tz = gym.id, gym.timezone
    td = today_in(tz)
    now = utcnow()
    q = lambda sql, **p: db.execute(text(sql), {"g": g, **p}).all()  # noqa: E731
    one = lambda sql, **p: db.execute(text(sql), {"g": g, **p}).scalar()  # noqa: E731
    day0 = local_midnight_utc(td, tz)
    m0 = local_midnight_utc(td.replace(day=1), tz)

    ids = [r[0] for r in q("SELECT id FROM gym_members WHERE gym_id=:g AND status='active'")]
    states = load_states(db, gym, ids) if ids else {}
    st = Counter(s.status if s.current else "no_plan" for s in states.values())
    active_count = st["active"] + st["expiring"]
    status = {"members_on_books": len(ids), "active_members": active_count, "with_live_plan": sum(st[k] for k in LIVE),
              "plan_ends_within_7_days": st["expiring"], "expired_not_renewed": st["expired"], "frozen": st["frozen"],
              "paused_access": st["suspended"], "starts_soon": st["upcoming"], "no_plan": st["no_plan"],
              "members_with_dues": sum(1 for s in states.values() if s.due_paise > 0),
              "dues_total": rupees(sum(s.due_paise for s in states.values())),
              "advance_money_held": rupees(sum(s.credit_paise for s in states.values()))}

    day_end = local_midnight_utc(td + timedelta(days=1), tz)
    col_month_paise = int(one("SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE gym_id=:g AND status='recorded' AND paid_at >= :s AND paid_at < :e", s=m0, e=day_end) or 0)
    days_in_month = ((td.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)).day
    projected_month_paise = int(round(col_month_paise / max(1, td.day) * days_in_month)) if col_month_paise else 0
    today = {"collected_today": rupees(int(one("SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE gym_id=:g AND status='recorded' AND paid_at >= :s AND paid_at < :e", s=day0, e=day_end) or 0)),
             "payments_today": int(one("SELECT COUNT(*) FROM payments WHERE gym_id=:g AND status='recorded' AND paid_at >= :s AND paid_at < :e", s=day0, e=day_end) or 0),
             "members_checked_in_today": int(one("SELECT COUNT(DISTINCT member_id) FROM checkins WHERE gym_id=:g AND local_date=:d AND result='success'", d=td) or 0),
             "total_checkins_today": int(one("SELECT COUNT(*) FROM checkins WHERE gym_id=:g AND local_date=:d AND result='success'", d=td) or 0),
             "inside_now_last_90_min": int(one("SELECT COUNT(DISTINCT member_id) FROM checkins WHERE gym_id=:g AND result='success' AND at >= :s",
                                               s=now - timedelta(minutes=90)) or 0),
             "stopped_at_door_today": int(one("SELECT COUNT(*) FROM checkins WHERE gym_id=:g AND local_date=:d AND result NOT IN ('success','duplicate')", d=td) or 0),
             "collected_this_month": rupees(col_month_paise),
             "projected_month_end_at_current_pace": rupees(projected_month_paise)}

    months = []
    for k in range(5, -1, -1):
        y, mo = td.year, td.month - k
        while mo < 1:
            y, mo = y - 1, mo + 12
        a = td.replace(year=y, month=mo, day=1)
        b = (a.replace(day=28) + timedelta(days=4)).replace(day=1)
        sa, sb = local_midnight_utc(a, tz), local_midnight_utc(b, tz)
        months.append({"month": a.strftime("%b %Y") + (" (so far)" if k == 0 else ""),
                       "collected": rupees(int(one("SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE gym_id=:g AND status='recorded' AND source<>'import' AND paid_at >= :a AND paid_at < :b", a=sa, b=sb) or 0)),
                       "new_members": int(one("SELECT COUNT(*) FROM gym_members WHERE gym_id=:g AND status='active' AND source<>'import' AND created_at >= :a AND created_at < :b", a=sa, b=sb) or 0),
                       "plans_sold": int(one("SELECT COUNT(*) FROM memberships WHERE gym_id=:g AND source<>'import' AND state<>'cancelled' AND created_at >= :a AND created_at < :b", a=sa, b=sb) or 0),
                       "check_ins": int(one("SELECT COUNT(*) FROM checkins WHERE gym_id=:g AND result='success' AND local_date >= :a AND local_date < :b", a=a, b=b) or 0)})

    plans = [{"plan": r[0], "days": int(r[1]), "price": rupees(int(r[2])), "members_on_it_now": int(r[3] or 0), "sold_last_30_days": int(r[4] or 0)}
             for r in q("""SELECT p.name, p.duration_days, COALESCE(p.offer_price_paise, p.price_paise),
                                  (SELECT COUNT(DISTINCT m.member_id) FROM memberships m WHERE m.plan_id = p.id AND m.state <> 'cancelled' AND m.start_date <= :d AND m.end_date >= :d),
                                  (SELECT COUNT(*) FROM memberships m WHERE m.plan_id = p.id AND m.state <> 'cancelled' AND m.created_at >= :s)
                           FROM plans p WHERE p.gym_id=:g AND p.active = 1 ORDER BY p.duration_days""", d=td, s=now - timedelta(days=30))]

    methods = {r[0]: rupees(int(r[1])) for r in q("""SELECT method, SUM(amount_paise) FROM payments WHERE gym_id=:g AND status='recorded'
                                                     AND paid_at >= :s GROUP BY method ORDER BY 2 DESC""", s=now - timedelta(days=30))}
    hours = Counter({int(h): n for h, n in q("""SELECT HOUR(DATE_ADD(at, INTERVAL 330 MINUTE)), COUNT(*) FROM checkins WHERE gym_id=:g
                                               AND result='success' AND local_date >= :a GROUP BY 1""", a=td - timedelta(days=27))})
    wdays = Counter({int(w): n for w, n in q("""SELECT WEEKDAY(local_date), COUNT(*) FROM checkins WHERE gym_id=:g AND result='success'
                                               AND local_date >= :a GROUP BY 1""", a=td - timedelta(days=27))})
    visits = {"busiest_hours": [f"{_hour(h)} (~{round(n / 4)} a week)" for h, n in hours.most_common(3)],
              "quietest_hours_with_visits": [_hour(h) for h, _ in sorted(hours.items(), key=lambda x: x[1])[:2]] if hours else [],
              "busiest_days": [WEEKDAYS[w] for w, _ in wdays.most_common(2)],
              "check_ins_last_4_weeks": sum(hours.values()),
              "members_with_live_plan_away_14_plus_days": int(one(
                  """SELECT COUNT(*) FROM gym_members gm WHERE gm.gym_id=:g AND gm.status='active'
                     AND (gm.last_checkin_at IS NULL OR gm.last_checkin_at < :c)
                     AND EXISTS (SELECT 1 FROM memberships m WHERE m.member_id = gm.id AND m.state <> 'cancelled'
                                 AND m.start_date <= :d AND m.end_date >= :d)""", c=now - timedelta(days=14), d=td) or 0)}

    app = {"members_on_member_app": int(one("""SELECT COUNT(*) FROM gym_members gm JOIN users u ON u.id = gm.user_id
                                               WHERE gm.gym_id=:g AND gm.status='active' AND u.first_login_at IS NOT NULL""") or 0),
           "members_with_workout_plan": int(one("""SELECT COUNT(DISTINCT w.user_id) FROM workout_plans w JOIN gym_members gm ON gm.user_id = w.user_id
                                                   WHERE gm.gym_id=:g AND gm.status='active'""") or 0),
           "self_check_ins_share_last_30_days": None}
    tot = int(one("SELECT COUNT(*) FROM checkins WHERE gym_id=:g AND result='success' AND local_date >= :a", a=td - timedelta(days=29)) or 0)
    selfc = int(one("SELECT COUNT(*) FROM checkins WHERE gym_id=:g AND result='success' AND method='self' AND local_date >= :a", a=td - timedelta(days=29)) or 0)
    app["self_check_ins_share_last_30_days"] = f"{round(100 * selfc / tot)}%" if tot else "no check-ins yet"

    staff = [{"role": "owner" if r[0] == "owner" else (r[1] or "staff"), "status": r[2]}
             for r in q("SELECT role, staff_role, status FROM gym_staff WHERE gym_id=:g AND status <> 'deactivated'")]
    wa = q("SELECT status FROM gym_whatsapp WHERE gym_id=:g LIMIT 1")
    wa_sent = int(one("SELECT COUNT(*) FROM wa_messages WHERE gym_id=:g AND status IN ('sent','delivered','read') AND created_at >= :s", s=now - timedelta(days=30)) or 0)
    upi_wait = int(one("SELECT COUNT(*) FROM upi_payment_requests WHERE gym_id=:g AND status='claimed'") or 0)
    upi_30 = int(one("SELECT COALESCE(SUM(amount_paise),0) FROM upi_payment_requests WHERE gym_id=:g AND status='verified' AND created_at >= :s", s=now - timedelta(days=30)) or 0)
    pt_rows = q("SELECT id, pt_fee_paise FROM gym_members WHERE gym_id=:g AND status='active' AND pt_enabled=1")
    pt_active = [(mid, fee or 0) for mid, fee in pt_rows if mid in states and states[mid].status in ("active", "expiring")]
    exp_30_paise = sum(s.current.price_paise for s in states.values()
                       if s.current and s.status in ("active", "expiring") and td <= s.current.end_date <= td + timedelta(days=30))
    exp_30_count = sum(1 for s in states.values()
                       if s.current and s.status in ("active", "expiring") and td <= s.current.end_date <= td + timedelta(days=30))
    exp_7_paise = sum(s.current.price_paise for s in states.values() if s.current and s.status == "expiring")
    pipeline = {
        "expiring_next_7_days_count": st["expiring"],
        "expiring_next_7_days_value": rupees(exp_7_paise),
        "expiring_next_30_days_count": exp_30_count,
        "expiring_next_30_days_value": rupees(exp_30_paise),
        "personal_training_active_members": len(pt_active),
        "personal_training_monthly_fees": rupees(sum(fee for _, fee in pt_active)),
    }
    automation = {"whatsapp": (wa[0][0] if wa else "not set up"), "whatsapp_messages_sent_last_30_days": wa_sent,
                  "upi_payments_waiting_for_owner_to_confirm": upi_wait, "paid_by_members_in_app_last_30_days": rupees(upi_30)}
    return {"members_now": status, "today": today, "renewal_pipeline": pipeline, "last_6_months": months, "plans": plans,
            "payment_methods_last_30_days": methods, "visits": visits, "member_app": app,
            "staff": {"count": len(staff), "roles": dict(Counter(s["role"] for s in staff))}, "automation": automation}


# ---------------------------------------------------------------- member lists, answered here (names never leave)
HOWTO = ("how do", "how to", "how can i", "where do", "where can", "where is", "kaise", "ela ", "steps", "what is the way")
LISTS = [
    ("dues", ("who owes", "who has dues", "dues list", "pending payment", "who hasn't paid", "who has not paid", "not paid", "baaki", "pending dues", "list of dues", "unpaid")),
    ("away", ("not visited", "haven't visited", "havent visited", "hasn't visited", "not coming", "stopped coming", "who is absent",
              "absent members", "inactive members", "haven't come", "hasn't come", "hasnt come", "havent come", "not come",
              "missing members", "away members", "who stopped", "not been coming", "haven't been")),
    ("new", ("new members this month", "who joined", "joined this month", "new joinees", "new admissions", "who are the new")),
    ("renewed", ("who renewed", "renewed this month", "renewals this month list", "list of renewals")),
    ("payments_today", ("who paid today", "payments today", "today's payments", "todays payments", "collected today list")),
    ("upi_pending", ("upi to verify", "pending upi", "unverified upi", "upi waiting", "check bank upi")),
    ("denied", ("turned away", "stopped at the door", "expired check-in", "expired checkin", "came on expired", "refused check")),
    ("pt", ("personal training members", "who has personal training", "pt members", "pt list", "who has a trainer")),
    ("not_on_app", ("not on the app", "not on app", "without app", "haven't installed", "havent installed")),
    ("today", ("who came today", "checked in today", "who visited today", "came in today", "today's visitors", "who is in the gym", "who is inside")),
    ("birthday", ("birthday", "birthdays", "janmdin")),
    ("frozen", ("who is frozen", "frozen members", "on hold", "who froze", "paused members")),
]


def _table(title: str, columns: list[str], rows: list[list], more: int = 0, align: list[str] | None = None,
           row_meta: list[dict] | None = None) -> dict:
    d = {"title": title, "columns": columns, "rows": rows, "more": more, "align": align or ["left"] + ["right"] * (len(columns) - 1)}
    if row_meta:
        d["row_meta"] = row_meta
    return d


def list_answer(db: Session, gym, question: str) -> tuple[str, list, list] | None:
    """Member lists, made here from the gym's records → (short text, links, tables). Names never go to the AI."""
    q = question.lower()
    if any(w in q for w in HOWTO):
        return None
    kind = next((k for k, words in LISTS if any(w in q for w in words)), None)
    if not kind:
        return None
    g, td, now = gym.id, today_in(gym.timezone), utcnow()
    rows = lambda sql, **p: db.execute(text(sql), {"g": g, **p}).all()  # noqa: E731
    if kind == "dues":
        mrows = rows("SELECT gm.id, gm.display_name, u.phone FROM gym_members gm JOIN users u ON u.id = gm.user_id WHERE gm.gym_id=:g AND gm.status='active'")
        ids = [r[0] for r in mrows]
        info = {r[0]: (r[1], r[2]) for r in mrows}
        st = load_states(db, gym, ids) if ids else {}
        owing = sorted(((mid, s.due_paise, s) for mid, s in st.items() if s.due_paise > 0), key=lambda x: -x[1])
        if not owing:
            return "✅ Nobody owes you anything right now — every plan is fully paid.", [("Open payments", "/admin/payments")], []
        body = [[info.get(m, ("Member", None))[0], (s.current.plan_name if s.current else "—"), rupees(d)] for m, d, s in owing[:20]]
        meta = [{"member_id": m, "phone": info.get(m, (None, None))[1]} for m, _, _ in owing[:20]]
        txt = (f"💰 **{len(owing)} member{'s' if len(owing) != 1 else ''}** owe **{rupees(sum(d for _, d, _ in owing))}** in total."
               "\n\n👉 Tap any member below to open their profile, call them, or record a payment.")
        return txt, [("See everyone with dues", "/admin/members?status=dues")], [
            _table("Members with dues", ["Member", "Plan", "Owes"], body, max(0, len(owing) - 20), ["left", "left", "right"], meta)]
    if kind == "away":
        r = rows("""SELECT gm.id, gm.display_name, u.phone, gm.last_checkin_at FROM gym_members gm JOIN users u ON u.id = gm.user_id
                    WHERE gm.gym_id=:g AND gm.status='active' AND (gm.last_checkin_at IS NULL OR gm.last_checkin_at < :c)
                    AND EXISTS (SELECT 1 FROM memberships m WHERE m.member_id = gm.id AND m.state <> 'cancelled' AND m.start_date <= :d AND m.end_date >= :d)
                    ORDER BY gm.last_checkin_at IS NULL, gm.last_checkin_at""", c=now - timedelta(days=14), d=td)
        if not r:
            return "🎉 Every member with an active plan has come in during the last 2 weeks.", [], []
        body = [[n, "never checked in" if t is None else t.strftime("%d %b"),
                 "—" if t is None else f"{(td - t.date()).days} days"] for _, n, _, t in r[:20]]
        meta = [{"member_id": mid, "phone": ph} for mid, _, ph, _ in r[:20]]
        txt = (f"😴 **{len(r)} member{'s' if len(r) != 1 else ''}** with an active plan haven’t come in for 2+ weeks."
               "\n\n👉 A quick “we miss you” call or WhatsApp often brings them back before they lapse.")
        return txt, [("Open “Away 14+ days”", "/admin/members?status=away")], [
            _table("Haven’t come in 2+ weeks", ["Member", "Last came", "Away for"], body, max(0, len(r) - 20), ["left", "left", "right"], meta)]
    if kind == "new":
        r = rows("""SELECT gm.id, gm.display_name, u.phone, gm.created_at,
                           (SELECT m.plan_name FROM memberships m WHERE m.member_id = gm.id ORDER BY m.created_at DESC LIMIT 1)
                    FROM gym_members gm JOIN users u ON u.id = gm.user_id WHERE gm.gym_id=:g AND gm.status='active' AND gm.source<>'import'
                    AND gm.created_at >= :s ORDER BY gm.created_at DESC""", s=local_midnight_utc(td.replace(day=1), gym.timezone))
        if not r:
            return "🆕 No new members have joined this month yet.", [("Add a member", "action:addMember")], []
        body = [[n, p or "—", t.strftime("%d %b")] for _, n, _, t, p in r[:20]]
        meta = [{"member_id": mid, "phone": ph} for mid, _, ph, _, _ in r[:20]]
        return (f"🆕 **{len(r)}** new member{'s' if len(r) != 1 else ''} joined this month.",
                [("Open “New this month”", "/admin/members?status=new_month")],
                [_table("Joined this month", ["Member", "Plan", "Joined"], body, max(0, len(r) - 20), ["left", "left", "right"], meta)])
    if kind == "renewed":
        m0 = local_midnight_utc(td.replace(day=1), gym.timezone)
        r = rows("""SELECT gm.id, gm.display_name, u.phone, MAX(m.plan_name), MAX(m.created_at)
                    FROM memberships m JOIN gym_members gm ON gm.id = m.member_id JOIN users u ON u.id = gm.user_id
                    WHERE m.gym_id=:g AND gm.status='active' AND m.source<>'import' AND m.state<>'cancelled' AND m.created_at >= :s
                      AND EXISTS (SELECT 1 FROM memberships o WHERE o.member_id = m.member_id AND o.state<>'cancelled' AND o.created_at < m.created_at)
                    GROUP BY gm.id, gm.display_name, u.phone ORDER BY 5 DESC""", s=m0)
        if not r:
            return "🔁 No members have renewed yet this month.", [("Open Expiring members", "/admin/members?status=expiring")], []
        body = [[n, p or "—", t.strftime("%d %b")] for _, n, _, p, t in r[:20]]
        meta = [{"member_id": mid, "phone": ph} for mid, _, ph, _, _ in r[:20]]
        return (f"🔁 **{len(r)}** member{'s' if len(r) != 1 else ''} renewed this month.",
                [("Open “Renewed this month”", "/admin/members?status=renewed_month")],
                [_table("Renewed this month", ["Member", "Plan", "Renewed on"], body, max(0, len(r) - 20), ["left", "left", "right"], meta)])
    if kind == "payments_today":
        day0 = local_midnight_utc(td, gym.timezone)
        day1 = local_midnight_utc(td + timedelta(days=1), gym.timezone)
        r = rows("""SELECT gm.id, gm.display_name, u.phone, p.method, p.amount_paise, p.paid_at
                    FROM payments p JOIN gym_members gm ON gm.id = p.member_id JOIN users u ON u.id = gm.user_id
                    WHERE p.gym_id=:g AND p.status='recorded' AND p.paid_at >= :a AND p.paid_at < :b
                    ORDER BY p.paid_at DESC""", a=day0, b=day1)
        if not r:
            return "💳 No payments recorded yet today.", [("Record a payment", "action:payment")], []
        tot = sum(int(x[4]) for x in r)
        body = [[n, (mth or "").upper(), rupees(int(amt))] for _, n, _, mth, amt, _ in r[:20]]
        meta = [{"member_id": mid, "phone": ph} for mid, _, ph, _, _, _ in r[:20]]
        return (f"💰 **{rupees(tot)}** collected today across **{len(r)}** payment{'s' if len(r) != 1 else ''}.",
                [("Open today’s payments", "/admin/payments?range=today"), ("Record a payment", "action:payment")],
                [_table("Payments today", ["Member", "Method", "Amount"], body, max(0, len(r) - 20), ["left", "left", "right"], meta)])
    if kind == "upi_pending":
        r = rows("""SELECT gm.id, gm.display_name, u.phone, ur.amount_paise, ur.utr, ur.status
                    FROM upi_payment_requests ur JOIN gym_members gm ON gm.id = ur.member_id JOIN users u ON u.id = gm.user_id
                    WHERE ur.gym_id=:g AND (ur.status='claimed' OR (ur.auto_confirmed=1 AND ur.status='verified' AND ur.checked_at IS NULL))
                    ORDER BY ur.created_at DESC""",)
        if not r:
            return "✅ No UPI payments are waiting to be verified or checked right now.", [("Open UPI queue", "/admin/upi")], []
        tot = sum(int(x[3]) for x in r)
        body = [[n, utr or "—", "Verify" if st_ == "claimed" else "Check bank", rupees(int(amt))] for _, n, _, amt, utr, st_ in r[:20]]
        meta = [{"member_id": mid, "phone": ph} for mid, _, ph, _, _, _ in r[:20]]
        return (f"📲 **{len(r)}** UPI payment{'s' if len(r) != 1 else ''} (**{rupees(tot)}**) waiting for your review.",
                [("Open UPI to verify", "/admin/upi")],
                [_table("UPI payments to check", ["Member", "UTR", "Action", "Amount"], body, max(0, len(r) - 20), ["left", "left", "left", "right"], meta)])
    if kind == "denied":
        r = rows("""SELECT gm.id, gm.display_name, u.phone, MAX(c.local_date), COUNT(*)
                    FROM checkins c JOIN gym_members gm ON gm.id = c.member_id JOIN users u ON u.id = gm.user_id
                    WHERE c.gym_id=:g AND gm.status='active' AND c.local_date >= :a
                      AND c.result IN ('expired','cancelled','frozen','suspended','not_started')
                    GROUP BY gm.id, gm.display_name, u.phone ORDER BY 4 DESC""", a=td - timedelta(days=6))
        ids = [x[0] for x in r]
        st = load_states(db, gym, ids) if ids else {}
        still = [x for x in r if x[0] in st and st[x[0]].status not in LIVE]
        if not still:
            return "✅ Nobody who was turned away in the last 7 days is still without an active plan.", [], []
        body = [[n, d.strftime("%d %b"), str(int(cnt))] for _, n, _, d, cnt in still[:20]]
        meta = [{"member_id": mid, "phone": ph} for mid, _, ph, _, _ in still[:20]]
        return (f"🚪 **{len(still)}** member{'s' if len(still) != 1 else ''} tried to check in on an expired plan in the last 7 days and still haven’t renewed — they’re actively showing up, so they’re your easiest renewals.",
                [("Open Expiring / Expired", "/admin/members?status=expired")],
                [_table("Turned away at door · last 7 days", ["Member", "Last tried", "Attempts"], body, max(0, len(still) - 20), ["left", "left", "right"], meta)])
    if kind == "pt":
        r = rows("""SELECT gm.id, gm.display_name, u.phone, gm.pt_trainer_name, gm.pt_fee_paise
                    FROM gym_members gm JOIN users u ON u.id = gm.user_id
                    WHERE gm.gym_id=:g AND gm.status='active' AND gm.pt_enabled=1 ORDER BY gm.display_name""")
        if not r:
            return "🏋️ No members have Personal Training enabled yet.", [("Open Members", "/admin/members")], []
        tot = sum(int(x[4] or 0) for x in r)
        body = [[n, tr or "—", rupees(int(fee or 0)) if fee else "—"] for _, n, _, tr, fee in r[:25]]
        meta = [{"member_id": mid, "phone": ph} for mid, _, ph, _, _ in r[:25]]
        return (f"🏋️ **{len(r)}** member{'s' if len(r) != 1 else ''} on Personal Training" + (f" (**{rupees(tot)}/mo** in PT fees)." if tot else "."),
                [("Open Personal Training", "/admin/members?status=pt")],
                [_table("Personal Training members", ["Member", "Trainer", "Monthly fee"], body, max(0, len(r) - 25), ["left", "left", "right"], meta)])
    if kind == "not_on_app":
        r = rows("""SELECT gm.id, gm.display_name, u.phone,
                           (SELECT m.plan_name FROM memberships m WHERE m.member_id = gm.id AND m.state<>'cancelled' ORDER BY m.end_date DESC LIMIT 1)
                    FROM gym_members gm JOIN users u ON u.id = gm.user_id
                    WHERE gm.gym_id=:g AND gm.status='active' AND u.first_login_at IS NULL
                      AND EXISTS (SELECT 1 FROM memberships m WHERE m.member_id = gm.id AND m.state<>'cancelled' AND m.start_date <= :d AND m.end_date >= :d)
                    ORDER BY gm.display_name""", d=td)
        if not r:
            return "🎉 Every active member has signed in to the DUMBBEL Member app!", [], []
        body = [[n, p or "—"] for _, n, _, p in r[:20]]
        meta = [{"member_id": mid, "phone": ph} for mid, _, ph, _ in r[:20]]
        return (f"📱 **{len(r)}** active member{'s' if len(r) != 1 else ''} haven’t logged into the member app yet. Members on the app check in faster and renew more often.",
                [("Open “Not on app”", "/admin/members?status=not_on_app")],
                [_table("Active members not on app", ["Member", "Plan"], body, max(0, len(r) - 20), ["left", "left"], meta)])
    if kind == "today":
        r = rows("""SELECT gm.id, gm.display_name, u.phone, MIN(c.at), COUNT(*) FROM checkins c JOIN gym_members gm ON gm.id = c.member_id JOIN users u ON u.id = gm.user_id
                    WHERE c.gym_id=:g AND c.local_date=:d AND c.result='success' GROUP BY gm.id, gm.display_name, u.phone ORDER BY 4""", d=td)
        if not r:
            return "🕒 Nobody has checked in yet today.", [("Open check-ins", "/admin/checkins")], []
        from datetime import timezone as _tz
        from zoneinfo import ZoneInfo
        z = ZoneInfo(gym.timezone or "Asia/Kolkata")
        body = [[n, t.replace(tzinfo=_tz.utc).astimezone(z).strftime("%I:%M %p").lstrip("0")] for _, n, _, t, _ in r[:25]]
        meta = [{"member_id": mid, "phone": ph} for mid, _, ph, _, _ in r[:25]]
        return (f"🏋️ **{len(r)}** member{'s' if len(r) != 1 else ''} checked in today.", [("Open today’s check-ins", "/admin/checkins")],
                [_table("Checked in today", ["Member", "Came in at"], body, max(0, len(r) - 25), ["left", "right"], meta)])
    if kind == "birthday":
        r = rows("""SELECT gm.id, gm.display_name, u.phone, u.dob FROM gym_members gm JOIN users u ON u.id = gm.user_id
                    WHERE gm.gym_id=:g AND gm.status='active' AND u.dob IS NOT NULL""")
        soon = []
        for mid, n, ph, dob in r:
            for yr in (td.year, td.year + 1):
                try:
                    d = dob.replace(year=yr)
                except ValueError:
                    d = dob.replace(year=yr, day=28)
                if 0 <= (d - td).days <= 7:
                    soon.append((d, mid, n, ph, yr - dob.year))
                    break
        if not soon:
            return "🎂 No member birthdays in the next 7 days (only members who added their date of birth are counted).", [], []
        soon.sort()
        body = [[n, "Today 🎉" if d == td else d.strftime("%a, %d %b"), f"{age}"] for d, _, n, _, age in soon]
        meta = [{"member_id": mid, "phone": ph} for _, mid, _, ph, _ in soon]
        return ("🎂 Birthdays coming up this week — a wish on WhatsApp is a lovely touch.", [],
                [_table("Birthdays in the next 7 days", ["Member", "Birthday", "Turns"], body, 0, ["left", "left", "right"], meta)])
    if kind == "frozen":
        r = rows("""SELECT gm.id, gm.display_name, u.phone, m.plan_name, f.to_date, f.reason FROM membership_freezes f JOIN memberships m ON m.id = f.membership_id
                    JOIN gym_members gm ON gm.id = m.member_id JOIN users u ON u.id = gm.user_id WHERE m.gym_id=:g AND gm.status='active' AND f.ended_at IS NULL
                    AND f.from_date <= :d AND (f.to_date IS NULL OR f.to_date >= :d) ORDER BY f.to_date""", d=td)
        if not r:
            return "❄️ No memberships are frozen right now.", [], []
        body = [[n, p, (rs or "other").capitalize(), t.strftime("%d %b") if t else "open"] for _, n, _, p, t, rs in r]
        meta = [{"member_id": mid, "phone": ph} for mid, _, ph, _, _, _ in r]
        return (f"❄️ **{len(r)}** membership{'s are' if len(r) != 1 else ' is'} frozen right now.", [("Open Frozen", "/admin/members?status=frozen")],
                [_table("Frozen now", ["Member", "Plan", "Reason", "Until"], body, 0, ["left", "left", "left", "right"], meta)])
    return None


# ---------------------------------------------------------------- follow-ups and links under each answer
# Buttons under an answer: (pattern, label, where). "action:x" opens that form right in the dashboard.
LINKS = [
    (r"record(ing)? (a |the )?payment|take (a )?payment|collect (the )?(money|payment)|receipt|void", "💳 Record a payment", "action:payment"),
    (r"add (a |new )?members?|new member|couple|family|enrol|admission|join(ing)? form", "➕ Add a member", "action:addMember"),
    (r"import|excel|google sheet|spreadsheet|csv|upload (the )?list", "📥 Import members", "/admin/import"),
    (r"renew|assign (a )?plan|give (a |them a )?plan|upgrade|change (the |their )?plan|replace", "🔁 Give or renew a plan", "action:assign"),
    (r"create (a )?plan|membership plans?|price|offer price|joining fee|\bgst\b|new plan", "📋 Membership Plans", "/admin/plans"),
    (r"freez|unfreez|pause|on hold|cancel (a |the )?(plan|membership)", "❄️ Open Members", "/admin/members"),
    (r"\bdues?\b|\bowes?\b|\bowed\b|pending payment|baaki", "💰 Members with dues", "/admin/members?status=dues"),
    (r"expiring|plans? ends?|ending (this|soon)|call (members|them) (whose|to renew)", "⏳ Expiring members", "/admin/members?status=expiring"),
    (r"away 14|haven.?t (come|visited)|not visited|stopped coming|absent|win back", "😴 Away 14+ days", "/admin/members?status=away"),
    (r"personal training|\bpt\b|trainer fee", "🏋️ Personal training members", "/admin/members?status=pt"),
    (r"\butr\b|upi to verify|check bank|verify (the )?upi|confirm (the )?upi|auto-?confirm|pay (by|with|via|through) upi|\bupi\b", "📲 UPI to verify", "/admin/upi"),
    (r"upi id|add (your |a )?upi|settings|pay (by|with|via|through) upi|online payment", "⚙️ Settings (UPI ID)", "/admin/settings"),
    (r"check-?in qr|qr poster|print (the )?(qr|poster)|reset qr|location", "🔳 Check-in QR poster", "/admin/checkin-qr"),
    (r"scan (a |the )?member|check (them|a member|someone) in|check-?in desk|by name", "📷 Scan a member’s QR", "action:scan"),
    (r"attendance|who came|visits by day", "📅 Attendance", "/admin/attendance"),
    (r"add (a )?staff|staff|trainer|receptionist|manager|roles?|permission|shift", "👤 Staff & Roles", "action:staff"),
    (r"whatsapp|reminder|welcome message|automation|broadcast", "💬 WhatsApp", "/admin/whatsapp"),
    (r"reports?|analytics|export|download (a )?sheet", "📈 Reports & Analytics", "/admin/reports"),
    (r"gym profile|logo|photos?|timings|opening hours|address|documents?", "🏢 Gym Profile", "/admin/profile"),
    (r"gym score", "⭐ Overview (gym score)", "/admin"),
    (r"members? list|all members|members page|\bmembers\b.*filter", "👥 Members", "/admin/members"),
    (r"payments page|payment history|all payments", "💳 Payments", "/admin/payments"),
]


def links_for(answer: str, question: str = "") -> list[tuple[str, str]]:
    """Up to 3 buttons: what the question asks about first, then what the answer talks about."""
    # table rows ("| New members | 8 | 1 |") would suggest the wrong pages: match the question, the text and the steps
    text_only = "\n".join(l for l in (answer or "").splitlines() if not l.lstrip().startswith("|"))
    qa, aa = (question or "").lower(), text_only.lower()
    scored = []
    for i, (pat, label, to) in enumerate(LINKS):
        sc = 3 * bool(re.search(pat, qa)) + bool(re.search(pat, aa))
        if sc:
            scored.append((-sc, i, label, to))
    out, seen = [], set()
    for _, _, label, to in sorted(scored):
        if to not in seen:
            out.append((label, to))
            seen.add(to)
    return out[:3]


FOLLOW_RE = re.compile(r"^\s*[*_`>#-]*\s*FOLLOW[\s_-]?UPS[*_`]*\s*[:：]\s*(.*)$", re.I)


def split_follow_ups(answer: str) -> tuple[str, list[str]]:
    """Take the "FOLLOW_UPS: a | b | c" line(s) out of the reply, wherever the model put them, and keep the rest."""
    ups, keep = [], []
    for line in (answer or "").splitlines():
        m = FOLLOW_RE.match(line)
        if m:
            ups += [x.strip(" -•*\"'`") for x in m.group(1).split("|")]
        else:
            keep.append(line)
    body = "\n".join(keep).strip()
    seen, out = set(), []
    for u in ups:
        if 4 <= len(u) <= 120 and u.lower() not in seen:
            seen.add(u.lower())
            out.append(u)
    return body, out[:3]
