import csv
import hashlib
import json
import hmac
import io
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from flask import Flask, Response, g, jsonify, make_response, redirect, render_template, request  # noqa: E402
from werkzeug.exceptions import HTTPException  # noqa: E402

import core as c  # noqa: E402

app = Flask(__name__)


def need_login():
    """Services, prices and ordering are for signed-in customers only."""
    if current_user():
        return None
    return jsonify({"ok": False, "auth": True, "error": "Please sign in to continue."}), 401


def err(msg, code=400):
    return jsonify({"ok": False, "error": msg}), code


def site_base():
    if c.env("SITE_URL"):
        return c.env("SITE_URL").rstrip("/")
    proto = request.headers.get("X-Forwarded-Proto", "https").split(",")[0].strip()
    return f"{proto}://{request.headers.get('X-Forwarded-Host') or request.host}"


def nav_platforms():
    try:
        return [{"name": p["name"], "slug": c.slugify(p["name"]), "icon": p["icon"]}
                for p in c.platform_summary(c.public_services()) if p["name"] != "Other"]
    except Exception:  # noqa: BLE001
        return []


@app.context_processor
def inject():
    return {"site": c.SITE_NAME, "whatsapp": c.WHATSAPP, "nav_platforms": nav_platforms,
            "canonical": site_base() + (request.path if request.path != "/" else "/")}


@app.after_request
def headers(r):
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if request.path.startswith(("/admin", "/api")):
        r.headers["Cache-Control"] = "no-store"
    return r


@app.errorhandler(Exception)
def on_error(e):
    if isinstance(e, HTTPException):
        return e
    app.logger.exception(e)
    if request.path.startswith(("/api", "/admin/api")):
        if isinstance(e, RuntimeError) and (str(e).startswith("DB")):
            return err("Orders are temporarily unavailable (code: DB). Please contact support.", 503)
        return err("Something went wrong. Please try again.", 500)
    return "Something went wrong", 500


# ------------------------------------------------------------------ pages
@app.get("/")
def index():
    return render_template("home.html")


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith(("/api", "/admin/api")):
        return err("Not found", 404)
    return render_template("404.html"), 404


@app.get("/robots.txt")
def robots():
    return Response(f"User-agent: *\nAllow: /\nDisallow: /admin\nDisallow: /api/\nDisallow: /track\n\nSitemap: {site_base()}/sitemap.xml\n", mimetype="text/plain")


@app.get("/sitemap.xml")
def sitemap():
    base = site_base()
    urls = ["/", "/pro", "/login", "/terms", "/privacy"] + ["/pro/" + p["slug"] for p in nav_platforms()]
    xml = '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + \
          "".join(f"<url><loc>{base}{u}</loc></url>" for u in urls) + "</urlset>"
    return Response(xml, mimetype="application/xml")


@app.get("/track")
@app.get("/track/<pid>")
def track(pid=""):
    return render_template("track.html", pid=re.sub(r"[^A-Za-z0-9]", "", pid).upper()[:8])


@app.get("/terms")
def terms():
    return render_template("terms.html")


@app.get("/privacy")
def privacy():
    return render_template("privacy.html")


@app.get("/api/health")
def health():
    return jsonify({"ok": True})


# ------------------------------------------------------------------ public API
@app.get("/api/config")
def config():
    s = c.get_settings()
    return jsonify({"announcement": s.get("announcement", ""), "maintenance": s.get("maintenance") == "1",
                    "whatsapp": c.WHATSAPP, "min_order": c.MIN_ORDER_KES,
                    "channel": s.get("channel", ""),
                    "pro": bool(c.pro_cfg()["key"] and c.pro_cfg()["enabled"])})


@app.get("/api/services")
def services():
    gate = need_login()
    if gate:
        return gate
    try:
        svcs = c.public_services()
        return jsonify({"ok": True, "services": svcs, "platforms": c.platform_summary(svcs)})
    except Exception:
        return err("Services are temporarily unavailable.", 503)


def client_ip():
    return (request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0]).strip()[:45]


_attempts = {}


def too_many(ip):
    t = time.time()
    hits = [x for x in _attempts.get(ip, []) if t - x < 600] + [t]
    _attempts[ip] = hits
    return len(hits) > 20


@app.post("/api/quote")
def quote():
    gate = need_login()
    if gate:
        return gate
    b = request.get_json(silent=True) or {}
    if b.get("code") and too_many(client_ip()):
        return err("Too many attempts. Please wait a few minutes.", 429)
    phone = c.norm_phone(str(b.get("phone", ""))) if b.get("phone") else None
    try:
        q = c.build_quote(b, phone)
    except ValueError as e:
        return err(str(e))
    return jsonify({"ok": True, **{k: q[k] for k in ("name", "base", "discount", "total", "coupon")}})


@app.post("/api/checkout")
def checkout():
    gate = need_login()
    if gate:
        return gate
    if c.get_settings().get("maintenance") == "1":
        return err("The store is temporarily closed. Please try again soon.", 503)
    b = request.get_json(silent=True) or {}
    if not b.get("accepted"):
        return err("Please accept the Terms and Privacy Policy to continue.")
    phone = c.norm_phone(str(b.get("phone", "")))
    if not phone:
        return err("Enter a valid M-Pesa number, e.g. 0712345678.")
    meta, link = None, str(b.get("link", "")).strip()
    if b.get("pro_days"):
        app_name = str(b.get("app_name", "")).strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,38}[a-z0-9]", app_name):
            return err("App name must be 3 to 40 characters: lowercase letters, numbers and hyphens.")
        session = str(b.get("session_id", "")).strip()
        if not re.fullmatch(r"\S{8,10000}", session):
            return err("Paste your full session ID (it has no spaces).")
        try:
            tid, tname = str(b.get("template_id", "")).strip(), ""
            tpls = c.pro_catalog()["templates"]
            if tid:
                t = next((x for x in tpls if x["id"] == tid), None)
                if not t:
                    return err("Choose a valid bot.")
                tname = t["name"]
            elif tpls:
                return err("Choose which bot you want to deploy.")
            if c.pro_name_taken(app_name):
                return err("That app name is already taken. Please choose another.")
        except RuntimeError:
            return err("Bot hosting is temporarily unavailable.", 503)
        link = "bot:" + app_name
        meta = {"kind": "bot", "app_name": app_name, "days": int(b["pro_days"]), "template_id": tid,
                "template_name": tname, "session_id": session}
    elif b.get("pro_plan"):
        uname = str(b.get("username", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9_]{7,30}", uname):
            return err("Username must be 7 to 30 characters: letters, numbers and underscores.")
        pw = str(b.get("password", ""))
        if not 10 <= len(pw) <= 100:
            return err("Password must be at least 10 characters.")
        try:
            plan = next((p for p in c.pro_panels() if p["id"] == str(b["pro_plan"])), None)
        except RuntimeError:
            return err("Panel servers are temporarily unavailable.", 503)
        if not plan:
            return err("Choose a valid panel plan.")
        busy = c._run("SELECT count(*) AS n FROM orders WHERE service_id = 'panel' AND status <> 'payment_failed' "
                      "AND created_at > now() - interval '1 hour'")[0]["n"]
        if busy >= 3:      # the supplier allows only 3 panel creations per hour for the whole account
            return err("Panel servers are very busy right now. Please try again in about an hour.", 429)
        link = "panel:" + uname
        meta = {"kind": "panel", "plan": plan["id"], "plan_name": plan["name"], "username": uname, "password": pw}
    elif b.get("pro_boost"):
        if not re.fullmatch(r"https?://\S{4,500}", link):
            return err("Enter a valid link starting with https://")
    elif not re.fullmatch(r"https?://\S{4,500}", link):
        return err("Enter a valid link starting with https://")
    ip = client_ip()
    if b.get("code") and too_many(ip):
        return err("Too many attempts. Please wait a few minutes.", 429)
    try:
        q = c.build_quote(b, phone)
    except ValueError as e:
        return err(str(e))
    if q.get("pro") and q["pro"]["kind"] == "boost":
        meta = {"kind": "boost", "bwm_id": q["pro"]["bwm_id"], "provider": q["pro"]["provider"]}
    amount = q["total"]
    if amount > c.MAX_ORDER_KES:
        return err(f"Maximum order is KES {c.MAX_ORDER_KES:,}. Please reduce the quantity.")

    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600))
    recent = c.db("GET", "orders", {"phone": f"eq.{phone}", "status": "in.(awaiting_payment,payment_failed)",
                                    "created_at": f"gte.{since}", "select": "id"})
    if len(recent) >= 3:
        return err("Too many attempts. Please wait a few minutes and try again.", 429)
    if ip:
        hour = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
        if len(c.db("GET", "orders", {"ip": f"eq.{ip}", "created_at": f"gte.{hour}", "select": "id"})) >= 15:
            return err("Too many orders from your network. Please try again later.", 429)

    o = None
    for _ in range(5):
        try:
            o = c.db("POST", "orders", body={
                "public_id": c.new_public_id(), "service_id": q["service_id"],
                "service_name": q["name"] + (" \u00b7 " + (meta.get("app_name") or meta.get("username") or "") if meta and (meta.get("app_name") or meta.get("username")) else ""),
                "link": link, "quantity": q["quantity"], "amount": amount, "phone": phone, "ip": ip,
                "coupon": q["coupon"], "discount": q["discount"], "items": q["items"], "meta": meta,
                "user_id": (current_user(False) or {}).get("user_id")})[0]
            break
        except RuntimeError as e:
            if "23505" not in str(e):
                raise
    if not o:
        return err("Could not create order. Please try again.", 500)

    r, tl_code = c.tl_create(phone, amount, "BST" + o["public_id"], o["id"], o["public_id"])
    if r.get("ok") and r.get("id"):
        c.patch(o["id"], {"pay_id": r["id"]})
        return jsonify({"ok": True, "public_id": o["public_id"], "amount": amount})
    msg = r.get("error") or "Could not start M-Pesa payment."
    c.patch(o["id"], {"status": "payment_failed", "pay_message": str(msg)[:200]})
    c.strip_session(o)
    if tl_code >= 500 or tl_code in (401, 403):
        return err("M-Pesa payments are temporarily unavailable. Please try again shortly or contact support.", 502)
    return err(str(msg), 502)


