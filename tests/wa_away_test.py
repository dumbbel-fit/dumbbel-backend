"""“Haven't visited in 14 days”: a few a day, longest away first, once per absence, never to members who never came.

Runs the real daily automation against the TEST database with the WhatsApp gateway replaced by a fake, so nothing is sent.
    DATABASE_URL=...dumbbel_test EVOLUTION_API_URL=http://fake EVOLUTION_API_KEY=x python tests/wa_away_test.py"""
import os
import sys
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("EVOLUTION_API_URL", "http://fake")
os.environ.setdefault("EVOLUTION_API_KEY", "x")
from sqlalchemy import select  # noqa: E402

from app.config import settings  # noqa: E402
from app.db import engine, session_scope  # noqa: E402
from app.models import Gym, GymMember, GymWhatsApp, Membership, User, WaMessage  # noqa: E402
from app.services import whatsapp as wa  # noqa: E402
from app.services.away import away_schedule  # noqa: E402
from app.utils import today_in, utcnow, uuid7  # noqa: E402

assert "test" in engine.url.database, "refusing to run outside a test database"
fails = []


def expect(name, got, want):
    ok = got == want
    print(("OK  " if ok else "FAIL"), name, "" if ok else f"got {got!r} want {want!r}")
    if not ok:
        fails.append(name)


wa.evo = lambda method, path, **kw: {"key": {"id": "fake-" + uuid7()}}
settings.wa_web_quiet_start, settings.wa_web_quiet_end = 24, 0
from app.services import jobs  # noqa: E402
jobs.enqueue = lambda *a, **k: None

tag = uuid7()[-8:]
digits = tag.translate(str.maketrans("abcdef", "123456"))
now = utcnow()
with session_scope() as db:
    owner = User(phone=f"+9195{digits[:8]}", name="Owner")
    db.add(owner); db.flush()
    for i in range(46656):
        cp = "".join("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"[(hash(tag) + i) // 36 ** k % 36] for k in range(3))
        if not db.scalar(select(Gym.id).where(Gym.code_prefix == cp)):
            break
    gym = Gym(name=f"Away Test {tag}", code_prefix=cp, owner_user_id=owner.id, status="active", is_test=True)
    db.add(gym); db.flush()
    GID, today = gym.id, today_in(gym.timezone)
    ids = {}

    def member(key, n, last_days, ends_in=60):
        u = User(phone=f"+9194{n:02d}{digits[:6]}", name=key)
        db.add(u); db.flush()
        gm = GymMember(gym_id=GID, user_id=u.id, member_code=f"{tag}{n}", display_name=key, joined_on=today - timedelta(days=200),
                       status="active", created_at=now - timedelta(days=200),
                       last_checkin_at=None if last_days is None else now - timedelta(days=last_days))
        db.add(gm); db.flush()
        db.add(Membership(gym_id=GID, member_id=gm.id, plan_name="Quarterly", price_paise=300000,
                          start_date=today - timedelta(days=30), end_date=today + timedelta(days=ends_in)))
        ids[key] = gm.id
    for i in range(12):
        member(f"away{i}", i, 15 + i)          # away 15..26 days
    for i in range(6):
        member(f"regular{i}", 20 + i, 1)       # came yesterday
    member("never", 30, None)                  # never scanned in
    member("ending", 31, 20, ends_in=3)        # expiry reminder handles this one
    db.add(GymWhatsApp(gym_id=GID, provider="web", instance_name=wa.instance_name(GID), status="connected",
                       connected_at=now, consent_confirmed_at=now,
                       settings={**wa.DEFAULT_SETTINGS, "away_per_day": 20,  # ignored: the count is fixed at 5
                                 "automations": {**wa.DEFAULT_SETTINGS["automations"], "away_nudge": True}}))
    wa.ensure_templates(db, GID)


def nudged():
    with session_scope() as db:
        return [m.member_id for m in db.scalars(select(WaMessage).where(WaMessage.gym_id == GID, WaMessage.event == "away_nudge"))]


def sched():
    with session_scope() as db:
        g = db.get(Gym, GID)
        cfg = wa.get_config(db, GID)
        return away_schedule(db, g, cfg, wa.wa_settings(cfg))


s = sched()
expect("12 away members are in line (never-came and ending-soon left out)", s["total"], 12)
expect("5 a day → 3 days", s["days_needed"], 3)
expect("longest away goes first", s["rows"][0]["member_id"], ids["away11"])
expect("never-came not listed", ids["never"] in {r["member_id"] for r in s["rows"]}, False)
expect("ending-soon not listed", ids["ending"] in {r["member_id"] for r in s["rows"]}, False)

wa.run_expiry_automation(force=True)
first = nudged()
expect("day 1: only 5 messages", len(first), 5)
expect("day 1: the 5 longest away", set(first), {ids[f"away{i}"] for i in range(7, 12)})
wa.run_expiry_automation(force=True)
expect("running again the same day adds nothing", len(nudged()), 5)
s = sched()
expect("schedule shows the 5 as today's", sum(1 for r in s["rows"] if r["status"] in ("sending", "sent_today")), 5)
expect("7 still waiting", s["total"], 7)

# a nudged member comes back, then stays away again for 14+ days → a new absence, nudged again later
with session_scope() as db:
    db.get(GymMember, ids["away11"]).last_checkin_at = now - timedelta(days=1)
s = sched()
expect("member who came back isn't listed", ids["away11"] in {r["member_id"] for r in s["rows"]}, False)
with session_scope() as db:
    db.get(GymMember, ids["away10"]).last_checkin_at = now - timedelta(days=14, hours=1)   # back on the 10th day... and away again
with session_scope() as db:
    for m in db.scalars(select(WaMessage).where(WaMessage.gym_id == GID, WaMessage.member_id == ids["away10"])):
        m.created_at = now - timedelta(days=20)   # their nudge was for the earlier absence
s = sched()
expect("a new absence after coming back is nudged again", ids["away10"] in {r["member_id"] for r in s["rows"]}, True)

# a gym that rarely scans check-ins → paused, nobody is messaged
with session_scope() as db:
    for gm in db.scalars(select(GymMember).where(GymMember.gym_id == GID)):
        gm.last_checkin_at = now - timedelta(days=60) if gm.last_checkin_at else None
s = sched()
expect("rarely-scanning gym is paused", bool(s["paused_reason"]), True)

# leave nothing behind for other tests: cancel this gym's outbox and unlink it
with session_scope() as db:
    for m in db.scalars(select(WaMessage).where(WaMessage.gym_id == GID, WaMessage.status.in_(("queued", "sending")))):
        m.status = "cancelled"
    db.get(GymWhatsApp, GID).status = "disconnected"

print("FAILS:", fails or "none")
sys.exit(1 if fails else 0)
