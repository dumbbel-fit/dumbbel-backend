"""Gym early warning: spots a gym getting worse before it shows up as lost money, and says what is likely next.

How it decides (everything comes from the gym's own records, nothing is typed in by hand):

* **Against its own normal.** Each number is compared with the same gym's usual level (the median of its earlier
  weeks), not with a fixed rule, so a small gym and a big gym are judged fairly.
* **Real change, not noise.** Check-ins, payments and joins are counts, and counts wobble by about √n from week to
  week. A fall is only flagged when it is well outside that wobble (z ≤ −2 for visits), so a quiet week at a small
  gym doesn't raise an alarm.
* **Only what was tracked.** A week is only used once the gym was recording that thing for the whole week (first
  check-in, first payment). A gym that started scanning QR last week has no visit trend yet, rather than a fake fall.
* **Renewal chance per member.** Every gym's renewal rate is pulled toward the platform rate when it has only a few
  ended plans (a Beta prior worth PRIOR_PLANS plans), then adjusted for how often that member came in during the last
  14 days. The size of that adjustment is learned from the platform's own history (engaged vs quiet members).
* **4-week forecast.** Active members in 4 weeks = active now − plans ending + expected renewals + expected joins.
* **Checks itself.** `backtest` scores every gym as it stood 4, 8 and 12 weeks ago using only data up to then, and
  compares with what actually happened next. Imported history is left out of money and joins (it is history, not
  activity). All dates are the gym's local day (IST)."""
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from math import sqrt

from sqlalchemy import text
from sqlalchemy.orm import Session

IST = timezone(timedelta(hours=5, minutes=30))
WEEKS = 12            # weeks of history loaded per gym
HORIZON = 28          # forecast window, days
FEW_GYMS = 20         # up to this many gyms, queries name them; more, and every gym is read and filtered here
PRIOR_PLANS = 10      # how many "platform-average" plans a gym's own renewal rate is blended with
PLAN_DENIED = "('expired','cancelled','frozen','suspended','not_started')"
# what a membership is worth if it renews: what the member paid, else today's plan price (imported rows carry ₹0)
VALUE = ("CASE WHEN m.price_paise > 0 THEN m.price_paise ELSE COALESCE(LEAST(pl.price_paise, "
         "COALESCE(pl.offer_price_paise, pl.price_paise)), 0) END")
# a later plan for the same member that already existed on the day we are judging (so a backtest can't see the future)
NEXT = ("EXISTS (SELECT 1 FROM memberships n WHERE n.member_id = m.member_id AND n.id <> m.id AND n.state <> 'cancelled' "
        "AND n.start_date > m.start_date AND n.created_at < :end_utc)")
SEV_WEIGHT = {3: 0.45, 2: 0.25, 1: 0.10}
LEVELS = (("critical", 55), ("at_risk", 35), ("watch", 10), ("healthy", 0))
DEFAULT_LIFT = {"engaged": 1.25, "quiet": 0.55}  # used until the platform has enough history to learn its own


def today_ist() -> date:
    return datetime.now(IST).date()


def utc_start(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)


def _rows(db: Session, sql: str, **p) -> list[dict]:
    return [dict(r._mapping) for r in db.execute(text(sql), p)]


def _d(v) -> date | None:
    if v is None:
        return None
    return v.date() if isinstance(v, datetime) else v


def _inr(paise) -> str:
    v = round(int(paise or 0) / 100)
    return f"₹{v / 100000:.1f}L" if v >= 100000 else f"₹{v / 1000:.1f}k" if v >= 10000 else f"₹{v:,}"


