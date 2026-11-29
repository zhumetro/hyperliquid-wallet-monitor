from __future__ import annotations

import csv
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import requests
import websocket

from db import (
    finish_notification,
    get_cursor,
    get_dingtalk_settings,
    get_status,
    init_db,
    insert_wallet_if_missing,
    list_wallets,
    next_notification,
    rebuild_trade_cycles,
    save_fills,
    save_ledgers,
    save_snapshot,
    save_spot_markets,
    save_spot_snapshot,
    set_status,
    update_cursor,
)
from dingtalk import batch_markdown, fill_markdown, redact_secret, send_markdown

ROOT = Path(__file__).resolve().parent
CFG = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
DB_PATH = os.environ.get('HL_DB_PATH', '').strip() or str(ROOT / CFG.get('database_path', 'data/monitor.db'))
API_URL = CFG.get('api_url', 'https://api.hyperliquid.xyz/info')
WS_URL = CFG.get('ws_url', 'wss://api.hyperliquid.xyz/ws')
FILL_OVERLAP_MS = 60_000
WS_IDLE_TIMEOUT_SECONDS = 90.0
SPOT_META_REFRESH_SECONDS = 6 * 3600
SPOT_META_RETRY_SECONDS = 300

(ROOT / 'logs').mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(ROOT / 'logs' / 'collector.log', maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf-8'),
    ],
)
log = logging.getLogger('hl-monitor')

_WS_DIRTY_LOCK = threading.Lock()
_WS_DIRTY_WALLETS: set[str] = set()


def _mark_ws_dirty(address: str) -> None:
    with _WS_DIRTY_LOCK:
        _WS_DIRTY_WALLETS.add(address.lower())


def _pop_ws_dirty(address: str) -> bool:
    with _WS_DIRTY_LOCK:
        addr = address.lower()
        if addr in _WS_DIRTY_WALLETS:
            _WS_DIRTY_WALLETS.discard(addr)
            return True
        return False


class Client:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({'Content-Type': 'application/json', 'User-Agent': 'HL-Wallet-Monitor/2.0'})

    def info(self, payload: dict[str, Any]):
        for i in range(5):
            try:
                r = self.s.post(API_URL, json=payload, timeout=int(CFG.get('request_timeout_seconds', 20)))
                if r.status_code == 429:
                    time.sleep(min(30, 2 ** i))
                    continue
                r.raise_for_status()
                return r.json()
            except Exception:
                if i == 4:
                    raise
                time.sleep(min(20, 2 ** i))

    def fills(self, address: str, start: int) -> list[dict[str, Any]]:
        end = int(time.time() * 1000)
        cursor = max(0, int(start))
        result: list[dict[str, Any]] = []
        pages = 0
        while cursor <= end and pages < 20:
            pages += 1
            data = self.info({'type': 'userFillsByTime', 'user': address, 'startTime': cursor, 'endTime': end})
            if not isinstance(data, list) or not data:
                break
            result.extend(data)
            if len(data) < 2000:
                break
            max_t = max(int(x.get('time', 0) or 0) for x in data)
            # Keep same-millisecond fills at page boundary by advancing to max_t (DB UNIQUE deduplicates);
            # only add +1 if the entire 2000-fill page fell on the exact same millisecond.
            nxt = max_t if max_t > cursor else max_t + 1
            if nxt <= cursor:
                break
            cursor = nxt
        return result

    def state(self, address: str, dex: str) -> dict[str, Any]:
        p: dict[str, Any] = {'type': 'clearinghouseState', 'user': address}
        if dex:
            p['dex'] = dex
        d = self.info(p)
        return d if isinstance(d, dict) else {}

    def dexes(self) -> list[str]:
        d = self.info({'type': 'perpDexs'})
        return (
            list(dict.fromkeys([''] + [str(x['name']) for x in d if isinstance(x, dict) and x.get('name')]))
            if isinstance(d, list)
            else ['']
        )

    def spot_state(self, address: str) -> dict[str, Any]:
        d = self.info({'type': 'spotClearinghouseState', 'user': address})
        return d if isinstance(d, dict) else {}

    def spot_meta(self) -> dict[str, Any]:
        d = self.info({'type': 'spotMeta'})
        return d if isinstance(d, dict) else {}

    def ledger(self, address: str, start: int) -> list[dict[str, Any]]:
        end = int(time.time() * 1000)
        cursor = max(0, int(start))
        result: list[dict[str, Any]] = []
        pages = 0
        while cursor <= end and pages < 20:
            pages += 1
            data = self.info({'type': 'userNonFundingLedgerUpdates', 'user': address, 'startTime': cursor, 'endTime': end})
            if not isinstance(data, list) or not data:
                break
            result.extend(data)
            if len(data) < 2000:
                break
            max_t = max(int(x.get('time', 0) or 0) for x in data)
            nxt = max_t if max_t > cursor else max_t + 1
            if nxt <= cursor:
                break
            cursor = nxt
        return result


