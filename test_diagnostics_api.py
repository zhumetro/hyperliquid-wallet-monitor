from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from db import init_db, save_wallet, save_fill, set_status, set_dingtalk_setting
from diagnostics_api import DiagnosticsServer


class DiagnosticsApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "monitor.db")
        init_db(self.db_path)
        self.address = "0x" + "1" * 40
        save_wallet(self.db_path, self.address, "test-wallet", True)
        save_fill(self.db_path, self.address, "", {
            "coin": "BTC", "time": 1760000000000, "tid": "1",
            "oid": "2", "side": "B", "px": "100000", "sz": "0.01",
            "startPosition": "0"
        })
        set_status(self.db_path, "collector_status", "Running")
        set_status(self.db_path, "dingtalk_last_error",
                   "request failed access_token=abc123")
        set_dingtalk_setting(self.db_path, "webhook",
                             "https://example.invalid?access_token=secret")
        self.api = DiagnosticsServer(self.db_path, host="127.0.0.1",
                                     port=0, token="x" * 40)
        self.api.start()
        self.base = "http://127.0.0.1:%s" % self.api.httpd.server_address[1]

    def tearDown(self):
        self.api.stop()
        self.tmp.cleanup()

    def get(self, path, token="x" * 40):
        request = urllib.request.Request(
            self.base + path,
            headers={"Authorization": "Bearer " + token}
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, json.loads(response.read().decode())

    def test_requires_bearer_token(self):
        request = urllib.request.Request(self.base + "/v1/health")
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 401)

    def test_wallet_data_is_readable_and_secrets_are_excluded(self):
        status, payload = self.get("/v1/wallets/%s/data?limit=50" % self.address)
        self.assertEqual(status, 200)
        self.assertEqual(payload["wallet"]["label"], "test-wallet")
        self.assertEqual(len(payload["fills"]), 1)
        serialized = json.dumps(payload)
        self.assertNotIn("example.invalid", serialized)
        self.assertNotIn("secret", serialized)

    def test_overview_redacts_tokens_and_reports_counts(self):
        status, payload = self.get("/v1/overview")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"]["collector_status"], "Running")
        self.assertIn("[REDACTED]", payload["status"]["dingtalk_last_error"])
        self.assertEqual(payload["counts"]["fills"], 1)

    def test_write_methods_are_rejected(self):
        request = urllib.request.Request(
            self.base + "/v1/health", data=b"{}", method="POST",
            headers={"Authorization": "Bearer " + "x" * 40}
        )
        with urllib.error.HTTPError if False else self.subTest("placeholder"):
            pass
        try:
            urllib.request.urlopen(request, timeout=3)
            self.fail("POST must be rejected")
        except urllib.error.HTTPError as error:
            self.assertEqual(error.code, 405)


if __name__ == "__main__":
    unittest.main()
