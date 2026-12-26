import os
import sqlite3
import uuid
from datetime import datetime, timezone
from functools import wraps
from flask import Flask, jsonify, request, send_from_directory, Response

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "change-me-in-env")

DATA_DIR = os.getenv("DATA_DIR", ".")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
DB_PATH = os.path.join(DATA_DIR, "app.db")
os.makedirs(UPLOAD_DIR, exist_ok=True)

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS", "admin123")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                method TEXT NOT NULL,
                wallet_or_number TEXT DEFAULT '',
                tx_hash TEXT DEFAULT '',
                screenshot_file TEXT DEFAULT '',
                coupon_code TEXT DEFAULT '',
                amount_usd TEXT NOT NULL,
                status TEXT DEFAULT 'PENDING',
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS discount_coupons (
                code TEXT PRIMARY KEY,
                discount_type TEXT NOT NULL, -- 'percent' or 'flat'
                discount_value REAL NOT NULL,
                max_uses INTEGER DEFAULT 500,
                used_count INTEGER DEFAULT 0,
                active INTEGER DEFAULT 1
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS payouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                method TEXT NOT NULL,
                phone_number TEXT NOT NULL,
                usdt_amount REAL NOT NULL,
                bdt_amount REAL NOT NULL,
                note TEXT DEFAULT '',
                status TEXT DEFAULT 'PENDING',
                created_at TEXT NOT NULL
            )
        """)
        conn.execute(
            "INSERT OR IGNORE INTO discount_coupons (code, discount_type, discount_value, max_uses) VALUES ('SAVE20', 'percent', 20.0, 500)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO discount_coupons (code, discount_type, discount_value, max_uses) VALUES ('OFF1', 'flat', 1.0, 500)"
        )
        conn.commit()


init_db()


def check_auth(auth):
    return auth and auth.username == ADMIN_USER and auth.password == ADMIN_PASS


def requires_admin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not check_auth(request.authorization):
            return Response(
                "Authentication required",
                401,
                {"WWW-Authenticate": 'Basic realm="Admin Panel"'},
            )
        return f(*args, **kwargs)
    return decorated


@app.get("/")
def index():
    return jsonify({
        "service": "PRSocialBot Payment & Update API",
        "status": "ok",
        "endpoints": [
            "/health",
            "/api/config",
            "/api/coupon/validate",
            "/api/payments/submit",
            "/api/payments/status",
            "/api/payouts/request",
            "/admin/payments",
            "/admin/payouts",
        ],
    })


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@app.get("/api/config")
def api_config():
    bkash_nums = [n.strip() for n in os.getenv("BKASH_NUMBERS", "01700000000,01800000000").split(",") if n.strip()]
    nagad_nums = [n.strip() for n in os.getenv("NAGAD_NUMBERS", "01900000000,01600000000").split(",") if n.strip()]
    return jsonify({
        "price_usd": os.getenv("PRICE_USD", "5.00"),
        "usdt_bep20_address": os.getenv("USDT_BEP20_ADDRESS", ""),
        "bkash_numbers": bkash_nums[:2] if len(bkash_nums) >= 2 else bkash_nums,
        "nagad_numbers": nagad_nums[:2] if len(nagad_nums) >= 2 else nagad_nums,
        "usdt_to_bdt_rate": float(os.getenv("USDT_TO_BDT_RATE", "120.0")),
        "latest_version_code": int(os.getenv("LATEST_VERSION_CODE", "1")),
        "latest_version_name": os.getenv("LATEST_VERSION_NAME", "1.0"),
        "apk_download_url": os.getenv("APK_DOWNLOAD_URL", ""),
        "force_update": os.getenv("FORCE_UPDATE", "false").lower() == "true",
    })


@app.post("/api/coupon/validate")
def validate_coupon():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    base_price = float(os.getenv("PRICE_USD", "5.00"))

    if not code:
        return jsonify({"ok": False, "error": "Coupon code required"}), 400

    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM discount_coupons WHERE code = ? AND active = 1",
            (code,),
        ).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Invalid coupon"}), 404
        if row["used_count"] >= row["max_uses"]:
            return jsonify({"ok": False, "error": "Coupon usage limit reached"}), 409

        if row["discount_type"] == "percent":
            discount = round(base_price * (row["discount_value"] / 100.0), 2)
        else:
            discount = round(row["discount_value"], 2)

        final_price = max(0.0, round(base_price - discount, 2))

    return jsonify({
        "ok": True,
        "code": code,
        "base_price_usd": f"{base_price:.2f}",
        "discount_usd": f"{discount:.2f}",
        "final_price_usd": f"{final_price:.2f}",
    })


@app.post("/api/payments/submit")
def submit_payment():
    username = (request.form.get("username") or "").strip()
    method = (request.form.get("method") or "usdt_bep20").strip()
    wallet_or_number = (request.form.get("wallet_or_number") or "").strip()
    tx_hash = (request.form.get("tx_hash") or "").strip()
    coupon_code = (request.form.get("coupon_code") or "").strip().upper()
    amount_usd = (request.form.get("amount_usd") or os.getenv("PRICE_USD", "5.00")).strip()
    screenshot = request.files.get("screenshot")

    if not username:
        return jsonify({"ok": False, "error": "Username is required"}), 400

    has_screenshot = bool(screenshot and screenshot.filename)
    if not tx_hash and not has_screenshot:
        return jsonify({"ok": False, "error": "Provide either TrxID/TxHash or Screenshot"}), 400

    saved_name = ""
    if has_screenshot:
        ext = os.path.splitext(screenshot.filename)[1].lower()
        if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
            ext = ".jpg"
        saved_name = f"{uuid.uuid4().hex}{ext}"
        screenshot.save(os.path.join(UPLOAD_DIR, saved_name))

    with get_db() as conn:
        if coupon_code:
            conn.execute(
                "UPDATE discount_coupons SET used_count = used_count + 1 WHERE code = ? AND active = 1 AND used_count < max_uses",
                (coupon_code,),
            )
        cur = conn.execute(
            """INSERT INTO payments
               (username, method, wallet_or_number, tx_hash, screenshot_file, coupon_code, amount_usd, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)""",
            (username, method, wallet_or_number, tx_hash, saved_name, coupon_code, amount_usd, utc_now()),
        )
        conn.commit()
        payment_id = cur.lastrowid

    return jsonify({"ok": True, "id": payment_id, "status": "PENDING"})


@app.get("/api/payments/status")
def payment_status():
    username = (request.args.get("username") or "").strip()
    if not username:
        return jsonify({"ok": False, "error": "username required"}), 400

    with get_db() as conn:
        row = conn.execute(
            "SELECT id, method, coupon_code, amount_usd, status, created_at FROM payments WHERE username = ? ORDER BY id DESC LIMIT 1",
            (username,),
        ).fetchone()

    if not row:
        return jsonify({"ok": True, "status": "NONE"})
    return jsonify({"ok": True, **dict(row)})


@app.post("/api/payouts/request")
def request_payout():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    method = (data.get("method") or "bkash").strip().lower()
    phone = (data.get("phone_number") or "").strip()
    usdt_amount = float(data.get("usdt_amount") or 0)
    note = (data.get("note") or "").strip()

    if not username or not phone or usdt_amount <= 0:
        return jsonify({"ok": False, "error": "username, phone_number, and usdt_amount required"}), 400
    if method not in {"bkash", "nagad"}:
        return jsonify({"ok": False, "error": "method must be bkash or nagad"}), 400

    rate = float(os.getenv("USDT_TO_BDT_RATE", "120.0"))
    bdt_amount = round(usdt_amount * rate, 2)

    with get_db() as conn:
        cur = conn.execute(
            """INSERT INTO payouts (username, method, phone_number, usdt_amount, bdt_amount, note, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)""",
            (username, method, phone, usdt_amount, bdt_amount, note, utc_now()),
        )
        conn.commit()
        payout_id = cur.lastrowid

    return jsonify({"ok": True, "id": payout_id, "bdt_amount": bdt_amount, "status": "PENDING"})


@app.get("/uploads/<filename>")
@requires_admin
def get_upload(filename):
    return send_from_directory(UPLOAD_DIR, filename)


@app.get("/admin/payments")
@requires_admin
def admin_payments():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM payments ORDER BY id DESC").fetchall()

    html_rows = []
    for r in rows:
        shot = f'<a href="/uploads/{r["screenshot_file"]}" target="_blank">View</a>' if r["screenshot_file"] else "-"
        html_rows.append(f"""
            <tr>
              <td>{r['id']}</td>
              <td>{r['username']}</td>
              <td>{r['method']}</td>
              <td>{r['wallet_or_number']}</td>
              <td>{r['tx_hash'] or '-'}</td>
              <td>{r['coupon_code'] or '-'}</td>
              <td>{r['amount_usd']} USDT</td>
              <td>{shot}</td>
              <td>{r['status']}</td>
              <td>
                <form method="post" action="/admin/payments/{r['id']}/status" style="display:inline">
                  <button name="status" value="APPROVED">Approve</button>
                  <button name="status" value="REJECTED">Reject</button>
                </form>
              </td>
            </tr>
        """)
    return f"""
    <html><body style="font-family:sans-serif;background:#0f172a;color:#e2e8f0;padding:24px">
      <h2>Payments Queue</h2>
      <p><a href="/admin/payouts" style="color:#38bdf8">Go to Payouts / Settlements</a></p>
      <table border="1" cellpadding="8" cellspacing="0" style="border-collapse:collapse;width:100%">
        <tr><th>ID</th><th>User</th><th>Method</th><th>Target</th><th>TxHash/TrxID</th><th>Coupon</th><th>Amount</th><th>Screenshot</th><th>Status</th><th>Action</th></tr>
        {''.join(html_rows)}
      </table>
    </body></html>
    """


@app.post("/admin/payments/<int:payment_id>/status")
@requires_admin
def update_payment_status(payment_id):
    status = request.form.get("status", "PENDING")
    with get_db() as conn:
        conn.execute("UPDATE payments SET status = ? WHERE id = ?", (status, payment_id))
        conn.commit()
    return Response('<script>location.href="/admin/payments";</script>', mimetype="text/html")


@app.get("/admin/payouts")
@requires_admin
def admin_payouts():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM payouts ORDER BY id DESC").fetchall()

    html_rows = []
    for r in rows:
        html_rows.append(f"""
            <tr>
              <td>{r['id']}</td>
              <td>{r['username']}</td>
              <td>{r['method'].upper()}</td>
              <td>{r['phone_number']}</td>
              <td>{r['usdt_amount']} USDT</td>
              <td>{r['bdt_amount']} BDT</td>
              <td>{r['note'] or '-'}</td>
              <td>{r['status']}</td>
              <td>
                <form method="post" action="/admin/payouts/{r['id']}/status" style="display:inline">
                  <button name="status" value="PAID">Mark Paid</button>
                  <button name="status" value="REJECTED">Reject</button>
                </form>
              </td>
            </tr>
        """)
    return f"""
    <html><body style="font-family:sans-serif;background:#0f172a;color:#e2e8f0;padding:24px">
      <h2>bKash / Nagad Payout Settlements</h2>
      <p><a href="/admin/payments" style="color:#38bdf8">Back to Payments</a></p>
      <table border="1" cellpadding="8" cellspacing="0" style="border-collapse:collapse;width:100%">
        <tr><th>ID</th><th>User</th><th>Method</th><th>Phone</th><th>USDT</th><th>BDT</th><th>Note</th><th>Status</th><th>Action</th></tr>
        {''.join(html_rows)}
      </table>
    </body></html>
    """


@app.post("/admin/payouts/<int:payout_id>/status")
@requires_admin
def update_payout_status(payout_id):
    status = request.form.get("status", "PENDING")
    with get_db() as conn:
        conn.execute("UPDATE payouts SET status = ? WHERE id = ?", (status, payout_id))
        conn.commit()
    return Response('<script>location.href="/admin/payouts";</script>', mimetype="text/html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))