"""Voice commands: any Indian language → the right page/form; questions go to Ask DUMBBEL. Run on a TEST database
with the API on :8000 and NO AI keys (so the multilingual keyword backup is what's tested, and nothing leaves):
    DATABASE_URL=...dumbbel_test python tests/voice_e2e.py"""
import os
import random
import sys

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.config import settings  # noqa: E402
from app.db import engine  # noqa: E402

if "test" not in (engine.url.database or ""):
    sys.exit("Refusing to run: DATABASE_URL must point at a *test* database.")
if settings.groq_api_key or settings.nvidia_api_key:
    sys.exit("Refusing to run with AI keys set: this test checks the offline keyword path and must not call outside services.")
B = os.environ.get("API", "http://localhost:8000/v1")
c = httpx.Client(timeout=60)
fails = []


def expect(n, got, want):
    ok = got == want
    print("OK  " if ok else "FAIL", n, got if ok else f"got {got!r} want {want!r}")
    ok or fails.append(n)


rnd = lambda: "+919" + "".join(random.choices("0123456789", k=9))  # noqa: E731
r = c.post(f"{B}/auth/otp/send", json={"phone": rnd(), "app": "web"}).json()
T = c.post(f"{B}/auth/otp/verify", json={"request_id": r["request_id"], "code": "123456"}).json()["access_token"]
H = {"Authorization": f"Bearer {T}", "X-App": "admin", "X-App-Version": "1.0.0"}
G = c.post(f"{B}/gyms", headers=H, json={"name": f"Voice Gym {random.randint(100, 999)}", "city": "Hyderabad"}).json()["id"]

cases = [
    ("member ni elaa add cheyyali", "action:addMember"),
    ("మెంబర్ ని యాడ్ చేయి", "action:addMember"),
    ("naye member ko jodo", "action:addMember"),
    ("ಹೊಸ ಮೆಂಬರ್ ಸೇರಿಸು", "action:addMember"),
    ("payment record cheyyi", "action:payment"),
    ("பணம் கட்டணம் பதிவு", "action:payment"),
    ("dues unna vallu evaru", "/admin/members?status=dues"),
    ("बाकी किसका है", "/admin/members?status=dues"),
    ("renewal cheyyali", "action:assign"),
    ("QR poster print cheyyali", "/admin/checkin-qr"),
    ("staff ni add cheyyi", "action:staff"),
    ("whatsapp reminders", "/admin/whatsapp"),
    ("plan price marchali", "/admin/plans"),
]
for text, want in cases:
    it = c.post(f"{B}/gyms/{G}/assistant/command", headers=H, json={"text": text}).json()["intent"]
    expect(f"{text} → {want}", it.get("to"), want)
q = c.post(f"{B}/gyms/{G}/assistant/command", headers=H, json={"text": "कितने members आज आए"}).json()["intent"]
expect("a question goes to Ask DUMBBEL", q["type"], "ask")
u = c.post(f"{B}/gyms/{G}/assistant/command", headers=H, json={"text": "hmm okay"}).json()["intent"]
expect("nonsense → unknown (nothing opens)", u["type"], "unknown")

v = c.post(f"{B}/gyms/{G}/assistant/voice", headers=H, files={"audio": ("v.webm", b"x" * 100, "audio/webm")}, data={"lang": "te"})
expect("tiny recording → TOO_SHORT", (v.status_code, v.json()["error"]["code"]), (422, "TOO_SHORT"))
v = c.post(f"{B}/gyms/{G}/assistant/voice", headers=H, files={"audio": ("v.webm", b"x" * 5000, "audio/webm")}, data={"lang": "te"})
expect("no speech service configured → 503 VOICE_UNAVAILABLE", (v.status_code, v.json()["error"]["code"]), (503, "VOICE_UNAVAILABLE"))
expect("needs sign-in", c.post(f"{B}/gyms/{G}/assistant/command", json={"text": "add member"}).status_code, 401)
print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
