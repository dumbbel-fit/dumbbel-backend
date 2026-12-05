"""Console: platform admins add and remove staff for any gym. The person logs in to the Admin app with that number and
gets the gym with the right role; removal signs them out. Owner can't be removed; non-admins are refused.
Run against a TEST database with the API on :8000:  DATABASE_URL=...dumbbel_test python tests/console_staff_e2e.py"""
import os
import random
import sys
import time

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sqlalchemy import text  # noqa: E402

from app.db import engine  # noqa: E402

if "test" not in (engine.url.database or ""):
    sys.exit("Refusing to run: DATABASE_URL must point at a *test* database.")
B = os.environ.get("API", "http://localhost:8000/v1")
c = httpx.Client(timeout=60)
fails = []


def expect(n, got, want):
    ok = got == want
    print("OK  " if ok else "FAIL", n, got if ok else f"got {got!r} want {want!r}")
    ok or fails.append(n)


def login(ph):
    r = c.post(f"{B}/auth/otp/send", json={"phone": ph, "app": "web"}).json()
    return c.post(f"{B}/auth/otp/verify", json={"request_id": r["request_id"], "code": "123456"}).json()["access_token"]


rnd = lambda: "+919" + "".join(random.choices("0123456789", k=9))  # noqa: E731
admin_ph, owner_ph, new_ph = rnd(), rnd(), rnd()
TA = login(admin_ph)
with engine.begin() as cn:
    cn.execute(text("UPDATE users SET is_platform_admin=1 WHERE phone=:p"), {"p": admin_ph})
A = {"Authorization": f"Bearer {TA}", "X-App": "console"}
TO = login(owner_ph)
O = {"Authorization": f"Bearer {TO}", "X-App": "admin", "X-App-Version": "1.0.0"}
G = c.post(f"{B}/gyms", headers=O, json={"name": f"Staff Test {random.randint(100, 999)}", "city": "Hyderabad"}).json()["id"]
with engine.begin() as cn:
    cn.execute(text("UPDATE gyms SET status='active', approved_at=NOW() WHERE id=:g"), {"g": G})

r = c.post(f"{B}/internal/gyms/{G}/staff", headers=A, json={"name": "Kiran Front Desk", "phone": new_ph, "staff_role": "receptionist", "can_record_payments": True})
expect("console adds staff", r.status_code, 201)
sid = r.json()["id"]
expect("role and payments", (r.json()["staff_role"], r.json()["can_record_payments"], r.json()["status"]), ("receptionist", True, "invited"))
expect("same person again refused", c.post(f"{B}/internal/gyms/{G}/staff", headers=A, json={"name": "Kiran", "phone": new_ph}).json()["error"]["code"], "ALREADY_STAFF")
expect("owner's number refused", c.post(f"{B}/internal/gyms/{G}/staff", headers=A, json={"name": "Owner", "phone": owner_ph}).json()["error"]["code"], "ALREADY_STAFF")
expect("bad phone refused", c.post(f"{B}/internal/gyms/{G}/staff", headers=A, json={"name": "X", "phone": "+915123456789"}).status_code in (400, 422), True)
lst = c.get(f"{B}/internal/gyms/{G}/staff", headers=A).json()["items"]
expect("console list has owner + new staff", sorted(x["role"] for x in lst), ["owner", "staff"])
expect("owner sees them in the Staff screen", any(x["id"] == sid for x in c.get(f"{B}/gyms/{G}/staff", headers=O).json()["items"]), True)
with engine.connect() as cn:
    expect("activity log says DUMBBEL support", "(by DUMBBEL support)" in (cn.execute(text("SELECT summary FROM audit_log WHERE gym_id=:g AND action='staff.add' ORDER BY id DESC LIMIT 1"), {"g": G}).scalar() or ""), True)
expect("console gym page shows staff with id", any(x.get("id") == sid for x in c.get(f"{B}/internal/analytics/gyms/{G}?range=30d", headers=A).json()["staff"]), True)

time.sleep(31)
TS = login(new_ph)
S = {"Authorization": f"Bearer {TS}", "X-App": "admin", "X-App-Version": "1.0.0"}
me = c.get(f"{B}/me", headers=S).json()
expect("new staff gets the gym on login", any(x.get("gym_id", x.get("id")) == G or (x.get("gym") or {}).get("id") == G for x in me.get("staff_of", [])), True)
expect("can open the gym's members", c.get(f"{B}/gyms/{G}/members", headers=S).status_code, 200)

oid = next(x["id"] for x in lst if x["role"] == "owner")
expect("owner can't be removed", c.delete(f"{B}/internal/gyms/{G}/staff/{oid}", headers=A).status_code, 403)
expect("console removes staff", c.delete(f"{B}/internal/gyms/{G}/staff/{sid}", headers=A).status_code, 204)
expect("removed staff is locked out", c.get(f"{B}/gyms/{G}/members", headers=S).status_code in (401, 403), True)
expect("can be added again", c.post(f"{B}/internal/gyms/{G}/staff", headers=A, json={"name": "Kiran", "phone": new_ph, "staff_role": "trainer"}).status_code, 201)
expect("owner's own add still works", c.post(f"{B}/gyms/{G}/staff", headers=O, json={"name": "Trainer Two", "phone": rnd(), "staff_role": "trainer"}).status_code, 201)
expect("non-admin refused", c.post(f"{B}/internal/gyms/{G}/staff", headers={**O, "X-App": "console"}, json={"name": "Y", "phone": rnd()}).status_code, 403)

print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