@app.get("/api/public/offer")
def public_offer_api():
    try:
        return jsonify({"ok": True, **c.public_offer()})
    except Exception:  # noqa: BLE001
        return jsonify({"ok": True, "platforms": [], "products": {}})


@app.get("/api/popular")
def popular():
    gate = need_login()
    if gate:
        return gate
    try:
        items = c.popular_services()
    except Exception:  # noqa: BLE001
        items = []
    return jsonify({"ok": True, "services": items if len(items) >= 2 else []})


@app.get("/api/bundles")
def bundles():
    gate = need_login()
    if gate:
        return gate
    try:
        return jsonify({"ok": True, "bundles": c.public_bundles()})
    except Exception:  # noqa: BLE001
        return jsonify({"ok": True, "bundles": []})


def pro_view(o):
    m = o.get("meta") or {}
    if m.get("kind") == "bot":
        return {"kind": "bot", "app_name": m.get("app_name"), "days": m.get("days"), "template": m.get("template_name"),
                "status": m.get("bot_status"), "expires_at": m.get("expires_at")}
    if m.get("kind") == "panel":
        return {"kind": "panel", "username": m.get("username"), "plan": m.get("plan_name"), "panel_url": m.get("panel_url"),
                "address": m.get("address")}
    return None


def public_view(o):
    items = [{"name": i.get("name"), "quantity": i.get("quantity"), "status": i.get("status")} for i in (o.get("items") or [])]
    return {"public_id": o["public_id"], "service": o["service_name"], "quantity": o["quantity"],
            "amount": o["amount"], "status": o["status"], "link": o["link"], "receipt": o.get("receipt"),
            "message": o.get("pay_message") if o["status"] == "payment_failed" else None,
            "remains": o.get("remains"), "phone": c.mask_phone(o["phone"]), "created_at": o["created_at"],
            "items": items, "discount": o.get("discount") or 0, "coupon": o.get("coupon"),
            "refund_amount": o.get("refund_amount"), "pro": pro_view(o)}


@app.get("/api/order/<pid>")
def order_status(pid):
    pid = re.sub(r"[^A-Za-z0-9]", "", pid).upper()
    if len(pid) != 8:
        return err("Order not found.", 404)
    o = c.get_order(pid)
    if not o:
        return err("Order not found.", 404)
    if o["status"] == "awaiting_payment":
        o = c.reconcile(o)
    elif o["status"] == "processing" and c.stale(o, 60):
        o = c.refresh_orbit(o)
    return jsonify({"ok": True, "order": public_view(o)})


