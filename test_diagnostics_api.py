from __future__ import annotations

from datetime import datetime, timedelta
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from db import init_db, save_wallet, save_fill, set_status, set_dingtalk_setting
from diagnostics_api import DiagnosticsServer


class DiagnosticsApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db_path = str(root / "data" / "monitor.db")
        self.log_dir = root / "logs"
        self.log_dir.mkdir()
        init_db(self.db_path)
        self.address = "0x" + "1" * 40
        save_wallet(self.db_path, self.address, "test-wallet", True)
        save_fill(self.db_path, self.address, "", {
            "coin": "BTC", "time": 1760000000000, "tid": "1",
            "oid": "2", "side": "B", "px": "100000", "sz": "0.01",
            "startPosition": "0"
        })
        set_status(self.db_path, "collector_status", "Running")
        set_status(self.db_path, f"wallet:{self.address}:last_success_utc", "2026-11-26T01:00:00+00:00")
        set_status(self.db_path, "dingtalk_last_error", "request failed access_token=abc123")
        set_dingtalk_setting(self.db_path, "webhook", "https://example.invalid?access_token=secret")
        now_local = datetime.now()
        t_info = (now_local - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        t_err = (now_local - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        (self.log_dir / "collector.log").write_text(
            f"{t_info},000 INFO cycle ok\n"
            f"{t_err},000 ERROR request failed access_token=abc123\n",
            encoding="utf-8",
        )
        self.api = DiagnosticsServer(self.db_path, self.log_dir, host="127.0.0.1",
                                     port=0, token="x" * 40)
        self.api.start()
        self.base = "http://127.0.0.1:%s" % self.api.httpd.server_address[1]

    def tearDown(self):
        self.api.stop()
        self.tmp.cleanup()

    def get(self, path, token="x" * 40):
        request = urllib.request.Request(self.base + path, headers={"Authorization": "Bearer " + token})
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, json.loads(response.read().decode())

    def test_requires_bearer_token(self):
        request = urllib.request.Request(self.base + "/v1/health")
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 401)

    def test_refuses_non_loopback_bind(self):
        with self.assertRaises(ValueError):
            DiagnosticsServer(self.db_path, self.log_dir, host="0.0.0.0", token="x" * 40)

    def test_overview_contains_wallet_level_status_and_counts(self):
        status, payload = self.get("/v1/overview")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"]["collector_status"], "Running")
        self.assertEqual(payload["wallets"][0]["collection"]["last_success_utc"], "2026-11-26T01:00:00+00:00")
        self.assertEqual(payload["counts"]["fills"], 1)

    def test_logs_filter_errors_and_redact_tokens(self):
        _, payload = self.get("/v1/logs/errors?days=1")
        self.assertEqual(len(payload["entries"]), 1)
        self.assertIn("[REDACTED]", payload["entries"][0]["line"])
        self.assertNotIn("abc123", json.dumps(payload))

    def test_logs_allow_only_one_or_seven_days(self):
        request = urllib.request.Request(self.base + "/v1/logs/recent?days=30",
                                         headers={"Authorization": "Bearer " + "x" * 40})
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 400)

    def test_notification_status_does_not_expose_settings(self):
        _, payload = self.get("/v1/notifications/status")
        self.assertNotIn("example.invalid", json.dumps(payload))
        self.assertNotIn("secret", json.dumps(payload))

    def test_write_methods_are_rejected(self):
        request = urllib.request.Request(self.base + "/v1/health", data=b"{}", method="POST",
                                         headers={"Authorization": "Bearer " + "x" * 40})
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 405)


if __name__ == "__main__":
    unittest.main()
