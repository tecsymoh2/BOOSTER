"""Shared helpers: Supabase, Orbit Growth, Techland STK, pricing, fulfilment."""
import datetime
import json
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
DATABASE_URL = env("DATABASE_URL") or env("POSTGRES_URL") or env("POSTGRES_URL_NON_POOLING")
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


# ---------------------------------------------------------------- Database (Postgres via DATABASE_URL)
SCHEMA = """
create table if not exists orders (
  id uuid primary key default gen_random_uuid(),
  public_id text unique not null,
  service_id text not null,
  service_name text,
  link text not null,
  quantity int not null,
  amount int not null,
  phone text not null,
  ip text,
  status text not null default 'awaiting_payment',
  pay_id text,
  pay_message text,
  receipt text,
  orbit_order text,
  orbit_status text,
  orbit_error text,
  remains int,
  notes text,
  created_at timestamptz not null default now(),
  paid_at timestamptz,
  updated_at timestamptz not null default now()
);
create index if not exists orders_status_idx on orders(status);
create index if not exists orders_created_idx on orders(created_at desc);
create index if not exists orders_phone_idx on orders(phone);
create index if not exists orders_pay_idx on orders(pay_id);
create table if not exists settings (key text primary key, value text);
alter table orders add column if not exists coupon text;
alter table orders add column if not exists discount int not null default 0;
alter table orders add column if not exists items jsonb;
alter table orders add column if not exists meta jsonb;
alter table orders add column if not exists refund_amount int;
alter table orders add column if not exists refunded_at timestamptz;
create table if not exists coupons (
  code text primary key,
  kind text not null default 'percent',
  value int not null,
  max_uses int,
  used_count int not null default 0,
  min_amount int not null default 0,
  expires_at timestamptz,
  active boolean not null default true,
  one_per_phone boolean not null default true,
  created_at timestamptz not null default now()
);
create table if not exists bundles (
  id uuid primary key default gen_random_uuid(),
  name text not null,
  description text,
  icon text,
  link_label text,
  discount int not null default 0,
  items jsonb not null,
  active boolean not null default true,
  sort int not null default 0,
  created_at timestamptz not null default now()
);
create table if not exists service_overrides (
  service_id text primary key,
  display_name text,
  note text,
  pinned boolean not null default false,
  markup int
);
create table if not exists pro_services (
  uid text primary key,
  id int not null,
  provider text not null,
  name text not null,
  category text,
  platform text,
  type text,
  price_xd double precision,
  price_ksh double precision,
  min int,
  max int,
  synced_at timestamptz not null default now()
);
create index if not exists pro_services_pt_idx on pro_services(platform, type);
alter table pro_services enable row level security;
create table if not exists profiles (
  user_id text primary key,
  email text not null,
  username text not null,
  username_lc text not null,
  verified boolean not null default false,
  last_seen timestamptz not null default now(),
  created_at timestamptz not null default now()
);
create unique index if not exists profiles_username_idx on profiles(username_lc);
create unique index if not exists profiles_email_idx on profiles(email);
create table if not exists login_links (
  token_hash text primary key,
  user_id text not null,
  expires_at timestamptz not null,
  used boolean not null default false,
  created_at timestamptz not null default now()
);
alter table orders add column if not exists user_id text;
create index if not exists orders_user_idx on orders(user_id);
alter table profiles enable row level security;
alter table login_links enable row level security;
alter table service_overrides add column if not exists description text;
alter table pro_services add column if not exists description text;
alter table orders add column if not exists notified text;
alter table service_overrides enable row level security;
alter table orders enable row level security;
alter table settings enable row level security;
alter table coupons enable row level security;
alter table bundles enable row level security;
"""
_conn = None
_schema_ok = False
_ID = re.compile(r"^[a-z_][a-z0-9_]*$")


def _ident(x):
    x = str(x).strip()
    if not _ID.match(x):
        raise RuntimeError(f"DB bad identifier {x!r}")
    return x


def _clean(row):
    out = {}
    for k, v in row.items():
        if isinstance(v, (datetime.datetime, datetime.date)):
            v = v.isoformat()
        elif v is not None and not isinstance(v, (str, int, float, bool, list, dict)):
            v = str(v)          # uuid, decimal ...
        out[k] = v
    return out


def _connect():
    if not DATABASE_URL:
        raise RuntimeError("DB not configured: DATABASE_URL is missing")
    import psycopg2
    import psycopg2.extras
    conn = psycopg2.connect(DATABASE_URL, connect_timeout=10, cursor_factory=psycopg2.extras.RealDictCursor)
    conn.autocommit = True
    return conn


def _run(sql, vals=()):
    """Run one statement on a reused connection (auto-creates the tables on first use)."""
    global _conn, _schema_ok
    import psycopg2
    for attempt in (1, 2):
        try:
            if _conn is None or _conn.closed:
                _conn, _schema_ok = _connect(), False
            if not _schema_ok:
                with _conn.cursor() as cur:
                    cur.execute(SCHEMA)
                _schema_ok = True
            with _conn.cursor() as cur:
                cur.execute(sql, vals)
                return [_clean(r) for r in cur.fetchall()] if cur.description else []
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
            _conn = None
            if attempt == 2:
                raise RuntimeError(f"DB connection failed: {str(e).strip()}"[:300])
        except psycopg2.Error as e:
            raise RuntimeError(f"DB {e.pgcode}: {str(e).strip()[:250]}")


_OPS = {"eq": "=", "gte": ">=", "gt": ">", "lte": "<=", "lt": "<"}


def _where(params):
    clauses, vals = [], []
    for k, v in params.items():
        if k in ("select", "order", "limit", "offset", "on_conflict"):
            continue
        if k == "or":
            sub = []
            for part in str(v).strip("()").split(","):
                col, op, pat = part.split(".", 2)
                if op != "ilike":
                    raise RuntimeError("DB unsupported filter")
                sub.append(f"{_ident(col)}::text ILIKE %s")
                vals.append(pat.replace("*", "%"))
            clauses.append("(" + " OR ".join(sub) + ")")
            continue
        col, (op, _, val) = _ident(k), str(v).partition(".")
        if op in _OPS:
            clauses.append(f"{col} {_OPS[op]} %s")
            vals.append(val)
        elif op == "in":
            clauses.append(f"{col} = ANY(%s)")
            vals.append([x for x in val.strip("()").split(",") if x])
        elif op == "is" and val == "null":
            clauses.append(f"{col} IS NULL")
        else:
            raise RuntimeError("DB unsupported filter")
    return " AND ".join(clauses), vals


def _val(v):
    if isinstance(v, (list, dict)):
        from psycopg2.extras import Json
        return Json(v)
    return v


