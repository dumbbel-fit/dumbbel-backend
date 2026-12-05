"""PingMe link: opt-in, login token (no phone number), check-in events only for opted-in members, presence API,
opt-out. Needs the API started with PINGME_URL, PINGME_SECRET=pm-test-secret and
PINGME_WEBHOOK_URL=http://127.0.0.1:8765/hook (this test runs that receiver)."""
import hashlib
import hmac
import json
import os
import random
import sys
import threading
import time
import uuid
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import jwt

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sqlalchemy import text  # noqa: E402

from app.db import engine  # noqa: E402

if "test" not in (engine.url.database or ""):
    sys.exit("Refusing to run: DATABASE_URL must point at a *test* database.")
B = os.environ.get("API", "http://localhost:8000/v1")
SECRET = "pm-test-secret"
c = httpx.Client(timeout=60)
fails = []
rnd = lambda: "9" + "".join(random.choices("0123456789", k=9))  # noqa: E731
H = lambda t, i=False, app="admin": {"Authorization": f"Bearer {t}", "X-App": app, "X-App-Version": "1.0.0", **({"Idempotency-Key": str(uuid.uuid4())} if i else {})}  # noqa: E731
got = []


class Hook(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        ts, sig = self.headers.get("X-Dumbbel-Timestamp", ""), self.headers.get("X-Dumbbel-Signature", "")
        good = "sha256=" + hmac.new(SECRET.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
        got.append({"ok_sig": hmac.compare_digest(sig, good), **json.loads(body)})
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 8765), Hook)
threading.Thread(target=srv.serve_forever, daemon=True).start()


def expect(n, g, want):
    ok = g == want
    print("OK  " if ok else "FAIL", n, g if ok else f"got {g!r} want {want!r}")
    ok or fails.append(n)


def login(phone):
    r = c.post(f"{B}/auth/otp/send", json={"phone": phone, "app": "web"}).json()
    return c.post(f"{B}/auth/otp/verify", json={"request_id": r["request_id"], "code": "123456"}).json()["access_token"]


def wait_events(n, secs=8):
    end = time.time() + secs
    while time.time() < end and len(got) < n:
        time.sleep(0.2)
    return got


T = login(rnd())
G = c.post(f"{B}/gyms", headers=H(T), json={"name": "PingMe Gym " + rnd()[-4:], "city": "Hyderabad"}).json()["id"]
with engine.begin() as cn:
    cn.execute(text("UPDATE gyms SET status='active', approved_at=NOW() WHERE id=:g"), {"g": G})
P = (lambda x: x.get("plan", x)["id"])(c.post(f"{B}/gyms/{G}/plans", headers=H(T), json={"name": "Monthly", "duration_days": 30, "price_paise": 100000}).json())
QR = c.get(f"{B}/gyms/{G}/checkin-qr", headers=H(T)).json()["qr"]["url"]
pa, pb = rnd(), rnd()
for ph, nm in ((pa, "Asha Rao"), (pb, "Bharat K")):
    c.post(f"{B}/gyms/{G}/members", headers=H(T, True), json={"name": nm, "phone": ph,
           "membership": {"plan_id": P, "start_date": date.today().isoformat()}})
A, Bm = login(pa), login(pb)
MA, MB = H(A, app="member"), H(Bm, app="member")

st = c.get(f"{B}/me/pingme", headers=MA).json()
expect("available, not opted in yet", (st["enabled"], st["opted_in"]), (True, False))
expect("link refused before opting in", c.post(f"{B}/me/pingme/link", headers=MA).json()["error"]["code"], "PINGME_NOT_OPTED_IN")

r = c.post(f"{B}/me/pingme/opt-in", headers=MA, json={"to": "floor", "gym_id": G}).json()
tok = r["url"].split("/sso?token=")[1]
cl = jwt.decode(tok, SECRET, algorithms=["HS256"], audience="pingme")
expect("login token: no phone number anywhere", pa[-6:] in json.dumps(cl), False)
expect("login token: name, verified, gym listed", (cl["name"], cl["verified"], [g["id"] for g in cl["gyms"]]), ("Asha Rao", True, [G]))
expect("member ref is not our user id", len(cl["sub"]) == 32 and "-" not in cl["sub"], True)
expect("not inside yet", cl["inside"], None)
expect("token lasts 5 minutes", cl["exp"] - cl["iat"], 300)

expect("A checks in", c.post(f"{B}/me/checkin", headers=MA, json={"code": QR}).json()["result"], "success")
expect("B (not opted in) checks in", c.post(f"{B}/me/checkin", headers=MB, json={"code": QR}).json()["result"], "success")
ev = wait_events(1)
time.sleep(2)  # make sure no event for B shows up late
expect("only the opted-in member's check-in is sent", [(e["type"], e["member"]) for e in got], [("checkin", cl["sub"])])
expect("event is signed, has gym and an end time", (got[0]["ok_sig"], got[0]["gym"]["id"], bool(got[0]["until"])), (True, G, True))

st = c.get(f"{B}/me/pingme", headers=MA).json()
expect("status: inside, 2 training now", (st["inside"]["gym_id"], st["inside"]["training_now"]), (G, 2))
cl2 = jwt.decode(c.post(f"{B}/me/pingme/link", headers=MA).json()["url"].split("token=")[1], SECRET, algorithms=["HS256"], audience="pingme")
expect("fresh token says inside this gym", cl2["inside"]["gym"]["id"], G)

expect("presence API: no key", c.get(f"{B}/pingme/gyms/{G}/present").status_code, 401)
expect("presence API: wrong key", c.get(f"{B}/pingme/gyms/{G}/present", headers={"X-PingMe-Key": "nope"}).status_code, 401)
pr = c.get(f"{B}/pingme/gyms/{G}/present", headers={"X-PingMe-Key": SECRET}).json()
expect("presence: 2 inside, only the opted-in one named", (pr["training_now"], [m["name"] for m in pr["members"]]), (2, ["Asha Rao"]))
expect("presence: no phone numbers", pa[-6:] in json.dumps(pr) or pb[-6:] in json.dumps(pr), False)

expect("opt out", c.post(f"{B}/me/pingme/opt-out", headers=MA).status_code, 204)
wait_events(2)
expect("PingMe told to drop the member", (got[-1]["type"], got[-1]["member"], got[-1]["ok_sig"]), ("opt_out", cl["sub"], True))
pr = c.get(f"{B}/pingme/gyms/{G}/present", headers={"X-PingMe-Key": SECRET}).json()
expect("after opt-out: counted, not named", (pr["training_now"], pr["members"]), (2, []))

srv.shutdown()
print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
