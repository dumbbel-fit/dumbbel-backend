"""Self-contained integration test for PingMe inside DUMBBEL (REST + WebSocket + check-in gating).

Runs against an in-memory SQLite database via FastAPI TestClient so it can be executed anywhere
without external DB dependencies:
    .venv/bin/python tests/pingme_test.py
"""
import json
import os
import sys
from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.mysql import DATETIME as MYSQL_DATETIME
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@compiles(MYSQL_DATETIME, "sqlite")
def _compile_mysql_dt_sqlite(element, compiler, **kw):
    return "DATETIME"


import app.db as db_mod  # noqa: E402
import app.routers.pingme as pingme_router  # noqa: E402
from app.db import Base  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Checkin,
    Gym,
    GymMember,
    PingMeBlock,
    PingMeMessage,
    PingMeReport,
    PingMeThread,
    Session as DbSession,
    User,
)
from app.security import make_access_token  # noqa: E402
from app.utils import utcnow  # noqa: E402

# Create an in-memory SQLite engine shared across all threads (TestClient + WS)
test_engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)


@event.listens_for(test_engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    cur = dbapi_connection.cursor()
    cur.execute("PRAGMA foreign_keys=OFF")
    cur.close()


TestSessionLocal = sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)

# Create only the tables needed for PingMe tests (avoids MySQL-only STORED generated columns in unrelated tables)
PINGME_TABLES = [
    User.__table__,
    DbSession.__table__,
    Gym.__table__,
    GymMember.__table__,
    Checkin.__table__,
    PingMeThread.__table__,
    PingMeMessage.__table__,
    PingMeBlock.__table__,
    PingMeReport.__table__,
]
Base.metadata.create_all(test_engine, tables=PINGME_TABLES)

# Override DB dependency & WebSocket SessionLocal
def _override_get_db():
    db = TestSessionLocal()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[db_mod.get_db] = _override_get_db
db_mod.SessionLocal = TestSessionLocal
pingme_router.SessionLocal = TestSessionLocal

# Disable async push queue network calls during unit test
pingme_router.enqueue = lambda *a, **k: None

client = TestClient(app)
fails: list[str] = []


def expect(name: str, got, want):
    ok = got == want
    print("OK  " if ok else "FAIL", name, got if ok else f"got {got!r} want {want!r}")
    if not ok:
        fails.append(name)


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-App": "member", "X-App-Version": "1.0.0"}


def make_user_and_token(db, phone: str, name: str, gender: str = "male"):
    u = User(phone=phone, name=name, gender=gender, pingme_visible=True)
    db.add(u)
    db.flush()
    s = DbSession(
        user_id=u.id,
        app="member",
        refresh_token_hash=f"hash-{u.id}",
        expires_at=utcnow() + timedelta(days=7),
    )
    db.add(s)
    db.flush()
    tok = make_access_token(u.id, "member", s.id)
    return u, tok


def checkin_member(db, gym_id: str, member_id: str, at=None):
    at = at or utcnow()
    c = Checkin(
        gym_id=gym_id,
        member_id=member_id,
        at=at,
        local_date=date.today(),
        method="self",
        result="success",
    )
    db.add(c)
    db.commit()
    return c


# ---------------- Seed test data ----------------
with TestSessionLocal() as db:
    owner, _ = make_user_and_token(db, "+919000000001", "Owner")
    gym1 = Gym(name="Iron Republic", code_prefix="IRF", owner_user_id=owner.id, status="active", city="Hyderabad", area="Kondapur")
    gym2 = Gym(name="Metro Barbell", code_prefix="MBL", owner_user_id=owner.id, status="active", city="Hyderabad", area="Banjara Hills")
    db.add_all([gym1, gym2])
    db.flush()

    uA, tokA = make_user_and_token(db, "+919849011111", "Asha Rao", gender="female")
    uB, tokB = make_user_and_token(db, "+919849022222", "Bharat K", gender="male")
    uC, tokC = make_user_and_token(db, "+919849033333", "Chitra M", gender="female")

    mA = GymMember(gym_id=gym1.id, user_id=uA.id, member_code="IRF-26-0001", display_name="Asha Rao", status="active", joined_on=date.today())
    mB = GymMember(gym_id=gym1.id, user_id=uB.id, member_code="IRF-26-0002", display_name="Bharat K", status="active", joined_on=date.today())
    mC = GymMember(gym_id=gym2.id, user_id=uC.id, member_code="MBL-26-0001", display_name="Chitra M", status="active", joined_on=date.today())
    db.add_all([mA, mB, mC])
    db.commit()

    G1, G2 = gym1.id, gym2.id
    MA, MB, MC = mA.id, mB.id, mC.id
    UA, UB = uA.id, uB.id

