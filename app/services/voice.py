"""Voice commands for the gym dashboard, in any Indian language (Telugu, Hindi, Tamil, Kannada, Malayalam, Marathi,
Bengali, Gujarati, Punjabi, English, and the usual mixes like "member ni elaa add cheyyali").

1. transcribe(): speech → text with Whisper (large-v3, hosted by Groq), nudged towards gym words.
2. understand(): text → one dashboard action (open a page / form, find a member) or a question for Ask DUMBBEL.
   An LLM does this; a multilingual keyword match takes over when the AI is unavailable.
Nothing is spoken back: the dashboard just opens the right place. Audio is not stored."""
import json
import logging
import re

import httpx
from urllib.parse import quote

from app.config import settings
from app.services import ai

log = logging.getLogger("dumbbel.voice")
WHISPER_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
LANGS = {"auto": None, "te": "te", "hi": "hi", "ta": "ta", "kn": "kn", "ml": "ml", "mr": "mr", "bn": "bn", "gu": "gu",
         "pa": "pa", "en": "en"}
BIAS = ("Gym dashboard command. Words: member, add member, payment, record payment, renew, plan, dues, expiring, "
        "check-in, QR, attendance, staff, trainer, WhatsApp, UPI, report, settings, freeze, DUMBBEL.")

# id: (label, where, what it means) — "action:x" opens that form in the dashboard
ACTIONS = {
    "overview": ("Dashboard home", "/admin", "the home / overview / today's numbers page"),
    "members": ("Members", "/admin/members", "the list of all members"),
    "members_dues": ("Members with dues", "/admin/members?status=dues", "members who owe money / pending payment"),
    "members_expiring": ("Expiring members", "/admin/members?status=expiring", "members whose plan ends soon / renewals due"),
    "members_expired": ("Expired members", "/admin/members?status=expired", "members whose plan has ended"),
    "members_away": ("Away 14+ days", "/admin/members?status=away", "members who stopped coming / not visited"),
    "members_frozen": ("Frozen members", "/admin/members?status=frozen", "members on hold / frozen plans"),
    "members_new": ("New this month", "/admin/members?status=new_month", "members who joined this month"),
    "members_pt": ("Personal training", "/admin/members?status=pt", "personal training members"),
    "members_not_on_app": ("Not on app", "/admin/members?status=not_on_app", "members who haven't installed the app"),
    "member_search": ("Find a member", "/admin/members?q=", "open / find / search a specific member by name"),
    "add_member": ("Add a member", "action:addMember", "add / join / register a new member (also 'how do I add a member')"),
    "record_payment": ("Record a payment", "action:payment", "record / take / collect a payment or fees"),
    "renew": ("Give or renew a plan", "action:assign", "renew a membership / give or assign a plan"),
    "scan": ("Scan a member’s QR", "action:scan", "scan a member QR / check someone in"),
    "add_staff": ("Add staff", "action:staff", "add a staff member / trainer / receptionist"),
    "plans": ("Membership Plans", "/admin/plans", "membership plans, prices, offers, create a plan"),
    "memberships": ("Memberships", "/admin/memberships", "all memberships list"),
    "payments": ("Payments", "/admin/payments", "payment history / collections / receipts"),
    "upi": ("UPI to verify", "/admin/upi", "UPI payments to check / verify"),
    "checkin_qr": ("Check-in QR poster", "/admin/checkin-qr", "the check-in QR poster / print QR"),
    "checkin_desk": ("Check-in desk", "/admin/checkins", "today's check-ins / check-in desk"),
    "attendance": ("Attendance", "/admin/attendance", "attendance by day / who came"),
    "staff": ("Staff & Roles", "/admin/staff", "staff list / roles / staff attendance"),
    "profile": ("Gym Profile", "/admin/profile", "gym profile, logo, photos, timings, address"),
    "whatsapp": ("WhatsApp", "/admin/whatsapp", "WhatsApp link, reminders, automation, messages"),
    "reports": ("Reports & Analytics", "/admin/reports", "reports, analytics, export"),
    "settings": ("Settings", "/admin/settings", "settings, UPI ID"),
    "import": ("Import members", "/admin/import", "import members from Excel / sheet"),
    "visits": ("Visit requests", "/admin/visits", "visit / trial requests"),
    "notifications": ("Notifications", "/admin/notifications", "notifications"),
}

