"""How often gyms use DUMBBEL — the engagement numbers for the console home (and investors).

A gym is ACTIVE on a day (India time) when, that day, either
  * its staff did something in DUMBBEL (any audited action by one of its owner/staff accounts: add member, record
    payment, renew, freeze, check someone in, change a plan, …), or
  * its members checked in (QR at the desk or self check-in).
"Team active" counts only the first kind: the gym's own people opening and working in the software.

Only live gyms count: approved (status active) and not marked as test. A gym's days start from its approval date, so
a gym approved last week isn't counted as "not using" for the weeks before it existed."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

IST = ZoneInfo("Asia/Kolkata")
LOOKBACK = 120  # days of history read (12 weeks of trend + retention windows)


# Actions by the DUMBBEL team in the console, or by the system, are not the gym using DUMBBEL.
NOT_GYM_WORK = ("gym.demo_add", "gym.demo_remove", "gym.test_mark", "gym.test_unmark", "gym.deleted", "gym.deletion_cancelled",
                "gym.deletion_rejected", "staff.auto_check_out", "whatsapp.not_sent", "admin.grant", "admin.revoke",
                "console.followup", "user.change_phone", "gym_archive.downloaded")
STAFF_WORK = ("a.action NOT IN (" + ",".join(f"'{a}'" for a in NOT_GYM_WORK) + ") AND a.summary NOT LIKE '%(by DUMBBEL support)%'")

ACTION_LABELS = {
    "member.create": "Added members", "member.note": "Wrote member notes", "member.delete": "Removed members",
    "member.claim_confirm": "Confirmed member logins", "membership.assign": "Gave plans", "membership.renew": "Renewed plans",
    "membership.replace": "Changed plans", "membership.freeze": "Froze plans", "membership.unfreeze": "Unfroze plans",
    "membership.resume": "Resumed plans", "membership.cancel": "Cancelled plans", "membership.suspend": "Paused access",
    "payment.record": "Recorded payments", "payment.void": "Voided payments", "credit.apply": "Used advance money",
    "checkin.manual": "Checked members in at the desk", "checkin.qr_rotate": "Reset the check-in QR",
    "plan.create": "Created plans", "plan.update": "Edited plans", "staff.add": "Added staff", "staff.update": "Changed staff access",
    "staff.remove": "Removed staff", "staff.check_in": "Staff started shifts", "staff.check_out": "Staff ended shifts",
    "upi.verify": "Confirmed UPI payments", "upi.checked": "Checked UPI in the bank", "upi.reject": "Rejected UPI payments",
    "upi.not_received": "Marked UPI not received", "upi.request": "Asked members to pay by UPI", "upi.account_add": "Added a UPI ID",
    "upi.account_update": "Edited a UPI ID", "import.commit": "Imported members", "import.upload": "Uploaded an import file",
    "export.members": "Exported members", "export.payments": "Exported payments", "whatsapp.send": "Sent WhatsApp messages",
    "whatsapp.link": "Linked WhatsApp", "whatsapp.connect": "Connected WhatsApp", "whatsapp.settings": "Changed WhatsApp settings",
    "whatsapp.template": "Edited WhatsApp messages", "gym.update": "Edited gym profile", "gym.create": "Created the gym",
    "gym.photo_add": "Added gym photos", "gym.document": "Uploaded documents", "gym.branch_create": "Added a branch",
    "visit.update": "Handled visit requests"}


def action_label(a: str) -> str:
    return ACTION_LABELS.get(a, a.replace(".", " ").replace("_", " ").capitalize())


def _utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)


def _pct(a, b):
    return round(a / b * 100, 1) if b else 0.0


def gym_usage(db: Session) -> dict:
    today = datetime.now(IST).date()
    d0 = today - timedelta(days=LOOKBACK - 1)
    q = lambda sql, **p: db.execute(text(sql), p).all()  # noqa: E731

    gyms = {r.id: r for r in q("""SELECT id, name, city, area, DATE(DATE_ADD(COALESCE(approved_at, created_at), INTERVAL 330 MINUTE)) live_from
                                    FROM gyms WHERE status='active' AND is_test=0""")}
    live_ids = set(gyms)
    any_days, team_days = defaultdict(set), defaultdict(set)
    actions = defaultdict(int)
    ci_gyms = set()
    # (gym, day) pairs only: MySQL answers this from the index with a skip scan, even at lakhs of check-ins
    for gid, d in q("""SELECT gym_id, local_date FROM checkins WHERE local_date BETWEEN :a AND :b
                       GROUP BY gym_id, local_date""", a=d0, b=today):
        if gid in live_ids:
            any_days[gid].add(d)
            if d >= today - timedelta(days=29):
                ci_gyms.add(gid)
    for gid, d, n in q("""SELECT a.gym_id, DATE(DATE_ADD(a.at, INTERVAL 330 MINUTE)) d, COUNT(*)
                          FROM audit_log a JOIN gym_staff s ON s.gym_id = a.gym_id AND s.user_id = a.actor_user_id
                          WHERE a.at >= :s AND """ + STAFF_WORK + """ GROUP BY a.gym_id, d""", s=_utc(d0)):
        if gid in live_ids and d is not None:
            any_days[gid].add(d)
            team_days[gid].add(d)
            actions[(gid, d)] += n

    def live_on(gid, d):
        return gyms[gid].live_from is None or gyms[gid].live_from <= d

    def active_in(days_map, a, b):
        return {g for g, ds in days_map.items() if any(a <= d <= b for d in ds)}

    n_live = len(live_ids)
    wk7, wk7p = today - timedelta(days=6), today - timedelta(days=13)
    m30, m30p = today - timedelta(days=29), today - timedelta(days=59)
    dag = len(active_in(any_days, today, today))
    wag, wag_prev = len(active_in(any_days, wk7, today)), len(active_in(any_days, wk7p, wk7 - timedelta(days=1)))
    mag, mag_prev = len(active_in(any_days, m30, today)), len(active_in(any_days, m30p, m30 - timedelta(days=1)))
    team_wag = len(active_in(team_days, wk7, today))
    team_mag = len(active_in(team_days, m30, today))

    # daily series (30 days) and stickiness: average daily active over the last 7 complete days / monthly active
    daily = []
    for i in range(29, -1, -1):
        d = today - timedelta(days=i)
        live = sum(1 for g in live_ids if live_on(g, d))
        daily.append({"date": d.isoformat(), "active": sum(1 for g in any_days if d in any_days[g]),
                      "team": sum(1 for g in team_days if d in team_days[g]), "live": live})
    last7 = daily[-8:-1]
    avg_dag = sum(x["active"] for x in last7) / 7
    stickiness = round(avg_dag / mag * 100, 1) if mag else 0.0

    # how many days a week each gym uses it, over the last 4 weeks (or since it went live)
    def per_week(days_map, g):
        start = max(today - timedelta(days=27), gyms[g].live_from or d0)
        span = (today - start).days + 1
        if span < 7:
            return None  # too new to judge
        return sum(1 for d in days_map.get(g, ()) if start <= d <= today) / span * 7
    pw = {g: per_week(any_days, g) for g in live_ids}
    judged = {g: v for g, v in pw.items() if v is not None}
    bands = [("daily", "5–7 days a week", 5, 99), ("most_days", "3–4 days a week", 3, 5), ("weekly", "1–2 days a week", 1, 3),
             ("rarely", "Less than once a week", 0.0001, 1), ("not_using", "Not in the last 4 weeks", -1, 0.0001)]
    freq = [{"key": k, "label": l, "gyms": sum(1 for v in judged.values() if lo <= v < hi),
             "pct": _pct(sum(1 for v in judged.values() if lo <= v < hi), len(judged))} for k, l, lo, hi in bands]
    avg_days_week = round(sum(judged.values()) / len(judged), 1) if judged else 0.0

    # weekly trend: 12 weeks, Monday to Sunday, the current week is partial
    ws = today - timedelta(days=today.weekday())
    weeks = []
    for k in range(11, -1, -1):
        a = ws - timedelta(weeks=k)
        b = min(a + timedelta(days=6), today)
        live = [g for g in live_ids if live_on(g, b)]
        act = [g for g in live if any(a <= d <= b for d in any_days.get(g, ()))]
        team = [g for g in live if any(a <= d <= b for d in team_days.get(g, ()))]
        days_total = sum(sum(1 for d in any_days.get(g, ()) if a <= d <= b) for g in live)
        weeks.append({"week_start": a.isoformat(), "label": a.strftime("%-d %b"), "partial": b < a + timedelta(days=6),
                      "live": len(live), "active": len(act), "team": len(team), "pct": _pct(len(act), len(live)),
                      "avg_days": round(days_total / len(live), 1) if live else 0.0})

    # retention: of gyms live long enough, how many were still active in their week N after going live
    retention = []
    for wkn in (1, 4, 8, 12):
        # the whole week must have ended and lie inside the history we read
        elig = [g for g in live_ids if gyms[g].live_from and gyms[g].live_from + timedelta(days=7 * wkn + 6) <= today
                and gyms[g].live_from + timedelta(days=7 * wkn) >= d0]
        kept = [g for g in elig if any(gyms[g].live_from + timedelta(days=7 * wkn) <= d <= gyms[g].live_from + timedelta(days=7 * wkn + 6)
                                       for d in any_days.get(g, ()))]
        retention.append({"week": wkn, "label": f"After {wkn} week" + ("s" if wkn > 1 else ""), "eligible": len(elig),
                          "retained": len(kept), "pct": _pct(len(kept), len(elig)) if elig else None})

    # what they use (last 30 days), as a share of live gyms
    s30 = _utc(m30)
    feat_sql = [
        ("checkins", "Member check-ins (QR)", None),
        ("members", "Added members", "SELECT DISTINCT gym_id FROM audit_log WHERE at >= :s AND action = 'member.create'"),
        ("payments", "Recorded payments", "SELECT DISTINCT gym_id FROM payments WHERE paid_at >= :s AND status='recorded'"),
        ("renewals", "Sold or renewed plans", """SELECT g.id FROM gyms g WHERE g.status='active' AND g.is_test=0 AND EXISTS
                                                  (SELECT 1 FROM memberships m WHERE m.gym_id = g.id AND m.created_at >= :s)"""),
        ("upi", "Members paid by UPI in the app", "SELECT DISTINCT gym_id FROM upi_payment_requests WHERE created_at >= :s"),
        ("whatsapp", "WhatsApp automations sent", "SELECT DISTINCT gym_id FROM wa_messages WHERE created_at >= :s AND status IN ('sent','delivered','read')"),
        ("member_app", "Members using the member app", """SELECT DISTINCT gm.gym_id FROM gym_members gm JOIN users u ON u.id = gm.user_id
                                                          WHERE u.last_login_at >= :s AND gm.status='active'"""),
        ("staff", "Staff accounts (besides owner) used", """SELECT DISTINCT s.gym_id FROM gym_staff s JOIN users u ON u.id = s.user_id
                                                             WHERE s.role='staff' AND s.status='active' AND u.last_login_at >= :s"""),
    ]
    features = []
    for key, label, sql in feat_sql:
        try:
            ids = ({g for g, ds in any_days.items() if any(d >= m30 and g in ci_gyms for d in ds)} if sql is None
                   else {r[0] for r in q(sql, s=s30, d=m30)}) & live_ids
        except Exception:  # a table missing in an old database shouldn't break the page
            db.rollback()
            ids = set()
        features.append({"key": key, "label": label, "gyms": len(ids), "pct": _pct(len(ids), n_live)})

    gym_days_30 = sum(1 for ds in any_days.values() for d in ds if d >= m30)
    n_actions = (db.execute(text("SELECT COUNT(*) FROM checkins c JOIN gyms g ON g.id = c.gym_id AND g.status='active' AND g.is_test=0 "
                                 "WHERE c.local_date >= :d"), {"d": m30}).scalar() or 0) + \
        sum(n for (g, d), n in actions.items() if d >= m30)
    actions_per_day = round(n_actions / gym_days_30, 1) if gym_days_30 else 0.0

    def card(g, **extra):
        r = gyms[g]
        last = max(any_days.get(g, {None}) - {None}, default=None)
        return {"id": g, "name": r.name, "city": r.city, "area": r.area, "last_active": last.isoformat() if last else None,
                "days_per_week": round(pw[g], 1) if pw.get(g) is not None else None, **extra}
    quiet_ids = active_in(any_days, today - timedelta(days=27), wk7 - timedelta(days=1)) - active_in(any_days, wk7, today)
    quiet = sorted((card(g) for g in quiet_ids), key=lambda x: x["last_active"] or "", reverse=True)
    top = sorted((card(g) for g in judged), key=lambda x: (-(x["days_per_week"] or 0), x["name"]))[:8]

    return {"as_of": today.isoformat(), "live_gyms": n_live,
            "active_today": dag, "active_7d": wag, "active_7d_prev": wag_prev, "active_30d": mag, "active_30d_prev": mag_prev,
            "team_active_7d": team_wag, "team_active_30d": team_mag,
            "pct_7d": _pct(wag, n_live), "pct_30d": _pct(mag, n_live),
            "avg_daily_active_7d": round(avg_dag, 1), "stickiness_pct": stickiness,
            "avg_days_per_week": avg_days_week, "actions_per_active_day": actions_per_day,
            "frequency": freq, "judged_gyms": len(judged), "weeks": weeks, "daily": daily,
            "retention": retention, "features": features,
            "quiet_count": len(quiet_ids), "quiet": quiet[:8], "top": top,
            "definition": "A gym is active on a day when its staff did something in DUMBBEL (added a member, recorded a "
                          "payment, renewed, checked someone in…) or its members checked in. Live, non-test gyms only."}


# ---------------------------------------------------------------- row level: every gym, and one gym day by day
BANDS = [("daily", "5–7 days a week", 5), ("most_days", "3–4 days a week", 3), ("weekly", "1–2 days a week", 1),
         ("rarely", "Less than weekly", 0.0001), ("not_using", "Not using", -1)]


def _band(per_week):
    if per_week is None:
        return "new", "New (live < 7 days)"
    for key, label, lo in BANDS:
        if per_week >= lo:
            return key, label
    return "not_using", "Not using"


def gym_usage_rows(db: Session) -> dict:
    """One row per live gym: how often it used DUMBBEL, what it did, and a 28-day activity strip."""
    today = datetime.now(IST).date()
    d28, d30 = today - timedelta(days=27), today - timedelta(days=29)
    q = lambda sql, **p: db.execute(text(sql), p).all()  # noqa: E731
    gyms = {r.id: r for r in q("""SELECT g.id, g.name, g.city, g.area, g.org_id,
                                         DATE(DATE_ADD(COALESCE(g.approved_at, g.created_at), INTERVAL 330 MINUTE)) live_from,
                                         (SELECT gw.status FROM gym_whatsapp gw WHERE gw.gym_id = g.id LIMIT 1) wa
                                  FROM gyms g WHERE g.status='active' AND g.is_test=0""")}
    ids = set(gyms)
    ci = defaultdict(dict)       # gym → day → check-ins
    for gid, d, n in q("SELECT gym_id, local_date, COUNT(*) FROM checkins WHERE local_date BETWEEN :a AND :b AND result='success' "
                       "GROUP BY gym_id, local_date", a=d30, b=today):
        if gid in ids:
            ci[gid][d] = n
    st = defaultdict(dict)       # gym → day → staff actions
    actors = defaultdict(set)
    for gid, d, n, who in q("""SELECT a.gym_id, DATE(DATE_ADD(a.at, INTERVAL 330 MINUTE)) d, COUNT(*), GROUP_CONCAT(DISTINCT a.actor_user_id)
                               FROM audit_log a JOIN gym_staff s ON s.gym_id = a.gym_id AND s.user_id = a.actor_user_id
                               WHERE a.at >= :s AND """ + STAFF_WORK + """ GROUP BY a.gym_id, d""", s=_utc(d30)):
        if gid in ids and d is not None:
            st[gid][d] = n
            actors[gid].update((who or "").split(","))
    pays = {gid: (n, int(v or 0)) for gid, n, v in q("""SELECT gym_id, COUNT(*), SUM(amount_paise) FROM payments
                                                        WHERE paid_at >= :s AND status='recorded' AND source <> 'import' GROUP BY gym_id""", s=_utc(d30))}
    added = dict(q("SELECT gym_id, COUNT(*) FROM audit_log WHERE at >= :s AND action='member.create' GROUP BY gym_id", s=_utc(d30)))
    members = {gid: (n, a) for gid, n, a in q("""SELECT gm.gym_id, COUNT(*), SUM(u.first_login_at IS NOT NULL) FROM gym_members gm
                                                 JOIN users u ON u.id = gm.user_id WHERE gm.status='active' GROUP BY gm.gym_id""")}
    last_any = {}
    for gid, d in q("SELECT gym_id, MAX(local_date) FROM checkins WHERE result='success' GROUP BY gym_id"):
        last_any[gid] = d
    for gid, at in q("""SELECT a.gym_id, MAX(a.at) FROM audit_log a JOIN gym_staff s ON s.gym_id = a.gym_id AND s.user_id = a.actor_user_id
                        WHERE """ + STAFF_WORK + """ GROUP BY a.gym_id"""):
        d = at.replace(tzinfo=timezone.utc).astimezone(IST).date() if at else None
        if d and (gid not in last_any or last_any[gid] is None or d > last_any[gid]):
            last_any[gid] = d

    rows = []
    wk, pwk = today - timedelta(days=6), today - timedelta(days=13)
    for gid, g in gyms.items():
        lf = g.live_from or d28
        start = max(d28, lf)
        span = (today - start).days + 1
        days = {d for d in (set(ci[gid]) | set(st[gid])) if start <= d <= today}
        per_week = round(len(days) / span * 7, 1) if span >= 7 else None
        band, band_label = _band(per_week)
        this_w = sum(1 for d in (set(ci[gid]) | set(st[gid])) if wk <= d <= today)
        last_w = sum(1 for d in (set(ci[gid]) | set(st[gid])) if pwk <= d < wk)
        strip = []
        for i in range(27, -1, -1):
            d = today - timedelta(days=i)
            strip.append(None if d < lf else 2 if d in st[gid] else 1 if d in ci[gid] else 0)
        m, a = members.get(gid, (0, 0))
        pn, pv = pays.get(gid, (0, 0))
        rows.append({"id": gid, "name": g.name, "city": g.city, "area": g.area, "live_from": lf.isoformat(),
                     "days_live": (today - lf).days + 1, "members": int(m or 0), "app_users": int(a or 0),
                     "active_days_28": len(days), "days_per_week": per_week, "band": band, "band_label": band_label,
                     "active_days_this_week": this_w, "active_days_last_week": last_w,
                     "team_days_28": sum(1 for d in st[gid] if start <= d <= today),
                     "staff_people_30d": len({x for x in actors[gid] if x}),
                     "staff_actions_30d": sum(st[gid].values()), "checkins_30d": sum(ci[gid].values()),
                     "payments_30d": pn, "collected_30d_paise": pv, "members_added_30d": int(added.get(gid, 0)),
                     "whatsapp": g.wa or "not_set_up",
                     "last_active": last_any.get(gid).isoformat() if last_any.get(gid) else None,
                     "strip": strip})
    order = {k: i for i, (k, _, _) in enumerate(BANDS)}
    order["new"] = len(order)
    rows.sort(key=lambda r: (order.get(r["band"], 9), -(r["days_per_week"] or 0), -r["checkins_30d"], r["name"]))
    return {"as_of": today.isoformat(), "gyms": rows, "count": len(rows),
            "bands": [{"key": k, "label": l, "gyms": sum(1 for r in rows if r["band"] == k)} for k, l, _ in BANDS]
            + [{"key": "new", "label": "New (live < 7 days)", "gyms": sum(1 for r in rows if r["band"] == "new")}],
            "strip_legend": "Each square is a day, oldest first: dark = staff used DUMBBEL, light = only member check-ins, "
                            "empty = no activity, blank = before the gym went live."}


def gym_usage_detail(db: Session, gym_id: str, days: int = 60) -> dict:
    """One gym, day by day: check-ins, staff actions, payments, new members, renewals; who on the staff did what."""
    today = datetime.now(IST).date()
    d0 = today - timedelta(days=days - 1)
    q = lambda sql, **p: db.execute(text(sql), {"g": gym_id, **p}).all()  # noqa: E731
    g = q("SELECT id, name, city, area, DATE(DATE_ADD(COALESCE(approved_at, created_at), INTERVAL 330 MINUTE)) lf FROM gyms WHERE id=:g")
    if not g:
        return {}
    g = g[0]
    day = defaultdict(lambda: {"checkins": 0, "members_in": 0, "staff_actions": 0, "staff_people": 0, "payments": 0,
                               "collected_paise": 0, "members_added": 0, "plans_sold": 0, "actions": Counter()})
    for d, n, u in q("SELECT local_date, COUNT(*), COUNT(DISTINCT member_id) FROM checkins WHERE gym_id=:g AND result='success' "
                     "AND local_date >= :a GROUP BY local_date", a=d0):
        day[d]["checkins"], day[d]["members_in"] = n, u
    for d, action, n in q("""SELECT DATE(DATE_ADD(a.at, INTERVAL 330 MINUTE)) d, a.action, COUNT(*) FROM audit_log a
                             JOIN gym_staff s ON s.gym_id = a.gym_id AND s.user_id = a.actor_user_id
                             WHERE a.gym_id=:g AND a.at >= :s AND """ + STAFF_WORK + """ GROUP BY d, a.action""", s=_utc(d0)):
        day[d]["staff_actions"] += n
        day[d]["actions"][action] += n
        if action == "member.create":
            day[d]["members_added"] += n
    for d, n in q("""SELECT DATE(DATE_ADD(a.at, INTERVAL 330 MINUTE)) d, COUNT(DISTINCT a.actor_user_id) FROM audit_log a
                     JOIN gym_staff s ON s.gym_id = a.gym_id AND s.user_id = a.actor_user_id
                     WHERE a.gym_id=:g AND a.at >= :s AND """ + STAFF_WORK + """ GROUP BY d""", s=_utc(d0)):
        day[d]["staff_people"] = n
    for d, n, v in q("""SELECT DATE(DATE_ADD(paid_at, INTERVAL 330 MINUTE)) d, COUNT(*), SUM(amount_paise) FROM payments
                        WHERE gym_id=:g AND status='recorded' AND source <> 'import' AND paid_at >= :s GROUP BY d""", s=_utc(d0)):
        day[d]["payments"], day[d]["collected_paise"] = n, int(v or 0)
    for d, n in q("""SELECT DATE(DATE_ADD(created_at, INTERVAL 330 MINUTE)) d, COUNT(*) FROM memberships
                     WHERE gym_id=:g AND source='manual' AND state <> 'cancelled' AND created_at >= :s GROUP BY d""", s=_utc(d0)):
        day[d]["plans_sold"] = n
    out_days = []
    for i in range(days):
        d = today - timedelta(days=i)
        x = day.get(d)
        x = x if x is not None else {"checkins": 0, "members_in": 0, "staff_actions": 0, "staff_people": 0, "payments": 0,
                                     "collected_paise": 0, "members_added": 0, "plans_sold": 0, "actions": Counter()}
        out_days.append({"date": d.isoformat(), "weekday": d.strftime("%a"), "before_live": bool(g.lf and d < g.lf),
                         "active": bool(x["checkins"] or x["staff_actions"]),
                         **{k: v for k, v in x.items() if k != "actions"},
                         "top_actions": [{"action": a, "label": action_label(a), "n": n} for a, n in x["actions"].most_common(4)]})
    staff = [{"name": r.name or r.phone, "role": "Owner" if r.role == "owner" else (r.staff_role or "staff").capitalize(),
              "status": r.status, "actions_30d": int(r.n or 0),
              "last_action": r.last.replace(tzinfo=timezone.utc).isoformat() if r.last else None,
              "last_login": r.ll.replace(tzinfo=timezone.utc).isoformat() if r.ll else None}
             for r in q("""SELECT u.name, u.phone, s.role, s.staff_role, s.status, u.last_login_at ll,
                                  (SELECT COUNT(*) FROM audit_log a WHERE a.gym_id = s.gym_id AND a.actor_user_id = s.user_id AND a.at >= :s30 AND """ + STAFF_WORK + """) n,
                                  (SELECT MAX(a.at) FROM audit_log a WHERE a.gym_id = s.gym_id AND a.actor_user_id = s.user_id AND """ + STAFF_WORK + """) last
                           FROM gym_staff s JOIN users u ON u.id = s.user_id WHERE s.gym_id=:g ORDER BY s.role, n DESC""",
                        s30=_utc(today - timedelta(days=29)))]
    actions_30 = Counter()
    for x in out_days[:30]:
        for t in x["top_actions"]:
            actions_30[t["action"]] += t["n"]
    return {"gym": {"id": g.id, "name": g.name, "city": g.city, "area": g.area, "live_from": g.lf.isoformat() if g.lf else None},
            "days": out_days, "staff": staff,
            "top_actions_30d": [{"action": a, "label": action_label(a), "n": n} for a, n in actions_30.most_common(10)],
            "active_days_30": sum(1 for x in out_days[:30] if x["active"] and not x["before_live"])}
