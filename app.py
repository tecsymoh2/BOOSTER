import hmac
import os
import uuid

import requests
from flask import Flask, jsonify, request

try:
    from dotenv import load_dotenv
    load_dotenv()  # local dev only; on Vercel use dashboard env vars
except ImportError:
    pass

app = Flask(__name__)

API_URL = os.getenv("ORBIT_API_URL", "https://orbitgrowth.co.ke/api/v2")
API_KEY = os.getenv("ORBIT_GROWTH_API_KEY", "")
ACCESS_TOKEN = os.getenv("APP_ACCESS_TOKEN", "")  # protects YOUR endpoints


def orbit(payload, idempotency_key=None):
    """Send a form-encoded POST to Orbit Growth and return (json, status)."""
    if not API_KEY:
        return {"error": "ORBIT_GROWTH_API_KEY is not configured"}, 500
    headers = {}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    try:
        r = requests.post(
            API_URL,
            data={"key": API_KEY, **payload},
            headers=headers,
            timeout=30,
        )
        try:
            return r.json(), r.status_code
        except ValueError:
            return {"error": "Invalid response from provider", "body": r.text[:500]}, 502
    except requests.RequestException as e:
        return {"error": f"Upstream request failed: {e}"}, 502


@app.before_request
def require_token():
    # Fail closed: without APP_ACCESS_TOKEN nobody can use the endpoints,
    # otherwise anyone on the internet could spend your wallet.
    if request.endpoint in ("dashboard", "health"):
        return None
    supplied = request.headers.get("X-Access-Token", "")
    if not ACCESS_TOKEN or not hmac.compare_digest(supplied, ACCESS_TOKEN):
        return jsonify({"error": "Unauthorized"}), 401


@app.get("/")
def dashboard():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "dashboard.html")
    with open(path, encoding="utf-8") as f:
        return f.read(), 200, {"Content-Type": "text/html; charset=utf-8"}


@app.get("/api/health")
def health():
    return jsonify({"ok": True})


@app.get("/api/services")
def services():
    data, code = orbit({"action": "services"})
    return jsonify(data), code


@app.get("/api/balance")
def balance():
    data, code = orbit({"action": "balance"})
    return jsonify(data), code


@app.post("/api/order")
def order():
    body = request.get_json(silent=True) or {}
    service = str(body.get("service", "")).strip()
    link = str(body.get("link", "")).strip()
    try:
        quantity = int(body.get("quantity", 0))
    except (TypeError, ValueError):
        quantity = 0
    if not service or not link or quantity <= 0:
        return jsonify({"error": "service, link and a positive quantity are required"}), 400

    # Reuse the same Idempotency-Key header when retrying the same order.
    key = request.headers.get("Idempotency-Key") or str(uuid.uuid4())
    data, code = orbit(
        {"action": "add", "service": service, "link": link, "quantity": quantity},
        idempotency_key=key,
    )
    if isinstance(data, dict):
        data["idempotency_key"] = key
    return jsonify(data), code


@app.route("/api/status", methods=["GET", "POST"])
def status():
    if request.method == "POST":
        orders = (request.get_json(silent=True) or {}).get("orders", [])
    else:
        orders = request.args.get("orders", "").split(",")
    ids = [str(o).strip() for o in orders if str(o).strip()]
    if not ids:
        return jsonify({"error": "orders is required"}), 400
    data, code = orbit({"action": "status", "order": ",".join(ids)})
    return jsonify(data), code


@app.post("/api/cancel")
def cancel():
    order_id = str((request.get_json(silent=True) or {}).get("order", "")).strip()
    if not order_id:
        return jsonify({"error": "order is required"}), 400
    data, code = orbit({"action": "cancel", "order": order_id})
    return jsonify(data), code
