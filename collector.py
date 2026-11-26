from __future__ import annotations
import csv,json,logging,threading,time
from logging.handlers import RotatingFileHandler
from datetime import datetime,timezone
from pathlib import Path
from typing import Any
import requests,websocket
from db import init_db,list_wallets,save_wallet,save_fill,save_snapshot,save_ledger,get_cursor,update_cursor,set_status,get_status,rebuild_trade_cycles,get_dingtalk_settings,next_notification,finish_notification,save_spot_market,save_spot_snapshot
from dingtalk import fill_markdown,batch_markdown,send_markdown
ROOT=Path(__file__).resolve().parent
CFG=json.loads((ROOT/'config.json').read_text(encoding='utf-8'))
DB_PATH=str(ROOT/CFG.get('database_path','data/monitor.db')); API_URL=CFG.get('api_url','https://api.hyperliquid.xyz/info'); WS_URL=CFG.get('ws_url','wss://api.hyperliquid.xyz/ws')
(ROOT/'logs').mkdir(exist_ok=True)
logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s',handlers=[logging.StreamHandler(),RotatingFileHandler(ROOT/'logs'/'collector.log',maxBytes=5*1024*1024,backupCount=3,encoding='utf-8')]); log=logging.getLogger('hl-monitor')
class Client:
    def __init__(self): self.s=requests.Session(); self.s.headers.update({'Content-Type':'application/json','User-Agent':'HL-Wallet-Monitor/2.0'})
    def info(self,payload:dict[str,Any]):
        for i in range(5):
            try:
                r=self.s.post(API_URL,json=payload,timeout=int(CFG.get('request_timeout_seconds',20)))
                if r.status_code==429: time.sleep(min(30,2**i)); continue
                r.raise_for_status(); return r.json()
            except Exception:
                if i==4: raise
                time.sleep(min(20,2**i))
    def fills(self,address,start):
        end=int(time.time()*1000); cursor=max(0,int(start)); result=[]
        while cursor<=end:
            data=self.info({'type':'userFillsByTime','user':address,'startTime':cursor,'endTime':end})
            if not isinstance(data,list) or not data: break
            result.extend(data)
            if len(data)<2000: break
            nxt=max(int(x.get('time',0) or 0) for x in data)+1
            if nxt<=cursor: break
            cursor=nxt
        return result
    def state(self,address,dex):
        p={'type':'clearinghouseState','user':address}
        if dex:p['dex']=dex
        d=self.info(p); return d if isinstance(d,dict) else {}
    def dexes(self):
        d=self.info({'type':'perpDexs'}); return list(dict.fromkeys(['']+[str(x['name']) for x in d if isinstance(x,dict) and x.get('name')])) if isinstance(d,list) else ['']
    def spot_state(self,address):
        d=self.info({'type':'spotClearinghouseState','user':address})
        return d if isinstance(d,dict) else {}
    def spot_meta(self):
        d=self.info({'type':'spotMeta'})
        return d if isinstance(d,dict) else {}
    def ledger(self,address,start):
        d=self.info({'type':'userNonFundingLedgerUpdates','user':address,'startTime':max(0,start),'endTime':int(time.time()*1000)}); return d if isinstance(d,list) else []
def seed_csv_once():
    p=ROOT/CFG.get('wallets_csv','wallets.csv')
    if p.exists():
        with p.open('r',encoding='utf-8-sig',newline='') as f:
            for r in csv.DictReader(f):
                a=(r.get('address') or '').strip().lower()
                if len(a)==42 and a.startswith('0x'):
                    save_wallet(DB_PATH,a,r.get('label',''),str(r.get('enabled','true')).lower() not in ('false','0','no'),r.get('notes',''))
def persist_fills(address,fills):
    inserted=0; max_time=0
    for f in fills:
        coin=str(f.get('coin','')); dex=coin.split(':',1)[0] if ':' in coin else ''
        inserted+=int(save_fill(DB_PATH,address,dex,f,notify=True)); max_time=max(max_time,int(f.get('time',0) or 0))
    return len(fills),inserted,max_time
