"""DUMBBEL.fit executive console (platform admins only): platform KPIs, growth, revenue, funnel, per-gym
performance + health, gym deep-dive, cities, users, platform activity, system status, AI summary, CSV export.
All money in paise. Days are IST (Asia/Kolkata)."""
import csv
import io
import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.deps import platform_admin
from app.errors import ApiError
from app.models import User
from app.responses import DocRoute, ERRORS
from app.services import ai, storage, testgyms
from app.services.cache import cache
from app.utils import clamp_limit, decode_cursor, encode_cursor, iso, utcnow

log = logging.getLogger("dumbbel.exec")
router = APIRouter(prefix="/internal", tags=["Executive console"], route_class=DocRoute, responses=ERRORS)
IST = timezone(timedelta(hours=5, minutes=30))
RANGES = {"7d": 7, "30d": 30, "90d": 90, "365d": 365}
Range = Literal["7d", "30d", "90d", "365d"]
PAY_DAY = "DATE(DATE_ADD(p.paid_at, INTERVAL 330 MINUTE))"


def _window(rng: str) -> dict:
    n = RANGES[rng]
    today = datetime.now(IST).date()
    start = today - timedelta(days=n - 1)
    pstart = start - timedelta(days=n)
    to_utc = lambda d: datetime(d.year, d.month, d.day, tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)
    return {"n": n, "today": today, "start": start, "pstart": pstart, "start_utc": to_utc(start),
            "pstart_utc": to_utc(pstart), "end_utc": to_utc(today + timedelta(days=1)),
            "today_utc": to_utc(today)}


def q1(db: Session, sql: str, **p):
    """Platform numbers leave test gyms out (app/services/testgyms.py); queries for one gym (`:g`) don't."""
    return db.execute(text(testgyms.scope(sql, p)), p).scalar() or 0


def rows(db: Session, sql: str, *, all_gyms: bool = False, **p):
    return [dict(r._mapping) for r in db.execute(text(sql if all_gyms else testgyms.scope(sql, p)), p)]


def delta(cur: float, prev: float) -> float | None:
    return None if not prev else round((cur - prev) / prev * 100, 1)


DUES_SQL = """
SELECT COALESCE(SUM(GREATEST(0, m.price_paise - COALESCE(pp.paid,0) - COALESCE(ca.applied,0))),0)
FROM memberships m
JOIN gym_members gmd ON gmd.id = m.member_id AND gmd.status = 'active'
LEFT JOIN (SELECT membership_id, SUM(amount_paise) paid FROM payments WHERE status='recorded' AND membership_id IS NOT NULL
           GROUP BY membership_id) pp ON pp.membership_id = m.id
LEFT JOIN (SELECT membership_id, SUM(amount_paise) applied FROM credit_applications WHERE reversed_at IS NULL
           GROUP BY membership_id) ca ON ca.membership_id = m.id
WHERE m.state <> 'cancelled' {extra}"""


