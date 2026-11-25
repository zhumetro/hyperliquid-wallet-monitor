import base64
import hashlib
import hmac
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from db import (
    finish_notification,
    get_dingtalk_settings,
    init_db,
    list_wallets,
    next_notification,
    save_fill,
    save_wallet,
    set_dingtalk_setting,
    set_wallet_notify,
    connect,
)
from dingtalk import fill_markdown, signed_webhook


class DingTalkMessageTests(unittest.TestCase):
    def test_signed_webhook_uses_dingtalk_hmac_format(self):
        secret = "test-secret"
        url = signed_webhook("https://oapi.dingtalk.com/robot/send?access_token=abc", secret)
        query = parse_qs(urlsplit(url).query)
        timestamp = query["timestamp"][0]
        expected = base64.b64encode(
            hmac.new(secret.encode(), f"{timestamp}\n{secret}".encode(), hashlib.sha256).digest()
        ).decode()
        self.assertEqual(query["sign"][0], expected)
        self.assertEqual(query["access_token"][0], "abc")

    def test_missing_start_position_is_not_guessed(self):
        title, message = fill_markdown({
            "coin": "BTC",
            "side": "B",
            "sz": "0.1",
            "px": "90000",
            "time": int(time.time() * 1000),
        })
        self.assertIn("仓位变化待核验", title)
        self.assertIn("成交前仓位：未知", message)
        self.assertIn("成交后仓位：未知", message)

    def test_unknown_side_does_not_infer_position_action(self):
        title, message = fill_markdown({
            "coin": "BTC",
            "side": "UNKNOWN",
            "startPosition": "1",
            "sz": "0.2",
            "px": "90000",
            "time": int(time.time() * 1000),
        })
        self.assertIn("仓位变化待核验", title)
        self.assertIn("成交后仓位：未知", message)

    def test_fill_message_distinguishes_sell_from_position_action(self):
        title, message = fill_markdown({
            "coin": "xyz:SOXL",
            "side": "A",
            "startPosition": "2",
            "sz": "0.5",
            "px": "35.2",
            "time": int(time.time() * 1000),
            "address": "0x" + "1" * 40,
            "wallet_label": "重点钱包",
            "dex": "xyz",
        })
        self.assertIn("卖出", title)
        self.assertIn("减多", title)
        self.assertIn("成交后仓位：1.5", message)
        self.assertIn("xyz:SOXL", message)
        self.assertIn("Hyperliquid 交易提醒", message)


class DingTalkDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "monitor.db")
        init_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_wallet_opt_in_and_fill_is_queued_once(self):
        address = "0x" + "2" * 40
        save_wallet(self.db, address, "重点钱包", True, "")
        set_wallet_notify(self.db, address, True)
        set_dingtalk_setting(self.db, "webhook", "https://oapi.dingtalk.com/robot/send?access_token=test")
        self.assertTrue(list_wallets(self.db)[0]["notify_enabled"])
        fill = {
            "coin": "BTC",
            "time": int(time.time() * 1000),
            "tid": "123",
            "oid": "456",
            "side": "B",
            "px": "90000",
            "sz": "0.01",
            "startPosition": "0",
        }
        self.assertTrue(save_fill(self.db, address, "", fill, notify=True))
        self.assertFalse(save_fill(self.db, address, "", fill, notify=True))
        job = next_notification(self.db)
        self.assertIsNotNone(job)
        self.assertIn("重点钱包", job["payload"])
        finish_notification(self.db, job["id"])
        self.assertIsNone(next_notification(self.db))

    def test_wallets_do_not_notify_by_default(self):
        address = "0x" + "3" * 40
        save_wallet(self.db, address, "普通钱包", True, "")
        self.assertFalse(list_wallets(self.db)[0]["notify_enabled"])
        self.assertEqual(get_dingtalk_settings(self.db), {})

    def test_fill_queues_individual_and_position_batch_notifications(self):
        address = "0x" + "4" * 40
        save_wallet(self.db, address, "批量测试", True, "")
        set_wallet_notify(self.db, address, True)
        set_dingtalk_setting(self.db, "webhook", "https://oapi.dingtalk.com/robot/send?access_token=test")
        base = {
            "coin": "BTC", "time": int(time.time() * 1000), "side": "B",
            "px": "90000", "sz": "0.1", "startPosition": "0",
        }
        first = dict(base, tid="first", oid="10")
        second = dict(base, tid="second", oid="11", time=base["time"] + 1000, startPosition="0.1")
        self.assertTrue(save_fill(self.db, address, "", first, notify=True))
        self.assertTrue(save_fill(self.db, address, "", second, notify=True))
        job = next_notification(self.db)
        self.assertEqual(job["kind"], "fill")
        finish_notification(self.db, job["id"], kind=job["kind"])
        job = next_notification(self.db)
        self.assertEqual(job["kind"], "fill")
        finish_notification(self.db, job["id"], kind=job["kind"])
        with connect(self.db) as db:
            db.execute("UPDATE notification_batches SET updated_at=?",(time.time()-11,))
        job = next_notification(self.db)
        self.assertEqual(job["kind"], "batch")
        self.assertEqual(len(__import__("json").loads(job["payloads"])), 2)


if __name__ == "__main__":
    unittest.main()
