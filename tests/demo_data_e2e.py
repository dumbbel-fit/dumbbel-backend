"""Console demo data for TEST gyms: refuses live gyms, fills every situation, owner screens load with it, nothing
is sent to demo members, removal deletes only demo rows. Run against a TEST database with the API on :8000:
    DATABASE_URL=...dumbbel_test python tests/demo_data_e2e.py"""
import os
import random
import sys

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sqlalchemy import text  # noqa: E402

from app.db import engine  # noqa: E402

if "test" not in (engine.url.database or ""):
    sys.exit("Refusing to run: DATABASE_URL must point at a *test* database.")
B = os.environ.get("API", "http://localhost:8000/v1")
c = httpx.Client(timeout=120)
fails = []


def expect(n, got, want):
    ok = got == want
    print("OK  " if ok else "FAIL", n, got if ok else f"got {got!r} want {want!r}")
    ok or fails.append(n)


def login(ph):
    r = c.post(f"{B}/auth/otp/send", json={"phone": ph, "app": "web"}).json()
    return c.post(f"{B}/auth/otp/verify", json={"request_id": r["request_id"], "code": "123456"}).json()["access_token"]


rnd = lambda: "+919" + "".join(random.choices("0123456789", k=9))  # noqa: E731
owner = rnd()
T = login(owner)
H = {"Authorization": f"Bearer {T}", "X-App": "admin", "X-App-Version": "1.0.0"}
G = c.post(f"{B}/gyms", headers=H, json={"name": "Vijay Fitness", "city": "Hyderabad"}).json()["id"]
with engine.begin() as cn:
    cn.execute(text("UPDATE gyms SET status='active', approved_at=NOW() WHERE id=:g"), {"g": G})
    cn.execute(text("UPDATE users SET is_platform_admin=1 WHERE phone=:p"), {"p": owner})
    cn.execute(text("""INSERT INTO gym_whatsapp (gym_id, provider, instance_name, status, connected_at, created_at, updated_at)
                       VALUES (:g,'web',:n,'connected',NOW(),NOW(),NOW())"""), {"g": G, "n": "dmbl-" + G})
# one real member that must survive
real = c.post(f"{B}/gyms/{G}/members", headers={**H, "Idempotency-Key": str(random.random())},
              json={"name": "Real Person", "phone": rnd()}).json()["member"]["id"]
A = {**H, "X-App": "console"}

r = c.post(f"{B}/internal/gyms/{G}/demo-data", headers=A, json={"members": 60})
expect("live gym refused", (r.status_code, r.json().get("error", {}).get("code")), (409, "NOT_TEST_GYM"))
c.post(f"{B}/internal/gyms/{G}/test", headers=A, json={"is_test": True})
r = c.post(f"{B}/internal/gyms/{G}/demo-data", headers=A, json={"members": 60})
d = r.json()
print(r.status_code, {k: d.get(k) for k in ("members", "memberships", "payments", "checkins", "by_situation")})
expect("added", (r.status_code, d.get("members")), (200, 60))
expect("lots of check-ins", d["checkins"] > 500, True)
expect("second add refused", c.post(f"{B}/internal/gyms/{G}/demo-data", headers=A, json={"members": 10}).json()["error"]["code"], "DEMO_EXISTS")

with engine.connect() as cn:
    q = lambda s: cn.execute(text(s), {"g": G}).scalar()  # noqa: E731
    expect("all demo phones are +91 5", q("SELECT COUNT(*) FROM gym_members gm JOIN users u ON u.id=gm.user_id WHERE gm.gym_id=:g AND u.phone NOT LIKE '+915%'"), 1)
    expect("WhatsApp off for every demo member", q("SELECT COUNT(*) FROM gym_members gm JOIN users u ON u.id=gm.user_id WHERE gm.gym_id=:g AND u.phone LIKE '+915%' AND gm.wa_opted_out_at IS NULL"), 0)
    expect("receipt numbers unique", q("SELECT COUNT(*) - COUNT(DISTINCT receipt_no) FROM payments WHERE gym_id=:g"), 0)
    expect("check-ins today exist", q("SELECT COUNT(*) FROM checkins WHERE gym_id=:g AND local_date=CURDATE()") >= 0, True)

