"""Self-contained integration test for PingMe inside DUMBBEL (Gym People + Friend Request/Accept + 1-to-1 DM + WS).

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
    PingMeFriend,
    PingMeMessage,
    PingMeReport,
    PingMeThread,
    Session as DbSession,
    User,
)
from app.security import make_access_token  # noqa: E402
from app.utils import utcnow  # noqa: E402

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

PINGME_TABLES = [
    User.__table__,
    DbSession.__table__,
    Gym.__table__,
    GymMember.__table__,
    Checkin.__table__,
    PingMeFriend.__table__,
    PingMeThread.__table__,
    PingMeMessage.__table__,
    PingMeBlock.__table__,
    PingMeReport.__table__,
]
Base.metadata.create_all(test_engine, tables=PINGME_TABLES)


def _override_get_db():
    db = TestSessionLocal()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[db_mod.get_db] = _override_get_db
db_mod.SessionLocal = TestSessionLocal
pingme_router.SessionLocal = TestSessionLocal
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
    return u, make_access_token(u.id, "member", s.id)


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
    G1, G2, MA, MB, MC = gym1.id, gym2.id, mA.id, mB.id, mC.id

HA, HB, HC = auth_headers(tokA), auth_headers(tokB), auth_headers(tokC)

# 1. Without checking in, A sees all members of Gym 1 (B), NOT Gym 2 (C), and NO phone numbers
ppl = client.get("/v1/me/pingme/people", headers=HA).json()
expect("A sees B in Gym 1 without check-in", [m["member_id"] for m in ppl["members"]], [MB])
expect("no phone numbers exposed in people list", "98490" in json.dumps(ppl), False)

# 2. Cannot message B before friend request is accepted
r = client.post("/v1/me/pingme/threads", headers=HA, json={"member_id": MB})
expect("cannot DM before friends -> 403 PINGME_NOT_FRIENDS", (r.status_code, r.json()["error"]["code"]), (403, "PINGME_NOT_FRIENDS"))

# 3. Cannot send friend request to member of a different gym
r = client.post("/v1/me/pingme/friends/request", headers=HA, json={"member_id": MC})
expect("cannot friend member of another gym -> 403 PINGME_WRONG_GYM", (r.status_code, r.json()["error"]["code"]), (403, "PINGME_WRONG_GYM"))

# 4. A sends friend request to B -> B sees incoming request -> B accepts -> 1-to-1 chat unlocked
fr = client.post("/v1/me/pingme/friends/request", headers=HA, json={"member_id": MB})
expect("A sends friend request -> 201 outgoing_pending", (fr.status_code, fr.json()["status"]), (201, "outgoing_pending"))
req_id = fr.json()["request_id"]

reqsB = client.get("/v1/me/pingme/friends/requests", headers=HB).json()
expect("B sees 1 incoming request from A", [x["request_id"] for x in reqsB["incoming"]], [req_id])
expect("no phone numbers in friend requests", "98490" in json.dumps(reqsB), False)

acc = client.post(f"/v1/me/pingme/friends/requests/{req_id}/accept", headers=HB)
expect("B accepts -> 200 friends + thread", (acc.status_code, acc.json()["status"], acc.json()["thread"]["can_send"]), (200, "friends", True))
tid = acc.json()["thread"]["id"]

# 5. Live 1-to-1 messaging over REST + WebSocket (even without check-in!)
with client.websocket_connect(f"/v1/me/pingme/ws?token={tokB}") as wsB:
    expect("wsB connected", wsB.receive_json()["type"], "connected")
    m1 = client.post(f"/v1/me/pingme/threads/{tid}/messages", headers=HA, json={"body": "Hey Bharat! Training at 7?", "client_id": "c1"})
    expect("A sends message -> 201", m1.status_code, 201)
    ev = wsB.receive_json()
    expect("B receives message.new via WS", (ev["type"], ev["message"]["body"], ev["message"]["is_mine"]), ("message.new", "Hey Bharat! Training at 7?", False))

# 6. Unread + mark read
expect("B has 1 unread", client.get("/v1/me/pingme/status", headers=HB).json()["unread_count"], 1)
expect("B marks read -> 204", client.post(f"/v1/me/pingme/threads/{tid}/read", headers=HB).status_code, 204)
expect("B unread now 0", client.get("/v1/me/pingme/status", headers=HB).json()["unread_count"], 0)

# 7. Unfriend locks chat (read-only) while keeping history readable
expect("A unfriends B -> 204", client.delete(f"/v1/me/pingme/friends/{MB}", headers=HA).status_code, 204)
r = client.post(f"/v1/me/pingme/threads/{tid}/messages", headers=HB, json={"body": "Hello?"})
expect("after unfriend: send blocked -> 403 PINGME_NOT_FRIENDS", (r.status_code, r.json()["error"]["code"]), (403, "PINGME_NOT_FRIENDS"))
hist = client.get(f"/v1/me/pingme/threads/{tid}/messages", headers=HB).json()
expect("after unfriend: history readable, can_send=False", (hist["thread"]["can_send"], hist["thread"]["lock_reason"], len(hist["messages"])), (False, "not_friends", 1))

# 8. Mutual request auto-accepts!
r1 = client.post("/v1/me/pingme/friends/request", headers=HA, json={"member_id": MB}).json()
r2 = client.post("/v1/me/pingme/friends/request", headers=HB, json={"member_id": MA}).json()
expect("mutual request auto-accepts to friends", (r1["status"], r2["status"]), ("outgoing_pending", "friends"))

# 9. Block hides peer & locks chat
expect("A blocks B -> 201", client.post("/v1/me/pingme/blocks", headers=HA, json={"member_id": MB}).status_code, 201)
expect("blocked B gone from A people", client.get("/v1/me/pingme/people", headers=HA).json()["total"], 0)
expect("blocked send -> 403 PINGME_BLOCKED", client.post(f"/v1/me/pingme/threads/{tid}/messages", headers=HB, json={"body": "yo"}).json()["error"]["code"], "PINGME_BLOCKED")

print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