def seed_csv_once(db_path: str | None = None, csv_path: Path | None = None):
    target_db = db_path or DB_PATH
    p = csv_path or (ROOT / CFG.get('wallets_csv', 'wallets.csv'))
    if p.exists():
        with p.open('r', encoding='utf-8-sig', newline='') as f:
            for r in csv.DictReader(f):
                a = (r.get('address') or '').strip().lower()
                if len(a) == 42 and a.startswith('0x'):
                    insert_wallet_if_missing(
                        target_db,
                        a,
                        r.get('label', ''),
                        str(r.get('enabled', 'true')).lower() not in ('false', '0', 'no'),
                        r.get('notes', ''),
                    )


def persist_fills(address: str, fills: list[dict[str, Any]], db_path: str | None = None) -> tuple[int, int, int]:
    return save_fills(db_path or DB_PATH, address, fills, notify=True)


def refresh_spot_meta(client: Client, db_path: str | None = None) -> bool:
    target_db = db_path or DB_PATH
    try:
        spot_meta = client.spot_meta()
        save_spot_markets(target_db, spot_meta.get('universe', []) or [])
        set_status(target_db, 'spot_metadata_error', '')
        return True
    except Exception as e:
        log.exception('Spot metadata collection failed: %s', e)
        set_status(target_db, 'spot_metadata_error', str(e)[:500])
        return False


def collect_wallet_once(
    client: Client,
    address: str,
    dexes: list[str],
    lookback: int,
    snap_iv: int,
    ledger_iv: int,
    db_path: str | None = None,
) -> tuple[int, int]:
    target_db = db_path or DB_PATH
    a = address.lower()
    set_status(target_db, f'wallet:{a}:poll_started_utc', datetime.now(timezone.utc).isoformat())
    now = int(time.time() * 1000)
    cur = get_cursor(target_db, a, '__ALL_FILLS__')
    start = max(0, cur['last_fill_time_ms'] - FILL_OVERLAP_MS) if cur['last_fill_time_ms'] else now - lookback
    got, inserted, max_fill = persist_fills(a, client.fills(a, start), db_path=target_db)
    next_fill_cursor = max(cur['last_fill_time_ms'], max_fill if got else max(0, now - FILL_OVERLAP_MS))
    update_cursor(target_db, a, '__ALL_FILLS__', last_fill_time_ms=next_fill_cursor)

    ws_dirty = _pop_ws_dirty(a)
    force_snap = bool(inserted) or ws_dirty

    for dex in dexes:
        dc = get_cursor(target_db, a, dex)
        if force_snap or now - dc['last_snapshot_ms'] >= snap_iv:
            state = client.state(a, dex)
            if state:
                save_snapshot(target_db, a, dex, state, now)
                update_cursor(target_db, a, dex, last_snapshot_ms=now)

    sc = get_cursor(target_db, a, '__SPOT__')
    if force_snap or now - sc['last_snapshot_ms'] >= snap_iv:
        spot = client.spot_state(a)
        if spot:
            save_spot_snapshot(target_db, a, spot, now)
            update_cursor(target_db, a, '__SPOT__', last_snapshot_ms=now)

    lc = get_cursor(target_db, a, '')
    if now - lc['last_ledger_poll_ms'] >= ledger_iv:
        ls = max(0, lc['last_ledger_poll_ms'] - FILL_OVERLAP_MS) if lc['last_ledger_poll_ms'] else now - lookback
        save_ledgers(target_db, a, client.ledger(a, ls))
        update_cursor(target_db, a, '', last_ledger_poll_ms=now)

    if inserted:
        rebuild_trade_cycles(target_db, a)

    set_status(target_db, f'wallet:{a}:last_success_utc', datetime.now(timezone.utc).isoformat())
    set_status(target_db, f'wallet:{a}:last_error', '')
    set_status(target_db, f'wallet:{a}:last_fill_count', got)
    set_status(target_db, f'wallet:{a}:inserted_fill_count', inserted)
    return got, inserted


