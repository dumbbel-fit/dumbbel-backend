"""Gym performance score and Ask DUMBBEL (the owner assistant).

  GET  /gyms/{gymId}/score                     0–100 score from five parts, last month's score, what to work on
  POST /gyms/{gymId}/assistant                 ask a question; answered from this gym's numbers and the product guide
  POST /gyms/{gymId}/assistant/{logId}/feedback  helpful yes / no
  GET  /internal/insights/scores               every live gym's score (platform team)
  GET  /internal/insights/assistant-questions  what gyms asked, newest first (platform team)

Privacy: the model only gets counts and money totals for the gym. No member names, phone numbers or ids."""
import json
import re
import time
from datetime import timedelta

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import GymCtx, perm_ctx, platform_admin
from app.errors import ApiError
from app.models import AssistantLog, Gym, User
from app.responses import DocRoute, ERRORS
from app.services import ai
from app.services.cache import rate_limit
from app.services.assistant_facts import links_for, list_answer, more_facts, split_follow_ups
from app.services.gym_score import NEXT, gym_numbers, gym_score
from app.utils import iso, rupees, today_in, utcnow

router = APIRouter(tags=["Gym score & assistant"], route_class=DocRoute, responses=ERRORS)
console = APIRouter(prefix="/internal/insights", tags=["Executive console"], route_class=DocRoute, responses=ERRORS)

# How the product works, in the words the dashboard uses. Keep in step with the dashboard's Help (src/pages/admin/Help.jsx).
GUIDE = """
DUMBBEL.fit dashboard, how things work (left menu names in quotes):
- Add a member: "Members" → Add member → Individual (one person) or Custom (several people, e.g. a couple or family). "Save & assign plan" gives a plan and records what they paid. Import an Excel/Google sheet with Import; nothing is saved until you confirm.
- Plans: "Membership Plans" → Create plan (name, days, price; optional offer price, joining fee, GST, freeze allowed). Changing a price never changes what current members paid.
- Renew: open the member → Renew / Assign plan. A renewal starts the day after the current plan ends. Upgrade or change plan by choosing Replace.
- Freeze / pause: open the member → their plan → Freeze (travel, medical; the end date moves forward by the frozen days) → Unfreeze any time; unused days come back. Cancel a plan from the same menu with a reason.
- Payments: "Payments" → Record payment (cash, UPI, card, bank). Part payments are fine; the rest stays as due. A receipt is created (and sent on WhatsApp if linked). Undo with Void payment. Dues: Members list → filter "Dues". Money paid ahead is kept as "paid in advance" and used automatically at the next renewal.
- UPI: add your UPI ID in Settings. Members renew or pay dues in their app: GPay / PhonePe / Paytm opens with the amount, they pay and paste the 12-digit UTR, and the payment is confirmed at once (plan renewed, receipt sent). Under "UPI to verify" → "Check bank", tick Received after checking your bank, or Not received to undo it (payment voided, renewal cancelled). The owner can switch auto-confirm off there; then every payment waits under "To verify".
- Check-in: print the QR poster from "Check-in QR" and put it at the entrance. Members scan it with their phone camera; no location is needed. Expired, frozen or not-yet-started plans are stopped at the door. The desk can also scan a member's QR or check in by name at "Check-in desk". "Reset QR" if a copy leaked. "Attendance" shows who came on each day.
- Staff: "Staff & Roles" → Add staff with a role (manager, receptionist, trainer) and choose what they can do (e.g. take payments). Staff mark attendance by scanning the same QR when they arrive and leave; a shift left open ends by itself after 8 hours. Location for staff is optional (owner switch under Check-in QR → Rules & location).
- WhatsApp: "WhatsApp" → Link, scan with the gym's WhatsApp (Linked devices). Then welcome messages (with payment and the member app link), receipts and expiry reminders go from the gym's own number. Automations can be switched on/off and messages edited there.
- Personal training: open a member → Personal training → turn on, add the trainer and monthly fee. Members list → filter "Personal training".
- Member notes: open a member → Notes (injuries, preferences). Only staff see them.
- Members list filters: Active, Expiring, Expired, Frozen, Dues, "Away 14+ days" (not visited), "Not on app", Personal training, New this month, Renewed this month. Export downloads a sheet for Excel.
- Reports & Analytics: collections, renewals, new members and attendance by day and month; download as a sheet.
- Gym score (Overview): 0–100 from retention 25%, renewals 25%, attendance 20%, collection 15%, new members 15%.
- Member app (dumbbel.fit/member): members sign in with the phone number the gym has; they see their plan and days left, check in by scanning the gym QR, see streaks and badges, renew and pay dues by UPI, pay in advance, make a free workout plan, and see steps, calories and BMI. Ask members to install it from the welcome WhatsApp link.
- Help: the ? button on every page, or WhatsApp the DUMBBEL.fit team from there.
""".strip()