HA, HB, HC = auth_headers(tokA), auth_headers(tokB), auth_headers(tokC)

# 1. Before check-in: strictly blocked from floor & opening threads
stA = client.get("/v1/me/pingme/status", headers=HA).json()
expect("before checkin: visible=True, inside=None", (stA["visible"], stA["inside"]), (True, None))
r = client.get("/v1/me/pingme/floor", headers=HA)
expect("before checkin: floor -> 403 PINGME_CHECKIN_REQUIRED", (r.status_code, r.json()["error"]["code"]), (403, "PINGME_CHECKIN_REQUIRED"))
r = client.post("/v1/me/pingme/threads", headers=HA, json={"member_id": MB})
expect("before checkin: open thread -> 403 PINGME_CHECKIN_REQUIRED", (r.status_code, r.json()["error"]["code"]), (403, "PINGME_CHECKIN_REQUIRED"))

# 2. A checks in at Gym 1, C checks in at Gym 2 -> A sees 0 people (C is in another gym)
with TestSessionLocal() as db:
    checkin_member(db, G1, MA)
    checkin_member(db, G2, MC)

flA = client.get("/v1/me/pingme/floor", headers=HA).json()
expect("A checked in alone at Gym 1 -> 0 others", (flA["gym"]["id"], flA["total_here"], flA["members"]), (G1, 0, []))
r = client.post("/v1/me/pingme/threads", headers=HA, json={"member_id": MC})
expect("cannot DM member from different gym -> 404", r.status_code, 404)
r = client.post("/v1/me/pingme/threads", headers=HA, json={"member_id": MB})
expect("cannot DM B before B checks in -> 403 PINGME_PEER_LEFT", (r.status_code, r.json()["error"]["code"]), (403, "PINGME_PEER_LEFT"))

# 3. B checks in at Gym 1 -> A & B see each other, no phone numbers exposed
with TestSessionLocal() as db:
    checkin_member(db, G1, MB)

flA = client.get("/v1/me/pingme/floor", headers=HA).json()
expect("A sees B on floor", (flA["total_here"], [m["member_id"] for m in flA["members"]]), (1, [MB]))
expect("no phone numbers in floor response", "98490" in json.dumps(flA), False)

# 4. A opens 1-to-1 thread with B, B connects on WebSocket, A sends message -> B gets WS event
th_resp = client.post("/v1/me/pingme/threads", headers=HA, json={"member_id": MB}).json()
tid = th_resp["thread"]["id"]
expect("thread created with can_send=True", (th_resp["thread"]["can_send"], th_resp["thread"]["lock_reason"]), (True, None))

with client.websocket_connect(f"/v1/me/pingme/ws?token={tokB}") as wsB:
    hello = wsB.receive_json()
    expect("wsB connected", hello["type"], "connected")

    # Ping/pong check
    wsB.send_json({"type": "ping"})
    expect("wsB pong", wsB.receive_json()["type"], "pong")

    # A sends a message via REST
    m_resp = client.post(
        f"/v1/me/pingme/threads/{tid}/messages",
        headers=HA,
        json={"body": "Hey Bharat, spotting on bench?", "client_id": "cid-1"},
    )
    expect("A sends message -> 201", m_resp.status_code, 201)
    msg1 = m_resp.json()["message"]
    expect("message fields", (msg1["is_mine"], msg1["body"]), (True, "Hey Bharat, spotting on bench?"))

    # Retry with same client_id -> deduplicated
    m_dup = client.post(
        f"/v1/me/pingme/threads/{tid}/messages",
        headers=HA,
        json={"body": "Hey Bharat, spotting on bench?", "client_id": "cid-1"},
    ).json()["message"]
    expect("client_id deduplicates retry", m_dup["id"], msg1["id"])

    # B receives real-time WS event
    ev = wsB.receive_json()
    expect("B receives message.new via WS", (ev["type"], ev["thread_id"], ev["message"]["is_mine"], ev["message"]["body"]),
           ("message.new", tid, False, "Hey Bharat, spotting on bench?"))

# 5. Unread count + mark read
stB = client.get("/v1/me/pingme/status", headers=HB).json()
expect("B has 1 unread message", stB["unread_count"], 1)
expect("B marks thread read -> 204", client.post(f"/v1/me/pingme/threads/{tid}/read", headers=HB).status_code, 204)
stB2 = client.get("/v1/me/pingme/status", headers=HB).json()
expect("B unread count now 0", stB2["unread_count"], 0)