@app.post("/api/webhook/techland")
def webhook():
    raw = request.get_data()
    if c.TL_WEBHOOK_SECRET:
        ts = request.headers.get("X-Techland-Timestamp", "")
        sig = request.headers.get("X-Techland-Signature", "")
        mac = "sha256=" + hmac.new(c.TL_WEBHOOK_SECRET.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
        try:
            fresh = abs(time.time() - int(ts)) < 300
        except ValueError:
            fresh = False
        if not fresh or not hmac.compare_digest(mac, sig):
            return err("Bad signature", 401)
    pid = re.sub(r"[^A-Za-z0-9_]", "", str(((request.get_json(silent=True) or {}).get("data") or {}).get("id", "")))
    if pid:
        rows = c.db("GET", "orders", {"pay_id": f"eq.{pid}", "select": "*"})
        if rows:
            c.reconcile(rows[0])   # re-verifies with Techland, never trusts the webhook body
    return jsonify({"ok": True})


# ------------------------------------------------------------------ admin auth
def _secret():
    return (c.ADMIN_SECRET or hashlib.sha256((c.ADMIN_PASS + c.ORBIT_KEY + c.TL_KEY).encode()).hexdigest()).encode()


def make_token():
    payload = f"admin.{int(time.time()) + 12 * 3600}"
    return payload + "." + hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()


def valid_token(t):
    try:
        who, exp, sig = t.split(".")
        good = hmac.new(_secret(), f"{who}.{exp}".encode(), hashlib.sha256).hexdigest()
        return who == "admin" and int(exp) > time.time() and hmac.compare_digest(sig, good)
    except Exception:
        return False


def is_admin():
    return bool(c.ADMIN_USER and c.ADMIN_PASS) and valid_token(request.cookies.get("adm", ""))


def admin_guard():
    if not is_admin():
        return err("Unauthorized", 401)
    if request.method != "GET" and request.headers.get("X-Requested-With") != "fetch":
        return err("Bad request", 400)
    return None


@app.get("/admin")
def admin_page():
    return render_template("admin.html")


@app.post("/admin/login")
def admin_login():
    b = request.get_json(silent=True) or {}
    ok = bool(c.ADMIN_USER and c.ADMIN_PASS) \
        and hmac.compare_digest(str(b.get("username", "")).encode(), c.ADMIN_USER.encode()) \
        and hmac.compare_digest(str(b.get("password", "")).encode(), c.ADMIN_PASS.encode())
    if not ok:
        time.sleep(1.5)
        return err("Wrong username or password", 401)
    r = make_response(jsonify({"ok": True}))
    r.set_cookie("adm", make_token(), max_age=12 * 3600, httponly=True, secure=request.is_secure, samesite="Strict")
    return r


@app.post("/admin/logout")
def admin_logout():
    r = make_response(jsonify({"ok": True}))
    r.delete_cookie("adm")
    return r


# ------------------------------------------------------------------ admin API
@app.get("/admin/api/me")
def admin_me():
    return jsonify({"ok": is_admin()}), (200 if is_admin() else 401)


PAID = ("paid", "paid_unfulfilled", "processing", "completed", "partial", "canceled", "refunded")


@app.get("/admin/api/summary")
def admin_summary():
    g = admin_guard()
    if g:
        return g
    import datetime as dt
    rows = c.db("GET", "orders", {"select": "amount,status,created_at", "order": "created_at.desc", "limit": "5000"})
    tz = dt.timezone(dt.timedelta(hours=3))          # Nairobi
    today = dt.datetime.now(tz).date()
    daily = {(today - dt.timedelta(days=n)).isoformat(): 0 for n in range(6, -1, -1)}
    counts, rev_all, rev_today, orders_today = {}, 0, 0, 0
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
        try:
            d = dt.datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")).astimezone(tz).date()
        except Exception:
            d = None
        if d == today:
            orders_today += 1
        if r["status"] in PAID and r["status"] != "refunded":
            rev_all += r["amount"]
            if d and d.isoformat() in daily:
                daily[d.isoformat()] += r["amount"]
            if d == today:
                rev_today += r["amount"]
    bal, _ = c.orbit({"action": "balance"})
    return jsonify({"ok": True, "counts": counts, "total": len(rows), "orders_today": orders_today,
                    "revenue": {"today": rev_today, "week": sum(daily.values()), "all": rev_all},
                    "daily": [{"d": k[5:], "amount": v} for k, v in daily.items()],
                    "wallet": bal if isinstance(bal, dict) else {}})


@app.get("/admin/api/orders")
def admin_orders():
    g = admin_guard()
    if g:
        return g
    per = 25
    page = max(int(request.args.get("page", 0) or 0), 0)
    params = {"select": "*", "order": "created_at.desc", "limit": str(per + 1), "offset": str(page * per)}
    st = re.sub(r"[^a-z_]", "", request.args.get("status", ""))
    if st:
        params["status"] = f"eq.{st}"
    q = re.sub(r"[^A-Za-z0-9+._-]", "", request.args.get("q", ""))[:40]
    if q:
        params["or"] = f"(public_id.ilike.*{q}*,phone.ilike.*{q}*,receipt.ilike.*{q}*,orbit_order.ilike.*{q}*)"
    rows = c.db("GET", "orders", params)
    return jsonify({"ok": True, "orders": [adm(o) for o in rows[:per]], "more": len(rows) > per})


def adm(o):
    m = o.get("meta")
    if isinstance(m, dict) and ("session_id" in m or "password" in m):     # never send customer secrets to the browser
        o["meta"] = {k: v for k, v in m.items() if k not in ("session_id", "password")}
        o["meta"]["has_session"] = True
    o["suggested_refund"] = c.suggest_refund(o) if o["status"] in ("partial", "canceled", "paid_unfulfilled") and not o.get("refunded_at") else None
    return o


STATUSES = ("awaiting_payment", "payment_failed", "payment_review", "paid", "paid_unfulfilled",
            "processing", "completed", "partial", "canceled", "refunded")


@app.post("/admin/api/orders/<oid>/action")
def admin_action(oid):
    g = admin_guard()
    if g:
        return g
    oid = re.sub(r"[^a-f0-9-]", "", oid)
    rows = c.db("GET", "orders", {"id": f"eq.{oid}", "select": "*"})
    if not rows:
        return err("Order not found", 404)
    o, b = rows[0], request.get_json(silent=True) or {}
    a = b.get("action")
    if a == "check_payment":
        if o["status"] in ("awaiting_payment", "payment_failed", "payment_review") and o.get("pay_id"):
            if o["status"] != "awaiting_payment":
                c.patch(o["id"], {"status": "awaiting_payment"})
                o["status"] = "awaiting_payment"
            o = c.reconcile(o)
    elif a == "retry":
        if (o.get("meta") or {}).get("uncertain") and not b.get("force"):
            return err("The supplier did not answer clearly, so this may already have been created there. "
                       "Check the BWM dashboard first, then retry with confirmation.", 409)
        if o["status"] in ("paid", "paid_unfulfilled") and (o.get("items") or not o.get("orbit_order")):
            o = c.fulfill(o)
        else:
            return err("Only paid orders without a supplier order can be retried.")
    elif a == "refresh":
        o = c.refresh_orbit(o)
    elif a == "cancel":
        if (o.get("meta") or {}).get("kind") in ("bot", "panel", "boost"):
            return err("The BWM API has no cancel option. Cancel it from the BWM dashboard instead.")
        if not o.get("orbit_order"):
            return err("This order has no supplier order to cancel.")
        res = []
        for oid_ in str(o["orbit_order"]).split(","):
            d, _ = c.orbit({"action": "cancel", "order": oid_.strip()})
            res.append(f"{oid_.strip()}: {str(d)[:80]}")
        c.patch(o["id"], {"notes": ((o.get("notes") or "") + "\nCancel requested: " + "; ".join(res)).strip()})
        o = c.get_order(o["public_id"])
    elif a == "set_meta":
        m = dict(o.get("meta") or {})
        val = str(b.get("value", "")).strip()
        if m.get("kind") == "bot" and not m.get("bot_id") and re.fullmatch(r"[a-z0-9][a-z0-9-]{1,38}[a-z0-9]", val.lower()):
            m["app_name"], link = val.lower(), "bot:" + val.lower()
        elif m.get("kind") == "panel" and not m.get("panel_url") and re.fullmatch(r"[A-Za-z0-9_]{7,30}", val):
            m["username"], link = val, "panel:" + val
        else:
            return err("Only an undelivered bot (app name) or panel (username) can be changed, with a valid value.")
        o = c.patch(o["id"], {"meta": m, "link": link})[0]
    elif a == "refund":
        try:
            amt = int(b.get("value"))
        except (TypeError, ValueError):
            return err("Enter the refund amount in KES.")
        if amt < 1 or amt > int(o["amount"]):
            return err(f"Refund must be between 1 and {o['amount']}.")
        note = ((o.get("notes") or "") + f"\nRefunded KES {amt} manually").strip()
        o = c.patch(o["id"], {"status": "refunded", "refund_amount": amt, "refunded_at": c.now(), "notes": note})[0]
    elif a == "status":
        if b.get("value") not in STATUSES:
            return err("Invalid status")
        o = c.patch(o["id"], {"status": b["value"]})[0]
    elif a == "note":
        o = c.patch(o["id"], {"notes": str(b.get("value", ""))[:1000]})[0]
    else:
        return err("Unknown action")
    return jsonify({"ok": True, "order": adm(o)})


@app.get("/admin/api/settings")
def admin_settings_get():
    g = admin_guard()
    if g:
        return g
    c._cache.pop("settings", None)
    plats = sorted({c.detect_platform(str(x.get("category") or ""), str(x.get("name") or "")) for x in c.get_services()})
    st = {k: v for k, v in c.get_settings().items() if not k.startswith("pro_")}
    return jsonify({"ok": True, "settings": st, "platforms": plats})


@app.post("/admin/api/settings")
def admin_settings_set():
    g = admin_guard()
    if g:
        return g
    b = request.get_json(silent=True) or {}
    try:
        m = float(b.get("markup", 0))
        if m < 0 or m > 1000:
            raise ValueError
    except (TypeError, ValueError):
        return err("Markup must be a number between 0 and 1000")
    ch = str(b["channel"]).strip() if "channel" in b else c.get_settings().get("channel", "")
    if ch and not re.fullmatch(r"https://[\w.-]*(whatsapp\.com|wa\.me)/\S{3,200}", ch):
        return err("Enter a valid WhatsApp link, e.g. https://whatsapp.com/channel/…")
    pm = c.get_settings().get("platform_markup", "{}")
    if isinstance(b.get("platform_markup"), dict):
        clean = {}
        for k, v in b["platform_markup"].items():
            if str(v).strip() == "":
                continue
            try:
                n = float(v)
            except (TypeError, ValueError):
                return err(f"Markup for {k} must be a number.")
            if not 0 <= n <= 1000:
                return err(f"Markup for {k} must be between 0 and 1000.")
            clean[str(k)[:30]] = n
        pm = json.dumps(clean)
    c.save_settings({"platform_markup": pm, "channel": ch, "markup": m, "announcement": str(b.get("announcement", ""))[:300],
                     "maintenance": "1" if b.get("maintenance") else "0",
                     "hidden": re.sub(r"[^0-9,]", "", str(b.get("hidden", "")))})
    return jsonify({"ok": True})


@app.get("/admin/api/services")
def admin_services():
    g = admin_guard()
    if g:
        return g
    hidden, ovs, out = c._hidden(), c.get_overrides(), []
    for x in c.get_services():
        try:
            sid = str(x["service"])
            ov = ovs.get(sid) or {}
            out.append({"id": sid, "name": x.get("name", ""), "display": c.display_name(x, ov), "category": x.get("category", ""),
                        "platform": c.detect_platform(str(x.get("category") or ""), str(x.get("name") or "")),
                        "cost": float(x["rate"]), "price": float(x["rate"]) * c._mult_for(x), "hidden": sid in hidden,
                        "custom_name": ov.get("display_name") or "", "note": ov.get("note") or "", "description": ov.get("description") or "",
                        "pinned": bool(ov.get("pinned")), "markup": ov.get("markup")})
        except (KeyError, TypeError, ValueError):
            continue
    return jsonify({"ok": True, "services": out})


@app.post("/admin/api/services/override")
def admin_override():
    g = admin_guard()
    if g:
        return g
    b = request.get_json(silent=True) or {}
    sid = str(b.get("id", ""))
    if sid not in {str(s.get("service")) for s in c.get_services()}:
        return err("Service not found", 404)
    if b.get("reset"):
        c.db("DELETE", "service_overrides", {"service_id": f"eq.{sid}"})
        c._cache.pop("overrides", None)
        return jsonify({"ok": True})
    markup = None
    if str(b.get("markup", "")).strip() != "":
        try:
            markup = int(float(b["markup"]))
        except (TypeError, ValueError):
            return err("Markup must be a number.")
        if not 0 <= markup <= 1000:
            return err("Markup must be between 0 and 1000.")
    row = {"service_id": sid, "display_name": str(b.get("display_name", "")).strip()[:150] or None,
           "note": str(b.get("note", "")).strip()[:80] or None, "pinned": bool(b.get("pinned")), "markup": markup,
           "description": str(b.get("description", "")).strip()[:600] or None}
    c.db("POST", "service_overrides", {"on_conflict": "service_id"}, [row])
    c._cache.pop("overrides", None)
    return jsonify({"ok": True})


@app.get("/admin/api/export.csv")
def admin_export():
    g = admin_guard()
    if g:
        return g
    rows = c.db("GET", "orders", {"select": "*", "order": "created_at.desc", "limit": "5000"})
    buf = io.StringIO()
    cols = ["public_id", "created_at", "status", "service_id", "service_name", "quantity", "amount", "phone",
            "link", "receipt", "orbit_order", "orbit_status", "notes"]
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        w.writerow([("'" + str(r.get(k)) if k in ("link", "notes") and str(r.get(k) or "")[:1] in "=+-@" else r.get(k, "")) for k in cols])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=orders.csv"})


@app.get("/admin/api/diagnostics")
def admin_diag():
    g = admin_guard()
    if g:
        return g
    out = []

    def chk(name, fn):
        try:
            ok, detail = fn()
        except Exception as e:  # noqa: BLE001
            ok, detail = False, str(e)[:200]
        out.append({"name": name, "ok": bool(ok), "detail": str(detail)[:200]})

    chk("Env: DATABASE_URL", lambda: (bool(c.DATABASE_URL), "set" if c.DATABASE_URL else "DATABASE_URL is missing"))
    chk("Database: read orders table", lambda: (c.db("GET", "orders", {"select": "id", "limit": "1"}) is not None, "connected"))
    chk("Database: read settings table", lambda: (c.db("GET", "settings", {"select": "key", "limit": "1"}) is not None, "connected"))
    chk("Env: Orbit key", lambda: (bool(c.ORBIT_KEY), "set" if c.ORBIT_KEY else "ORBIT_GROWTH_API_KEY is missing"))
    chk("Orbit: services", lambda: (len(c.get_services()) > 0, f"{len(c.get_services())} services"))
    chk("Env: Techland key", lambda: (bool(c.TL_KEY), "set" if c.TL_KEY else "TECHLAND_KEY is missing"))

    def tl():
        r = c.tl_get("diagnostic-check")
        txt = str(r).lower()
        bad = any(w in txt for w in ("unauthor", "invalid api", "invalid key", "forbidden"))
        return (not bad, str(r)[:150])
    chk("Techland: key accepted", tl)
    return jsonify({"ok": True, "checks": out})


# ------------------------------------------------------------------ admin: refunds, sync, summary
@app.get("/admin/api/refunds")
def admin_refunds():
    g = admin_guard()
    if g:
        return g
    return jsonify({"ok": True, "orders": [adm(o) for o in c.refund_candidates()]})


@app.post("/admin/api/sync")
def admin_sync():
    g = admin_guard()
    if g:
        return g
    return jsonify({"ok": True, "checked": c.sync_processing()})


@app.post("/admin/api/summary/send")
def admin_summary_send():
    g = admin_guard()
    if g:
        return g
    text = c.summary_text()
    return jsonify({"ok": True, "text": text, "sent": c.send_summary(text), "whatsapp": c.WHATSAPP})


@app.get("/api/cron/daily")
def cron_daily():
    secret = c.env("CRON_SECRET")
    if not secret or not hmac.compare_digest(request.headers.get("Authorization", ""), f"Bearer {secret}"):
        return err("Unauthorized", 401)
    synced = c.sync_processing()
    try:
        if c.pro_cfg()["key"] and c.pro_cfg()["boosts_on"]:
            c.bwm_sync_services()
    except Exception:  # noqa: BLE001
        pass
    return jsonify({"ok": True, "synced": synced, "sent": c.send_summary(c.summary_text())})


# ------------------------------------------------------------------ admin: coupons
@app.get("/admin/api/coupons")
def admin_coupons():
    g = admin_guard()
    if g:
        return g
    return jsonify({"ok": True, "coupons": c.db("GET", "coupons", {"select": "*", "order": "created_at.desc", "limit": "200"})})


def _int_or_none(v):
    try:
        return int(v) if v is not None and str(v).strip() != "" else None
    except (TypeError, ValueError):
        raise ValueError("Numbers only please.")


@app.post("/admin/api/coupons")
def admin_coupons_post():
    g = admin_guard()
    if g:
        return g
    b = request.get_json(silent=True) or {}
    code = re.sub(r"[^A-Z0-9_-]", "", str(b.get("code", "")).upper())[:20]
    act = b.get("action")
    if act in ("toggle", "delete"):
        if not code:
            return err("Missing code")
        if act == "delete":
            c.db("DELETE", "coupons", {"code": f"eq.{code}"})
        else:
            cur = c.get_coupon(code)
            if not cur:
                return err("Not found", 404)
            c.db("PATCH", "coupons", {"code": f"eq.{code}"}, {"active": not cur["active"]})
        return jsonify({"ok": True})
    try:
        kind = b.get("kind") if b.get("kind") in ("percent", "fixed") else "percent"
        value = _int_or_none(b.get("value"))
        max_uses, min_amount = _int_or_none(b.get("max_uses")), _int_or_none(b.get("min_amount")) or 0
    except ValueError as e:
        return err(str(e))
    if len(code) < 3:
        return err("Code must be at least 3 letters or numbers.")
    if value is None or value < 1 or (kind == "percent" and value > 100) or value > 50000:
        return err("Percent must be 1 to 100, fixed amount 1 to 50000.")
    exp = None
    if str(b.get("expires", "")).strip():
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(b["expires"]).strip()):
            return err("Expiry date must look like 2026-12-31.")
        exp = f"{b['expires'].strip()}T23:59:59+03:00"
    try:
        c.db("POST", "coupons", body={"code": code, "kind": kind, "value": value, "max_uses": max_uses, "min_amount": min_amount,
                                      "expires_at": exp, "one_per_phone": bool(b.get("one_per_phone", True))})
    except RuntimeError as e:
        if "23505" in str(e):
            return err("That code already exists.")
        raise
    return jsonify({"ok": True})


