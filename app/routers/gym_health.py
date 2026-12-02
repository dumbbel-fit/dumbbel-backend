"""DUMBBEL.fit executive console — gym health (early warning) and the value DUMBBEL delivered to gyms.

  GET /internal/gym-health             every live gym: risk, signals in plain words, 4-week forecast
  GET /internal/gym-health/accuracy    the same model run 4/8/12 weeks back, against what actually happened
  GET /internal/gym-health/{gymId}     one gym (test gyms too, for their own page)
  GET /internal/value                  what DUMBBEL did for gyms in the period, in money and members

The method is in app/services/early_warning.py. Money is in paise; days are IST."""
from collections import defaultdict
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import platform_admin
from app.errors import ApiError
from app.models import Gym, User
from app.responses import DocRoute, ERRORS
from app.routers.insights import RANGES, cached, pct, rows, today_ist, utc_start
from app.services import early_warning as ew

router = APIRouter(prefix="/internal", tags=["Executive console"], route_class=DocRoute, responses=ERRORS)
Range = Literal["7d", "30d", "90d", "365d"]
# The early warning is built on whole weeks, so a few minutes' delay changes nothing (Refresh rebuilds it at once);
# the accuracy check only looks at the past.
HEALTH_TTL = 600
ACCURACY_TTL = 6 * 3600
SELF_CHECKIN_MIN = 0.5  # desk time a self check-in saves, minutes (an estimate, said so in the response)


