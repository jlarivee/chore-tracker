#!/usr/bin/env python3
"""
Larivee House Chore Tracker — Flask backend
Photo → Claude vision → Google Sheets → Todoist → Done
"""

import os
import sys
import io
import json
import base64
import secrets
import time
import uuid
import logging
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path

from flask import Flask, request, jsonify, send_from_directory
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import jwt as pyjwt
import anthropic
import gspread
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
from PIL import Image

# ── Env validation ───────────────────────────────────────────────────────────

REQUIRED = ["JOSHOS_PIN", "ANTHROPIC_API_KEY", "GOOGLE_SHEETS_CREDENTIALS", "GOOGLE_SHEET_ID"]
missing = [s for s in REQUIRED if not os.environ.get(s)]
if missing:
    print(f"FATAL: Missing secrets: {', '.join(missing)}", file=sys.stderr)
    sys.exit(1)

PIN = os.environ["JOSHOS_PIN"]
ANTHROPIC_KEY = os.environ["ANTHROPIC_API_KEY"]
SHEET_ID = os.environ["GOOGLE_SHEET_ID"]
DRIVE_FOLDER_ID = os.environ.get("GOOGLE_DRIVE_FOLDER_ID", "")
TODOIST_TOKEN = os.environ.get("TODOIST_API_TOKEN", "")
JWT_SECRET = os.environ.get("JWT_SECRET_KEY") or secrets.token_hex(32)

# ── Google credentials ───────────────────────────────────────────────────────

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
_cred_json = json.loads(os.environ["GOOGLE_SHEETS_CREDENTIALS"])
_credentials = Credentials.from_service_account_info(_cred_json, scopes=SCOPES)

def get_sheet():
    gc = gspread.authorize(_credentials)
    return gc.open_by_key(SHEET_ID).sheet1

def get_drive_service():
    return build("drive", "v3", credentials=_credentials)

# ── App ──────────────────────────────────────────────────────────────────────

app = Flask(__name__, static_folder="static", static_url_path="/static")
limiter = Limiter(get_remote_address, app=app, default_limits=[])
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("chore-tracker")

# ── Auth ─────────────────────────────────────────────────────────────────────

def create_token():
    return pyjwt.encode({
        "sub": "larivee", "iat": datetime.utcnow(),
        "exp": datetime.utcnow() + timedelta(hours=12),
        "jti": str(uuid.uuid4()),
    }, JWT_SECRET, algorithm="HS256")

def verify_token(token):
    try:
        return pyjwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    except (pyjwt.ExpiredSignatureError, pyjwt.InvalidTokenError):
        return None

def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return jsonify({"error": "Auth required", "code": 401}), 401
        if not verify_token(auth[7:]):
            return jsonify({"error": "Invalid or expired token", "code": 401}), 401
        return f(*args, **kwargs)
    return decorated

_login_attempts = {}

@app.route("/auth/login", methods=["POST"])
@limiter.limit("5 per 10 minutes")
def login():
    body = request.get_json() or {}
    pin = body.get("pin", "")
    ip = request.remote_addr

    rec = _login_attempts.get(ip, {"count": 0, "locked_until": 0})
    if time.time() < rec.get("locked_until", 0):
        remain = int(rec["locked_until"] - time.time())
        return jsonify({"error": f"Locked. Try in {remain // 60}m.", "code": 429, "locked": True}), 429

    if not pin or pin != PIN:
        rec["count"] = rec.get("count", 0) + 1
        if rec["count"] >= 5:
            rec["locked_until"] = time.time() + 1800
            rec["count"] = 0
        _login_attempts[ip] = rec
        left = max(0, 5 - rec["count"])
        return jsonify({"error": "Invalid PIN", "code": 403, "attempts_left": left}), 403

    _login_attempts.pop(ip, None)
    return jsonify({"token": create_token(), "expires_in": 43200})

# ── HEIC conversion ──────────────────────────────────────────────────────────

def convert_image(file_bytes, filename):
    """Convert HEIC to JPEG if needed, resize large images. Returns (jpeg_bytes, mime)."""
    lower = filename.lower()
    if lower.endswith(".heic") or lower.endswith(".heif"):
        try:
            import pillow_heif
            heif = pillow_heif.read_heif(file_bytes)
            img = Image.frombytes(heif.mode, heif.size, heif.data, "raw")
        except Exception as e:
            logger.warning(f"HEIC conversion failed: {e}")
            img = Image.open(io.BytesIO(file_bytes))
    else:
        img = Image.open(io.BytesIO(file_bytes))

    # Resize if huge
    max_dim = 2048
    if max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.LANCZOS)

    # Convert to RGB JPEG
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue(), "image/jpeg"

