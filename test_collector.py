from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import collector
from db import connect, get_status, init_db, list_wallets, save_wallet
from dingtalk import batch_markdown, mask_webhook, redact_secret


class FakeClient(collector.Client):
    def __init__(self, fail_addr: str = ""):
        self.fail_addr = fail_addr.lower()
        self.polled: list[str] = []

    def dexes(self):
        return [""]

    def fills(self, address, start):
        self.polled.append(address.lower())
        if address.lower() == self.fail_addr:
            raise RuntimeError("boom access_token=secret123")
        return [
            {"coin": "BTC", "time": 1760000000000, "tid": "1", "oid": "1", "side": "B", "px": "90000", "sz": "0.1", "startPosition": "0"}
        ]

    def state(self, address, dex):
        return {"marginSummary": {"accountValue": "10000", "totalNtlPos": "9000", "totalMarginUsed": "1000"}, "withdrawable": "9000", "assetPositions": []}

    def spot_state(self, address):
        return {"balances": [{"coin": "USDC", "token": 0, "total": "500", "hold": "0"}]}

    def ledger(self, address, start):
        return []


class CollectorAndDingTalkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "monitor.db")
        init_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_single_wallet_failure_does_not_abort_remaining_wallets(self):
        w1 = "0x" + "1" * 40
        w2 = "0x" + "2" * 40
        save_wallet(self.db, w1, "bad", True)
        save_wallet(self.db, w2, "good", True)
        client = FakeClient(fail_addr=w1)
        errors = collector.collect_round(client, list_wallets(self.db, True), 86400000, 300000, 600000, db_path=self.db)
        self.assertEqual(len(errors), 1)
        self.assertEqual(client.polled, [w1, w2])
        status = get_status(self.db)
        self.assertIn("last_success_utc", status)
        self.assertIn("[REDACTED]", status[f"wallet:{w1}:last_error"])
        self.assertNotIn("secret123", status[f"wallet:{w1}:last_error"])
        self.assertEqual(status[f"wallet:{w2}:last_error"], "")
        with connect(self.db) as c:
            count_w2 = c.execute("SELECT COUNT(*) FROM fills WHERE address=?", (w2,)).fetchone()[0]
        self.assertEqual(count_w2, 1)

    def test_seed_csv_once_preserves_ui_edits(self):
        w1 = "0x" + "3" * 40
        save_wallet(self.db, w1, "UI修改后", False, "新备注")
        csv_file = Path(self.tmp.name) / "wallets.csv"
        csv_file.write_text(f"address,label,enabled,notes\n{w1},CSV旧名,true,旧备注\n", encoding="utf-8")
        collector.seed_csv_once(db_path=self.db, csv_path=csv_file)
        w = list_wallets(self.db)[0]
        self.assertEqual(w["label"], "UI修改后")
        self.assertEqual(w["enabled"], 0)

    def test_client_fills_pagination_preserves_same_ms_boundary(self):
        pages = [
            [{"time": 1000, "tid": str(i)} for i in range(1999)] + [{"time": 2000, "tid": "2000"}],
            [{"time": 2000, "tid": "2000"}, {"time": 2000, "tid": "2001"}],
        ]
        seen_starts: list[int] = []

        class PagedClient(collector.Client):
            def __init__(self):
                self.idx = 0

            def info(self, payload):
                seen_starts.append(payload["startTime"])
                out = pages[self.idx]
                self.idx += 1
                return out

        res = PagedClient().fills("0x" + "4" * 40, 500)
        # Second page starts at 2000 (not 2001), preserving tid=2001 at time=2000
        self.assertEqual(seen_starts, [500, 2000])
        self.assertEqual(len(res), 2002)

    def test_redact_mask_and_batch_markdown_sorting(self):
        redacted = redact_secret("HTTPError https://oapi.dingtalk.com/robot/send?access_token=tok123456&sign=sig999")
        self.assertNotIn("tok123456", redacted)
        self.assertNotIn("sig999", redacted)
        masked = mask_webhook("https://oapi.dingtalk.com/robot/send?access_token=abcdef1234")
        self.assertIn("****1234", masked)
        self.assertNotIn("abcdef", masked)

        # Out-of-order fills + one zero timestamp should sort properly and avoid 1970
        title, md = batch_markdown([
            {"coin": "BTC", "time": 1760000002000, "tid": "2", "side": "B", "px": "102", "sz": "1", "startPosition": "1", "wallet_label": "大户", "address": "0x" + "a" * 40},
            {"coin": "BTC", "time": 1760000001000, "tid": "1", "side": "B", "px": "100", "sz": "1", "startPosition": "0", "wallet_label": "大户", "address": "0x" + "a" * 40},
            {"coin": "BTC", "time": 0, "tid": "3", "side": "A", "px": "104", "sz": "0.5", "startPosition": "2", "wallet_label": "大户", "address": "0x" + "a" * 40},
        ])
        self.assertIn("3 笔", title)
        self.assertIn("混合方向", md)
        self.assertNotIn("1970-01-01", md)
        self.assertIn("0xaaaaaa", md)

    def test_single_fill_batch_uses_individual_message_template(self):
        payload = {
            "coin": "BTC", "time": 1760000001000, "tid": "1", "side": "B",
            "px": "100", "sz": "1", "startPosition": "0", "wallet_label": "大户",
        }
        title, md = collector._notification_markdown({
            "kind": "batch", "payloads": json.dumps([payload]),
        })
        self.assertIn("开多", title)
        self.assertIn("Hyperliquid 交易提醒", md)
        self.assertNotIn("仓位合并提醒", md)


if __name__ == "__main__":
    unittest.main()