SYSTEM = """You are "Ask DUMBBEL", the assistant inside the DUMBBEL.fit gym dashboard: a sharp, friendly business partner
for Indian gym owners and their staff. You get GYM DATA (already worked out from this gym's own records) and a GUIDE
(how the dashboard works). Be specific, practical and short.

Rules:
- Facts about the gym come ONLY from GYM DATA. Use WHAT_CHANGED and SCORE_SUMMARY as written: never do your own maths,
  never reverse a direction (up/down), never invent a number. If something isn't in GYM DATA, say you don't have it.
- Never show field names, JSON, code or words like "true/false", "null". Say it in plain words.
- Reply in the same language and style as the question: English → English; Hindi or Hinglish → Hinglish (Roman letters);
  Telugu → Telugu (or Tenglish if they wrote in Roman letters).
- Money stays as written in GYM DATA (₹1,23,000).
- Make it easy to scan: start the first line with one fitting emoji (📈 📉 💰 👥 🔁 📅 🏋️ ✅ ⚠️). Section labels get an emoji:
  "📊 Why:", "✅ What to do:", "💡 Ideas:". Use at most one more emoji per bullet, never more.
- When comparing 2+ numbers side by side (this month vs last month, plans, months), add a small markdown table
  (| col | col |, a header row, max 6 rows, short cells). Otherwise no tables.
- No "#" headings, no greetings, no sign-off, no labels like "Answer:".
- Don't write web links or URLs: buttons that open the right page or form are added under your answer automatically.
  Just name the place, e.g. **Payments** → **Record payment**.
- You do not have member names or phone numbers. For lists of people, tell them to ask here "Who owes dues?", "Who hasn't
  come in 2 weeks?", "Who should I call to renew?", "Who came today?", or use the Members list and its filters.

Pick the shape that fits the question. Never copy these descriptions into the reply; write the real content.

A) How-to questions ("How do I…", "Where is…"): reply with only 2 to 6 numbered steps from the GUIDE, naming the exact
menu and buttons. No opening sentence, no sections, nothing about the gym's numbers.

B) Why / what happened / how is my gym doing: first line = an emoji and one plain sentence that answers directly with
the key number in bold. Then, if useful, a small table of the main numbers. Then a "📊 Why:" section with 2 to 4
bullets (one fact each from GYM DATA, number in bold, things that hurt first). Then a "✅ What to do:" section with
1 to 3 numbered steps naming the exact place in the dashboard.

C) A quick number ("how much today", "how many members", "busiest time"): one or two sentences with the number in
bold and one helpful comparison or next step. No sections.

D) Ideas, advice and WhatsApp drafts ("how do I get more members", "offer ideas", "write a WhatsApp message"):
For ideas, use a "💡 Ideas:" label and 3 to 5 numbered ideas grounded in THIS gym's real numbers.
For WhatsApp/message drafts, write a short, warm, copy-paste-ready message (using the gym's name and offer details) that the owner can send immediately.

E) Daily briefing / executive summary ("give me today's briefing", "how is today going", "summary"):
Give a crisp 1-line headline, a compact 4-5 row markdown table (Today's collection, This month & pace, Active members, Expiring 7d / Dues, Check-ins today), and a "✅ Top 3 actions right now:" numbered list.

Example of A (question "How do I freeze a membership?"):
1. Open **Members** and tap the member.
2. In their plan, tap **Freeze** and pick the reason (travel, medical, other).
3. Choose the days — the end date moves forward by the same days.
4. Tap **Unfreeze** any time; unused days come back.
FOLLOW_UPS: How do I cancel a plan? | Who is frozen right now?

Always end with one last line starting with FOLLOW_UPS: and 2 or 3 short follow-up questions the owner may ask next,
separated by |, in the same language as the reply. For example:
FOLLOW_UPS: Who owes dues? | How do I add staff? | When is my gym busiest?
"""

SUGGESTED = ["Why did my revenue change this month?", "Who owes dues?", "Who hasn't come in 2 weeks?",
             "How can I improve my gym score?", "How do I send expiry reminders on WhatsApp?", "Who should I call today to renew?"]

