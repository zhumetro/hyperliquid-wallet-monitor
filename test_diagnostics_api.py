from __future__ import annotations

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
        (self.log_dir / "collector.log").write_text(
            "2026-11-26 01:00:00,000 INFO cycle ok\n"
            "2026-11-26 01:01:00,000 ERROR request failed access_token=abc123\n",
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
        headers = {"Authorization": "Bearer " + token} if token else {}
        request = urllib.request.Request(self.base + path, headers=headers)
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, json.loads(response.read().decode())

    def post(self, path, payload, token="x" * 40):
        request = urllib.request.Request(
            self.base + path, data=json.dumps(payload).encode(),
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            method="POST",
        )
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

    def test_temporary_share_link_returns_read_only_diagnostic_bundle(self):
        status, created = self.post("/v1/share/create", {
            "public_base": "https://sample.trycloudflare.com", "days": 1, "ttl_minutes": 10,
        })
        self.assertEqual(status, 201)
        self.assertTrue(created["url"].startswith("https://sample.trycloudflare.com/share/"))
        path = created["url"].replace("https://sample.trycloudflare.com", "")
        status, payload = self.get(path, token="")
        self.assertEqual(status, 200)
        self.assertEqual(payload["window_days"], 1)
        self.assertEqual(payload["status"]["collector_status"], "Running")
        self.assertIn("recent_logs", payload)
        self.assertIn("error_logs", payload)
        self.assertNotIn("abc123", json.dumps(payload))

    def test_share_link_rejects_non_https_or_unapproved_hosts(self):
        for base in ("http://sample.trycloudflare.com", "https://example.com", "https://sample.trycloudflare.com.evil.test"):
            request = urllib.request.Request(
                self.base + "/v1/share/create",
                data=json.dumps({"public_base": base, "days": 1, "ttl_minutes": 10}).encode(),
                headers={"Authorization": "Bearer " + "x" * 40, "Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(request, timeout=3)
            self.assertEqual(error.exception.code, 400)

    def test_share_link_expires_and_can_be_revoked(self):
        _, created = self.post("/v1/share/create", {
            "public_base": "https://sample.trycloudflare.com", "days": 7, "ttl_minutes": 10,
        })
        path = created["url"].replace("https://sample.trycloudflare.com", "")
        self.post("/v1/share/revoke", {})
        request = urllib.request.Request(self.base + path)
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 404)

    def test_share_creation_requires_master_token(self):
        request = urllib.request.Request(
            self.base + "/v1/share/create",
            data=json.dumps({"public_base": "https://sample.trycloudflare.com", "days": 1, "ttl_minutes": 10}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 401)

    def test_write_methods_are_rejected(self):
        request = urllib.request.Request(self.base + "/v1/health", data=b"{}", method="POST",
                                         headers={"Authorization": "Bearer " + "x" * 40})
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 405)


if __name__ == "__main__":
    unittest.main()
