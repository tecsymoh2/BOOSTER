"""Shared helpers: Supabase, Orbit Growth, Techland STK, pricing, fulfilment."""
import datetime
import math
import os
import re
import secrets
import time

import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def env(k, d=""):
    return (os.getenv(k) or d).strip()


ORBIT_URL = env("ORBIT_API_URL", "https://orbitgrowth.co.ke/api/v2")
ORBIT_KEY = env("ORBIT_GROWTH_API_KEY")
TL_BASE = env("TECHLAND_BASE_URL", "https://techland-stk.vercel.app").rstrip("/")
TL_KEY = env("TECHLAND_KEY")
TL_WEBHOOK_SECRET = env("TECHLAND_WEBHOOK_SECRET")
SB_URL = env("SUPABASE_URL").rstrip("/")
SB_KEY = env("SUPABASE_SERVICE_KEY")
ADMIN_USER = env("ADMIN_USERNAME")
ADMIN_PASS = env("ADMIN_PASSWORD")
ADMIN_SECRET = env("ADMIN_SECRET")
SITE_NAME = env("SITE_NAME", "Booster")
WHATSAPP = env("SUPPORT_WHATSAPP", "254780307701")


def _float(k, d):
    try:
        return float(env(k, str(d)))
    except ValueError:
        return float(d)


RATE_TO_KES = _float("RATE_TO_KES", 1)      # set to e.g. 130 if Orbit prices are in USD
MIN_ORDER_KES = int(_float("MIN_ORDER_KES", 5))
MAX_ORDER_KES = 250000

# ---------------------------------------------------------------- utilities
_cache = {}


def cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _json(r):
    try:
        return r.json()
    except ValueError:
        return {"ok": False, "error": f"Bad response ({r.status_code})"}


def norm_phone(p):
    p = re.sub(r"[\s\-]", "", p or "")
    m = re.fullmatch(r"(?:\+?254|0)([71]\d{8})", p)
    return "254" + m.group(1) if m else None


def mask_phone(p):
    return (p[:6] + "***" + p[-3:]) if p and len(p) >= 9 else ""


def new_public_id():
    return "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))


# ---------------------------------------------------------------- Supabase
def db(method, table, params=None, body=None, prefer="return=representation"):
    if not SB_URL or not SB_KEY:
        raise RuntimeError("Supabase is not configured")
    h = {"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}", "Content-Type": "application/json"}
    if prefer:
        h["Prefer"] = prefer
    r = requests.request(method, f"{SB_URL}/rest/v1/{table}", params=params, json=body, headers=h, timeout=20)
    if r.status_code >= 300:
        raise RuntimeError(f"DB {r.status_code}: {r.text[:300]}")
    return r.json() if r.text else []


DEFAULTS = {"markup": "30", "announcement": "", "maintenance": "0", "hidden": ""}


def get_settings():
    def load():
        d = dict(DEFAULTS)
        try:
            for r in db("GET", "settings", {"select": "key,value"}):
                d[r["key"]] = r["value"] or ""
        except Exception:
            pass
        return d
    return cached("settings", 20, load)


def save_settings(d):
    rows = [{"key": k, "value": str(v)} for k, v in d.items() if k in DEFAULTS]
    if rows:
        db("POST", "settings", {"on_conflict": "key"}, rows,
           prefer="resolution=merge-duplicates,return=representation")
    _cache.pop("settings", None)


# ---------------------------------------------------------------- Orbit Growth
def orbit(payload, idem=None):
    if not ORBIT_KEY:
        return {"error": "ORBIT_GROWTH_API_KEY is not configured"}, 500
    h = {"Idempotency-Key": idem} if idem else {}
    try:
        r = requests.post(ORBIT_URL, data={"key": ORBIT_KEY, **payload}, headers=h, timeout=30)
        return _json(r), r.status_code
    except requests.RequestException as e:
        return {"error": f"Upstream failed: {e}"}, 502


def get_services():
    def load():
        d, _ = orbit({"action": "services"})
        if not isinstance(d, list):
            raise RuntimeError("Could not load services")
        return d
    return cached("services", 300, load)


