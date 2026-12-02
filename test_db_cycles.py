from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from db import (
    connect,
    finish_notification,
    get_cursor,
    init_db,
    insert_wallet_if_missing,
    latest_wallet_equity,
    list_wallets,
    next_notification,
    prune_redundant_tombstones,
    rebuild_trade_cycles,
    save_fill,
    save_fills,
    save_snapshot,
    save_spot_snapshot,
    save_wallet,
    set_dingtalk_setting,
    set_wallet_notify,
    update_cursor,
)


class DbCoreAndCycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "monitor.db")
        init_db(self.db)
        self.addr = "0x" + "a" * 40
        save_wallet(self.db, self.addr, "测试钱包", True, "")

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_fill_notify_handles_missing_start_position_and_unknown_side(self):
        set_wallet_notify(self.db, self.addr, True)
        set_dingtalk_setting(self.db, "webhook", "https://oapi.dingtalk.com/robot/send?access_token=abc")
        now_ms = int(time.time() * 1000)
        # Missing startPosition previously raised TypeError: '>' not supported between NoneType and float
        self.assertTrue(save_fill(self.db, self.addr, "", {
            "coin": "BTC", "time": now_ms, "tid": "1", "oid": "1",
            "side": "B", "px": "90000", "sz": "0.1",
        }, notify=True))
        self.assertTrue(save_fill(self.db, self.addr, "", {
            "coin": "ETH", "time": now_ms + 1, "tid": "2", "oid": "2",
            "side": "UNKNOWN", "px": "3000", "sz": "1.0", "startPosition": "2.0",
        }, notify=True))
        with connect(self.db) as c:
            batches = c.execute("SELECT coin,direction FROM notification_batches ORDER BY id").fetchall()
        self.assertEqual([(b["coin"], b["direction"]) for b in batches], [
            ("BTC", "UNKNOWN:UNKNOWN"),
            ("ETH", "LONG:UNKNOWN"),
        ])

    def test_tombstones_written_only_once_when_position_or_spot_disappears(self):
        state_open = {
            "marginSummary": {"accountValue": "10000", "totalNtlPos": "5000", "totalMarginUsed": "1000"},
            "withdrawable": "9000",
            "assetPositions": [{"position": {"coin": "BTC", "szi": "0.1", "entryPx": "50000", "positionValue": "5000"}}],
        }
        state_empty = {
            "marginSummary": {"accountValue": "10000", "totalNtlPos": "0", "totalMarginUsed": "0"},
            "withdrawable": "10000",
            "assetPositions": [],
        }
        save_snapshot(self.db, self.addr, "", state_open, 1000)
        save_snapshot(self.db, self.addr, "", state_empty, 2000)
        save_snapshot(self.db, self.addr, "", state_empty, 3000)
        save_snapshot(self.db, self.addr, "", state_empty, 4000)
        with connect(self.db) as c:
            pos_rows = c.execute("SELECT time_ms,szi FROM positions WHERE address=? ORDER BY id", (self.addr,)).fetchall()
        # Only 1 open row + 1 zero tombstone row (never repeated at t=3000, 4000)
        self.assertEqual([(r["time_ms"], float(r["szi"])) for r in pos_rows], [(1000, 0.1), (2000, 0.0)])

        save_spot_snapshot(self.db, self.addr, {"balances": [{"coin": "HYPE", "token": 107, "total": "10", "hold": "0"}]}, 1000)
        save_spot_snapshot(self.db, self.addr, {"balances": []}, 2000)
        save_spot_snapshot(self.db, self.addr, {"balances": []}, 3000)
        with connect(self.db) as c:
            spot_rows = c.execute("SELECT time_ms,total FROM spot_snapshots WHERE address=? ORDER BY id", (self.addr,)).fetchall()
        self.assertEqual([(r["time_ms"], float(r["total"])) for r in spot_rows], [(1000, 10.0), (2000, 0.0)])

    def test_repeated_position_gaps_have_one_note_and_preserve_cycle_totals(self):
        gap_note = "仓位断点：本笔按 startPosition 继续计算"
        for historical in (False, True):
            coin = "xyz:HISTORY" if historical else "xyz:PLTR"
            fills = [
                {"coin": coin, "time": 1000 + i, "tid": str(i + 1), "side": "A",
                 "px": "100", "sz": "1", "startPosition": str(-2 * i - int(historical)),
                 "fee": "0.1", "closedPnl": "0"}
                for i in range(90)
            ]
            save_fills(self.db, self.addr, fills)
            for _ in range(2):  # Rebuilds must produce the same compact note.
                rebuild_trade_cycles(self.db, self.addr)
                with connect(self.db) as c:
                    cycles = c.execute("SELECT * FROM trade_cycles WHERE coin=?", (coin,)).fetchall()
                self.assertEqual(len(cycles), 1)
                cycle = cycles[0]
                self.assertEqual(cycle["raw_note"].count(gap_note), 1)
                self.assertEqual("历史仓位接续" in cycle["raw_note"], historical)
                self.assertEqual(cycle["status"], "OPEN")
                self.assertEqual(cycle["direction"], "SHORT")
                self.assertEqual(cycle["fill_count"], 90)
                self.assertAlmostEqual(cycle["fees"], 9)
                self.assertEqual(cycle["realized_pnl"], 0)
                self.assertEqual(cycle["opened_size"], 90)
                if historical:
                    self.assertIsNone(cycle["avg_entry_px"])
                else:
                    self.assertEqual(cycle["avg_entry_px"], 100)

    def test_update_cursor_is_partial_and_atomic(self):
        update_cursor(self.db, self.addr, "", last_snapshot_ms=1111)
        update_cursor(self.db, self.addr, "", last_ledger_poll_ms=2222)
        cur = get_cursor(self.db, self.addr, "")
        self.assertEqual(cur["last_snapshot_ms"], 1111)
        self.assertEqual(cur["last_ledger_poll_ms"], 2222)
        self.assertEqual(cur["last_fill_time_ms"], 0)

    def test_rebuild_trade_cycles_handles_flip_fee_split_and_same_ms_tid_ordering(self):
        # Insert two same-ms fills intentionally out of insertion order: tid=102 before tid=101
        save_fills(self.db, self.addr, [
            {"coin": "BTC", "time": 1000, "tid": "102", "oid": "1", "side": "B", "px": "102", "sz": "1", "startPosition": "1", "fee": "0.2", "closedPnl": "0"},
            {"coin": "BTC", "time": 1000, "tid": "101", "oid": "1", "side": "B", "px": "100", "sz": "1", "startPosition": "0", "fee": "0.1", "closedPnl": "0"},
            # Flip from +2 LONG to -1 SHORT in one 3-unit SELL with fee=3.0 (2.0 close / 1.0 open)
            {"coin": "BTC", "time": 2000, "tid": "103", "oid": "2", "side": "A", "px": "110", "sz": "3", "startPosition": "2", "fee": "3.0", "closedPnl": "18.0"},
        ])
        rebuild_trade_cycles(self.db, self.addr)
        with connect(self.db) as c:
            cycles = [dict(r) for r in c.execute("SELECT * FROM trade_cycles WHERE address=? ORDER BY id", (self.addr,)).fetchall()]
        self.assertEqual(len(cycles), 2)
        first, second = cycles
        self.assertEqual(first["direction"], "LONG")
        self.assertEqual(first["status"], "CLOSED")
        self.assertEqual(first["fill_count"], 3)
        self.assertAlmostEqual(first["avg_entry_px"], 101.0)
        self.assertAlmostEqual(first["fees"], 2.3)  # 0.1 + 0.2 + 2.0
        self.assertEqual(first["raw_note"], "")  # No bogus breakpoint thanks to tid ordering
        self.assertIsNotNone(first["start_fill_id"])
        self.assertIsNotNone(first["end_fill_id"])

        self.assertEqual(second["direction"], "SHORT")
        self.assertEqual(second["status"], "OPEN")
        self.assertEqual(second["fill_count"], 1)  # Flip fill counted in new cycle
        self.assertAlmostEqual(second["fees"], 1.0)  # Remaining 1/3 fee attributed to new cycle
        self.assertAlmostEqual(second["opened_size"], 1.0)
        self.assertEqual(second["start_fill_id"], first["end_fill_id"])

    def test_same_ms_random_tid_and_scrambled_id_chains_by_position(self):
        # Hyperliquid tid is a random 50-bit integer (not monotonic) and WS/REST can insert out of order.
        # Real short open 0 -> -3 -> -6 -> -10 at t=1000, then full close -10 -> -4 -> 0 at t=2000.
        save_fills(self.db, self.addr, [
            # Scrambled insertion order AND non-monotonic random tids at t=1000
            {"coin": "NEAR", "time": 1000, "tid": "111111111111", "oid": "1", "side": "A", "px": "5.0", "sz": "4", "startPosition": "-6", "fee": "0.4", "closedPnl": "0"},
            {"coin": "NEAR", "time": 1000, "tid": "999999999999", "oid": "1", "side": "A", "px": "5.2", "sz": "3", "startPosition": "0", "fee": "0.3", "closedPnl": "0"},
            {"coin": "NEAR", "time": 1000, "tid": "555555555555", "oid": "1", "side": "A", "px": "5.1", "sz": "3", "startPosition": "-3", "fee": "0.3", "closedPnl": "0"},
            # Scrambled close at t=2000 where final close-to-0 has SMALLER tid than partial close
            {"coin": "NEAR", "time": 2000, "tid": "100000000001", "oid": "2", "side": "B", "px": "4.0", "sz": "4", "startPosition": "-4", "fee": "0.4", "closedPnl": "4.4"},
            {"coin": "NEAR", "time": 2000, "tid": "888888888888", "oid": "2", "side": "B", "px": "4.1", "sz": "6", "startPosition": "-10", "fee": "0.6", "closedPnl": "6.0"},
        ])
        rebuild_trade_cycles(self.db, self.addr)
        with connect(self.db) as c:
            cycles = [dict(r) for r in c.execute("SELECT * FROM trade_cycles WHERE coin='NEAR' ORDER BY id").fetchall()]
        self.assertEqual(len(cycles), 1)
        cyc = cycles[0]
        self.assertEqual(cyc["direction"], "SHORT")
        self.assertEqual(cyc["status"], "CLOSED")
        self.assertEqual(cyc["raw_note"], "")
        self.assertEqual(cyc["fill_count"], 5)
        self.assertAlmostEqual(cyc["opened_size"], 10.0)
        self.assertAlmostEqual(cyc["closed_size"], 10.0)
        self.assertAlmostEqual(cyc["realized_pnl"], 10.4)
        self.assertAlmostEqual(cyc["fees"], 2.0)
        self.assertAlmostEqual(cyc["avg_entry_px"], (5.2 * 3 + 5.1 * 3 + 5.0 * 4) / 10.0)
        self.assertAlmostEqual(cyc["exit_avg_px"], (4.1 * 6 + 4.0 * 4) / 10.0)

    def test_gap_reset_to_zero_and_opposite_direction_preserve_broken_cycle(self):
        # Case A: OPEN LONG (+2) followed by missing close, then new SHORT from 0 -> -3
        save_fills(self.db, self.addr, [
            {"coin": "ETH", "time": 1000, "tid": "1", "side": "B", "px": "3000", "sz": "2", "startPosition": "0", "fee": "1.5", "closedPnl": "0"},
            {"coin": "ETH", "time": 5000, "tid": "2", "side": "A", "px": "3100", "sz": "3", "startPosition": "0", "fee": "2.0", "closedPnl": "0"},
        ])
        # Case B: OPEN LONG (+5) followed by missing close+open, then SHORT add (-4 -> -6)
        save_fills(self.db, self.addr, [
            {"coin": "SOL", "time": 1000, "tid": "3", "side": "B", "px": "100", "sz": "5", "startPosition": "0", "fee": "1.0", "closedPnl": "0"},
            {"coin": "SOL", "time": 5000, "tid": "4", "side": "A", "px": "120", "sz": "2", "startPosition": "-4", "fee": "0.8", "closedPnl": "0"},
        ])
        rebuild_trade_cycles(self.db, self.addr)
        with connect(self.db) as c:
            eth_cycles = [dict(r) for r in c.execute("SELECT * FROM trade_cycles WHERE coin='ETH' ORDER BY id").fetchall()]
            sol_cycles = [dict(r) for r in c.execute("SELECT * FROM trade_cycles WHERE coin='SOL' ORDER BY id").fetchall()]

        self.assertEqual(len(eth_cycles), 2)
        self.assertEqual((eth_cycles[0]["direction"], eth_cycles[0]["status"]), ("LONG", "BROKEN"))
        self.assertAlmostEqual(eth_cycles[0]["fees"], 1.5)
        self.assertIn("缺失平仓记录", eth_cycles[0]["raw_note"])
        self.assertIsNotNone(eth_cycles[0]["end_fill_id"])
        self.assertEqual((eth_cycles[1]["direction"], eth_cycles[1]["status"]), ("SHORT", "OPEN"))
        self.assertAlmostEqual(eth_cycles[1]["opened_size"], 3.0)

        self.assertEqual(len(sol_cycles), 2)
        self.assertEqual((sol_cycles[0]["direction"], sol_cycles[0]["status"]), ("LONG", "BROKEN"))
        self.assertAlmostEqual(sol_cycles[0]["opened_size"], 5.0)
        self.assertIn("缺失平仓/反手记录", sol_cycles[0]["raw_note"])
        self.assertEqual((sol_cycles[1]["direction"], sol_cycles[1]["status"]), ("SHORT", "OPEN"))
        self.assertIsNone(sol_cycles[1]["avg_entry_px"])  # incomplete continuation
        self.assertAlmostEqual(sol_cycles[1]["opened_size"], 2.0)

    def test_hip4_outcome_market_hash_coin_is_spot_and_excluded_from_perp_cycles(self):
        save_fills(self.db, self.addr, [
            {"coin": "#199900", "time": 1000, "tid": "1", "side": "B", "dir": "Buy", "px": "0.76", "sz": "34", "startPosition": "0", "fee": "0", "closedPnl": "0"},
        ])
        rebuild_trade_cycles(self.db, self.addr)
        with connect(self.db) as c:
            mtype = c.execute("SELECT market_type FROM fills WHERE coin='#199900'").fetchone()[0]
            cyc_n = c.execute("SELECT COUNT(*) FROM trade_cycles WHERE coin='#199900'").fetchone()[0]
        self.assertEqual(mtype, "SPOT")
        self.assertEqual(cyc_n, 0)

    def test_latest_wallet_equity_combines_multi_dex_and_free_spot_usdc(self):
        save_snapshot(self.db, self.addr, "", {
            "marginSummary": {"accountValue": "10000", "totalNtlPos": "25000"}, "assetPositions": []
        }, 5000)
        save_snapshot(self.db, self.addr, "xyz", {
            "marginSummary": {"accountValue": "2500", "totalNtlPos": "5000"}, "assetPositions": []
        }, 5000)
        save_spot_snapshot(self.db, self.addr, {
            "balances": [{"coin": "USDC", "token": 0, "total": "4000", "hold": "1500"}]
        }, 5000)
        eq = latest_wallet_equity(self.db, self.addr)
        # 10000 + 2500 + (4000 - 1500) = 15000
        self.assertAlmostEqual(eq["account_value"], 15000.0)
        self.assertAlmostEqual(eq["perp_equity"], 12500.0)
        self.assertAlmostEqual(eq["spot_usdc_free"], 2500.0)
        self.assertAlmostEqual(eq["total_ntl_pos"], 30000.0)

    def test_clearing_webhook_cancels_pending_and_failed_job_does_not_block_next(self):
        set_wallet_notify(self.db, self.addr, True)
        set_dingtalk_setting(self.db, "webhook", "https://oapi.dingtalk.com/robot/send?access_token=abc")
        now_ms = int(time.time() * 1000)
        save_fill(self.db, self.addr, "", {"coin": "@1", "time": now_ms, "tid": "1", "side": "B", "px": "90000", "sz": "0.1", "startPosition": "0"}, notify=True)
        save_fill(self.db, self.addr, "", {"coin": "@2", "time": now_ms + 1, "tid": "2", "side": "B", "px": "3000", "sz": "1", "startPosition": "0"}, notify=True)
        job1 = next_notification(self.db)
        self.assertIsNotNone(job1)
        finish_notification(self.db, job1["id"], error="temporary 500")
        # Job1 is backed off, so job2 should be returned immediately without head-of-line blocking
        job2 = next_notification(self.db)
        self.assertIsNotNone(job2)
        self.assertNotEqual(job1["id"], job2["id"])
        # Clearing webhook cancels remaining pending notifications
        set_dingtalk_setting(self.db, "webhook", "")
        with connect(self.db) as c:
            pending = c.execute("SELECT COUNT(*) FROM notification_outbox WHERE status='PENDING'").fetchone()[0]
        self.assertEqual(pending, 0)

    def test_insert_wallet_if_missing_does_not_overwrite_existing(self):
        save_wallet(self.db, self.addr, "已编辑名称", False, "自定义备注")
        inserted = insert_wallet_if_missing(self.db, self.addr, "旧CSV名称", True, "旧备注")
        self.assertFalse(inserted)
        w = list_wallets(self.db)[0]
        self.assertEqual(w["label"], "已编辑名称")
        self.assertEqual(w["enabled"], 0)
        self.assertEqual(w["notes"], "自定义备注")

    def test_prune_redundant_tombstones_cleans_duplicates_and_preserves_transitions(self):
        # Simulate legacy repeated zero tombstones across open -> close -> dupes -> reopen -> close -> dupes
        with connect(self.db) as c:
            c.executemany(
                "INSERT INTO positions(address,dex,coin,time_ms,szi,raw_json) VALUES(?,?,?,?,?,?)",
                [
                    (self.addr, "", "BTC", 1000, 1.0, '{"coin":"BTC"}'),
                    (self.addr, "", "BTC", 2000, 0.0, "{}"),  # keep (first close)
                    (self.addr, "", "BTC", 3000, 0.0, "{}"),  # delete
                    (self.addr, "", "BTC", 4000, 0.0, "{}"),  # delete
                    (self.addr, "", "BTC", 5000, -2.0, '{"coin":"BTC"}'),
                    (self.addr, "", "BTC", 6000, 0.0, "{}"),  # keep (second close)
                    (self.addr, "", "BTC", 7000, 0.0, "{}"),  # delete
                ],
            )
            c.executemany(
                "INSERT INTO spot_snapshots(address,time_ms,coin,total,hold,entry_ntl,raw_json) VALUES(?,?,?,?,?,?,?)",
                [
                    (self.addr, 1000, "HYPE", 5.0, 0.0, 100.0, '{"coin":"HYPE"}'),
                    (self.addr, 2000, "HYPE", 0.0, 0.0, 0.0, "{}"),  # keep
                    (self.addr, 3000, "HYPE", 0.0, 0.0, 0.0, "{}"),  # delete
                    (self.addr, 4000, "HYPE", 0.0, 0.0, 0.0, '{"coin":"HYPE","total":"0"}'),  # keep (real snapshot)
                    (self.addr, 5000, "HYPE", 0.0, 0.0, 0.0, "{}"),  # delete (redundant after 0)
                ],
            )
            # Clear migration marker so init_db runs the one-time prune migration
            c.execute("DELETE FROM app_status WHERE key='migration:prune_redundant_tombstones_v1'")

        init_db(self.db)
        with connect(self.db) as c:
            pos_kept = [(r["time_ms"], float(r["szi"])) for r in c.execute("SELECT time_ms,szi FROM positions WHERE address=? ORDER BY id", (self.addr,)).fetchall()]
            spot_kept = [(r["time_ms"], float(r["total"]), r["raw_json"]) for r in c.execute("SELECT time_ms,total,raw_json FROM spot_snapshots WHERE address=? ORDER BY id", (self.addr,)).fetchall()]
            marker = c.execute("SELECT value FROM app_status WHERE key='migration:prune_redundant_tombstones_v1'").fetchone()["value"]

        self.assertEqual(pos_kept, [(1000, 1.0), (2000, 0.0), (5000, -2.0), (6000, 0.0)])
        self.assertEqual(spot_kept, [
            (1000, 5.0, '{"coin":"HYPE"}'),
            (2000, 0.0, "{}"),
            (4000, 0.0, '{"coin":"HYPE","total":"0"}'),
        ])
        self.assertEqual(marker, "positions=3,spot_snapshots=2")
        # Running again is a no-op
        self.assertEqual(prune_redundant_tombstones(self.db), (0, 0))


if __name__ == "__main__":
    unittest.main()