SYSTEM = """You turn a gym owner's spoken command into ONE dashboard action. They speak any Indian language (Telugu,
Hindi, Tamil, Kannada, Malayalam, Marathi, Bengali, Gujarati, Punjabi) or English, in native script or Roman letters,
often mixed with English words ("member ni add cheyyi", "payment record karo").

Actions (id: meaning):
{actions}

Rules:
- If they want to DO or OPEN something — including "how do I add a member" style phrasing — pick the action that opens it.
- If they name a member ("Ravi profile open cheyyi", "Ravi ka payment dekho"), put the name in member_name (Roman
  letters, as a person would type it). With no clear action, use member_search.
- If it is a question about numbers or advice ("ee nela entha collect ayyindi?", "kitne members aaye aaj?"),
  use type "ask" and write the question in clear English in question_en.
- If you can't tell, use type "unknown".
Reply ONLY with JSON: {{"type": "action"|"ask"|"unknown", "action": "<id or null>", "member_name": "<or null>",
"question_en": "<or null>", "heard_en": "<the command in short English>"}}

Examples:
"member ni elaa add cheyyali" → {{"type":"action","action":"add_member","member_name":null,"question_en":null,"heard_en":"How do I add a member"}}
"మెంబర్ ని యాడ్ చేయి" → {{"type":"action","action":"add_member","member_name":null,"question_en":null,"heard_en":"Add a member"}}
"naye member ko jodo" → {{"type":"action","action":"add_member","member_name":null,"question_en":null,"heard_en":"Add a new member"}}
"Ravi ka payment record karo" → {{"type":"action","action":"record_payment","member_name":"Ravi","question_en":null,"heard_en":"Record Ravi's payment"}}
"dues unna vallu evaru" → {{"type":"action","action":"members_dues","member_name":null,"question_en":null,"heard_en":"Who has dues"}}
"ಪ್ಲಾನ್ ಬೆಲೆ ಬದಲಾಯಿಸು" → {{"type":"action","action":"plans","member_name":null,"question_en":null,"heard_en":"Change plan price"}}
"பணம் வரவு பதிவு செய்" → {{"type":"action","action":"record_payment","member_name":null,"question_en":null,"heard_en":"Record a payment"}}
"QR poster print cheyyali" → {{"type":"action","action":"checkin_qr","member_name":null,"question_en":null,"heard_en":"Print the QR poster"}}
"ee nela entha collection ayyindi" → {{"type":"ask","action":null,"member_name":null,"question_en":"How much did we collect this month?","heard_en":"How much was collected this month"}}
"Suresh profile kholo" → {{"type":"action","action":"member_search","member_name":"Suresh","question_en":null,"heard_en":"Open Suresh's profile"}}"""

