"""
Warmy Seed List — FastAPI web service.
Credentials are entered in the UI and persisted in config.json.
"""
import copy
import base64
import hashlib
import io
import json, os, sys
import re
import secrets
import smtplib
import socket
import ssl
import zipfile
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from typing import Optional
from pydantic import BaseModel
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from fastapi.responses import FileResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import requests

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from core import create_excel, fetch_seedlist, fetch_split_info, run as core_run, sanitize_filename

# ─── Paths ────────────────────────────────────────────
DATA_DIR = Path(os.environ.get("WARMY_DATA_DIR", HERE / "data"))
LOG_DIR = DATA_DIR / "logs"
CONFIG_FILE = DATA_DIR / "config.json"
STATIC_DIR = HERE / "static"
TMP_DIR = DATA_DIR / "tmp"

DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)
TMP_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)


# ─── Empty default config ──────────────────────────────
DEFAULT_CONFIG = {
    "groups": [],
    "target_email": "",
    "warmy": {"api_key": "", "holder_uid": ""},
    "smtp": {"host": "", "port": 465, "user": "", "password": ""},
    "feishu": {"app_id": "", "app_secret": "", "webhook_url": ""},
    "schedule": {"enabled": False, "cron_expr": "0 12 * * 1", "timezone": "Asia/Shanghai"},
    "users": [],
}


# ─── Config persistence ───────────────────────────────

def load_config():
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text())
            cfg = copy.deepcopy(DEFAULT_CONFIG)
            for key, value in data.items():
                if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                    cfg[key].update(value)
                else:
                    cfg[key] = value
            return cfg
        except Exception:
            pass
    return copy.deepcopy(DEFAULT_CONFIG)


def save_config(cfg):
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))


def keep_existing(value, current):
    """The UI sends __keep__ to preserve an existing sensitive value."""
    if value == "__keep__":
        return current or ""
    return value


def model_to_dict(model):
    if hasattr(model, "model_dump"):
        return model.model_dump()
    return model.dict()


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000).hex()
    return {"salt": salt, "password_hash": digest}


def verify_password(password, salt, expected_hash):
    actual = hash_password(password, salt)["password_hash"]
    return secrets.compare_digest(actual, expected_hash or "")


def public_user(user):
    return {
        "username": user.get("username", ""),
        "role": user.get("role", "user"),
        "downloads_count": len(user.get("downloads", [])),
    }


def authenticate_basic(auth_header):
    if not auth_header.startswith("Basic "):
        return None
    try:
        decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
        username, password = decoded.split(":", 1)
    except Exception:
        return None

    if ADMIN_PASSWORD and secrets.compare_digest(username, ADMIN_USER) and secrets.compare_digest(password, ADMIN_PASSWORD):
        return {"username": ADMIN_USER, "role": "admin"}

    cfg = load_config()
    for user in cfg.get("users", []):
        if user.get("role") != "user":
            continue
        if secrets.compare_digest(username, user.get("username", "")) and verify_password(password, user.get("salt", ""), user.get("password_hash", "")):
            return {"username": user["username"], "role": "user"}
    return None


def require_admin(request):
    if getattr(request.state, "role", None) != "admin":
        raise HTTPException(403, "Admin access required")