def db(method, table, params=None, body=None, prefer=None):
    """Small query helper: GET = select, POST = insert/upsert, PATCH = update. Always returns rows (list of dicts)."""
    params = params or {}
    t = _ident(table)
    if t not in ("orders", "settings", "coupons", "bundles", "service_overrides", "pro_services", "profiles", "login_links"):
        raise RuntimeError("DB unknown table")
    if method == "GET":
        sel = params.get("select", "*")
        cols = "*" if sel == "*" else ", ".join(_ident(c) for c in sel.split(","))
        sql, (w, vals) = f"SELECT {cols} FROM {t}", _where(params)
        if w:
            sql += " WHERE " + w
        if params.get("order"):
            col, _, d = params["order"].partition(".")
            sql += f" ORDER BY {_ident(col)} {'DESC' if d == 'desc' else 'ASC'}"
        if params.get("limit"):
            sql += f" LIMIT {int(params['limit'])}"
        if params.get("offset"):
            sql += f" OFFSET {int(params['offset'])}"
        return _run(sql, vals)
    if method == "POST":
        rows = body if isinstance(body, list) else [body]
        cols = [_ident(c) for c in rows[0]]
        ph = "(" + ",".join(["%s"] * len(cols)) + ")"
        sql = f"INSERT INTO {t} ({', '.join(cols)}) VALUES " + ",".join([ph] * len(rows))
        if params.get("on_conflict"):
            key = _ident(params["on_conflict"])
            sql += f" ON CONFLICT ({key}) DO UPDATE SET " + ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c != key)
        return _run(sql + " RETURNING *", [_val(r[c]) for r in rows for c in cols])
    if method == "PATCH":
        keys = [_ident(k) for k in body]
        sql, (w, wvals) = f"UPDATE {t} SET " + ", ".join(f"{k} = %s" for k in keys), _where(params)
        if w:
            sql += " WHERE " + w
        return _run(sql + " RETURNING *", [_val(x) for x in body.values()] + wvals)
    if method == "DELETE":
        sql, (w, vals) = f"DELETE FROM {t}", _where(params)
        if not w:
            raise RuntimeError("DB refusing delete without filter")
        return _run(sql + " WHERE " + w + " RETURNING *", vals)
    raise RuntimeError("DB unsupported method")


DEFAULTS = {"markup": "30", "announcement": "", "maintenance": "0", "hidden": "", "channel": "", "platform_markup": "{}",
            "pro_enabled": "1", "pro_base": "", "pro_key": "", "pro_markup": "30", "pro_xd_rate": "1.39",
            "pro_panel_markup": "30", "pro_boost_markup": "30", "pro_bots_on": "1", "pro_panels_on": "1", "pro_boosts_on": "1",
            "pro_sync_at": "", "pro_sync_count": "0"}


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


_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2300-\u23FF\u2190-\u21FF\uFE0F\u200D\u20E3]")


def slugify(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def tidy_name(name):
    """Remove emoji and stray separators from supplier names but keep every word."""
    parts = [re.sub(r"\s+", " ", p).strip(" -\u2013\u2014:\u2022") for p in _EMOJI.sub("", str(name)).split("|")]
    parts = [p for p in parts if p]
    return " | ".join(parts) if parts else str(name).strip()


def get_overrides():
    def load():
        try:
            return {r["service_id"]: r for r in db("GET", "service_overrides", {"select": "*"})}
        except Exception:  # noqa: BLE001
            return {}
    return cached("overrides", 20, load)


def display_name(x, ov=None):
    ov = ov if ov is not None else get_overrides().get(str(x.get("service")))
    if ov and (ov.get("display_name") or "").strip():
        return ov["display_name"].strip()
    return tidy_name(x.get("name", ""))


def _platform_markups():
    try:
        d = json.loads(get_settings().get("platform_markup") or "{}")
    except ValueError:
        return {}
    out = {}
    for k, v in (d.items() if isinstance(d, dict) else []):
        try:
            out[str(k)] = float(v)
        except (TypeError, ValueError):
            pass
    return out


def _mult_for(x):
    """Markup priority: this service, then its platform, then the store-wide markup."""
    ov = get_overrides().get(str(x.get("service")))
    if ov and ov.get("markup") is not None:
        m = float(ov["markup"])
    else:
        pm = _platform_markups().get(detect_platform(str(x.get("category") or ""), str(x.get("name") or "")))
        m = pm if pm is not None else (_mult() / RATE_TO_KES - 1) * 100
    return (1 + max(m, 0) / 100.0) * RATE_TO_KES


def _tri(v):
    if isinstance(v, bool):
        return v
    if v is None or str(v).strip() == "":
        return None
    return str(v).strip().lower() in ("1", "true", "yes")


def public_services():
    hidden, ovs, out = _hidden(), get_overrides(), []
    for x in get_services():
        sid = str(x.get("service"))
        if sid in hidden:
            continue
        try:
            name, cat = str(x.get("name", "")), str(x.get("category") or "Other")
            ov = ovs.get(sid) or {}
            desc = (ov.get("description") or str(x.get("description") or x.get("desc") or x.get("details") or "")).strip()[:600]
            parts = [p.strip() for p in display_name(x, ov).split("|") if p.strip()] or [name]
            out.append({"id": sid, "name": " \u00b7 ".join(parts), "title": parts[0], "tags": parts[1:],
                        "note": ov.get("note") or "", "desc": desc, "refill": _tri(x.get("refill")), "cancel": _tri(x.get("cancel")),
                        "stype": str(x.get("type") or "")[:30], "pinned": bool(ov.get("pinned")), "category": cat,
                        "platform": detect_platform(cat, name), "type": detect_type(cat, name),
                        "price": float(x["rate"]) * _mult_for(x), "min": int(float(x["min"])), "max": int(float(x["max"]))})
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda s: not s["pinned"])
    return out


def find_service(sid):
    if sid in _hidden():
        return None
    for x in get_services():
        if str(x.get("service")) == sid:
            return x
    return None


def price_for(svc, qty):
    return max(math.ceil(float(svc["rate"]) / 1000.0 * qty * _mult_for(svc)), MIN_ORDER_KES)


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
    rows = db("PATCH", "orders", params, fields)
    if rows and "status" in fields:
        notify_order(rows[0])
    return rows


def get_order(pid):
    rows = db("GET", "orders", {"public_id": f"eq.{pid}", "select": "*"})
    return rows[0] if rows else None


def fulfill(o):
    """Place the order (or each bundle item) with Orbit after payment is confirmed. Idempotent per order/item."""
    kind = (o.get("meta") or {}).get("kind")
    if kind in ("bot", "panel", "boost"):
        return {"bot": fulfill_bot, "panel": fulfill_panel, "boost": fulfill_boost}[kind](o)
    if o.get("items"):
        items, errs = o["items"], []
        for i, it in enumerate(items):
            if it.get("orbit_order"):
                continue
            d, _ = orbit({"action": "add", "service": it["service"], "link": o["link"], "quantity": it["quantity"]},
                         idem=f"{o['public_id']}-{i}")
            if isinstance(d, dict) and d.get("order"):
                it["orbit_order"] = str(d["order"])
            else:
                errs.append(f"{it['service']}: {str(d)[:120]}")
        placed = ",".join(i["orbit_order"] for i in items if i.get("orbit_order"))
        if errs:
            rows = patch(o["id"], {"status": "paid_unfulfilled", "items": items, "orbit_order": placed or None,
                                   "orbit_error": "; ".join(errs)[:500]})
        else:
            rows = patch(o["id"], {"status": "processing", "items": items, "orbit_order": placed, "orbit_error": None})
        return rows[0] if rows else o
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
        if rows and rows[0].get("coupon"):
            try:
                _run("UPDATE coupons SET used_count = used_count + 1 WHERE code = %s", [rows[0]["coupon"]])
            except Exception:  # noqa: BLE001
                pass
        return fulfill(rows[0]) if rows else (get_order(o["public_id"]) or o)
    if st in ("FAILED", "CANCELLED"):
        rows = patch(o["id"], {"status": "payment_failed", "pay_message": p.get("message") or st},
                     {"status": "eq.awaiting_payment"})
        if rows:
            strip_session(rows[0])
        return rows[0] if rows else o
    return o


def _norm_status(raw):
    return {"completed": "completed", "partial": "partial", "canceled": "canceled", "cancelled": "canceled",
            "refunded": "canceled"}.get(str(raw or "").strip().lower(), "processing")


