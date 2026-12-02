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
    save_spot_snapshot,
)
from dingtalk import batch_markdown, fill_markdown, signed_webhook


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

    def test_hip4_hash_coin_is_formatted_as_spot(self):
        title, message = fill_markdown({
            "coin": "#199900",
            "side": "B",
            "startPosition": "0",
            "sz": "34",
            "px": "0.768",
            "time": int(time.time() * 1000),
        })
        self.assertIn("现货买入", title)
        self.assertIn("现货交易对", message)

    def test_batch_markdown_chains_same_ms_fills_ignoring_random_tid_and_labels_direction(self):
        ts = int(time.time() * 1000)
        # Scrambled random tids for a same-ms short open 0 -> -3 -> -7 -> -10
        fills = [
            {"coin": "NEAR", "time": ts, "tid": "100", "side": "A", "px": "5.0", "sz": "3", "startPosition": "-7"},
            {"coin": "NEAR", "time": ts, "tid": "900", "side": "A", "px": "5.2", "sz": "3", "startPosition": "0"},
            {"coin": "NEAR", "time": ts, "tid": "500", "side": "A", "px": "5.1", "sz": "4", "startPosition": "-3"},
        ]
        title, msg = batch_markdown(fills)
        self.assertIn("开空", title)
        self.assertIn("成交前仓位：0", msg)
        self.assertIn("最后一笔成交后仓位：-10", msg)

        # Round-trip 0 -> +2 -> 0 within batch window must not be labeled 开仓/加仓
        rt_title, _ = batch_markdown([
            {"coin": "BTC", "time": ts, "tid": "20", "side": "B", "px": "90000", "sz": "2", "startPosition": "0"},
            {"coin": "BTC", "time": ts + 500, "tid": "10", "side": "A", "px": "90100", "sz": "2", "startPosition": "2"},
        ])
        self.assertIn("开仓并平仓", rt_title)

        # Flip +2 -> -1
        flip_title, _ = batch_markdown([
            {"coin": "ETH", "time": ts, "tid": "30", "side": "A", "px": "3000", "sz": "2", "startPosition": "2"},
            {"coin": "ETH", "time": ts + 100, "tid": "25", "side": "A", "px": "3000", "sz": "1", "startPosition": "0"},
        ])
        self.assertIn("反手：平多开空", flip_title)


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
            "coin": "@182",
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

    def test_perp_fills_wait_and_merge_across_position_directions(self):
        address = "0x" + "4" * 40
        save_wallet(self.db, address, "批量测试", True, "")
        set_wallet_notify(self.db, address, True)
        set_dingtalk_setting(self.db, "webhook", "https://oapi.dingtalk.com/robot/send?access_token=test")
        base = {
            "coin": "BTC", "time": int(time.time() * 1000), "side": "B",
            "px": "90000", "sz": "1", "startPosition": "-1",
        }
        first = dict(base, tid="first", oid="10")
        second = dict(base, tid="second", oid="11", time=base["time"] + 1000, startPosition="0")
        self.assertTrue(save_fill(self.db, address, "", first, notify=True))
        self.assertTrue(save_fill(self.db, address, "", second, notify=True))
        self.assertIsNone(next_notification(self.db))
        with connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notification_outbox").fetchone()[0], 0)
            batches = db.execute("SELECT direction,payloads FROM notification_batches").fetchall()
            self.assertEqual(len(batches), 1)
            self.assertEqual(batches[0]["direction"], "MIXED")
            self.assertEqual(len(__import__("json").loads(batches[0]["payloads"])), 2)
            db.execute("UPDATE notification_batches SET updated_at=?", (time.time() - 11,))
        job = next_notification(self.db)
        self.assertEqual(job["kind"], "batch")
        finish_notification(self.db, job["id"], kind=job["kind"])
        self.assertIsNone(next_notification(self.db))

    def test_single_perp_fill_is_sent_after_batching_window(self):
        address = "0x" + "6" * 40
        save_wallet(self.db, address, "单笔测试", True, "")
        set_wallet_notify(self.db, address, True)
        set_dingtalk_setting(self.db, "webhook", "https://oapi.dingtalk.com/robot/send?access_token=test")
        fill = {
            "coin": "BTC", "time": int(time.time() * 1000), "tid": "single",
            "side": "B", "px": "90000", "sz": "0.1", "startPosition": "0",
        }
        save_fill(self.db, address, "", fill, notify=True)
        self.assertIsNone(next_notification(self.db))
        with connect(self.db) as db:
            db.execute("UPDATE notification_batches SET updated_at=?", (time.time() - 11,))
        job = next_notification(self.db)
        self.assertEqual(job["kind"], "batch")
        self.assertEqual(len(__import__("json").loads(job["payloads"])), 1)
        finish_notification(self.db, job["id"], kind=job["kind"])
        self.assertIsNone(next_notification(self.db))


class MarketTypeStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "market-types.db")
        init_db(self.db)
        self.address = "0x" + "5" * 40

    def tearDown(self):
        self.tmp.cleanup()

    def test_fill_market_types_are_distinguished(self):
        spot = {"coin": "@182", "time": 1000, "tid": "s1", "side": "B", "px": "3600", "sz": "0.1"}
        native = {"coin": "BTC", "time": 1001, "tid": "p1", "side": "B", "px": "90000", "sz": "0.01"}
        hip3 = {"coin": "xyz:SOXL", "time": 1002, "tid": "h1", "side": "B", "px": "35", "sz": "1"}
        save_fill(self.db, self.address, "", spot)
        save_fill(self.db, self.address, "", native)
        save_fill(self.db, self.address, "xyz", hip3)
        with connect(self.db) as db:
            rows = db.execute("SELECT coin,market_type FROM fills ORDER BY time_ms").fetchall()
        self.assertEqual([(r["coin"], r["market_type"]) for r in rows], [
            ("@182", "SPOT"), ("BTC", "PERP"), ("xyz:SOXL", "HIP3_PERP")
        ])

    def test_spot_balance_snapshots_preserve_zero_rows(self):
        save_spot_snapshot(self.db, self.address, {"balances": [
            {"coin": "XAUT0", "token": 297, "total": "1.25", "hold": "0", "entryNtl": "4500"}
        ]}, 1000)
        save_spot_snapshot(self.db, self.address, {"balances": []}, 2000)
        with connect(self.db) as db:
            row = db.execute("SELECT total,time_ms FROM spot_snapshots ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(float(row["total"]), 0.0)
        self.assertEqual(int(row["time_ms"]), 2000)


if __name__ == "__main__":
    unittest.main()