# ------------------------------------------------------------------ admin: bundles
@app.get("/admin/api/bundles")
def admin_bundles():
    g = admin_guard()
    if g:
        return g
    out = []
    for bd in c.db("GET", "bundles", {"select": "*", "order": "sort.asc", "limit": "100"}):
        try:
            bd["priced"] = c.price_bundle(bd)
        except ValueError as e:
            bd["priced"], bd["problem"] = None, str(e)
        out.append(bd)
    return jsonify({"ok": True, "bundles": out})


@app.post("/admin/api/bundles")
def admin_bundles_post():
    g = admin_guard()
    if g:
        return g
    b = request.get_json(silent=True) or {}
    bid = str(b.get("id", ""))
    act = b.get("action")
    if act in ("toggle", "delete"):
        bd = c.get_bundle(bid)
        if not bd:
            return err("Not found", 404)
        if act == "delete":
            c.db("DELETE", "bundles", {"id": f"eq.{bid}"})
        else:
            c.db("PATCH", "bundles", {"id": f"eq.{bid}"}, {"active": not bd["active"]})
        return jsonify({"ok": True})
    name = str(b.get("name", "")).strip()[:80]
    if not name:
        return err("Give the bundle a name.")
    raw_items = b.get("items") or []
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 8:
        return err("Add 1 to 8 services.")
    known = {str(s.get("service")): s for s in c.get_services()}
    items = []
    for it in raw_items:
        sid = str(it.get("service", "")).strip()
        try:
            qty = int(it.get("quantity"))
        except (TypeError, ValueError):
            return err(f"Bad quantity for service {sid}.")
        s = known.get(sid)
        if not s:
            return err(f"Service {sid} does not exist.")
        if qty < int(float(s["min"])) or qty > int(float(s["max"])):
            return err(f"Service {sid}: quantity must be {int(float(s['min']))} to {int(float(s['max']))}.")
        items.append({"service": sid, "quantity": qty})
    try:
        disc = int(b.get("discount") or 0)
    except ValueError:
        return err("Discount must be a number.")
    if not 0 <= disc <= 90:
        return err("Bundle discount must be 0 to 90%.")
    row = {"name": name, "description": str(b.get("description", ""))[:200], "icon": str(b.get("icon", "") or "🎁")[:4],
           "link_label": str(b.get("link_label", "") or "Link")[:40], "discount": disc, "items": items}
    if bid:
        if not c.get_bundle(bid):
            return err("Not found", 404)
        c.db("PATCH", "bundles", {"id": f"eq.{bid}"}, row)
    else:
        c.db("POST", "bundles", body=row)
    return jsonify({"ok": True})


