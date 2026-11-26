"""Loopback-only, authenticated, read-only diagnostics for Hyperliquid monitor."""
from __future__ import annotations

import hmac
import hashlib
import json
import secrets
import os
import re
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

SAFE_STATUS_KEYS = {
    "collector_status", "enabled_wallet_count", "last_success_utc", "last_error",
    "websocket_status", "websocket_wallets", "websocket_last_message_utc",
    "websocket_last_connected_utc", "websocket_last_any_message_utc",
    "websocket_reconnect_count", "websocket_last_disconnect_reason",
    "dingtalk_last_success_utc", "dingtalk_last_error",
    "spot_metadata_error",
}
SECRET_PATTERNS = (
    (re.compile(r"(access_token=)[^&\s]+", re.I), r"\1[REDACTED]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]+=*", re.I), r"\1[REDACTED]"),
    (re.compile(r"((?:secret|token|password|webhook)\s*[=:]\s*)[^\s,;]+", re.I), r"\1[REDACTED]"),
)
ADDRESS_KEY = re.compile(r"^wallet:(0x[a-fA-F0-9]{40}):([a-z_]+)$")
LOG_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def clean(value):
    if isinstance(value, str):
        for pattern, replacement in SECRET_PATTERNS:
            value = pattern.sub(replacement, value)
        return value
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean(item) for item in value]
    return value


def rows(db, sql, params=()):
    return [dict(row) for row in db.execute(sql, params).fetchall()]


