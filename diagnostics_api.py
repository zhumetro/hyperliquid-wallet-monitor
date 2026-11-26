"""Authenticated, read-only diagnostics API for the wallet research database.

The service binds to loopback only. Expose it remotely only through an authenticated
TLS tunnel/reverse proxy; never publish this HTTP listener directly.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse
SAFE_STATUS_KEYS = {
    "collector_status", "websocket_status", "websocket_wallets",
    "websocket_last_message_utc", "last_success_utc", "last_error",
    "dingtalk_last_success_utc", "dingtalk_last_error",
    "enabled_wallet_count", "spot_metadata_error",
}
TABLES = {
    "fills": ("time_ms DESC, id DESC", 1000),
    "snapshots": ("time_ms DESC, id DESC", 500),
    "positions": ("time_ms DESC, id DESC", 1000),
    "spot_snapshots": ("time_ms DESC, id DESC", 1000),
    "trade_cycles": ("start_time_ms DESC, id DESC", 500),
    "ledger_updates": ("time_ms DESC, id DESC", 500),
    "cursors": ("dex ASC", 100),
}
SECRET_PATTERNS = (
    (re.compile(r"(access_token=)[^&\s]+", re.I), r"\1[REDACTED]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]+=*", re.I), r"\1[REDACTED]"),
)


def _clean(value):
    if isinstance(value, str):
        for pattern, replacement in SECRET_PATTERNS:
            value = pattern.sub(replacement, value)
        return value
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value


def _rows(db, sql, params=()):
    return [dict(row) for row in db.execute(sql, params).fetchall()]


class DiagnosticsHandler(BaseHTTPRequestHandler):
    server_version = "HLReadOnlyDiagnostics/1.0"

    def log_message(self, fmt, *args):
        # Avoid logging request headers, query values, or authorization material.
        return

    def _json(self, status, payload):
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self):
        expected = self.server.token
        supplied = self.headers.get("Authorization", "")
        if not supplied.startswith("Bearer "):
            return False
        return hmac.compare_digest(supplied[7:].encode(), expected.encode())

    def _db(self):
        path = Path(self.server.db_path).resolve()
        uri = "file:" + quote(str(path), safe="/:") + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def do_POST(self):
        self._json(405, {"error": "read_only", "message": "Only GET is supported"})
    
    def do_PUT(self):
        self.do_POST()

    def do_DELETE(self):
        self.do_POST()

    def do_GET(self):
        if not self._authorized():
            self._json(401, {"error": "unauthorized"})
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            with closing(self._db()) as db:
                if parsed.path == "/v1/health":
                    self._json(200, {"ok": True, "service": "read-only-diagnostics"})
                    return
                if parsed.path == "/v1/overview":
                    status = {r["key"]: _clean(r["value"]) for r in db.execute(
                        "SELECT key,value FROM app_status WHERE key IN (" +
                        ",".join("?" for _ in SAFE_STATUS_KEYS) + ")",
                        tuple(sorted(SAFE_STATUS_KEYS))).fetchall()}
                    counts = {}
                    for table in ("wallets", "fills", "snapshots", "positions",
                                  "spot_snapshots", "trade_cycles", "ledger_updates",
                                  "notification_outbox", "notification_batches"):
                        counts[table] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    self._json(200, {"status": status, "counts": counts})
                    return
                if parsed.path == "/v1/wallets":
                    wallets = _rows(db, "SELECT address,label,enabled,notify_enabled,added_at,updated_at FROM wallets ORDER BY added_at")
                    self._json(200, {"wallets": wallets})
                    return
                match = re.fullmatch(r"/v1/wallets/(0x[a-fA-F0-9]{40})/data", parsed.path)
                if match:
                    address = match.group(1).lower()
                    exists = db.execute("SELECT 1 FROM wallets WHERE address=?", (address,)).fetchone()
                    if not exists:
                        self._json(404, {"error": "wallet_not_found"})
                        return
                    try:
                        since_ms = max(0, int(query.get("since_ms", ["0"])[0]))
                        before_ms = max(0, int(query.get("before_ms", [str(2**63 - 1)])[0]))
                        limit = min(1000, max(1, int(query.get("limit", ["500"])[0])))
                    except (TypeError, ValueError):
                        self._json(400, {"error": "invalid_query"})
                        return
                    result = {"wallet": _rows(db,
                        "SELECT address,label,enabled,notify_enabled,added_at,updated_at FROM wallets WHERE address=?",
                        (address,))[0]}
                    for table, (ordering, maximum) in TABLES.items():
                        cap = min(limit, maximum)
                        time_col = "start_time_ms" if table == "trade_cycles" else "time_ms"
                        if table == "cursors":
                            result[table] = _rows(db,
                                "SELECT address,dex,last_fill_time_ms,last_ledger_poll_ms,last_snapshot_ms FROM cursors WHERE address=? ORDER BY dex LIMIT ?",
                                (address, min(cap, 100)))
                        else:
                            result[table] = _rows(db,
                                f"SELECT * FROM {table} WHERE address=? AND {time_col}>=? AND {time_col}<? ORDER BY {ordering} LIMIT ?",
                                (address, since_ms, before_ms, cap))
                    result["notification_status"] = {
                        "outbox": _rows(db, "SELECT o.id,o.status,o.attempts,o.last_error,o.created_at,o.sent_at FROM notification_outbox o JOIN fills f ON f.id=o.fill_id WHERE f.address=? ORDER BY o.id DESC LIMIT 100", (address,)),
                        "batches": _rows(db, "SELECT id,coin,dex,direction,status,attempts,last_error,updated_at,sent_at FROM notification_batches WHERE address=? ORDER BY id DESC LIMIT 100", (address,))
                    }
                    self._json(200, _clean(result))
                    return
            self._json(404, {"error": "not_found"})
        except sqlite3.Error:
            self._json(503, {"error": "database_unavailable"})


class DiagnosticsServer:
    def __init__(self, db_path, host="127.0.0.1", port=8765, token=None):
        self.token = token or os.environ.get("HL_DIAGNOSTICS_TOKEN", "")
        self.httpd = None
        self.thread = None
        if not self.token:
            return
        if len(self.token) < 32:
            raise ValueError("HL_DIAGNOSTICS_TOKEN must contain at least 32 characters")
        handler = type("BoundDiagnosticsHandler", (DiagnosticsHandler,), {})
        self.httpd = ThreadingHTTPServer((host, int(port)), handler)
        self.httpd.daemon_threads = True
        self.httpd.token = self.token
        self.httpd.db_path = str(db_path)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       name="diagnostics-api", daemon=True)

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
