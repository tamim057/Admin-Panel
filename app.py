import hmac
import os
import sqlite3
import uuid
from functools import wraps
from pathlib import Path
from typing import Optional

from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template_string,
    request,
    send_from_directory,
    url_for,
)
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR))
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", DATA_DIR / "uploads"))
DB_PATH = Path(os.environ.get("DB_PATH", DATA_DIR / "payments.db"))

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET_KEY", "change-this-in-production")
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES + 1024 * 256

ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "change-me")

USDT_BEP20_ADDRESS = os.environ.get("USDT_BEP20_ADDRESS", "").strip()
NETWORK_NAME = os.environ.get("NETWORK_NAME", "BNB Smart Chain (BEP20)").strip()
PRICE_USD = float(os.environ.get("PRICE_USD", "5.00"))

LATEST_VERSION_CODE = int(os.environ.get("LATEST_VERSION_CODE", "1"))
LATEST_VERSION_NAME = os.environ.get("LATEST_VERSION_NAME", "1.0")
APK_DOWNLOAD_URL = os.environ.get("APK_DOWNLOAD_URL", "").strip()
RELEASE_NOTES = os.environ.get("RELEASE_NOTES", "Bug fixes and stability improvements.").strip()
FORCE_UPDATE = os.environ.get("FORCE_UPDATE", "false").strip().lower() in {"1", "true", "yes"}


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def get_db() -> sqlite3.Connection:
    ensure_dirs()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                tx_hash TEXT NOT NULL,
                amount TEXT NOT NULL,
                screenshot_filename TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                note TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_payments_user_tx ON payments (username, tx_hash)"
        )
        conn.commit()


def allowed_file(filename: str) -> bool:
    if "." not in filename:
        return False
    ext = filename.rsplit(".", 1)[1].lower()
    return ext in ALLOWED_EXTENSIONS


def check_auth(username: str, password: str) -> bool:
    return hmac.compare_digest(username, ADMIN_USER) and hmac.compare_digest(password, ADMIN_PASS)


def requires_admin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.authorization
        if not auth or not check_auth(auth.username or "", auth.password or ""):
            return Response(
                "Authentication required.",
                401,
                {"WWW-Authenticate": 'Basic realm="PRSocialBot Admin"'},
            )
        return f(*args, **kwargs)

    return decorated


def clean_tx_hash(tx_hash: str) -> str:
    return tx_hash.strip().lower()


def is_valid_tx_hash(tx_hash: str) -> bool:
    if not tx_hash.startswith("0x") or len(tx_hash) != 66:
        return False
    return all(c in "0123456789abcdef" for c in tx_hash[2:])


def parse_amount(raw: str) -> Optional[float]:
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if val <= 0 or val > 1_000_000:
        return None
    return val


@app.get("/")
def index():
    return jsonify(
        {
            "service": "PRSocialBot Payment & Update API",
            "status": "ok",
            "endpoints": [
                "/health",
                "/api/config",
                "/api/payments/submit",
                "/api/payments/status",
                "/admin/payments",
            ],
        }
    )


@app.get("/health")
def health():
    return jsonify({"ok": True})


@app.get("/api/config")
def api_config():
    return jsonify(
        {
            "usdt_bep20_address": USDT_BEP20_ADDRESS,
            "network": NETWORK_NAME,
            "price_usd": PRICE_USD,
            "latest_version_code": LATEST_VERSION_CODE,
            "latest_version_name": LATEST_VERSION_NAME,
            "apk_download_url": APK_DOWNLOAD_URL,
            "release_notes": RELEASE_NOTES,
            "force_update": FORCE_UPDATE,
        }
    )


@app.post("/api/payments/submit")
def submit_payment():
    username = (request.form.get("username") or "").strip()
    tx_hash = clean_tx_hash(request.form.get("tx_hash") or "")
    amount_raw = (request.form.get("amount") or "").strip()
    screenshot = request.files.get("screenshot")

    if not username or len(username) > 80:
        return jsonify({"error": "Valid app username is required."}), 400
    if not is_valid_tx_hash(tx_hash):
        return jsonify({"error": "Invalid BEP20 transaction hash (expected 0x + 64 hex chars)."}), 400

    amount_val = parse_amount(amount_raw)
    if amount_val is None:
        return jsonify({"error": "Valid USDT amount is required."}), 400

    if screenshot is None or not screenshot.filename:
        return jsonify({"error": "Payment screenshot is required."}), 400

    safe_name = secure_filename(screenshot.filename)
    if not allowed_file(safe_name):
        return jsonify({"error": "Screenshot must be PNG, JPG, JPEG, or WEBP."}), 400

    data = screenshot.read()
    if not data:
        return jsonify({"error": "Uploaded screenshot is empty."}), 400
    if len(data) > MAX_UPLOAD_BYTES:
        return jsonify({"error": "Screenshot must be 5 MB or smaller."}), 400

    ext = safe_name.rsplit(".", 1)[1].lower()
    stored_name = f"{uuid.uuid4().hex}.{ext}"

    ensure_dirs()
    file_path = UPLOAD_DIR / stored_name
    file_path.write_bytes(data)

    with get_db() as conn:
        existing = conn.execute(
            "SELECT id, status FROM payments WHERE tx_hash = ?",
            (tx_hash,),
        ).fetchone()
        if existing is not None:
            file_path.unlink(missing_ok=True)
            return (
                jsonify(
                    {
                        "error": "This transaction hash has already been submitted.",
                        "status": existing["status"],
                    }
                ),
                409,
            )

        conn.execute(
            """
            INSERT INTO payments (username, tx_hash, amount, screenshot_filename, status)
            VALUES (?, ?, ?, ?, 'pending')
            """,
            (username, tx_hash, f"{amount_val:.2f}", stored_name),
        )
        conn.commit()

    return (
        jsonify(
            {
                "ok": True,
                "status": "pending",
                "message": "Payment submitted. Waiting for admin verification.",
            }
        ),
        201,
    )


