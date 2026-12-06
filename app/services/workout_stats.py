"""Console analytics for member workout plans: adoption, weekly use, completion, what members choose, per gym.

A member gets one workout_plans row per week (Monday–Sunday, India time) once they've set up their plan and open it;
progress.days marks which workout days they finished (done + at). Only members of live, non-test gyms count."""
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services import workout as W

IST = ZoneInfo("Asia/Kolkata")
LEVEL_LABEL = {"beginner": "Beginner", "intermediate": "Intermediate", "advanced": "Advanced"}


def _pct(a, b):
    return round(a / b * 100, 1) if b else 0.0


def _mix(counter: Counter, labels: dict | None = None, total: int | None = None) -> list[dict]:
    total = total if total is not None else sum(counter.values())
    return [{"key": str(k), "label": (labels or {}).get(k, str(k).replace("_", " ").capitalize()), "members": n, "pct": _pct(n, total)}
            for k, n in counter.most_common()]


def workout_stats(db: Session) -> dict:
    today = datetime.now(IST).date()
    ws = today - timedelta(days=today.weekday())
    q = lambda sql, **p: db.execute(text(sql), p).all()  # noqa: E731

    # members of live gyms (user → gym ids); app users = signed in at least once
    gyms = {r.id: r for r in q("SELECT id, name, city FROM gyms WHERE status='active' AND is_test=0")}
    user_gyms = defaultdict(set)
    gym_members, gym_app = Counter(), Counter()
    app_users = set()
    for uid, gid, logged in q("""SELECT gm.user_id, gm.gym_id, u.first_login_at IS NOT NULL FROM gym_members gm
                                 JOIN gyms g ON g.id = gm.gym_id AND g.status='active' AND g.is_test=0
                                 JOIN users u ON u.id = gm.user_id WHERE gm.status='active'"""):
        user_gyms[uid].add(gid)
        gym_members[gid] += 1
        gym_app[gid] += bool(logged)
        if logged:
            app_users.add(uid)
    rows = [r for r in q("SELECT user_id, week_start, inputs, plan, progress, created_at FROM workout_plans") if r.user_id in user_gyms]
    def js(v):
        return v if isinstance(v, (dict, list)) or v is None else json.loads(v)

    first_plan = {}
    latest = {}
    weeks = defaultdict(lambda: {"plans": 0, "members_done": set(), "done": 0, "planned": 0})
    done_days = []  # (date, user)
    blocked = set()
    for r in rows:
        plan, prog, inp = js(r.plan) or {}, js(r.progress) or {}, js(r.inputs) or {}
        ca = r.created_at
        if r.user_id not in first_plan or ca < first_plan[r.user_id]:
            first_plan[r.user_id] = ca
        if r.user_id not in latest or r.week_start > latest[r.user_id][0]:
            latest[r.user_id] = (r.week_start, inp)
        if plan.get("blocked"):
            blocked.add(r.user_id)
        planned = sum(1 for d in plan.get("days", []) if not d.get("rest"))
        done = 0
        for p in (prog.get("days") or {}).values():
            if p.get("done"):
                done += 1
                at = p.get("at")
                if at:
                    try:
                        dt = datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(IST).date()
                        done_days.append((dt, r.user_id))
                    except ValueError:
                        pass
        w = weeks[r.week_start]
        w["plans"] += 1
        w["planned"] += planned
        w["done"] += done
        if done:
            w["members_done"].add(r.user_id)

    members_with_plan = len(first_plan)
    d30 = today - timedelta(days=29)
    first_30 = sum(1 for t in first_plan.values() if t and t.replace(tzinfo=timezone.utc).astimezone(IST).date() >= d30)
    this_week = weeks.get(ws, {"plans": 0, "members_done": set(), "done": 0, "planned": 0})
    done_30 = [(d, u) for d, u in done_days if d >= d30]
    trend = []
    for k in range(11, -1, -1):
        a = ws - timedelta(weeks=k)
        w = weeks.get(a, {"plans": 0, "members_done": set(), "done": 0, "planned": 0})
        trend.append({"week_start": a.isoformat(), "label": a.strftime("%-d %b"), "partial": k == 0,
                      "members_with_plan": w["plans"], "members_who_worked_out": len(w["members_done"]),
                      "workouts_done": w["done"], "workouts_planned": w["planned"],
                      "completion_pct": _pct(w["done"], w["planned"])})
    daily = [{"date": (today - timedelta(days=i)).isoformat(),
              "workouts_done": sum(1 for d, _ in done_days if d == today - timedelta(days=i))} for i in range(29, -1, -1)]

    inputs = [v[1] for v in latest.values()]
    goal_mix = _mix(Counter(i.get("goal") for i in inputs if i.get("goal")), W.GOALS, len(inputs))
    level_mix = _mix(Counter(i.get("experience") for i in inputs if i.get("experience")), LEVEL_LABEL, len(inputs))
    days_mix = _mix(Counter(f"{i['days_per_week']} days" for i in inputs if i.get("days_per_week")), None, len(inputs))
    place_mix = _mix(Counter(i.get("place") for i in inputs if i.get("place")), getattr(W, "PLACE_LABEL", {}), len(inputs))
    session_mix = _mix(Counter(f"{i['session_min']} min" for i in inputs if i.get("session_min")), None, len(inputs))

    # per gym
    per_gym = []
    by_gym_plan, by_gym_done30, by_gym_week = Counter(), Counter(), Counter()
    for u in first_plan:
        for g in user_gyms[u]:
            by_gym_plan[g] += 1
    for d, u in done_30:
        for g in user_gyms[u]:
            by_gym_done30[g] += 1
    for u in this_week["members_done"]:
        for g in user_gyms[u]:
            by_gym_week[g] += 1
    for g, r in gyms.items():
        per_gym.append({"gym_id": g, "name": r.name, "city": r.city, "members": gym_members[g], "app_users": gym_app[g],
                        "members_with_plan": by_gym_plan[g], "adoption_pct_of_app_users": _pct(by_gym_plan[g], gym_app[g]),
                        "adoption_pct_of_members": _pct(by_gym_plan[g], gym_members[g]),
                        "workouts_done_30d": by_gym_done30[g], "worked_out_this_week": by_gym_week[g]})
    per_gym.sort(key=lambda x: (-x["members_with_plan"], -x["workouts_done_30d"], x["name"]))

    active_30 = len({u for _, u in done_30})
    return {
        "as_of": today.isoformat(),
        "members_with_plan": members_with_plan,
        "new_plans_30d": first_30,
        "app_users": len(app_users),
        "adoption_pct_of_app_users": _pct(members_with_plan, len(app_users)),
        "members": sum(gym_members.values()),
        "adoption_pct_of_members": _pct(members_with_plan, sum(gym_members.values())),
        "this_week": {"members_with_plan": this_week["plans"], "members_who_worked_out": len(this_week["members_done"]),
                      "workouts_done": this_week["done"], "workouts_planned": this_week["planned"],
                      "completion_pct": _pct(this_week["done"], this_week["planned"])},
        "workouts_done_30d": len(done_30), "members_who_worked_out_30d": active_30,
        "workouts_done_all": len(done_days),
        "avg_workouts_per_active_member_30d": round(len(done_30) / active_30, 1) if active_30 else 0.0,
        "blocked_for_health": len(blocked),
        "weeks": trend, "daily": daily,
        "goals": goal_mix, "levels": level_mix, "days_per_week": days_mix, "places": place_mix, "session_length": session_mix,
        "gyms": per_gym,
        "definition": "A member has a plan once they answer the 6 questions; a new plan is made for them each week they "
                      "open it. A workout counts as done when they finish all sets or tap Done. Live, non-test gyms only.",
    }