def collect_round(
    client: Client,
    wallets: list[dict[str, Any]],
    lookback: int,
    snap_iv: int,
    ledger_iv: int,
    db_path: str | None = None,
) -> list[str]:
    """Run one collection cycle across all enabled wallets with per-wallet fault isolation."""
    target_db = db_path or DB_PATH
    dexes = client.dexes() if CFG.get('monitor_all_perp_dexes', True) else ['']
    errors: list[str] = []
    succeeded = 0
    for w in wallets:
        a = w['address'].lower()
        try:
            collect_wallet_once(client, a, dexes, lookback, snap_iv, ledger_iv, db_path=target_db)
            succeeded += 1
        except Exception as wallet_error:
            safe_err = redact_secret(str(wallet_error))[:500]
            log.warning('Wallet %s collection failed: %s', a, safe_err)
            set_status(target_db, f'wallet:{a}:last_error', safe_err)
            set_status(target_db, f'wallet:{a}:last_failed_utc', datetime.now(timezone.utc).isoformat())
            errors.append(f'{a[:10]}: {safe_err}')
    if succeeded > 0 or not wallets:
        set_status(target_db, 'last_success_utc', datetime.now(timezone.utc).isoformat())
    if errors:
        set_status(target_db, 'last_error', '; '.join(errors)[:500])
    else:
        set_status(target_db, 'last_error', '')
    return errors


def _notification_markdown(job: dict) -> tuple[str, str]:
    if job.get('kind') == 'batch':
        fills = json.loads(job['payloads'])
        return fill_markdown(fills[0]) if len(fills) == 1 else batch_markdown(fills)
    return fill_markdown(json.loads(job['payload']))


class DingTalkNotificationWorker(threading.Thread):
    def __init__(self, db_path: str | None = None):
        super().__init__(daemon=True)
        self.db_path = db_path or DB_PATH
        self.stop_event = threading.Event()

    def stop(self):
        self.stop_event.set()

    def run(self):
        while not self.stop_event.is_set():
            job = None
            try:
                settings = get_dingtalk_settings(self.db_path)
                webhook = settings.get('webhook', '')
                secret = settings.get('secret', '')
                job = next_notification(self.db_path) if webhook else None
                if not job:
                    self.stop_event.wait(2)
                    continue
                title, markdown = _notification_markdown(job)
                send_markdown(webhook, secret, title, markdown)
                finish_notification(self.db_path, job['id'], kind=job.get('kind', 'fill'))
                set_status(self.db_path, 'dingtalk_last_success_utc', datetime.now(timezone.utc).isoformat())
                set_status(self.db_path, 'dingtalk_last_error', '')
            except Exception as e:
                safe_err = redact_secret(str(e))
                log.warning('DingTalk notification failed: %s', safe_err)
                try:
                    if job:
                        finish_notification(self.db_path, job['id'], safe_err, kind=job.get('kind', 'fill'))
                    set_status(self.db_path, 'dingtalk_last_error', safe_err[:500])
                except Exception:
                    log.exception('Could not update DingTalk notification status')
                self.stop_event.wait(5)