def _mult():
    try:
        m = float(get_settings().get("markup") or 0)
    except ValueError:
        m = 0
    return (1 + max(m, 0) / 100.0) * RATE_TO_KES


def _hidden():
    return {x.strip() for x in get_settings().get("hidden", "").split(",") if x.strip()}



# ---------------------------------------------------------------- platform / type detection
PLATFORMS = [
    ("Instagram", "📸", "linear-gradient(135deg,#f58529,#dd2a7b 50%,#8134af)", r"instagram|\binsta\b|\big\b"),
    ("TikTok", "🎵", "#111111", r"tiktok|tik tok"),
    ("WhatsApp", "💬", "#25d366", r"whatsapp"),
    ("Facebook", "👍", "#1877f2", r"facebook|\bfb\b"),
    ("YouTube", "▶️", "#ff0000", r"youtube|\byt\b"),
    ("X (Twitter)", "✖️", "#14171a", r"twitter|tweet|x\.com|\bx (followers|likes|views|retweets|reposts|impressions|polls?)"),
    ("Telegram", "✈️", "#229ed9", r"telegram"),
    ("Snapchat", "👻", "#f7d000", r"snapchat|\bsnap\b"),
    ("Spotify", "🎧", "#1db954", r"spotify"),
    ("LinkedIn", "💼", "#0a66c2", r"linkedin"),
    ("Twitch", "🎮", "#9146ff", r"twitch"),
    ("Threads", "🧵", "#14171a", r"threads"),
    ("Pinterest", "📌", "#e60023", r"pinterest"),
    ("Discord", "👾", "#5865f2", r"discord"),
    ("Music", "🎶", "#ff5500", r"soundcloud|audiomack|boomplay|apple music|deezer|music"),
    ("Google", "⭐", "#4285f4", r"google|maps|review"),
    ("Website", "🌐", "#0ea5e9", r"website|traffic|seo|web "),
]
TYPES = [
    ("Followers", r"follower|\bfans?\b"), ("Subscribers", r"subscriber"), ("Members", r"member|\bjoin"),
    ("Comments", r"comment"), ("Shares", r"share|repost|retweet|forward"), ("Saves", r"\bsaves?\b"),
    ("Reactions", r"reaction|emoji|\bvotes?\b|poll"), ("Likes", r"like|heart"),
    ("Views", r"view|impression|watch|\bplays?\b|stream|listen"),
]
OTHER_PLATFORM = ("Other", "✨", "#6366f1", "")


def detect_platform(category, name):
    for text in (category.lower(), name.lower()):
        for p in PLATFORMS:
            if re.search(p[3], text):
                return p[0]
    return "Other"


def detect_type(category, name):
    text = f"{category} {name}".lower()
    for label, rx in TYPES:
        if re.search(rx, text):
            return label
    return "Other"


def platform_summary(services):
    counts = {}
    for s in services:
        counts[s["platform"]] = counts.get(s["platform"], 0) + 1
    meta = {p[0]: p for p in PLATFORMS}
    meta["Other"] = OTHER_PLATFORM
    out = [{"name": n, "icon": meta[n][1], "color": meta[n][2], "count": k} for n, k in counts.items()]
    return sorted(out, key=lambda x: (x["name"] == "Other", -x["count"]))


def public_services():
    mult, hidden, out = _mult(), _hidden(), []
    for x in get_services():
        sid = str(x.get("service"))
        if sid in hidden:
            continue
        try:
            name, cat = str(x.get("name", "")), str(x.get("category") or "Other")
            out.append({"id": sid, "name": name, "category": cat, "platform": detect_platform(cat, name),
                        "type": detect_type(cat, name), "price": float(x["rate"]) * mult,
                        "min": int(float(x["min"])), "max": int(float(x["max"]))})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def find_service(sid):
    if sid in _hidden():
        return None
    for x in get_services():
        if str(x.get("service")) == sid:
            return x
    return None


def price_for(svc, qty):
    amt = math.ceil(float(svc["rate"]) / 1000.0 * qty * _mult())
    return max(amt, MIN_ORDER_KES)


