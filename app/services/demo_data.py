"""Demo data for TEST gyms only: realistic members, plans, memberships in every state, payments (paid, part-paid,
paid in advance), freezes, check-ins over the last 10 weeks, personal training, notes, member-app health data.

Safety:
- Only gyms marked as test (gyms.is_test) — checked by the caller and again here.
- Demo members' phone numbers start with +91 5. The app refuses those for sign-up, login and adding members, so a demo
  member can never be a real person, and removal finds demo rows by that prefix alone.
- WhatsApp is switched off for every demo member (wa_opted_out_at), so reminders and broadcasts never go to them.
  They have no app login or device, so no push either.
- Nothing that existed before is changed, except the gym's member / receipt counters moving forward."""
import random
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, func, select, text
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import (Checkin, Gym, GymMember, GymStaff, MemberNote, Membership, MembershipFreeze, Payment, Plan,
                        StepDay, User)
from app.services.core import next_member_code, next_receipt_no
from app.services.rules import streaks
from app.utils import utcnow, uuid7

DEMO_PHONE = "+915"          # +91 5… is not a valid Indian mobile: the app never accepts it from a person
PLAN_TAG = "Demo data"       # description of plans this module creates (only when the gym has none)

MALE = ["Arjun", "Rahul", "Vikram", "Karthik", "Sai", "Rohit", "Aditya", "Naveen", "Suresh", "Manoj", "Harsha",
        "Pranav", "Kiran", "Ravi", "Varun", "Abhishek", "Teja", "Nikhil", "Sandeep", "Ajay", "Mahesh", "Srinivas",
        "Akhil", "Charan", "Deepak", "Gautam", "Imran", "Farhan", "Rakesh", "Vamsi"]
FEMALE = ["Ananya", "Priya", "Sneha", "Divya", "Kavya", "Meghana", "Lakshmi", "Swathi", "Pooja", "Harika", "Bhavana",
          "Sravani", "Keerthi", "Nisha", "Ayesha", "Ritu", "Sahithi", "Deepika", "Anjali", "Tejaswi", "Mounika",
          "Sana", "Varsha", "Neha"]
LAST = ["Reddy", "Rao", "Sharma", "Kumar", "Naidu", "Varma", "Iyer", "Patel", "Gupta", "Chowdary", "Goud", "Shetty",
        "Khan", "Nair", "Menon", "Pillai", "Yadav", "Singh", "Das", "Joshi"]
NOTES = ["Knee injury last year. Avoid heavy squats.", "Prefers the morning batch.", "Asked about a diet plan.",
         "Wants to lose 8 kg before March.", "Comes with a friend; ask about a couple plan.",
         "Lower back pain. Check form on deadlifts.", "Interested in personal training.",
         "Paid part now; rest promised next week.", "Travelling for work in January."]
TRAINERS = ["Coach Ravi", "Coach Sameer", "Coach Divya"]
DEFAULT_PLANS = [("Monthly", 30, 150000), ("Quarterly", 90, 400000), ("Half-yearly", 180, 700000), ("Yearly", 365, 1200000)]

# share of members per situation (current membership)
SCENARIOS = [("active", 34), ("new", 8), ("due", 12), ("expiring", 12), ("expired", 14), ("lapsed", 6), ("frozen", 5),
             ("cancelled", 4), ("upcoming", 4), ("no_plan", 3)]


def demo_member_ids(db: Session, gym_id: str) -> list[str]:
    return list(db.scalars(select(GymMember.id).join(User, User.id == GymMember.user_id).where(
        GymMember.gym_id == gym_id, User.phone.like(DEMO_PHONE + "%"))))


def summary(db: Session, gym: Gym) -> dict:
    ids = demo_member_ids(db, gym.id)
    cnt = lambda model, col: db.scalar(select(func.count()).select_from(model).where(col.in_(ids))) if ids else 0  # noqa: E731
    return {"gym_id": gym.id, "is_test": bool(gym.is_test), "members": len(ids),
            "memberships": cnt(Membership, Membership.member_id), "payments": cnt(Payment, Payment.member_id),
            "checkins": cnt(Checkin, Checkin.member_id)}


def _phone(db: Session, rnd: random.Random) -> str:
    while True:
        p = f"{DEMO_PHONE}{rnd.randint(0, 999_999_999):09d}"
        if not db.scalar(select(User.id).where(User.phone == p)):
            return p


