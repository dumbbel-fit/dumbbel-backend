"""Member health on Home: BMI from height and weight, today's steps, distance and calories burned.

Steps are counted on the member's phone. The native app reads Android Health Connect / Apple HealthKit (steps, active
calories, distance, all day, even with the app closed); the web app counts steps with the motion sensor while it is
open. Either way the phone POSTs the day's running totals to /me/steps and we keep the highest numbers for that day.
Calories and distance from the phone are used as they are; without them we estimate from steps, height and weight."""
import datetime as dt
from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert as my_insert
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.db import get_db
from app.deps import current_user
from app.errors import validation
from app.models import StepDay, User
from app.responses import DocRoute, ERRORS
from app.utils import today_in, utcnow, uuid7

router = APIRouter(prefix="/me", tags=["Member health"], route_class=DocRoute, responses=ERRORS)
IST = "Asia/Kolkata"
STEP_GOAL = 8000
MAX_STEPS = 100_000  # in one day; anything above is a sensor glitch
DEFAULT_WEIGHT, DEFAULT_HEIGHT = 65.0, 165.0

# Indian guidelines (Misra et al. 2009, used by ICMR): lower cut-offs than WHO because South Asians carry more
# health risk at the same BMI.
BMI_BANDS = [  # (upper bound, key, label, what to say)
    (18.5, "underweight", "Underweight", "You're below a healthy weight. Eat a little more protein and train for strength."),
    (23.0, "healthy", "Healthy", "You're in the healthy range. Keep it up."),
    (25.0, "overweight", "Overweight", "You're slightly above a healthy weight. Walking more and regular workouts will help."),
    (999, "obese", "Obese", "Your weight is putting extra load on your health. Small daily steps add up; your trainer can help plan it."),
]
HEALTHY = (18.5, 22.9)


def bmi_info(height_cm, weight_kg) -> dict | None:
    if not height_cm or not weight_kg:
        return None
    m = float(height_cm) / 100
    bmi = round(float(weight_kg) / (m * m), 1)
    up, key, label, say = next(b for b in BMI_BANDS if bmi < b[0])
    lo, hi = round(HEALTHY[0] * m * m, 1), round(HEALTHY[1] * m * m, 1)
    w = float(weight_kg)
    to_go = round(lo - w, 1) if w < lo else round(w - hi, 1) if w > hi else 0
    return {"bmi": bmi, "category": key, "label": label, "message": say,
            "healthy_weight_kg": [lo, hi], "kg_to_healthy": to_go,
            "bands": [{"key": k, "label": l, "below": u if u < 999 else None} for u, k, l, _ in BMI_BANDS],
            "standard": "Indian (Asian) BMI guidelines"}


def activity(steps: int, height_cm, weight_kg) -> dict:
    """Walking estimates. Stride ≈ 41.4% of height; walking burns about 0.6 kcal per kg per km; ~100 steps a
    minute while walking."""
    est = not (height_cm and weight_kg)
    stride_m = float(height_cm or DEFAULT_HEIGHT) * 0.00414
    km = steps * stride_m / 1000
    kcal = km * float(weight_kg or DEFAULT_WEIGHT) * 0.6
    return {"distance_km": round(km, 2), "calories": round(kcal), "active_min": round(steps / 100),
            "estimated": est}


def _measured(est: dict, row) -> dict:
    """Use the phone's own calories / distance when it sent them (Health Connect, HealthKit)."""
    out = {**est, "source": row.source if row else None, "calories_from": "estimate", "distance_from": "estimate"}
    if row is not None and row.calories is not None:
        out.update(calories=int(row.calories), calories_from="phone", estimated=False)
    if row is not None and row.distance_m is not None:
        out.update(distance_km=round(row.distance_m / 1000, 2), distance_from="phone")
    return out


def _profile(user: User) -> dict:
    return dict(user.fitness_profile or {})


def _today(user: User) -> date:  # noqa: ARG001  (members are in India; one timezone for steps)
    return today_in(IST)


def _summary(db: Session, user: User) -> dict:
    p = _profile(user)
    today = _today(user)
    start = today - timedelta(days=6)
    full = {r.day: r for r in db.scalars(select(StepDay).where(
        StepDay.user_id == user.id, StepDay.day >= start, StepDay.day <= today))}
    rows = {d: r.steps for d, r in full.items()}
    goal = int(p.get("step_goal") or STEP_GOAL)
    steps = int(rows.get(today, 0))
    t = full.get(today)
    week = [{"date": (start + timedelta(days=i)).isoformat(), "steps": int(rows.get(start + timedelta(days=i), 0))}
            for i in range(7)]
    return {
        "body": {"height_cm": p.get("height_cm"), "weight_kg": p.get("weight_kg"),
                 **(bmi_info(p.get("height_cm"), p.get("weight_kg")) or {"bmi": None})},
        "today": {"date": today.isoformat(), "steps": steps, "goal": goal,
                  "progress": round(min(1.0, steps / goal), 3) if goal else 0,
                  **_measured(activity(steps, p.get("height_cm"), p.get("weight_kg")), t)},
        "week": week,
        "week_avg": round(sum(w["steps"] for w in week) / 7),
    }