# ── Claude vision ────────────────────────────────────────────────────────────

VISION_PROMPT = """You are a home maintenance expert. Analyze this photo and return ONLY valid JSON with keys: chore_description, room_location (one of: Kitchen/Bathroom/Bedroom/Living Room/Basement/Garage/Yard/Exterior/Other), priority (High/Medium/Low), assigned_to (Josh/Melanie/Both/Contractor), diy_or_hire (DIY/Hire Out/Either), est_cost (number), materials_needed (string), ai_suggestion (3-5 step instructions)"""

def analyze_photo(image_b64, mime_type):
    client = anthropic.Anthropic(api_key=ANTHROPIC_KEY)
    resp = client.messages.create(
        model="claude-opus-4-5",
        max_tokens=1024,
        messages=[{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": mime_type, "data": image_b64}},
                {"type": "text", "text": VISION_PROMPT},
            ],
        }],
    )
    raw = "".join(b.text for b in resp.content if hasattr(b, "text")).strip()
    if raw.startswith("```"):
        raw = "\n".join(raw.split("\n")[1:])
    if "```" in raw:
        raw = raw[:raw.rfind("```")]
    start = raw.find("{")
    end = raw.rfind("}") + 1
    if start != -1 and end > start:
        raw = raw[start:end]
    return json.loads(raw)

# ── Google Drive upload ──────────────────────────────────────────────────────

def upload_to_drive(jpeg_bytes, filename):
    if not DRIVE_FOLDER_ID:
        return ""
    try:
        service = get_drive_service()
        media = MediaIoBaseUpload(io.BytesIO(jpeg_bytes), mimetype="image/jpeg")
        meta = {"name": filename, "parents": [DRIVE_FOLDER_ID]}
        f = service.files().create(body=meta, media_body=media, fields="id,webViewLink").execute()
        # Make shareable
        service.permissions().create(fileId=f["id"], body={"role": "reader", "type": "anyone"}).execute()
        return f.get("webViewLink", "")
    except Exception as e:
        logger.error(f"Drive upload failed: {e}")
        return ""

# ── Todoist ──────────────────────────────────────────────────────────────────

def create_todoist_task(description):
    if not TODOIST_TOKEN:
        return
    try:
        from todoist_api_python.api import TodoistAPI
        api = TodoistAPI(TODOIST_TOKEN)
        api.add_task(content=description, due_string="in 3 days", priority=4)
        logger.info(f"Todoist task created: {description[:50]}")
    except Exception as e:
        logger.warning(f"Todoist failed: {e}")

# ── Sheet helpers ────────────────────────────────────────────────────────────

HEADERS = [
    "Done", "Chore Description", "Room/Location", "Source", "Priority",
    "Assigned To", "DIY or Hire", "Est. Cost", "Materials Needed",
    "AI Suggestion", "Date Added", "Target Date", "Date Completed", "Photo URL",
]

def row_to_dict(row_num, values):
    d = {"row": row_num}
    for i, h in enumerate(HEADERS):
        key = h.lower().replace(" ", "_").replace("/", "_").replace(".", "")
        d[key] = values[i] if i < len(values) else ""
    return d

def ensure_headers():
    sheet = get_sheet()
    first = sheet.row_values(1)
    if not first or first[0] != HEADERS[0]:
        sheet.insert_row(HEADERS, 1)

# ── API routes ───────────────────────────────────────────────────────────────

@app.route("/api/chores", methods=["GET"])
@require_auth
def get_chores():
    sheet = get_sheet()
    rows = sheet.get_all_values()
    chores = []
    for i, row in enumerate(rows[1:], start=2):  # skip header
        if any(cell.strip() for cell in row):
            chores.append(row_to_dict(i, row))
    return jsonify({"chores": chores, "count": len(chores)})