# ---------------------------------------------------------------- Techland
def tl_create(phone, amount, reference, external_ref, idem):
    if not TL_KEY:
        return {"ok": False, "error": "Payments are not configured"}, 500
    try:
        r = requests.post(f"{TL_BASE}/api/v1/payments",
                          json={"phone": phone, "amount": amount, "reference": reference, "external_ref": external_ref},
                          headers={"Authorization": f"Bearer {TL_KEY}", "Idempotency-Key": idem}, timeout=30)
        return _json(r), r.status_code
    except requests.RequestException as e:
        return {"ok": False, "error": f"Payment service unreachable: {e}"}, 502


def tl_get(pid):
    try:
        r = requests.get(f"{TL_BASE}/api/v1/payments/{pid}", headers={"Authorization": f"Bearer {TL_KEY}"}, timeout=20)
        return _json(r)
    except requests.RequestException:
        return {"ok": False}


# ---------------------------------------------------------------- orders
def patch(oid, fields, cond=None):
    params = {"id": f"eq.{oid}"}
    params.update(cond or {})
    fields = dict(fields, updated_at=now())
    return db("PATCH", "orders", params, fields)


def get_order(pid):
    rows = db("GET", "orders", {"public_id": f"eq.{pid}", "select": "*"})
    return rows[0] if rows else None


def fulfill(o):
    """Place the order with Orbit after payment is confirmed. Idempotent via the order's public id."""
    d, _ = orbit({"action": "add", "service": o["service_id"], "link": o["link"], "quantity": o["quantity"]},
                 idem=o["public_id"])
    if isinstance(d, dict) and d.get("order"):
        rows = patch(o["id"], {"status": "processing", "orbit_order": str(d["order"]), "orbit_error": None})
    else:
        rows = patch(o["id"], {"status": "paid_unfulfilled", "orbit_error": str(d)[:500]})
    return rows[0] if rows else o


def reconcile(o):
    """Ask Techland for the real payment state and move the order forward (safe to call repeatedly)."""
    if o["status"] != "awaiting_payment" or not o.get("pay_id"):
        return o
    p = (tl_get(o["pay_id"]) or {}).get("payment")
    if not p:
        return o
    st = p.get("status")
    if st == "SUCCESS":
        if int(p.get("amount", 0)) != int(o["amount"]):
            rows = patch(o["id"], {"status": "payment_review", "notes": "Amount mismatch on payment"},
                         {"status": "eq.awaiting_payment"})
            return rows[0] if rows else o
        rows = patch(o["id"], {"status": "paid", "receipt": p.get("receipt"), "paid_at": now()},
                     {"status": "eq.awaiting_payment"})   # atomic claim: only one caller wins
        return fulfill(rows[0]) if rows else (get_order(o["public_id"]) or o)
    if st in ("FAILED", "CANCELLED"):
        rows = patch(o["id"], {"status": "payment_failed", "pay_message": p.get("message") or st},
                     {"status": "eq.awaiting_payment"})
        return rows[0] if rows else o
    return o


def refresh_orbit(o):
    if not o.get("orbit_order") or o["status"] not in ("processing", "paid", "partial"):
        return o
    d, _ = orbit({"action": "status", "order": o["orbit_order"]})
    if isinstance(d, dict) and "status" not in d and str(o["orbit_order"]) in d:
        d = d[str(o["orbit_order"])]
    raw = str(d.get("status", "")).strip() if isinstance(d, dict) else ""
    if not raw:
        return o
    new = {"completed": "completed", "partial": "partial", "canceled": "canceled",
           "cancelled": "canceled", "refunded": "canceled"}.get(raw.lower(), "processing")
    try:
        remains = int(float(d.get("remains")))
    except (TypeError, ValueError):
        remains = None
    rows = patch(o["id"], {"status": new, "orbit_status": raw, "remains": remains})
    return rows[0] if rows else o


def stale(o, secs):
    try:
        t = datetime.datetime.fromisoformat(o["updated_at"].replace("Z", "+00:00"))
        return (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() > secs
    except Exception:
        return True