class UserFillsSocket(threading.Thread):
    def __init__(self, db_path: str | None = None):
        super().__init__(daemon=True)
        self.db_path = db_path or DB_PATH
        self.stop_event = threading.Event()
        self.ws = None
        self.reconnect_count = int(get_status(self.db_path).get('websocket_reconnect_count', 0) or 0)

    def stop(self):
        self.stop_event.set()
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass

    def run(self):
        while not self.stop_event.is_set():
            addresses = [w['address'] for w in list_wallets(self.db_path, True)[:10]]
            set_status(self.db_path, 'websocket_wallets', len(addresses))
            if not addresses:
                set_status(self.db_path, 'websocket_status', 'Waiting for enabled wallets')
                self.stop_event.wait(10)
                continue
            try:
                self.ws = websocket.create_connection(WS_URL, timeout=20, enable_multithread=True)
                set_status(self.db_path, 'websocket_last_connected_utc', datetime.now(timezone.utc).isoformat())
                for a in addresses:
                    self.ws.send(json.dumps({'method': 'subscribe', 'subscription': {'type': 'userFills', 'user': a}}))
                set_status(self.db_path, 'websocket_status', 'Connected')
                self.ws.settimeout(5)
                last_ping = time.monotonic()
                last_rx = time.monotonic()
                while not self.stop_event.is_set():
                    if [w['address'] for w in list_wallets(self.db_path, True)[:10]] != addresses:
                        break
                    now_mono = time.monotonic()
                    if now_mono - last_ping >= 25:
                        self.ws.send(json.dumps({'method': 'ping'}))
                        last_ping = now_mono
                    if now_mono - last_rx >= WS_IDLE_TIMEOUT_SECONDS:
                        raise TimeoutError(f'WebSocket heartbeat timeout ({int(WS_IDLE_TIMEOUT_SECONDS)}s without messages/pong)')
                    try:
                        raw = self.ws.recv()
                    except websocket.WebSocketTimeoutException:
                        continue
                    if not raw:
                        break
                    last_rx = time.monotonic()
                    set_status(self.db_path, 'websocket_last_any_message_utc', datetime.now(timezone.utc).isoformat())
                    msg = json.loads(raw)
                    data = msg.get('data')
                    if msg.get('channel') == 'userFills' and isinstance(data, dict):
                        a = str(data.get('user', '')).lower()
                        if a in addresses:
                            _, n, _ = persist_fills(a, data.get('fills', []) or [], db_path=self.db_path)
                            if n:
                                _mark_ws_dirty(a)
                                rebuild_trade_cycles(self.db_path, a)
                            set_status(self.db_path, 'websocket_last_message_utc', datetime.now(timezone.utc).isoformat())
            except Exception as e:
                self.reconnect_count += 1
                safe_err = redact_secret(str(e))[:500]
                set_status(self.db_path, 'websocket_reconnect_count', self.reconnect_count)
                set_status(self.db_path, 'websocket_last_disconnect_reason', safe_err)
                log.warning('WebSocket reconnect: %s', safe_err)
                set_status(self.db_path, 'websocket_status', f'Reconnecting: {safe_err}')
            finally:
                try:
                    if self.ws:
                        self.ws.close()
                except Exception:
                    pass
                self.ws = None
            self.stop_event.wait(3)


def run(stop_event: threading.Event | None = None):
    (ROOT / 'logs').mkdir(exist_ok=True)
    init_db(DB_PATH)
    seed_csv_once(DB_PATH)
    client = Client()
    notifier = DingTalkNotificationWorker(DB_PATH)
    notifier.start()
    ws = UserFillsSocket(DB_PATH)
    ws.start()
    diagnostics = None
    try:
        from diagnostics_api import DiagnosticsServer
        diagnostics = DiagnosticsServer(DB_PATH, ROOT / 'logs')
        diagnostics.start()
        if diagnostics.enabled:
            log.info('Read-only diagnostics API listening on loopback')
    except Exception:
        log.exception('Optional diagnostics API could not start; collector continues')

    spot_meta_ok = refresh_spot_meta(client, DB_PATH)
    last_spot_meta_mono = time.monotonic()

    lookback = int(CFG.get('initial_history_days', 30)) * 86400000
    poll = int(CFG.get('poll_interval_seconds', 60)) * 1000
    snap_iv = int(CFG.get('snapshot_interval_seconds', 300)) * 1000
    ledger_iv = int(CFG.get('ledger_interval_seconds', 600)) * 1000
    try:
        while not (stop_event and stop_event.is_set()):
            started = time.time()
            wallets = list_wallets(DB_PATH, True)
            set_status(DB_PATH, 'collector_status', 'Running')
            set_status(DB_PATH, 'enabled_wallet_count', len(wallets))
            try:
                spot_iv = SPOT_META_REFRESH_SECONDS if spot_meta_ok else SPOT_META_RETRY_SECONDS
                if time.monotonic() - last_spot_meta_mono >= spot_iv:
                    spot_meta_ok = refresh_spot_meta(client, DB_PATH)
                    last_spot_meta_mono = time.monotonic()
                collect_round(client, wallets, lookback, snap_iv, ledger_iv, db_path=DB_PATH)
            except Exception as e:
                log.exception('Collection cycle failed')
                set_status(DB_PATH, 'last_error', redact_secret(str(e))[:500])
            sleep_sec = max(2.0, poll / 1000.0 - (time.time() - started))
            if stop_event:
                stop_event.wait(sleep_sec)
            else:
                time.sleep(sleep_sec)
    except KeyboardInterrupt:
        log.info('Stopped')
    finally:
        ws.stop()
        notifier.stop()
        if diagnostics:
            diagnostics.stop()
        set_status(DB_PATH, 'collector_status', 'Stopped')


if __name__ == '__main__':
    run()
