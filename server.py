#!/usr/bin/env python3
"""MIRU-SERVER: small self-hosted sync service. Python stdlib + SQLite."""
from __future__ import annotations

import base64
import hashlib
from contextlib import contextmanager
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import segno

VERSION = "0.4.0"
HOST = os.environ.get("MIRU_HOST", "0.0.0.0")
PORT = int(os.environ.get("MIRU_PORT", "8787"))
DATA = Path(os.environ.get("MIRU_DATA_DIR", "/data"))
DB_PATH = DATA / "miru-server.sqlite3"
STATIC = Path(__file__).parent / "static"
PAIR_TTL = 600
MAX_BODY = 2 * 1024 * 1024
MAX_CHANGES = 500
MAX_SYNC_RESPONSE = 4 * 1024 * 1024
SETUP_TOKEN = os.environ.get("MIRU_SETUP_TOKEN", "")
PUBLIC_URL = os.environ.get("MIRU_PUBLIC_URL", "").rstrip("/")
RATE_LIMITS: dict[str, deque] = defaultdict(deque)
RATE_LIMIT_LOCK = threading.Lock()
RATE_LIMIT_WINDOW = 900
MAX_REQUEST_WORKERS = 32
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("miru-server")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def valid_public_url(value: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
            return False
        if parsed.query or parsed.fragment:
            return False
        return True
    except ValueError:
        return False


def rate_limited(key: str, limit: int, window: int = RATE_LIMIT_WINDOW) -> bool:
    now = time.monotonic()
    with RATE_LIMIT_LOCK:
        bucket = RATE_LIMITS[key]
        while bucket and bucket[0] <= now - window:
            bucket.popleft()
        if len(bucket) >= limit:
            return True
        bucket.append(now)
        if len(RATE_LIMITS) > 4096:
            for stale in list(RATE_LIMITS)[:2048]:
                entries = RATE_LIMITS[stale]
                while entries and entries[0] <= now - window:
                    entries.popleft()
                if not entries:
                    RATE_LIMITS.pop(stale, None)
        return False


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA foreign_keys=ON")
    return db


@contextmanager
def database():
    db = connect()
    try:
        with db:
            yield db
    finally:
        db.close()


def initialise() -> bool:
    DATA.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA, 0o700)
    with database() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS admin_users (
          id INTEGER PRIMARY KEY CHECK (id = 1), username TEXT NOT NULL UNIQUE,
          password_salt TEXT NOT NULL, password_hash TEXT NOT NULL, created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS admin_sessions (
          token_hash TEXT PRIMARY KEY, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS devices (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
          created_at INTEGER NOT NULL, last_seen INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS pairings (
          code_hash TEXT PRIMARY KEY, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
          used INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS state (
          namespace TEXT NOT NULL, item_key TEXT NOT NULL, value_json TEXT,
          deleted INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL,
          updated_at INTEGER NOT NULL, device_id TEXT NOT NULL,
          PRIMARY KEY(namespace, item_key)
        );
        CREATE TABLE IF NOT EXISTS changes (
          revision INTEGER PRIMARY KEY AUTOINCREMENT, namespace TEXT NOT NULL,
          item_key TEXT NOT NULL, value_json TEXT, deleted INTEGER NOT NULL,
          updated_at INTEGER NOT NULL, device_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS device_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL,
          created_at INTEGER NOT NULL, message TEXT NOT NULL,
          details_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS device_events_device ON device_events(device_id, id DESC);
        CREATE INDEX IF NOT EXISTS changes_revision ON changes(revision);
        """)
        event_columns = {row["name"] for row in db.execute("PRAGMA table_info(device_events)")}
        if "details_json" not in event_columns:
            db.execute("ALTER TABLE device_events ADD COLUMN details_json TEXT NOT NULL DEFAULT '[]'")
        # Retire the old generated admin token. Existing sync data and paired
        # device credentials remain untouched; the dashboard account is set up
        # once after this upgrade.
        db.execute("DELETE FROM meta WHERE key='admin_token'")
        return db.execute("SELECT 1 FROM admin_users WHERE id=1").fetchone() is None


FIRST_RUN = initialise()
ADMIN_SESSION_TTL = 30 * 24 * 60 * 60


def password_digest(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32).hex()


def valid_username(value: object) -> str:
    username = str(value or "").strip()
    if not 3 <= len(username) <= 32 or not username.isascii():
        raise ValueError("Username must be 3–32 ASCII characters.")
    if any(not (char.isalnum() or char in "._-") for char in username):
        raise ValueError("Username can contain letters, numbers, dots, underscores and hyphens.")
    return username


def valid_password(value: object) -> str:
    password = str(value or "")
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters.")
    if len(password) > 1024:
        raise ValueError("Password is too long.")
    return password


def issue_admin_session(db: sqlite3.Connection) -> str:
    now = int(time.time())
    db.execute("DELETE FROM admin_sessions WHERE expires_at<=?", (now,))
    token = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO admin_sessions(token_hash,created_at,expires_at) VALUES(?,?,?)",
        (digest(token), now, now + ADMIN_SESSION_TTL),
    )
    return token


def clean_name(value: object) -> str:
    name = str(value or "").strip()
    return name[:64] or "MIRU device"


def sync_category(key: str) -> str:
    if key == "miru-settings":
        return "settings"
    if key.startswith("miru-source-toggle/"):
        return "sources"
    if key.startswith("miru-favourites/"):
        return "favourites"
    if key.startswith("miru-favourite-posts/"):
        return "favourite metadata"
    if key.startswith("miru-saved-posts/"):
        return "saved posts"
    if key.startswith("miru-followed-artists/"):
        return "following"
    if key == "miru-recent-searches":
        return "search history"
    if key == "miru-search-tabs":
        return "open tabs"
    return "other data"


def sync_detail(change: dict) -> dict | None:
    detail = change.get("detail")
    if isinstance(detail, dict):
        return detail
    key = str(change.get("key", ""))
    if not (key.startswith("miru-favourite-posts/") or key.startswith("miru-saved-posts/")):
        return None
    value = change.get("value")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    if not isinstance(value, dict):
        return None
    source = str(value.get("source") or "").strip()
    post_id = str(value.get("id") or "").strip()
    name = str(value.get("title") or value.get("description") or value.get("artist") or "").strip()
    url = str(value.get("postUrl") or value.get("imageUrl") or "").strip()
    image_url = str(value.get("imageUrl") or "").strip()
    if not name:
        name = source or "Untitled image"
    return {"name": name[:240], "url": url[:2048], "imageUrl": image_url[:2048],
            "source": source[:120], "id": post_id[:80]}


def record_sync_events(db: sqlite3.Connection, device_id: str, changes: list[dict], direction: str) -> None:
    counts: dict[str, int] = {}
    details: dict[str, list[dict]] = {}
    for change in changes:
        if change.get("namespace") != "localstorage":
            continue
        if direction == "download" and change.get("device_id") == device_id:
            continue
        category = sync_category(str(change.get("key", "")))
        counts[category] = counts.get(category, 0) + 1
        detail = sync_detail(change)
        if detail:
            details.setdefault(category, []).append(detail)
    now = int(time.time())
    for category, count in sorted(counts.items()):
        labels = {
            "favourites": "favourite" if count == 1 else "favourites",
            "favourite metadata": "favourite metadata record" if count == 1 else "favourite metadata records",
            "saved posts": "saved post" if count == 1 else "saved posts",
            "following": "followed artist" if count == 1 else "followed artists",
            "settings": "settings",
            "sources": "source setting" if count == 1 else "source settings",
            "search history": "search history update" if count == 1 else "search history updates",
            "open tabs": "open tab workspace" if count == 1 else "open tab workspaces",
            "other data": "other record" if count == 1 else "other records",
        }
        verb = "Synced" if direction == "upload" else "Received"
        suffix = "DEVICE → SERVER" if direction == "upload" else "SERVER → DEVICE"
        message = f"{verb} {count} {labels[category]} {suffix}"
        db.execute(
            "INSERT INTO device_events(device_id,created_at,message,details_json) VALUES(?,?,?,?)",
            (device_id, now, message, json.dumps(details.get(category, []), separators=(",", ":"), ensure_ascii=False)),
        )
        log.info("Sync %s: device=%s, %s", direction, device_id, message)
        db.execute(
            "DELETE FROM device_events WHERE device_id=? AND id NOT IN "
            "(SELECT id FROM device_events WHERE device_id=? ORDER BY id DESC LIMIT 200)",
            (device_id, device_id),
        )


class Handler(BaseHTTPRequestHandler):
    server_version = "MIRU-SERVER/" + VERSION

    def log_message(self, fmt: str, *args) -> None:
        # Do not log request paths: /pair?code=... contains a one-time secret.
        status = args[1] if len(args) > 1 else "-"
        log.info("%s %s", self.address_string(), status)

    def rate_limit(self, action: str, limit: int) -> bool:
        return rate_limited(f"{action}:{self.client_address[0]}", limit)

    def send_json(self, status: int, payload: object) -> None:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("Invalid Content-Length")
        if length < 0 or length > MAX_BODY:
            raise ValueError("Request body too large")
        raw = self.rfile.read(length) if length else b"{}"
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object")
        return value

    def admin(self) -> bool:
        supplied = self.headers.get("Authorization", "")
        if not supplied.startswith("Bearer "):
            return False
        token_hash = digest(supplied[7:])
        with database() as db:
            return db.execute(
                "SELECT 1 FROM admin_sessions WHERE token_hash=? AND expires_at>?",
                (token_hash, int(time.time())),
            ).fetchone() is not None

    def device(self):
        supplied = self.headers.get("Authorization", "")
        if not supplied.startswith("Bearer "):
            return None
        token_hash = digest(supplied[7:])
        with database() as db:
            row = db.execute(
                "SELECT id,name FROM devices WHERE token_hash=? AND revoked=0",
                (token_hash,),
            ).fetchone()
            if row:
                db.execute("UPDATE devices SET last_seen=? WHERE id=?", (int(time.time()), row["id"]))
            return row

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_GET(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/v1/health":
            with database() as db:
                revision = db.execute("SELECT COALESCE(MAX(revision),0) FROM changes").fetchone()[0]
                count = db.execute("SELECT COUNT(*) FROM devices WHERE revoked=0").fetchone()[0]
            return self.send_json(200, {"ok": True, "name": "MIRU-SERVER", "version": VERSION,
                                        "port": PORT, "revision": revision, "devices": count})
        if path == "/api/v1/auth/status":
            with database() as db:
                configured = db.execute("SELECT 1 FROM admin_users WHERE id=1").fetchone() is not None
            return self.send_json(200, {"configured": configured})
        if path == "/api/v1/admin/devices":
            if not self.admin():
                return self.send_json(401, {"error": "Admin login required"})
            with database() as db:
                rows = db.execute(
                    "SELECT id,name,created_at,last_seen,revoked FROM devices WHERE revoked=0 ORDER BY created_at DESC"
                ).fetchall()
                devices = []
                for row in rows:
                    device_data = dict(row)
                    device_data["logs"] = [dict(event) for event in db.execute(
                        "SELECT id,created_at,message,details_json FROM device_events WHERE device_id=? "
                        "ORDER BY id DESC LIMIT 40", (row["id"],)
                    ).fetchall()]
                    devices.append(device_data)
            return self.send_json(200, {"devices": devices})
        if path.startswith("/api/v1/admin/pairings/"):
            if not self.admin():
                return self.send_json(401, {"error": "Admin login required"})
            code = path.rsplit("/", 1)[-1].upper()
            with database() as db:
                row = db.execute(
                    "SELECT expires_at,used FROM pairings WHERE code_hash=?", (digest(code),)
                ).fetchone()
            if not row or row["used"] or row["expires_at"] < int(time.time()):
                return self.send_json(404, {"error": "Pairing code expired or unavailable"})
            if not PUBLIC_URL or not valid_public_url(PUBLIC_URL):
                return self.send_json(503, {"error": "Pairing requires a valid MIRU_PUBLIC_URL (HTTPS recommended)."})
            uri = f"{PUBLIC_URL}/pair?code={urllib.parse.quote(code)}"
            qr = segno.make(uri, error="m")
            import io
            output = io.BytesIO()
            qr.save(output, kind="png", scale=8, border=4, dark="#000000", light="#ffffff")
            png_data = base64.b64encode(output.getvalue()).decode("ascii")
            return self.send_json(200, {"code": code, "expiresAt": row["expires_at"],
                                        "pairUrl": uri, "qrPng": png_data})
        if path == "/api/v1/sync":
            device = self.device()
            if not device:
                return self.send_json(401, {"error": "Device authentication required"})
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                cursor = max(0, int(query.get("since", ["0"])[0]))
            except ValueError:
                return self.send_json(400, {"error": "Invalid sync cursor"})
            with database() as db:
                rows = db.execute(
                    "SELECT revision,namespace,item_key,value_json,deleted,updated_at,device_id "
                    "FROM changes WHERE revision>? ORDER BY revision LIMIT 1001", (cursor,)
                ).fetchall()
                previous_settings_row = db.execute(
                    "SELECT value_json,deleted FROM changes WHERE namespace='localstorage' "
                    "AND item_key='miru-settings' AND revision<=? ORDER BY revision DESC LIMIT 1",
                    (cursor,),
                ).fetchone()
            previous_sources = {}
            try:
                if previous_settings_row and not previous_settings_row["deleted"] and previous_settings_row["value_json"] is not None:
                    previous_raw = json.loads(previous_settings_row["value_json"])
                    previous_settings = json.loads(previous_raw) if isinstance(previous_raw, str) else previous_raw
                    if isinstance(previous_settings, dict) and isinstance(previous_settings.get("sources"), dict):
                        previous_sources = previous_settings["sources"]
            except (TypeError, ValueError, json.JSONDecodeError):
                previous_sources = {}
            changes = []
            response_bytes = 256
            for row in rows[:1000]:
                change = {
                    "revision": row["revision"], "namespace": row["namespace"], "key": row["item_key"],
                    "value": json.loads(row["value_json"]) if row["value_json"] is not None else None,
                    "deleted": bool(row["deleted"]), "updatedAt": row["updated_at"],
                    "deviceId": row["device_id"],
                }
                change_bytes = len(json.dumps(change, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) + 1
                if changes and response_bytes + change_bytes > MAX_SYNC_RESPONSE:
                    break
                changes.append(change)
                response_bytes += change_bytes
            has_more = len(rows) > len(changes)
            next_cursor = changes[-1]["revision"] if changes else cursor
            if changes:
                activity_changes = [
                    {"namespace": change["namespace"], "key": change["key"], "value": change["value"],
                     "deleted": change["deleted"], "device_id": change["deviceId"]}
                    for change in changes
                ]
                for change in changes:
                    if change["namespace"] != "localstorage" or change["key"] != "miru-settings":
                        continue
                    next_sources = {}
                    try:
                        raw = change["value"]
                        settings_value = json.loads(raw) if isinstance(raw, str) else raw
                        if isinstance(settings_value, dict) and isinstance(settings_value.get("sources"), dict):
                            next_sources = settings_value["sources"]
                    except (TypeError, ValueError, json.JSONDecodeError):
                        continue
                    for source_name in sorted(set(previous_sources) | set(next_sources)):
                        old_enabled = bool(previous_sources.get(source_name, False))
                        new_enabled = bool(next_sources.get(source_name, False))
                        if old_enabled != new_enabled:
                            activity_changes.append({
                                "namespace": "localstorage",
                                "key": "miru-source-toggle/" + str(source_name),
                                "device_id": change["deviceId"],
                                "detail": {"source": str(source_name), "enabled": new_enabled},
                            })
                    previous_sources = next_sources
                with database() as db:
                    record_sync_events(db, device["id"], activity_changes, "download")
            return self.send_json(200, {"changes": changes, "cursor": next_cursor, "hasMore": has_more})
        if path == "/" or path == "/index.html":
            return self.serve_static("index.html")
        if path == "/pair":
            return self.serve_static("pair.html")
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        return self.send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        try:
            payload = self.body()
        except (ValueError, json.JSONDecodeError) as error:
            return self.send_json(400, {"error": str(error)})
        if path == "/api/v1/admin/setup":
            if self.rate_limit("setup", 5):
                return self.send_json(429, {"error": "Too many setup attempts. Try again later."})
            if len(SETUP_TOKEN) < 32:
                return self.send_json(503, {"error": "MIRU_SETUP_TOKEN must be configured with at least 32 characters before initial setup."})
            supplied_setup_token = str(payload.get("setupToken", ""))
            if not secrets.compare_digest(supplied_setup_token, SETUP_TOKEN):
                return self.send_json(403, {"error": "Invalid setup token."})
            username = str(payload.get("username", "")).strip()
            try:
                username = valid_username(username)
                password = valid_password(payload.get("password"))
            except ValueError as error:
                return self.send_json(400, {"error": str(error)})
            salt = secrets.token_bytes(16)
            encoded_hash = password_digest(password, salt)
            with database() as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM admin_users WHERE id=1").fetchone():
                    return self.send_json(409, {"error": "Admin account is already configured. Please log in."})
                db.execute(
                    "INSERT INTO admin_users(id,username,password_salt,password_hash,created_at) VALUES(1,?,?,?,?)",
                    (username, salt.hex(), encoded_hash, int(time.time())),
                )
                token = issue_admin_session(db)
            log.info("Initial dashboard administrator account created")
            return self.send_json(201, {"username": username, "token": token})
        if path == "/api/v1/admin/login":
            if self.rate_limit("login", 10):
                return self.send_json(429, {"error": "Too many login attempts. Try again later."})
            try:
                username = valid_username(payload.get("username"))
                password = valid_password(payload.get("password"))
            except ValueError:
                return self.send_json(401, {"error": "Invalid username or password"})
            with database() as db:
                row = db.execute(
                    "SELECT username,password_salt,password_hash FROM admin_users WHERE id=1"
                ).fetchone()
                if not row or not secrets.compare_digest(
                    password_digest(password, bytes.fromhex(row["password_salt"])),
                    row["password_hash"],
                ) or not secrets.compare_digest(username.casefold(), row["username"].casefold()):
                    return self.send_json(401, {"error": "Invalid username or password"})
                token = issue_admin_session(db)
            return self.send_json(200, {"username": row["username"], "token": token})
        if path == "/api/v1/admin/logout":
            supplied = self.headers.get("Authorization", "")
            if supplied.startswith("Bearer "):
                with database() as db:
                    db.execute("DELETE FROM admin_sessions WHERE token_hash=?", (digest(supplied[7:]),))
            return self.send_json(200, {"ok": True})
        if path == "/api/v1/admin/pairings":
            if not self.admin():
                return self.send_json(401, {"error": "Admin login required"})
            code = f"{secrets.randbelow(100000000):08d}"
            now = int(time.time())
            with database() as db:
                db.execute("DELETE FROM pairings WHERE expires_at<? OR used=1", (now,))
                db.execute("INSERT INTO pairings(code_hash,created_at,expires_at) VALUES(?,?,?)",
                           (digest(code), now, now + PAIR_TTL))
            log.info("New device pairing code created (expires in %ss)", PAIR_TTL)
            return self.send_json(201, {"code": code, "expiresAt": now + PAIR_TTL})
        if path == "/api/v1/pair":
            if self.rate_limit("pair", 20):
                return self.send_json(429, {"error": "Too many pairing attempts. Try again later."})
            code = str(payload.get("code", "")).strip().upper()
            name = clean_name(payload.get("deviceName"))
            if len(code) != 8 or not code.isdigit():
                return self.send_json(400, {"error": "Enter the 8-digit pairing code"})
            token = secrets.token_urlsafe(40)
            device_id = secrets.token_hex(12)
            now = int(time.time())
            if not PUBLIC_URL or not valid_public_url(PUBLIC_URL):
                return self.send_json(503, {"error": "Pairing requires a valid MIRU_PUBLIC_URL (HTTPS recommended)."})
            with database() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT expires_at,used FROM pairings WHERE code_hash=?", (digest(code),)).fetchone()
                if not row or row["used"] or row["expires_at"] < now:
                    return self.send_json(400, {"error": "Pairing code is invalid or expired"})
                claimed = db.execute(
                    "UPDATE pairings SET used=1 WHERE code_hash=? AND used=0 AND expires_at>=?",
                    (digest(code), now),
                )
                if claimed.rowcount != 1:
                    return self.send_json(400, {"error": "Pairing code is invalid or expired"})
                db.execute("INSERT INTO devices(id,name,token_hash,created_at,last_seen) VALUES(?,?,?,?,?)",
                           (device_id, name, digest(token), now, now))
            log.info("Device paired: %s (%s)", name, device_id)
            return self.send_json(201, {"deviceId": device_id, "deviceName": name, "token": token,
                                        "server": PUBLIC_URL})
        if path == "/api/v1/sync":
            device = self.device()
            if not device:
                return self.send_json(401, {"error": "Device authentication required"})
            changes = payload.get("changes")
            if not isinstance(changes, list) or len(changes) > MAX_CHANGES:
                return self.send_json(400, {"error": f"changes must be an array of at most {MAX_CHANGES} items"})
            accepted = 0
            accepted_changes = []
            now = int(time.time())
            with database() as db:
                for change in changes:
                    if not isinstance(change, dict):
                        continue
                    namespace = str(change.get("namespace", "")).strip()
                    key = str(change.get("key", "")).strip()
                    deleted = bool(change.get("deleted", False))
                    if not namespace or len(namespace) > 64 or not key or len(key) > 512:
                        continue
                    raw_value = change.get("value")
                    value = None if deleted else json.dumps(raw_value, separators=(",", ":"), ensure_ascii=False)
                    if value is not None and len(value.encode()) > 1024 * 1024:
                        continue
                    if key == "miru-settings" and not deleted:
                        previous = db.execute(
                            "SELECT value_json,deleted FROM state WHERE namespace=? AND item_key=?",
                            (namespace, key),
                        ).fetchone()
                        previous_settings = {}
                        next_settings = {}
                        try:
                            if previous and not previous["deleted"] and previous["value_json"] is not None:
                                previous_raw = json.loads(previous["value_json"])
                                previous_settings = json.loads(previous_raw) if isinstance(previous_raw, str) else previous_raw
                            next_settings = json.loads(raw_value) if isinstance(raw_value, str) else raw_value
                        except (TypeError, ValueError, json.JSONDecodeError):
                            previous_settings, next_settings = {}, {}
                        old_sources = previous_settings.get("sources", {}) if isinstance(previous_settings, dict) else {}
                        new_sources = next_settings.get("sources", {}) if isinstance(next_settings, dict) else {}
                        if isinstance(old_sources, dict) and isinstance(new_sources, dict):
                            for source_name in sorted(set(old_sources) | set(new_sources)):
                                old_enabled = bool(old_sources.get(source_name, False))
                                new_enabled = bool(new_sources.get(source_name, False))
                                if old_enabled != new_enabled:
                                    accepted_changes.append({
                                        "namespace": "localstorage",
                                        "key": "miru-source-toggle/" + str(source_name),
                                        "device_id": device["id"],
                                        "detail": {"source": str(source_name), "enabled": new_enabled},
                                    })
                    timestamp = now
                    db.execute(
                        "INSERT INTO changes(namespace,item_key,value_json,deleted,updated_at,device_id) VALUES(?,?,?,?,?,?)",
                        (namespace, key, value, int(deleted), timestamp, device["id"]),
                    )
                    revision = db.execute("SELECT last_insert_rowid()").fetchone()[0]
                    db.execute(
                        "INSERT INTO state(namespace,item_key,value_json,deleted,revision,updated_at,device_id) "
                        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(namespace,item_key) DO UPDATE SET "
                        "value_json=excluded.value_json,deleted=excluded.deleted,revision=excluded.revision,"
                        "updated_at=excluded.updated_at,device_id=excluded.device_id",
                        (namespace, key, value, int(deleted), revision, timestamp, device["id"]),
                    )
                    accepted += 1
                    accepted_changes.append({"namespace": namespace, "key": key, "value": raw_value, "deleted": deleted})
                if accepted_changes:
                    record_sync_events(db, device["id"], accepted_changes, "upload")
            return self.send_json(200, {"accepted": accepted})
        return self.send_json(404, {"error": "Not found"})

    def do_DELETE(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/v1/device":
            device = self.device()
            if not device:
                return self.send_json(401, {"error": "Device authentication required"})
            with database() as db:
                db.execute("UPDATE devices SET revoked=1 WHERE id=? AND revoked=0", (device["id"],))
            log.info("Device unpaired itself: %s (%s)", device["name"], device["id"])
            return self.send_json(200, {"ok": True})
        if not path.startswith("/api/v1/admin/devices/") or not self.admin():
            return self.send_json(401, {"error": "Admin login required"})
        device_id = path.rsplit("/", 1)[-1]
        with database() as db:
            result = db.execute("UPDATE devices SET revoked=1 WHERE id=? AND revoked=0", (device_id,))
        if result.rowcount:
            log.info("Device revoked by administrator: %s", device_id)
            return self.send_json(200, {"ok": True})
        return self.send_json(404, {"error": "Active device not found"})

    def serve_static(self, name: str) -> None:
        path = STATIC / name
        if not path.is_file():
            return self.send_json(404, {"error": "Not found"})
        body = path.read_bytes()
        nonce = secrets.token_urlsafe(18)
        html = body.decode("utf-8")
        html = re.sub(r"<(script|style)(\s|>)", lambda match: f'<{match.group(1)} nonce="{nonce}"{match.group(2)}', html, flags=re.IGNORECASE)
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", f"default-src 'self'; script-src 'nonce-{nonce}'; style-src 'self' 'unsafe-inline' 'nonce-{nonce}'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, *args, **kwargs):
        self._worker_slots = threading.BoundedSemaphore(MAX_REQUEST_WORKERS)
        super().__init__(*args, **kwargs)

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(15)
        return request, address

    def process_request(self, request, client_address):
        if not self._worker_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._worker_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_slots.release()


if __name__ == "__main__":
    log.info("MIRU-SERVER %s starting on %s:%s", VERSION, HOST, PORT)
    log.info("Database: %s", DB_PATH)
    if PUBLIC_URL and not valid_public_url(PUBLIC_URL):
        raise SystemExit("MIRU_PUBLIC_URL must be an absolute HTTPS URL (HTTP is allowed only for localhost/loopback).")
    if FIRST_RUN and len(SETUP_TOKEN) < 32:
        log.warning("Initial administrator setup is locked until a 32-character MIRU_SETUP_TOKEN is configured.")
    if FIRST_RUN:
        log.warning("FIRST RUN: open the dashboard to create your administrator username and password.")
    else:
        log.info("Administrator account loaded from persistent database.")
    Server((HOST, PORT), Handler).serve_forever()