# ------------------------------------------------------------------ user accounts (Neon Auth)
_rl = {}


def rate(key, n, secs):
    t = time.time()
    hits = [x for x in _rl.get(key, []) if t - x < secs] + [t]
    _rl[key] = hits
    return len(hits) > n


EMAIL_RE = re.compile(r"[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}")
USER_RE = re.compile(r"[A-Za-z0-9_]{3,20}")


def auth_origin():
    return c.env("AUTH_ORIGIN") or site_base()


def secure_cookie():
    return request.is_secure or request.headers.get("X-Forwarded-Proto", "") == "https"


def with_session(resp, uid):
    resp.set_cookie("uid", c.sign_token("session", uid, 30 * 86400), max_age=30 * 86400, httponly=True,
                    secure=secure_cookie(), samesite="Lax")
    return resp


def current_user(touch=True):
    """The signed-in customer, or None. A session that has been idle too long counts as signed out."""
    if "_user" in g.__dict__:
        return g._user
    user = None
    uid = c.read_token("session", request.cookies.get("uid", ""))
    if uid:
        p = c.profile_by("user_id", uid)
        ls = c._parse_dt(p["last_seen"]) if p else None
        if p and p["verified"] and ls:
            import datetime as dt
            age = (dt.datetime.now(dt.timezone.utc) - ls).total_seconds()
            if age <= c.MAGIC_AFTER_HOURS * 3600:
                user = p
                if touch and age > 300:
                    c.touch_profile(uid)
    g._user = user
    return user


def a_guard():
    if request.headers.get("X-Requested-With") != "fetch":
        return err("Bad request")
    return None


def body_email(b):
    e = str(b.get("email", "")).strip().lower()
    return e if len(e) <= 254 and EMAIL_RE.fullmatch(e) else ""


def finish_login(uid, email, name_hint=""):
    """After the password was accepted by Neon Auth: make sure we have a profile, then decide session vs extra step."""
    prof = c.profile_by("email", email)
    if not prof:
        prof = c.new_profile(uid, email, c.clean_username(name_hint or email.split("@")[0],
                                                          lambda n: bool(c.profile_by("username_lc", n.lower()))), True)
    elif prof["user_id"] != uid or not prof["verified"]:
        c.db("PATCH", "profiles", {"email": f"eq.{email}"}, {"user_id": uid, "verified": True})
        prof = c.profile_by("email", email)
    return prof


@app.post("/api/auth/signup")
def auth_signup():
    g1 = a_guard()
    if g1:
        return g1
    if rate("su:" + client_ip(), 8, 3600):
        return err("Too many sign-ups from your network. Please try again later.", 429)
    b = request.get_json(silent=True) or {}
    email, username, pw = body_email(b), str(b.get("username", "")).strip(), str(b.get("password", ""))
    if not email:
        return err("Enter a valid email address.")
    if not USER_RE.fullmatch(username) or username.lower() in c.RESERVED_NAMES:
        return err("Username must be 3 to 20 letters, numbers or underscores.")
    if not 8 <= len(pw) <= 128:
        return err("Password must be at least 8 characters.")
    if not b.get("accepted"):
        return err("Please accept the Terms and Privacy Policy.")
    existing = c.profile_by("email", email)
    if existing and existing["verified"]:
        return err("An account with this email already exists. Try signing in.")
    holder = c.profile_by("username_lc", username.lower())
    if holder and holder["email"] != email:
        made = c._parse_dt(holder["created_at"])
        import datetime as dt
        if not holder["verified"] and made and (dt.datetime.now(dt.timezone.utc) - made).days >= 1:
            c.db("DELETE", "profiles", {"user_id": f"eq.{holder['user_id']}"})     # abandoned sign-up: free the name
        else:
            return err("That username is taken. Try another.")
    d, code, _ = c.neon_auth("/sign-up/email", {"email": email, "password": pw, "name": username}, auth_origin())
    if code != 200:
        if str(d.get("code") or "").upper() == "USER_ALREADY_EXISTS" or code == 422:
            c.neon_auth("/email-otp/send-verification-otp", {"email": email, "type": "email-verification"}, auth_origin())
        else:
            return err(c.auth_error(d, code), 502 if code >= 500 or code == 0 else 400)
    try:
        if existing:
            c.db("PATCH", "profiles", {"email": f"eq.{email}"}, {"username": username, "username_lc": username.lower()})
        else:
            c.new_profile("pending:" + email, email, username)
    except RuntimeError as e:
        if "23505" in str(e):
            return err("That username is taken. Try another.")
        raise
    return jsonify({"ok": True, "next": "verify", "email": email})