@router.get("/overview", summary="Platform KPIs with period-over-period change, growth series and funnel")
def overview(rng: Range = Query("30d", alias="range"), admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    key = f"exec:ov:{rng}:{testgyms.cache_tag(db)}"
    hit = cache.get(key)
    if hit:
        return json.loads(hit)
    w = _window(rng)
    P = {"s": w["start_utc"], "e": w["end_utc"], "ps": w["pstart_utc"], "sd": w["start"], "psd": w["pstart"],
         "td": w["today"], "tu": w["today_utc"], "m30": utcnow().replace(tzinfo=None) - timedelta(days=30),
         "d1": utcnow().replace(tzinfo=None) - timedelta(days=1), "d7": w["today"] + timedelta(days=7)}

    gyms_by_status = {r["status"]: r["n"] for r in rows(db, "SELECT status, COUNT(*) n FROM gyms GROUP BY status")}
    gyms = {"total": sum(gyms_by_status.values()), "by_status": gyms_by_status,
            "new": q1(db, "SELECT COUNT(*) FROM gyms WHERE created_at >= :s", **P),
            "new_prev": q1(db, "SELECT COUNT(*) FROM gyms WHERE created_at >= :ps AND created_at < :s", **P),
            "businesses": q1(db, "SELECT COUNT(DISTINCT COALESCE(org_id, id)) FROM gyms"),
            "cities": q1(db, "SELECT COUNT(DISTINCT LOWER(TRIM(city))) FROM gyms WHERE city IS NOT NULL AND city <> ''"),
            "pending_over_48h": q1(db, "SELECT COUNT(*) FROM gyms WHERE status='pending' AND created_at < :d", d=P["d1"] - timedelta(days=1))}

    total_m = q1(db, "SELECT COUNT(*) FROM gym_members WHERE status='active'")
    on_app = q1(db, "SELECT COUNT(*) FROM gym_members gm JOIN users u ON u.id=gm.user_id WHERE gm.status='active' AND u.first_login_at IS NOT NULL")
    active_m = q1(db, "SELECT COUNT(DISTINCT member_id) FROM memberships WHERE state<>'cancelled' AND start_date<=:td AND end_date>=:td", **P)
    members = {"total": total_m, "active": active_m, "on_app": on_app,
               "app_adoption_pct": round(on_app / total_m * 100, 1) if total_m else 0,
               "new": q1(db, "SELECT COUNT(*) FROM gym_members WHERE created_at >= :s AND source <> 'import'", **P),
               "new_prev": q1(db, "SELECT COUNT(*) FROM gym_members WHERE created_at >= :ps AND created_at < :s AND source <> 'import'", **P),
               "imported": q1(db, "SELECT COUNT(*) FROM gym_members WHERE created_at >= :s AND source = 'import'", **P)}
    users = {"total": q1(db, "SELECT COUNT(*) FROM users WHERE deleted_at IS NULL"),
             "mau": q1(db, "SELECT COUNT(*) FROM users WHERE last_login_at >= :m30", **P),
             "dau": q1(db, "SELECT COUNT(*) FROM users WHERE last_login_at >= :d1", **P),
             "new": q1(db, "SELECT COUNT(*) FROM users WHERE first_login_at >= :s", **P),
             "staff": q1(db, "SELECT COUNT(*) FROM gym_staff WHERE status='active'")}

    ci_now = q1(db, "SELECT COUNT(*) FROM checkins WHERE result='success' AND local_date >= :sd", **P)
    ci_prev = q1(db, "SELECT COUNT(*) FROM checkins WHERE result='success' AND local_date >= :psd AND local_date < :sd", **P)
    by_method = {r["method"]: r["n"] for r in rows(db, "SELECT method, COUNT(*) n FROM checkins WHERE result='success' AND local_date >= :sd GROUP BY method", **P)}
    denied = q1(db, "SELECT COUNT(*) FROM checkins WHERE result<>'success' AND local_date >= :sd", **P)
    checkins = {"total": ci_now, "prev": ci_prev, "change_pct": delta(ci_now, ci_prev),
                "today": q1(db, "SELECT COUNT(*) FROM checkins WHERE result='success' AND local_date = :td", **P),
                "unique_members": q1(db, "SELECT COUNT(DISTINCT member_id) FROM checkins WHERE result='success' AND local_date >= :sd", **P),
                "per_day": round(ci_now / w["n"], 1), "by_method": by_method, "denied": denied,
                "plan_denied_members": q1(db, f"SELECT COUNT(DISTINCT member_id) FROM checkins WHERE result IN {PLAN_IN} AND local_date >= :sd", **P),
                "plan_denied_attempts": q1(db, f"SELECT COUNT(*) FROM checkins WHERE result IN {PLAN_IN} AND local_date >= :sd", **P),
                "plan_denied_today": q1(db, f"SELECT COUNT(DISTINCT member_id) FROM checkins WHERE result IN {PLAN_IN} AND local_date = :td", **P),
                "self_share_pct": round(by_method.get("self", 0) / ci_now * 100, 1) if ci_now else 0}

    g_now = q1(db, "SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE status='recorded' AND source<>'import' AND paid_at >= :s", **P)
    g_prev = q1(db, "SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE status='recorded' AND source<>'import' AND paid_at >= :ps AND paid_at < :s", **P)
    n_pay = q1(db, "SELECT COUNT(*) FROM payments WHERE status='recorded' AND source<>'import' AND paid_at >= :s", **P)
    money = {"gmv_paise": int(g_now), "gmv_prev_paise": int(g_prev), "change_pct": delta(g_now, g_prev),
             "payments": n_pay, "avg_ticket_paise": int(g_now / n_pay) if n_pay else 0,
             "today_paise": int(q1(db, "SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE status='recorded' AND source<>'import' AND paid_at >= :tu", **P)),
             "by_method": {r["method"]: int(r["v"]) for r in rows(db, "SELECT method, SUM(amount_paise) v FROM payments WHERE status='recorded' AND source<>'import' AND paid_at >= :s GROUP BY method", **P)},
             "by_source": {r["source"]: int(r["v"]) for r in rows(db, "SELECT source, SUM(amount_paise) v FROM payments WHERE status='recorded' AND paid_at >= :s GROUP BY source", **P)},
             "imported_history_paise": int(q1(db, "SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE status='recorded' AND source='import'")),
             "dues_outstanding_paise": int(q1(db, DUES_SQL.format(extra=""))),
             "voided": q1(db, "SELECT COUNT(*) FROM payments WHERE status='voided' AND voided_at >= :s", **P)}

    ended = q1(db, "SELECT COUNT(*) FROM memberships WHERE state<>'cancelled' AND end_date >= :sd AND end_date < :td", **P)
    renewed = q1(db, """SELECT COUNT(*) FROM memberships m WHERE m.state<>'cancelled' AND m.end_date >= :sd AND m.end_date < :td
                        AND EXISTS (SELECT 1 FROM memberships n WHERE n.member_id=m.member_id AND n.state<>'cancelled'
                                    AND n.start_date > m.start_date)""", **P)
    memberships = {"sold": q1(db, "SELECT COUNT(*) FROM memberships WHERE created_at >= :s AND source='manual'", **P),
                   "sold_prev": q1(db, "SELECT COUNT(*) FROM memberships WHERE created_at >= :ps AND created_at < :s AND source='manual'", **P),
                   "ended": ended, "renewed": renewed, "renewal_rate_pct": round(renewed / ended * 100, 1) if ended else None,
                   "churned": ended - renewed,
                   "expiring_7d": q1(db, "SELECT COUNT(*) FROM memberships WHERE state<>'cancelled' AND end_date >= :td AND end_date <= :d7", **P),
                   "frozen": q1(db, "SELECT COUNT(*) FROM memberships WHERE state='frozen'"),
                   "suspended": q1(db, "SELECT COUNT(*) FROM memberships WHERE suspended_at IS NOT NULL AND state<>'cancelled' AND end_date >= :td", **P)}

    upi_st = {r["status"]: r["n"] for r in rows(db, "SELECT status, COUNT(*) n FROM upi_payment_requests WHERE created_at >= :s GROUP BY status", **P)}
    mins = [r["m"] for r in rows(db, "SELECT TIMESTAMPDIFF(MINUTE, claimed_at, decided_at) m FROM upi_payment_requests WHERE status='verified' AND claimed_at IS NOT NULL AND decided_at >= :s", **P) if r["m"] is not None]
    mins.sort()
    upi = {"by_status": upi_st, "verified_paise": int(q1(db, "SELECT COALESCE(SUM(amount_paise),0) FROM upi_payment_requests WHERE status='verified' AND decided_at >= :s", **P)),
           "median_verify_min": mins[len(mins) // 2] if mins else None, "waiting_now": q1(db, "SELECT COUNT(*) FROM upi_payment_requests WHERE status='claimed'"),
           "gyms_with_upi": q1(db, "SELECT COUNT(DISTINCT gym_id) FROM gym_upi_accounts WHERE active=1"),
           "business_upi_ids": q1(db, "SELECT COUNT(*) FROM gym_upi_accounts WHERE active=1 AND account_type='merchant'")}
    engagement = {"food_logs": q1(db, "SELECT COUNT(*) FROM food_logs WHERE created_at >= :s AND meal<>'water'", **P),
                  "food_loggers": q1(db, "SELECT COUNT(DISTINCT user_id) FROM food_logs WHERE created_at >= :s", **P),
                  "fitness_profiles": q1(db, "SELECT COUNT(*) FROM users WHERE fitness_profile IS NOT NULL"),
                  "badges_earned": q1(db, "SELECT COALESCE(SUM(JSON_LENGTH(badges)),0) FROM gym_members WHERE badges IS NOT NULL"),
                  "on_leaderboard_pct": round(q1(db, "SELECT COUNT(*) FROM users WHERE show_on_leaderboard=1 AND first_login_at IS NOT NULL") /
                                              max(1, q1(db, "SELECT COUNT(*) FROM users WHERE first_login_at IS NOT NULL")) * 100, 1)}

    # daily series (IST)
    days = [w["start"] + timedelta(days=i) for i in range(w["n"])]
    ci_d = {r["d"]: r["n"] for r in rows(db, "SELECT local_date d, COUNT(*) n FROM checkins WHERE result='success' AND local_date >= :sd GROUP BY local_date", **P)}
    gmv_d = {r["d"]: int(r["v"]) for r in rows(db, f"SELECT {PAY_DAY} d, SUM(amount_paise) v FROM payments p WHERE status='recorded' AND source<>'import' AND paid_at >= :s GROUP BY d", **P)}
    mem_d = {r["d"]: r["n"] for r in rows(db, "SELECT DATE(DATE_ADD(created_at, INTERVAL 330 MINUTE)) d, COUNT(*) n FROM gym_members WHERE created_at >= :s GROUP BY d", **P)}
    gym_d = {r["d"]: r["n"] for r in rows(db, "SELECT DATE(DATE_ADD(created_at, INTERVAL 330 MINUTE)) d, COUNT(*) n FROM gyms WHERE created_at >= :s GROUP BY d", **P)}
    series = [{"date": d.isoformat(), "checkins": ci_d.get(d, 0), "gmv_paise": gmv_d.get(d, 0), "new_members": mem_d.get(d, 0),
               "new_gyms": gym_d.get(d, 0)} for d in days]
    hours = rows(db, "SELECT HOUR(DATE_ADD(at, INTERVAL 330 MINUTE)) h, COUNT(*) n FROM checkins WHERE result='success' AND local_date >= :sd GROUP BY h", **P)
    by_hour = [0] * 24
    for r in hours:
        by_hour[int(r["h"])] = r["n"]
    funnel = {"gyms_registered": gyms["total"],
              "gyms_with_documents": q1(db, "SELECT COUNT(DISTINCT gym_id) FROM gym_documents"),
              "gyms_approved": gyms_by_status.get("active", 0),
              "gyms_with_members": q1(db, "SELECT COUNT(DISTINCT gym_id) FROM gym_members"),
              "gyms_with_checkins_period": q1(db, "SELECT COUNT(DISTINCT gym_id) FROM checkins WHERE result='success' AND local_date >= :sd", **P),
              "members_total": total_m, "members_on_app": on_app,
              "members_checked_in_period": checkins["unique_members"]}
    out = {"range": rng, "from": w["start"].isoformat(), "to": w["today"].isoformat(), "gyms": gyms, "members": members,
           "users": users, "checkins": checkins, "money": money, "memberships": memberships, "upi": upi,
           "engagement": engagement, "series": series, "by_hour": by_hour, "funnel": funnel,
           "test_gyms_excluded": len(testgyms.test_gym_ids(db)), "generated_at": utcnow().isoformat()}
    cache.set(key, json.dumps(out, default=str), ex=120)
    return out


GYM_SQL = """
SELECT g.id, g.name, g.code_prefix, g.city, g.area, g.status, g.is_test, g.created_at, g.approved_at, COALESCE(g.org_id, g.id) org,
  u.name owner_name, u.phone owner_phone,
  (SELECT COUNT(*) FROM gym_members gm WHERE gm.gym_id=g.id AND gm.status='active') members,
  (SELECT COUNT(*) FROM gym_members gm JOIN users uu ON uu.id=gm.user_id WHERE gm.gym_id=g.id AND gm.status='active' AND uu.first_login_at IS NOT NULL) on_app,
  (SELECT COUNT(DISTINCT m.member_id) FROM memberships m WHERE m.gym_id=g.id AND m.state<>'cancelled' AND m.start_date<=:td AND m.end_date>=:td) active_members,
  (SELECT COALESCE(SUM(p.amount_paise),0) FROM payments p WHERE p.gym_id=g.id AND p.status='recorded' AND p.source<>'import' AND p.paid_at>=:s) gmv,
  (SELECT COALESCE(SUM(p.amount_paise),0) FROM payments p WHERE p.gym_id=g.id AND p.status='recorded' AND p.source<>'import' AND p.paid_at>=:ps AND p.paid_at<:s) gmv_prev,
  (SELECT COUNT(*) FROM gym_staff s WHERE s.gym_id=g.id AND s.status<>'deactivated') staff,
  (SELECT COUNT(*) FROM gym_upi_accounts a WHERE a.gym_id=g.id AND a.active=1) upi_ids,
  (SELECT COUNT(*) FROM plans pl WHERE pl.gym_id=g.id AND pl.active=1) plans,
  (SELECT COUNT(*) FROM gym_members gm WHERE gm.gym_id=g.id) members_all,
  (SELECT COALESCE(SUM(p.amount_paise),0) FROM payments p WHERE p.gym_id=g.id AND p.status='recorded' AND p.paid_at>=:tu) collected_today,
  (SELECT COALESCE(SUM(p.amount_paise),0) FROM payments p WHERE p.gym_id=g.id AND p.status='recorded' AND p.paid_at>=:mu) collected_month,
  (SELECT COALESCE(SUM(p.amount_paise),0) FROM payments p WHERE p.gym_id=g.id AND p.status='recorded') collected_all,
  (SELECT COALESCE(SUM(p.amount_paise),0) FROM payments p WHERE p.gym_id=g.id AND p.status='recorded' AND p.source='import') imported_all,
  (SELECT w.status FROM gym_whatsapp w WHERE w.gym_id=g.id) whatsapp,
  (SELECT MAX(a.at) FROM audit_log a WHERE a.gym_id=g.id) last_activity_at,
  (SELECT COUNT(*) FROM payments p WHERE p.gym_id=g.id AND p.status='recorded' AND p.source<>'import' AND p.paid_at>=:s) payments,
  (SELECT COUNT(*) FROM memberships m WHERE m.gym_id=g.id AND m.state<>'cancelled' AND m.end_date>=:sd AND m.end_date<:td) ended,
  (SELECT COUNT(*) FROM memberships m WHERE m.gym_id=g.id AND m.state<>'cancelled' AND m.end_date>=:sd AND m.end_date<:td
     AND EXISTS (SELECT 1 FROM memberships n WHERE n.member_id=m.member_id AND n.state<>'cancelled' AND n.start_date>m.start_date)) renewed,
  (SELECT COUNT(*) FROM memberships m WHERE m.gym_id=g.id AND m.state<>'cancelled' AND m.end_date>=:td AND m.end_date<=DATE_ADD(:td, INTERVAL 7 DAY)) expiring_7d,
  (SELECT COUNT(*) FROM users uu JOIN gym_members gm ON gm.user_id=uu.id WHERE gm.gym_id=g.id AND gm.status='active' AND uu.last_login_at>=DATE_SUB(:tu, INTERVAL 30 DAY)) mau
FROM gyms g LEFT JOIN users u ON u.id = g.owner_user_id"""

PLAN_IN = "('expired','cancelled','frozen','suspended','not_started')"  # check-ins refused because of the plan
# Per-gym numbers over a date range, one grouped query each instead of a sub-query per gym: inside a per-gym sub-query
# MySQL can't use the date part of an index, so each gym's whole check-in history was read. Same numbers (a gym with
# no rows gets 0, or None for last_checkin_at, as the sub-query gave).
GYM_GROUPED = {
    "checkins": "SELECT gym_id k, COUNT(*) v FROM checkins WHERE result='success' AND local_date>=:sd GROUP BY gym_id",
    "checkins_prev": "SELECT gym_id k, COUNT(*) v FROM checkins WHERE result='success' AND local_date>=:psd AND local_date<:sd GROUP BY gym_id",
    "last_checkin_at": "SELECT gym_id k, MAX(at) v FROM checkins WHERE result='success' GROUP BY gym_id",
    "checkins_today": "SELECT gym_id k, COUNT(*) v FROM checkins WHERE result='success' AND local_date=:td GROUP BY gym_id",
    "sold": "SELECT gym_id k, COUNT(*) v FROM memberships WHERE source='manual' AND created_at>=:s GROUP BY gym_id",
    "plan_denied": f"SELECT gym_id k, COUNT(DISTINCT member_id) v FROM checkins WHERE result IN {PLAN_IN} AND local_date>=:sd GROUP BY gym_id",
    "plan_denied_today": f"SELECT gym_id k, COUNT(DISTINCT member_id) v FROM checkins WHERE result IN {PLAN_IN} AND local_date=:td GROUP BY gym_id",
}
DUES_BY_GYM = DUES_SQL.replace("SELECT COALESCE(SUM(", "SELECT m.gym_id, COALESCE(SUM(", 1) + " GROUP BY m.gym_id"


def _health(r: dict, w: dict) -> tuple[int, list[str]]:
    flags, score = [], 100
    now = utcnow().replace(tzinfo=None)
    if r["status"] == "pending":
        age_h = (now - r["created_at"]).total_seconds() / 3600
        if age_h > 48:
            flags.append(f"Pending approval {int(age_h // 24)} days")
        return 50, flags
    if r["status"] in ("suspended", "rejected"):
        return 0, [r["status"].title()]
    if not r["members"]:
        flags.append("No members yet")
        score -= 40
    last = r["last_checkin_at"]
    if not last or (now - last).days >= 7:
        flags.append("No check-ins in 7+ days")
        score -= 30
    adopt = r["on_app"] / r["members"] * 100 if r["members"] else 0
    if r["members"] and adopt < 20:
        flags.append(f"Low app adoption ({adopt:.0f}%)")
        score -= 15
    if r["active_members"] and r["checkins"] / max(1, r["active_members"]) / max(1, w["n"] / 7) < 1:
        flags.append("Members visit < 1×/week")
        score -= 10
    if r["checkins_prev"] and r["checkins"] < r["checkins_prev"] * 0.7:
        flags.append("Check-ins down 30%+")
        score -= 15
    if not r["upi_ids"]:
        flags.append("No UPI ID")
        score -= 5
    if not r["plans"]:
        flags.append("No active plans")
        score -= 10
    return max(0, min(100, score)), flags


SETUP_FLAGS = ("No members yet", "Low app adoption", "No UPI ID", "No active plans")


def _early_warning(db: Session) -> dict:
    """Early-warning assessment per approved gym (test gyms included), cached. Never breaks the gym table: on any
    error the old rule-based health is used instead."""
    try:
        from app.routers.gym_health import all_assessments
        return {g["gym_id"]: g for g in all_assessments(db)["gyms"]}
    except Exception:  # noqa: BLE001
        log.exception("early warning failed; falling back to rule-based health")
        return {}


def at_risk(r: dict) -> bool:
    if r["status"] != "active":
        return False
    return r["risk_level"] in ("at_risk", "critical") if r.get("risk_level") else r["health"] < 60


GYM_ROWS_TTL = 120  # same as the other console numbers


def _num(v):
    from decimal import Decimal
    if isinstance(v, Decimal):
        return float(v)
    raise TypeError(type(v).__name__)


def gym_rows(db: Session, rng: str, status: str | None = None, q: str | None = None, include_test: bool = False) -> list[dict]:
    """One row per gym. Test gyms are left out unless `include_test` (then each row says `is_test`).
    Without a status / search filter the full table (test gyms included) is built once and kept for a couple of
    minutes, so the gym list, its sorting and paging, cities, attention and a gym's page share it."""
    if status or q:
        return _gym_rows(db, rng, status, q, include_test)
    from app.routers.insights import ckey
    key = ckey(f"exec:gymrows:{rng}")
    hit = cache.get(key)
    every = json.loads(hit) if hit else None
    if every is None:
        every = _gym_rows(db, rng, None, None, True)
        try:  # Decimal → float, as the API response does; any other odd value means it just isn't cached
            cache.set(key, json.dumps(every, default=_num), ex=GYM_ROWS_TTL)
        except (TypeError, ValueError):
            log.warning("gym rows not cached: a value isn't plain JSON")
    return every if include_test else [r for r in every if not r["is_test"]]


def _gym_rows(db: Session, rng: str, status: str | None, q: str | None, include_test: bool) -> list[dict]:
    w = _window(rng)
    m_first = w["today"].replace(day=1)
    P = {"s": w["start_utc"], "ps": w["pstart_utc"], "sd": w["start"], "psd": w["pstart"], "td": w["today"],
         "tu": w["today_utc"], "mu": datetime(m_first.year, m_first.month, 1, tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)}
    dues = {r["gym_id"]: int(r[list(r)[1]] or 0) for r in rows(db, DUES_BY_GYM.format(extra=""), all_gyms=True)}
    sql, extra = GYM_SQL, []
    if status:
        extra.append("g.status = :status")
        P["status"] = status
    if q:
        extra.append("(g.name LIKE :q OR g.city LIKE :q OR g.area LIKE :q OR g.code_prefix LIKE :q OR u.phone LIKE :q)")
        P["q"] = f"%{q.strip()}%"
    if not include_test:
        extra.append("g.is_test = 0")
    if extra:
        sql += " WHERE " + " AND ".join(extra)
    out = []
    early = _early_warning(db)
    grouped = {k: {x["k"]: x["v"] for x in rows(db, q, all_gyms=True, **P)} for k, q in GYM_GROUPED.items()}
    for r in rows(db, sql, all_gyms=True, **P):  # per-gym subqueries: test gyms are filtered by the WHERE above
        for k, vals in grouped.items():
            r[k] = vals.get(r["id"], None if k == "last_checkin_at" else 0)
        score, flags = _health(r, w)
        a = early.get(r["id"]) if r["status"] == "active" else None
        if a:  # performance from the early warning, setup gaps from the checklist rules
            score = a["health"]
            flags = [x["title"] for x in a["signals"]] + [f for f in flags if f.startswith(SETUP_FLAGS)]
        r["risk_level"], r["risk_signals"] = (a["level"], len(a["signals"])) if a else (None, 0)
        r.update(health=score, flags=flags, is_test=bool(r["is_test"]),
                 app_adoption_pct=round(r["on_app"] / r["members"] * 100, 1) if r["members"] else 0,
                 checkins_change_pct=delta(r["checkins"], r["checkins_prev"]), gmv_change_pct=delta(r["gmv"], r["gmv_prev"]),
                 visits_per_active_week=round(r["checkins"] / max(1, r["active_members"]) / max(1, w["n"] / 7), 2) if r["active_members"] else 0,
                 created_at=iso(r["created_at"].replace(tzinfo=timezone.utc)) if r["created_at"] else None,
                 approved_at=iso(r["approved_at"].replace(tzinfo=timezone.utc)) if r["approved_at"] else None,
                 last_checkin_at=iso(r["last_checkin_at"].replace(tzinfo=timezone.utc)) if r["last_checkin_at"] else None,
                 last_activity_at=iso(r["last_activity_at"].replace(tzinfo=timezone.utc)) if r["last_activity_at"] else None,
                 gmv=int(r["gmv"]), gmv_prev=int(r["gmv_prev"]), dues_paise=dues.get(r["id"], 0),
                 collected_today=int(r["collected_today"]), collected_month=int(r["collected_month"]),
                 collected_all=int(r["collected_all"]), imported_all=int(r["imported_all"]),
                 whatsapp=r["whatsapp"] or "not_set_up",
                 renewal_rate_pct=round(r["renewed"] / r["ended"] * 100, 1) if r["ended"] else None)
        out.append(r)
    return out


SORTS = {"gmv": lambda r: -r["gmv"], "checkins": lambda r: -r["checkins"], "members": lambda r: -r["members"],
         "health": lambda r: r["health"], "adoption": lambda r: -r["app_adoption_pct"], "newest": lambda r: r["created_at"] or "",
         "name": lambda r: (r["name"] or "").lower()}


@router.get("/usage", summary="How often gyms use DUMBBEL: daily / weekly / monthly active gyms, frequency, trend, retention, features",
            description="A gym is active on a day when its staff did something in DUMBBEL or its members checked in. "
                        "Live (approved, non-test) gyms only. Cached 10 minutes.")
def usage(admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    from app.services.usage import gym_usage
    key = f"exec:usage:{testgyms.cache_tag(db)}"
    hit = cache.get(key)
    if hit:
        return json.loads(hit)
    out = gym_usage(db)
    cache.set(key, json.dumps(out), ex=600)
    return out


@router.get("/usage/gyms", summary="Every live gym's usage, row by row: days a week, last active, staff vs member activity, 28-day strip")
def usage_gyms(admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    from app.services.usage import gym_usage_rows
    key = f"exec:usage-gyms:{testgyms.cache_tag(db)}"
    hit = cache.get(key)
    if hit:
        return json.loads(hit)
    out = gym_usage_rows(db)
    cache.set(key, json.dumps(out), ex=300)
    return out


@router.get("/usage/gyms/{gymId}", summary="One gym's usage day by day (60 days): check-ins, staff actions, payments, plans sold, staff")
def usage_gym(gymId: str, days: int = Query(60, ge=7, le=120), admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    from app.services.usage import gym_usage_detail
    out = gym_usage_detail(db, gymId, days)
    if not out:
        raise ApiError(404, "NOT_FOUND", "That gym wasn’t found.")
    return out


@router.get("/workouts", summary="Workout plans: adoption, weekly use and completion, what members choose, per gym")
def workouts(admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    from app.services.workout_stats import workout_stats
    key = f"exec:workouts:{testgyms.cache_tag(db)}"
    hit = cache.get(key)
    if hit:
        return json.loads(hit)
    out = workout_stats(db)
    cache.set(key, json.dumps(out, default=str), ex=300)
    return out


@router.get("/analytics/gyms", summary="Every gym's performance: members, check-ins, GMV, adoption, health score + flags")
def analytics_gyms(rng: Range = Query("30d", alias="range"), sort: Literal["gmv", "checkins", "members", "health", "adoption", "newest", "name"] = "gmv",
                   status: Literal["pending", "active", "rejected", "suspended"] | None = None, q: str | None = None,
                   test: Literal["live", "test", "all"] = Query("live", description="live = real gyms only (default) · test = test gyms only · all"),
                   limit: int = Query(50, ge=1, le=100), cursor: str | None = None,
                   admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    every = gym_rows(db, rng, status, q, include_test=True)
    data = [r for r in every if test == "all" or r["is_test"] == (test == "test")]
    data.sort(key=SORTS[sort], reverse=(sort == "newest"))
    off = int(decode_cursor(cursor).get("o", 0))
    lim = clamp_limit(limit)
    page = data[off:off + lim]
    S = lambda k: sum(r[k] for r in data)
    ids = [r["id"] for r in data]
    people = {"people": 0, "people_on_app": 0}
    if ids:
        marks = ",".join(f":i{i}" for i in range(len(ids)))
        people = rows(db, f"""SELECT COUNT(DISTINCT gm.user_id) people, COUNT(DISTINCT CASE WHEN u.first_login_at IS NOT NULL THEN gm.user_id END) people_on_app
                              FROM gym_members gm JOIN users u ON u.id=gm.user_id WHERE gm.status='active' AND gm.gym_id IN ({marks})""",
                      all_gyms=True, **{f"i{i}": v for i, v in enumerate(ids)})[0]
    tot = {"gyms": len(data), "live_gyms": sum(1 for r in data if r["status"] == "active"),
           "pending_gyms": sum(1 for r in data if r["status"] == "pending"),
           "members": S("members"), "members_all": S("members_all"), "active_members": S("active_members"), "on_app": S("on_app"),
           "people": int(people["people"] or 0), "people_on_app": int(people["people_on_app"] or 0),
           "staff": S("staff"), "gmv": S("gmv"), "checkins": S("checkins"), "checkins_today": S("checkins_today"),
           "collected_today": S("collected_today"), "collected_month": S("collected_month"), "collected_all": S("collected_all"),
           "dues_paise": S("dues_paise"), "sold": S("sold"), "plan_denied": S("plan_denied"),
           "plan_denied_today": S("plan_denied_today"), "whatsapp_connected": sum(1 for r in data if r["whatsapp"] == "connected"),
           "at_risk": sum(1 for r in data if at_risk(r))}
    tabs = {"live": sum(1 for r in every if not r["is_test"]), "test": sum(1 for r in every if r["is_test"]), "all": len(every)}
    return {"items": page, "test_counts": tabs, "next_cursor": encode_cursor({"o": off + lim}) if off + lim < len(data) else None, "totals": tot}


@router.get("/analytics/gyms.csv", summary="Export the gym performance table as CSV", responses={200: {"content": {"text/csv": {}}}})
def analytics_gyms_csv(rng: Range = Query("30d", alias="range"), admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    data = sorted(gym_rows(db, rng, include_test=True), key=lambda r: (r["is_test"], -r["gmv"]))
    buf = io.StringIO()
    wr = csv.writer(buf)
    wr.writerow(["Gym", "Code", "City", "Area", "Status", "Owner", "Owner phone", "Members", "Active members", "On app %",
                 f"Check-ins ({rng})", "Check-ins change %", f"GMV ₹ ({rng})", "GMV change %", "Visits/active member/week",
                 "Staff", "UPI IDs", "Health", "Flags", "Last check-in", "Registered", "Test gym"])
    for r in data:
        wr.writerow([r["name"], r["code_prefix"], r["city"], r["area"], r["status"], r["owner_name"], r["owner_phone"], r["members"],
                     r["active_members"], r["app_adoption_pct"], r["checkins"], r["checkins_change_pct"], f"{r['gmv'] / 100:.2f}",
                     r["gmv_change_pct"], r["visits_per_active_week"], r["staff"], r["upi_ids"], r["health"], "; ".join(r["flags"]),
                     r["last_checkin_at"] or "", r["created_at"] or "", "yes" if r["is_test"] else ""])
    return Response("﻿" + buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="dumbbel-gyms-{rng}-{date.today().isoformat()}.csv"'})


@router.get("/analytics/gyms/{gymId}", summary="Gym deep-dive: KPIs, daily series, plans mix, busiest hours, staff, recent activity")
def analytics_gym(gymId: str, rng: Range = Query("30d", alias="range"), admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    base = [r for r in gym_rows(db, rng, include_test=True) if r["id"] == gymId]
    if not base:
        raise ApiError(404, "NOT_FOUND", "That gym wasn’t found.")
    w = _window(rng)
    P = {"g": gymId, "s": w["start_utc"], "sd": w["start"], "td": w["today"]}
    days = [w["start"] + timedelta(days=i) for i in range(w["n"])]
    ci_d = {r["d"]: r["n"] for r in rows(db, "SELECT local_date d, COUNT(*) n FROM checkins WHERE gym_id=:g AND result='success' AND local_date >= :sd GROUP BY local_date", **P)}
    gmv_d = {r["d"]: int(r["v"]) for r in rows(db, f"SELECT {PAY_DAY} d, SUM(amount_paise) v FROM payments p WHERE gym_id=:g AND status='recorded' AND source<>'import' AND paid_at >= :s GROUP BY d", **P)}
    by_hour = [0] * 24
    for r in rows(db, "SELECT HOUR(DATE_ADD(at, INTERVAL 330 MINUTE)) h, COUNT(*) n FROM checkins WHERE gym_id=:g AND result='success' AND local_date >= :sd GROUP BY h", **P):
        by_hour[int(r["h"])] = r["n"]
    plans = rows(db, """SELECT m.plan_name name, COUNT(*) sold, SUM(m.price_paise) value FROM memberships m
                        WHERE m.gym_id=:g AND m.created_at >= :s AND m.state<>'cancelled' GROUP BY m.plan_name ORDER BY sold DESC LIMIT 8""", **P)
    # each active member once, by their current plan — the same rule as the gym's own dashboard (not every plan ever sold)
    from collections import Counter as _C
    from app.models import Gym as _Gym, GymMember as _GM
    from app.services.rules import load_states
    _g = db.get(_Gym, gymId)
    _ids = list(db.scalars(select(_GM.id).where(_GM.gym_id == gymId, _GM.status == "active")))
    _st = load_states(db, _g, _ids) if _ids else {}
    status_mix = [{"st": k, "n": n} for k, n in _C(s.status if s.current else "no_plan" for s in _st.values()).most_common()]
    staff = rows(db, """SELECT s.id, u.name, u.phone, s.role, s.staff_role, s.status, s.can_record_payments, u.last_login_at FROM gym_staff s JOIN users u ON u.id=s.user_id
                        WHERE s.gym_id=:g ORDER BY s.role, u.name""", **P)
    for s in staff:
        s["last_login_at"] = iso(s["last_login_at"].replace(tzinfo=timezone.utc)) if s["last_login_at"] else None
    recent = rows(db, "SELECT at, action, summary FROM audit_log WHERE gym_id=:g ORDER BY id DESC LIMIT 15", **P)
    for r in recent:
        r["at"] = iso(r["at"].replace(tzinfo=timezone.utc))
    return {"gym": base[0], "range": rng, "dues_outstanding_paise": int(q1(db, DUES_SQL.format(extra="AND m.gym_id = :g"), g=gymId)),
            "series": [{"date": d.isoformat(), "checkins": ci_d.get(d, 0), "gmv_paise": gmv_d.get(d, 0)} for d in days],
            "by_hour": by_hour, "plans": [{**p, "value": int(p["value"] or 0)} for p in plans],
            "membership_status": {r["st"]: r["n"] for r in status_mix}, "staff": staff, "recent_activity": recent,
            "documents": [{"id": d["id"], "type": d["type"], "status": d["status"], "url": storage.signed_get_url(d["file_key"], 300)}
                          for d in rows(db, "SELECT id, type, status, file_key FROM gym_documents WHERE gym_id=:g", **P)]}


@router.get("/analytics/cities", summary="Gyms, members, check-ins and GMV by city")
def analytics_cities(rng: Range = Query("30d", alias="range"), admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    agg: dict[str, dict] = {}
    for r in gym_rows(db, rng):
        c = (r["city"] or "Unknown").strip().title()
        a = agg.setdefault(c, {"city": c, "gyms": 0, "active_gyms": 0, "members": 0, "on_app": 0, "checkins": 0, "gmv": 0})
        a["gyms"] += 1
        a["active_gyms"] += r["status"] == "active"
        for k in ("members", "on_app", "checkins", "gmv"):
            a[k] += r[k]
    out = sorted(agg.values(), key=lambda x: -x["gmv"])
    for a in out:
        a["app_adoption_pct"] = round(a["on_app"] / a["members"] * 100, 1) if a["members"] else 0
    return {"items": out}


@router.get("/attention", summary="What needs the team's attention now: approvals queue, at-risk gyms, UPI backlog")
def attention(admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    data = gym_rows(db, "30d")
    pending = sorted([r for r in data if r["status"] == "pending"], key=lambda r: r["created_at"] or "")
    risk = sorted([r for r in data if at_risk(r)], key=lambda r: r["health"])
    upi = rows(db, """SELECT g.id, g.name, COUNT(*) n, MIN(r.claimed_at) oldest FROM upi_payment_requests r JOIN gyms g ON g.id=r.gym_id
                      WHERE r.status='claimed' GROUP BY g.id, g.name ORDER BY n DESC LIMIT 10""")
    for r in upi:
        r["oldest"] = iso(r["oldest"].replace(tzinfo=timezone.utc)) if r["oldest"] else None
    disputes = rows(db, """SELECT gm.id member_id, gm.display_name, g.name gym, gm.claim_disputed_at at FROM gym_members gm JOIN gyms g ON g.id=gm.gym_id
                           WHERE gm.claim_disputed_at IS NOT NULL ORDER BY gm.claim_disputed_at DESC LIMIT 10""")
    for r in disputes:
        r["at"] = iso(r["at"].replace(tzinfo=timezone.utc))
    keep = ("id", "name", "city", "status", "created_at", "health", "risk_level", "flags", "members", "checkins")
    dels = rows(db, """SELECT id, gym_id, gym_name, city, requester_name, created_at FROM gym_deletion_requests
                       WHERE status='pending' ORDER BY created_at LIMIT 20""")
    for r in dels:
        r["created_at"] = iso(r["created_at"].replace(tzinfo=timezone.utc))
    return {"deletion_requests": dels, "pending_approvals": [{k: r[k] for k in keep} for r in pending],
            "at_risk": [{k: r[k] for k in keep} for r in risk[:15]], "upi_backlog": upi, "claim_disputes": disputes}


@router.get("/users", summary="Find any user by name or phone: their gyms (staff) and memberships")
def users_search(q: str = Query(..., min_length=3), admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    digits = "".join(ch for ch in q if ch.isdigit())
    like = f"%{q.strip()}%"
    found = rows(db, """SELECT id, name, phone, email, is_platform_admin, first_login_at, last_login_at, created_at, deletion_requested_at
                        FROM users WHERE deleted_at IS NULL AND (name LIKE :q OR email LIKE :q OR phone LIKE :d) ORDER BY last_login_at DESC LIMIT 25""",
                 all_gyms=True, q=like, d=f"%{digits[-10:]}%" if len(digits) >= 4 else "__none__")
    for u in found:
        u["staff_of"] = rows(db, """SELECT g.id gym_id, g.name gym, g.is_test, s.role, s.staff_role, s.status FROM gym_staff s JOIN gyms g ON g.id=s.gym_id
                                    WHERE s.user_id=:u""", all_gyms=True, u=u["id"])
        u["memberships"] = rows(db, """SELECT gm.id member_id, g.id gym_id, g.name gym, g.is_test, gm.member_code, gm.status, gm.last_checkin_at
                                       FROM gym_members gm JOIN gyms g ON g.id=gm.gym_id WHERE gm.user_id=:u""", all_gyms=True, u=u["id"])
        for x in u["staff_of"] + u["memberships"]:
            x["is_test"] = bool(x["is_test"])
        for k in ("first_login_at", "last_login_at", "created_at", "deletion_requested_at"):
            u[k] = iso(u[k].replace(tzinfo=timezone.utc)) if u[k] else None
        for m in u["memberships"]:
            m["last_checkin_at"] = iso(m["last_checkin_at"].replace(tzinfo=timezone.utc)) if m["last_checkin_at"] else None
        u["is_platform_admin"] = bool(u["is_platform_admin"])
    return {"items": found}


@router.get("/activity", summary="Platform-wide activity (every audited write, all gyms)")
def platform_activity(gym_id: str | None = None, action: str | None = None, limit: int = Query(50, ge=1, le=100),
                      cursor: str | None = None, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    where, P = ["1=1"], {}
    if gym_id:
        where.append("a.gym_id = :g")
        P["g"] = gym_id
    if action:
        where.append("a.action LIKE :a")
        P["a"] = f"{action}%"
    c = decode_cursor(cursor)
    if c:
        where.append("a.id < :cid")
        P["cid"] = int(c["id"])
    lim = clamp_limit(limit)
    rs = rows(db, f"""SELECT a.id, a.at, a.action, a.summary, a.entity_type, a.gym_id, g.name gym, g.is_test, u.name actor
                      FROM audit_log a LEFT JOIN gyms g ON g.id=a.gym_id LEFT JOIN users u ON u.id=a.actor_user_id
                      WHERE {' AND '.join(where)} ORDER BY a.id DESC LIMIT {lim + 1}""", all_gyms=True, **P)
    nxt = encode_cursor({"id": rs[lim - 1]["id"]}) if len(rs) > lim else None
    for r in rs:
        r["at"] = iso(r["at"].replace(tzinfo=timezone.utc))
        r["is_test"] = bool(r["is_test"])
    return {"items": rs[:lim], "next_cursor": nxt}


@router.get("/system", summary="System status: database, integrations configured, queues, data volumes")
def system(admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
        dbok = True
    except Exception:
        dbok = False
    counts = {t: db.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar() or 0 for t in ("users", "gyms", "gym_members", "memberships", "payments",
                                                              "checkins", "audit_log", "food_logs", "upi_payment_requests")}
    return {"database": {"ok": dbok, "tables": counts}, "environment": settings.env,
            "integrations": {"auth_provider": settings.auth_provider, "firebase": bool(settings.firebase_project_id),
                             "twofactor_otp": bool(settings.twofactor_api_key), "sms_gym_status_template": bool(settings.twofactor_tpl_gym_status),
                             "ai_groq": ai.enabled(), "object_storage": "s3" if storage.use_s3() else "local (ephemeral on Cloud Run!)",
                             "redis": bool(settings.redis_url), "expo_push": True, "cors_origins": settings.cors_origins or "(dumbbel.fit + localhost)"},
            "queues": {"upi_waiting_verification": q1(db, "SELECT COUNT(*) FROM upi_payment_requests WHERE status='claimed'"),
                       "imports_running": q1(db, "SELECT COUNT(*) FROM imports WHERE status IN ('parsing','committing')"),
                       "deletion_requests": q1(db, "SELECT COUNT(*) FROM users WHERE deletion_requested_at IS NOT NULL AND deleted_at IS NULL")},
            "checked_at": utcnow().isoformat()}


@router.get("/ai/summary", summary="AI executive summary of the platform (Groq), cached 30 min")
def ai_summary(rng: Range = Query("30d", alias="range"), refresh: bool = False, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    key = f"exec:ai:{rng}:{testgyms.cache_tag(db)}"
    if not refresh:
        hit = cache.get(key)
        if hit:
            return json.loads(hit)
    ov = overview(rng=rng, admin=admin, db=db)
    att = attention(admin=admin, db=db)
    facts = {k: ov[k] for k in ("gyms", "members", "users", "checkins", "money", "memberships", "upi", "engagement", "funnel")}
    facts["at_risk_gyms"] = [{"name": r["name"], "flags": r["flags"]} for r in att["at_risk"][:5]]
    facts["pending_approvals"] = len(att["pending_approvals"])
    try:
        data = ai.chat_json([
            {"role": "system", "content": "You are the chief-of-staff for DUMBBEL.fit, a gym-management SaaS in India (gyms pay "
             "nothing per transaction; members pay gyms by UPI/cash). From the JSON metrics for the period, write an executive "
             "summary. Money values are in paise: convert to ₹ (lakh/crore where natural). Reply ONLY JSON {\"headline\": string "
             "(max 16 words), \"wins\": [2-3 strings], \"risks\": [2-3 strings], \"actions\": [3 specific next steps for the team]}. "
             "Each item max 25 words, cite numbers, never invent data."},
            {"role": "user", "content": json.dumps(facts, default=str)}], max_tokens=1800, temperature=0.3)
        out = {k: data.get(k) for k in ("headline", "wins", "risks", "actions")}
        out["kind"] = "ai"
    except ai.AiUnavailable:
        out = {"headline": f"{ov['gyms']['by_status'].get('active', 0)} active gyms · {ov['checkins']['total']} check-ins",
               "wins": [], "risks": [f"{len(att['at_risk'])} gyms at risk", f"{len(att['pending_approvals'])} gyms waiting for approval"],
               "actions": ["Review the approvals queue", "Call at-risk gyms"], "kind": "rule"}
    out["range"] = rng
    out["generated_at"] = utcnow().isoformat()
    cache.set(key, json.dumps(out, default=str), ex=1800)
    return out


# ---------- One gym, record by record (read only) ----------
# Every list a gym has, exactly as stored, for the console's gym page. SELECTs only: nothing here changes data.
_LAST_MS = """(SELECT m2.id FROM memberships m2 WHERE m2.member_id = gm.id AND m2.state <> 'cancelled'
               ORDER BY m2.end_date DESC, m2.created_at DESC LIMIT 1)"""
_PAID = "(SELECT SUM(amount_paise) FROM payments pp WHERE pp.membership_id = m.id AND pp.status='recorded')"
_CREDIT = "(SELECT SUM(amount_paise) FROM credit_applications ca WHERE ca.membership_id = m.id AND ca.reversed_at IS NULL)"
RAW = {
    "members": dict(
        sql=f"""SELECT gm.id, gm.member_code code, gm.display_name name, u.phone, gm.status, gm.source, gm.joined_on,
                gm.last_checkin_at, gm.pt_enabled pt, gm.pt_trainer trainer, gm.pt_fee_paise pt_fee_paise,
                (gm.user_id IS NOT NULL AND u.last_login_at IS NOT NULL) on_app, gm.wa_opted_out_at,
                m.plan_name plan, m.start_date, m.end_date, CASE WHEN m.id IS NULL THEN NULL WHEN m.state='cancelled' THEN 'cancelled' WHEN m.suspended_at IS NOT NULL AND m.end_date >= DATE(DATE_ADD(UTC_TIMESTAMP(), INTERVAL 330 MINUTE)) THEN 'suspended'
                WHEN m.state='frozen' THEN 'frozen' WHEN m.start_date > DATE(DATE_ADD(UTC_TIMESTAMP(), INTERVAL 330 MINUTE)) THEN 'upcoming' WHEN m.end_date < DATE(DATE_ADD(UTC_TIMESTAMP(), INTERVAL 330 MINUTE)) THEN 'expired' ELSE 'active' END plan_state, m.price_paise,
                GREATEST(0, COALESCE(m.price_paise,0) - COALESCE({_PAID},0) - COALESCE({_CREDIT},0)) due_paise,
                (SELECT SUM(amount_paise) FROM payments p3 WHERE p3.member_id = gm.id AND p3.status='recorded') paid_all_paise,
                (SELECT COUNT(*) FROM checkins c3 WHERE c3.member_id = gm.id AND c3.result='success') visits,
                gm.created_at
                FROM gym_members gm JOIN users u ON u.id = gm.user_id LEFT JOIN memberships m ON m.id = {_LAST_MS}
                WHERE gm.gym_id = :g {{w}} ORDER BY gm.created_at DESC""",
        q="(gm.display_name LIKE :q OR u.phone LIKE :q OR gm.member_code LIKE :q)",
        cols=["code", "name", "phone", "status", "plan", "start_date", "end_date", "plan_state", "price_paise", "due_paise",
              "paid_all_paise", "visits", "last_checkin_at", "pt", "trainer", "pt_fee_paise", "on_app", "source", "joined_on"]),
    "memberships": dict(
        sql=f"""SELECT m.id, gm.display_name name, u.phone, m.plan_name plan, m.start_date, m.end_date, CASE WHEN m.id IS NULL THEN NULL WHEN m.state='cancelled' THEN 'cancelled' WHEN m.suspended_at IS NOT NULL AND m.end_date >= DATE(DATE_ADD(UTC_TIMESTAMP(), INTERVAL 330 MINUTE)) THEN 'suspended'
                WHEN m.state='frozen' THEN 'frozen' WHEN m.start_date > DATE(DATE_ADD(UTC_TIMESTAMP(), INTERVAL 330 MINUTE)) THEN 'upcoming' WHEN m.end_date < DATE(DATE_ADD(UTC_TIMESTAMP(), INTERVAL 330 MINUTE)) THEN 'expired' ELSE 'active' END state, m.price_paise,
                m.discount_paise, COALESCE({_PAID},0) paid_paise,
                GREATEST(0, m.price_paise - COALESCE({_PAID},0) - COALESCE({_CREDIT},0)) due_paise,
                m.source, m.cancel_reason, m.suspended_at, m.created_at
                FROM memberships m JOIN gym_members gm ON gm.id = m.member_id JOIN users u ON u.id = gm.user_id
                WHERE m.gym_id = :g {{w}} ORDER BY m.created_at DESC""",
        q="(gm.display_name LIKE :q OR u.phone LIKE :q OR m.plan_name LIKE :q)",
        cols=["name", "phone", "plan", "start_date", "end_date", "state", "price_paise", "discount_paise", "paid_paise",
              "due_paise", "source", "cancel_reason", "created_at"]),
    "payments": dict(
        sql="""SELECT p.id, p.receipt_no, p.paid_at, gm.display_name name, u.phone, p.amount_paise, p.method, p.source,
               p.status, p.reference, m.plan_name plan, p.void_reason, ru.name recorded_by, p.note
               FROM payments p JOIN gym_members gm ON gm.id = p.member_id JOIN users u ON u.id = gm.user_id
               LEFT JOIN memberships m ON m.id = p.membership_id LEFT JOIN users ru ON ru.id = p.recorded_by
               WHERE p.gym_id = :g {w} ORDER BY p.paid_at DESC""",
        q="(gm.display_name LIKE :q OR u.phone LIKE :q OR p.receipt_no LIKE :q OR p.reference LIKE :q)",
        cols=["paid_at", "receipt_no", "name", "phone", "amount_paise", "method", "source", "status", "reference", "plan",
              "recorded_by", "void_reason", "note"]),
    "checkins": dict(
        sql="""SELECT c.id, c.at, gm.display_name name, u.phone, c.method, c.result, m.plan_name plan, m.end_date plan_end_date,
               su.name staff
               FROM checkins c LEFT JOIN gym_members gm ON gm.id = c.member_id LEFT JOIN users u ON u.id = gm.user_id
               LEFT JOIN memberships m ON m.id = c.membership_id LEFT JOIN users su ON su.id = c.staff_user_id
               WHERE c.gym_id = :g {w} ORDER BY c.at DESC""",
        q="(gm.display_name LIKE :q OR u.phone LIKE :q OR c.result LIKE :q)",
        cols=["at", "name", "phone", "method", "result", "plan", "plan_end_date", "staff"]),
    "upi": dict(
        sql="""SELECT r.id, r.created_at, gm.display_name name, u.phone, r.amount_paise, r.status, r.created_via, r.purpose,
               r.vpa, r.utr, r.claimed_at, r.decided_at, r.reject_reason, p.receipt_no
               FROM upi_payment_requests r JOIN gym_members gm ON gm.id = r.member_id JOIN users u ON u.id = gm.user_id
               LEFT JOIN payments p ON p.id = r.payment_id
               WHERE r.gym_id = :g {w} ORDER BY r.created_at DESC""",
        q="(gm.display_name LIKE :q OR u.phone LIKE :q OR r.utr LIKE :q OR r.status LIKE :q)",
        cols=["created_at", "name", "phone", "amount_paise", "status", "created_via", "purpose", "vpa", "utr", "claimed_at",
              "decided_at", "receipt_no", "reject_reason"]),
    "whatsapp": dict(
        sql="""SELECT w.id, w.created_at, gm.display_name name, w.phone, w.event, w.category, w.status, w.attempts,
               w.error, w.sent_at, w.delivered_at, w.trigger, w.body
               FROM wa_messages w LEFT JOIN gym_members gm ON gm.id = w.member_id
               WHERE w.gym_id = :g {w} ORDER BY w.created_at DESC""",
        q="(gm.display_name LIKE :q OR w.phone LIKE :q OR w.event LIKE :q OR w.status LIKE :q)",
        cols=["created_at", "name", "phone", "event", "status", "attempts", "sent_at", "delivered_at", "error", "trigger", "body"]),
    "plans": dict(
        sql="""SELECT pl.id, pl.name, pl.duration_days, pl.price_paise, pl.offer_price_paise, pl.joining_fee_paise, pl.active,
               (SELECT COUNT(*) FROM memberships m WHERE m.plan_id = pl.id AND m.state <> 'cancelled') sold, pl.created_at
               FROM plans pl WHERE pl.gym_id = :g {w} ORDER BY pl.sort_order, pl.name""",
        q="(pl.name LIKE :q)",
        cols=["name", "duration_days", "price_paise", "offer_price_paise", "joining_fee_paise", "active", "sold"]),
    "staff": dict(
        sql="""SELECT s.id, u.name, u.phone, s.role, s.staff_role, s.status, s.can_record_payments, s.joined_at, u.last_login_at
               FROM gym_staff s JOIN users u ON u.id = s.user_id WHERE s.gym_id = :g {w} ORDER BY s.role, u.name""",
        q="(u.name LIKE :q OR u.phone LIKE :q)",
        cols=["name", "phone", "role", "staff_role", "status", "can_record_payments", "joined_at", "last_login_at"]),
    "activity": dict(
        sql="""SELECT a.id, a.at, au.name actor, a.action, a.entity_type, a.summary
               FROM audit_log a LEFT JOIN users au ON au.id = a.actor_user_id WHERE a.gym_id = :g {w} ORDER BY a.id DESC""",
        q="(a.summary LIKE :q OR a.action LIKE :q OR au.name LIKE :q)",
        cols=["at", "actor", "action", "entity_type", "summary"]),
}
RawKind = Literal["members", "memberships", "payments", "checkins", "upi", "whatsapp", "plans", "staff", "activity"]


def _plain(v):
    if isinstance(v, datetime):
        return iso(v.replace(tzinfo=timezone.utc))
    if isinstance(v, date):
        return v.isoformat()
    if hasattr(v, "is_integer"):  # Decimal / float sums
        return int(v) if float(v).is_integer() else float(v)
    return v


def _raw(db: Session, gymId: str, kind: str, q: str | None, limit: int | None, offset: int):
    if not db.execute(text("SELECT 1 FROM gyms WHERE id=:g"), {"g": gymId}).scalar():
        raise ApiError(404, "NOT_FOUND", "That gym wasn’t found.")
    spec = RAW[kind]
    p = {"g": gymId}
    w = ""
    if q and q.strip():
        w, p["q"] = f"AND {spec['q']}", f"%{q.strip()}%"
    sql = spec["sql"].format(w=w)
    total = db.execute(text(f"SELECT COUNT(*) FROM ({sql}) t"), p).scalar() or 0
    if limit:
        sql += f" LIMIT {int(limit)} OFFSET {int(offset)}"
    out = [{k: _plain(v) for k, v in r._mapping.items()} for r in db.execute(text(sql), p)]
    return out, total, spec["cols"]


@router.get("/gyms/{gymId}/raw/{kind}", summary="One gym's records as stored: members, memberships, payments, check-ins, UPI, WhatsApp, plans, staff, activity")
def gym_raw(gymId: str, kind: RawKind, q: str | None = None, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
            admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    items, total, cols = _raw(db, gymId, kind, q, limit, offset)
    return {"kind": kind, "items": items, "total": total, "columns": cols, "offset": offset,
            "next_offset": offset + len(items) if offset + len(items) < total else None}


@router.get("/gyms/{gymId}/raw-csv/{kind}", summary="Download one of a gym's record lists as CSV", responses={200: {"content": {"text/csv": {}}}})
def gym_raw_csv(gymId: str, kind: RawKind, q: str | None = None, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    items, _, cols = _raw(db, gymId, kind, q, None, 0)
    buf = io.StringIO()
    wr = csv.writer(buf)
    wr.writerow([c.replace("_paise", " (₹)").replace("_", " ") for c in cols])
    for r in items:
        wr.writerow([(f"{r[c] / 100:.2f}" if c.endswith("_paise") and r.get(c) is not None else ("" if r.get(c) is None else r[c])) for c in cols])
    return Response("﻿" + buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="gym-{kind}-{date.today().isoformat()}.csv"'})


# ---------- UPI payments made through DUMBBEL.fit (our QR / payment requests), every gym ----------
UpiStatus = Literal["all", "verified", "claimed", "pending", "rejected", "expired", "cancelled"]


@router.get("/upi-payments", summary="Every UPI payment request across gyms: who paid through our QR, how much, verified or not")
def upi_payments(rng: Literal["7d", "30d", "90d", "365d", "all"] = Query("30d", alias="range"), status: UpiStatus = "all",
                 q: str | None = None, gym_id: str | None = None, include_test: bool = False,
                 limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                 admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    where, p = ["1=1"], {}
    if rng != "all":
        where.append("r.created_at >= :s")
        p["s"] = _window(rng)["start_utc"]
    if not include_test:
        where.append("COALESCE(g.is_test,0)=0")
    if gym_id:
        where.append("r.gym_id = :gid")
        p["gid"] = gym_id
    if q and q.strip():
        where.append("(gm.display_name LIKE :q OR u.phone LIKE :q OR g.name LIKE :q OR r.utr LIKE :q)")
        p["q"] = f"%{q.strip()}%"
    # a pending request past its expiry is expired, whatever the row still says
    st_sql = "CASE WHEN r.status='pending' AND r.expires_at < UTC_TIMESTAMP() THEN 'expired' ELSE r.status END"
    base = f"""FROM upi_payment_requests r JOIN gyms g ON g.id=r.gym_id JOIN gym_members gm ON gm.id=r.member_id
               JOIN users u ON u.id=gm.user_id LEFT JOIN payments pay ON pay.id=r.payment_id
               LEFT JOIN users du ON du.id=r.decided_by WHERE {' AND '.join(where)}"""
    totals = {k: {"count": 0, "paise": 0} for k in ("verified", "claimed", "pending", "rejected", "expired", "cancelled")}
    for st, n, v in db.execute(text(f"SELECT {st_sql} st, COUNT(*), SUM(r.amount_paise) {base} GROUP BY st"), p):
        totals[st] = {"count": n, "paise": int(v or 0)}
    by_gym = [{"gym_id": r["gym_id"], "name": r["name"], "requests": r["n"], "verified": int(r["verified"] or 0),
               "verified_paise": int(r["verified_paise"] or 0), "waiting": int(r["waiting"] or 0)}
              for r in rows(db, f"""SELECT r.gym_id, g.name, COUNT(*) n, SUM({st_sql}='verified') verified,
                                    SUM(CASE WHEN {st_sql}='verified' THEN r.amount_paise END) verified_paise,
                                    SUM({st_sql}='claimed') waiting {base} GROUP BY r.gym_id, g.name
                                    ORDER BY verified_paise DESC, n DESC""", all_gyms=True, **p)]
    filt = "" if status == "all" else f" AND {st_sql} = :st"
    if status != "all":
        p["st"] = status
    total = db.execute(text(f"SELECT COUNT(*) {base}{filt}"), p).scalar() or 0
    items = []
    for r in rows(db, f"""SELECT r.id, r.created_at, g.id gym_id, g.name gym_name, gm.id member_id, gm.display_name member_name, u.phone,
                          r.amount_paise, {st_sql} status, r.created_via, r.purpose, r.vpa, r.account_type, r.utr, r.claimed_at,
                          r.decided_at, du.name decided_by, r.reject_reason, pay.receipt_no, pay.paid_at
                          {base}{filt} ORDER BY r.created_at DESC LIMIT {int(limit)} OFFSET {int(offset)}""", all_gyms=True, **p):
        for k in ("created_at", "claimed_at", "decided_at", "paid_at"):
            r[k] = iso(r[k].replace(tzinfo=timezone.utc)) if r[k] else None
        mins = None
        if r["claimed_at"] and r["decided_at"]:
            mins = int((datetime.fromisoformat(r["decided_at"]) - datetime.fromisoformat(r["claimed_at"])).total_seconds() // 60)
        r["verify_minutes"] = mins
        items.append(r)
    return {"range": rng, "totals": totals, "requests": sum(t["count"] for t in totals.values()), "by_gym": by_gym,
            "items": items, "total": total, "next_offset": offset + len(items) if offset + len(items) < total else None}
