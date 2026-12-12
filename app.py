import csv
import hashlib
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


@app.context_processor
def inject():
    return {"site": c.SITE_NAME, "whatsapp": c.WHATSAPP}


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
    try:
        qty = int(b.get("quantity"))
    except (TypeError, ValueError):
        return err("Enter a valid quantity.")
    svc = c.find_service(str(b.get("service", "")))
    if not svc:
        return err("That service is not available.", 404)
    if qty < int(float(svc["min"])) or qty > int(float(svc["max"])):
        return err(f"Quantity must be between {int(float(svc['min']))} and {int(float(svc['max']))}.")
    amount = c.price_for(svc, qty)
    if amount > c.MAX_ORDER_KES:
        return err(f"Maximum order is KES {c.MAX_ORDER_KES:,}. Please reduce the quantity.")

    ip = client_ip()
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
                "public_id": c.new_public_id(), "service_id": str(svc["service"]), "service_name": str(svc["name"])[:200],
                "link": link, "quantity": qty, "amount": amount, "phone": phone, "ip": ip})[0]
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


def public_view(o):
    return {"public_id": o["public_id"], "service": o["service_name"], "quantity": o["quantity"],
            "amount": o["amount"], "status": o["status"], "link": o["link"], "receipt": o.get("receipt"),
            "message": o.get("pay_message") if o["status"] == "payment_failed" else None,
            "remains": o.get("remains"), "phone": c.mask_phone(o["phone"]), "created_at": o["created_at"]}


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
    return jsonify({"ok": True, "orders": rows[:per], "more": len(rows) > per})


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
        if o["status"] in ("paid", "paid_unfulfilled") and not o.get("orbit_order"):
            o = c.fulfill(o)
        else:
            return err("Only paid orders without a supplier order can be retried.")
    elif a == "refresh":
        o = c.refresh_orbit(o)
    elif a == "cancel":
        if not o.get("orbit_order"):
            return err("This order has no supplier order to cancel.")
        d, _ = c.orbit({"action": "cancel", "order": o["orbit_order"]})
        c.patch(o["id"], {"notes": ((o.get("notes") or "") + f"\nCancel requested: {str(d)[:150]}").strip()})
        o = c.get_order(o["public_id"])
    elif a == "status":
        if b.get("value") not in STATUSES:
            return err("Invalid status")
        o = c.patch(o["id"], {"status": b["value"]})[0]
    elif a == "note":
        o = c.patch(o["id"], {"notes": str(b.get("value", ""))[:1000]})[0]
    else:
        return err("Unknown action")
    return jsonify({"ok": True, "order": o})


@app.get("/admin/api/settings")
def admin_settings_get():
    g = admin_guard()
    if g:
        return g
    c._cache.pop("settings", None)
    return jsonify({"ok": True, "settings": c.get_settings()})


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
    c.save_settings({"channel": ch, "markup": m, "announcement": str(b.get("announcement", ""))[:300],
                     "maintenance": "1" if b.get("maintenance") else "0",
                     "hidden": re.sub(r"[^0-9,]", "", str(b.get("hidden", "")))})
    return jsonify({"ok": True})


@app.get("/admin/api/services")
def admin_services():
    g = admin_guard()
    if g:
        return g
    mult, hidden, out = c._mult(), c._hidden(), []
    for x in c.get_services():
        try:
            out.append({"id": str(x["service"]), "name": x.get("name", ""), "category": x.get("category", ""),
                        "cost": float(x["rate"]), "price": float(x["rate"]) * mult, "hidden": str(x["service"]) in hidden})
        except (KeyError, TypeError, ValueError):
            continue
    return jsonify({"ok": True, "services": out})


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