@router.get("/gym-health", summary="Early warning for every live gym: risk level, what is getting worse, 4-week forecast")
def gym_health(refresh: bool = False, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    out = dict(all_assessments(db, refresh))
    out["gyms"] = [g for g in out["gyms"] if not g["is_test"]]
    return out


def all_assessments(db: Session, refresh: bool = False) -> dict:
    """Every approved gym's assessment (test gyms included, each says is_test). One cached copy serves this page and
    the console's gym table."""
    return cached("gh:allx", refresh, lambda: ew.assess_all(db), ttl=HEALTH_TTL)


@router.get("/gym-health/accuracy", summary="How well the early warning did: scored 4, 8 and 12 weeks ago, compared with what happened")
def gym_health_accuracy(refresh: bool = False, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    return cached("gh:acc", refresh, lambda: ew.backtest(db), ttl=ACCURACY_TTL)


@router.get("/gym-health/{gymId}", summary="Early warning for one gym (test gyms included)")
def gym_health_one(gymId: str, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    g = db.get(Gym, gymId)
    if not g:
        raise ApiError(404, "NOT_FOUND", "That gym wasn’t found.")
    if g.status != "active":
        return {"gym_id": gymId, "status": g.status, "assessment": None}
    res = ew.assess_all(db, gym_ids=[gymId])
    return {"gym_id": gymId, "status": g.status, "assessment": res["gyms"][0] if res["gyms"] else None, "model": res["model"]}


# =====================================================================================================
# What DUMBBEL did for gyms
# =====================================================================================================
def build_value(db: Session, rng: str) -> dict:
    td = today_ist()
    sd = td - timedelta(days=RANGES[rng] - 1)
    P = {"s": utc_start(sd), "sd": sd}
    names = {r["id"]: r for r in rows(db, "SELECT id, name, city FROM gyms WHERE status = 'active'")}
    per: dict[str, dict] = defaultdict(lambda: {"recorded_paise": 0, "payments": 0, "reminder_renewals": 0, "reminder_paise": 0,
                                                "door_renewals": 0, "door_paise": 0, "dues_later_paise": 0, "dues_later_payments": 0,
                                                "explore_joins": 0, "explore_paise": 0, "upi_paise": 0, "upi_payments": 0,
                                                "self_checkins": 0, "reminders_sent": 0})
    for r in rows(db, """SELECT gym_id, COUNT(*) n, COALESCE(SUM(amount_paise),0) v FROM payments WHERE status='recorded'
                         AND source<>'import' AND paid_at >= :s GROUP BY gym_id""", **P):
        per[r["gym_id"]]["recorded_paise"], per[r["gym_id"]]["payments"] = int(r["v"]), int(r["n"])

    # memberships sold within 14 days of a WhatsApp reminder, and within 7 days of the door refusing an expired plan.
    # One membership is counted once: a reminder gets the credit first, then the door.
    value = ew.VALUE
    credited: set[str] = set()
    for r in rows(db, f"""SELECT DISTINCT m.id, m.gym_id, {value} v FROM wa_messages w
                          JOIN memberships m ON m.member_id = w.member_id AND m.gym_id = w.gym_id AND m.state <> 'cancelled'
                               AND m.created_at > w.created_at AND m.created_at <= DATE_ADD(w.created_at, INTERVAL 14 DAY)
                          LEFT JOIN plans pl ON pl.id = m.plan_id
                          WHERE w.created_at >= :s AND w.event IN ('expiry_reminder','expired','away_nudge')
                                AND w.status IN ('sent','delivered','read')""", **P):
        credited.add(r["id"])
        per[r["gym_id"]]["reminder_renewals"] += 1
        per[r["gym_id"]]["reminder_paise"] += int(r["v"] or 0)
    for r in rows(db, f"""SELECT DISTINCT m.id, m.gym_id, {value} v FROM checkins c
                          JOIN memberships m ON m.member_id = c.member_id AND m.gym_id = c.gym_id AND m.state <> 'cancelled'
                               AND m.source = 'manual' AND m.created_at > c.at AND m.created_at <= DATE_ADD(c.at, INTERVAL 7 DAY)
                          LEFT JOIN plans pl ON pl.id = m.plan_id
                          WHERE c.result IN {ew.PLAN_DENIED} AND c.local_date >= :sd""", **P):
        if r["id"] in credited:
            continue
        credited.add(r["id"])
        per[r["gym_id"]]["door_renewals"] += 1
        per[r["gym_id"]]["door_paise"] += int(r["v"] or 0)
    # dues collected later: a payment made 3+ days after the plan was sold or started, on a plan not credited above
    for r in rows(db, """SELECT p.gym_id, p.membership_id, p.amount_paise v FROM payments p JOIN memberships m ON m.id = p.membership_id
                         WHERE p.status='recorded' AND p.source<>'import' AND p.paid_at >= :s
                         AND DATE(DATE_ADD(p.paid_at, INTERVAL 330 MINUTE)) > DATE_ADD(GREATEST(m.start_date,
                             DATE(DATE_ADD(m.created_at, INTERVAL 330 MINUTE))), INTERVAL 2 DAY)""", **P):
        if r["membership_id"] in credited:
            continue
        per[r["gym_id"]]["dues_later_paise"] += int(r["v"] or 0)
        per[r["gym_id"]]["dues_later_payments"] += 1
    for r in rows(db, """SELECT x.gym_id, COUNT(DISTINCT x.member_id) joined, COALESCE(SUM(x.v),0) v FROM (
                           SELECT DISTINCT p.id, p.gym_id, p.member_id, p.amount_paise v FROM gym_visits gv
                           JOIN payments p ON p.member_id = gv.member_id AND p.gym_id = gv.gym_id AND p.status='recorded'
                                AND p.paid_at >= gv.created_at
                           WHERE gv.created_at >= :s AND gv.member_id IS NOT NULL) x GROUP BY x.gym_id""", **P):
        per[r["gym_id"]]["explore_joins"], per[r["gym_id"]]["explore_paise"] = int(r["joined"]), int(r["v"])
    for r in rows(db, """SELECT gym_id, COUNT(*) n, COALESCE(SUM(amount_paise),0) v FROM upi_payment_requests
                         WHERE status='verified' AND decided_at >= :s GROUP BY gym_id""", **P):
        per[r["gym_id"]]["upi_paise"], per[r["gym_id"]]["upi_payments"] = int(r["v"]), int(r["n"])
    for r in rows(db, "SELECT gym_id, COUNT(*) n FROM checkins WHERE result='success' AND method='self' AND local_date >= :sd GROUP BY gym_id", **P):
        per[r["gym_id"]]["self_checkins"] = int(r["n"])
    for r in rows(db, """SELECT gym_id, COUNT(*) n FROM wa_messages WHERE created_at >= :s
                         AND status IN ('sent','delivered','read') GROUP BY gym_id""", **P):
        per[r["gym_id"]]["reminders_sent"] = int(r["n"])

    gyms = []
    for gid, v in per.items():
        if gid not in names:
            continue
        v["helped_paise"] = v["reminder_paise"] + v["door_paise"] + v["dues_later_paise"] + v["explore_paise"]
        gyms.append({"gym_id": gid, "name": names[gid]["name"], "city": names[gid]["city"], **v})
    gyms.sort(key=lambda g: -(g["helped_paise"] * 10 + g["recorded_paise"]))
    keys = ("recorded_paise", "payments", "reminder_renewals", "reminder_paise", "door_renewals", "door_paise", "dues_later_paise",
            "dues_later_payments", "explore_joins", "explore_paise", "upi_paise", "upi_payments", "self_checkins", "reminders_sent",
            "helped_paise")
    totals = {**{k: sum(g[k] for g in gyms) for k in keys},
              "desk_hours_saved": round(sum(g["self_checkins"] for g in gyms) * SELF_CHECKIN_MIN / 60, 1),
              "gyms_helped": sum(1 for g in gyms if g["helped_paise"] > 0), "gyms": len(names)}
    totals["helped_pct_of_recorded"] = pct(totals["helped_paise"], totals["recorded_paise"], 0)
    return {"range": rng, "from": sd.isoformat(), "to": td.isoformat(), "totals": totals, "gyms": gyms,
            "method": {"reminder": "A membership sold within 14 days after a WhatsApp expiry reminder, ‘plan ended’ message or away nudge was sent to that member.",
                       "door": "A membership sold within 7 days after the member’s check-in was refused because their plan had run out.",
                       "dues_later": "Payments made 3+ days after a plan was sold or started: dues and part payments the gym followed up.",
                       "explore": "Payments from people who booked a visit on Explore and then joined.",
                       "upi": "Payments members made through the gym’s DUMBBEL UPI QR, verified.",
                       "desk_time": f"Self check-ins × {SELF_CHECKIN_MIN} min of desk time each (an estimate).",
                       "no_double_count": "Each membership is credited once: reminder first, then the door; dues payments on those plans aren’t added again."}}


@router.get("/value", summary="What DUMBBEL did for gyms in the period: renewals after reminders, saves at the door, dues followed up, Explore joins")
def value(rng: Range = Query("30d", alias="range"), refresh: bool = False, admin: User = Depends(platform_admin),
          db: Session = Depends(get_db)):
    return cached(f"gh:value:{rng}", refresh, lambda: build_value(db, rng))