def describe_smtp_error(exc, host="", port=None, user=""):
    detail = str(exc) or exc.__class__.__name__
    reason = "SMTP test failed"
    suggestion = "Check the SMTP server, port, sender email, and app password."

    if isinstance(exc, smtplib.SMTPAuthenticationError):
        reason = "SMTP authentication failed"
        server_msg = exc.smtp_error.decode("utf-8", "ignore") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
        detail = f"{exc.smtp_code} {server_msg}".strip()
        suggestion = "Confirm the sender email and SMTP password/app password match. Many providers require a dedicated SMTP app password."
    elif isinstance(exc, (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, ConnectionRefusedError)):
        reason = "Could not connect to the SMTP server"
        suggestion = "Confirm the SMTP host and port. SSL usually uses 465; STARTTLS usually uses 587."
    elif isinstance(exc, socket.gaierror):
        reason = "SMTP server hostname could not be resolved"
        suggestion = "Check the SMTP server hostname, for example smtp.exmail.qq.com."
    elif isinstance(exc, (TimeoutError, socket.timeout)):
        reason = "SMTP connection timed out"
        suggestion = "Confirm the port is not blocked, or try the port recommended by the email provider."
    elif isinstance(exc, ssl.SSLError):
        reason = "SMTP SSL handshake failed"
        suggestion = "This test uses SSL. Confirm the port supports SSL, usually 465. If the provider requires STARTTLS, use that port instead."
    elif isinstance(exc, smtplib.SMTPRecipientsRefused):
        reason = "Recipient was rejected by the SMTP server"
        suggestion = "Confirm the recipient email is valid and the sender account is allowed to send externally."
        detail = json.dumps(exc.recipients, ensure_ascii=False)
    elif isinstance(exc, smtplib.SMTPSenderRefused):
        reason = "Sender was rejected by the SMTP server"
        suggestion = "Confirm the From address matches the SMTP login account. Some providers require them to be identical."
    elif isinstance(exc, smtplib.SMTPDataError):
        reason = "Message content was rejected by the SMTP server"
        suggestion = "Check provider limits for attachments, sending frequency, or message content."

    return {
        "reason": reason,
        "suggestion": suggestion,
        "detail": detail,
        "server": f"{host}:{port}" if host and port else host,
        "user": user,
    }


# ─── Pydantic Models ──────────────────────────────────

class GroupItem(BaseModel):
    split_id: str
    name: str
    enabled: bool = True

class WarmyConfig(BaseModel):
    api_key: str
    holder_uid: str

class SmtpConfig(BaseModel):
    host: str
    port: int = 465
    user: str
    password: str

class SmtpTestConfig(SmtpConfig):
    target_email: str = ""

class FeishuConfig(BaseModel):
    app_id: str = ""
    app_secret: str = ""
    webhook_url: str = ""

class ScheduleConfig(BaseModel):
    enabled: bool = False
    cron_expr: str = "0 12 * * 1"
    timezone: str = "Asia/Shanghai"

class FetchRequest(BaseModel):
    sender: Optional[str] = None
    split_id: Optional[str] = None
    group_id: Optional[str] = None
    target_email: Optional[str] = None

class EmailSelfRequest(BaseModel):
    email: str
    password: str
    sender: Optional[str] = None
    split_id: Optional[str] = None
    group_id: Optional[str] = None

class UserCreateRequest(BaseModel):
    username: str
    password: str


# ─── App ──────────────────────────────────────────────

app = FastAPI(title="Warmy Seed List")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")


@app.middleware("http")
async def require_basic_auth(request: Request, call_next):
    if not ADMIN_PASSWORD or request.url.path == "/api/health":
        request.state.username = ADMIN_USER
        request.state.role = "admin"
        return await call_next(request)

    user = authenticate_basic(request.headers.get("Authorization", ""))
    if user:
        request.state.username = user["username"]
        request.state.role = user["role"]
        return await call_next(request)

    return Response(
        "Authentication required",
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="Warmy Seed List"'},
    )


# ─── Pages ────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index():
    idx = STATIC_DIR / "index.html"
    if idx.exists():
        return idx.read_text()
    return "<h1>UI not found</h1>"


@app.get("/api/me")
async def me(request: Request):
    return {"username": request.state.username, "role": request.state.role}


@app.get("/logout", response_class=HTMLResponse)
async def logout():
    return HTMLResponse(
        """
        <!doctype html>
        <html><head><title>Signed out</title></head>
        <body style="font-family: system-ui, sans-serif; padding: 32px;">
          <h1>Signed out</h1>
          <p>You can close this tab, or refresh to sign in again.</p>
        </body></html>
        """,
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="Warmy Seed List"'},
    )


# ─── Config API ───────────────────────────────────────