@app.get("/api/payments/status")
def payment_status():
    username = (request.args.get("username") or "").strip()
    tx_hash = clean_tx_hash(request.args.get("tx_hash") or "")

    if not username or not tx_hash:
        return jsonify({"error": "username and tx_hash query parameters are required."}), 400

    with get_db() as conn:
        row = conn.execute(
            """
            SELECT status, amount, note, created_at, updated_at
            FROM payments
            WHERE username = ? AND tx_hash = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (username, tx_hash),
        ).fetchone()

    if row is None:
        return jsonify({"error": "Payment record not found."}), 404

    return jsonify(
        {
            "status": row["status"],
            "amount": row["amount"],
            "note": row["note"] or "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
    )


@app.get("/uploads/<path:filename>")
@requires_admin
def uploaded_file(filename: str):
    safe = Path(secure_filename(filename)).name
    if not safe or not (UPLOAD_DIR / safe).exists():
        return Response("Not found", 404)
    return send_from_directory(UPLOAD_DIR, safe)


ADMIN_TEMPLATE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>PRSocialBot Payments Admin</title>
  <style>
    body { font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; margin: 24px; }
    table { width: 100%; border-collapse: collapse; background: #1e293b; border-radius: 8px; overflow: hidden; }
    th, td { padding: 10px 12px; border-bottom: 1px solid #334155; text-align: left; font-size: 13px; }
    th { background: #0f172a; color: #38bdf8; }
    a { color: #38bdf8; }
    button { padding: 6px 10px; border: 0; border-radius: 4px; cursor: pointer; font-weight: 600; }
    .approve { background: #10b981; color: #052e16; }
    .reject { background: #ef4444; color: #fff; }
    .badge { padding: 2px 8px; border-radius: 999px; font-size: 11px; text-transform: uppercase; }
    .pending { background: #f59e0b; color: #111827; }
    .approved { background: #10b981; color: #052e16; }
    .rejected { background: #ef4444; color: #fff; }
    input[type=text] { padding: 5px 8px; border-radius: 4px; border: 1px solid #475569; background: #0f172a; color: #e2e8f0; width: 140px; }
    form { display: inline-flex; gap: 6px; align-items: center; }
  </style>
</head>
<body>
  <h2>Payments Queue</h2>
  <table>
    <thead>
      <tr>
        <th>ID</th>
        <th>User</th>
        <th>Tx Hash</th>
        <th>Amount</th>
        <th>Screenshot</th>
        <th>Status</th>
        <th>Action</th>
      </tr>
    </thead>
    <tbody>
      {% for p in payments %}
      <tr>
        <td>{{ p["id"] }}</td>
        <td>{{ p["username"] }}</td>
        <td style="font-family: monospace;">{{ p["tx_hash"] }}</td>
        <td>{{ p["amount"] }} USDT</td>
        <td><a href="{{ url_for('uploaded_file', filename=p['screenshot_filename']) }}" target="_blank">View</a></td>
        <td><span class="badge {{ p['status'] }}">{{ p["status"] }}</span></td>
        <td>
          <form method="post" action="{{ url_for('admin_review', payment_id=p['id']) }}">
            <input type="text" name="note" value="{{ p['note'] or '' }}" placeholder="Optional note">
            <button class="approve" name="action" value="approve" type="submit">Approve</button>
            <button class="reject" name="action" value="reject" type="submit">Reject</button>
          </form>
        </td>
      </tr>
      {% else %}
      <tr><td colspan="7">No payments submitted yet.</td></tr>
      {% endfor %}
    </tbody>
  </table>
</body>
</html>
"""


@app.get("/admin/payments")
@requires_admin
def admin_payments():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM payments ORDER BY id DESC").fetchall()
    return render_template_string(ADMIN_TEMPLATE, payments=rows)


@app.post("/admin/payments/<int:payment_id>/review")
@requires_admin
def admin_review(payment_id: int):
    action = (request.form.get("action") or "").strip().lower()
    note = (request.form.get("note") or "").strip()[:240]
    if action not in {"approve", "reject"}:
        return Response("Invalid action", 400)

    new_status = "approved" if action == "approve" else "rejected"
    with get_db() as conn:
        conn.execute(
            """
            UPDATE payments
            SET status = ?, note = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (new_status, note, payment_id),
        )
        conn.commit()

    return redirect(url_for("admin_payments"))


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)