# Keyword backup (when the AI is unavailable): words people actually say, in several languages and scripts.
WORDS = {
    "add": ["add", "jodo", "jod", "jodi", "jodna", "kalupu", "kalapu", "cherchu", "serkka", "serthu", "sēr", "joḍisu", "jodisu", "seru", "new member",
            "naya", "naye", "kotha", "puthu", "hosa", "యాడ్", "చేర్చు", "కొత్త", "जोड़", "नया", "नए", "சேர்", "புதிய", "ಸೇರಿಸು", "ಹೊಸ", "ചേർക്ക", "പുതിയ"],
    "member": ["member", "members", "sabhya", "sadasya", "సభ్య", "మెంబర్", "मेंबर", "सदस्य", "உறுப்பினர்", "மெம்பர்", "ಸದಸ್ಯ", "ಮೆಂಬರ್", "അംഗ"],
    "payment": ["payment", "pay", "fee", "fees", "dabbu", "paisa", "paise", "rupay", "hana", "kaasu", "panam", "duddu", "కట్టు", "డబ్బు", "చెల్లింపు",
                "पेमेंट", "पैसा", "पैसे", "भुगतान", "பணம்", "கட்டணம்", "ಹಣ", "ಪಾವತಿ", "പണം"],
    "renew": ["renew", "renewal", "punah", "malli", "thirigi", "రిన్యూ", "మళ్ళీ", "रिन्यू", "नवीनीकरण", "புதுப்பி", "ನವೀಕರಿಸು", "പുതുക്ക", "assign", "plan ivvu", "plan do"],
    "dues": ["dues", "due", "baaki", "baki", "pending", "bakaya", "bakī", "బాకీ", "బకాయి", "बाकी", "बकाया", "நிலுவை", "பாக்கி", "ಬಾಕಿ", "കുടിശ്ശിക"],
    "expiring": ["expiring", "expire", "expiry", "ending", "aipothundi", "ending soon", "ఎక్స్పైర్", "खत्म", "முடிவு", "ಮುಗಿ"],
    "away": ["not coming", "raatledu", "ratledu", "nahi aa", "nahi aaye", "away", "absent", "రావట్లేదు", "नहीं आ", "வரவில்லை", "ಬರುತ್ತಿಲ್ಲ"],
    "plan": ["plan", "plans", "price", "rate", "offer", "ప్లాన్", "ధర", "प्लान", "कीमत", "திட்டம்", "விலை", "ಪ್ಲಾನ್", "ಬೆಲೆ"],
    "qr": ["qr", "poster", "scan", "స్కాన్", "स्कैन", "ஸ்கேன்", "ಸ್ಕ್ಯಾನ್"],
    "staff": ["staff", "trainer", "receptionist", "manager", "స్టాఫ్", "ट्रेनर", "स्टाफ", "பணியாளர்", "ಸಿಬ್ಬಂದಿ"],
    "whatsapp": ["whatsapp", "whats app", "reminder", "వాట్సాప్", "व्हाट्सएप", "வாட்ஸ்அப்", "ವಾಟ್ಸಾಪ್"],
    "attendance": ["attendance", "hajari", "haajari", "హాజరు", "हाजिरी", "उपस्थिति", "வருகை", "ಹಾಜರಿ"],
    "report": ["report", "reports", "analytics", "రిపోర్ట్", "रिपोर्ट", "அறிக்கை", "ವರದಿ"],
    "upi": ["upi", "utr", "gpay", "phonepe", "paytm"],
    "import": ["import", "excel", "sheet"],
    "settings": ["settings", "setting", "సెట్టింగ్", "सेटिंग"],
    "profile": ["gym profile", "logo", "photos", "timings", "address"],
    "frozen": ["freeze", "frozen", "hold", "ఫ్రీజ్", "फ्रीज"],
    "question": ["entha", "enta", "kitna", "kitne", "kitni", "evvaru", "evaru", "kaun", "yaaru", "evaru", "ethra", "how much", "how many", "who",
                 "ఎంత", "ఎవరు", "कितना", "कितने", "कौन", "எவ்வளவு", "யார்", "ಎಷ್ಟು", "ಯಾರು", "എത്ര", "ആര്"],
}


def _has(text: str, key: str) -> bool:
    return any(w in text for w in WORDS[key])


def keyword_intent(text: str) -> dict:
    t = (text or "").lower()
    pick = None
    if _has(t, "dues"):
        pick = "members_dues"
    elif _has(t, "payment") and not _has(t, "question"):
        pick = "record_payment"
    elif _has(t, "renew"):
        pick = "renew"
    elif _has(t, "add") and _has(t, "staff"):
        pick = "add_staff"
    elif _has(t, "add") and (_has(t, "member") or "add" in t):
        pick = "add_member"
    elif _has(t, "expiring"):
        pick = "members_expiring"
    elif _has(t, "away"):
        pick = "members_away"
    elif _has(t, "frozen"):
        pick = "members_frozen"
    elif _has(t, "plan"):
        pick = "plans"
    elif _has(t, "qr"):
        pick = "checkin_qr" if "poster" in t or "print" in t else "scan"
    elif _has(t, "whatsapp"):
        pick = "whatsapp"
    elif _has(t, "attendance"):
        pick = "attendance"
    elif _has(t, "staff"):
        pick = "staff"
    elif _has(t, "report"):
        pick = "reports"
    elif _has(t, "upi"):
        pick = "upi"
    elif _has(t, "import"):
        pick = "import"
    elif _has(t, "settings"):
        pick = "settings"
    elif _has(t, "profile"):
        pick = "profile"
    elif _has(t, "member"):
        pick = "members"
    if _has(t, "question") and pick in (None, "members", "attendance", "payments"):
        return {"type": "ask", "action": None, "member_name": None, "question_en": text, "heard_en": None, "by": "keywords"}
    if pick:
        return {"type": "action", "action": pick, "member_name": None, "question_en": None, "heard_en": None, "by": "keywords"}
    if _has(t, "question"):
        return {"type": "ask", "action": None, "member_name": None, "question_en": text, "heard_en": None, "by": "keywords"}
    return {"type": "unknown", "action": None, "member_name": None, "question_en": None, "heard_en": None, "by": "keywords"}