@router.get("/health", summary="My BMI, today's steps, distance and calories, and the last 7 days of steps",
            description="`body.bmi` is null until height and weight are set (PATCH /me/health). BMI bands follow the "
                        "Indian guidelines: under 18.5 underweight, 18.5–22.9 healthy, 23–24.9 overweight, 25+ obese. "
                        "Distance and calories are estimates from steps, height and weight (`estimated: true` when "
                        "height or weight is missing and averages were used).")
def get_health(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _summary(db, user)


class HealthIn(BaseModel):
    height_cm: float | None = Field(None, ge=100, le=230)
    weight_kg: float | None = Field(None, ge=25, le=250)
    step_goal: int | None = Field(None, ge=1000, le=50000)


@router.patch("/health", summary="Set my height, weight or daily step goal")
def patch_health(body: HealthIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _profile(user)
    for k, v in body.model_dump(exclude_unset=True).items():
        if v is None:
            p.pop(k, None)
        else:
            p[k] = round(v, 1) if isinstance(v, float) else v
    user.fitness_profile = p
    flag_modified(user, "fitness_profile")
    db.commit()
    return _summary(db, user)


class StepsIn(BaseModel):
    steps: int = Field(..., ge=0, description="Total steps for that day so far (not the change since last sync)")
    date: dt.date | None = Field(None, description="India date; default today. Up to 7 days back.")
    source: Literal["web", "android", "ios", "manual"] = "web"
    calories: int | None = Field(None, ge=0, le=10000, description="Active calories burned that day so far (kcal), "
                                 "e.g. Health Connect ActiveCaloriesBurnedRecord or HealthKit activeEnergyBurned")
    distance_m: int | None = Field(None, ge=0, le=200000, description="Walking/running distance that day so far, in metres")


@router.post("/steps", summary="Send the day's steps (and calories, distance if the phone has them) — highest numbers are kept",
             description="Send running totals for the day, not changes since the last sync. Native app: read Health "
                         "Connect (Android) or HealthKit (iOS) and send `source` android/ios with steps, calories and "
                         "distance_m. Safe to repeat; lower numbers never overwrite higher ones.")
def post_steps(body: StepsIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    today = _today(user)
    d = body.date or today
    if d > today or d < today - timedelta(days=7):
        raise validation({"date": "Steps can be sent for today and the last 7 days only."})
    steps = min(body.steps, MAX_STEPS)
    cal = min(body.calories, 10000) if body.calories is not None else None
    stmt = my_insert(StepDay).values(id=uuid7(), user_id=user.id, day=d, steps=steps, source=body.source,
                                     calories=cal, distance_m=body.distance_m)
    ins = stmt.inserted

    def higher(col, new):  # NULL only if both are NULL
        return func.greatest(func.coalesce(col, new), func.coalesce(new, col))
    # MySQL applies these left to right, so source is decided before steps changes
    stmt = stmt.on_duplicate_key_update([
        ("source", func.if_(ins.steps > StepDay.steps, ins.source, StepDay.source)),
        ("calories", higher(StepDay.calories, ins.calories)),
        ("distance_m", higher(StepDay.distance_m, ins.distance_m)),
        ("steps", func.greatest(StepDay.steps, ins.steps)),
        ("updated_at", utcnow()),
    ])
    db.execute(stmt)
    db.commit()
    return _summary(db, user)


@router.get("/steps", summary="My daily steps for a date range (up to 90 days)")
def get_steps(days: int = Query(30, ge=1, le=90), user: User = Depends(current_user), db: Session = Depends(get_db)):
    today = _today(user)
    start = today - timedelta(days=days - 1)
    rows = {d: s for d, s in db.execute(select(StepDay.day, StepDay.steps).where(
        StepDay.user_id == user.id, StepDay.day >= start)).all()}
    p = _profile(user)
    return {"goal": int(p.get("step_goal") or STEP_GOAL),
            "days": [{"date": (start + timedelta(days=i)).isoformat(), "steps": int(rows.get(start + timedelta(days=i), 0))}
                     for i in range(days)]}
