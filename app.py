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

from flask import Flask, Response, jsonify, make_response, render_template, request  # noqa: E402
from werkzeug.exceptions import HTTPException  # noqa: E402

import core as c  # noqa: E402

app = Flask(__name__)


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
    return render_template("index.html")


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
    urls = ["/", "/terms", "/privacy"] + ["/" + p["slug"] for p in nav_platforms()]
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
                    "channel": s.get("channel", "")})


@app.get("/api/services")
def services():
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
    if c.get_settings().get("maintenance") == "1":
        return err("The store is temporarily closed. Please try again soon.", 503)
    b = request.get_json(silent=True) or {}
    if not b.get("accepted"):
        return err("Please accept the Terms and Privacy Policy to continue.")
    phone = c.norm_phone(str(b.get("phone", "")))
    if not phone:
        return err("Enter a valid M-Pesa number, e.g. 0712345678.")
    link = str(b.get("link", "")).strip()
    if not re.fullmatch(r"https?://\S{4,500}", link):
        return err("Enter a valid link starting with https://")
    ip = client_ip()
    if b.get("code") and too_many(ip):
        return err("Too many attempts. Please wait a few minutes.", 429)
    try:
        q = c.build_quote(b, phone)
    except ValueError as e:
        return err(str(e))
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
                "public_id": c.new_public_id(), "service_id": q["service_id"], "service_name": q["name"],
                "link": link, "quantity": q["quantity"], "amount": amount, "phone": phone, "ip": ip,
                "coupon": q["coupon"], "discount": q["discount"], "items": q["items"]})[0]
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
    if tl_code >= 500 or tl_code in (401, 403):
        return err("M-Pesa payments are temporarily unavailable. Please try again shortly or contact support.", 502)
    return err(str(msg), 502)


@app.get("/api/popular")
def popular():
    try:
        items = c.popular_services()
    except Exception:  # noqa: BLE001
        items = []
    return jsonify({"ok": True, "services": items if len(items) >= 2 else []})


@app.get("/api/bundles")
def bundles():
    try:
        return jsonify({"ok": True, "bundles": c.public_bundles()})
    except Exception:  # noqa: BLE001
        return jsonify({"ok": True, "bundles": []})


def public_view(o):
    items = [{"name": i.get("name"), "quantity": i.get("quantity"), "status": i.get("status")} for i in (o.get("items") or [])]
    return {"public_id": o["public_id"], "service": o["service_name"], "quantity": o["quantity"],
            "amount": o["amount"], "status": o["status"], "link": o["link"], "receipt": o.get("receipt"),
            "message": o.get("pay_message") if o["status"] == "payment_failed" else None,
            "remains": o.get("remains"), "phone": c.mask_phone(o["phone"]), "created_at": o["created_at"],
            "items": items, "discount": o.get("discount") or 0, "coupon": o.get("coupon"),
            "refund_amount": o.get("refund_amount")}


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
        if o["status"] in ("paid", "paid_unfulfilled") and (o.get("items") or not o.get("orbit_order")):
            o = c.fulfill(o)
        else:
            return err("Only paid orders without a supplier order can be retried.")
    elif a == "refresh":
        o = c.refresh_orbit(o)
    elif a == "cancel":
        if not o.get("orbit_order"):
            return err("This order has no supplier order to cancel.")
        res = []
        for oid_ in str(o["orbit_order"]).split(","):
            d, _ = c.orbit({"action": "cancel", "order": oid_.strip()})
            res.append(f"{oid_.strip()}: {str(d)[:80]}")
        c.patch(o["id"], {"notes": ((o.get("notes") or "") + "\nCancel requested: " + "; ".join(res)).strip()})
        o = c.get_order(o["public_id"])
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
    return jsonify({"ok": True, "settings": c.get_settings(), "platforms": plats})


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
                        "custom_name": ov.get("display_name") or "", "note": ov.get("note") or "",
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
           "note": str(b.get("note", "")).strip()[:80] or None, "pinned": bool(b.get("pinned")), "markup": markup}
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


# ------------------------------------------------------------------ SEO platform pages (keep last: catch-all)
@app.get("/<slug>")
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
    canonical = f"{base}/{slug}"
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
                           intro=intro, ld=ld, canonical=canonical)
