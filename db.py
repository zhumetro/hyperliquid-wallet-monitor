from __future__ import annotations
import json, sqlite3, time
from pathlib import Path
from typing import Any

def connect(db_path: str):
    p=Path(db_path); p.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(p,timeout=30); c.row_factory=sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL'); c.execute('PRAGMA synchronous=NORMAL'); return c

def init_db(db_path: str):
    with connect(db_path) as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS wallets(address TEXT PRIMARY KEY,label TEXT NOT NULL DEFAULT '',enabled INTEGER NOT NULL DEFAULT 1,notes TEXT NOT NULL DEFAULT '',added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,notify_enabled INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS fills(id INTEGER PRIMARY KEY AUTOINCREMENT,address TEXT NOT NULL,dex TEXT NOT NULL DEFAULT '',coin TEXT NOT NULL,time_ms INTEGER NOT NULL,tid TEXT NOT NULL DEFAULT '',hash TEXT NOT NULL DEFAULT '',oid TEXT NOT NULL DEFAULT '',side TEXT,dir TEXT,px REAL,sz REAL,start_position REAL,closed_pnl REAL,fee REAL,fee_token TEXT,crossed INTEGER,raw_json TEXT NOT NULL,UNIQUE(address,dex,coin,time_ms,tid,oid,px,sz,side));
        CREATE INDEX IF NOT EXISTS idx_fills_wallet_time ON fills(address,time_ms);
        CREATE TABLE IF NOT EXISTS spot_snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT,address TEXT NOT NULL,time_ms INTEGER NOT NULL,coin TEXT NOT NULL,token_index INTEGER,total REAL,hold REAL,entry_ntl REAL,raw_json TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_spot_snapshots_wallet_coin_time ON spot_snapshots(address,coin,time_ms);
        CREATE TABLE IF NOT EXISTS spot_markets(pair_index INTEGER PRIMARY KEY,name TEXT NOT NULL,base_coin TEXT NOT NULL,quote_coin TEXT NOT NULL,raw_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT,address TEXT NOT NULL,dex TEXT NOT NULL DEFAULT '',time_ms INTEGER NOT NULL,account_value REAL,total_ntl_pos REAL,total_margin_used REAL,withdrawable REAL,raw_json TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_snapshots_wallet_time ON snapshots(address,time_ms);
        CREATE TABLE IF NOT EXISTS positions(id INTEGER PRIMARY KEY AUTOINCREMENT,address TEXT NOT NULL,dex TEXT NOT NULL DEFAULT '',coin TEXT NOT NULL,time_ms INTEGER NOT NULL,szi REAL,entry_px REAL,position_value REAL,margin_used REAL,leverage_setting REAL,leverage_type TEXT,liquidation_px REAL,return_on_equity REAL,raw_json TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_positions_wallet_coin_time ON positions(address,dex,coin,time_ms);
        CREATE TABLE IF NOT EXISTS ledger_updates(id INTEGER PRIMARY KEY AUTOINCREMENT,address TEXT NOT NULL,time_ms INTEGER NOT NULL,hash TEXT NOT NULL DEFAULT '',event_type TEXT NOT NULL DEFAULT '',amount REAL,raw_json TEXT NOT NULL,UNIQUE(address,time_ms,hash,event_type));
        CREATE TABLE IF NOT EXISTS cursors(address TEXT NOT NULL,dex TEXT NOT NULL DEFAULT '',last_fill_time_ms INTEGER NOT NULL DEFAULT 0,last_ledger_poll_ms INTEGER NOT NULL DEFAULT 0,last_snapshot_ms INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(address,dex));
        CREATE TABLE IF NOT EXISTS app_status(key TEXT PRIMARY KEY,value TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS dingtalk_settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS notification_outbox(id INTEGER PRIMARY KEY AUTOINCREMENT,fill_id INTEGER NOT NULL UNIQUE,payload TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'PENDING',attempts INTEGER NOT NULL DEFAULT 0,last_error TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,sent_at TEXT);
        CREATE TABLE IF NOT EXISTS notification_batches(id INTEGER PRIMARY KEY AUTOINCREMENT,batch_key TEXT NOT NULL UNIQUE,address TEXT NOT NULL,dex TEXT NOT NULL DEFAULT '',coin TEXT NOT NULL,direction TEXT NOT NULL,payloads TEXT NOT NULL,updated_at REAL NOT NULL,status TEXT NOT NULL DEFAULT 'PENDING',attempts INTEGER NOT NULL DEFAULT 0,last_error TEXT NOT NULL DEFAULT '',sent_at TEXT);
        CREATE TABLE IF NOT EXISTS trade_cycles(id INTEGER PRIMARY KEY AUTOINCREMENT,address TEXT NOT NULL,dex TEXT NOT NULL DEFAULT '',coin TEXT NOT NULL,direction TEXT NOT NULL,start_time_ms INTEGER NOT NULL,end_time_ms INTEGER,avg_entry_px REAL,exit_avg_px REAL,opened_size REAL NOT NULL DEFAULT 0,closed_size REAL NOT NULL DEFAULT 0,realized_pnl REAL NOT NULL DEFAULT 0,fees REAL NOT NULL DEFAULT 0,status TEXT NOT NULL,fill_count INTEGER NOT NULL DEFAULT 0,raw_note TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS idx_cycles_wallet_time ON trade_cycles(address,start_time_ms);
        ''')
        cols={r['name'] for r in c.execute('PRAGMA table_info(wallets)')}
        if 'updated_at' not in cols:
            c.execute('ALTER TABLE wallets ADD COLUMN updated_at TEXT')
            c.execute('UPDATE wallets SET updated_at=CURRENT_TIMESTAMP WHERE updated_at IS NULL')
        if 'notify_enabled' not in cols:
            c.execute('ALTER TABLE wallets ADD COLUMN notify_enabled INTEGER NOT NULL DEFAULT 0')
        fill_cols={r['name'] for r in c.execute('PRAGMA table_info(fills)')}
        if 'market_type' not in fill_cols:
            c.execute("ALTER TABLE fills ADD COLUMN market_type TEXT NOT NULL DEFAULT 'PERP'")
        c.execute("UPDATE fills SET market_type='SPOT' WHERE coin LIKE '@%' OR coin LIKE '%/%'")
        c.execute("UPDATE fills SET market_type='HIP3_PERP' WHERE dex<>'' AND market_type<>'SPOT'")
        c.execute("UPDATE fills SET market_type='PERP' WHERE dex='' AND market_type<>'SPOT'")
        c.execute("DELETE FROM trade_cycles WHERE EXISTS (SELECT 1 FROM fills f WHERE f.address=trade_cycles.address AND f.dex=trade_cycles.dex AND f.coin=trade_cycles.coin AND f.market_type='SPOT')")

def set_status(db_path,key,value):
    with connect(db_path) as c: c.execute('INSERT INTO app_status(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP',(key,str(value)))
def get_status(db_path):
    with connect(db_path) as c: return {r['key']:r['value'] for r in c.execute('SELECT key,value FROM app_status')}
def list_wallets(db_path,enabled_only=False):
    with connect(db_path) as c: return [dict(r) for r in c.execute('SELECT * FROM wallets'+(' WHERE enabled=1' if enabled_only else '')+' ORDER BY added_at')]
def save_wallet(db_path,address,label='',enabled=True,notes=''):
    with connect(db_path) as c: c.execute("INSERT INTO wallets(address,label,enabled,notes) VALUES(?,?,?,?) ON CONFLICT(address) DO UPDATE SET label=excluded.label,enabled=excluded.enabled,notes=excluded.notes,updated_at=CURRENT_TIMESTAMP",(address.strip().lower(),label,int(enabled),notes))
def set_wallet_enabled(db_path,address,enabled):
    with connect(db_path) as c: c.execute('UPDATE wallets SET enabled=?,updated_at=CURRENT_TIMESTAMP WHERE address=?',(int(enabled),address.lower()))
def set_wallet_notify(db_path,address,enabled):
    with connect(db_path) as c: c.execute('UPDATE wallets SET notify_enabled=?,updated_at=CURRENT_TIMESTAMP WHERE address=?',(int(enabled),address.lower()))
def set_dingtalk_setting(db_path,key,value):
    with connect(db_path) as c:
        if value: c.execute('INSERT INTO dingtalk_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,str(value)))
        else: c.execute('DELETE FROM dingtalk_settings WHERE key=?',(key,))
def get_dingtalk_settings(db_path):
    with connect(db_path) as c: return {r['key']:r['value'] for r in c.execute('SELECT key,value FROM dingtalk_settings')}
def next_notification(db_path):
    with connect(db_path) as c:
        r=c.execute("SELECT * FROM notification_outbox WHERE status='PENDING' ORDER BY id LIMIT 1").fetchone()
        if r:
            job=dict(r);job['kind']='fill';return job
        r=c.execute("SELECT * FROM notification_batches WHERE status='PENDING' AND updated_at<=? ORDER BY id LIMIT 1",(time.time()-10,)).fetchone()
        if r:
            job=dict(r)
            if len(json.loads(job['payloads'])) < 2:
                c.execute("UPDATE notification_batches SET status='SENT',sent_at=CURRENT_TIMESTAMP WHERE id=?",(job['id'],))
                return None
            job['kind']='batch';return job
        return None
def finish_notification(db_path,job_id,error='',kind='fill'):
    table='notification_batches' if kind=='batch' else 'notification_outbox'
    with connect(db_path) as c:
        if error: c.execute(f"UPDATE {table} SET attempts=attempts+1,last_error=?,status=CASE WHEN attempts>=4 THEN 'FAILED' ELSE 'PENDING' END WHERE id=?",(str(error)[:500],int(job_id)))
        else: c.execute(f"UPDATE {table} SET status='SENT',sent_at=CURRENT_TIMESTAMP,last_error='' WHERE id=?",(int(job_id),))
def save_fill(db_path,address,dex,f,notify=False):
    def n(v):
        try:return float(v) if v not in (None,'') else None
        except (TypeError,ValueError):return None
    with connect(db_path) as c:
        cur=c.execute('INSERT OR IGNORE INTO fills(address,dex,coin,time_ms,tid,hash,oid,side,dir,px,sz,start_position,closed_pnl,fee,fee_token,crossed,raw_json,market_type) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(address.lower(),dex or '',str(f.get('coin','')),int(f.get('time',f.get('timestamp',0)) or 0),str(f.get('tid','')),str(f.get('hash','')),str(f.get('oid','')),f.get('side'),f.get('dir'),n(f.get('px')),n(f.get('sz')),n(f.get('startPosition')),n(f.get('closedPnl')),n(f.get('fee')),f.get('feeToken'),int(bool(f.get('crossed',False))),json.dumps(f,ensure_ascii=False), 'SPOT' if str(f.get('coin','')).startswith('@') or '/' in str(f.get('coin','')) else ('HIP3_PERP' if dex else 'PERP')))
        inserted=cur.rowcount>0
        if inserted and notify and int(f.get('time',f.get('timestamp',0)) or 0)>=int(__import__('time').time()*1000)-180000:
            wallet=c.execute('SELECT label,notify_enabled FROM wallets WHERE address=?',(address.lower(),)).fetchone()
            if wallet and wallet['notify_enabled'] and c.execute("SELECT 1 FROM dingtalk_settings WHERE key='webhook'").fetchone():
                fill_id=c.execute('SELECT last_insert_rowid()').fetchone()[0]
                payload=dict(f);payload.update({'address':address.lower(),'dex':dex or '', 'wallet_label':wallet['label'] or ''})
                c.execute('INSERT OR IGNORE INTO notification_outbox(fill_id,payload) VALUES(?,?)',(int(fill_id),json.dumps(payload,ensure_ascii=False)))
                if not (str(f.get('coin','')).startswith('@') or '/' in str(f.get('coin',''))):
                    before=n(f.get('startPosition'))
                    size=abs(n(f.get('sz')) or 0)
                    side=str(f.get('side') or '').upper()
                    delta=size if side in ('B','BUY') else -size if side in ('A','SELL') else 0
                    after=(before+delta) if before is not None and side in ('B','BUY','A','SELL') else None
                    direction=('LONG' if after>1e-10 else 'SHORT' if after < -1e-10 else 'LONG' if before and before>0 else 'SHORT' if before and before<0 else 'UNKNOWN')
                    if before is None or after is None:
                        phase='UNKNOWN'
                    elif abs(before)<1e-10 or before*after<0 or abs(after)>abs(before)+1e-10:
                        phase='INCREASE'
                    else:
                        phase='REDUCE'
                    direction=f'{direction}:{phase}'
                    now=time.time()
                    batch=c.execute("SELECT id,payloads FROM notification_batches WHERE address=? AND dex=? AND coin=? AND direction=? AND status='PENDING' AND updated_at>? ORDER BY id DESC LIMIT 1",(address.lower(),dex or '',str(f.get('coin','')),direction,now-10)).fetchone()
                    if batch:
                        items=json.loads(batch['payloads']);items.append(payload)
                        c.execute("UPDATE notification_batches SET payloads=?,updated_at=? WHERE id=?",(json.dumps(items,ensure_ascii=False),now,batch['id']))
                    else:
                        batch_key='|'.join((address.lower(),dex or '',str(f.get('coin','')),direction,str(fill_id)))
                        c.execute("INSERT OR IGNORE INTO notification_batches(batch_key,address,dex,coin,direction,payloads,updated_at) VALUES(?,?,?,?,?,?,?)",(batch_key,address.lower(),dex or '',str(f.get('coin','')),direction,json.dumps([payload],ensure_ascii=False),now))
        return inserted
def save_snapshot(db_path,address,dex,state,time_ms):
    def n(v):
        try:return float(v) if v is not None else None
        except (TypeError,ValueError):return None
    ms=state.get('marginSummary') or {}
    with connect(db_path) as c:
        c.execute('INSERT INTO snapshots(address,dex,time_ms,account_value,total_ntl_pos,total_margin_used,withdrawable,raw_json) VALUES(?,?,?,?,?,?,?,?)',(address.lower(),dex or '',time_ms,n(ms.get('accountValue')),n(ms.get('totalNtlPos')),n(ms.get('totalMarginUsed')),n(state.get('withdrawable')),json.dumps(state,ensure_ascii=False)))
        current=state.get('assetPositions',[]) or []
        current_coins={str(x.get('position',x).get('coin','')) for x in current}
        previous=c.execute('SELECT DISTINCT coin FROM positions WHERE address=? AND dex=?',(address.lower(),dex or '')).fetchall()
        # Explicit zero rows prevent a disappeared position from looking open forever in the latest-position view.
        for old in previous:
            if old['coin'] not in current_coins:
                c.execute('INSERT INTO positions(address,dex,coin,time_ms,szi,entry_px,position_value,margin_used,leverage_setting,leverage_type,liquidation_px,return_on_equity,raw_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',(address.lower(),dex or '',old['coin'],time_ms,0,None,0,0,None,None,None,None,'{}'))
        for ap in current:
            p=ap.get('position',ap); lev=p.get('leverage') or {}
            c.execute('INSERT INTO positions(address,dex,coin,time_ms,szi,entry_px,position_value,margin_used,leverage_setting,leverage_type,liquidation_px,return_on_equity,raw_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',(address.lower(),dex or '',str(p.get('coin','')),time_ms,n(p.get('szi')),n(p.get('entryPx')),n(p.get('positionValue')),n(p.get('marginUsed')),n(lev.get('value')),lev.get('type'),n(p.get('liquidationPx')),n(p.get('returnOnEquity')),json.dumps(p,ensure_ascii=False)))
def save_spot_market(db_path,pair):
    try:
        idx=int(pair.get('index'))
        tokens=pair.get('tokens') or []
        name=str(pair.get('name') or '')
        with connect(db_path) as c:
            c.execute('INSERT INTO spot_markets(pair_index,name,base_coin,quote_coin,raw_json) VALUES(?,?,?,?,?) ON CONFLICT(pair_index) DO UPDATE SET name=excluded.name,base_coin=excluded.base_coin,quote_coin=excluded.quote_coin,raw_json=excluded.raw_json',
                (idx,name,str(tokens[0]) if len(tokens)>0 else '',str(tokens[1]) if len(tokens)>1 else '',json.dumps(pair,ensure_ascii=False)))
    except (TypeError,ValueError,IndexError):
        return

def save_spot_snapshot(db_path,address,state,time_ms):
    def n(v):
        try:return float(v) if v is not None else None
        except (TypeError,ValueError):return None
    balances=state.get('balances',[]) or []
    with connect(db_path) as c:
        current={str(x.get('coin','')) for x in balances}
        previous=c.execute('SELECT DISTINCT coin FROM spot_snapshots WHERE address=?',(address.lower(),)).fetchall()
        for old in previous:
            if old['coin'] not in current:
                c.execute('INSERT INTO spot_snapshots(address,time_ms,coin,token_index,total,hold,entry_ntl,raw_json) VALUES(?,?,?,?,?,?,?,?)',
                    (address.lower(),time_ms,old['coin'],None,0,0,0,'{}'))
        for b in balances:
            c.execute('INSERT INTO spot_snapshots(address,time_ms,coin,token_index,total,hold,entry_ntl,raw_json) VALUES(?,?,?,?,?,?,?,?)',
                (address.lower(),time_ms,str(b.get('coin','')),int(b.get('token',-1)),n(b.get('total')),n(b.get('hold')),n(b.get('entryNtl')),json.dumps(b,ensure_ascii=False)))

def save_ledger(db_path,address,event):
    d=event.get('delta',event); typ=str(d.get('type','unknown')); amt=d.get('usdc',d.get('amount',d.get('netWithdrawnUsd')))
    try:amt=float(amt) if amt is not None else None
    except (TypeError,ValueError):amt=None
    with connect(db_path) as c: c.execute('INSERT OR IGNORE INTO ledger_updates(address,time_ms,hash,event_type,amount,raw_json) VALUES(?,?,?,?,?,?)',(address.lower(),int(event.get('time',0) or 0),str(event.get('hash','')),typ,amt,json.dumps(event,ensure_ascii=False)))
def get_cursor(db_path,address,dex):
    with connect(db_path) as c:
        r=c.execute('SELECT * FROM cursors WHERE address=? AND dex=?',(address.lower(),dex or '')).fetchone()
        return dict(r) if r else {'last_fill_time_ms':0,'last_ledger_poll_ms':0,'last_snapshot_ms':0}
def update_cursor(db_path,address,dex,**values):
    cur=get_cursor(db_path,address,dex); cur.update(values)
    with connect(db_path) as c: c.execute('INSERT INTO cursors(address,dex,last_fill_time_ms,last_ledger_poll_ms,last_snapshot_ms) VALUES(?,?,?,?,?) ON CONFLICT(address,dex) DO UPDATE SET last_fill_time_ms=excluded.last_fill_time_ms,last_ledger_poll_ms=excluded.last_ledger_poll_ms,last_snapshot_ms=excluded.last_snapshot_ms',(address.lower(),dex or '',cur['last_fill_time_ms'],cur['last_ledger_poll_ms'],cur['last_snapshot_ms']))
def rebuild_trade_cycles(db_path,address=None):
    """Rebuild position cycles. A non-zero first startPosition is a history continuation, not a known opening."""
    with connect(db_path) as c:
        q="SELECT DISTINCT address,dex,coin FROM fills WHERE market_type<>'SPOT'"+(' AND address=?' if address else '')
        groups=c.execute(q,(address.lower(),) if address else ()).fetchall()
        for g in groups:
            a,dex,coin=g['address'],g['dex'],g['coin']
            rows=c.execute('SELECT * FROM fills WHERE address=? AND dex=? AND coin=? ORDER BY time_ms,id',(a,dex,coin)).fetchall()
            c.execute('DELETE FROM trade_cycles WHERE address=? AND dex=? AND coin=?',(a,dex,coin))
            cyc=None; pos=0.0
            def finish(end):
                nonlocal cyc
                if cyc:
                    avg_entry=None if cyc['incomplete'] else (cyc['en']/cyc['ed'] if cyc['ed'] else None)
                    note=cyc['note']
                    c.execute('INSERT INTO trade_cycles(address,dex,coin,direction,start_time_ms,end_time_ms,avg_entry_px,exit_avg_px,opened_size,closed_size,realized_pnl,fees,status,fill_count,raw_note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (a,dex,coin,cyc['direction'],cyc['start'],end,avg_entry,cyc['xn']/cyc['xd'] if cyc['xd'] else None,
                         cyc['opened'],cyc['closed'],cyc['pnl'],cyc['fees'],'CLOSED' if end else 'OPEN',cyc['count'],note))
                    cyc=None
            def new_cycle(direction,start,entry_px=None,entry_qty=0.0,note='',incomplete=False):
                return {'direction':direction,'start':int(start),'en':(float(entry_px or 0)*entry_qty if not incomplete else 0.0),
                    'ed':(entry_qty if not incomplete else 0.0),'xn':0.0,'xd':0.0,'opened':entry_qty if not incomplete else 0.0,
                    'closed':0.0,'pnl':0.0,'fees':0.0,'count':0,'note':note,'incomplete':incomplete}
            for r in rows:
                terminal_fill=False
                qty=abs(float(r['sz'] or 0)); px=float(r['px'] or 0); side=(r['side'] or '').upper()
                delta=qty if side in ('B','BUY') else -qty if side in ('A','SELL') else 0.0
                before=float(r['start_position']) if r['start_position'] is not None else pos
                after=before+delta
                if cyc and abs(before-pos)>1e-8:
                    cyc['note']=(cyc['note']+'；' if cyc['note'] else '')+'仓位断点：本笔按 startPosition 继续计算'
                if cyc is None and abs(before)>1e-10:
                    cyc=new_cycle('LONG' if before>0 else 'SHORT',r['time_ms'],
                        note='历史仓位接续：监控开始前已存在仓位；真实开仓时间和初始开仓均价未知。此处时间仅代表首次观测到该仓位变化。',
                        incomplete=True)
                if abs(before)<1e-10 and abs(after)>1e-10:
                    cyc=new_cycle('LONG' if after>0 else 'SHORT',r['time_ms'],px,abs(after))
                elif abs(before)>1e-10 and abs(after)>1e-10 and before*after>0:
                    if abs(after)>abs(before):
                        add=abs(after)-abs(before)
                        if cyc:
                            cyc['en']+=px*add;cyc['ed']+=add;cyc['opened']+=add
                    else:
                        close=abs(before)-abs(after)
                        if cyc:
                            cyc['xn']+=px*close;cyc['xd']+=close;cyc['closed']+=close
                elif abs(before)>1e-10 and (abs(after)<1e-10 or before*after<0):
                    close=abs(before)
                    if cyc:
                        cyc['xn']+=px*close;cyc['xd']+=close;cyc['closed']+=close
                        cyc['pnl']+=float(r['closed_pnl'] or 0);cyc['fees']+=float(r['fee'] or 0);cyc['count']+=1
                    finish(r['time_ms']);terminal_fill=True
                    if abs(after)>1e-10:
                        cyc=new_cycle('LONG' if after>0 else 'SHORT',r['time_ms'],px,abs(after),'反手成交：该周期从本笔成交中反向开仓')
                if cyc and not terminal_fill:
                    cyc['pnl']+=float(r['closed_pnl'] or 0);cyc['fees']+=float(r['fee'] or 0);cyc['count']+=1
                pos=after
            finish(None)
        return len(groups)