def _llm(text: str) -> dict:
    sysmsg = SYSTEM.format(actions="\n".join(f"- {k}: {v[2]}" for k, v in ACTIONS.items()))
    msgs = [{"role": "system", "content": sysmsg}, {"role": "user", "content": text}]
    if settings.groq_api_key:
        # the small fast model first: commands are short, and it keeps the big model's per-minute limit for chat
        return ai.chat_json(msgs, max_tokens=300, temperature=0.1,
                            models=[settings.groq_fallback_model or "openai/gpt-oss-20b", settings.groq_model or ai.DEFAULT_MODEL])
    out, _ = ai.ask(msgs, max_tokens=300, temperature=0.1)
    m = re.search(r"\{.*\}", out, re.S)
    if not m:
        raise ai.AiUnavailable("no JSON")
    return json.loads(m.group(0))


def understand(text: str) -> dict:
    """Text in any language → what to open. Always returns a dict with type/action/label/to."""
    text = (text or "").strip()
    if not text:
        return {"type": "unknown"}
    try:
        it = _llm(text)
        it["by"] = "ai"
    except Exception as e:  # AI down or odd reply: keywords still catch the common commands
        log.info("voice intent via keywords: %s", str(e)[:120])
        it = keyword_intent(text)
    typ = it.get("type")
    act = it.get("action")
    name = (it.get("member_name") or "").strip() or None
    if typ == "action" and act not in ACTIONS:
        typ, act = ("action", "member_search") if name else ("unknown", None)
    out = {"type": typ if typ in ("action", "ask") else "unknown", "action": act, "member_name": name,
           "question": (it.get("question_en") or "").strip() or None, "heard_en": (it.get("heard_en") or "").strip() or None,
           "by": it.get("by")}
    if out["type"] == "action":
        label, to, _ = ACTIONS[act]
        if name and act in ("member_search", "record_payment", "renew", "members"):
            # with a name, show that member so the owner taps the right person (we never guess between two Ravis)
            out.update(action="member_search", label=f"Find “{name}”", to="/admin/members?q=" + quote(name))
        else:
            out.update(label=label, to=to)
    elif out["type"] == "ask" and not out["question"]:
        out["question"] = text
    return out


def transcribe(audio: bytes, filename: str, content_type: str, lang: str = "auto") -> str:
    """Speech → text (Whisper large-v3 on Groq). Raises ai.AiUnavailable when voice isn't set up or fails."""
    if not settings.groq_api_key:
        raise ai.AiUnavailable("Voice needs GROQ_API_KEY on the server.")
    data = {"model": "whisper-large-v3", "response_format": "json", "temperature": "0", "prompt": BIAS}
    code = LANGS.get(lang or "auto")
    if code:
        data["language"] = code
    try:
        r = httpx.post(WHISPER_URL, data=data, files={"file": (filename or "voice.webm", audio, content_type or "audio/webm")},
                       headers={"Authorization": f"Bearer {settings.groq_api_key}"}, timeout=30)
        body = r.json()
    except Exception as e:
        raise ai.AiUnavailable(f"{type(e).__name__}: {e}")
    if r.status_code != 200:
        raise ai.AiUnavailable((body.get("error") or {}).get("message") or f"HTTP {r.status_code}")
    return (body.get("text") or "").strip()