@app.route("/api/chores/photo", methods=["POST"])
@require_auth
def photo_chore():
    if "photo" not in request.files:
        return jsonify({"error": "No photo uploaded", "code": 400}), 400

    file = request.files["photo"]
    raw_bytes = file.read()
    fname = file.filename or "photo.jpg"

    # 1. Convert image
    jpeg_bytes, mime = convert_image(raw_bytes, fname)
    b64 = base64.b64encode(jpeg_bytes).decode("utf-8")

    # 2. Claude analysis
    try:
        analysis = analyze_photo(b64, mime)
    except Exception as e:
        return jsonify({"error": f"Claude analysis failed: {e}", "code": 500}), 500

    # 3. Upload to Drive
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    drive_name = f"chore_{ts}.jpg"
    photo_url = upload_to_drive(jpeg_bytes, drive_name)

    # 4. Append to sheet
    today = datetime.now().strftime("%Y-%m-%d")
    target = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")
    row = [
        "",  # Done
        analysis.get("chore_description", ""),
        analysis.get("room_location", ""),
        "Photo/AI",
        analysis.get("priority", "Medium"),
        analysis.get("assigned_to", "Both"),
        analysis.get("diy_or_hire", "DIY"),
        str(analysis.get("est_cost", 0)),
        analysis.get("materials_needed", ""),
        analysis.get("ai_suggestion", ""),
        today,
        target,
        "",  # Date Completed
        photo_url,
    ]
    sheet = get_sheet()
    sheet.append_row(row, value_input_option="USER_ENTERED")

    # 5. Todoist for High priority
    if analysis.get("priority") == "High":
        create_todoist_task(analysis.get("chore_description", "Home chore"))

    chore = row_to_dict(sheet.row_count, row)
    chore["analysis"] = analysis
    return jsonify(chore)

@app.route("/api/chores", methods=["POST"])
@require_auth
def add_chore():
    body = request.get_json() or {}
    today = datetime.now().strftime("%Y-%m-%d")
    target = body.get("target_date", (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d"))
    row = [
        "",
        body.get("chore_description", ""),
        body.get("room_location", "Other"),
        "Manual",
        body.get("priority", "Medium"),
        body.get("assigned_to", "Both"),
        body.get("diy_or_hire", "DIY"),
        str(body.get("est_cost", 0)),
        body.get("materials_needed", ""),
        body.get("ai_suggestion", ""),
        today,
        target,
        "",
        "",
    ]
    sheet = get_sheet()
    sheet.append_row(row, value_input_option="USER_ENTERED")

    if body.get("priority") == "High":
        create_todoist_task(body.get("chore_description", "Home chore"))

    return jsonify(row_to_dict(sheet.row_count, row))

@app.route("/api/chores/<int:row>", methods=["PATCH"])
@require_auth
def update_chore(row):
    body = request.get_json() or {}
    sheet = get_sheet()
    current = sheet.row_values(row)
    if not current:
        return jsonify({"error": "Row not found", "code": 404}), 404

    # Pad to full width
    while len(current) < len(HEADERS):
        current.append("")

    field_map = {h.lower().replace(" ", "_").replace("/", "_").replace(".", ""): i
                 for i, h in enumerate(HEADERS)}

    for key, val in body.items():
        if key in field_map:
            current[field_map[key]] = str(val)

    # If marking done, stamp completion date
    if body.get("done") and body["done"].upper() in ("TRUE", "YES", "X", "✓"):
        current[field_map["date_completed"]] = datetime.now().strftime("%Y-%m-%d")

    sheet.update(f"A{row}:{chr(65 + len(HEADERS) - 1)}{row}", [current])
    return jsonify(row_to_dict(row, current))

@app.route("/api/chores/<int:row>", methods=["DELETE"])
@require_auth
def delete_chore(row):
    sheet = get_sheet()
    try:
        sheet.delete_rows(row)
        return jsonify({"message": f"Row {row} deleted"})
    except Exception as e:
        return jsonify({"error": str(e), "code": 500}), 500

# ── Static serving ───────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory("static", "index.html")

@app.route("/manifest.json")
def manifest():
    return send_from_directory("static", "manifest.json")

@app.route("/sw.js")
def sw():
    return send_from_directory("static", "sw.js")

# ── Init ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    try:
        ensure_headers()
        logger.info("Google Sheet headers verified")
    except Exception as e:
        logger.warning(f"Sheet header check failed (will retry on first request): {e}")

    port = int(os.environ.get("PORT", 5000))
    logger.info(f"Chore Tracker starting on port {port}")
    app.run(host="0.0.0.0", port=port, debug=False)