class DingTalkNotificationWorker(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.stop_event=threading.Event()
    def stop(self):
        self.stop_event.set()
    def run(self):
        while not self.stop_event.is_set():
            job=None
            try:
                settings=get_dingtalk_settings(DB_PATH)
                webhook=settings.get('webhook','')
                secret=settings.get('secret','')
                job=next_notification(DB_PATH) if webhook else None
                if not job:
                    self.stop_event.wait(2)
                    continue
                if job.get('kind') == 'batch':
                    title,markdown=batch_markdown(json.loads(job['payloads']))
                else:
                    payload=json.loads(job['payload'])
                    title,markdown=fill_markdown(payload)
                send_markdown(webhook,secret,title,markdown)
                finish_notification(DB_PATH,job['id'],kind=job.get('kind','fill'))
                set_status(DB_PATH,'dingtalk_last_success_utc',datetime.now(timezone.utc).isoformat())
                set_status(DB_PATH,'dingtalk_last_error','')
            except Exception as e:
                log.warning('DingTalk notification failed: %s',e)
                try:
                    if job:
                        finish_notification(DB_PATH,job['id'],str(e),kind=job.get('kind','fill'))
                    set_status(DB_PATH,'dingtalk_last_error',str(e))
                except Exception:
                    log.exception('Could not update DingTalk notification status')
                self.stop_event.wait(5)

class UserFillsSocket(threading.Thread):
    def __init__(self):super().__init__(daemon=True);self.stop_event=threading.Event();self.ws=None;self.reconnect_count=int(get_status(DB_PATH).get('websocket_reconnect_count',0) or 0)
    def stop(self):
        self.stop_event.set()
        try:
            if self.ws:self.ws.close()
        except Exception:pass
    def run(self):
        while not self.stop_event.is_set():
            addresses=[w['address'] for w in list_wallets(DB_PATH,True)[:10]]
            set_status(DB_PATH,'websocket_wallets',len(addresses))
            if not addresses:set_status(DB_PATH,'websocket_status','Waiting for enabled wallets');self.stop_event.wait(10);continue
            try:
                self.ws=websocket.create_connection(WS_URL,timeout=20,enable_multithread=True)
                set_status(DB_PATH,'websocket_last_connected_utc',datetime.now(timezone.utc).isoformat())
                for a in addresses:self.ws.send(json.dumps({'method':'subscribe','subscription':{'type':'userFills','user':a}}))
                set_status(DB_PATH,'websocket_status','Connected');self.ws.settimeout(5)
                last_ping=time.monotonic()
                while not self.stop_event.is_set():
                    if [w['address'] for w in list_wallets(DB_PATH,True)[:10]]!=addresses:break
                    if time.monotonic()-last_ping>=25:
                        self.ws.send(json.dumps({'method':'ping'}));last_ping=time.monotonic()
                    try:raw=self.ws.recv()
                    except websocket.WebSocketTimeoutException:continue
                    if not raw:break
                    set_status(DB_PATH,'websocket_last_any_message_utc',datetime.now(timezone.utc).isoformat())
                    msg=json.loads(raw);data=msg.get('data') or {}
                    if msg.get('channel')=='userFills':
                        a=str(data.get('user','')).lower()
                        if a in addresses:
                            _,n,_=persist_fills(a,data.get('fills',[]) or [])
                            if n:rebuild_trade_cycles(DB_PATH,a)
                            set_status(DB_PATH,'websocket_last_message_utc',datetime.now(timezone.utc).isoformat())
            except Exception as e:
                self.reconnect_count+=1
                set_status(DB_PATH,'websocket_reconnect_count',self.reconnect_count)
                set_status(DB_PATH,'websocket_last_disconnect_reason',str(e)[:500])
                log.warning('WebSocket reconnect: %s',e);set_status(DB_PATH,'websocket_status',f'Reconnecting: {e}')
            finally:
                try:
                    if self.ws:self.ws.close()
                except Exception:pass
                self.ws=None
            self.stop_event.wait(3)
def run():
    (ROOT/'logs').mkdir(exist_ok=True);init_db(DB_PATH);seed_csv_once();client=Client();notifier=DingTalkNotificationWorker();notifier.start();ws=UserFillsSocket();ws.start()
    diagnostics=None
    try:
        from diagnostics_api import DiagnosticsServer
        diagnostics=DiagnosticsServer(DB_PATH,ROOT/'logs')
        diagnostics.start()
        if diagnostics.enabled:log.info('Read-only diagnostics API listening on loopback')
    except Exception:
        log.exception('Optional diagnostics API could not start; collector continues')
    try:
        spot_meta=client.spot_meta()
        for pair in spot_meta.get('universe',[]) or []: save_spot_market(DB_PATH,pair)
    except Exception as e:
        log.exception('Spot metadata collection failed: %s',e)
        set_status(DB_PATH,'spot_metadata_error',str(e))
    lookback=int(CFG.get('initial_history_days',30))*86400000;poll=int(CFG.get('poll_interval_seconds',60))*1000;snap_iv=int(CFG.get('snapshot_interval_seconds',300))*1000;ledger_iv=int(CFG.get('ledger_interval_seconds',600))*1000
    try:
        while True:
            started=time.time();wallets=list_wallets(DB_PATH,True);set_status(DB_PATH,'collector_status','Running');set_status(DB_PATH,'enabled_wallet_count',len(wallets))
            try:
                dexes=client.dexes() if CFG.get('monitor_all_perp_dexes',True) else ['']
                for w in wallets:
                    a=w['address']
                    set_status(DB_PATH,f'wallet:{a}:poll_started_utc',datetime.now(timezone.utc).isoformat())
                    try:
                        now=int(time.time()*1000);cur=get_cursor(DB_PATH,a,'__ALL_FILLS__');start=cur['last_fill_time_ms']-2000 if cur['last_fill_time_ms'] else now-lookback
                        got,inserted,max_fill= persist_fills(a,client.fills(a,start))
                        update_cursor(DB_PATH,a,'__ALL_FILLS__',last_fill_time_ms=max(cur['last_fill_time_ms'],max_fill if got else now))
                        for dex in dexes:
                            dc=get_cursor(DB_PATH,a,dex)
                            if inserted or now-dc['last_snapshot_ms']>=snap_iv:
                                state=client.state(a,dex)
                                if state:save_snapshot(DB_PATH,a,dex,state,now);update_cursor(DB_PATH,a,dex,last_snapshot_ms=now)
                        sc=get_cursor(DB_PATH,a,'__SPOT__')
                        if inserted or now-sc['last_snapshot_ms']>=snap_iv:
                            spot=client.spot_state(a)
                            if spot:save_spot_snapshot(DB_PATH,a,spot,now);update_cursor(DB_PATH,a,'__SPOT__',last_snapshot_ms=now)
                        lc=get_cursor(DB_PATH,a,'')
                        if now-lc['last_ledger_poll_ms']>=ledger_iv:
                            ls=lc['last_ledger_poll_ms']-2000 if lc['last_ledger_poll_ms'] else now-lookback
                            for ev in client.ledger(a,ls):save_ledger(DB_PATH,a,ev)
                            update_cursor(DB_PATH,a,'',last_ledger_poll_ms=now)
                        if inserted:rebuild_trade_cycles(DB_PATH,a)
                        set_status(DB_PATH,f'wallet:{a}:last_success_utc',datetime.now(timezone.utc).isoformat())
                        set_status(DB_PATH,f'wallet:{a}:last_error','')
                        set_status(DB_PATH,f'wallet:{a}:last_fill_count',got)
                        set_status(DB_PATH,f'wallet:{a}:inserted_fill_count',inserted)
                    except Exception as wallet_error:
                        set_status(DB_PATH,f'wallet:{a}:last_error',str(wallet_error)[:500])
                        set_status(DB_PATH,f'wallet:{a}:last_failed_utc',datetime.now(timezone.utc).isoformat())
                        raise
                set_status(DB_PATH,'last_success_utc',datetime.now(timezone.utc).isoformat());set_status(DB_PATH,'last_error','')
            except Exception as e:log.exception('Collection cycle failed');set_status(DB_PATH,'last_error',str(e))
            time.sleep(max(2,poll/1000-(time.time()-started)))
    except KeyboardInterrupt:log.info('Stopped')
    finally:
        ws.stop();notifier.stop()
        if diagnostics:diagnostics.stop()
        set_status(DB_PATH,'collector_status','Stopped')
if __name__=='__main__':run()