@app.post("/api/auth/resend")
def auth_resend():
    g1 = a_guard()
    if g1:
        return g1
    email = body_email(request.get_json(silent=True) or {})
    if email and not rate("rs:" + email, 5, 3600) and not rate("rsi:" + client_ip(), 20, 3600):
        c.neon_auth("/email-otp/send-verification-otp", {"email": email, "type": "email-verification"}, auth_origin())
    return jsonify({"ok": True})


@app.post("/api/auth/verify")
def auth_verify():
    g1 = a_guard()
    if g1:
        return g1
    b = request.get_json(silent=True) or {}
    email, code = body_email(b), re.sub(r"\D", "", str(b.get("code", "")))[:8]
    if not email or len(code) < 4:
        return err("Enter the code from your email.")
    if rate("vf:" + email, 10, 600):
        return err("Too many tries. Please request a new code.", 429)
    d, st, _ = c.neon_auth("/email-otp/verify-email", {"email": email, "otp": code}, auth_origin())
    if st != 200:
        return err(c.auth_error(d, st), 400 if 0 < st < 500 else 502)
    nu = c.neon_user(email) or {}
    uid = nu.get("id") or (d.get("user") or {}).get("id")
    if not uid:
        return err("Your email is verified. Please sign in.", 502)
    prof = c.profile_by("email", email)
    if prof:
        c.db("PATCH", "profiles", {"email": f"eq.{email}"}, {"user_id": uid, "verified": True, "last_seen": c.now()})
    else:
        c.new_profile(uid, email, c.clean_username(nu.get("name") or email.split("@")[0],
                                                   lambda n: bool(c.profile_by("username_lc", n.lower()))), True)
    prof = c.profile_by("email", email)
    return with_session(make_response(jsonify({"ok": True, "user": {"username": prof["username"]}})), uid)


@app.post("/api/auth/login")
def auth_login():
    g1 = a_guard()
    if g1:
        return g1
    if rate("lg:" + client_ip(), 30, 600):
        return err("Too many attempts. Please wait a few minutes.", 429)
    b = request.get_json(silent=True) or {}
    ident, pw = str(b.get("identifier", "")).strip(), str(b.get("password", ""))
    if not ident or not pw:
        return err("Enter your email or username and password.")
    email = ident.lower() if "@" in ident else (c.profile_by("username_lc", ident.lower()) or {}).get("email", "")
    if not email:
        time.sleep(0.6)
        return err("Wrong email/username or password.", 401)
    if rate("le:" + email, 10, 600):
        return err("Too many attempts for this account. Please wait a few minutes.", 429)
    d, st, resp = c.neon_auth("/sign-in/email", {"email": email, "password": pw}, auth_origin())
    if str(d.get("code") or "").upper() == "EMAIL_NOT_VERIFIED" or st == 403:
        return jsonify({"ok": True, "need": "verify", "email": email})
    user = d.get("user") if isinstance(d.get("user"), dict) else None
    if st != 200 or not user or not user.get("id"):
        if st in (0, 429) or st >= 500:
            return err(c.auth_error(d, st), 502 if st != 429 else 429)
        return err("Wrong email/username or password.", 401)
    if resp is not None:
        c.neon_auth("/sign-out", {}, auth_origin(), cookies=resp.cookies)        # we keep our own session, tidy Neon's
    uid = user["id"]
    prof = finish_login(uid, email, user.get("name", ""))
    import datetime as dt
    ls = c._parse_dt(prof["last_seen"])
    stale = not ls or (dt.datetime.now(dt.timezone.utc) - ls).total_seconds() > c.MAGIC_AFTER_HOURS * 3600
    if not stale:
        c.touch_profile(uid)
        return with_session(make_response(jsonify({"ok": True, "user": {"username": prof["username"]}})), uid)
    if c.smtp_ready():       # it has been a while: prove it is really you with a one-time link
        try:
            link = f"{site_base()}/account/magic?token={c.make_login_link(uid)}"
            c.send_mail(email, f"Your {c.SITE_NAME} sign-in link",
                        f"Hi {prof['username']},\n\nTap this link to finish signing in (valid for 15 minutes, works once):\n{link}\n\nIf this wasn't you, ignore this email and consider changing your password.",
                        f'<p>Hi {prof["username"]},</p><p>Tap the button to finish signing in. The link works once and expires in 15 minutes.</p>'
                        f'<p><a href="{link}" style="background:#12b76a;color:#04210f;padding:12px 20px;border-radius:10px;text-decoration:none;font-weight:700">Sign in</a></p>'
                        f"<p style='color:#666'>If this wasn't you, ignore this email and consider changing your password.</p>")
            return jsonify({"ok": True, "need": "magic", "hint": c.mask_email(email)})
        except Exception:  # noqa: BLE001
            app.logger.exception("magic link email failed")
    c.neon_auth("/email-otp/send-verification-otp", {"email": email, "type": "sign-in"}, auth_origin())   # fallback: emailed code
    return jsonify({"ok": True, "need": "code", "hint": c.mask_email(email), "email": email,
                    "pending": c.sign_token("pending", {"uid": uid, "email": email}, 600)})


@app.post("/api/auth/login-code")
def auth_login_code():
    g1 = a_guard()
    if g1:
        return g1
    b = request.get_json(silent=True) or {}
    pend, email = c.read_token("pending", str(b.get("pending", ""))), body_email(b)
    code = re.sub(r"\D", "", str(b.get("code", "")))[:8]
    if not pend or pend.get("email") != email:
        return err("That sign-in expired. Please start again.", 401)
    if rate("lc:" + email, 10, 600):
        return err("Too many tries. Please sign in again.", 429)
    d, st, resp = c.neon_auth("/sign-in/email-otp", {"email": email, "otp": code}, auth_origin())
    if st != 200 or (d.get("user") or {}).get("id") != pend["uid"]:
        return err(c.auth_error(d, st) if st else "Could not verify the code.", 400)
    if resp is not None:
        c.neon_auth("/sign-out", {}, auth_origin(), cookies=resp.cookies)
    c.touch_profile(pend["uid"])
    prof = c.profile_by("user_id", pend["uid"])
    return with_session(make_response(jsonify({"ok": True, "user": {"username": prof["username"]}})), pend["uid"])


@app.get("/account/magic")
def magic_page():
    return render_template("magic.html")


@app.post("/api/auth/magic")
def auth_magic():
    g1 = a_guard()
    if g1:
        return g1
    if rate("mg:" + client_ip(), 20, 600):
        return err("Too many attempts. Please wait a few minutes.", 429)
    uid = c.consume_login_link(str((request.get_json(silent=True) or {}).get("token", ""))[:100])
    prof = c.profile_by("user_id", uid) if uid else None
    if not prof:
        return err("This link has expired or was already used. Please sign in again.", 400)
    c.touch_profile(uid)
    return with_session(make_response(jsonify({"ok": True, "user": {"username": prof["username"]}})), uid)


@app.post("/api/auth/forgot")
def auth_forgot():
    g1 = a_guard()
    if g1:
        return g1
    email = body_email(request.get_json(silent=True) or {})
    if email and not rate("fp:" + email, 5, 3600) and not rate("fpi:" + client_ip(), 15, 3600):
        c.neon_auth("/email-otp/send-verification-otp", {"email": email, "type": "forget-password"}, auth_origin())
    return jsonify({"ok": True})          # same answer whether or not the account exists