TOPICS = [
    {"key": "brief", "label": "Today", "icon": "sparkles", "questions": [
        "Give me today’s owner briefing", "Who should I call today to renew?", "Who paid today?", "Who was turned away at the door?"]},
    {"key": "money", "label": "Money", "icon": "indian-rupee", "questions": [
        "Why did my revenue change this month?", "Will we beat last month’s revenue?", "Who owes dues?", "Any UPI payments to verify?"]},
    {"key": "members", "label": "Members", "icon": "users", "questions": [
        "Who hasn’t come in 2 weeks?", "Who joined this month?", "Who renewed this month?", "Who has personal training?"]},
    {"key": "visits", "label": "Visits & app", "icon": "calendar-check", "questions": [
        "When is my gym busiest?", "Who came today?", "Who are my best members?", "Who is not on the app?"]},
    {"key": "grow", "label": "Grow & draft", "icon": "trending-up", "questions": [
        "How can I improve my gym score?", "Write a WhatsApp renewal offer message", "Give me an offer idea for this month", "How do I bring back away members?"]},
    {"key": "howto", "label": "How do I…", "icon": "circle-help", "questions": [
        "How do I freeze a membership?", "How do members pay by UPI?", "How do I add staff?", "How do I send expiry reminders on WhatsApp?"]},
]


FOLLOW_DEFAULT = {"how_to": ["How do I record a payment?", "How do members pay by UPI?"],
                  "members": ["Who owes dues?", "Who hasn't come in 2 weeks?", "Who should I call today to renew?"],
                  "numbers": ["Who should I call today to renew?", "How can I improve my gym score?"]}


_PLACEHOLDER = re.compile(r"<[^<>\n]{0,160}?(sentence|bullet|step|question|emoji|number|table|section|idea|fact|answer)[^<>\n]{0,160}?>", re.I)


def clean_reply(text_: str) -> str:
    """The model sometimes copies a shape description like "<one plain sentence …>": remove it, keep the rest."""
    out = []
    for line in (text_ or "").splitlines():
        stripped = _PLACEHOLDER.sub("", line)
        if line.strip() and not stripped.strip(" -•*:|"):
            continue  # the line was only a placeholder
        out.append(stripped.rstrip())
    return "\n".join(out).strip()