def _plans(db: Session, gym: Gym) -> list[Plan]:
    plans = list(db.scalars(select(Plan).where(Plan.gym_id == gym.id, Plan.active.is_(True))
                            .order_by(Plan.duration_days)))
    if plans:
        return plans
    for i, (name, days, price) in enumerate(DEFAULT_PLANS):
        db.add(Plan(gym_id=gym.id, name=name, duration_days=days, price_paise=price, sort_order=i,
                    description=PLAN_TAG, gst_rate=18, gst_mode="inclusive"))
    db.flush()
    return list(db.scalars(select(Plan).where(Plan.gym_id == gym.id, Plan.active.is_(True)).order_by(Plan.duration_days)))


def seed(db: Session, gym: Gym, by: User, members: int = 80, seed_no: int | None = None) -> dict:
    if not gym.is_test:
        raise ApiError(409, "NOT_TEST_GYM", "Demo data can only be added to a gym marked as a test gym.")
    if demo_member_ids(db, gym.id):
        raise ApiError(409, "DEMO_EXISTS", "This gym already has demo data. Remove it first to add a fresh set.")
    rnd = random.Random(seed_no)
    tz = ZoneInfo(gym.timezone or "Asia/Kolkata")
    now = utcnow()
    today = now.astimezone(tz).date()
    owner_id = db.scalar(select(GymStaff.user_id).where(GymStaff.gym_id == gym.id, GymStaff.role == "owner")) or by.id
    plans = _plans(db, gym)
    price = lambda p: p.offer_price_paise or p.price_paise  # noqa: E731
    at = lambda d, h, m=0: datetime.combine(d, time(h, m), tz).astimezone(timezone.utc)  # noqa: E731
    total_w = sum(w for _, w in SCENARIOS)
    plan_mix = [sc for sc, w in SCENARIOS for _ in range(max(1, round(members * w / total_w)))]
    plan_mix = (plan_mix + ["active"] * members)[:members]  # exact shares, then shuffled
    rnd.shuffle(plan_mix)
    pays, counts = [], defaultdict(int)

    def pay(gm, ms, amount, d, method=None):
        method = method or rnd.choices(["upi", "cash", "card"], [55, 40, 5])[0]
        pays.append(dict(gym_id=gym.id, member_id=gm.id, membership_id=ms.id if ms else None, amount_paise=amount,
                         method=method, reference=str(rnd.randint(10**11, 10**12 - 1)) if method == "upi" else None,
                         paid_at=at(min(d, today), rnd.randint(7, 20), rnd.choice([0, 15, 30, 45])), source="manual",
                         recorded_by=owner_id, status="recorded"))

    for i in range(members):
        scen = plan_mix[i]
        female = rnd.random() < 0.42
        first = rnd.choice(FEMALE if female else MALE)
        name = f"{first} {rnd.choice(LAST)}"
        age = rnd.randint(18, 52)
        dob = date(today.year - age, rnd.randint(1, 12), rnd.randint(1, 28))
        if i < 3:  # a few birthdays this week
            bd = today + timedelta(days=i * 2)
            dob = date(today.year - age, bd.month, min(bd.day, 28))
        h = rnd.randint(150, 168) if female else rnd.randint(162, 186)
        bmi = rnd.choice([17.5, 20, 21.5, 22.5, 24, 26, 28, 31])
        prof = {"height_cm": float(h), "weight_kg": round(bmi * (h / 100) ** 2, 1),
                "step_goal": rnd.choice([6000, 8000, 8000, 10000])} if rnd.random() < 0.65 else None
        joined = today - timedelta(days=rnd.randint(20, 420))
        u = User(phone=_phone(db, rnd), name=name, gender="female" if female else "male", dob=dob,
                 weekly_goal=rnd.choice([3, 4, 4, 5, 6]), fitness_profile=prof, created_at=at(joined, 10))
        db.add(u)
        db.flush()
        on_app = rnd.random() < 0.45
        if on_app:
            u.first_login_at = u.last_login_at = at(joined + timedelta(days=rnd.randint(0, 10)), 19)
        gm = GymMember(gym_id=gym.id, user_id=u.id, member_code=next_member_code(db, gym.id), display_name=name,
                       source="manual", joined_on=joined, wa_opted_out_at=now, wa_opt_source="staff", created_at=at(joined, 10),
                       claimed_at=at(joined + timedelta(days=rnd.randint(0, 10)), 19) if on_app else None)
        if rnd.random() < 0.12:
            gm.pt_enabled, gm.pt_trainer, gm.pt_fee_paise = True, rnd.choice(TRAINERS), rnd.choice([300000, 500000, 600000])
        db.add(gm)
        db.flush()
        counts[scen] += 1
        if scen == "no_plan":
            continue

        # current membership
        plan = rnd.choices(plans, [6, 3, 2, 1][:len(plans)] + [1] * max(0, len(plans) - 4))[0]
        dur = plan.duration_days
        if scen == "new":  # joined this month
            joined = gm.joined_on = today - timedelta(days=rnd.randint(0, min(20, today.day - 1)))
            gm.created_at = u.created_at = at(joined, 10)
            end = joined + timedelta(days=dur - 1)
        elif scen == "expiring":
            end = today + timedelta(days=rnd.randint(0, 6))
        elif scen == "expired":
            end = today - timedelta(days=rnd.randint(1, 20))
        elif scen == "lapsed":
            end = today - timedelta(days=rnd.randint(25, 90))
        elif scen == "upcoming":
            end = today + timedelta(days=rnd.randint(2, 10)) + timedelta(days=dur - 1)
        else:
            end = today + timedelta(days=rnd.randint(8, max(9, dur - 2)))
        start = end - timedelta(days=dur - 1)
        if start < joined and scen != "upcoming":
            joined = gm.joined_on = start
            gm.created_at = u.created_at = at(joined, 10)
        cur = Membership(gym_id=gym.id, member_id=gm.id, plan_id=plan.id, plan_name=plan.name, price_paise=price(plan),
                         start_date=start, end_date=end, state="scheduled" if scen == "upcoming" else "active",
                         source="manual", created_by=owner_id,
                         created_at=at(min(start, today) if scen != "upcoming" else today - timedelta(days=1), 10))
        if scen == "cancelled":
            cur.state, cur.cancelled_at, cur.cancel_reason = "cancelled", at(today - timedelta(days=rnd.randint(1, 15)), 11), rnd.choice(
                ["Moving to another city", "Medical reasons", "Joined a gym closer to work"])
        db.add(cur)
        db.flush()

        # earlier memberships back to the join date (renewals, all paid)
        chain, s = [], start
        while True:
            p2 = rnd.choice(plans[:2]) if len(plans) > 1 else plans[0]
            e2 = s - timedelta(days=rnd.choice([1, 1, 1, 3, 8]))
            s2 = e2 - timedelta(days=p2.duration_days - 1)
            if s2 < joined - timedelta(days=5):
                break
            ms2 = Membership(gym_id=gym.id, member_id=gm.id, plan_id=p2.id, plan_name=p2.name, price_paise=price(p2),
                             start_date=s2, end_date=e2, state="active", source="manual", created_by=owner_id,
                             created_at=at(s2, 10))
            db.add(ms2)
            chain.append(ms2)
            s = s2
        db.flush()
        for ms2 in chain:
            pay(gm, ms2, ms2.price_paise, ms2.start_date)

        # paying for the current one
        if scen == "due":
            pay(gm, cur, int(cur.price_paise * rnd.choice([0.4, 0.5, 0.6]) // 100 * 100), start)
        elif scen == "upcoming":
            pay(gm, cur, cur.price_paise, today - timedelta(days=rnd.randint(0, 2)))
        elif scen != "cancelled" or rnd.random() < 0.5:
            pay(gm, cur, cur.price_paise, start)
        if scen == "active" and rnd.random() < 0.12:  # paid in advance for the next renewal
            pay(gm, None, rnd.choice([50000, 100000, 150000]), today - timedelta(days=rnd.randint(1, 20)), "upi")
        if scen == "frozen":
            fs = today - timedelta(days=rnd.randint(1, 6))
            days = rnd.choice([10, 15, 20])
            db.add(MembershipFreeze(membership_id=cur.id, from_date=fs, to_date=fs + timedelta(days=days - 1), days=days,
                                    reason=rnd.choice(["travel", "medical", "other"]), created_by=owner_id,
                                    created_at=at(fs, 9)))
            cur.end_date, cur.state = cur.end_date + timedelta(days=days), "frozen"
        if rnd.random() < 0.18:
            db.add(MemberNote(gym_id=gym.id, member_id=gm.id, author_id=owner_id, body=rnd.choice(NOTES)))

        # check-ins over the last 10 weeks, only while the plan ran
        habit = rnd.choices(["regular", "steady", "casual", "fading"], [25, 40, 20, 15])[0]
        per_week = {"regular": 5.5, "steady": 3.5, "casual": 1.5, "fading": 3.5}[habit]
        slot = rnd.choices(["morning", "evening", "midday"], [55, 40, 5])[0]
        stop = today - timedelta(days=rnd.randint(15, 30)) if habit == "fading" else today
        periods = [(m.start_date, m.end_date) for m in chain] + [(cur.start_date, cur.end_date)]
        if scen == "frozen":
            periods[-1] = (cur.start_date, fs - timedelta(days=1))
        if scen == "cancelled":
            periods[-1] = (cur.start_date, cur.cancelled_at.astimezone(tz).date())
        days_in = []
        d = max(today - timedelta(days=70), joined)
        while d <= min(stop, today):
            if any(a <= d <= b for a, b in periods) and rnd.random() < per_week / 7 * (0.6 if d.weekday() == 6 else 1.05):
                days_in.append(d)
            d += timedelta(days=1)
        last = None
        for d in days_in:
            hh = {"morning": rnd.randint(5, 8), "evening": rnd.randint(17, 20), "midday": rnd.randint(11, 15)}[slot]
            t = at(d, hh, rnd.randint(0, 59))
            if t > now:
                continue
            method = rnd.choices(["self", "qr", "manual"], [60, 30, 10])[0]
            db.add(Checkin(gym_id=gym.id, member_id=gm.id, membership_id=cur.id if d >= cur.start_date else None,
                           at=t, local_date=d, method=method, result="success",
                           staff_user_id=owner_id if method != "self" else None,
                           distance_m=rnd.randint(5, 60) if method == "self" else None, created_at=t))
            last = t
        if scen in ("expired", "lapsed") and rnd.random() < 0.5:  # tried to come in after the plan ended
            d = cur.end_date + timedelta(days=rnd.randint(1, 4))
            if d <= today and at(d, 7) < now:
                db.add(Checkin(gym_id=gym.id, member_id=gm.id, membership_id=cur.id, at=at(d, 7, 10), local_date=d,
                               method="self", result="expired", distance_m=12))
        gm.last_checkin_at = last
        _, best = streaks(sorted(set(days_in)), today)
        gm.best_streak = best
        # member-app steps for members on the app
        if on_app:
            for k in range(7):
                db.add(StepDay(user_id=u.id, day=today - timedelta(days=k), source="android",
                               steps=rnd.randint(2500, 12000) if k else rnd.randint(1200, 7000),
                               calories=None, distance_m=None))

    # receipts in date order, numbered like real ones
    for p in sorted(pays, key=lambda x: x["paid_at"]):
        db.add(Payment(id=uuid7(), receipt_no=next_receipt_no(db, gym.id, p["paid_at"]), created_at=p["paid_at"], **p))
        db.flush()  # the counter is re-read from the database for each receipt
    db.flush()
    out = summary(db, gym)
    out["by_situation"] = dict(counts)
    return out


def remove(db: Session, gym: Gym) -> dict:
    """Delete every demo member of this gym and everything that hangs off them. Real members are never touched."""
    if not gym.is_test:
        raise ApiError(409, "NOT_TEST_GYM", "Demo data lives only in test gyms.")
    mids = demo_member_ids(db, gym.id)
    if not mids:
        return {"removed_members": 0}
    uids = list(db.scalars(select(GymMember.user_id).where(GymMember.id.in_(mids))))
    msids = list(db.scalars(select(Membership.id).where(Membership.member_id.in_(mids))))
    schema = db.execute(text("SELECT DATABASE()")).scalar()
    cols = defaultdict(set)
    for t, c in db.execute(text("SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=:s "
                                "AND COLUMN_NAME IN ('member_id','membership_id','user_id')"), {"s": schema}):
        cols[c].add(t)

    def wipe(table, col, ids):
        n = 0
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            n += db.execute(text(f"DELETE FROM `{table}` WHERE `{col}` IN :ids").bindparams(
                bindparam("ids", expanding=True)), {"ids": chunk}).rowcount
        return n

    deleted = defaultdict(int)
    # children of memberships, then of members (not the two parent tables yet)
    for t in sorted(cols["membership_id"] - {"memberships"}):
        if t in cols["member_id"]:
            continue
        deleted[t] += wipe(t, "membership_id", msids)
    for t in sorted(cols["member_id"] - {"gym_members", "memberships"}):
        deleted[t] += wipe(t, "member_id", mids)
    deleted["memberships"] += wipe("memberships", "member_id", mids)
    deleted["gym_members"] += wipe("gym_members", "id", mids)
    # demo users: only ones that belong to nothing else now (always true: +91 5 numbers can't join anything)
    left = set(db.scalars(select(GymMember.user_id).where(GymMember.user_id.in_(uids)))) | \
        set(db.scalars(select(GymStaff.user_id).where(GymStaff.user_id.in_(uids))))
    uids = [u for u in uids if u not in left]
    for t in sorted(cols["user_id"] - {"users", "gym_members", "gym_staff"}):
        deleted[t] += wipe(t, "user_id", uids)
    deleted["users"] += wipe("users", "id", uids)
    # plans this module created, if nothing real uses them
    for p in db.scalars(select(Plan).where(Plan.gym_id == gym.id, Plan.description == PLAN_TAG)).all():
        if not db.scalar(select(Membership.id).where(Membership.plan_id == p.id).limit(1)):
            db.delete(p)
            deleted["plans"] += 1
    db.flush()
    return {"removed_members": len(mids), "rows": {k: v for k, v in deleted.items() if v}}