# 6. B's check-in session expires (> 75 min ago) -> messaging locks, history stays read-only
with TestSessionLocal() as db:
    db.query(Checkin).filter(Checkin.member_id == MB).update({"at": utcnow() - timedelta(minutes=90)})
    db.commit()

r = client.post(f"/v1/me/pingme/threads/{tid}/messages", headers=HA, json={"body": "Still here?"})
expect("A blocked when B session expired -> 403 PINGME_PEER_LEFT", (r.status_code, r.json()["error"]["code"]), (403, "PINGME_PEER_LEFT"))
hist = client.get(f"/v1/me/pingme/threads/{tid}/messages", headers=HA).json()
expect("history still readable (read-only)", (hist["thread"]["can_send"], hist["thread"]["lock_reason"], len(hist["messages"])),
       (False, "peer_left", 1))

# 7. A's check-in session also expires -> A gets PINGME_SESSION_EXPIRED on send, history still readable
with TestSessionLocal() as db:
    db.query(Checkin).filter(Checkin.member_id == MA).update({"at": utcnow() - timedelta(minutes=90)})
    db.commit()

r = client.post(f"/v1/me/pingme/threads/{tid}/messages", headers=HA, json={"body": "After leaving"})
expect("A blocked when own session expired -> 403 PINGME_SESSION_EXPIRED", (r.status_code, r.json()["error"]["code"]), (403, "PINGME_SESSION_EXPIRED"))
hist_after = client.get(f"/v1/me/pingme/threads/{tid}/messages", headers=HA).json()
expect("past chat still readable after own expiry", (hist_after["thread"]["can_send"], hist_after["thread"]["lock_reason"], len(hist_after["messages"])),
       (False, "checkin_required", 1))

# 8. Both check in again -> chat unlocks
with TestSessionLocal() as db:
    checkin_member(db, G1, MA)
    checkin_member(db, G1, MB)

m2 = client.post(f"/v1/me/pingme/threads/{tid}/messages", headers=HB, json={"body": "Back at the gym!"})
expect("chat unlocks when both checked in again -> 201", m2.status_code, 201)
msg2_id = m2.json()["message"]["id"]

# 9. Delete own message
expect("B deletes own message -> 204", client.delete(f"/v1/me/pingme/messages/{msg2_id}", headers=HB).status_code, 204)
msgs = client.get(f"/v1/me/pingme/threads/{tid}/messages", headers=HA).json()["messages"]
expect("deleted message body is None", (msgs[-1]["deleted"], msgs[-1]["body"]), (True, None))

# 10. Visibility toggle (B goes invisible -> disappears from A's floor & cannot view floor)
expect("B hides visibility", client.patch("/v1/me/pingme/settings", headers=HB, json={"visible": False}).json()["visible"], False)
expect("B hidden -> floor 403 PINGME_HIDDEN", client.get("/v1/me/pingme/floor", headers=HB).json()["error"]["code"], "PINGME_HIDDEN")
expect("A no longer sees hidden B on floor", client.get("/v1/me/pingme/floor", headers=HA).json()["total_here"], 0)
expect("B restores visibility", client.patch("/v1/me/pingme/settings", headers=HB, json={"visible": True}).json()["visible"], True)
expect("A sees B again", client.get("/v1/me/pingme/floor", headers=HA).json()["total_here"], 1)

# 11. Block & Unblock + Report
expect("A blocks B", client.post("/v1/me/pingme/blocks", headers=HA, json={"member_id": MB}).status_code, 201)
expect("blocked B gone from A floor", client.get("/v1/me/pingme/floor", headers=HA).json()["total_here"], 0)
expect("blocked A gone from B floor", client.get("/v1/me/pingme/floor", headers=HB).json()["total_here"], 0)
r = client.post(f"/v1/me/pingme/threads/{tid}/messages", headers=HB, json={"body": "Hi"})
expect("blocked send -> 403 PINGME_BLOCKED", (r.status_code, r.json()["error"]["code"]), (403, "PINGME_BLOCKED"))
expect("A unblocks B -> 204", client.delete(f"/v1/me/pingme/blocks/{MB}", headers=HA).status_code, 204)
expect("after unblock: A sees B again", client.get("/v1/me/pingme/floor", headers=HA).json()["total_here"], 1)

rep = client.post("/v1/me/pingme/reports", headers=HA, json={"member_id": MB, "reason": "spam", "note": "test", "block": True})
expect("report with block=True -> 201", (rep.status_code, rep.json()["blocked"]), (201, True))
expect("reported+blocked B gone from floor", client.get("/v1/me/pingme/floor", headers=HA).json()["total_here"], 0)

print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