def _orbit_statuses(ids):
    d, _ = orbit({"action": "status", "order": ",".join(ids)})
    out = {}
    if isinstance(d, dict):
        if "status" in d and len(ids) == 1:
            out[str(ids[0])] = d
        else:
            out = {str(k): v for k, v in d.items() if isinstance(v, dict)}
    return out


def _int(x):
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return None


def refresh_orbit(o):
    kind = (o.get("meta") or {}).get("kind")
    if kind == "bot":
        return refresh_bot(o)
    if kind == "boost":
        return refresh_boost(o)
    if kind == "panel":
        return o
    if not o.get("orbit_order") or o["status"] not in ("processing", "paid", "partial"):
        return o
    if o.get("items"):
        items = o["items"]
        ids = [str(i["orbit_order"]) for i in items if i.get("orbit_order")]
        st = _orbit_statuses(ids) if ids else {}
        for it in items:
            s = st.get(str(it.get("orbit_order")))
            if s and s.get("status"):
                it["status"], it["remains"] = str(s["status"]), _int(s.get("remains"))
        if len(ids) < len(items):
            rows = patch(o["id"], {"items": items})
            return rows[0] if rows else o
        states = [_norm_status(i.get("status")) for i in items]
        if all(s == "completed" for s in states):
            new = "completed"
        elif any(s == "processing" for s in states):
            new = "processing"
        elif all(s == "canceled" for s in states):
            new = "canceled"
        else:
            new = "partial"
        rows = patch(o["id"], {"items": items, "status": new})
        return rows[0] if rows else o
    st = _orbit_statuses([str(o["orbit_order"])])
    d = st.get(str(o["orbit_order"])) or {}
    raw = str(d.get("status", "")).strip()
    if not raw:
        return o
    rows = patch(o["id"], {"status": _norm_status(raw), "orbit_status": raw, "remains": _int(d.get("remains"))})
    return rows[0] if rows else o