@app.get("/api/config")
async def get_config(request: Request):
    require_admin(request)
    """Return sanitized config without exposing secret values."""
    cfg = load_config()
    # Sanitize secrets.
    cfg.setdefault("smtp", {})
    cfg["smtp"] = {
        "host": cfg["smtp"].get("host", ""),
        "port": cfg["smtp"].get("port", 465),
        "user": cfg["smtp"].get("user", ""),
        "has_password": bool(cfg["smtp"].get("password")),
    }
    cfg.setdefault("warmy", {})
    cfg["warmy"] = {
        "has_api_key": bool(cfg["warmy"].get("api_key")),
        "has_holder_uid": bool(cfg["warmy"].get("holder_uid")),
    }
    cfg.setdefault("feishu", {})
    cfg["feishu"] = {
        "app_id": cfg["feishu"].get("app_id", ""),
        "webhook_url": cfg["feishu"].get("webhook_url", ""),
        "has_app_id": bool(cfg["feishu"].get("app_id")),
        "has_app_secret": bool(cfg["feishu"].get("app_secret")),
    }
    return cfg


@app.get("/api/config/status")
async def config_status():
    """Return setup status for the dashboard."""
    cfg = load_config()
    smtp_ready = bool(cfg.get("smtp", {}).get("host") and cfg["smtp"].get("user") and cfg["smtp"].get("password"))
    feishu_ready = bool(cfg.get("feishu", {}).get("app_id") and cfg["feishu"].get("app_secret"))
    email_set = bool(cfg.get("target_email"))
    s = {
        "warmy_ready": bool(cfg.get("warmy", {}).get("api_key") and cfg["warmy"].get("holder_uid")),
        "smtp_ready": smtp_ready,
        "feishu_ready": feishu_ready,
        "email_set": email_set,
        "groups_count": len(cfg.get("groups", [])),
    }
    s["email_delivery_ready"] = smtp_ready and email_set
    s["delivery_ready"] = s["email_delivery_ready"] or feishu_ready
    s["saved_groups_ready"] = s["groups_count"] > 0
    s["ready"] = s["warmy_ready"] and s["saved_groups_ready"]
    return s


# ─── Warmy ────────────────────────────────────────────

@app.post("/api/config/warmy")
async def set_warmy(data: WarmyConfig, request: Request):
    require_admin(request)
    cfg = load_config()
    cfg["warmy"]["api_key"] = keep_existing(data.api_key, cfg["warmy"].get("api_key"))
    cfg["warmy"]["holder_uid"] = keep_existing(data.holder_uid, cfg["warmy"].get("holder_uid"))
    save_config(cfg)
    return {"ok": True}


# ─── SMTP ─────────────────────────────────────────────

@app.post("/api/config/smtp")
async def set_smtp(data: SmtpConfig, request: Request):
    require_admin(request)
    cfg = load_config()
    cfg["smtp"]["host"] = data.host
    cfg["smtp"]["port"] = data.port
    cfg["smtp"]["user"] = data.user
    cfg["smtp"]["password"] = keep_existing(data.password, cfg["smtp"].get("password"))
    save_config(cfg)
    return {"ok": True}


# ─── Feishu ───────────────────────────────────────────

@app.post("/api/config/feishu")
async def set_feishu(data: FeishuConfig, request: Request):
    require_admin(request)
    cfg = load_config()
    cfg["feishu"]["app_id"] = keep_existing(data.app_id, cfg["feishu"].get("app_id"))
    cfg["feishu"]["app_secret"] = keep_existing(data.app_secret, cfg["feishu"].get("app_secret"))
    cfg["feishu"]["webhook_url"] = data.webhook_url
    save_config(cfg)
    return {"ok": True}


# ─── Target Email ─────────────────────────────────────

@app.post("/api/config/target-email")
async def set_target_email(data: dict, request: Request):
    require_admin(request)
    cfg = load_config()
    cfg["target_email"] = data.get("email", "")
    save_config(cfg)
    return {"ok": True, "email": cfg["target_email"]}


# ─── Groups ───────────────────────────────────────────

@app.post("/api/config/groups")
async def add_group(group: GroupItem, request: Request):
    require_admin(request)
    cfg = load_config()
    cfg["groups"] = [g for g in cfg["groups"] if g["split_id"] != group.split_id]
    cfg["groups"].append(model_to_dict(group))
    save_config(cfg)
    return {"ok": True, "groups": cfg["groups"]}


