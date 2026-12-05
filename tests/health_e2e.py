"""Member health API: BMI from height/weight (Indian bands), step sync keeps the day's highest count, distance and
calories from steps, 7-day history, validation. Run against a TEST database with the API on :8000:
    DATABASE_URL=...dumbbel_test python tests/health_e2e.py"""
import os
import random
import sys
from datetime import date, timedelta

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.db import engine  # noqa: E402

if "test" not in (engine.url.database or ""):
    sys.exit("Refusing to run: DATABASE_URL must point at a *test* database.")
B = os.environ.get("API", "http://localhost:8000/v1")
c = httpx.Client(timeout=30)
fails = []


def expect(n, got, want):
    ok = got == want
    print("OK  " if ok else "FAIL", n, got if ok else f"got {got!r} want {want!r}")
    ok or fails.append(n)


r = c.post(f"{B}/auth/otp/send", json={"phone": "9" + "".join(random.choices("0123456789", k=9)), "app": "web"}).json()
T = c.post(f"{B}/auth/otp/verify", json={"request_id": r["request_id"], "code": "123456"}).json()["access_token"]
H = {"Authorization": f"Bearer {T}", "X-App": "member", "X-App-Version": "1.0.0"}

h = c.get(f"{B}/me/health", headers=H).json()
expect("no height/weight → no BMI", h["body"]["bmi"], None)
expect("no steps yet", (h["today"]["steps"], h["today"]["goal"], len(h["week"])), (0, 8000, 7))

h = c.patch(f"{B}/me/health", headers=H, json={"height_cm": 170, "weight_kg": 80}).json()
expect("BMI 27.7 → obese on Indian bands", (h["body"]["bmi"], h["body"]["category"]), (27.7, "obese"))
expect("healthy range for 170 cm", h["body"]["healthy_weight_kg"], [53.5, 66.2])
expect("kg to healthy", h["body"]["kg_to_healthy"], 13.8)
for w, cat in ((50, "underweight"), (60, "healthy"), (70, "overweight")):
    expect(f"{w} kg → {cat}", c.patch(f"{B}/me/health", headers=H, json={"weight_kg": w}).json()["body"]["category"], cat)

h = c.post(f"{B}/me/steps", headers=H, json={"steps": 5000}).json()
t = h["today"]
expect("steps saved", t["steps"], 5000)
expect("distance 5000 × 0.704 m", t["distance_km"], 3.52)
expect("calories 3.52 km × 70 kg × 0.6", t["calories"], 148)
expect("not estimated with height+weight", t["estimated"], False)
expect("a lower total never lowers the day", c.post(f"{B}/me/steps", headers=H, json={"steps": 3000}).json()["today"]["steps"], 5000)
expect("a higher total raises it", c.post(f"{B}/me/steps", headers=H, json={"steps": 6200, "source": "android"}).json()["today"]["steps"], 6200)
expect("glitch capped at 100000", c.post(f"{B}/me/steps", headers=H, json={"steps": 999999}).json()["today"]["steps"], 100000)

y = (date.today() - timedelta(days=1)).isoformat()
h = c.post(f"{B}/me/steps", headers=H, json={"steps": 4321, "date": y}).json()
expect("yesterday in the week", [w["steps"] for w in h["week"] if w["date"] == y], [4321])
expect("future date refused", c.post(f"{B}/me/steps", headers=H, json={"steps": 10, "date": (date.today() + timedelta(days=2)).isoformat()}).status_code, 422)
expect("old date refused", c.post(f"{B}/me/steps", headers=H, json={"steps": 10, "date": (date.today() - timedelta(days=30)).isoformat()}).status_code, 422)
expect("negative refused", c.post(f"{B}/me/steps", headers=H, json={"steps": -5}).status_code, 422)
expect("bad height refused", c.patch(f"{B}/me/health", headers=H, json={"height_cm": 20}).status_code, 422)

h = c.post(f"{B}/me/steps", headers=H, json={"steps": 100000, "source": "android", "calories": 412, "distance_m": 5230}).json()
expect("Health Connect calories used as-is", (h["today"]["calories"], h["today"]["calories_from"]), (412, "phone"))
expect("phone distance used", (h["today"]["distance_km"], h["today"]["distance_from"]), (5.23, "phone"))
h = c.post(f"{B}/me/steps", headers=H, json={"steps": 50, "source": "web"}).json()
expect("web sync without calories keeps the phone's", (h["today"]["calories"], h["today"]["steps"]), (412, 100000))
h = c.post(f"{B}/me/steps", headers=H, json={"steps": 100000, "source": "ios", "calories": 300}).json()
expect("lower calories never overwrite", h["today"]["calories"], 412)
expect("too many calories refused", c.post(f"{B}/me/steps", headers=H, json={"steps": 1, "calories": 20000}).status_code, 422)
h = c.patch(f"{B}/me/health", headers=H, json={"step_goal": 10000}).json()
expect("step goal", h["today"]["goal"], 10000)
expect("history endpoint", len(c.get(f"{B}/me/steps?days=14", headers=H).json()["days"]), 14)
expect("fitness profile shares height/weight", c.get(f"{B}/me/fitness", headers=H).json()["profile"]["height_cm"], 170)
h = c.patch(f"{B}/me/health", headers=H, json={"weight_kg": None}).json()
expect("clearing weight removes BMI; phone calories still not an estimate", (h["body"]["bmi"], h["today"]["estimated"]), (None, False))
expect("no token → 401", c.get(f"{B}/me/health").status_code, 401)

print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
