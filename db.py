from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_REBUILD_LOCK = threading.RLock()
_ALLOWED_CURSOR_COLS = frozenset({'last_fill_time_ms', 'last_ledger_poll_ms', 'last_snapshot_ms'})
EPS = 1e-10
GAP_EPS = 1e-8


class _ClosingConnection(sqlite3.Connection):
    """Commit/rollback and close the SQLite connection when leaving a with-block."""

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


def connect(db_path: str) -> sqlite3.Connection:
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p, timeout=30, factory=_ClosingConnection)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    c.execute('PRAGMA synchronous=NORMAL')
    c.execute('PRAGMA busy_timeout=30000')
    return c


def _num(v: Any) -> float | None:
    try:
        return float(v) if v not in (None, '') else None
    except (TypeError, ValueError):
        return None


def _market_type(coin: str, dex: str) -> str:
    # '@' = spot pair index, '/' = spot pair name, '#' = HIP-4 outcome market (fully collateralized spot-like)
    if coin.startswith(('@', '#')) or '/' in coin:
        return 'SPOT'
    return 'HIP3_PERP' if dex else 'PERP'


def init_db(db_path: str):
    with connect(db_path) as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS wallets(address TEXT PRIMARY KEY,label TEXT NOT NULL DEFAULT '',enabled INTEGER NOT NULL DEFAULT 1,notes TEXT NOT NULL DEFAULT '',added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,notify_enabled INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS fills(id INTEGER PRIMARY KEY AUTOINCREMENT,address TEXT NOT NULL,dex TEXT NOT NULL DEFAULT '',coin TEXT NOT NULL,time_ms INTEGER NOT NULL,tid TEXT NOT NULL DEFAULT '',hash TEXT NOT NULL DEFAULT '',oid TEXT NOT NULL DEFAULT '',side TEXT,dir TEXT,px REAL,sz REAL,start_position REAL,closed_pnl REAL,fee REAL,fee_token TEXT,crossed INTEGER,raw_json TEXT NOT NULL,market_type TEXT NOT NULL DEFAULT 'PERP',UNIQUE(address,dex,coin,time_ms,tid,oid,px,sz,side));
        CREATE INDEX IF NOT EXISTS idx_fills_wallet_time ON fills(address,time_ms);
        CREATE INDEX IF NOT EXISTS idx_fills_wallet_market_time ON fills(address,market_type,time_ms);
        CREATE INDEX IF NOT EXISTS idx_fills_wallet_dex_coin_time ON fills(address,dex,coin,time_ms);
        CREATE TABLE IF NOT EXISTS spot_snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT,address TEXT NOT NULL,time_ms INTEGER NOT NULL,coin TEXT NOT NULL,token_index INTEGER,total REAL,hold REAL,entry_ntl REAL,raw_json TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_spot_snapshots_wallet_coin_time ON spot_snapshots(address,coin,time_ms);
        CREATE TABLE IF NOT EXISTS spot_markets(pair_index INTEGER PRIMARY KEY,name TEXT NOT NULL,base_coin TEXT NOT NULL,quote_coin TEXT NOT NULL,raw_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT,address TEXT NOT NULL,dex TEXT NOT NULL DEFAULT '',time_ms INTEGER NOT NULL,account_value REAL,total_ntl_pos REAL,total_margin_used REAL,withdrawable REAL,raw_json TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_snapshots_wallet_time ON snapshots(address,time_ms);
        CREATE INDEX IF NOT EXISTS idx_snapshots_wallet_dex_id ON snapshots(address,dex,id);
        CREATE TABLE IF NOT EXISTS positions(id INTEGER PRIMARY KEY AUTOINCREMENT,address TEXT NOT NULL,dex TEXT NOT NULL DEFAULT '',coin TEXT NOT NULL,time_ms INTEGER NOT NULL,szi REAL,entry_px REAL,position_value REAL,margin_used REAL,leverage_setting REAL,leverage_type TEXT,liquidation_px REAL,return_on_equity REAL,raw_json TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_positions_wallet_coin_time ON positions(address,dex,coin,time_ms);
        CREATE INDEX IF NOT EXISTS idx_positions_wallet_dex_coin_id ON positions(address,dex,coin,id);
        CREATE TABLE IF NOT EXISTS ledger_updates(id INTEGER PRIMARY KEY AUTOINCREMENT,address TEXT NOT NULL,time_ms INTEGER NOT NULL,hash TEXT NOT NULL DEFAULT '',event_type TEXT NOT NULL DEFAULT '',amount REAL,raw_json TEXT NOT NULL,UNIQUE(address,time_ms,hash,event_type));
        CREATE TABLE IF NOT EXISTS cursors(address TEXT NOT NULL,dex TEXT NOT NULL DEFAULT '',last_fill_time_ms INTEGER NOT NULL DEFAULT 0,last_ledger_poll_ms INTEGER NOT NULL DEFAULT 0,last_snapshot_ms INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(address,dex));
        CREATE TABLE IF NOT EXISTS app_status(key TEXT PRIMARY KEY,value TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS dingtalk_settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS notification_outbox(id INTEGER PRIMARY KEY AUTOINCREMENT,fill_id INTEGER NOT NULL UNIQUE,payload TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'PENDING',attempts INTEGER NOT NULL DEFAULT 0,last_error TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,sent_at TEXT,next_retry_at REAL NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_outbox_status_id ON notification_outbox(status,id);
        CREATE TABLE IF NOT EXISTS notification_batches(id INTEGER PRIMARY KEY AUTOINCREMENT,batch_key TEXT NOT NULL UNIQUE,address TEXT NOT NULL,dex TEXT NOT NULL DEFAULT '',coin TEXT NOT NULL,direction TEXT NOT NULL,payloads TEXT NOT NULL,updated_at REAL NOT NULL,status TEXT NOT NULL DEFAULT 'PENDING',attempts INTEGER NOT NULL DEFAULT 0,last_error TEXT NOT NULL DEFAULT '',sent_at TEXT,next_retry_at REAL NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_batches_status_updated ON notification_batches(status,updated_at);
        CREATE TABLE IF NOT EXISTS trade_cycles(id INTEGER PRIMARY KEY AUTOINCREMENT,address TEXT NOT NULL,dex TEXT NOT NULL DEFAULT '',coin TEXT NOT NULL,direction TEXT NOT NULL,start_time_ms INTEGER NOT NULL,end_time_ms INTEGER,avg_entry_px REAL,exit_avg_px REAL,opened_size REAL NOT NULL DEFAULT 0,closed_size REAL NOT NULL DEFAULT 0,realized_pnl REAL NOT NULL DEFAULT 0,fees REAL NOT NULL DEFAULT 0,status TEXT NOT NULL,fill_count INTEGER NOT NULL DEFAULT 0,raw_note TEXT NOT NULL DEFAULT '',start_fill_id INTEGER,end_fill_id INTEGER);
        CREATE INDEX IF NOT EXISTS idx_cycles_wallet_time ON trade_cycles(address,start_time_ms);
        ''')
        cols = {r['name'] for r in c.execute('PRAGMA table_info(wallets)')}
        if 'updated_at' not in cols:
            c.execute('ALTER TABLE wallets ADD COLUMN updated_at TEXT')
            c.execute('UPDATE wallets SET updated_at=CURRENT_TIMESTAMP WHERE updated_at IS NULL')
        if 'notify_enabled' not in cols:
            c.execute('ALTER TABLE wallets ADD COLUMN notify_enabled INTEGER NOT NULL DEFAULT 0')
        fill_cols = {r['name'] for r in c.execute('PRAGMA table_info(fills)')}
        if 'market_type' not in fill_cols:
            c.execute("ALTER TABLE fills ADD COLUMN market_type TEXT NOT NULL DEFAULT 'PERP'")
        cyc_cols = {r['name'] for r in c.execute('PRAGMA table_info(trade_cycles)')}
        if 'start_fill_id' not in cyc_cols:
            c.execute('ALTER TABLE trade_cycles ADD COLUMN start_fill_id INTEGER')
        if 'end_fill_id' not in cyc_cols:
            c.execute('ALTER TABLE trade_cycles ADD COLUMN end_fill_id INTEGER')
        outbox_cols = {r['name'] for r in c.execute('PRAGMA table_info(notification_outbox)')}
        if 'next_retry_at' not in outbox_cols:
            c.execute('ALTER TABLE notification_outbox ADD COLUMN next_retry_at REAL NOT NULL DEFAULT 0')
        batch_cols = {r['name'] for r in c.execute('PRAGMA table_info(notification_batches)')}
        if 'next_retry_at' not in batch_cols:
            c.execute('ALTER TABLE notification_batches ADD COLUMN next_retry_at REAL NOT NULL DEFAULT 0')
        # Only update mismatched rows so repeated init_db() calls never rewrite the whole fills table.
        c.execute("UPDATE fills SET market_type='SPOT' WHERE (coin LIKE '@%' OR coin LIKE '#%' OR coin LIKE '%/%') AND market_type<>'SPOT'")
        c.execute("UPDATE fills SET market_type='HIP3_PERP' WHERE dex<>'' AND coin NOT LIKE '@%' AND coin NOT LIKE '#%' AND coin NOT LIKE '%/%' AND market_type<>'HIP3_PERP'")
        c.execute("UPDATE fills SET market_type='PERP' WHERE dex='' AND coin NOT LIKE '@%' AND coin NOT LIKE '#%' AND coin NOT LIKE '%/%' AND market_type<>'PERP'")
        c.execute("DELETE FROM trade_cycles WHERE EXISTS (SELECT 1 FROM fills f WHERE f.address=trade_cycles.address AND f.dex=trade_cycles.dex AND f.coin=trade_cycles.coin AND f.market_type='SPOT')")
        already_pruned = c.execute(
            "SELECT 1 FROM app_status WHERE key='migration:prune_redundant_tombstones_v1'"
        ).fetchone()
        already_rebuilt = c.execute(
            "SELECT 1 FROM app_status WHERE key='migration:rebuild_trade_cycles_pos_chain_v1'"
        ).fetchone()

    if not already_pruned:
        pos_del, spot_del = prune_redundant_tombstones(db_path, vacuum=True)
        set_status(db_path, 'migration:prune_redundant_tombstones_v1', f'positions={pos_del},spot_snapshots={spot_del}')
    if not already_rebuilt:
        groups_rebuilt = rebuild_trade_cycles(db_path)
        set_status(db_path, 'migration:rebuild_trade_cycles_pos_chain_v1', f'groups={groups_rebuilt}')


def prune_redundant_tombstones(db_path: str, vacuum: bool = False) -> tuple[int, int]:
    """Delete consecutive duplicate synthetic zero-tombstone rows (raw_json='{}') while preserving
    the first zero row after every non-zero state and all real exchange snapshots."""
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        pos_cur = c.execute(
            '''DELETE FROM positions WHERE id IN (
                 SELECT id FROM (
                   SELECT id, szi, raw_json,
                          LAG(szi) OVER (PARTITION BY address, dex, coin ORDER BY time_ms, id) AS prev_szi
                   FROM positions
                 )
                 WHERE raw_json = '{}'
                   AND ABS(COALESCE(szi, 0)) <= ?
                   AND prev_szi IS NOT NULL
                   AND ABS(COALESCE(prev_szi, 0)) <= ?
               )''',
            (EPS, EPS),
        )
        spot_cur = c.execute(
            '''DELETE FROM spot_snapshots WHERE id IN (
                 SELECT id FROM (
                   SELECT id, total, raw_json,
                          LAG(total) OVER (PARTITION BY address, coin ORDER BY time_ms, id) AS prev_total
                   FROM spot_snapshots
                 )
                 WHERE raw_json = '{}'
                   AND ABS(COALESCE(total, 0)) <= ?
                   AND prev_total IS NOT NULL
                   AND ABS(COALESCE(prev_total, 0)) <= ?
               )''',
            (EPS, EPS),
        )
        pos_deleted = max(0, int(pos_cur.rowcount or 0))
        spot_deleted = max(0, int(spot_cur.rowcount or 0))

    if vacuum and (pos_deleted + spot_deleted) > 0:
        conn = sqlite3.connect(Path(db_path), timeout=30, isolation_level=None)
        try:
            conn.execute('PRAGMA busy_timeout=30000')
            conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            conn.execute('VACUUM')
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()
    return pos_deleted, spot_deleted


def set_status(db_path: str, key: str, value: Any):
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute(
            'INSERT INTO app_status(key,value) VALUES(?,?) '
            'ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP',
            (key, str(value)),
        )


def get_status(db_path: str) -> dict[str, str]:
    with connect(db_path) as c:
        return {r['key']: r['value'] for r in c.execute('SELECT key,value FROM app_status')}


def list_wallets(db_path: str, enabled_only: bool = False) -> list[dict]:
    with connect(db_path) as c:
        return [
            dict(r)
            for r in c.execute(
                'SELECT * FROM wallets' + (' WHERE enabled=1' if enabled_only else '') + ' ORDER BY added_at'
            )
        ]


def save_wallet(db_path: str, address: str, label: str = '', enabled: bool = True, notes: str = ''):
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute(
            'INSERT INTO wallets(address,label,enabled,notes) VALUES(?,?,?,?) '
            'ON CONFLICT(address) DO UPDATE SET label=excluded.label,enabled=excluded.enabled,'
            'notes=excluded.notes,updated_at=CURRENT_TIMESTAMP',
            (address.strip().lower(), label, int(enabled), notes),
        )


def insert_wallet_if_missing(db_path: str, address: str, label: str = '', enabled: bool = True, notes: str = '') -> bool:
    """Seed a wallet from CSV without overwriting edits made later in the UI."""
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        cur = c.execute(
            'INSERT OR IGNORE INTO wallets(address,label,enabled,notes) VALUES(?,?,?,?)',
            (address.strip().lower(), label, int(enabled), notes),
        )
        return cur.rowcount > 0


def set_wallet_enabled(db_path: str, address: str, enabled: bool):
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute(
            'UPDATE wallets SET enabled=?,updated_at=CURRENT_TIMESTAMP WHERE address=?',
            (int(enabled), address.lower()),
        )


def set_wallet_notify(db_path: str, address: str, enabled: bool):
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute(
            'UPDATE wallets SET notify_enabled=?,updated_at=CURRENT_TIMESTAMP WHERE address=?',
            (int(enabled), address.lower()),
        )


def set_dingtalk_setting(db_path: str, key: str, value: str):
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        if value:
            c.execute(
                'INSERT INTO dingtalk_settings(key,value) VALUES(?,?) '
                'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (key, str(value)),
            )
        else:
            c.execute('DELETE FROM dingtalk_settings WHERE key=?', (key,))
            if key == 'webhook':
                # Prevent stale pending notifications from replaying if a webhook is re-added later.
                c.execute("UPDATE notification_outbox SET status='CANCELLED' WHERE status='PENDING'")
                c.execute("UPDATE notification_batches SET status='CANCELLED' WHERE status='PENDING'")


def get_dingtalk_settings(db_path: str) -> dict[str, str]:
    with connect(db_path) as c:
        return {r['key']: r['value'] for r in c.execute('SELECT key,value FROM dingtalk_settings')}


def next_notification(db_path: str) -> dict | None:
    now = time.time()
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        r = c.execute(
            "SELECT * FROM notification_outbox WHERE status='PENDING' AND COALESCE(next_retry_at,0)<=? ORDER BY id LIMIT 1",
            (now,),
        ).fetchone()
        if r:
            job = dict(r)
            job['kind'] = 'fill'
            return job
        while True:
            r = c.execute(
                "SELECT * FROM notification_batches WHERE status='PENDING' AND updated_at<=? AND COALESCE(next_retry_at,0)<=? ORDER BY id LIMIT 1",
                (now - 10, now),
            ).fetchone()
            if not r:
                return None
            job = dict(r)
            if not json.loads(job['payloads']):
                c.execute(
                    "UPDATE notification_batches SET status='SENT',sent_at=CURRENT_TIMESTAMP WHERE id=?",
                    (job['id'],),
                )
                continue
            job['kind'] = 'batch'
            return job


def finish_notification(db_path: str, job_id: int, error: str = '', kind: str = 'fill'):
    table = 'notification_batches' if kind == 'batch' else 'notification_outbox'
    now = time.time()
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        if error:
            row = c.execute(f'SELECT attempts FROM {table} WHERE id=?', (int(job_id),)).fetchone()
            attempts = int(row['attempts']) if row else 0
            backoff = min(60.0, 5.0 * (2 ** attempts))
            c.execute(
                f"UPDATE {table} SET attempts=attempts+1,last_error=?,"
                f"status=CASE WHEN attempts>=4 THEN 'FAILED' ELSE 'PENDING' END,"
                f"next_retry_at=CASE WHEN attempts>=4 THEN 0 ELSE ? END WHERE id=?",
                (str(error)[:500], now + backoff, int(job_id)),
            )
        else:
            c.execute(
                f"UPDATE {table} SET status='SENT',sent_at=CURRENT_TIMESTAMP,last_error='',next_retry_at=0 WHERE id=?",
                (int(job_id),),
            )


def _insert_fill_locked(
    c: sqlite3.Connection,
    addr: str,
    dex_val: str,
    f: dict[str, Any],
    notify: bool,
    now_ms: int,
    now_sec: float,
    wallet_row: sqlite3.Row | None,
    has_webhook: bool,
) -> bool:
    coin = str(f.get('coin', ''))
    fill_time_ms = int(f.get('time', f.get('timestamp', 0)) or 0)
    mtype = _market_type(coin, dex_val)
    cur = c.execute(
        'INSERT OR IGNORE INTO fills('
        'address,dex,coin,time_ms,tid,hash,oid,side,dir,px,sz,start_position,closed_pnl,fee,fee_token,crossed,raw_json,market_type'
        ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (
            addr,
            dex_val,
            coin,
            fill_time_ms,
            str(f.get('tid', '')),
            str(f.get('hash', '')),
            str(f.get('oid', '')),
            f.get('side'),
            f.get('dir'),
            _num(f.get('px')),
            _num(f.get('sz')),
            _num(f.get('startPosition')),
            _num(f.get('closedPnl')),
            _num(f.get('fee')),
            f.get('feeToken'),
            int(bool(f.get('crossed', False))),
            json.dumps(f, ensure_ascii=False),
            mtype,
        ),
    )
    inserted = cur.rowcount > 0
    if inserted and notify and fill_time_ms >= now_ms - 180000:
        if wallet_row and wallet_row['notify_enabled'] and has_webhook:
            fill_id = c.execute('SELECT last_insert_rowid()').fetchone()[0]
            payload = dict(f)
            payload.update({'address': addr, 'dex': dex_val, 'wallet_label': wallet_row['label'] or ''})
            if mtype == 'SPOT':
                c.execute(
                    'INSERT OR IGNORE INTO notification_outbox(fill_id,payload) VALUES(?,?)',
                    (int(fill_id), json.dumps(payload, ensure_ascii=False)),
                )
            else:
                before = _num(f.get('startPosition'))
                size = abs(_num(f.get('sz')) or 0.0)
                side = str(f.get('side') or '').upper()
                delta = size if side in ('B', 'BUY') else -size if side in ('A', 'SELL') else 0.0
                after = (before + delta) if before is not None and side in ('B', 'BUY', 'A', 'SELL') else None
                direction = (
                    'LONG' if after is not None and after > EPS
                    else 'SHORT' if after is not None and after < -EPS
                    else 'LONG' if before is not None and before > EPS
                    else 'SHORT' if before is not None and before < -EPS
                    else 'UNKNOWN'
                )
                if before is None or after is None:
                    phase = 'UNKNOWN'
                elif abs(before) < EPS or before * after < 0 or abs(after) > abs(before) + EPS:
                    phase = 'INCREASE'
                else:
                    phase = 'REDUCE'
                dir_key = f'{direction}:{phase}'
                batch = c.execute(
                    "SELECT id,payloads,direction FROM notification_batches "
                    "WHERE address=? AND dex=? AND coin=? AND status='PENDING' AND updated_at>? "
                    "ORDER BY id DESC LIMIT 1",
                    (addr, dex_val, coin, now_sec - 10),
                ).fetchone()
                merged = False
                if batch:
                    items = json.loads(batch['payloads'])
                    last_t = int(items[-1].get('time', items[-1].get('timestamp', 0)) or 0) if items else 0
                    if not last_t or not fill_time_ms or abs(fill_time_ms - last_t) <= 15000:
                        items.append(payload)
                        batch_direction = batch['direction'] if batch['direction'] == dir_key else 'MIXED'
                        c.execute(
                            'UPDATE notification_batches SET payloads=?,direction=?,updated_at=? WHERE id=?',
                            (json.dumps(items, ensure_ascii=False), batch_direction, now_sec, batch['id']),
                        )
                        merged = True
                if not merged:
                    batch_key = '|'.join((addr, dex_val, coin, dir_key, str(fill_id)))
                    c.execute(
                        'INSERT OR IGNORE INTO notification_batches(batch_key,address,dex,coin,direction,payloads,updated_at) '
                        'VALUES(?,?,?,?,?,?,?)',
                        (batch_key, addr, dex_val, coin, dir_key, json.dumps([payload], ensure_ascii=False), now_sec),
                    )
    return inserted


def save_fill(db_path: str, address: str, dex: str, f: dict[str, Any], notify: bool = False) -> bool:
    addr = address.lower()
    dex_val = dex or ''
    now_sec = time.time()
    now_ms = int(now_sec * 1000)
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        wallet_row = None
        has_webhook = False
        if notify:
            wallet_row = c.execute('SELECT label,notify_enabled FROM wallets WHERE address=?', (addr,)).fetchone()
            has_webhook = bool(c.execute("SELECT 1 FROM dingtalk_settings WHERE key='webhook'").fetchone())
        return _insert_fill_locked(c, addr, dex_val, f, notify, now_ms, now_sec, wallet_row, has_webhook)


def save_fills(db_path: str, address: str, fills: list[dict[str, Any]], notify: bool = False) -> tuple[int, int, int]:
    """Persist a batch of fills in a single SQLite write transaction."""
    if not fills:
        return 0, 0, 0
    addr = address.lower()
    now_sec = time.time()
    now_ms = int(now_sec * 1000)
    inserted = 0
    max_time = 0
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        wallet_row = None
        has_webhook = False
        if notify:
            wallet_row = c.execute('SELECT label,notify_enabled FROM wallets WHERE address=?', (addr,)).fetchone()
            has_webhook = bool(c.execute("SELECT 1 FROM dingtalk_settings WHERE key='webhook'").fetchone())
        for f in fills:
            coin = str(f.get('coin', ''))
            dex_val = coin.split(':', 1)[0] if ':' in coin else ''
            if _insert_fill_locked(c, addr, dex_val, f, notify, now_ms, now_sec, wallet_row, has_webhook):
                inserted += 1
            max_time = max(max_time, int(f.get('time', f.get('timestamp', 0)) or 0))
    return len(fills), inserted, max_time


def save_snapshot(db_path: str, address: str, dex: str, state: dict[str, Any], time_ms: int):
    addr = address.lower()
    dex_val = dex or ''
    ms = state.get('marginSummary') or {}
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute(
            'INSERT INTO snapshots(address,dex,time_ms,account_value,total_ntl_pos,total_margin_used,withdrawable,raw_json) '
            'VALUES(?,?,?,?,?,?,?,?)',
            (
                addr,
                dex_val,
                time_ms,
                _num(ms.get('accountValue')),
                _num(ms.get('totalNtlPos')),
                _num(ms.get('totalMarginUsed')),
                _num(state.get('withdrawable')),
                json.dumps(state, ensure_ascii=False),
            ),
        )
        current = state.get('assetPositions', []) or []
        current_coins = {str(x.get('position', x).get('coin', '')) for x in current}
        # Only write a zero tombstone once when a previously non-zero position disappears.
        previous = c.execute(
            'SELECT coin FROM positions '
            'WHERE address=? AND dex=? AND id IN ('
            '  SELECT MAX(id) FROM positions WHERE address=? AND dex=? GROUP BY coin'
            ') AND ABS(COALESCE(szi, 0)) > ?',
            (addr, dex_val, addr, dex_val, EPS),
        ).fetchall()
        for old in previous:
            if old['coin'] not in current_coins:
                c.execute(
                    'INSERT INTO positions(address,dex,coin,time_ms,szi,entry_px,position_value,margin_used,'
                    'leverage_setting,leverage_type,liquidation_px,return_on_equity,raw_json) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (addr, dex_val, old['coin'], time_ms, 0, None, 0, 0, None, None, None, None, '{}'),
                )
        for ap in current:
            p = ap.get('position', ap)
            lev = p.get('leverage') or {}
            c.execute(
                'INSERT INTO positions(address,dex,coin,time_ms,szi,entry_px,position_value,margin_used,'
                'leverage_setting,leverage_type,liquidation_px,return_on_equity,raw_json) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    addr,
                    dex_val,
                    str(p.get('coin', '')),
                    time_ms,
                    _num(p.get('szi')),
                    _num(p.get('entryPx')),
                    _num(p.get('positionValue')),
                    _num(p.get('marginUsed')),
                    _num(lev.get('value')),
                    lev.get('type'),
                    _num(p.get('liquidationPx')),
                    _num(p.get('returnOnEquity')),
                    json.dumps(p, ensure_ascii=False),
                ),
            )


def save_spot_market(db_path: str, pair: dict[str, Any]):
    try:
        idx = int(pair.get('index'))
        tokens = pair.get('tokens') or []
        name = str(pair.get('name') or '')
        with connect(db_path) as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute(
                'INSERT INTO spot_markets(pair_index,name,base_coin,quote_coin,raw_json) VALUES(?,?,?,?,?) '
                'ON CONFLICT(pair_index) DO UPDATE SET name=excluded.name,base_coin=excluded.base_coin,'
                'quote_coin=excluded.quote_coin,raw_json=excluded.raw_json',
                (
                    idx,
                    name,
                    str(tokens[0]) if len(tokens) > 0 else '',
                    str(tokens[1]) if len(tokens) > 1 else '',
                    json.dumps(pair, ensure_ascii=False),
                ),
            )
    except (TypeError, ValueError, IndexError):
        return


def save_spot_markets(db_path: str, pairs: list[dict[str, Any]]) -> int:
    saved = 0
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        for pair in pairs:
            try:
                idx = int(pair.get('index'))
                tokens = pair.get('tokens') or []
                name = str(pair.get('name') or '')
                c.execute(
                    'INSERT INTO spot_markets(pair_index,name,base_coin,quote_coin,raw_json) VALUES(?,?,?,?,?) '
                    'ON CONFLICT(pair_index) DO UPDATE SET name=excluded.name,base_coin=excluded.base_coin,'
                    'quote_coin=excluded.quote_coin,raw_json=excluded.raw_json',
                    (
                        idx,
                        name,
                        str(tokens[0]) if len(tokens) > 0 else '',
                        str(tokens[1]) if len(tokens) > 1 else '',
                        json.dumps(pair, ensure_ascii=False),
                    ),
                )
                saved += 1
            except (TypeError, ValueError, IndexError):
                continue
    return saved


def save_spot_snapshot(db_path: str, address: str, state: dict[str, Any], time_ms: int):
    addr = address.lower()
    balances = state.get('balances', []) or []
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        current = {str(x.get('coin', '')) for x in balances}
        previous = c.execute(
            'SELECT coin FROM spot_snapshots '
            'WHERE address=? AND id IN ('
            '  SELECT MAX(id) FROM spot_snapshots WHERE address=? GROUP BY coin'
            ') AND ABS(COALESCE(total, 0)) > ?',
            (addr, addr, EPS),
        ).fetchall()
        for old in previous:
            if old['coin'] not in current:
                c.execute(
                    'INSERT INTO spot_snapshots(address,time_ms,coin,token_index,total,hold,entry_ntl,raw_json) '
                    'VALUES(?,?,?,?,?,?,?,?)',
                    (addr, time_ms, old['coin'], None, 0, 0, 0, '{}'),
                )
        for b in balances:
            c.execute(
                'INSERT INTO spot_snapshots(address,time_ms,coin,token_index,total,hold,entry_ntl,raw_json) '
                'VALUES(?,?,?,?,?,?,?,?)',
                (
                    addr,
                    time_ms,
                    str(b.get('coin', '')),
                    int(b.get('token', -1)),
                    _num(b.get('total')),
                    _num(b.get('hold')),
                    _num(b.get('entryNtl')),
                    json.dumps(b, ensure_ascii=False),
                ),
            )


def save_ledger(db_path: str, address: str, event: dict[str, Any]):
    d = event.get('delta', event)
    typ = str(d.get('type', 'unknown'))
    amt = _num(d.get('usdc', d.get('amount', d.get('netWithdrawnUsd'))))
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute(
            'INSERT OR IGNORE INTO ledger_updates(address,time_ms,hash,event_type,amount,raw_json) VALUES(?,?,?,?,?,?)',
            (
                address.lower(),
                int(event.get('time', 0) or 0),
                str(event.get('hash', '')),
                typ,
                amt,
                json.dumps(event, ensure_ascii=False),
            ),
        )


def save_ledgers(db_path: str, address: str, events: list[dict[str, Any]]) -> int:
    if not events:
        return 0
    addr = address.lower()
    inserted = 0
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        for event in events:
            d = event.get('delta', event)
            typ = str(d.get('type', 'unknown'))
            amt = _num(d.get('usdc', d.get('amount', d.get('netWithdrawnUsd'))))
            cur = c.execute(
                'INSERT OR IGNORE INTO ledger_updates(address,time_ms,hash,event_type,amount,raw_json) VALUES(?,?,?,?,?,?)',
                (
                    addr,
                    int(event.get('time', 0) or 0),
                    str(event.get('hash', '')),
                    typ,
                    amt,
                    json.dumps(event, ensure_ascii=False),
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
    return inserted


def get_cursor(db_path: str, address: str, dex: str) -> dict[str, int]:
    with connect(db_path) as c:
        r = c.execute('SELECT * FROM cursors WHERE address=? AND dex=?', (address.lower(), dex or '')).fetchone()
        return dict(r) if r else {'last_fill_time_ms': 0, 'last_ledger_poll_ms': 0, 'last_snapshot_ms': 0}


def update_cursor(db_path: str, address: str, dex: str, **values):
    updates = {k: int(v) for k, v in values.items() if k in _ALLOWED_CURSOR_COLS}
    if not updates:
        return
    addr = address.lower()
    dex_val = dex or ''
    with connect(db_path) as c:
        c.execute('BEGIN IMMEDIATE')
        set_sql = ','.join(f'{col}=excluded.{col}' for col in updates)
        c.execute(
            'INSERT INTO cursors(address,dex,last_fill_time_ms,last_ledger_poll_ms,last_snapshot_ms) '
            f'VALUES(?,?,?,?,?) ON CONFLICT(address,dex) DO UPDATE SET {set_sql}',
            (
                addr,
                dex_val,
                updates.get('last_fill_time_ms', 0),
                updates.get('last_ledger_poll_ms', 0),
                updates.get('last_snapshot_ms', 0),
            ),
        )


def latest_wallet_equity(db_path: str, address: str) -> dict[str, Any]:
    """Unified-account equity: sum latest perp accountValue across all DEXes + free spot USDC (total - hold)."""
    a = address.lower()
    with connect(db_path) as c:
        snaps = c.execute(
            '''SELECT s.dex, s.time_ms, s.account_value, s.total_ntl_pos
               FROM snapshots s
               WHERE s.address=? AND s.id IN (
                 SELECT MAX(id) FROM snapshots WHERE address=? GROUP BY dex
               )''',
            (a, a),
        ).fetchall()
        spot_usdc = c.execute(
            '''SELECT total, hold, time_ms FROM spot_snapshots
               WHERE address=? AND coin='USDC'
               ORDER BY time_ms DESC, id DESC LIMIT 1''',
            (a,),
        ).fetchone()
    perp_equity = sum((_num(r['account_value']) or 0.0) for r in snaps)
    total_ntl_pos = sum(abs(_num(r['total_ntl_pos']) or 0.0) for r in snaps)
    perp_ms = max((r['time_ms'] for r in snaps if r['time_ms']), default=None)

    spot_usdc_total = (_num(spot_usdc['total']) or 0.0) if spot_usdc else 0.0
    spot_usdc_hold = (_num(spot_usdc['hold']) or 0.0) if spot_usdc else 0.0
    spot_usdc_free = max(0.0, spot_usdc_total - spot_usdc_hold)
    spot_ms = spot_usdc['time_ms'] if spot_usdc else None

    has_any = bool(snaps) or (spot_usdc is not None)
    snapshot_ms = max((t for t in (perp_ms, spot_ms) if t), default=None)
    return {
        'account_value': (perp_equity + spot_usdc_free) if has_any else None,
        'perp_equity': perp_equity if snaps else None,
        'spot_usdc_free': spot_usdc_free if spot_usdc is not None else 0.0,
        'spot_usdc_total': spot_usdc_total if spot_usdc is not None else 0.0,
        'total_ntl_pos': total_ntl_pos if snaps else None,
        'snapshot_ms': snapshot_ms,
    }


def _fill_time_ms(r: Any) -> int:
    if isinstance(r, dict):
        return int(r.get('time_ms', r.get('time', r.get('timestamp', 0))) or 0)
    return int(r['time_ms'] or 0)


def _fill_start_pos(r: Any) -> float | None:
    if isinstance(r, dict):
        v = r['start_position'] if 'start_position' in r else r.get('startPosition')
    else:
        v = r['start_position']
    return _num(v)


def _fill_signed_delta(r: Any) -> float | None:
    side = str((r.get('side') if isinstance(r, dict) else r['side']) or '').upper()
    sz = _num(r.get('sz') if isinstance(r, dict) else r['sz'])
    if sz is None:
        return None
    qty = abs(sz)
    if side in ('B', 'BUY'):
        return qty
    if side in ('A', 'SELL'):
        return -qty
    return None


def order_fills_chronologically(rows: list[Any]) -> list[Any]:
    """Order fills chronologically. Within the same millisecond, chain by start_position -> end_position
    because Hyperliquid tid is a random 50-bit ID (not sequential) and WS/REST insertion ids can interleave."""
    if len(rows) <= 1:
        return list(rows)
    indexed = sorted(enumerate(rows), key=lambda pair: (_fill_time_ms(pair[1]), pair[0]))
    ordered: list[Any] = []
    pos: float | None = None
    n = len(indexed)
    i = 0
    while i < n:
        ts = _fill_time_ms(indexed[i][1])
        j = i + 1
        while j < n and _fill_time_ms(indexed[j][1]) == ts:
            j += 1
        if j - i == 1:
            r = indexed[i][1]
            ordered.append(r)
            sp = _fill_start_pos(r)
            delta = _fill_signed_delta(r)
            if sp is not None and delta is not None:
                pos = sp + delta
            elif pos is not None and delta is not None:
                pos = pos + delta
            i = j
            continue

        remaining = []
        for _, r in indexed[i:j]:
            sp = _fill_start_pos(r)
            delta = _fill_signed_delta(r)
            after = (sp + delta) if (sp is not None and delta is not None) else None
            remaining.append((r, sp, delta, after))

        cur_pos = pos
        while remaining:
            def _continues_chain(idx: int) -> bool:
                af = remaining[idx][3]
                if af is None:
                    return False
                for k, (_, sp2, _, _) in enumerate(remaining):
                    if k != idx and sp2 is not None and abs(sp2 - af) <= GAP_EPS:
                        return True
                return False

            pick_idx: int | None = None
            if cur_pos is not None:
                matches = [
                    k for k, (_, sp, _, _) in enumerate(remaining)
                    if sp is not None and abs(sp - cur_pos) <= GAP_EPS
                ]
                if len(matches) == 1:
                    pick_idx = matches[0]
                elif len(matches) > 1:
                    pick_idx = next((k for k in matches if _continues_chain(k)), matches[0])

            if pick_idx is None:
                heads: list[int] = []
                for k, (_, sp, _, _) in enumerate(remaining):
                    if sp is None:
                        continue
                    out_deg = sum(1 for _, sp2, _, _ in remaining if sp2 is not None and abs(sp2 - sp) <= GAP_EPS)
                    in_deg = sum(1 for _, _, _, af2 in remaining if af2 is not None and abs(af2 - sp) <= GAP_EPS)
                    if out_deg > in_deg:
                        heads.append(k)
                if heads:
                    if cur_pos is None or abs(cur_pos) <= EPS:
                        zero_heads = [k for k in heads if abs(remaining[k][1]) <= EPS]
                        pool = zero_heads if zero_heads else heads
                    else:
                        pool = heads
                    pick_idx = next((k for k in pool if _continues_chain(k)), pool[0])
                else:
                    zeros = [k for k, (_, sp, _, _) in enumerate(remaining) if sp is not None and abs(sp) <= EPS]
                    pool = zeros if zeros else list(range(len(remaining)))
                    pick_idx = next((k for k in pool if _continues_chain(k)), pool[0])

            r, _, delta, after = remaining.pop(pick_idx)
            ordered.append(r)
            if after is not None:
                cur_pos = after
            elif cur_pos is not None and delta is not None:
                cur_pos = cur_pos + delta

        pos = cur_pos
        i = j
    return ordered


def rebuild_trade_cycles(db_path: str, address: str | None = None) -> int:
    """Rebuild position cycles. A non-zero first startPosition is a history continuation, not a known opening."""
    with _REBUILD_LOCK:
        with connect(db_path) as c:
            c.execute('BEGIN IMMEDIATE')
            q = "SELECT DISTINCT address,dex,coin FROM fills WHERE market_type<>'SPOT'" + (' AND address=?' if address else '')
            groups = c.execute(q, (address.lower(),) if address else ()).fetchall()
            for g in groups:
                a, dex, coin = g['address'], g['dex'], g['coin']
                raw_rows = c.execute(
                    "SELECT * FROM fills WHERE address=? AND dex=? AND coin=? AND market_type<>'SPOT' "
                    "ORDER BY time_ms, id",
                    (a, dex, coin),
                ).fetchall()
                rows = order_fills_chronologically(raw_rows)
                c.execute('DELETE FROM trade_cycles WHERE address=? AND dex=? AND coin=?', (a, dex, coin))
                cyc: dict[str, Any] | None = None
                pos = 0.0

                def append_note(target: dict[str, Any], note_text: str):
                    if note_text and note_text not in target['note']:
                        target['note'] = (target['note'] + '；' if target['note'] else '') + note_text

                def finish(end: int | None, end_fill_id: int | None, status: str | None = None):
                    nonlocal cyc
                    if cyc:
                        avg_entry = None if cyc['incomplete'] else (cyc['en'] / cyc['ed'] if cyc['ed'] else None)
                        final_status = status or ('CLOSED' if end is not None else 'OPEN')
                        c.execute(
                            'INSERT INTO trade_cycles('
                            'address,dex,coin,direction,start_time_ms,end_time_ms,avg_entry_px,exit_avg_px,'
                            'opened_size,closed_size,realized_pnl,fees,status,fill_count,raw_note,start_fill_id,end_fill_id'
                            ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                            (
                                a,
                                dex,
                                coin,
                                cyc['direction'],
                                cyc['start'],
                                end,
                                avg_entry,
                                cyc['xn'] / cyc['xd'] if cyc['xd'] else None,
                                cyc['opened'],
                                cyc['closed'],
                                cyc['pnl'],
                                cyc['fees'],
                                final_status,
                                cyc['count'],
                                cyc['note'],
                                cyc['start_fill_id'],
                                end_fill_id,
                            ),
                        )
                        cyc = None

                def new_cycle(
                    direction: str,
                    start: int,
                    start_fill_id: int,
                    entry_px: float | None = None,
                    entry_qty: float = 0.0,
                    note: str = '',
                    incomplete: bool = False,
                ) -> dict[str, Any]:
                    return {
                        'direction': direction,
                        'start': int(start),
                        'start_fill_id': int(start_fill_id),
                        'last_fill_id': int(start_fill_id),
                        'en': (float(entry_px or 0) * entry_qty if not incomplete else 0.0),
                        'ed': (entry_qty if not incomplete else 0.0),
                        'xn': 0.0,
                        'xd': 0.0,
                        'opened': entry_qty if not incomplete else 0.0,
                        'closed': 0.0,
                        'pnl': 0.0,
                        'fees': 0.0,
                        'count': 0,
                        'note': note,
                        'incomplete': incomplete,
                    }

                for r in rows:
                    terminal_fill = False
                    fill_id = int(r['id'])
                    qty = abs(float(r['sz'] or 0))
                    px = float(r['px'] or 0)
                    fee = float(r['fee'] or 0)
                    closed_pnl = float(r['closed_pnl'] or 0)
                    side = (r['side'] or '').upper()
                    delta = qty if side in ('B', 'BUY') else -qty if side in ('A', 'SELL') else 0.0
                    before = float(r['start_position']) if r['start_position'] is not None else pos
                    after = before + delta

                    if cyc is not None:
                        if abs(before) <= EPS:
                            # Missing close fill(s): previous position vanished before a new open from 0.
                            append_note(cyc, '仓位断点：缺失平仓记录，周期在此中断')
                            finish(None, cyc['last_fill_id'], status='BROKEN')
                        elif (cyc['direction'] == 'LONG' and before < -EPS) or (cyc['direction'] == 'SHORT' and before > EPS):
                            # Missing close/flip fill(s): position jumped to the opposite direction.
                            append_note(cyc, '仓位断点：缺失平仓/反手记录，周期在此中断')
                            finish(None, cyc['last_fill_id'], status='BROKEN')
                        elif abs(before - pos) > GAP_EPS:
                            append_note(cyc, '仓位断点：本笔按 startPosition 继续计算')

                    if cyc is None and abs(before) > EPS:
                        cyc = new_cycle(
                            'LONG' if before > 0 else 'SHORT',
                            r['time_ms'],
                            fill_id,
                            note='历史仓位接续：监控开始前已存在仓位；真实开仓时间和初始开仓均价未知。此处时间仅代表首次观测到该仓位变化。',
                            incomplete=True,
                        )
                    if abs(before) <= EPS and abs(after) > EPS:
                        cyc = new_cycle('LONG' if after > 0 else 'SHORT', r['time_ms'], fill_id, px, abs(after))
                    elif abs(before) > EPS and abs(after) > EPS and before * after > 0:
                        if abs(after) > abs(before) + EPS:
                            add = abs(after) - abs(before)
                            if cyc:
                                cyc['en'] += px * add
                                cyc['ed'] += add
                                cyc['opened'] += add
                        elif abs(after) < abs(before) - EPS:
                            close = abs(before) - abs(after)
                            if cyc:
                                cyc['xn'] += px * close
                                cyc['xd'] += close
                                cyc['closed'] += close
                    elif abs(before) > EPS and (abs(after) <= EPS or before * after < 0):
                        close = abs(before)
                        is_flip = abs(after) > EPS
                        close_fee = fee * (close / qty) if (is_flip and qty > EPS) else fee
                        open_fee = fee - close_fee if is_flip else 0.0
                        if cyc:
                            cyc['xn'] += px * close
                            cyc['xd'] += close
                            cyc['closed'] += close
                            cyc['pnl'] += closed_pnl
                            cyc['fees'] += close_fee
                            cyc['count'] += 1
                            cyc['last_fill_id'] = fill_id
                        finish(r['time_ms'], fill_id, status='CLOSED')
                        terminal_fill = True
                        if is_flip:
                            cyc = new_cycle(
                                'LONG' if after > 0 else 'SHORT',
                                r['time_ms'],
                                fill_id,
                                px,
                                abs(after),
                                '反手成交：该周期从本笔成交中反向开仓',
                            )
                            cyc['fees'] += open_fee
                            cyc['count'] += 1
                    if cyc and not terminal_fill:
                        cyc['pnl'] += closed_pnl
                        cyc['fees'] += fee
                        cyc['count'] += 1
                        cyc['last_fill_id'] = fill_id
                    pos = after
                finish(None, None, status='OPEN')
            return len(groups)
