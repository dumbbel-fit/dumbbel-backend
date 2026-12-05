"""How often gyms use DUMBBEL — the engagement numbers for the console home (and investors).

A gym is ACTIVE on a day (India time) when, that day, either
  * its staff did something in DUMBBEL (any audited action by one of its owner/staff accounts: add member, record
    payment, renew, freeze, check someone in, change a plan, …), or
  * its members checked in (QR at the desk or self check-in).
"Team active" counts only the first kind: the gym's own people opening and working in the software.

Only live gyms count: approved (status active) and not marked as test. A gym's days start from its approval date, so
a gym approved last week isn't counted as "not using" for the weeks before it existed."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

IST = ZoneInfo("Asia/Kolkata")
LOOKBACK = 120  # days of history read (12 weeks of trend + retention windows)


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
                          WHERE a.at >= :s GROUP BY a.gym_id, d""", s=_utc(d0)):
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
