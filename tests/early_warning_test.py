"""Early warning scoring (app/services/early_warning.py), no database needed.

Feeds made-up gyms into score_gym and checks it flags real problems and stays quiet on noise and on new gyms.
Run:  python tests/early_warning_test.py"""
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.services.early_warning import score_gym, shrunk_rate  # noqa: E402

TD = date(2026, 11, 30)
MODEL = {"platform_rate": 0.6, "lift": {"engaged": 1.25, "quiet": 0.55}, "basis": "assumed"}
fails = []


def expect(name, got, want):
    ok = got == want
    print("OK  " if ok else "FAIL", name, "" if ok else f"got {got!r} want {want!r}")
    ok or fails.append(name)


def gym(**kw):
    d = {"gym": {"id": "g1", "name": "Test", "area": None, "city": None, "is_test": 0},
         "live_since": TD - timedelta(days=200), "first_ci": TD - timedelta(days=200), "first_pay": TD - timedelta(days=200),
         "ci": [100] * 12, "uv": [60] * 12, "pay_n": [10] * 12, "pay_v": [2000000] * 12, "joins": [3] * 12,
         "active_now": 120, "active_28": 120, "seen_now": 100, "seen_28": 100,
         "expiring": [{"value": 200000, "visits": 4}] * 20, "ren_recent": (30, 22), "ren_prev": (30, 22),
         "last_staff": TD - timedelta(days=1), "denied_4w": 2}
    d.update(kw)
    return d


keys = lambda a: [s["key"] for s in a["signals"]]  # noqa: E731

a = score_gym(gym(), MODEL, TD)
expect("steady gym: no signals", keys(a), [])
expect("steady gym: healthy", a["level"], "healthy")
expect("steady gym: high confidence", a["confidence"], "high")

a = score_gym(gym(ci=[50, 50] + [100] * 10), MODEL, TD)
expect("visits halved: flagged", "visits_down" in keys(a), True)
expect("visits halved: severe", a["signals"][0]["severity"], 3)

a = score_gym(gym(ci=[85, 85] + [100] * 10), MODEL, TD)
expect("visits -15%: not flagged (under 20%)", "visits_down" in keys(a), False)

a = score_gym(gym(ci=[4, 4] + [6] * 10, active_now=12, active_28=12), MODEL, TD)
expect("small gym, a quiet fortnight: noise, not flagged", "visits_down" in keys(a), False)

a = score_gym(gym(first_ci=TD - timedelta(days=8), ci=[20, 3] + [0] * 10), MODEL, TD)
expect("started check-ins last week: no visit signal", [k for k in keys(a) if k in ("visits_down", "gone_quiet", "drifting")], [])
expect("started check-ins last week: says why", any("5 full weeks" in x for x in a["notes"]), True)

a = score_gym(gym(ci=[0] + [40] * 11), MODEL, TD)
expect("no check-ins this week: gone quiet", keys(a)[0], "gone_quiet")
expect("gone quiet: at least at risk", a["level"] in ("at_risk", "critical"), True)

a = score_gym(gym(pay_v=[600000] * 4 + [2000000] * 8, pay_n=[3] * 4 + [10] * 8), MODEL, TD)
expect("collections down 70%: flagged", "revenue_down" in keys(a), True)

a = score_gym(gym(pay_v=[1700000] * 4 + [2000000] * 8), MODEL, TD)
expect("collections down 15%: not flagged", "revenue_down" in keys(a), False)

a = score_gym(gym(active_now=50, active_28=52, seen_now=40, seen_28=40, ren_recent=(20, 4), ren_prev=(20, 5),
                  expiring=[{"value": 150000, "visits": 0}] * 25, joins=[0] * 12), MODEL, TD)
expect("half the base ending, quiet, low renewals: forecast drop", "forecast_drop" in keys(a), True)
expect("forecast: projected under now", a["forecast"]["projected_active"] < 50, True)
expect("quiet members about to lapse: flagged", "quiet_expiring" in keys(a), True)

a = score_gym(gym(last_staff=None), MODEL, TD)
expect("staff never used DUMBBEL: flagged", "desk_idle" in keys(a), True)
a = score_gym(gym(last_staff=None, live_since=TD - timedelta(days=5)), MODEL, TD)
expect("brand-new gym: idle desk not flagged yet", "desk_idle" in keys(a), False)

a = score_gym(gym(active_now=100, active_28=125), MODEL, TD)
expect("active base -20%: flagged", "base_shrinking" in keys(a), True)

a = score_gym(gym(active_now=6, active_28=6, ci=[8] * 12, expiring=[]), MODEL, TD)
expect("under 10 active: low confidence", a["confidence"], "low")

expect("shrinkage: 1 of 1 renewed is not 100%", round(shrunk_rate(1, 1, 0.6), 2), 0.64)
expect("shrinkage: many plans follow the gym", round(shrunk_rate(200, 40, 0.6), 2), 0.22)

a = score_gym(gym(ci=[0] + [40] * 11, last_staff=None, active_now=90, active_28=125), MODEL, TD)
expect("several bad signs: critical", a["level"], "critical")
expect("risk and health add to 100", a["risk"] + a["health"], 100)
expect("weekly series oldest first", a["weekly"]["checkins"][-1], 0)

print(f"\n{'ALL PASSED' if not fails else str(len(fails)) + ' FAILED: ' + ', '.join(fails)}")
sys.exit(1 if fails else 0)