class DiagnosticsHandler(BaseHTTPRequestHandler):
    server_version = "HLReadOnlyDiagnostics/2.0"

    def log_message(self, fmt, *args):
        # Never write Authorization headers or URL query strings to access logs.
        return

    def send_json(self, status, payload):
        raw = json.dumps(clean(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive")
        self.end_headers()
        self.wfile.write(raw)

    def authorized(self):
        supplied = self.headers.get("Authorization", "")
        prefix = "Bearer "
        return supplied.startswith(prefix) and hmac.compare_digest(
            supplied[len(prefix):].encode(), self.server.token.encode()
        )

    def db(self):
        path = Path(self.server.db_path).resolve()
        uri = "file:" + quote(str(path), safe="/:") + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        return connection

    def do_POST(self):
        if self.command != "POST":
            self.send_json(405, {"error": "method_not_allowed"})
            return
        if not self.authorized():
            self.send_json(401, {"error": "unauthorized"})
            return
        parsed = urlparse(self.path)
        if parsed.path == "/v1/share/revoke":
            with self.server.share_lock:
                self.server.share_tokens.clear()
            self.send_json(200, {"revoked": True})
            return
        if parsed.path != "/v1/share/create":
            self.send_json(405, {"error": "read_only", "message": "Only the local share-management endpoints accept POST"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 1024:
                raise ValueError("invalid_body_size")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            days = int(payload.get("days", 1))
            ttl = int(payload.get("ttl_minutes", 30))
            public_base = str(payload.get("public_base", "")).rstrip("/")
            parsed_base = urlparse(public_base)
            host = parsed_base.hostname or ""
            if days not in (1, 7) or ttl < 5 or ttl > 30:
                raise ValueError("invalid_share_options")
            if (parsed_base.scheme != "https" or not host.endswith(".trycloudflare.com")
                    or parsed_base.username or parsed_base.password or parsed_base.port
                    or parsed_base.path or parsed_base.query or parsed_base.fragment):
                raise ValueError("public_base_must_be_https_trycloudflare")
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
            self.send_json(400, {"error": "invalid_share_request"})
            return
        now = time.time()
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        with self.server.share_lock:
            self.server.share_tokens = {
                key: value for key, value in self.server.share_tokens.items()
                if value["expires_at"] > now and value["reads"] < 10
            }
            if len(self.server.share_tokens) >= 5:
                self.send_json(429, {"error": "too_many_active_shares"})
                return
            self.server.share_tokens[token_hash] = {
                "expires_at": now + ttl * 60, "days": days, "reads": 0
            }
        link = public_base + "/share/" + token
        self.send_json(201, {"url": link, "expires_at_utc": datetime.fromtimestamp(now + ttl * 60, timezone.utc).isoformat(),
                             "days": days, "max_reads": 10})
        
    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST

    def log_lines(self, days, errors_only, limit):
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        paths = [self.server.log_dir / "collector.log"]
        paths.extend(self.server.log_dir / f"collector.log.{n}" for n in range(1, 4))
        found = []
        for path in paths:
            try:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        match = LOG_TIME.match(line)
                        if not match:
                            continue
                        try:
                            stamp = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S").astimezone().astimezone(timezone.utc)
                        except ValueError:
                            continue
                        if stamp < cutoff:
                            continue
                        if errors_only and not re.search(r"\b(WARNING|ERROR|CRITICAL)\b", line, re.I):
                            continue
                        found.append((stamp, clean(line.rstrip())[:2000]))
            except FileNotFoundError:
                continue
            except OSError:
                continue
        found.sort(key=lambda item: item[0])
        return [{"time_utc": stamp.isoformat(), "line": line} for stamp, line in found[-limit:]]

    def shared_bundle(self, token):
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.time()
        with self.server.share_lock:
            grant = self.server.share_tokens.get(token_hash)
            if not grant or grant["expires_at"] <= now or grant["reads"] >= 10:
                self.server.share_tokens.pop(token_hash, None)
                self.send_json(404, {"error": "share_link_expired_or_invalid"})
                return
            grant["reads"] += 1
            days = grant["days"]
        try:
            with closing(self.db()) as db:
                status = {r["key"]: clean(r["value"]) for r in db.execute("SELECT key,value FROM app_status").fetchall()}
                counts = {}
                for table in ("wallets", "fills", "snapshots", "positions", "spot_snapshots",
                              "trade_cycles", "ledger_updates", "notification_outbox", "notification_batches"):
                    counts[table] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                wallet_status = {}
                for key, value in status.items():
                    match = ADDRESS_KEY.match(key)
                    if match:
                        wallet_status.setdefault(match.group(1).lower(), {})[match.group(2)] = value
                wallets = rows(db, "SELECT address,label,enabled,notify_enabled,added_at,updated_at FROM wallets ORDER BY added_at")
                for wallet in wallets:
                    wallet["collection"] = wallet_status.get(wallet["address"].lower(), {})
                websocket = {k: v for k, v in status.items() if k.startswith("websocket_")}
                notifications = {
                    "status": {k: v for k, v in status.items() if k.startswith("dingtalk_")},
                    "outbox": rows(db, "SELECT status,COUNT(*) AS count FROM notification_outbox GROUP BY status"),
                    "batches": rows(db, "SELECT status,COUNT(*) AS count FROM notification_batches GROUP BY status"),
                }
                integrity = db.execute("PRAGMA quick_check").fetchone()[0]
                database = {"integrity": integrity, "size_bytes": Path(self.server.db_path).stat().st_size}
                payload = {
                    "generated_at_utc": datetime.now(timezone.utc).isoformat(),
                    "window_days": days,
                    "status": {k: v for k, v in status.items() if k in SAFE_STATUS_KEYS},
                    "wallets": wallets,
                    "counts": counts,
                    "websocket": websocket,
                    "notifications": notifications,
                    "database": database,
                    "recent_logs": self.log_lines(days, False, 1000),
                    "error_logs": self.log_lines(days, True, 1000),
                }
                self.send_json(200, payload)
        except (sqlite3.Error, OSError):
            self.send_json(503, {"error": "diagnostics_data_unavailable"})

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/share/"):
            token = parsed.path[len("/share/"):]
            if not token or "/" in token:
                self.send_json(404, {"error": "not_found"})
                return
            self.shared_bundle(token)
            return
        if not self.authorized():
            self.send_json(401, {"error": "unauthorized"})
            return
        query = parse_qs(parsed.query)
        try:
            days = int(query.get("days", ["1"])[0])
            limit = min(1000, max(1, int(query.get("limit", ["300"])[0])))
        except (TypeError, ValueError):
            self.send_json(400, {"error": "invalid_query"})
            return
        if days not in (1, 7):
            self.send_json(400, {"error": "days_must_be_1_or_7"})
            return
        try:
            with closing(self.db()) as db:
                status = {r["key"]: clean(r["value"]) for r in db.execute(
                    "SELECT key,value FROM app_status"
                ).fetchall()}
                if parsed.path == "/v1/health":
                    self.send_json(200, {"ok": True, "service": "read-only-diagnostics", "version": 2})
                    return
                if parsed.path in ("/v1/collector/status", "/v1/overview"):
                    counts = {}
                    for table in ("wallets", "fills", "snapshots", "positions", "spot_snapshots",
                                  "trade_cycles", "ledger_updates", "notification_outbox", "notification_batches"):
                        counts[table] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    wallet_status = {}
                    for key, value in status.items():
                        match = ADDRESS_KEY.match(key)
                        if match:
                            wallet_status.setdefault(match.group(1).lower(), {})[match.group(2)] = value
                    wallets = rows(db, "SELECT address,label,enabled,notify_enabled,added_at,updated_at FROM wallets ORDER BY added_at")
                    for wallet in wallets:
                        wallet["collection"] = wallet_status.get(wallet["address"].lower(), {})
                    self.send_json(200, {"status": {k: v for k, v in status.items() if k in SAFE_STATUS_KEYS},
                                         "wallets": wallets, "counts": counts})
                    return
                if parsed.path == "/v1/wallets":
                    wallets = rows(db, "SELECT address,label,enabled,notify_enabled,added_at,updated_at FROM wallets ORDER BY added_at")
                    for wallet in wallets:
                        wallet["collection"] = {
                            key.split(":", 2)[2]: value for key, value in status.items()
                            if key.startswith("wallet:" + wallet["address"].lower() + ":")
                        }
                    self.send_json(200, {"wallets": wallets})
                    return
                if parsed.path in ("/v1/logs/recent", "/v1/logs/errors"):
                    self.send_json(200, {"days": days, "entries": self.log_lines(
                        days, parsed.path.endswith("/errors"), limit
                    )})
                    return
                if parsed.path == "/v1/websocket/status":
                    keys = {k: v for k, v in status.items() if k.startswith("websocket_")}
                    self.send_json(200, {"websocket": keys})
                    return
                if parsed.path == "/v1/notifications/status":
                    result = {
                        "status": {k: v for k, v in status.items() if k.startswith("dingtalk_")},
                        "outbox": rows(db, "SELECT status,COUNT(*) AS count FROM notification_outbox GROUP BY status"),
                        "batches": rows(db, "SELECT status,COUNT(*) AS count FROM notification_batches GROUP BY status"),
                    }
                    self.send_json(200, result)
                    return
                if parsed.path == "/v1/database/status":
                    check = db.execute("PRAGMA quick_check").fetchone()[0]
                    self.send_json(200, {"integrity": check, "size_bytes": Path(self.server.db_path).stat().st_size})
                    return
            self.send_json(404, {"error": "not_found"})
        except (sqlite3.Error, OSError):
            self.send_json(503, {"error": "diagnostics_data_unavailable"})


class DiagnosticsServer:
    def __init__(self, db_path, log_dir=None, host="127.0.0.1", port=8765, token=None):
        self.token = token or os.environ.get("HL_DIAGNOSTICS_TOKEN", "")
        self.httpd = None
        self.thread = None
        if not self.token:
            return
        if len(self.token) < 32:
            raise ValueError("HL_DIAGNOSTICS_TOKEN must contain at least 32 characters")
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("Diagnostics API must bind to loopback only")
        handler = type("BoundDiagnosticsHandler", (DiagnosticsHandler,), {})
        self.httpd = ThreadingHTTPServer((host, int(port)), handler)
        self.httpd.daemon_threads = True
        self.httpd.token = self.token
        self.httpd.share_tokens = {}
        self.httpd.share_lock = threading.Lock()
        self.httpd.db_path = str(db_path)
        self.httpd.log_dir = Path(log_dir or Path(db_path).resolve().parent.parent / "logs")
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="diagnostics-api", daemon=True)

    @property
    def enabled(self):
        return self.httpd is not None

    def start(self):
        if self.thread and not self.thread.is_alive():
            self.thread.start()

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