def stale(o, secs):
    try:
        t = datetime.datetime.fromisoformat(o["updated_at"].replace("Z", "+00:00"))
        return (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() > secs
    except Exception:
        return True


# ---------------------------------------------------------------- quotes, coupons, bundles
PAIDISH = ("paid", "paid_unfulfilled", "processing", "completed", "partial", "canceled", "refunded")


def raw_price(svc, qty):
    return math.ceil(float(svc["rate"]) / 1000.0 * qty * _mult_for(svc))


def _parse_dt(s):
    try:
        return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def get_coupon(code):
    code = re.sub(r"[^A-Z0-9_-]", "", (code or "").upper())[:20]
    if not code:
        return None
    rows = db("GET", "coupons", {"code": f"eq.{code}", "select": "*"})
    return rows[0] if rows else None


def check_coupon(code, subtotal, phone=None):
    cp = get_coupon(code)
    if not cp or not cp.get("active"):
        raise ValueError("That promo code is not valid.")
    exp = _parse_dt(cp["expires_at"]) if cp.get("expires_at") else None
    if exp and exp < datetime.datetime.now(datetime.timezone.utc):
        raise ValueError("That promo code has expired.")
    if cp.get("max_uses") is not None and cp["used_count"] >= cp["max_uses"]:
        raise ValueError("That promo code has been fully used.")
    if subtotal < int(cp.get("min_amount") or 0):
        raise ValueError(f"This code needs an order of at least KES {cp['min_amount']}.")
    if cp.get("one_per_phone") and phone:
        used = db("GET", "orders", {"coupon": f"eq.{cp['code']}", "phone": f"eq.{phone}",
                                    "status": "in.(" + ",".join(PAIDISH) + ")", "select": "id", "limit": "1"})
        if used:
            raise ValueError("You have already used this promo code.")
    disc = subtotal * int(cp["value"]) // 100 if cp["kind"] == "percent" else min(int(cp["value"]), subtotal)
    return {"code": cp["code"], "discount": int(disc)}


def get_bundle(bid):
    if not re.fullmatch(r"[0-9a-f-]{36}", str(bid)):
        return None
    rows = db("GET", "bundles", {"id": f"eq.{bid}", "select": "*"})
    return rows[0] if rows else None


def price_bundle(bd):
    items, sub = [], 0
    for it in bd["items"]:
        svc = find_service(str(it["service"]))
        if not svc:
            raise ValueError("This bundle is temporarily unavailable.")
        qty = int(it["quantity"])
        if qty < int(float(svc["min"])) or qty > int(float(svc["max"])):
            raise ValueError("This bundle is temporarily unavailable.")
        raw = raw_price(svc, qty)
        sub += raw
        items.append({"service": str(svc["service"]), "name": str(svc["name"])[:120], "quantity": qty, "price": raw})
    disc = int(bd.get("discount") or 0)
    return {"items": items, "subtotal": sub, "total": max(math.ceil(sub * (100 - disc) / 100), MIN_ORDER_KES)}


def build_quote(b, phone=None):
    """Single source of truth for what a customer pays. Raises ValueError with a friendly message."""
    items, pro = None, None
    if b.get("pro_days"):
        try:
            days = int(b["pro_days"])
            cat = pro_catalog()
        except (TypeError, ValueError, RuntimeError):
            raise ValueError("Bot hosting is temporarily unavailable.")
        if not (pro_cfg()["enabled"] and pro_cfg()["bots_on"]):
            raise ValueError("Bot hosting is temporarily unavailable.")
        tier = next((t for t in cat["tiers"] if t["days"] == days), None)
        if not tier:
            raise ValueError("Choose a valid plan.")
        name, qty, sid, base = f"Bot hosting \u00b7 {tier['label']}", days, "bot", pro_tier_price(tier)
    elif b.get("pro_plan"):
        cfg = pro_cfg()
        if not (cfg["enabled"] and cfg["panels_on"]):
            raise ValueError("Panel servers are temporarily unavailable.")
        try:
            plan = next((p for p in pro_panels() if p["id"] == str(b["pro_plan"])), None)
        except RuntimeError:
            raise ValueError("Panel servers are temporarily unavailable.")
        if not plan:
            raise ValueError("Choose a valid panel plan.")
        name, qty, sid, base = f"Panel server \u00b7 {plan['name']}", 1, "panel", pro_plan_price(plan)
        pro = {"kind": "panel", "plan": plan["id"], "plan_name": plan["name"]}
    elif b.get("pro_boost"):
        cfg = pro_cfg()
        if not (cfg["enabled"] and cfg["boosts_on"]):
            raise ValueError("Boosts are temporarily unavailable.")
        row = get_boost(str(b["pro_boost"]))
        if not row:
            raise ValueError("That service is not available.")
        try:
            qty = int(b.get("quantity"))
        except (TypeError, ValueError):
            raise ValueError("Enter a valid quantity.")
        if qty < row["min"] or qty > row["max"]:
            raise ValueError(f"Quantity must be between {row['min']:,} and {row['max']:,}.")
        name = tidy_name(row["name"]).replace(" | ", " \u00b7 ")[:200]
        sid, base = "bwm-" + row["uid"], boost_price(row, qty)
        pro = {"kind": "boost", "bwm_id": row["id"], "provider": row["provider"]}
    elif b.get("bundle"):
        bd = get_bundle(str(b["bundle"]))
        if not bd or not bd.get("active"):
            raise ValueError("That bundle is not available.")
        q = price_bundle(bd)
        name, qty, sid, base, items = bd["name"], 1, "bundle", q["total"], q["items"]
    else:
        svc = find_service(str(b.get("service", "")))
        if not svc:
            raise ValueError("That service is not available.")
        try:
            qty = int(b.get("quantity"))
        except (TypeError, ValueError):
            raise ValueError("Enter a valid quantity.")
        mn, mx = int(float(svc["min"])), int(float(svc["max"]))
        if qty < mn or qty > mx:
            raise ValueError(f"Quantity must be between {mn:,} and {mx:,}.")
        name, sid, base = display_name(svc).replace(" | ", " \u00b7 ")[:200], str(svc["service"]), price_for(svc, qty)
    code, total = None, base
    if b.get("code"):
        cp = check_coupon(b["code"], base, phone)
        code, total = cp["code"], max(base - cp["discount"], MIN_ORDER_KES)
    return {"service_id": sid, "name": name, "quantity": qty, "base": base, "discount": max(base - total, 0),
            "total": total, "coupon": code, "items": items, "pro": pro}


def public_bundles():
    out = []
    for bd in db("GET", "bundles", {"active": "eq.true", "select": "*", "order": "sort.asc"}):
        try:
            q = price_bundle(bd)
        except ValueError:
            continue
        out.append({"id": bd["id"], "name": bd["name"], "description": bd.get("description") or "", "icon": bd.get("icon") or "🎁",
                    "link_label": bd.get("link_label") or "Link", "items": [{"name": i["name"], "quantity": i["quantity"]} for i in q["items"]],
                    "subtotal": q["subtotal"], "total": q["total"]})
    return out


def popular_services(limit=6):
    def load():
        rows = _run("SELECT service_id, count(*) AS n FROM orders WHERE service_id <> 'bundle' "
                    "AND status IN ('paid','processing','completed','partial') AND created_at > now() - interval '30 days' "
                    "GROUP BY service_id ORDER BY n DESC LIMIT 12")
        return [r["service_id"] for r in rows]
    ids = cached("popular", 600, load)
    by = {s["id"]: s for s in public_services()}
    return [by[i] for i in ids if i in by][:limit]


# ---------------------------------------------------------------- refunds, sync, daily summary
def suggest_refund(o):
    amt, st = int(o["amount"]), o["status"]
    if st in ("canceled", "paid_unfulfilled") and not o.get("items"):
        return amt
    if o.get("items"):
        items = o["items"]
        sub = sum(int(i.get("price") or 0) for i in items) or 1
        back = 0.0
        for it in items:
            price, qty = int(it.get("price") or 0), max(int(it.get("quantity") or 1), 1)
            if not it.get("orbit_order"):
                back += price
            else:
                s = _norm_status(it.get("status"))
                if s == "canceled":
                    back += price
                elif s == "partial" and it.get("remains") is not None:
                    back += price * min(it["remains"], qty) / qty
        return int(amt * back / sub)
    if st == "partial" and o.get("remains") is not None:
        return int(amt * min(int(o["remains"]), int(o["quantity"])) / max(int(o["quantity"]), 1))
    return None


def refund_candidates():
    return db("GET", "orders", {"status": "in.(partial,canceled,paid_unfulfilled)", "refunded_at": "is.null",
                                "select": "*", "order": "created_at.desc", "limit": "200"})


def sync_processing(limit=40):
    purge_old_sessions()
    n = 0
    for o in db("GET", "orders", {"status": "eq.processing", "select": "*", "order": "updated_at.asc", "limit": str(limit)}):
        try:
            refresh_orbit(o)
            n += 1
        except Exception:
            pass
    return n


def summary_text():
    tz = datetime.timezone(datetime.timedelta(hours=3))
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = db("GET", "orders", {"created_at": f"gte.{since}", "select": "amount,status", "limit": "5000"})
    paid = [r for r in rows if r["status"] in PAIDISH and r["status"] != "refunded"]
    count = lambda st: len(db("GET", "orders", {"status": f"eq.{st}", "select": "id", "limit": "500"}))  # noqa: E731
    bal, _ = orbit({"action": "balance"})
    wallet = f"{bal.get('balance')} {bal.get('currency', '')}".strip() if isinstance(bal, dict) and bal.get("balance") is not None else "n/a"
    lines = [f"📊 {SITE_NAME} daily summary — {datetime.datetime.now(tz).strftime('%a %d %b %Y')}",
             f"Orders (24h): {len(rows)}  |  Paid: {len(paid)}", f"Revenue (24h): KES {sum(r['amount'] for r in paid):,}",
             f"Orbit wallet: {wallet}", ""]
    unf, rev, old = count("paid_unfulfilled"), count("payment_review"), len(refund_candidates())
    if unf or rev or old:
        lines.append("⚠️ Needs attention:")
        if unf:
            lines.append(f"• {unf} paid order(s) not started (check wallet / retry)")
        if rev:
            lines.append(f"• {rev} payment(s) under review")
        if old:
            lines.append(f"• {old} order(s) may need a refund")
    else:
        lines.append("✅ Nothing stuck.")
    return "\n".join(lines)


def send_summary(text):
    sent = []
    to, host = env("SUMMARY_EMAIL_TO"), env("SMTP_HOST")
    if to and host:
        try:
            import smtplib
            from email.message import EmailMessage
            m = EmailMessage()
            m["Subject"], m["To"] = f"{SITE_NAME} daily summary", to
            m["From"] = env("SMTP_FROM") or env("SMTP_USER") or to
            m.set_content(text)
            port = int(env("SMTP_PORT", "587"))
            if port == 465:
                srv = smtplib.SMTP_SSL(host, port, timeout=20)
            else:
                srv = smtplib.SMTP(host, port, timeout=20)
                srv.starttls()
            with srv:
                if env("SMTP_USER"):
                    srv.login(env("SMTP_USER"), env("SMTP_PASS"))
                srv.send_message(m)
            sent.append("email")
        except Exception as e:  # noqa: BLE001
            sent.append(f"email failed: {str(e)[:80]}")
    key = env("CALLMEBOT_APIKEY")
    if key:
        try:
            r = requests.get("https://api.callmebot.com/whatsapp.php",
                             params={"phone": env("SUMMARY_WHATSAPP", WHATSAPP), "text": text, "apikey": key}, timeout=20)
            sent.append("whatsapp" if r.ok else f"whatsapp failed ({r.status_code})")
        except requests.RequestException as e:
            sent.append(f"whatsapp failed: {str(e)[:60]}")
    return sent


# ---------------------------------------------------------------- PRO: bot hosting via the BWM XMD API
def pro_cfg():
    s = get_settings()
    try:
        markup = float(s.get("pro_markup") or 30)
    except ValueError:
        markup = 30.0
    try:
        rate = float(s.get("pro_xd_rate") or 1.39)
    except ValueError:
        rate = 1.39
    def f(k, d):
        try:
            return max(float(s.get(k) or d), 0.0)
        except ValueError:
            return float(d)
    return {"panel_markup": f("pro_panel_markup", 30), "boost_markup": f("pro_boost_markup", 30),
            "bots_on": s.get("pro_bots_on", "1") != "0", "panels_on": s.get("pro_panels_on", "1") != "0",
            "boosts_on": s.get("pro_boosts_on", "1") != "0",
            "base": (s.get("pro_base") or env("BWM_API_URL", "https://pro.bwmxmd.co.ke/api/v1")).rstrip("/"),
            "key": (s.get("pro_key") or env("BWM_API_KEY")).strip(), "enabled": s.get("pro_enabled", "1") != "0",
            "markup": max(markup, 0.0), "xd_rate": rate}


def bwm(method, path, body=None, params=None, timeout=25):
    cfg = pro_cfg()
    if not cfg["key"]:
        return {"success": False, "error": "BWM API key is not configured"}, 500
    try:
        r = requests.request(method, cfg["base"] + path, json=body, params=params, timeout=timeout,
                             headers={"Authorization": f"Bearer {cfg['key']}"})
        d = _json(r)
        return (d if isinstance(d, dict) else {"success": False, "error": "Bad response"}), r.status_code
    except requests.RequestException as e:
        return {"success": False, "error": f"Provider unreachable: {str(e)[:80]}", "uncertain": True}, 0


def pro_catalog():
    def load():
        p, _ = bwm("GET", "/bots/pricing")
        if not (p.get("success") and isinstance(p.get("data"), list)):
            raise RuntimeError("Bot pricing unavailable")
        t, _ = bwm("GET", "/bots/templates")
        raw = t.get("data") if t.get("success") else []
        if isinstance(raw, dict):
            raw = raw.get("templates") or []
        tpls = []
        for x in raw if isinstance(raw, list) else []:
            if not isinstance(x, dict):
                continue
            tid = str(x.get("id") or x.get("template_id") or "")
            if tid:
                tpls.append({"id": tid, "name": str(x.get("name") or x.get("title") or x.get("label") or "Bot")[:60],
                             "description": str(x.get("description") or x.get("summary") or "")[:160]})
        tiers = []
        for x in p["data"]:
            try:
                tiers.append({"days": int(x["days"]), "label": str(x.get("label") or f"{int(x['days'])} days"),
                              "xd": float(x["price_xd"]) if x.get("price_xd") is not None else None,
                              "ksh": float(x["price_ksh"]) if x.get("price_ksh") is not None else None})
            except (KeyError, TypeError, ValueError):
                continue
        if not tiers:
            raise RuntimeError("No bot plans available")
        return {"templates": tpls, "tiers": sorted(tiers, key=lambda t: t["days"])}
    return cached("pro_catalog", 120, load)


def pro_tier_price(t):
    cfg = pro_cfg()
    base = t["ksh"] if t.get("ksh") is not None else (t["xd"] * cfg["xd_rate"] if t.get("xd") is not None else None)
    if base is None:
        raise ValueError("This plan is temporarily unavailable.")
    return max(math.ceil(base * (1 + cfg["markup"] / 100.0)), MIN_ORDER_KES)


def pro_name_taken(name):
    rows = _run("SELECT 1 FROM orders WHERE service_id = 'bot' AND meta->>'app_name' = %s "
                "AND NOT (status = 'payment_failed' OR (status = 'awaiting_payment' AND created_at < now() - interval '20 minutes')) LIMIT 1",
                [name])
    if rows:
        return True
    d, _ = bwm("GET", "/bots")
    return any(isinstance(b, dict) and str(b.get("app_name", "")).lower() == name
               for b in (d.get("data") if isinstance(d.get("data"), list) else []))


def strip_session(o):
    m = dict(o.get("meta") or {})
    if "session_id" in m or "password" in m:
        m.pop("session_id", None)
        m.pop("password", None)
        patch(o["id"], {"meta": m})


def purge_old_sessions():
    try:
        _run("DELETE FROM profiles WHERE verified = false AND created_at < now() - interval '2 days'")
        _run("DELETE FROM login_links WHERE created_at < now() - interval '1 day'")
    except Exception:  # noqa: BLE001
        pass
    try:
        _run("UPDATE orders SET meta = meta - 'session_id' - 'password' WHERE (meta->>'session_id' IS NOT NULL OR meta->>'password' IS NOT NULL) "
             "AND status IN ('payment_failed','awaiting_payment') AND created_at < now() - interval '1 day'")
    except Exception:  # noqa: BLE001
        pass


def fulfill_bot(o):
    m = dict(o.get("meta") or {})
    if not m.get("bot_id"):
        d, _ = bwm("GET", "/bots")     # a previous attempt may have deployed it before timing out
        for b in (d.get("data") if isinstance(d.get("data"), list) else []):
            if isinstance(b, dict) and str(b.get("app_name", "")).lower() == m.get("app_name"):
                m["bot_id"], m["bot_status"], m["expires_at"] = str(b.get("id", "")), b.get("status"), b.get("expires_at")
    if not m.get("bot_id"):
        body = {"app_name": m["app_name"], "session_id": m.get("session_id", ""), "days": int(m["days"])}
        if m.get("template_id"):
            body["template_id"] = m["template_id"]
        d, _ = bwm("POST", "/bots/deploy", body, timeout=28)
        data = d.get("data") if isinstance(d.get("data"), dict) else None
        if not (d.get("success") and data):
            rows = patch(o["id"], {"status": "paid_unfulfilled", "orbit_error": str(d.get("error") or d)[:300]})
            return rows[0] if rows else o
        m["bot_id"], m["bot_status"] = str(data.get("id", "")), data.get("status")
    m.pop("session_id", None)           # no longer needed, delete it from our records
    rows = patch(o["id"], {"status": "processing", "meta": m, "orbit_error": None})
    return rows[0] if rows else o


def refresh_bot(o):
    m = dict(o.get("meta") or {})
    if not m.get("bot_id") or o["status"] in ("awaiting_payment", "payment_failed", "refunded"):
        return o
    d, _ = bwm("GET", f"/bots/{m['bot_id']}")
    data = d.get("data") if isinstance(d.get("data"), dict) else None
    if not (d.get("success") and data):
        return o
    m["bot_status"] = str(data.get("status") or m.get("bot_status") or "")
    m["expires_at"] = data.get("expires_at") or m.get("expires_at")
    fields = {"meta": m}
    if o["status"] in ("processing", "paid") and m["bot_status"].lower() in ("running", "active", "online", "live"):
        fields["status"] = "completed"
    rows = patch(o["id"], fields)
    return rows[0] if rows else o


# ---------------------------------------------------------------- PRO: panel servers
def pro_panels():
    def load():
        d, _ = bwm("GET", "/panel/plans")
        plans = d["data"].get("plans") if d.get("success") and isinstance(d.get("data"), dict) else None
        out = []
        for x in plans or []:
            try:
                out.append({"id": str(x["id"]), "name": str(x.get("name") or x["id"])[:60], "ram": str(x.get("ram") or ""),
                            "xd": float(x["price_xd"]) if x.get("price_xd") is not None else None,
                            "ksh": float(x["price_ksh"]) if x.get("price_ksh") is not None else None})
            except (KeyError, TypeError, ValueError):
                continue
        if not out:
            raise RuntimeError("Panel plans unavailable")
        return out
    return cached("pro_panels", 120, load)


def _pro_price(ksh, xd, markup_key):
    cfg = pro_cfg()
    base = ksh if ksh is not None else (xd * cfg["xd_rate"] if xd is not None else None)
    if base is None:
        raise ValueError("This item is temporarily unavailable.")
    return max(math.ceil(base * (1 + cfg[markup_key] / 100.0)), MIN_ORDER_KES)


def pro_plan_price(p):
    return _pro_price(p["ksh"], p["xd"], "panel_markup")


def fulfill_panel(o):
    m = dict(o.get("meta") or {})
    if not m.get("panel_url"):
        body = {"username": m.get("username"), "password": m.get("password", ""), "plan": m.get("plan"), "currency": "KES"}
        d, code = bwm("POST", "/panel/provision", body, timeout=28)
        data = d.get("data") if isinstance(d.get("data"), dict) else None
        srv = data.get("server") if data and isinstance(data.get("server"), dict) else None
        if not (d.get("success") and data and data.get("success") and srv):
            m["uncertain"] = bool(d.get("uncertain")) or code >= 500 and code != 502
            rows = patch(o["id"], {"status": "paid_unfulfilled", "meta": m, "orbit_error": str(d.get("error") or d)[:300]})
            return rows[0] if rows else o
        m.update(panel_url=srv.get("panel_url"), address=srv.get("address"), server_name=srv.get("name"),
                 plan_desc=str(srv.get("plan") or "")[:200])
    m.pop("password", None)
    m.pop("uncertain", None)
    rows = patch(o["id"], {"status": "completed", "meta": m, "orbit_error": None})
    return rows[0] if rows else o


# ---------------------------------------------------------------- PRO: social media boosts (BWM catalogue)
BWM_PLATFORMS = ["instagram", "tiktok", "youtube", "facebook", "whatsapp", "telegram", "spotify", "soundcloud",
                 "threads", "linkedin", "snapchat", "discord", "twitch", "kick"]
BWM_NAMES = {"instagram": "Instagram", "tiktok": "TikTok", "youtube": "YouTube", "facebook": "Facebook", "whatsapp": "WhatsApp",
             "telegram": "Telegram", "spotify": "Spotify", "soundcloud": "SoundCloud", "threads": "Threads",
             "linkedin": "LinkedIn", "snapchat": "Snapchat", "discord": "Discord", "twitch": "Twitch", "kick": "Kick"}
BWM_TYPES = [(r"\bwatch\s*(time|hours?)\b", "Watch Hours"), (r"\b(followers?|members?)\b", "Followers/Members"),
             (r"\b(reactions?|emojis?)\b", "Reactions"), (r"\bsubscribers?\b", "Subscribers"), (r"\blive\s+likes?\b", "Live Likes"),
             (r"\blikes?\b", "Likes"), (r"\b(views?|plays?)\b", "Views"), (r"\bcomments?\b", "Comments"), (r"\bshares?\b", "Shares"),
             (r"\bsaves?\b", "Saves"), (r"\blisteners?\b", "Listeners"), (r"\breposts?\b", "Reposts"), (r"\bstreams?\b", "Streams"),
             (r"\bposts?\b", "__POST__"), (r"\bmonetization\b", "Monetization"), (r"\blive\b", "Live")]
BWM_POST = {"Instagram": "Likes", "Facebook": "Likes", "TikTok": "Likes", "Twitter / X": "Likes", "Telegram": "Views",
            "YouTube": "Views", "WhatsApp": "Reactions"}
BWM_TYPE_ORDER = ["Followers/Members", "Subscribers", "Likes", "Reactions", "Views", "Live Likes", "Watch Hours", "Comments",
                  "Shares", "Saves", "Listeners", "Streams", "Reposts", "Posts", "Live", "Monetization", "USA Services", "Other"]
BWM_ICONS = {"Instagram": "📸", "TikTok": "🎵", "YouTube": "▶️", "Facebook": "👍", "WhatsApp": "💬", "Telegram": "✈️",
             "Twitter / X": "✖️", "Spotify": "🎧", "SoundCloud": "☁️", "Threads": "🧵", "LinkedIn": "💼", "Snapchat": "👻",
             "Discord": "👾", "Twitch": "🎮", "Kick": "🟢", "Website SEO": "🔎", "Website Traffic": "🌐", "Binance": "🪙",
             "Boomplay": "🎶", "Apple Music": "🍎", "African Services": "🌍", "Other": "✨"}


def bwm_platform(category, name=""):
    import unicodedata
    c = (category or "").lower()
    if re.search(r"backlink|seo|search engine", c):
        return "Website SEO"
    if re.search(r"traffic|website visit|web visitor", c):
        return "Website Traffic"
    if "twitter" in c or re.search(r"\bx\b", c):
        return "Twitter / X"
    for kw, label in (("binance", "Binance"), ("boomplay", "Boomplay")):
        if kw in c:
            return label
    if re.search(r"apple music|itunes", c):
        return "Apple Music"
    if "africa" in c:
        return "African Services"
    for p in BWM_PLATFORMS:
        if p in c:
            return BWM_NAMES[p]
    nm = "".join(ch for ch in unicodedata.normalize("NFD", (name or "").lower()) if unicodedata.category(ch) != "Mn")
    pairs = [("seo", "Website SEO"), ("traffic", "Website Traffic"), ("twitter", "Twitter / X"), ("x", "Twitter / X"),
             ("binance", "Binance"), ("boomplay", "Boomplay"), ("apple music", "Apple Music"), ("itunes", "Apple Music"),
             ("africa", "African Services")] + [(p, BWM_NAMES[p]) for p in BWM_PLATFORMS]
    for kw, label in pairs:
        if re.search(r"\b" + re.escape(kw) + r"\b", nm):
            return label
    return "Other"


def bwm_type(category, name, platform):
    if platform == "Website Traffic":
        t = re.sub(r"website\s*traffic|web\s*visitors?|traffic", "", category or "", flags=re.I)
        return re.sub(r"[\[\]()\-:|]", " ", t).strip() or "General"

    def scan(t):
        for rx, label in BWM_TYPES:
            if re.search(rx, t.lower()):
                return label
        return None
    hit = scan(name or "") or scan(f"{category} {name}")
    if hit == "__POST__":
        return BWM_POST.get(platform, "Posts")
    return hit or "Other"


def _boost_row(x):
    cat, name = str(x.get("category") or ""), str(x.get("name") or "")
    plat = bwm_platform(cat, name)

    def num(k):
        return float(x[k]) if x.get(k) is not None else None
    return {"uid": f"{x['provider']}-{x['id']}", "id": int(x["id"]), "provider": str(x["provider"]), "name": name[:300],
            "category": cat[:200], "platform": plat, "type": bwm_type(cat, name, plat), "price_xd": num("price_per_1000_xd"),
            "price_ksh": num("price_per_1000_ksh"), "min": int(float(x["min"])), "max": int(float(x["max"])),
            "description": str(x.get("description") or x.get("desc") or "")[:600]}


def bwm_sync_services():
    """Copy the supplier's catalogue into our database (fast to browse, and one place to price it)."""
    from concurrent.futures import ThreadPoolExecutor
    started = now()
    first, _ = bwm("GET", "/services", params={"limit": 500, "offset": 0})
    if not (first.get("success") and isinstance(first.get("data"), list)):
        raise RuntimeError("Could not load services: " + str(first.get("error") or first)[:120])
    total = int(first.get("total") or len(first["data"]))
    pages = [first["data"]]
    with ThreadPoolExecutor(max_workers=6) as ex:
        for d, _ in ex.map(lambda off: bwm("GET", "/services", params={"limit": 500, "offset": off}), range(500, total, 500)):
            if not (d.get("success") and isinstance(d.get("data"), list)):
                raise RuntimeError("A page failed to load. Please try again.")
            pages.append(d["data"])
    rows = {}
    for page in pages:
        for x in page:
            try:
                r = _boost_row(x)
                r["synced_at"] = started
                rows[r["uid"]] = r
            except (KeyError, TypeError, ValueError):
                continue
    rows = list(rows.values())
    if not rows:
        raise RuntimeError("The supplier returned no services.")
    for i in range(0, len(rows), 400):
        db("POST", "pro_services", {"on_conflict": "uid"}, rows[i:i + 400])
    _run("DELETE FROM pro_services WHERE synced_at < %s", [started])
    save_settings({"pro_sync_at": now(), "pro_sync_count": len(rows)})
    _cache.pop("boost_platforms", None)
    return len(rows)


def _boost_per1000(row, with_markup=True):
    cfg = pro_cfg()
    per = row.get("price_ksh") if row.get("price_ksh") is not None else (row["price_xd"] * cfg["xd_rate"] if row.get("price_xd") is not None else None)
    if per is None:
        raise ValueError("This service is temporarily unavailable.")
    return per * (1 + cfg["boost_markup"] / 100.0) if with_markup else per


def boost_price(row, qty):
    return max(math.ceil(_boost_per1000(row) / 1000.0 * qty), MIN_ORDER_KES)


def get_boost(uid):
    if not re.fullmatch(r"[\w-]{3,40}", str(uid)):
        return None
    rows = _run("SELECT * FROM pro_services WHERE uid = %s", [uid])
    return rows[0] if rows else None


def boost_platforms():
    def load():
        rows = _run("SELECT platform, count(*) AS n FROM pro_services GROUP BY platform")
        return sorted(({"name": r["platform"], "count": r["n"], "icon": BWM_ICONS.get(r["platform"], "✨")} for r in rows),
                      key=lambda r: (r["name"] == "Other", -r["count"]))
    return cached("boost_platforms", 300, load)


def boost_types(platform):
    rows = _run("SELECT type, count(*) AS n FROM pro_services WHERE platform = %s GROUP BY type", [platform])
    key = (lambda r: r["type"].lower()) if platform == "Website Traffic" else \
          (lambda r: BWM_TYPE_ORDER.index(r["type"]) if r["type"] in BWM_TYPE_ORDER else 99)
    return [{"name": r["type"], "count": r["n"]} for r in sorted(rows, key=key)]


def boost_services(platform, typ="", q="", limit=40, offset=0):
    where, vals = ["platform = %s"], [platform]
    if typ:
        where.append("type = %s")
        vals.append(typ)
    if q:
        where.append("name ILIKE %s")
        vals.append(f"%{q}%")
    w = " AND ".join(where)
    total = _run(f"SELECT count(*) AS n FROM pro_services WHERE {w}", vals)[0]["n"]
    rows = _run(f"SELECT * FROM pro_services WHERE {w} ORDER BY COALESCE(price_ksh, price_xd * %s) ASC, id LIMIT %s OFFSET %s",
                vals + [pro_cfg()["xd_rate"], int(limit), int(offset)])
    out = []
    for r in rows:
        try:
            parts = [p.strip() for p in tidy_name(r["name"]).split("|") if p.strip()] or [r["name"]]
            out.append({"uid": r["uid"], "title": parts[0], "tags": parts[1:], "type": r["type"],
                        "price": _boost_per1000(r), "min": r["min"], "max": r["max"], "desc": r.get("description") or ""})
        except ValueError:
            continue
    return total, out


def fulfill_boost(o):
    m = dict(o.get("meta") or {})
    if not o.get("orbit_order"):
        body = {"service_id": int(m["bwm_id"]), "provider": m["provider"], "link": o["link"], "quantity": o["quantity"]}
        d, code = bwm("POST", "/services/order", body, timeout=28)
        data = d.get("data") if isinstance(d.get("data"), dict) else None
        if not (d.get("success") and data and data.get("order_id") is not None):
            m["uncertain"] = bool(d.get("uncertain")) or code >= 500 and code != 502
            rows = patch(o["id"], {"status": "paid_unfulfilled", "meta": m, "orbit_error": str(d.get("error") or d)[:300]})
            return rows[0] if rows else o
        m.pop("uncertain", None)
        rows = patch(o["id"], {"status": "processing", "meta": m, "orbit_order": str(data["order_id"]), "orbit_error": None})
        return rows[0] if rows else o
    rows = patch(o["id"], {"status": "processing", "orbit_error": None})
    return rows[0] if rows else o


def refresh_boost(o):
    if not o.get("orbit_order") or o["status"] not in ("processing", "paid", "partial"):
        return o
    d, _ = bwm("GET", f"/services/order/{o['orbit_order']}")
    data = d.get("data") if isinstance(d.get("data"), dict) else None
    if not (d.get("success") and data):
        return o
    raw = str(data.get("status") or "").strip()
    new = {"completed": "completed", "partial": "partial", "failed": "canceled", "refunded": "canceled",
           "canceled": "canceled", "cancelled": "canceled"}.get(raw.lower(), "processing")
    rows = patch(o["id"], {"status": new, "orbit_status": raw, "remains": _int(data.get("remains"))})
    return rows[0] if rows else o


def retry_unfulfilled(limit=20):
    """Retry paid orders that were rejected (not the ones where the outcome is uncertain). Panel attempts are capped."""
    done = skipped = panels = 0
    for o in db("GET", "orders", {"status": "eq.paid_unfulfilled", "select": "*", "order": "created_at.asc", "limit": str(limit)}):
        m = o.get("meta") or {}
        if m.get("uncertain") or (m.get("kind") == "panel" and panels >= 3):
            skipped += 1
            continue
        panels += m.get("kind") == "panel"
        try:
            r = fulfill(o)
            done += r["status"] != "paid_unfulfilled"
        except Exception:  # noqa: BLE001
            skipped += 1
    return {"fixed": done, "skipped": skipped}


# ---------------------------------------------------------------- user accounts (Neon Auth = Managed Better Auth)
NEON_AUTH_URL = env("NEON_AUTH_BASE_URL", "https://ep-billowing-silence-bdx95mxp.neonauth.c-8.us-east-2.aws.neon.tech/neondb/auth").rstrip("/")
MAGIC_AFTER_HOURS = _float("MAGIC_AFTER_HOURS", 6)
RESERVED_NAMES = {"admin", "administrator", "root", "support", "staff", "moderator", "system", "owner", "help", "billing", "orbit"}


def smtp_ready():
    return bool(env("SMTP_HOST") and (env("SMTP_FROM") or env("SMTP_USER")))


def send_mail(to, subject, text, html=None):
    import smtplib
    from email.message import EmailMessage
    m = EmailMessage()
    m["Subject"], m["To"] = subject, to
    m["From"] = env("SMTP_FROM") or env("SMTP_USER")
    m.set_content(text)
    if html:
        m.add_alternative(html, subtype="html")
    port = int(env("SMTP_PORT", "587"))
    if port == 465:
        srv = smtplib.SMTP_SSL(env("SMTP_HOST"), port, timeout=20)
    else:
        srv = smtplib.SMTP(env("SMTP_HOST"), port, timeout=20)
        srv.starttls()
    with srv:
        if env("SMTP_USER"):
            srv.login(env("SMTP_USER"), env("SMTP_PASS"))
        srv.send_message(m)


def neon_auth(path, body=None, origin="", method="POST", cookies=None):
    """Call the Neon Auth (Better Auth) API from the server. Returns (json, status, response)."""
    headers = {"Content-Type": "application/json"}
    if origin:
        headers["Origin"] = origin
    try:
        r = requests.request(method, NEON_AUTH_URL + path, json=body, headers=headers, cookies=cookies, timeout=20)
    except requests.RequestException:
        return {"code": "NETWORK", "message": "Could not reach the sign-in service."}, 0, None
    try:
        d = r.json()
    except ValueError:
        d = {}
    return (d if isinstance(d, dict) else {"data": d}), r.status_code, r


AUTH_MSG = {
    "USER_ALREADY_EXISTS": "An account with this email already exists. Try signing in.",
    "INVALID_EMAIL_OR_PASSWORD": "Wrong email/username or password.",
    "INVALID_PASSWORD": "Wrong email/username or password.",
    "EMAIL_NOT_VERIFIED": "Please verify your email first.",
    "INVALID_OTP": "That code is not correct.",
    "OTP_EXPIRED": "That code has expired. Please request a new one.",
    "TOO_MANY_ATTEMPTS": "Too many wrong tries. Please request a new code.",
    "PASSWORD_TOO_SHORT": "Password must be at least 8 characters.",
    "PASSWORD_TOO_LONG": "That password is too long.",
    "INVALID_EMAIL": "Enter a valid email address.",
    "USER_NOT_FOUND": "We could not find that account.",
    "NETWORK": "Could not reach the sign-in service. Please try again.",
}


def auth_error(d, status):
    code = str(d.get("code") or "").upper()
    if code in AUTH_MSG:
        return AUTH_MSG[code]
    if status == 429:
        return "Too many attempts. Please wait a few minutes."
    msg = str(d.get("message") or "")
    return msg[:140] if msg and status < 500 else "Something went wrong. Please try again."


def user_secret():
    import hashlib
    return (env("AUTH_SECRET") or hashlib.sha256(
        ("user:" + env("ADMIN_SECRET") + DATABASE_URL + ORBIT_KEY + TL_KEY).encode()).hexdigest()).encode()


def sign_token(purpose, data, ttl):
    import base64
    import hashlib
    import hmac
    raw = base64.urlsafe_b64encode(json.dumps({"d": data, "e": int(time.time()) + ttl}).encode()).decode().rstrip("=")
    return raw + "." + hmac.new(user_secret(), (purpose + "." + raw).encode(), hashlib.sha256).hexdigest()


def read_token(purpose, tok):
    import base64
    import hashlib
    import hmac
    try:
        raw, sig = (tok or "").split(".")
        good = hmac.new(user_secret(), (purpose + "." + raw).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, good):
            return None
        d = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        return d["d"] if d["e"] > time.time() else None
    except Exception:  # noqa: BLE001
        return None


def mask_email(e):
    name, _, dom = e.partition("@")
    return (name[:2] + "***@" + dom) if name else e


def profile_by(field, value):
    rows = db("GET", "profiles", {field: f"eq.{value}", "select": "*", "limit": "1"})
    return rows[0] if rows else None


def new_profile(uid, email, username, verified=False):
    return db("POST", "profiles", body={"user_id": uid, "email": email.lower(), "username": username,
                                        "username_lc": username.lower(), "verified": verified})[0]


def touch_profile(uid):
    db("PATCH", "profiles", {"user_id": f"eq.{uid}"}, {"last_seen": now()})


def neon_user(email):
    rows = _run('SELECT id, name, "emailVerified" AS verified FROM neon_auth."user" WHERE lower(email) = lower(%s) LIMIT 1', [email])
    return rows[0] if rows else None


def clean_username(name, taken=lambda n: False):
    base = re.sub(r"[^A-Za-z0-9_]", "", name or "")[:16] or "user"
    if len(base) < 3:
        base += "user"
    cand = base
    while taken(cand) or cand.lower() in RESERVED_NAMES:
        cand = base[:14] + secrets.token_hex(2)
    return cand


def make_login_link(uid):
    import hashlib
    tok = secrets.token_urlsafe(32)
    exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=15)).isoformat()
    db("POST", "login_links", body={"token_hash": hashlib.sha256(tok.encode()).hexdigest(), "user_id": uid, "expires_at": exp})
    return tok


