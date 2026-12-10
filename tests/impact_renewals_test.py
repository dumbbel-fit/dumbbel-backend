"""Console raw rows for “Renewed after a WhatsApp reminder”: one row per membership, and they add up to the tile.

Runs against the TEST database directly (no server, nothing sent).
    DATABASE_URL=...dumbbel_test python tests/impact_renewals_test.py"""
import os
import sys
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sqlalchemy import select  # noqa: E402

from app.db import engine, session_scope  # noqa: E402
from app.models import Gym, GymMember, Membership, Payment, RenewalToken, User, WaMessage  # noqa: E402
from app.routers import insights as I  # noqa: E402
from app.utils import today_in, utcnow, uuid7  # noqa: E402

assert "test" in engine.url.database, "refusing to run outside a test database"
fails = []


def expect(name, got, want):
    ok = got == want
    print(("OK  " if ok else "FAIL"), name, "" if ok else f"got {got!r} want {want!r}")
    if not ok:
        fails.append(name)


tag = uuid7()[-8:]
digits = tag.translate(str.maketrans("abcdef", "123456"))
now = utcnow().replace(tzinfo=None)
with session_scope() as db:
    owner = User(phone=f"+9193{digits[:8]}", name="Owner")
    db.add(owner); db.flush()
    for i in range(46656):
        cp = "".join("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"[(hash(tag) + i) // 36 ** k % 36] for k in range(3))
        if not db.scalar(select(Gym.id).where(Gym.code_prefix == cp)):
            break
    gym = Gym(name=f"Impact Rows {tag}", code_prefix=cp, owner_user_id=owner.id, status="active", is_test=False)
    db.add(gym); db.flush()
    GID, today = gym.id, today_in(gym.timezone)
    M = {}

    def member(key, n):
        u = User(phone=f"+9192{n:02d}{digits[:6]}", name=key)
        db.add(u); db.flush()
        gm = GymMember(gym_id=GID, user_id=u.id, member_code=f"{tag}{n}", display_name=key, joined_on=today - timedelta(days=90), status="active")
        db.add(gm); db.flush()
        old = Membership(gym_id=GID, member_id=gm.id, plan_name="Monthly", price_paise=150000,
                         start_date=today - timedelta(days=40), end_date=today - timedelta(days=10), created_at=now - timedelta(days=40))
        db.add(old); db.flush()
        M[key] = gm.id

    def msg(key, event, days_ago, status="read", trigger="auto"):
        w = WaMessage(id=uuid7(), gym_id=GID, member_id=M[key], event=event, status=status, phone="x", body="x",
                      category="UTILITY", template_key=event, trigger=trigger, created_at=now - timedelta(days=days_ago))
        db.add(w); db.flush()
        return w

    def renew(key, days_ago, price=150000, paid=None, source="manual"):
        ms = Membership(gym_id=GID, member_id=M[key], plan_name="Monthly", price_paise=price, source=source,
                        start_date=today, end_date=today + timedelta(days=30), created_at=now - timedelta(days=days_ago))
        db.add(ms); db.flush()
        if paid:
            db.add(Payment(gym_id=GID, member_id=M[key], membership_id=ms.id, amount_paise=paid, method="cash", status="recorded", receipt_no=f"T{uuid7()[-10:]}",
                           paid_at=now - timedelta(days=days_ago)))
        return ms

    for i, k in enumerate(["asha", "bala", "chitra", "deva", "esha"]):
        member(k, i)
    msg("asha", "expiry_reminder", 6); msg("asha", "expired", 3)      # two messages → one row, against the closer one
    renew("asha", 2, paid=150000)
    msg("bala", "expiry_reminder", 5, trigger="manual")
    ms = renew("bala", 4, price=400000, paid=200000)                   # paid half
    db.add(RenewalToken(gym_id=GID, member_id=M["bala"], token_hash=uuid7(), expires_at=now + timedelta(days=5),
                        used_at=now - timedelta(days=4), result_membership_id=ms.id))
    msg("chitra", "away_nudge", 10); renew("chitra", 1)                 # 9 days later: counts
    msg("deva", "expiry_reminder", 25); renew("deva", 5)                # 20 days later: too late, not counted
    msg("esha", "expiry_reminder", 6, status="failed"); renew("esha", 2)  # message never went: not counted

with session_scope() as db:
    out = I.build_impact_renewals(db, "30d", GID)
    tile = next((g for g in I.build_impact(db, "30d")["whatsapp"]["gyms"] if g["gym_id"] == GID), {})
    allrows = I.build_impact_renewals(db, "30d", None)

by = {r["member"]: r for r in out["rows"]}
expect("3 memberships listed (late and failed left out)", sorted(by), ["asha", "bala", "chitra"])
expect("rows match the tile's count", out["count"], tile.get("after_reminder"))
expect("rows match the tile's ₹", out["value_paise"], tile.get("after_reminder_paise"))
expect("two messages → listed once, against the closer one", by["asha"]["message"], "Plan ended")
expect("days after the message", by["asha"]["days_after"], 1.0)
expect("paid so far", (by["bala"]["paid_paise"], by["bala"]["value_paise"]), (200000, 400000))
expect("renewal link spotted", (by["bala"]["via_link"], by["bala"]["how"]), (True, "Renewal link in the message"))
expect("sent by staff", by["bala"]["sent_by"], "Staff (by hand)")
expect("away nudge listed", by["chitra"]["message"], "Haven't visited")
expect("a renewal, not a first plan", by["chitra"]["kind"], "Renewal")
expect("phone is masked", "xxxx" in by["asha"]["phone"] and len(by["asha"]["phone"].replace(" ", "")) < 16, True)
expect("all-gyms list includes this gym's rows", sum(1 for r in allrows["rows"] if r["gym_id"] == GID), 3)

with session_scope() as db:
    db.get(Gym, GID).is_test = True
with session_scope() as db:
    test_rows = I.build_impact_renewals(db, "30d", None)
expect("test gyms are left out of the all-gyms list", sum(1 for r in test_rows["rows"] if r["gym_id"] == GID), 0)

print("FAILS:", fails or "none")
sys.exit(1 if fails else 0)