def _readable(obj):
    """paise → ₹ text, so the model never has to do money maths."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k.endswith("_paise") and isinstance(v, int):
                out[k[:-6]] = rupees(v)
            else:
                out[k] = _readable(v)
        return out
    if isinstance(obj, list):
        return [_readable(x) for x in obj]
    return obj


def what_changed(n: dict) -> list[str]:
    """This month vs the same days last month, already worked out, biggest money effect first, so the model only explains."""
    rows = []
    rv = n["revenue"]
    if rv["last_month_same_days_paise"] or rv["this_month_paise"]:
        d = rv["this_month_paise"] - rv["last_month_same_days_paise"]
        pc = "" if rv["change_pct"] is None else f" {abs(rv['change_pct'])}%"
        word = "up" if d > 0 else "down" if d < 0 else "same"
        rows.append((10**12, f"Revenue: {rupees(rv['this_month_paise'])} this month vs {rupees(rv['last_month_same_days_paise'])} "
                              f"in the same days last month ({word}{pc})"))
    for key, label in (("new_members", "New members"), ("renewals", "Renewals"), ("plans_ended_not_renewed", "Plans that ended and were not renewed"),
                       ("checkins", "Check-ins")):
        a, b = n[key]["this_month"], n[key]["last_month_same_days"]
        d = a - b
        word = "up" if d > 0 else "down" if d < 0 else "no change"
        good = (d > 0) != (key == "plans_ended_not_renewed")
        effect = "" if d == 0 else (" (helps revenue)" if good and key != "checkins" else " (hurts revenue)" if key != "checkins" else "")
        rows.append((abs(d), f"{label}: {a} this month vs {b} last month ({word}{'' if d == 0 else ' ' + str(abs(d))}){effect}"))
    return [t for _, t in sorted(rows, key=lambda x: -x[0])]


def _facts(db: Session, gym, s: dict | None = None) -> dict:
    s = s or gym_score(db, gym)
    nums = gym_numbers(db, gym)
    summary = [f"Overall gym score: {s['score']} of 100 ({s['grade']})" + (f", {'up' if s['change'] > 0 else 'down'} {abs(s['change'])} from last month" if s.get("change") else "")
               if s["score"] is not None else "Overall gym score: not enough data yet"]
    for p in s["parts"]:
        summary.append(f"{p['label']}: " + ("not enough data yet" if p["score"] is None else f"{round(p['score'])} of 100") + f". Tip: {p['tip']}")
    st = nums["setup"]
    setup = [("WhatsApp is linked" if st["whatsapp_linked"] else "WhatsApp is NOT linked yet (no automatic reminders are going out)"),
             f"{st['plans']} active plans", f"{st['staff']} staff added",
             ("UPI ID added (members can pay online)" if st["upi_ids"] else "No UPI ID added yet (members can't pay online)")]
    return {"what_changed": what_changed(nums), "score_summary": summary, "setup": setup,
            "numbers": {k: v for k, v in nums.items() if k != "setup"},
            "score": {"overall": s["score"], "grade": s["grade"], "last_month": s["previous_score"],
                      "parts": {p["label"]: {"score": p["score"], "rate_pct": p["rate_pct"], "last_month": p["previous_score"]}
                                for p in s["parts"]},
                      "how_it_is_worked_out": "Retention 25%, Renewal 25%, Attendance 20%, Collection 15%, New members 15%. "
                                              "Parts without enough data are left out."}}


def _chg(now, before) -> str:
    if not before:
        return f"{now} (none in the same days last month)"
    d = now - before
    return f"{now} vs {before} last month ({'+' if d >= 0 else ''}{round(100 * d / before)}%)"


def _n(k: int, one: str, many: str) -> str:
    return f"{k} {one if k == 1 else many}"


def _has(q: str, *words) -> bool:
    return any(w in q for w in words)


HOW = ("how do", "how to", "how can i", "where do", "where can", "where is", "kaise", "ela ", "steps")
PEOPLE_TOP = ("best member", "top member", "best members", "top members", "most regular", "regular member", "loyal", "comes the most",
              "come the most", "most visits", "most active", "best customer", "top customer", "favourite member", "favorite member")
PEOPLE_CALL = ("who should i call", "whom should i call", "who to call", "call today", "who needs to renew", "who is expiring",
               "who are expiring", "whose plan", "who will expire", "list of expiring", "renew today")


def people_answer(db: Session, gym, question: str):
    """Questions about specific members are answered here, from our own database, so names never go to the AI.
    Returns (text, links, tables) or None."""
    from app.services.assistant_facts import _table
    q = question.lower()
    td = today_in(gym.timezone)
    if _has(q, *PEOPLE_TOP):
        rows = db.execute(text("""SELECT gm.id, gm.display_name, u.phone, COUNT(DISTINCT c.local_date) days FROM checkins c
                                  JOIN gym_members gm ON gm.id = c.member_id JOIN users u ON u.id = gm.user_id
                                  WHERE c.gym_id = :g AND c.result = 'success' AND c.local_date >= :a AND gm.status = 'active'
                                  GROUP BY gm.id, gm.display_name, u.phone ORDER BY days DESC, gm.display_name LIMIT 10"""),
                          {"g": gym.id, "a": td - timedelta(days=29)}).all()
        paid = db.execute(text("""SELECT gm.id, gm.display_name, u.phone, SUM(p.amount_paise) total FROM payments p
                                  JOIN gym_members gm ON gm.id = p.member_id JOIN users u ON u.id = gm.user_id
                                  WHERE p.gym_id = :g AND p.status = 'recorded' AND p.paid_at >= :s AND gm.status = 'active'
                                  GROUP BY gm.id, gm.display_name, u.phone ORDER BY total DESC LIMIT 5"""),
                          {"g": gym.id, "s": utcnow() - timedelta(days=365)}).all()
        if not rows and not paid:
            return ("There aren’t enough check-ins or payments yet to pick out your best members. Once members check in with the QR, I can show who comes the most.", [], [])
        medals = ["🥇", "🥈", "🥉"]
        tables = []
        if rows:
            tables.append(_table("Most regular · last 30 days", ["", "Member", "Days at the gym"],
                                 [[medals[i] if i < 3 else str(i + 1), r[1], str(int(r[3]))] for i, r in enumerate(rows)], 0, ["left", "left", "right"],
                                 [{"member_id": r[0], "phone": r[2]} for r in rows]))
        if paid:
            tables.append(_table("Paid the most · last 12 months", ["Member", "Paid"], [[r[1], rupees(int(r[3]))] for r in paid], 0, ["left", "right"],
                                 [{"member_id": r[0], "phone": r[2]} for r in paid]))
        return ("🏆 Your best members — a quick thank-you or a small reward keeps regulars coming.", [("Open Members", "/admin/members")], tables)
    if _has(q, *PEOPLE_CALL):
        soon = db.execute(text(f"""SELECT gm.id, gm.display_name, u.phone, MAX(m.end_date) e, MAX(m.plan_name)
                                   FROM memberships m JOIN gym_members gm ON gm.id = m.member_id JOIN users u ON u.id = gm.user_id
                                   WHERE m.gym_id = :g AND m.state <> 'cancelled' AND gm.status = 'active' AND m.end_date BETWEEN :a AND :b
                                   AND NOT {NEXT} GROUP BY gm.id, gm.display_name, u.phone ORDER BY e LIMIT 15"""),
                          {"g": gym.id, "a": td, "b": td + timedelta(days=7)}).all()
        lapsed = db.execute(text(f"""SELECT gm.id, gm.display_name, u.phone, MAX(m.end_date) e, MAX(m.plan_name)
                                     FROM memberships m JOIN gym_members gm ON gm.id = m.member_id JOIN users u ON u.id = gm.user_id
                                     WHERE m.gym_id = :g AND m.state <> 'cancelled' AND gm.status = 'active' AND m.end_date BETWEEN :a AND :b
                                     AND NOT {NEXT} GROUP BY gm.id, gm.display_name, u.phone ORDER BY e DESC LIMIT 15"""),
                            {"g": gym.id, "a": td - timedelta(days=14), "b": td - timedelta(days=1)}).all()
        if not soon and not lapsed:
            return ("✅ Nobody’s plan ends in the next 7 days, and nobody lapsed in the last 2 weeks. Nothing to chase today.", [], [])
        tables = []
        if soon:
            tables.append(_table(f"⏳ Plan ends in the next 7 days · {len(soon)}", ["Member", "Plan", "Ends"],
                                 [[r[1], r[4], "Today ⚠️" if r[3] == td else r[3].strftime("%a, %d %b")] for r in soon], 0, ["left", "left", "right"],
                                 [{"member_id": r[0], "phone": r[2]} for r in soon]))
        if lapsed:
            tables.append(_table(f"🔴 Ended, not renewed · {len(lapsed)}", ["Member", "Plan", "Ended"],
                                 [[r[1], r[4], r[3].strftime("%d %b")] for r in lapsed], 0, ["left", "left", "right"],
                                 [{"member_id": r[0], "phone": r[2]} for r in lapsed]))
        txt = (f"📞 Call **{len(soon) + len(lapsed)} member{'s' if len(soon) + len(lapsed) != 1 else ''}** today — "
               + ", ".join(x for x in (f"**{len(soon)}** ending this week" if soon else "", f"**{len(lapsed)}** recently lapsed" if lapsed else "") if x)
               + ".\n\n👉 Tap any member to open their profile or call them directly.")
        return txt, [("Open Expiring members", "/admin/members?status=expiring"), ("Open WhatsApp", "/admin/whatsapp")], tables
    return None


def plain_answer(raw: dict, question: str) -> str:
    """Used when the AI model is slow or down: answer only what was asked, straight from the numbers or the guide."""
    q = question.lower()
    if _has(q, "more member", "more new", "new members", "get members", "grow", "increase", "attract", "referral", "refer",
            "offer", "idea", "marketing", "promot", "more people", "more customers", "bring back", "win back"):
        n = raw.get("numbers", {})
        tips = []
        away = n.get("members_not_visited_10_days")
        if away:
            tips.append(f"Win back the **{away}** active members who haven’t visited in 10 days: a quick call or WhatsApp often brings them back (Members → Away 14+ days).")
        exp = n.get("expiring_next_7_days")
        if exp:
            tips.append(f"Renew the **{exp}** plans ending this week before they lapse — keeping a member is cheaper than finding a new one (Members → Expiring).")
        tips.append("Ask your regulars for referrals: offer a free week or ₹200–500 off their next renewal for every friend who joins. Your most regular members are the best people to ask — ask me “Who are my best members?”.")
        tips.append("Run a short, dated offer (e.g. 15 days): a joining-fee waiver or a 3-month plan at a small discount. Create it under Membership Plans with an offer price, then share it on WhatsApp and Instagram.")
        tips.append("Put the check-in QR poster at the entrance and ask every walk-in to install the member app — members who use the app come more often and renew more.")
        return "💡 Ideas that fit your gym right now:\n\n" + "\n".join(f"{i + 1}. {t}" for i, t in enumerate(tips[:5]))
    if _has(q, *HOW) and not _has(q, "score", "grade", "perform", "revenue", "income", "renewal", "attendance"):
        stop = {"how", "do", "does", "can", "the", "a", "an", "my", "i", "to", "in", "on", "for", "of", "and", "where", "is", "what",
                "with", "from", "member", "members", "dashboard", "dumbbel", "please", "kaise", "karna", "karu"}
        words = [w.strip("?.,!") for w in q.split() if len(w.strip("?.,!")) > 2 and w.strip("?.,!") not in stop]
        stems = [w[:-1] if w.endswith("s") else w for w in words]
        def score(ln):  # the line's own topic (before the colon) counts most, an exact topic word even more
            head, _, body = ln.lower().partition(":")
            head_words = {w.strip("-/ ") for w in head.split()}
            return sum(3 * (st in head_words) + 2 * (st in head) + (st in body) for st in stems)
        lines = [ln for ln in GUIDE.splitlines() if ln.startswith("-")]
        ranked = sorted(((score(ln), i, ln) for i, ln in enumerate(lines)), key=lambda x: (-x[0], x[1]))
        hits = [ln for sc, _, ln in ranked if sc > 0][:2]
        if hits:
            return "Here’s how:\n" + "\n".join(hits)
    n, s = raw["numbers"], raw["score"]
    rv, out = n["revenue"], []
    if _has(q, "revenue", "income", "money", "collection", "sales", "earning", "kamai", "paisa", "decrease", "increase", "drop", "down", "change"):
        pc = rv["change_pct"]
        up = (pc or 0) >= 0
        head = (f"{'📈' if up else '📉'} Revenue so far this month is **{rupees(rv['this_month_paise'])}**"
                + (f", {'up' if up else 'down'} **{abs(pc)}%** on the same days last month." if rv["last_month_same_days_paise"] else " (nothing recorded in the same days last month)."))
        tbl = ["| | This month | Last month |", "|---|---|---|",
               f"| Revenue | {rupees(rv['this_month_paise'])} | {rupees(rv['last_month_same_days_paise'])} |",
               f"| Renewals | {n['renewals']['this_month']} | {n['renewals']['last_month_same_days']} |",
               f"| New members | {n['new_members']['this_month']} | {n['new_members']['last_month_same_days']} |",
               f"| Check-ins | {n['checkins']['this_month']} | {n['checkins']['last_month_same_days']} |"]
        out.append(head + "\n\n" + "\n".join(tbl))
    if _has(q, "renew", "expir", "ending", "lapse") and not out:
        out.append(f"🔁 Renewals this month: {_chg(n['renewals']['this_month'], n['renewals']['last_month_same_days'])}. "
                   f"**{_n(n['expiring_next_7_days'], 'plan ends', 'plans end')}** in the next 7 days.")
    if _has(q, "visit", "attend", "check", "came", "coming", "absent", "inactive"):
        out.append(f"🏋️ **{n['members_not_visited_10_days']}** of your {n['active_members']} active members haven’t visited in the past 10 days. "
                   f"Check-ins: {_chg(n['checkins']['this_month'], n['checkins']['last_month_same_days'])}.")
    if _has(q, "due", "pending", "owe", "balance", "baaki"):
        d = n["dues"]
        out.append(f"💰 **{_n(d['members'], 'member owes', 'members owe')}** **{rupees(d['total_paise'])}** in dues. Ask me “Who owes dues?” for the list."
                   if d["members"] else "✅ Nobody has pending dues right now.")
    if _has(q, "new member", "joined", "join", "new people", "acquisition") and not out:
        out.append(f"👥 New members: {_chg(n['new_members']['this_month'], n['new_members']['last_month_same_days'])}.")
    if _has(q, "score", "improve", "better", "grade", "perform"):
        if s["score"] is None:
            out.append("There isn’t enough data yet for a gym score.")
        else:
            parts = s.get("parts", {})
            weak = min(((k, v["score"]) for k, v in parts.items() if v.get("score") is not None), key=lambda x: x[1], default=None)
            rows_ = [f"| {k} | {round(v['score'])} |" for k, v in parts.items() if v.get("score") is not None]
            out.append(f"⭐ Your gym score is **{s['score']}** ({s['grade']})." + (f" The weakest part is **{weak[0].lower()}** ({round(weak[1])})." if weak else "")
                       + ("\n\n| Part | Score |\n|---|---|\n" + "\n".join(rows_) if rows_ else ""))
    if not out:
        return ("I couldn’t reach the AI just now, so I can only answer questions about your numbers (revenue, renewals, visits, dues, "
                "new members, your gym score) or how to use the dashboard. Please try again in a minute.")
    out.append("✅ What to do:\n1. Call members whose plans end this week (Members → Expiring).\n"
               "2. Collect dues (Members → Dues).\n3. Message members who haven’t come in (Members → Away 14+ days).")
    return "\n\n".join(out)


@router.get("/gyms/{gymId}/score", summary="Gym performance score (0–100) from retention, attendance, renewals, new members and collection")
def score(ctx: GymCtx = Depends(perm_ctx("payments.view")), db: Session = Depends(get_db)):
    return gym_score(db, ctx.gym)


class AskIn(BaseModel):
    question: str = Field(..., min_length=2, max_length=600)
    history: list[dict] = Field(default_factory=list, description="Earlier turns: [{role: user|assistant, content}] (last 6 kept)")


@router.post("/gyms/{gymId}/assistant", summary="Ask DUMBBEL: answers from this gym's own numbers and the dashboard guide")
def ask(body: AskIn, ctx: GymCtx = Depends(perm_ctx("payments.view")), db: Session = Depends(get_db)):
    rate_limit(f"assistant:{ctx.user.id}", 30, 3600)
    gym = ctx.gym
    sc = gym_score(db, gym)
    raw = _facts(db, gym, sc)
    raw["score"]["score"], raw["score"]["grade"] = sc["score"], sc["grade"]
    try:
        raw["now"] = more_facts(db, gym)
    except Exception:  # the extra picture must never stop an answer
        db.rollback()
    facts = _readable(raw)
    hist = [{"role": h.get("role"), "content": str(h.get("content", ""))[:1500]} for h in body.history[-8:]
            if h.get("role") in ("user", "assistant") and h.get("content")]
    msgs = [{"role": "system", "content": SYSTEM},
            {"role": "system", "content": "GUIDE:\n" + GUIDE},
            {"role": "system", "content": f"GYM DATA for {gym.name} (asked by {ctx.role_name or 'staff'}):\n" + json.dumps(facts, ensure_ascii=False)},
            *hist, {"role": "user", "content": body.question.strip()}]
    t0 = time.perf_counter()
    links: list = []
    tables: list = []
    local = list_answer(db, gym, body.question) or people_answer(db, gym, body.question)  # names never sent to the AI
    if local:
        (answer, links, tables), provider = local, "local"
    else:
        try:
            answer, provider = ai.ask(msgs, max_tokens=1500)
        except ai.AiUnavailable:  # model slow or down: still answer, straight from the numbers
            answer, provider = plain_answer(raw, body.question), "numbers"
    ms = int((time.perf_counter() - t0) * 1000)
    q = body.question.lower()
    topic = "how_to" if _has(q, *HOW) else "members" if provider == "local" else "numbers"
    log = AssistantLog(gym_id=gym.id, user_id=ctx.user.id, question=body.question.strip()[:600], answer=(split_follow_ups(answer)[0] or "(empty reply)")[:4000],
                       topic=topic, provider=provider, ms=ms)
    db.add(log)
    db.commit()
    shown, follow = split_follow_ups(clean_reply(answer))
    if not shown:  # the model sent only follow-ups (or nothing usable): answer from the numbers instead
        shown, provider = plain_answer(raw, body.question), "numbers"
    if not links:
        links = links_for(shown, body.question)
    if not follow:
        follow = FOLLOW_DEFAULT.get(topic, [])
    asked = body.question.strip().lower().rstrip("?")
    follow = [f for f in follow if f.lower().rstrip("?") != asked][:3]
    return {"id": log.id, "answer": shown, "ms": ms, "quick": provider == "numbers", "source": provider,
            "follow_ups": follow, "links": [{"label": l, "to": t} for l, t in links], "tables": tables}


class CommandIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=400)


def _voice_log(db, ctx, heard: str, intent: dict, provider: str, ms: int):
    db.add(AssistantLog(gym_id=ctx.gym.id, user_id=ctx.user.id, question=("🎤 " + heard)[:600],
                        answer=(intent.get("label") or intent.get("question") or "(not understood)")[:4000],
                        topic="voice", provider=provider, ms=ms))
    db.commit()


@router.post("/gyms/{gymId}/assistant/voice", summary="Voice command in any Indian language → what to open (nothing is spoken back)",
             description="Multipart: `audio` (webm/ogg/mp4/m4a/wav, up to 6 MB ≈ 15–30 s) and optional `lang` "
                         "(auto · te · hi · ta · kn · ml · mr · bn · gu · pa · en). Returns the transcript and the intent: "
                         "`type` action (open `to`: a page or `action:<form>`), ask (send `question` to Ask DUMBBEL) or "
                         "unknown. Audio is transcribed and dropped, never stored. 503 VOICE_UNAVAILABLE if not set up.")
def voice(audio: UploadFile = File(...), lang: str = Form("auto"), ctx: GymCtx = Depends(perm_ctx("members.view")),
          db: Session = Depends(get_db)):
    from app.services.voice import transcribe, understand
    rate_limit(f"voice:{ctx.user.id}", 80, 3600)
    blob = audio.file.read(6 * 1024 * 1024 + 1)
    if len(blob) > 6 * 1024 * 1024:
        raise ApiError(413, "TOO_LARGE", "That recording is too long. Keep it under 30 seconds.")
    if len(blob) < 800:
        raise ApiError(422, "TOO_SHORT", "I didn’t catch anything. Hold the mic and speak a little longer.")
    t0 = time.perf_counter()
    try:
        heard = transcribe(blob, audio.filename or "voice.webm", audio.content_type or "audio/webm", lang)
    except ai.AiUnavailable as e:
        raise ApiError(503, "VOICE_UNAVAILABLE", "Voice isn’t available right now. Please type instead.", {"reason": str(e)[:200]})
    intent = understand(heard) if heard else {"type": "unknown"}
    _voice_log(db, ctx, heard or "(silence)", intent, intent.get("by") or "none", int((time.perf_counter() - t0) * 1000))
    return {"transcript": heard, "intent": intent}


@router.post("/gyms/{gymId}/assistant/command", summary="Typed (or browser-transcribed) command → what to open")
def command(body: CommandIn, ctx: GymCtx = Depends(perm_ctx("members.view")), db: Session = Depends(get_db)):
    from app.services.voice import understand
    rate_limit(f"voice:{ctx.user.id}", 80, 3600)
    t0 = time.perf_counter()
    intent = understand(body.text)
    _voice_log(db, ctx, body.text, intent, intent.get("by") or "none", int((time.perf_counter() - t0) * 1000))
    return {"transcript": body.text, "intent": intent}


@router.get("/gyms/{gymId}/assistant", summary="Ask DUMBBEL: is it on, and suggested questions")
def assistant_info(ctx: GymCtx = Depends(perm_ctx("payments.view"))):
    return {"enabled": True, "ai": ai.assistant_enabled(), "suggested": SUGGESTED, "topics": TOPICS}


class FeedbackIn(BaseModel):
    helpful: bool


@router.post("/gyms/{gymId}/assistant/{logId}/feedback", status_code=204, summary="Was the answer helpful?")
def feedback(logId: str, body: FeedbackIn, ctx: GymCtx = Depends(perm_ctx("payments.view")), db: Session = Depends(get_db)):
    row = db.get(AssistantLog, logId)
    if not row or row.gym_id != ctx.gym.id or row.user_id != ctx.user.id:
        raise ApiError(404, "NOT_FOUND")
    row.helpful = body.helpful
    db.commit()


# ---------------- platform team ----------------
@console.get("/scores", summary="Every live gym's performance score, lowest first, with its five parts")
def all_scores(admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    out = []
    for g in db.scalars(select(Gym).where(Gym.status == "active")):
        s = gym_score(db, g)
        out.append({"gym_id": g.id, "name": g.name, "area": g.area, "city": g.city, "score": s["score"], "grade": s["grade"],
                    "change": s["change"], "focus": s["focus"], "parts": {p["key"]: p["score"] for p in s["parts"]}})
    out.sort(key=lambda r: (r["score"] is None, r["score"] if r["score"] is not None else 0))
    have = [r["score"] for r in out if r["score"] is not None]
    return {"gyms": out, "average": round(sum(have) / len(have)) if have else None, "generated_at": iso(utcnow())}


@console.get("/assistant-questions", summary="What gyms asked Ask DUMBBEL (newest first): helps us see what's hard to understand")
def assistant_questions(days: int = Query(30, ge=1, le=365), admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    rows = db.execute(select(AssistantLog, Gym.name).join(Gym, Gym.id == AssistantLog.gym_id)
                      .where(AssistantLog.created_at >= utcnow() - timedelta(days=days))
                      .order_by(AssistantLog.created_at.desc()).limit(500)).all()
    items = [{"id": r.id, "gym": name, "question": r.question, "answer": r.answer, "topic": r.topic, "helpful": r.helpful,
              "ms": r.ms, "at": iso(r.created_at)} for r, name in rows]
    rated = [i for i in items if i["helpful"] is not None]
    return {"items": items, "count": len(items), "generated_at": iso(utcnow()), "how_to_share_pct": round(100 * sum(i["topic"] == "how_to" for i in items) / len(items)) if items else None,
            "helpful_pct": round(100 * sum(1 for i in rated if i["helpful"]) / len(rated)) if rated else None}