def consume_login_link(tok):
    import hashlib
    rows = db("PATCH", "login_links", {"token_hash": f"eq.{hashlib.sha256((tok or '').encode()).hexdigest()}", "used": "eq.false",
                                       "expires_at": f"gte.{now()}"}, {"used": True})
    return rows[0]["user_id"] if rows else None


# ---------------------------------------------------------------- sign-in domains (Neon API), notifications, public offer
NEON_API_KEY = env("NEON_API_KEY")
NEON_PROJECT = env("NEON_PROJECT_ID", "calm-cake-91378057")
NEON_BRANCH = env("NEON_BRANCH_ID", "br-tiny-cherry-bdkjd7xh")


def neon_api(method, body=None):
    if not NEON_API_KEY:
        return {"error": "NEON_API_KEY is not set"}, 0
    try:
        r = requests.request(method, f"https://console.neon.tech/api/v2/projects/{NEON_PROJECT}/branches/{NEON_BRANCH}/auth/domains",
                             json=body, headers={"Authorization": f"Bearer {NEON_API_KEY}", "Accept": "application/json"}, timeout=20)
        return _json(r), r.status_code
    except requests.RequestException as e:
        return {"error": f"Could not reach Neon: {str(e)[:80]}"}, 0


def auth_domains():
    d, code = neon_api("GET")
    if code != 200:
        raise RuntimeError(str(d.get("message") or d.get("error") or f"Neon answered {code}")[:160])
    out = []
    for key in ("domains", "trusted_origins", "data"):
        v = d.get(key) if isinstance(d, dict) else None
        for x in v if isinstance(v, list) else []:
            out.append(x if isinstance(x, str) else str((x or {}).get("domain") or (x or {}).get("origin") or (x or {}).get("url") or ""))
    return sorted({x for x in out if x})