@app.post("/api/auth/reset")
def auth_reset():
    g1 = a_guard()
    if g1:
        return g1
    b = request.get_json(silent=True) or {}
    email, code, pw = body_email(b), re.sub(r"\D", "", str(b.get("code", "")))[:8], str(b.get("password", ""))
    if not email or len(code) < 4:
        return err("Enter the code from your email.")
    if not 8 <= len(pw) <= 128:
        return err("Password must be at least 8 characters.")
    if rate("rp:" + email, 10, 600):
        return err("Too many tries. Please request a new code.", 429)
    d, st, _ = c.neon_auth("/email-otp/reset-password", {"email": email, "otp": code, "password": pw}, auth_origin())
    if st != 200:
        return err(c.auth_error(d, st), 400 if 0 < st < 500 else 502)
    return jsonify({"ok": True})


@app.post("/api/auth/logout")
def auth_logout():
    g1 = a_guard()
    if g1:
        return g1
    r = make_response(jsonify({"ok": True}))
    r.delete_cookie("uid")
    return r


@app.get("/api/auth/me")
def auth_me():
    u = current_user() if request.cookies.get("uid") else None
    if not u:
        return jsonify({"ok": True, "user": None})
    last = c.db("GET", "orders", {"user_id": f"eq.{u['user_id']}", "select": "phone", "order": "created_at.desc", "limit": "1"})
    return jsonify({"ok": True, "user": {"username": u["username"], "email": u["email"], "phone": last[0]["phone"] if last else ""}})


@app.get("/api/account/orders")
def account_orders():
    u = current_user()
    if not u:
        return err("Please sign in.", 401)
    rows = c.db("GET", "orders", {"user_id": f"eq.{u['user_id']}", "select": "public_id,service_name,amount,status,created_at",
                                  "order": "created_at.desc", "limit": "50"})
    return jsonify({"ok": True, "orders": rows})


@app.get("/login")
def login_page():
    return render_template("login.html")


@app.get("/account")
def account_page():
    return render_template("account.html")


# ------------------------------------------------------------------ admin: sign-in domains + customers
DOMAIN_RE = re.compile(r"https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(:\d{2,5})?")


@app.get("/admin/api/auth-domains")
def admin_domains_get():
    g1 = admin_guard()
    if g1:
        return g1
    out = {"ok": True, "configured": bool(c.NEON_API_KEY), "site": site_base(), "domains": []}
    if c.NEON_API_KEY:
        try:
            out["domains"] = c.auth_domains()
        except RuntimeError as e:
            out["error"] = str(e)
    return jsonify(out)


@app.post("/admin/api/auth-domains")
def admin_domains_post():
    g1 = admin_guard()
    if g1:
        return g1
    b = request.get_json(silent=True) or {}
    domain = str(b.get("domain", "")).strip().rstrip("/").lower()
    if not DOMAIN_RE.fullmatch(domain):
        return err("Enter an address like https://shop.example.com (https, no path).")
    if not c.NEON_API_KEY:
        return err("Add NEON_API_KEY in Vercel first (Neon console, Account settings, API keys).", 400)
    try:
        if b.get("action") == "remove":
            c.remove_auth_domain(domain)
        else:
            c.add_auth_domain(domain)
    except RuntimeError as e:
        return err(str(e), 502)
    return jsonify({"ok": True})


@app.get("/admin/api/customers")
def admin_customers():
    g1 = admin_guard()
    if g1:
        return g1
    q = re.sub(r"[^A-Za-z0-9@._+-]", "", request.args.get("q", ""))[:40]
    rows = c._run("SELECT p.user_id, p.username, p.email, p.verified, p.last_seen, p.created_at, "
                  "(SELECT count(*) FROM orders o WHERE o.user_id = p.user_id) AS orders FROM profiles p "
                  "WHERE (%s = '' OR p.username ILIKE %s OR p.email ILIKE %s) ORDER BY p.created_at DESC LIMIT 100",
                  [q, f"%{q}%", f"%{q}%"])
    total = c._run("SELECT count(*) AS n FROM profiles")[0]["n"]
    return jsonify({"ok": True, "customers": rows, "total": total})


# ------------------------------------------------------------------ PRO: bot hosting
@app.get("/pro")
def pro_page():
    return render_template("orbit.html")


@app.get("/PRO")
def pro_upper():
    from flask import redirect
    return redirect("/pro", 301)


@app.get("/api/pro/catalog")
def pro_catalog_api():
    gate = need_login()
    if gate:
        return gate
    cfg = c.pro_cfg()
    if not cfg["key"] or not cfg["enabled"]:
        return jsonify({"ok": True, "enabled": False})
    out = {"ok": True, "enabled": False, "products": {"bots": False, "panels": False, "boosts": False}}
    if cfg["bots_on"]:
        try:
            cat = c.pro_catalog()
            out.update(templates=cat["templates"], tiers=[{"days": t["days"], "label": t["label"], "price": c.pro_tier_price(t)} for t in cat["tiers"]])
            out["products"]["bots"] = True
        except Exception:  # noqa: BLE001
            pass
    if cfg["panels_on"]:
        try:
            out["plans"] = [{"id": p["id"], "name": p["name"], "ram": p["ram"], "price": c.pro_plan_price(p)} for p in c.pro_panels()]
            out["products"]["panels"] = True
        except Exception:  # noqa: BLE001
            pass
    if cfg["boosts_on"]:
        try:
            out["products"]["boosts"] = bool(c.boost_platforms())
        except Exception:  # noqa: BLE001
            pass
    out["enabled"] = any(out["products"].values())
    return jsonify(out)


def _boost_on():
    cfg = c.pro_cfg()
    return bool(cfg["key"] and cfg["enabled"] and cfg["boosts_on"])


@app.get("/api/pro/boost/platforms")
def boost_platforms_api():
    gate = need_login()
    if gate:
        return gate
    if not _boost_on():
        return jsonify({"ok": True, "platforms": []})
    try:
        return jsonify({"ok": True, "platforms": c.boost_platforms()})
    except Exception:  # noqa: BLE001
        return jsonify({"ok": True, "platforms": []})


@app.get("/api/pro/boost/types")
def boost_types_api():
    gate = need_login()
    if gate:
        return gate
    if not _boost_on():
        return jsonify({"ok": True, "types": []})
    return jsonify({"ok": True, "types": c.boost_types(request.args.get("platform", "")[:40])})


@app.get("/api/pro/boost/services")
def boost_services_api():
    gate = need_login()
    if gate:
        return gate
    if not _boost_on():
        return jsonify({"ok": True, "total": 0, "services": []})
    q = re.sub(r"[^\w .+-]", "", request.args.get("q", ""))[:40]
    try:
        off = max(int(request.args.get("offset", 0)), 0)
    except ValueError:
        off = 0
    total, items = c.boost_services(request.args.get("platform", "")[:40], request.args.get("type", "")[:40], q, 40, off)
    return jsonify({"ok": True, "total": total, "services": items})


@app.get("/api/pro/check")
def pro_check():
    gate = need_login()
    if gate:
        return gate
    name = request.args.get("name", "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,38}[a-z0-9]", name):
        return jsonify({"ok": True, "valid": False, "available": False})
    try:
        return jsonify({"ok": True, "valid": True, "available": not c.pro_name_taken(name)})
    except Exception:  # noqa: BLE001
        return jsonify({"ok": True, "valid": True, "available": True})


