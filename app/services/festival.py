"""Global festival effects for gym dashboards, toggled from the executive console."""
import json
from sqlalchemy.orm import Session

from app.models import PlatformSetting
from app.services.cache import cache
from app.utils import iso, utcnow

SETTING_KEY = "festival_theme"
CACHE_KEY = "platform:festival_theme"
CACHE_TTL = 60

FESTIVALS = [
    {"key": "christmas", "label": "Christmas", "default_greeting": "Merry Christmas", "description": "Gentle drifting snow motes & subtle frost accent"},
    {"key": "new_year", "label": "New Year", "default_greeting": "Happy New Year", "description": "Subtle champagne gold micro-sparkles"},
    {"key": "diwali", "label": "Diwali", "default_greeting": "Happy Diwali", "description": "Warm golden floating embers & soft diya glow"},
    {"key": "holi", "label": "Holi", "default_greeting": "Happy Holi", "description": "Ultra-soft translucent pastel motes"},
    {"key": "pongal", "label": "Pongal / Sankranti", "default_greeting": "Happy Pongal", "description": "Warm harvest gold shimmer"},
    {"key": "ugadi", "label": "Ugadi / Gudi Padwa", "default_greeting": "Happy Ugadi", "description": "Delicate marigold & ivory floating petals"},
    {"key": "eid", "label": "Eid", "default_greeting": "Eid Mubarak", "description": "Soft silver & gold starlight shimmer"},
    {"key": "onam", "label": "Onam", "default_greeting": "Happy Onam", "description": "Minimal floral gold & ivory glow"},
    {"key": "navratri", "label": "Navratri / Dussehra", "default_greeting": "Happy Dussehra", "description": "Warm amber & crimson floating sparks"},
    {"key": "republic_day", "label": "Republic Day", "default_greeting": "Happy Republic Day", "description": "Minimal tricolor hairline & subtle motes"},
    {"key": "independence_day", "label": "Independence Day", "default_greeting": "Happy Independence Day", "description": "Minimal tricolor hairline & subtle motes"},
]
FESTIVAL_KEYS = {f["key"] for f in FESTIVALS}


def get_festival(db: Session, *, use_cache: bool = True) -> dict:
    if use_cache:
        hit = cache.get(CACHE_KEY)
        if hit:
            try:
                return json.loads(hit)
            except Exception:
                pass
    out = {"enabled": False, "festival": "christmas", "greeting": "", "updated_at": None}
    try:
        row = db.get(PlatformSetting, SETTING_KEY)
        if row and isinstance(row.value, dict):
            v = row.value
            fest = v.get("festival") if v.get("festival") in FESTIVAL_KEYS else "christmas"
            out = {
                "enabled": bool(v.get("enabled")),
                "festival": fest,
                "greeting": str(v.get("greeting") or "")[:80],
                "updated_at": iso(row.updated_at),
            }
    except Exception:
        pass
    if use_cache:
        cache.set(CACHE_KEY, json.dumps(out), ttl=CACHE_TTL)
    return out


def set_festival(db: Session, *, enabled: bool, festival: str, greeting: str | None, user_id: str) -> dict:
    clean_greeting = (greeting or "").strip()[:80]
    payload = {"enabled": bool(enabled), "festival": festival, "greeting": clean_greeting}
    row = db.get(PlatformSetting, SETTING_KEY)
    now = utcnow()
    if row:
        row.value = payload
        row.updated_by = user_id
        row.updated_at = now
    else:
        row = PlatformSetting(key=SETTING_KEY, value=payload, updated_by=user_id, updated_at=now)
        db.add(row)
    db.commit()
    out = {**payload, "updated_at": iso(now)}
    cache.set(CACHE_KEY, json.dumps(out), ttl=CACHE_TTL)
    return out