def add_auth_domain(domain):
    d, code = neon_api("POST", {"domain": domain, "auth_provider": "better_auth"})
    if code not in (200, 201):
        raise RuntimeError(str(d.get("message") or d.get("error") or f"Neon answered {code}")[:160])


def remove_auth_domain(domain):
    d, code = neon_api("DELETE", {"auth_provider": "better_auth", "domains": [{"domain": domain}]})
    if code not in (200, 201, 204):
        raise RuntimeError(str(d.get("message") or d.get("error") or f"Neon answered {code}")[:160])


NOTIFY = {"processing": ("Payment received", "We got your payment and started working on your order."),
          "completed": ("Order complete", "Your order is complete. Thank you for choosing us!"),
          "partial": ("Order partly delivered", "Part of your order was delivered. Contact support and we will sort out the rest."),
          "canceled": ("Order cancelled", "Your order could not be completed. Contact support with your Order ID and we will help you.")}


def notify_order(o):
    """Email the customer (signed-in orders only) when their order reaches a new stage. Never raises."""
    try:
        st = o.get("status")
        if st not in NOTIFY or not o.get("user_id") or o.get("notified") == st or not smtp_ready():
            return
        prof = db("GET", "profiles", {"user_id": f"eq.{o['user_id']}", "select": "email,username", "limit": "1"})
        if not prof:
            return
        title, line = NOTIFY[st]
        base = env("SITE_URL").rstrip("/")
        link = f"{base}/track/{o['public_id']}" if base else ""
        text = f"Hi {prof[0]['username']},\n\n{line}\n\nOrder ID: {o['public_id']}\n" + (f"Track it here: {link}\n" if link else "")
        html = f"<p>Hi {prof[0]['username']},</p><p>{line}</p><p>Order ID: <b>{o['public_id']}</b></p>" + \
               (f'<p><a href="{link}" style="background:#12b76a;color:#04210f;padding:10px 18px;border-radius:10px;text-decoration:none;font-weight:700">Track your order</a></p>' if link else "")
        send_mail(prof[0]["email"], f"{SITE_NAME}: {title} ({o['public_id']})", text, html)
        db("PATCH", "orders", {"id": f"eq.{o['id']}"}, {"notified": st})
    except Exception:  # noqa: BLE001
        pass


def public_offer():
    """Names only (no prices or service lists) so signed-out visitors can see what we sell."""
    def load():
        names, products = set(), {"boosts": False, "bots": False, "panels": False, "store": False}
        cfg = pro_cfg()
        on = bool(cfg["key"] and cfg["enabled"])
        try:
            bp = boost_platforms() if on and cfg["boosts_on"] else []
            names |= {p["name"] for p in bp if p["name"] != "Other"}
            products["boosts"] = bool(bp)
        except Exception:  # noqa: BLE001
            pass
        products["bots"], products["panels"] = bool(on and cfg["bots_on"]), bool(on and cfg["panels_on"])
        try:
            ps = platform_summary(public_services())
            names |= {p["name"] for p in ps if p["name"] != "Other"}
            products["store"] = bool(ps)
        except Exception:  # noqa: BLE001
            pass
        return {"platforms": sorted(names), "products": products}
    return cached("public_offer", 300, load)