@app.get("/admin/api/pro")
def admin_pro_get():
    g = admin_guard()
    if g:
        return g
    cfg = c.pro_cfg()
    k = cfg["key"]
    return jsonify({"ok": True, "base": c.get_settings().get("pro_base", ""), "default_base": "https://pro.bwmxmd.co.ke/api/v1",
                    "key_set": bool(k), "key_hint": ("\u2022\u2022\u2022\u2022" + k[-4:]) if len(k) > 8 else ("set" if k else ""),
                    "enabled": cfg["enabled"], "markup": cfg["markup"], "xd_rate": cfg["xd_rate"],
                    "panel_markup": cfg["panel_markup"], "boost_markup": cfg["boost_markup"], "bots_on": cfg["bots_on"],
                    "panels_on": cfg["panels_on"], "boosts_on": cfg["boosts_on"],
                    "sync_at": c.get_settings().get("pro_sync_at", ""), "sync_count": c.get_settings().get("pro_sync_count", "0")})


@app.post("/admin/api/pro")
def admin_pro_post():
    g = admin_guard()
    if g:
        return g
    b = request.get_json(silent=True) or {}
    base = str(b.get("base", "")).strip().rstrip("/")
    if base and not re.fullmatch(r"https://[\w.-]+(:\d+)?(/[\w./-]*)?", base):
        return err("API address must start with https://")
    try:
        markup, rate = float(b.get("markup", 30)), float(b.get("xd_rate", 1.39))
        pmk, bmk = float(b.get("panel_markup", 30)), float(b.get("boost_markup", 30))
    except (TypeError, ValueError):
        return err("Markups and the XD rate must be numbers.")
    if not all(0 <= x <= 1000 for x in (markup, pmk, bmk)) or not 0 < rate <= 10000:
        return err("Markups must be 0 to 1000 and the XD rate above 0.")
    rows = {"pro_base": base, "pro_enabled": "1" if b.get("enabled") else "0", "pro_markup": markup, "pro_xd_rate": rate,
            "pro_panel_markup": pmk, "pro_boost_markup": bmk, "pro_bots_on": "1" if b.get("bots_on", True) else "0",
            "pro_panels_on": "1" if b.get("panels_on", True) else "0", "pro_boosts_on": "1" if b.get("boosts_on", True) else "0"}
    key = str(b.get("key", "")).strip()
    if b.get("clear_key"):
        rows["pro_key"] = ""
    elif key:
        if len(key) < 12 or re.search(r"\s", key):
            return err("That API key doesn't look right.")
        rows["pro_key"] = key
    c.save_settings(rows)
    c._cache.pop("pro_catalog", None)
    c._cache.pop("pro_panels", None)
    return jsonify({"ok": True})


@app.post("/admin/api/pro/test")
def admin_pro_test():
    g = admin_guard()
    if g:
        return g
    c._cache.pop("pro_catalog", None)
    c._cache.pop("pro_panels", None)
    bal, code = c.bwm("GET", "/account/balance")
    if not bal.get("success"):
        return jsonify({"ok": False, "error": f"Connection failed ({code}): {str(bal.get('error') or bal)[:160]}"})
    try:
        cat = c.pro_catalog()
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"Connected, but could not load bot plans: {e}"})
    try:
        plans = [{"name": p["name"], "xd": p["xd"], "ksh": p["ksh"], "price": c.pro_plan_price(p)} for p in c.pro_panels()]
    except Exception:  # noqa: BLE001
        plans = []
    return jsonify({"ok": True, "balance": bal.get("data"), "templates": len(cat["templates"]), "plans": plans,
                    "tiers": [{"days": t["days"], "label": t["label"], "xd": t["xd"], "ksh": t["ksh"],
                               "price": c.pro_tier_price(t)} for t in cat["tiers"]]})


@app.post("/admin/api/pro/sync")
def admin_pro_sync():
    g = admin_guard()
    if g:
        return g
    try:
        n = c.bwm_sync_services()
    except Exception as e:  # noqa: BLE001
        return err(str(e)[:200], 502)
    return jsonify({"ok": True, "count": n})


@app.post("/admin/api/pro/retry-all")
def admin_pro_retry():
    g = admin_guard()
    if g:
        return g
    return jsonify({"ok": True, **c.retry_unfulfilled()})


@app.get("/admin/api/pro/bots")
def admin_pro_bots():
    g = admin_guard()
    if g:
        return g
    d, _ = c.bwm("GET", "/bots")
    if not d.get("success"):
        return err(str(d.get("error") or "Could not load bots")[:160], 502)
    return jsonify({"ok": True, "bots": d.get("data") if isinstance(d.get("data"), list) else []})


@app.post("/admin/api/pro/bots/<bid>/<act>")
def admin_pro_bot_action(bid, act):
    g = admin_guard()
    if g:
        return g
    if act not in ("start", "stop", "restart") or not re.fullmatch(r"[\w-]{4,64}", bid):
        return err("Bad request")
    d, code = c.bwm("POST", f"/bots/{bid}/{act}", {})
    return jsonify({"ok": bool(d.get("success")), "error": None if d.get("success") else str(d.get("error") or d)[:160]}), (200 if d.get("success") else 502)


# ------------------------------------------------------------------ SEO platform pages (keep last: catch-all)
@app.get("/<slug>")
def legacy_platform(slug):
    if slug in {c.slugify(p[0]) for p in c.PLATFORMS}:
        return redirect(f"/pro/{slug}", 301)
    return not_found(None)


@app.get("/pro/<slug>")
def platform_page(slug):
    if not re.fullmatch(r"[a-z0-9-]{2,30}", slug) or slug == "other":
        return not_found(None)
    try:
        svcs = c.public_services()
    except Exception:  # noqa: BLE001
        return not_found(None)
    p = next((x for x in c.platform_summary(svcs) if c.slugify(x["name"]) == slug), None)
    if not p:
        return not_found(None)
    if not current_user(False):          # signed-out visitors only get a description, no services or prices
        base = site_base()
        canonical = f"{base}/pro/{slug}"
        ld = {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Home", "item": base + "/"},
            {"@type": "ListItem", "position": 2, "name": p["name"], "item": canonical}]}
        return render_template("platform.html", p=p, services=[], types=[], kinds="followers, likes, views and more", min_price=0,
                               intro=f"Grow your {p['name']} with followers, likes, views and more. Create a free account to see our "
                                     f"{p['name']} services, pay securely with M-Pesa and track every order live.",
                               ld=ld, canonical=canonical, gated=True)
    items = [s for s in svcs if s["platform"] == p["name"]]
    counts = {}
    for s in items:
        counts[s["type"]] = counts.get(s["type"], 0) + 1
    types = sorted(counts.items(), key=lambda kv: -kv[1])
    kinds = ", ".join(t.lower() for t, _ in types[:4] if t != "Other") or "growth services"
    min_price = min(s["price"] for s in items)
    intro = (f"Choose from {len(items)} {p['name']} services: {kinds}. Pay securely with an M-Pesa STK push, "
             "no sign-up, and track your order live.")
    items = items[:300]
    base = site_base()
    canonical = f"{base}/pro/{slug}"
    ld = {"@context": "https://schema.org", "@graph": [
        {"@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Home", "item": base + "/"},
            {"@type": "ListItem", "position": 2, "name": p["name"], "item": canonical}]},
        {"@type": "ItemList", "name": f"{p['name']} services", "itemListElement": [
            {"@type": "ListItem", "position": i + 1, "item": {
                "@type": "Service", "name": s["title"], "provider": {"@type": "Organization", "name": c.SITE_NAME},
                "offers": {"@type": "Offer", "priceCurrency": "KES", "price": f"{s['price']:.2f}", "description": "Price per 1000"}}}
            for i, s in enumerate(items[:20])]}]}
    return render_template("platform.html", p=p, services=items, types=types, kinds=kinds, min_price=min_price,
                           intro=intro, ld=ld, canonical=canonical, gated=False)