def _plural(n, one, many=None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


# =====================================================================================================
# Data (SQL). Everything is "as of" `td`: nothing created after that day is counted.
# =====================================================================================================
def load(db: Session, td: date, gym_ids: list[str] | None = None, outcome_only: bool = False) -> dict[str, dict]:
    """Per gym: 12 weeks of check-ins / payments / joins, active base now and 4 weeks ago, plans ending in the next
    4 weeks with each member's recent visits, renewal history, and the last time staff used the app.
    `outcome_only`: just the active base today and money per week (the rest stays at its empty default)."""
    end_utc = utc_start(td + timedelta(days=1))
    start = td - timedelta(days=7 * WEEKS - 1)
    P = {"td": td, "start": start, "start_utc": utc_start(start), "end_utc": end_utc}
    where_ids = ""
    if gym_ids is not None:
        if not gym_ids:
            return {}
        P.update({f"g{i}": g for i, g in enumerate(gym_ids)})
        where_ids = " AND g.id IN (" + ",".join(f":g{i}" for i in range(len(gym_ids))) + ")"
    gyms = _rows(db, f"""SELECT g.id, g.name, g.area, g.city, g.is_test, g.created_at, g.approved_at, u.name owner_name, u.phone owner_phone
                         FROM gyms g LEFT JOIN users u ON u.id = g.owner_user_id
                         WHERE g.status = 'active' AND COALESCE(g.approved_at, g.created_at) < :end_utc{where_ids}""", **P)
    out: dict[str, dict] = {}
    for g in gyms:
        # live from the later of sign-up and approval (an approval date before sign-up can only be bad data)
        live = max(x for x in (_d(g["created_at"]), _d(g["approved_at"])) if x) if (g["created_at"] or g["approved_at"]) else None
        out[g["id"]] = {"gym": g, "live_since": live,
                        "ci": [0] * WEEKS, "uv": [0] * WEEKS, "pay_n": [0] * WEEKS, "pay_v": [0] * WEEKS, "joins": [0] * WEEKS,
                        "first_ci": None, "first_pay": None, "active_now": 0, "active_28": 0, "seen_now": 0, "seen_28": 0,
                        "expiring": [], "ren_recent": (0, 0), "ren_prev": (0, 0), "last_staff": None, "denied_4w": 0}
    if not out:
        return out
    ids = list(out)
    if len(ids) <= FEW_GYMS:
        IDS = " AND gym_id IN (" + ",".join(f":x{i}" for i in range(len(ids))) + ")"
        P.update({f"x{i}": g for i, g in enumerate(ids)})
    else:
        # Many gyms: no id list in the SQL — with a long IN list MySQL reads each gym's rows through the per-gym index
        # (30 s+ at 3 lakh members) instead of one range of the date index (~1 s). Other gyms' rows are dropped below.
        IDS = ""
    M_IDS = IDS.replace("gym_id", "m.gym_id")

    def Q(sql: str, **p) -> list[dict]:  # rows for the gyms being assessed only
        return [r for r in _rows(db, sql, **p) if r["gym_id"] in out]

    pay_day = "DATE(DATE_ADD(paid_at, INTERVAL 330 MINUTE))"
    for r in Q(f"""SELECT gym_id, FLOOR(DATEDIFF(:td, {pay_day}) / 7) wk, COUNT(*) n, SUM(amount_paise) v
                           FROM payments WHERE status = 'recorded' AND source <> 'import' AND paid_at >= :start_utc AND paid_at < :end_utc{IDS}
                           GROUP BY gym_id, wk""", **P):
        k = int(r["wk"])
        if 0 <= k < WEEKS:
            out[r["gym_id"]]["pay_n"][k], out[r["gym_id"]]["pay_v"][k] = int(r["n"]), int(r["v"] or 0)

    # active base and how many of them came in during the 14 days before, today and 4 weeks ago
    for key, d in (("now", td), ("28", td - timedelta(days=28))):
        if outcome_only and key != "now":
            continue
        for r in Q(f"""SELECT m.gym_id, COUNT(DISTINCT m.member_id) live, COUNT(DISTINCT c.member_id) seen
                               FROM memberships m
                               LEFT JOIN (SELECT DISTINCT member_id FROM checkins WHERE result = 'success'
                                          AND local_date BETWEEN :a AND :d{IDS}) c ON c.member_id = m.member_id
                               WHERE m.state <> 'cancelled' AND m.start_date <= :d AND m.end_date >= :d
                               AND m.created_at < :cut{M_IDS} GROUP BY m.gym_id""",
                       **P, d=d, a=d - timedelta(days=13), cut=utc_start(d + timedelta(days=1))):
            out[r["gym_id"]][f"active_{key}"], out[r["gym_id"]][f"seen_{key}"] = int(r["live"]), int(r["seen"] or 0)
    if outcome_only:  # the backtest only needs what happened afterwards: active members and money per week
        return out

    for r in Q(f"""SELECT gym_id, FLOOR(DATEDIFF(:td, local_date) / 7) wk, COUNT(*) n, COUNT(DISTINCT member_id) u
                           FROM checkins WHERE result = 'success' AND local_date BETWEEN :start AND :td{IDS}
                           GROUP BY gym_id, wk""", **P):
        k = int(r["wk"])
        out[r["gym_id"]]["ci"][k], out[r["gym_id"]]["uv"][k] = int(r["n"]), int(r["u"])
    for r in Q(f"""SELECT g.id gym_id, (SELECT c.local_date FROM checkins c WHERE c.gym_id = g.id AND c.result = 'success'
                                                AND c.local_date <= :td ORDER BY c.local_date LIMIT 1) d
                           FROM gyms g WHERE 1=1{IDS.replace('gym_id', 'g.id')}""", **P):
        if r["d"] is not None:
            out[r["gym_id"]]["first_ci"] = _d(r["d"])
    for r in Q(f"""SELECT g.id gym_id, (SELECT p.paid_at FROM payments p WHERE p.gym_id = g.id AND p.status = 'recorded'
                                                AND p.source <> 'import' AND p.paid_at < :end_utc ORDER BY p.paid_at LIMIT 1) d
                           FROM gyms g WHERE 1=1{IDS.replace('gym_id', 'g.id')}""", **P):
        if r["d"] is not None:
            out[r["gym_id"]]["first_pay"] = (r["d"].replace(tzinfo=timezone.utc).astimezone(IST)).date()
    for r in Q(f"""SELECT gym_id, FLOOR(DATEDIFF(:td, DATE(DATE_ADD(created_at, INTERVAL 330 MINUTE))) / 7) wk, COUNT(*) n
                           FROM gym_members WHERE source <> 'import' AND created_at >= :start_utc AND created_at < :end_utc{IDS}
                           GROUP BY gym_id, wk""", **P):
        k = int(r["wk"])
        if 0 <= k < WEEKS:
            out[r["gym_id"]]["joins"][k] = int(r["n"])


    # plans ending in the next 4 weeks that have no next plan yet, with the member's visits in the last 14 days
    for r in Q(f"""SELECT m.gym_id, m.id, {VALUE} v, m.end_date, COALESCE(vc.n, 0) visits
                           FROM memberships m LEFT JOIN plans pl ON pl.id = m.plan_id
                           LEFT JOIN (SELECT member_id, COUNT(*) n FROM checkins WHERE result = 'success'
                                      AND local_date BETWEEN :a14 AND :td AND member_id IS NOT NULL GROUP BY member_id) vc
                                ON vc.member_id = m.member_id
                           WHERE m.state <> 'cancelled' AND m.end_date BETWEEN :td AND :h AND m.created_at < :end_utc
                           AND NOT {NEXT}{M_IDS}""", **P, a14=td - timedelta(days=13), h=td + timedelta(days=HORIZON - 1)):
        out[r["gym_id"]]["expiring"].append({"value": int(r["v"] or 0), "visits": int(r["visits"] or 0)})

    # renewals: plans that ended 15–60 days ago (recent) and 61–150 days ago (before), renewed or not
    for key, a, b in (("ren_recent", 60, 15), ("ren_prev", 150, 61)):
        for r in Q(f"""SELECT m.gym_id, COUNT(*) ended, SUM(CASE WHEN {NEXT} THEN 1 ELSE 0 END) renewed
                               FROM memberships m WHERE m.state <> 'cancelled' AND m.end_date BETWEEN :a AND :b
                               AND m.created_at < :end_utc{M_IDS} GROUP BY m.gym_id""",
                       **P, a=td - timedelta(days=a), b=td - timedelta(days=b)):
            out[r["gym_id"]][key] = (int(r["ended"]), int(r["renewed"] or 0))

    # the last time anyone on the gym's staff did something in DUMBBEL: an audited action (our own team's console
    # actions don't count), scanning a member in, or recording a payment
    for r in Q(f"""SELECT x.gym_id, MAX(x.at) last_at FROM (
                             SELECT a.gym_id, MAX(a.at) at FROM audit_log a
                             JOIN gym_staff s ON s.gym_id = a.gym_id AND s.user_id = a.actor_user_id
                             WHERE a.at < :end_utc AND a.action NOT LIKE 'console.%'{IDS.replace('gym_id', 'a.gym_id')} GROUP BY a.gym_id
                             UNION ALL
                             SELECT gym_id, MAX(at) FROM checkins WHERE staff_user_id IS NOT NULL AND at < :end_utc{IDS} GROUP BY gym_id
                             UNION ALL
                             SELECT gym_id, MAX(created_at) FROM payments WHERE recorded_by IS NOT NULL AND source <> 'import'
                             AND created_at < :end_utc{IDS} GROUP BY gym_id) x GROUP BY x.gym_id""", **P):
        out[r["gym_id"]]["last_staff"] = (r["last_at"].replace(tzinfo=timezone.utc).astimezone(IST)).date() if r["last_at"] else None
    for r in Q(f"""SELECT gym_id, COUNT(DISTINCT member_id) n FROM checkins WHERE result IN {PLAN_DENIED}
                           AND local_date BETWEEN :a AND :td{IDS} GROUP BY gym_id""", **P, a=td - timedelta(days=27)):
        out[r["gym_id"]]["denied_4w"] = int(r["n"])
    return out


def learn_renewal_model(db: Session, td: date) -> dict:
    """Platform-wide: how much more (or less) likely a member is to renew when they came in at least twice in the
    last 14 days of their plan. Only plans at gyms that were already recording check-ins then are used; test gyms
    are left out. Falls back to DEFAULT_LIFT until there are 20+ plans in each group."""
    data = _rows(db, f"""SELECT x.engaged, COUNT(*) n, SUM(x.renewed) r FROM (
                           SELECT (SELECT COUNT(*) FROM checkins c WHERE c.member_id = m.member_id AND c.result = 'success'
                                   AND c.local_date BETWEEN DATE_SUB(m.end_date, INTERVAL 13 DAY) AND m.end_date) >= 2 engaged,
                                  CASE WHEN {NEXT} THEN 1 ELSE 0 END renewed
                           FROM memberships m JOIN gyms g ON g.id = m.gym_id AND g.is_test = 0
                           JOIN (SELECT g2.id gym_id, (SELECT c2.local_date FROM checkins c2 WHERE c2.gym_id = g2.id
                                   AND c2.result = 'success' ORDER BY c2.local_date LIMIT 1) f FROM gyms g2) fc
                                ON fc.gym_id = m.gym_id AND fc.f <= DATE_SUB(m.end_date, INTERVAL 13 DAY)
                           WHERE m.state <> 'cancelled' AND m.end_date BETWEEN :a AND :b AND m.created_at < :end_utc) x
                         GROUP BY x.engaged""",
                 a=td - timedelta(days=180), b=td - timedelta(days=15), end_utc=utc_start(td + timedelta(days=1)))
    g = {("engaged" if int(r["engaged"] or 0) else "quiet"): (int(r["n"]), int(r["r"] or 0)) for r in data}
    n_all = sum(v[0] for v in g.values())
    r_all = sum(v[1] for v in g.values())
    allrate = r_all / n_all if n_all else None
    plat = _rows(db, f"""SELECT COUNT(*) ended, SUM(CASE WHEN {NEXT} THEN 1 ELSE 0 END) renewed FROM memberships m
                         JOIN gyms g ON g.id = m.gym_id AND g.is_test = 0
                         WHERE m.state <> 'cancelled' AND m.end_date BETWEEN :a AND :b AND m.created_at < :end_utc""",
                 a=td - timedelta(days=180), b=td - timedelta(days=15), end_utc=utc_start(td + timedelta(days=1)))[0]
    p_ended, p_ren = int(plat["ended"] or 0), int(plat["renewed"] or 0)
    platform_rate = p_ren / p_ended if p_ended >= 20 else 0.5
    enough = all(g.get(k, (0, 0))[0] >= 20 for k in ("engaged", "quiet")) and allrate
    if enough:
        lift = {}
        for k in ("engaged", "quiet"):
            n, r = g[k]
            shrunk = (r + PRIOR_PLANS * allrate) / (n + PRIOR_PLANS)  # small groups lean toward the overall rate
            lift[k] = round(max(0.1, min(3.0, shrunk / allrate)), 2)
    else:
        lift = dict(DEFAULT_LIFT)
    return {"platform_rate": round(platform_rate, 3), "platform_plans": p_ended, "lift": lift,
            "basis": "learned" if enough else "assumed",
            "groups": {k: {"plans": v[0], "renewed": v[1], "rate_pct": round(v[1] / v[0] * 100, 1) if v[0] else None}
                       for k, v in g.items()}}


MODEL_TTL = 6 * 3600  # the renewal model learns from plans that ended 15–180 days ago: it moves slowly


def renewal_model(db: Session, td: date) -> dict:
    """learn_renewal_model, kept for a few hours per day (it reads every plan of the last 6 months: ~10 s at 3 lakh
    members). The key includes the set of test gyms, which the model leaves out."""
    import json
    from app.services.cache import cache
    from app.services.testgyms import cache_tag
    key = f"ew:model:{td.isoformat()}:{cache_tag(db)}"
    hit = cache.get(key)
    if hit:
        return json.loads(hit)
    model = learn_renewal_model(db, td)
    cache.set(key, json.dumps(model), ex=MODEL_TTL)
    return model


# =====================================================================================================
# Scoring (pure: numbers in, assessment out — tested without a database)
# =====================================================================================================
def _poisson_z(obs: float, exp: float) -> float:
    return (obs - exp) / sqrt(max(exp, 1.0))


def _complete_weeks(first: date | None, td: date, weeks=range(WEEKS)) -> list[int]:
    """Week indexes (0 = the last 7 days) the gym was recording for from the first day of the week."""
    if not first:
        return []
    return [k for k in weeks if td - timedelta(days=7 * k + 6) >= first]


def shrunk_rate(ended: int, renewed: int, prior: float) -> float:
    return (renewed + PRIOR_PLANS * prior) / (ended + PRIOR_PLANS)


def score_gym(d: dict, model: dict, td: date) -> dict:
    """Signals, risk, forecast and plain-language notes for one gym (see the module docstring for the method)."""
    sig, notes = [], []
    live_days = (td - d["live_since"]).days if d["live_since"] else 0

    def add(key, title, detail, sev, action, impact=0, evidence=None):
        sig.append({"key": key, "title": title, "detail": detail, "severity": sev, "action": action,
                    "impact_paise": int(impact or 0), "evidence": evidence or {}})

    # ---- visits against the gym's usual week
    ci, ci_weeks = d["ci"], _complete_weeks(d["first_ci"], td)
    base_w = [k for k in ci_weeks if 2 <= k <= 9]
    usual = statistics.median(ci[k] for k in base_w) if len(base_w) >= 3 else None
    if usual is None:
        notes.append(f"Visit trend starts once check-ins have been recorded for 5 full weeks"
                     + (f" (recording since {d['first_ci']:%d %b})." if d["first_ci"] else " (no check-ins yet)."))
    elif usual >= 5 and ci[0] == 0 and 0 in ci_weeks:
        add("gone_quiet", "No check-ins this week", f"Nobody checked in during the last 7 days. The gym usually has about {round(usual)} a week.",
            3, "Call the owner today: the gym may have stopped using check-in, or something is wrong at the gym.",
            evidence={"last_7d": 0, "usual_week": usual})
    elif 0 in ci_weeks and 1 in ci_weeks:
        exp, obs = 2 * usual, ci[0] + ci[1]
        drop = 1 - obs / exp if exp else 0
        z = _poisson_z(obs, exp)
        if exp >= 10 and drop >= 0.2 and z <= -2:
            add("visits_down", "Fewer members coming in",
                f"{obs} check-ins in the last 2 weeks, against a usual {round(exp)} ({-round(drop * 100)}%).",
                3 if drop >= 0.45 else 2, "Ask the owner what changed (timings, a trainer leaving, a new gym nearby) and send an away nudge.",
                evidence={"last_14d": obs, "usual_14d": round(exp, 1), "change_pct": -round(drop * 100, 1), "z": round(z, 2)})

    # ---- money: last 4 weeks against the gym's earlier 4-week blocks
    pv, pn, pay_weeks = d["pay_v"], d["pay_n"], set(_complete_weeks(d["first_pay"], td))
    blocks = [(sum(pv[i:i + 4]), sum(pn[i:i + 4])) for i in (0, 4, 8) if all(k in pay_weeks for k in range(i, i + 4))]
    if len(blocks) >= 2 and 0 in pay_weeks:
        (v0, n0), prior = blocks[0], blocks[1:]
        usual_v = statistics.mean(b[0] for b in prior)
        usual_n = statistics.mean(b[1] for b in prior)
        drop = 1 - v0 / usual_v if usual_v else 0
        if usual_v >= 500000 and drop >= 0.3 and _poisson_z(n0, usual_n) <= -1.5:
            add("revenue_down", "Collections falling", f"{_inr(v0)} collected in the last 4 weeks, against a usual {_inr(usual_v)} ({-round(drop * 100)}%).",
                3 if drop >= 0.6 else 2, "Check if renewals are being missed or payments aren’t being recorded in DUMBBEL.",
                impact=usual_v - v0, evidence={"last_28d_paise": v0, "usual_28d_paise": round(usual_v), "payments": n0, "usual_payments": round(usual_n, 1)})
    else:
        notes.append("Money trend starts after 8 full weeks of payments recorded in DUMBBEL.")
    if sum(ci[0:3]) >= 20 and sum(pn[0:3]) == 0 and d["first_pay"] and d["first_pay"] < td - timedelta(days=21):
        add("not_recording", "Payments not being recorded", f"{sum(ci[0:3])} check-ins in 3 weeks but no payment recorded in DUMBBEL.",
            2, "Remind the desk to record every payment, so renewals and dues stay right.")

    # ---- active base: now against 4 weeks ago
    a_now, a_28 = d["active_now"], d["active_28"]
    if a_28 >= 10 and a_now - a_28 <= -3 and (a_now - a_28) / a_28 <= -0.08:
        ch = (a_now - a_28) / a_28
        add("base_shrinking", "Active members going down", f"{a_now} members with a running plan, down from {a_28} four weeks ago ({round(ch * 100)}%).",
            3 if ch <= -0.2 else 2, "More plans are ending than being renewed or sold. Push renewals and win-backs.",
            evidence={"active_now": a_now, "active_4w_ago": a_28})

    # ---- renewals: the gym's own rate, pulled toward the platform rate when it has few ended plans
    prior = model["platform_rate"]
    (e_r, r_r), (e_p, r_p) = d["ren_recent"], d["ren_prev"]
    rate_recent = shrunk_rate(e_r, r_r, prior)
    rate_prev = shrunk_rate(e_p, r_p, prior)
    rate_all = shrunk_rate(e_r + e_p, r_r + r_p, prior)
    if e_r >= 5 and e_p >= 5 and rate_prev - rate_recent >= 0.15:
        add("renewals_falling", "Renewals dropping", f"{r_r} of {e_r} plans that ended in the last 2 months were renewed, against {r_p} of {e_p} before.",
            2, "Turn on WhatsApp expiry reminders and ask the desk to renew members before the plan ends.",
            evidence={"recent_pct": round(rate_recent * 100, 1), "before_pct": round(rate_prev * 100, 1)})
    elif e_r >= 8 and rate_recent < 0.35:
        add("renewals_low", "Few members renew", f"Only {r_r} of {e_r} plans that ended in the last 2 months were renewed.",
            1, "Check renewals are recorded as a new plan, then turn on expiry reminders.",
            evidence={"recent_pct": round(rate_recent * 100, 1)})

    # ---- forecast: who is likely to renew in the next 4 weeks, adjusted for how often they came in
    tracked14 = bool(d["first_ci"]) and d["first_ci"] <= td - timedelta(days=13)
    exp_ren = exp_val = due_val = 0.0
    quiet, quiet_val = 0, 0
    for m in d["expiring"]:
        lift = 1.0
        if tracked14:
            eng = m["visits"] >= 2
            lift = model["lift"]["engaged" if eng else "quiet"]
            if m["visits"] <= 1:
                quiet += 1
                quiet_val += m["value"]
        p = max(0.02, min(0.98, rate_all * lift))
        exp_ren += p
        exp_val += p * m["value"]
        due_val += m["value"]
    n_exp = len(d["expiring"])
    join_weeks = [k for k in range(8) if d["live_since"] and td - timedelta(days=7 * k + 6) >= d["live_since"]]
    exp_joins = (sum(d["joins"][k] for k in join_weeks) / len(join_weeks) * HORIZON / 7) if join_weeks else 0.0
    projected = a_now - n_exp + exp_ren + exp_joins
    forecast = {"horizon_days": HORIZON, "active_now": a_now, "projected_active": round(projected),
                "change_pct": round((projected - a_now) / a_now * 100, 1) if a_now else None,
                "plans_ending": n_exp, "expected_renewals": round(exp_ren, 1), "expected_joins": round(exp_joins, 1),
                "renewal_due_paise": int(due_val), "renewal_expected_paise": int(exp_val), "renewal_at_risk_paise": int(due_val - exp_val),
                "renewal_rate_pct": round(rate_all * 100, 1), "renewal_basis": "gym" if e_r + e_p >= PRIOR_PLANS else "platform-weighted"}
    if a_now >= 10 and forecast["change_pct"] is not None and forecast["change_pct"] <= -10:
        add("forecast_drop", "Likely to shrink in the next 4 weeks",
            f"{_plural(n_exp, 'plan')} end in 4 weeks and about {round(exp_ren)} are likely to renew. Active members are on track to go from {a_now} to about {round(projected)}.",
            3 if forecast["change_pct"] <= -25 else 2, "Call members whose plans end soon, starting with the ones who still come in.",
            impact=due_val - exp_val, evidence={"projected_active": round(projected), "change_pct": forecast["change_pct"]})
    if tracked14 and n_exp >= 3 and quiet >= 3 and quiet / n_exp >= 0.3:
        add("quiet_expiring", "Members about to lapse have stopped coming",
            f"{quiet} of {n_exp} members whose plan ends in 4 weeks came in at most once in the last 2 weeks ({_inr(quiet_val)}). They are the least likely to renew.",
            2 if quiet_val >= 1000000 else 1, "Message these members first: a nudge before the plan ends works better than after.",
            impact=quiet_val, evidence={"quiet": quiet, "ending": n_exp})

    # ---- members drifting away: share of the active base not seen in 14 days, now against 4 weeks ago
    if d["first_ci"] and d["first_ci"] <= td - timedelta(days=41) and d["active_28"] >= 10 and a_now >= 10:
        q_now = 1 - d["seen_now"] / a_now
        q_28 = 1 - d["seen_28"] / d["active_28"]
        if q_now - q_28 >= 0.10:
            add("drifting", "More members staying away",
                f"{round(q_now * 100)}% of active members haven’t come in for 2 weeks, up from {round(q_28 * 100)}% a month ago.",
                2 if q_now - q_28 >= 0.2 else 1, "Send the away nudge on WhatsApp; members who stop coming rarely renew.",
                evidence={"away_pct_now": round(q_now * 100, 1), "away_pct_4w_ago": round(q_28 * 100, 1)})

    # ---- new members drying up
    jw = [k for k in range(WEEKS) if d["live_since"] and td - timedelta(days=7 * k + 6) >= d["live_since"]]
    if all(k in jw for k in range(12)):
        j0, prior_j = sum(d["joins"][0:4]), [sum(d["joins"][4:8]), sum(d["joins"][8:12])]
        usual_j = statistics.mean(prior_j)
        if usual_j >= 3 and j0 <= usual_j * 0.5 and _poisson_z(j0, usual_j) <= -2:
            add("joins_down", "Fewer new members", f"{_plural(j0, 'new member')} in the last 4 weeks, against a usual {round(usual_j)}.",
                1, "Check the Explore listing (photos, prices) and ask members to bring a friend.",
                evidence={"last_28d": j0, "usual_28d": round(usual_j, 1)})

    # ---- the gym itself stopped using DUMBBEL
    if live_days >= 14:
        idle = (td - d["last_staff"]).days if d["last_staff"] else None
        if idle is None or idle >= 7:
            add("desk_idle", "Gym staff not using DUMBBEL",
                "Nobody on the gym’s staff has ever done anything in DUMBBEL." if idle is None else f"Nobody on the gym’s staff has used DUMBBEL for {idle} days.",
                3 if idle is None or idle >= 14 else 2, "Call the owner: they may be going back to a register, or need help.",
                evidence={"days_idle": idle})

    sig.sort(key=lambda s: (-s["severity"], -s["impact_paise"]))
    risk = 1.0
    for s in sig:
        risk *= 1 - SEV_WEIGHT[s["severity"]]
    risk = round((1 - risk) * 100)
    level = next(name for name, cut in LEVELS if risk >= cut)
    weeks_known = max(len(ci_weeks), len(pay_weeks))
    confidence = "low" if weeks_known < 4 or a_now < 10 else "medium" if weeks_known < 8 else "high"
    if confidence == "low":
        notes.append("Not much history yet, so this view is rough." if a_now >= 10 else "Under 10 active members, so changes are hard to judge.")
    first = lambda xs: list(reversed(xs))  # noqa: E731  oldest week first, for charts
    g = d["gym"]
    return {"gym_id": g["id"], "name": g["name"], "area": g["area"], "city": g["city"], "is_test": bool(g["is_test"]),
            "owner_name": g.get("owner_name"), "owner_phone": g.get("owner_phone"),
            "risk": risk, "health": 100 - risk, "level": level, "confidence": confidence,
            "signals": sig, "forecast": forecast, "notes": notes,
            "weekly": {"checkins": first(ci), "visitors": first(d["uv"]), "collected_paise": first(pv), "joins": first(d["joins"])},
            "tracking": {"checkins_since": d["first_ci"].isoformat() if d["first_ci"] else None,
                         "payments_since": d["first_pay"].isoformat() if d["first_pay"] else None,
                         "live_since": d["live_since"].isoformat() if d["live_since"] else None,
                         "staff_last_active": d["last_staff"].isoformat() if d["last_staff"] else None},
            "denied_4w": d["denied_4w"]}


# =====================================================================================================
# Platform view and self-check
# =====================================================================================================
def assess_all(db: Session, td: date | None = None, gym_ids: list[str] | None = None) -> dict:
    td = td or today_ist()
    model = renewal_model(db, td)
    gyms = [score_gym(d, model, td) for d in load(db, td, gym_ids).values()]
    gyms.sort(key=lambda g: (-g["risk"], -g["forecast"]["renewal_at_risk_paise"]))
    live = [g for g in gyms if not g["is_test"]]
    by_level = {name: sum(1 for g in live if g["level"] == name) for name, _ in LEVELS}
    F = lambda k: sum(g["forecast"][k] for g in live)  # noqa: E731
    counts = defaultdict(int)
    for g in live:
        for s in g["signals"]:
            counts[s["title"]] += 1
    return {"as_of": td.isoformat(), "model": model, "gyms": gyms,
            "summary": {"gyms": len(live), "by_level": by_level,
                        "active_now": F("active_now"), "projected_active": round(sum(g["forecast"]["projected_active"] for g in live)),
                        "renewal_due_paise": F("renewal_due_paise"), "renewal_expected_paise": F("renewal_expected_paise"),
                        "renewal_at_risk_paise": F("renewal_at_risk_paise"),
                        "top_signals": [{"title": k, "gyms": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])[:6]]}}