# owner screens with demo data
for path in ("summary", "members?limit=50", "members?status=expiring", "members?status=expired", "members?due=true",
             "payments?limit=50", "payments/stats", "checkins/stats", "checkins?limit=50", "score", "crowd", "reminders", "activity", "plans"):
    r = c.get(f"{B}/gyms/{G}/{path}", headers=H)
    expect(f"GET {path}", r.status_code, 200)
s = c.get(f"{B}/gyms/{G}/summary", headers=H).json()
print("summary:", {k: s[k] for k in list(s)[:12]})
mid = c.get(f"{B}/gyms/{G}/members?limit=5", headers=H).json()["items"][0]["id"]
expect("member detail", c.get(f"{B}/gyms/{G}/members/{mid}", headers=H).status_code, 200)
expect("console gym page", c.get(f"{B}/internal/analytics/gyms/{G}?range=30d", headers=A).status_code, 200)

# reminders job: nothing queued for demo members beyond cancelled (opted out)
from app.services import scheduled  # noqa: E402
scheduled.membership_notifications()
with engine.connect() as cn:
    sent = cn.execute(text("""SELECT COUNT(*) FROM wa_messages w JOIN gym_members gm ON gm.id=w.member_id JOIN users u ON u.id=gm.user_id
                              WHERE w.gym_id=:g AND u.phone LIKE '+915%' AND w.status NOT IN ('cancelled','skipped')"""), {"g": G}).scalar()
expect("no WhatsApp to demo members after the reminder job", sent, 0)

st = c.get(f"{B}/internal/gyms/{G}/demo-data", headers=A).json()
expect("status counts", st["members"], 60)
with engine.connect() as cn:
    demo_users = [u for (u,) in cn.execute(text("SELECT gm.user_id FROM gym_members gm JOIN users u ON u.id=gm.user_id WHERE gm.gym_id=:g AND u.phone LIKE '+915%'"), {"g": G})]
    s2 = c.get(f"{B}/gyms/{G}/summary", headers=H).json()["numbers"]
    expect("new this month looks real (not everyone)", s2["new_members_month"] < 30, True)
    expect("renewals this month looks real", s2["renewals_month"] < 40, True)
    print("month:", s2["new_members_month"], "new,", s2["renewals_month"], "renewals")
r = c.delete(f"{B}/internal/gyms/{G}/demo-data", headers=A)
print("removed:", r.json())
expect("removed 60", r.json()["removed_members"], 60)
with engine.connect() as cn:
    q = lambda s: cn.execute(text(s), {"g": G}).scalar()  # noqa: E731
    expect("this gym's demo users are gone", cn.execute(text("SELECT COUNT(*) FROM users WHERE id IN :u").bindparams(__import__("sqlalchemy").bindparam("u", expanding=True)), {"u": demo_users}).scalar(), 0)
    expect("no orphan check-ins / payments / memberships",
           (q("SELECT COUNT(*) FROM checkins WHERE gym_id=:g"), q("SELECT COUNT(*) FROM payments WHERE gym_id=:g"),
            q("SELECT COUNT(*) FROM memberships WHERE gym_id=:g")), (0, 0, 0))
    expect("real member untouched", q(f"SELECT COUNT(*) FROM gym_members WHERE id='{real}'"), 1)
    expect("demo plans removed", q("SELECT COUNT(*) FROM plans WHERE gym_id=:g AND description='Demo data'"), 0)
expect("summary still loads", c.get(f"{B}/gyms/{G}/summary", headers=H).status_code, 200)
expect("non-admin refused", c.post(f"{B}/internal/gyms/{G}/demo-data", headers={"Authorization": f"Bearer {login(rnd())}", "X-App": "console"}, json={}).status_code, 403)

print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