@app.delete("/api/config/groups/{split_id}")
async def remove_group(split_id: str, request: Request):
    require_admin(request)
    cfg = load_config()
    cfg["groups"] = [g for g in cfg["groups"] if g["split_id"] != split_id]
    save_config(cfg)
    return {"ok": True, "groups": cfg["groups"]}


# ─── Schedule ─────────────────────────────────────────

@app.post("/api/config/schedule")
async def set_schedule(data: ScheduleConfig, request: Request):
    require_admin(request)
    cfg = load_config()
    cfg["schedule"]["enabled"] = data.enabled
    cfg["schedule"]["cron_expr"] = data.cron_expr
    cfg["schedule"]["timezone"] = data.timezone
    save_config(cfg)
    return {"ok": True, "schedule": cfg["schedule"]}


# ─── Users ────────────────────────────────────────────

@app.get("/api/users")
async def list_users(request: Request):
    require_admin(request)
    cfg = load_config()
    return {"users": [public_user(user) for user in cfg.get("users", [])]}


@app.post("/api/users")
async def create_user(data: UserCreateRequest, request: Request):
    require_admin(request)
    username = data.username.strip()
    password = data.password
    if not username or len(username) < 3:
        raise HTTPException(400, "Username must be at least 3 characters")
    if username == ADMIN_USER:
        raise HTTPException(400, "Cannot create a user with the admin username")
    if len(password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters")

    cfg = load_config()
    users = cfg.setdefault("users", [])
    if any(user.get("username") == username for user in users):
        raise HTTPException(400, "Username already exists")

    record = {"username": username, "role": "user", **hash_password(password)}
    users.append(record)
    save_config(cfg)
    return {"ok": True, "user": public_user(record)}


@app.delete("/api/users/{username}")
async def delete_user(username: str, request: Request):
    require_admin(request)
    cfg = load_config()
    before = len(cfg.get("users", []))
    cfg["users"] = [user for user in cfg.get("users", []) if user.get("username") != username]
    if len(cfg["users"]) == before:
        raise HTTPException(404, "User not found")
    save_config(cfg)
    return {"ok": True}


@app.get("/api/downloads/mine")
async def my_downloads(request: Request):
    if request.state.role == "admin":
        return {"downloads": []}
    cfg = load_config()
    for user in cfg.get("users", []):
        if user.get("username") == request.state.username:
            downloads = user.get("downloads", [])
            return {"downloads": list(reversed(downloads[-50:]))}
    return {"downloads": []}


# ─── Fetch / Run ──────────────────────────────────────

def normalize_token(value):
    return str(value or "").strip()


def normalize_sender(value):
    return normalize_token(value).lower()


def group_sender_values(group):
    values = [
        group.get("name", ""),
        group.get("sender", ""),
        group.get("sender_email", ""),
        group.get("email", ""),
    ]
    return [normalize_sender(value) for value in values if normalize_token(value)]


def find_approved_group(cfg, sender, split_id):
    wanted_sender = normalize_sender(sender)
    wanted_split = normalize_token(split_id)
    if not wanted_sender or not wanted_split:
        raise HTTPException(400, "Sender and Split ID are both required")

    for group in cfg.get("groups", []):
        if not group.get("enabled", True):
            continue
        if normalize_token(group.get("split_id")) != wanted_split:
            continue
        if wanted_sender in group_sender_values(group):
            return {
                "split_id": wanted_split,
                "name": group.get("name") or sender,
                "sender": sender,
            }

    raise HTTPException(403, "Sender and Split ID do not match an enabled Split Group approved by admin")


def resolve_groups(cfg, group_id=None, sender=None, split_id=None, require_approved=False):
    if sender or split_id:
        return [find_approved_group(cfg, sender, split_id)]
    if require_approved:
        raise HTTPException(400, "Sender and Split ID are both required")
    if group_id:
        token = group_id.strip()
        for group in cfg.get("groups", []):
            if token == str(group.get("split_id", "")) or token.lower() == str(group.get("name", "")).lower():
                return [{"split_id": str(group["split_id"]), "name": group.get("name") or f"group_{group['split_id']}"}]
        if token.isdigit():
            return [{"split_id": token, "name": f"group_{token}"}]
        return [resolve_sender_from_warmy(cfg, token)]
    return [g for g in cfg["groups"] if g.get("enabled", True)]


def extract_items(payload):
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("items", "data", "splits", "users_splits", "results"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
    return []


def split_id_from_item(item):
    if not isinstance(item, dict):
        return ""
    for key in ("id", "split_id", "user_split_id", "users_split_id"):
        value = item.get(key)
        if value is not None:
            return str(value)
    for key, value in item.items():
        key_text = str(key).lower()
        if value is not None and "split" in key_text and "id" in key_text:
            if isinstance(value, (str, int, float)):
                return str(value)
    for value in item.values():
        if isinstance(value, dict):
            nested = split_id_from_item(value)
            if nested:
                return nested
        elif isinstance(value, list):
            for nested_item in value:
                if isinstance(nested_item, dict):
                    nested = split_id_from_item(nested_item)
                    if nested:
                        return nested
    for key, value in item.items():
        key_text = str(key).lower()
        if value is not None and key_text.endswith("_id") and isinstance(value, (str, int, float)):
            return str(value)
    return ""


def scalar_values(value):
    if isinstance(value, dict):
        values = []
        for nested in value.values():
            values.extend(scalar_values(nested))
        return values
    if isinstance(value, list):
        values = []
        for nested in value:
            values.extend(scalar_values(nested))
        return values
    if isinstance(value, (str, int, float)) and value is not None:
        text = str(value).strip()
        return [text] if text else []
    return []


def split_search_values(item):
    if not isinstance(item, dict):
        return []
    values = []
    for key in (
        "name", "group_name", "sender", "sender_email", "email", "from_email",
        "mailbox", "mailbox_email", "account", "account_email", "login",
        "username", "provider_email"
    ):
        value = item.get(key)
        if value:
            values.append(str(value))
    for nested_key in ("sender", "mailbox", "account", "user"):
        nested = item.get(nested_key)
        if isinstance(nested, dict):
            values.extend(split_search_values(nested))
    values.extend(scalar_values(item))
    return list(dict.fromkeys(values))


def split_label_from_values(values, sender):
    exact = [value for value in values if value.strip().lower() == sender.strip().lower()]
    if exact:
        return exact[0]
    email = next((value for value in values if re.search(r"[^@\s]+@[^@\s]+\.[^@\s]+", value)), None)
    return email or next((value for value in values if value), sender)


def fetch_warmy_splits(cfg):
    resp = requests.get(
        "https://api.warmy.io/api/v2/users_splits",
        headers={
            "Authorization": f"Bearer {cfg['warmy']['api_key']}",
            "Holder-Uid": cfg["warmy"]["holder_uid"],
            "Accept": "application/json",
        },
        timeout=20,
    )
    resp.raise_for_status()
    return extract_items(resp.json())


def resolve_sender_from_warmy(cfg, sender):
    if not cfg.get("warmy", {}).get("api_key") or not cfg.get("warmy", {}).get("holder_uid"):
        raise HTTPException(400, "Warmy API Key and Holder UID are required before resolving a sender")

    needle = sender.strip().lower()
    exact_matches = []
    partial_matches = []
    for item in fetch_warmy_splits(cfg):
        if not isinstance(item, dict):
            continue
        values = split_search_values(item)
        haystack = [value.lower() for value in values]
        sid = split_id_from_item(item)
        if not sid:
            continue
        match = {"split_id": sid, "name": split_label_from_values(values, sender)}
        if any(needle == value for value in haystack):
            exact_matches.append(match)
        elif any(needle in value for value in haystack):
            partial_matches.append(match)

    matches = exact_matches or partial_matches
    unique = {match["split_id"]: match for match in matches}
    matches = list(unique.values())
    if not matches:
        raise HTTPException(400, f"No Warmy sender matched '{sender}'. Try the exact sender email or Split ID.")
    if len(matches) > 1:
        names = ", ".join(f"{m['name']} ({m['split_id']})" for m in matches[:5])
        raise HTTPException(400, f"Multiple Warmy senders matched '{sender}': {names}. Use the exact Split ID.")
    return matches[0]


def ensure_download_ready(cfg, groups):
    missing = []
    if not cfg.get("warmy", {}).get("api_key"):
        missing.append("Warmy API Key")
    if not cfg.get("warmy", {}).get("holder_uid"):
        missing.append("Warmy Holder UID")
    if not groups:
        missing.append("Sender or Split ID")
    if missing:
        raise HTTPException(400, f"Missing setup: {', '.join(missing)}")


def create_seedlist_files(groups, cfg, output_dir):
    results = []
    for group in groups:
        sid = group["split_id"]
        name = group.get("name") or f"group_{sid}"
        fetch_split_info(sid, cfg["warmy"]["api_key"], cfg["warmy"]["holder_uid"])
        emails, _ = fetch_seedlist(sid, cfg["warmy"]["api_key"], cfg["warmy"]["holder_uid"])
        count, filepath, filename = create_excel(emails, name, str(output_dir))
        results.append({"split_id": sid, "name": name, "count": count, "filepath": filepath, "filename": filename})
    return results


def package_seedlist_files(results, output_dir, ts):
    if len(results) == 1:
        item = results[0]
        return {
            "filepath": item["filepath"],
            "filename": item["filename"],
            "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        }

    zip_name = f"warmy_seedlists_{ts}.zip"
    zip_path = output_dir / zip_name
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        used_names = set()
        for item in results:
            filename = item["filename"]
            if filename in used_names:
                base = sanitize_filename(item["name"]) or "seedlist"
                filename = f"{base}_{item['split_id']}_{ts}.xlsx"
            used_names.add(filename)
            zf.write(item["filepath"], arcname=filename)

    return {"filepath": str(zip_path), "filename": zip_name, "media_type": "application/zip"}


def record_download(username, groups, results, delivery):
    if not username or username == ADMIN_USER:
        return

    cfg = load_config()
    for user in cfg.get("users", []):
        if user.get("username") != username:
            continue
        user.setdefault("downloads", [])
        result_by_split = {str(item["split_id"]): item for item in results}
        for group in groups:
            sid = str(group["split_id"])
            result = result_by_split.get(sid, {})
            user["downloads"].append({
                "sender": group.get("sender") or group.get("name") or "",
                "name": group.get("name") or "",
                "split_id": sid,
                "count": result.get("count", 0),
                "delivery": delivery,
                "downloaded_at": datetime.now().isoformat(timespec="seconds"),
            })
        user["downloads"] = user["downloads"][-100:]
        save_config(cfg)
        return


def consume_download_credentials():
    cfg = load_config()
    cfg.setdefault("warmy", {})
    cfg["warmy"]["holder_uid"] = ""
    save_config(cfg)


@app.post("/api/download")
async def download_seedlists(req: FetchRequest, request: Request):
    cfg = load_config()
    groups = resolve_groups(
        cfg,
        req.group_id,
        req.sender,
        req.split_id,
        require_approved=request.state.role != "admin",
    )
    ensure_download_ready(cfg, groups)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = TMP_DIR / f"download_{ts}"
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        results = create_seedlist_files(groups, cfg, out_dir)
    except Exception as e:
        raise HTTPException(400, f"Failed to generate download file: {e}")

    if not results:
        raise HTTPException(400, "No files were generated")

    artifact = package_seedlist_files(results, out_dir, ts)
    record_download(request.state.username, groups, results, "download")
    consume_download_credentials()

    return FileResponse(artifact["filepath"], media_type=artifact["media_type"], filename=artifact["filename"])


@app.post("/api/email-self")
async def email_seedlists_to_self(req: EmailSelfRequest, request: Request):
    email = req.email.strip()
    if not email or "@" not in email:
        raise HTTPException(400, "Enter a valid email address")
    if not req.password:
        raise HTTPException(400, "Enter the email SMTP password or app password")

    cfg = load_config()
    groups = resolve_groups(
        cfg,
        req.group_id,
        req.sender,
        req.split_id,
        require_approved=request.state.role != "admin",
    )
    ensure_download_ready(cfg, groups)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = TMP_DIR / f"email_{ts}"
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        results = create_seedlist_files(groups, cfg, out_dir)
        if not results:
            raise HTTPException(400, "No files were generated")
        artifact = package_seedlist_files(results, out_dir, ts)
        from core import send_email_smtp
        send_email_smtp(
            artifact["filepath"],
            artifact["filename"],
            email,
            "smtp.exmail.qq.com",
            465,
            email,
            req.password,
            from_name="Warmy Seed List",
            from_addr=email,
        )
    except HTTPException:
        raise
    except Exception as e:
        info = describe_smtp_error(e, "smtp.exmail.qq.com", 465, email)
        raise HTTPException(400, f"{info['reason']}. Details: {info['detail']}. Suggestion: {info['suggestion']}")

    record_download(request.state.username, groups, results, "email")
    consume_download_credentials()
    return {"ok": True, "message": f"Seed list sent to {email}"}


@app.post("/api/fetch")
async def trigger_fetch(req: FetchRequest, background: BackgroundTasks, request: Request):
    require_admin(request)
    cfg = load_config()
    target_email = req.target_email or cfg.get("target_email", "")
    email_delivery_ready = bool(
        target_email
        and cfg.get("smtp", {}).get("host")
        and cfg["smtp"].get("user")
        and cfg["smtp"].get("password")
    )
    feishu_delivery_ready = bool(
        cfg.get("feishu", {}).get("app_id")
        and cfg["feishu"].get("app_secret")
    )

    groups = resolve_groups(cfg, req.group_id)
    ensure_download_ready(cfg, groups)

    # Background run with saved user configuration.
    def _run():
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_lines = [f"=== Warmy Fetch [{ts}] ==="]
        log_lines.append("GROUPS: " + json.dumps(groups))
        log_lines.append(f"EMAIL: {target_email}")
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                result = core_run(
                    groups,
                    target_email=target_email,
                    output_dir=str(TMP_DIR),
                    warmy_api_key=cfg["warmy"]["api_key"],
                    warmy_holder_uid=cfg["warmy"]["holder_uid"],
                    feishu_app_id=cfg["feishu"].get("app_id"),
                    feishu_app_secret=cfg["feishu"].get("app_secret"),
                    feishu_webhook_url=cfg["feishu"].get("webhook_url"),
                    smtp_host=cfg.get("smtp", {}).get("host"),
                    smtp_port=cfg.get("smtp", {}).get("port"),
                    smtp_user=cfg.get("smtp", {}).get("user"),
                    smtp_pass=cfg.get("smtp", {}).get("password"),
                )
            core_output = buf.getvalue().strip()
            if core_output:
                log_lines.append(core_output)
            log_lines.append(json.dumps({"success": result["success"],
                                          "sent_to": result.get("email_sent_to"),
                                          "error": result.get("error"),
                                          "count": len(result.get("results", []))},
                                         ensure_ascii=False))
        except Exception as e:
            log_lines.append(f"ERROR: {e}")
        (LOG_DIR / f"run_{ts}.log").write_text("\n".join(log_lines))

    background.add_task(_run)
    channels = []
    if email_delivery_ready:
        channels.append(f"Email -> {target_email}")
    if feishu_delivery_ready:
        channels.append("Feishu Drive")
    if not channels:
        channels.append("Files only")
    return {
        "ok": True,
        "message": f"Task started ({len(groups)} groups, {' + '.join(channels)})",
    }


# ─── Logs ─────────────────────────────────────────────

@app.get("/api/logs/latest")
async def get_latest_log(request: Request):
    require_admin(request)
    logs = sorted(LOG_DIR.glob("run_*.log"), reverse=True)
    if not logs:
        return {"content": "No run logs yet"}
    return {"content": logs[0].read_text()}


@app.get("/api/logs")
async def get_logs(request: Request):
    require_admin(request)
    logs = sorted(LOG_DIR.glob("run_*.log"), reverse=True)[:30]
    return [{"name": lp.name, "ts": lp.stem.replace("run_", ""),
             "size": lp.stat().st_size} for lp in logs]


# ─── Test Endpoints ────────────────────────────────────

@app.post("/api/test/warmy")
async def test_warmy(data: WarmyConfig, request: Request):
    require_admin(request)
    """Test Warmy API connectivity."""
    import requests
    cfg = load_config()
    api_key = keep_existing(data.api_key, cfg.get("warmy", {}).get("api_key"))
    holder_uid = keep_existing(data.holder_uid, cfg.get("warmy", {}).get("holder_uid"))
    try:
        resp = requests.get(
            "https://api.warmy.io/api/v2/users_splits",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Holder-Uid": holder_uid,
                "Accept": "application/json"
            },
            timeout=10
        )
        if resp.status_code == 200:
            return {"ok": True, "message": f"✅ Warmy API connected (HTTP {resp.status_code})"}
        elif resp.status_code == 401:
            return {"ok": False, "error": "❌ Authentication failed (401). Check API Key and Holder UID."}
        else:
            return {"ok": False, "error": f"❌ HTTP {resp.status_code}: {resp.text[:200]}"}
    except Exception as e:
        return {"ok": False, "error": f"Connection failed: {str(e)}"}


@app.post("/api/test/smtp")
async def test_smtp(data: SmtpTestConfig, request: Request):
    require_admin(request)
    """Send a test email to the target address."""
    from core import send_email_smtp
    import tempfile
    cfg = load_config()
    to = data.target_email or cfg.get("target_email", "")
    password = keep_existing(data.password, cfg.get("smtp", {}).get("password"))
    if not to:
        return {
            "ok": False,
            "reason": "Missing test recipient email",
            "detail": "SMTP testing needs a recipient email address.",
            "suggestion": "Enter a recipient email address before running the SMTP test.",
            "error": "Missing test recipient email",
        }
    # Create a minimal test attachment.
    f = tempfile.NamedTemporaryFile(suffix=".txt", delete=False, mode="w")
    f.write("This is a Warmy Seed List SMTP connectivity test.\nIf you received this email, the SMTP settings work.\n")
    f.close()
    try:
        sent = send_email_smtp(f.name, "smtp_test.txt", to,
                               data.host, data.port, data.user, password)
        if sent:
            return {"ok": True, "message": f"✅ Test email sent to {to}"}
        return {
            "ok": False,
            "error": "SMTP test failed: send status was not confirmed",
            "reason": "The send function did not confirm that the email was sent",
            "suggestion": "Check SMTP settings and confirm the recipient email is set.",
        }
    except Exception as e:
        info = describe_smtp_error(e, data.host, data.port, data.user)
        return {
            "ok": False,
            "error": f"{info['reason']}\nDetails: {info['detail']}\nSuggestion: {info['suggestion']}",
            **info,
        }
    finally:
        os.unlink(f.name)


@app.post("/api/test/feishu")
async def test_feishu(data: FeishuConfig, request: Request):
    require_admin(request)
    """Test Feishu credentials by requesting a tenant access token."""
    from core import get_tenant_token
    cfg = load_config()
    app_id = keep_existing(data.app_id, cfg.get("feishu", {}).get("app_id"))
    app_secret = keep_existing(data.app_secret, cfg.get("feishu", {}).get("app_secret"))
    try:
        token = get_tenant_token(app_id, app_secret)
        msg = f"✅ Feishu connected (token prefix: {token[:8]}...)"
        if data.webhook_url:
            # Also test the webhook if present.
            try:
                import requests
                r = requests.post(data.webhook_url,
                    json={"msg_type": "text",
                          "content": {"text": "🔧 Warmy Seed List connectivity test - if you see this, the webhook is configured correctly."}},
                    timeout=10)
                if r.status_code == 200:
                    msg += " · Webhook message sent"
                else:
                    msg += f" · Webhook returned {r.status_code}"
            except Exception as we:
                msg += f" · Webhook test failed: {we}"
        return {"ok": True, "message": msg}
    except Exception as e:
        return {"ok": False, "error": f"Feishu connection failed: {str(e)}"}


# ─── Health ───────────────────────────────────────────

@app.get("/api/health")
async def health():
    return {"status": "ok"}
