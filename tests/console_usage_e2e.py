"""Console usage numbers: a newly approved live gym counts as active once its staff do something or a member checks
in; a test gym never counts. Calls the service directly (the API caches for 10 minutes).
Run against a TEST database with the API on :8000:  DATABASE_URL=...dumbbel_test python tests/console_usage_e2e.py"""
import os
import random
import sys

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sqlalchemy import text  # noqa: E402

from app.db import SessionLocal, engine  # noqa: E402
from app.services.usage import gym_usage  # noqa: E402

if "test" not in (engine.url.database or ""):
    sys.exit("Refusing to run: DATABASE_URL must point at a *test* database.")
B = os.environ.get("API", "http://localhost:8000/v1")
c = httpx.Client(timeout=60)
fails = []


def expect(n, got, want):
    ok = got == want
    print("OK  " if ok else "FAIL", n, got if ok else f"got {got!r} want {want!r}")
    ok or fails.append(n)


def usage():
    db = SessionLocal()
    try:
        return gym_usage(db)
    finally:
        db.close()


rnd = lambda: "+919" + "".join(random.choices("0123456789", k=9))  # noqa: E731
u_start = usage()
r = c.post(f"{B}/auth/otp/send", json={"phone": rnd(), "app": "web"}).json()
T = c.post(f"{B}/auth/otp/verify", json={"request_id": r["request_id"], "code": "123456"}).json()["access_token"]
H = {"Authorization": f"Bearer {T}", "X-App": "admin", "X-App-Version": "1.0.0"}
G = c.post(f"{B}/gyms", headers=H, json={"name": f"Usage Gym {random.randint(100, 999)}", "city": "Hyderabad"}).json()["id"]
with engine.begin() as cn:
    cn.execute(text("UPDATE gyms SET status='active', approved_at=NOW() WHERE id=:g"), {"g": G})
c.post(f"{B}/gyms/{G}/members", headers={**H, "Idempotency-Key": str(random.random())}, json={"name": "Usage Member", "phone": rnd()})
before = u_start["active_today"]
u1 = usage()
expect("new live gym counted", u1["live_gyms"], u_start["live_gyms"] + 1)
expect("staff actions make it active today", u1["active_today"], before + 1)
expect("and team-active this week", u1["team_active_7d"], u_start["team_active_7d"] + 1)
expect("shows in 'added members'", next(f for f in u1["features"] if f["key"] == "members")["gyms"] >= 1, True)
with engine.begin() as cn:
    cn.execute(text("UPDATE gyms SET is_test=1 WHERE id=:g"), {"g": G})
u2 = usage()
expect("test gym left out", (u2["live_gyms"], u2["active_today"]), (u1["live_gyms"] - 1, before))
expect("shape", all(k in u2 for k in ("frequency", "weeks", "daily", "retention", "features", "quiet")), True)
expect("12 weeks, 30 days", (len(u2["weeks"]), len(u2["daily"])), (12, 30))
# row level and workouts
from app.services.usage import gym_usage_rows, gym_usage_detail  # noqa: E402
from app.services.workout_stats import workout_stats  # noqa: E402
db = SessionLocal()
try:
    rows_ = gym_usage_rows(db)
    expect("row-level: every live gym has a row", rows_["count"], u2["live_gyms"])
    expect("row-level: 28-day strip per gym", all(len(r["strip"]) == 28 for r in rows_["gyms"]), True)
    det = gym_usage_detail(db, rows_["gyms"][0]["id"], 30) if rows_["gyms"] else {"days": [None] * 30}
    expect("day-by-day: 30 rows", len(det["days"]), 30)
    w = workout_stats(db)
    expect("workouts: shape", all(k in w for k in ("members_with_plan", "weeks", "goals", "gyms", "this_week")), True)
    expect("workouts: 12 weeks, 30 days", (len(w["weeks"]), len(w["daily"])), (12, 30))
finally:
    db.close()
print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