def backtest(db: Session, td: date | None = None, points=(28, 56, 84)) -> dict:
    """Score every live gym as it was `p` days ago (only data up to then) and compare with what happened in the
    4 weeks after: did active members or collections fall, and how close was the active-member forecast?"""
    td = td or today_ist()
    rows, errs = [], []
    for p in points:
        then = td - timedelta(days=p)
        after = then + timedelta(days=HORIZON)
        past = {g["gym_id"]: g for g in assess_all(db, then)["gyms"] if not g["is_test"]}
        if not past:
            continue
        now = load(db, after, list(past), outcome_only=True)  # only active_now and pay_v are read below
        for gid, g in past.items():
            d = now.get(gid)
            if not d:
                continue
            a0, a1 = g["forecast"]["active_now"], d["active_now"]
            v_before, v_after = sum(g["weekly"]["collected_paise"][-4:]), sum(d["pay_v"][0:4])
            fell_members = a0 >= 10 and (a1 - a0) / a0 <= -0.05
            fell_money = v_before >= 500000 and v_after <= v_before * 0.75
            rows.append({"gym_id": gid, "name": g["name"], "as_of": then.isoformat(), "level": g["level"], "risk": g["risk"],
                         "confidence": g["confidence"], "signals": [s["title"] for s in g["signals"]],
                         "active_then": a0, "predicted_active": g["forecast"]["projected_active"], "actual_active": a1,
                         "collected_4w_before_paise": v_before, "collected_4w_after_paise": v_after,
                         "got_worse": bool(fell_members or fell_money)})
            if a0 >= 10:
                errs.append(abs(g["forecast"]["projected_active"] - a1) / max(1, a1))
    flagged = [r for r in rows if r["level"] in ("at_risk", "critical")]
    calm = [r for r in rows if r["level"] in ("healthy", "watch")]
    hit = lambda xs: round(sum(r["got_worse"] for r in xs) / len(xs) * 100) if xs else None  # noqa: E731
    worse = [r for r in rows if r["got_worse"]]
    return {"as_of": td.isoformat(), "checks": len(rows), "points_days_ago": list(points),
            "flagged": len(flagged), "flagged_got_worse_pct": hit(flagged),
            "calm": len(calm), "calm_got_worse_pct": hit(calm),
            "caught_pct": round(sum(1 for r in worse if r["level"] in ("at_risk", "critical")) / len(worse) * 100) if worse else None,
            "forecast_error_pct": round(statistics.median(errs) * 100, 1) if errs else None, "items": rows,
            "method": "Each gym is scored as it stood 4, 8 and 12 weeks ago, using only data up to that day. ‘Got worse’ means "
                      "active members fell 5%+ or collections fell 25%+ in the 4 weeks after. Forecast error is the median gap "
                      "between the predicted and the actual number of active members 4 weeks later."}
