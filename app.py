from __future__ import annotations
import json, re
from datetime import datetime, timezone
from pathlib import Path
import pandas as pd
import streamlit as st
from auth import ensure_authenticated, require_login
from db import connect, get_status, init_db, list_wallets, save_wallet, set_wallet_enabled, set_wallet_notify, get_dingtalk_settings, set_dingtalk_setting
from dingtalk import send_markdown

ROOT=Path(__file__).resolve().parent
CFG=json.loads((ROOT/"config.json").read_text(encoding="utf-8"))
DB_PATH=str(ROOT/CFG.get("database_path","data/monitor.db"))
ADDR_RE=re.compile(r"^0x[a-fA-F0-9]{40}$")
EPS=1e-10
st.set_page_config(page_title="Hyperliquid Wallet Research V2.3",page_icon="📡",layout="wide")
require_login()
init_db(DB_PATH)

def q(sql,params=()):
    with connect(DB_PATH) as db: return pd.read_sql_query(sql,db,params=params)
def label(w): return w.get("label") or (w["address"][:10]+"…"+w["address"][-6:])
def fmt(v):
    if v is None or pd.isna(v): return "—"
    try: return pd.to_datetime(int(v),unit="ms",utc=True).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (TypeError,ValueError,OverflowError): return "—"
def classify(r):
    coin=str(r.get("coin") or "")
    if coin.startswith("@") or "/" in coin:
        side=str(r.get("side") or "").upper()
        return "现货买入" if side in ("B","BUY") else "现货卖出" if side in ("A","SELL") else "现货成交待核验"
    d=str(r.get("dir") or "").lower(); before=after=None
    try:
        before=float(r.get("start_position")); size=abs(float(r.get("sz") or 0))
        side=str(r.get("side") or "").upper(); after=before+(size if side in ("B","BUY") else -size if side in ("A","SELL") else 0)
    except (TypeError,ValueError): pass
    if "liquidat" in d:return "强平相关"
    if "open" in d and "long" in d:return "开多"
    if "open" in d and "short" in d:return "开空"
    if "close" in d and "long" in d:return "平多" if after is not None and abs(after)<EPS else "减多/平多待核验"
    if "close" in d and "short" in d:return "平空" if after is not None and abs(after)<EPS else "减空/平空待核验"
    if "long" in d or "short" in d:return str(r.get("dir"))
    if before is None or after is None:return "方向/动作待核验"
    if abs(before)<EPS:return "开多" if after>0 else "开空" if after<0 else "待核验"
    if before>0:
        return "加多" if after>before+EPS else "减多" if after>EPS else "反手：平多开空" if after < -EPS else "平多"
    return "加空" if after<before-EPS else "减空" if after < -EPS else "反手：平空开多" if after>EPS else "平空"
def fills_frame(df):
    if df.empty:return df
    x=df.copy(); x["action"]=x.apply(classify,axis=1)
    x["side_label"]=x.side.map({"B":"买入","A":"卖出"}).fillna(x.side.astype(str))
    x["notional"]=pd.to_numeric(x.px,errors="coerce").fillna(0)*pd.to_numeric(x.sz,errors="coerce").fillna(0)
    before=pd.to_numeric(x["start_position"],errors="coerce")
    size=pd.to_numeric(x["sz"],errors="coerce").abs()
    side=x["side"].astype(str).str.upper()
    signed=size.where(side.isin(["B","BUY"]),-size.where(side.isin(["A","SELL"]),0))
    x["end_position"]=before+signed
    x["time_label"]=pd.to_datetime(x.time_ms,unit="ms",utc=True).dt.strftime("%Y-%m-%d %H:%M:%S")
    x["wallet_label"]=x.apply(lambda r:r.get("label") or str(r.address)[:10]+"…",axis=1)
    return x
wallets=list_wallets(DB_PATH)
status=get_status(DB_PATH)
if wallets:
    addresses=[w["address"] for w in wallets]
    default=next((w["address"] for w in wallets if w["enabled"]),addresses[0])
    chosen=st.sidebar.selectbox("当前研究钱包",addresses,index=addresses.index(default),format_func=lambda a:next((label(w) for w in wallets if w["address"]==a),a[:12]),key="v22_wallet")
    wallet=next(w for w in wallets if w["address"]==chosen)
else: wallet=None
st.sidebar.divider()
workspace_pages=["全局总览","钱包概览","持仓与交易","交易分析","风险分析","实时交易","钉钉通知","钱包管理","账户与数据","系统状态"]
page=st.sidebar.selectbox("工作区",workspace_pages,index=workspace_pages.index(st.session_state.get("v23_active_page","全局总览")) if st.session_state.get("v23_active_page","全局总览") in workspace_pages else 0,key="v24_workspace")
st.session_state["v23_active_page"]=page
coin="全部合约"
if wallet:
    cdf=q("SELECT DISTINCT coin FROM fills WHERE address=? ORDER BY coin",(wallet["address"],))
    coins=cdf.coin.dropna().astype(str).tolist() if not cdf.empty else []
    coin=st.sidebar.selectbox("合约筛选",["全部合约"]+coins,key="v22_coin")
def scope(address,selected_coin,col="address"):
    w=[];p=[]
    if address:w.append(f"{col}=?");p.append(address)
    if selected_coin!="全部合约":w.append("coin=?");p.append(selected_coin)
    return w,p
def header(title,caption=None):
    st.title(title)
    if caption:st.caption(caption)
def global_page():
    header("全局监控","全局查看所有钱包；选择钱包后进入独立研究工作台。")
    active=[w for w in wallets if w["enabled"]]
    f=q("SELECT COUNT(*) n FROM fills").iloc[0]["n"]; cyc=q("SELECT COUNT(*) n FROM trade_cycles").iloc[0]["n"]; sn=q("SELECT COUNT(*) n FROM snapshots").iloc[0]["n"]
    m=st.columns(5);m[0].metric("钱包总数",len(wallets));m[1].metric("启用监控",len(active));m[2].metric("累计成交",f"{f:,}");m[3].metric("交易周期",f"{cyc:,}");m[4].metric("账户快照",f"{sn:,}")
    c1,c2=st.columns(2);c1.metric("采集器",status.get("collector_status","未知"));c2.metric("WebSocket",status.get("websocket_status","未知"))
    if status.get("last_error"):st.error("最近采集错误："+status["last_error"])
    if len(active)>10:st.warning("同一公网 IP 的用户级 WebSocket 订阅仅覆盖前 10 个钱包，其余仍通过 REST 补录。")
    rows=[]
    for w in wallets:
        a=w["address"]; ff=q("SELECT COUNT(*) n,MAX(time_ms) last FROM fills WHERE address=?",(a,)).iloc[0]
        cc=q("SELECT COUNT(*) n,SUM(CASE WHEN status='CLOSED' THEN realized_pnl-fees ELSE 0 END) pnl FROM trade_cycles WHERE address=?",(a,)).iloc[0]
        ss=q("SELECT account_value,time_ms FROM snapshots WHERE address=? ORDER BY time_ms DESC LIMIT 1",(a,))
        rows.append({"钱包":label(w),"地址":a,"监控":"启用" if w["enabled"] else "停用","成交数":int(ff.n),"周期数":int(cc.n),"已完成净盈亏 USD":cc.pnl if pd.notna(cc.pnl) else 0,"最新权益 USD":ss.iloc[0].account_value if not ss.empty else None,"最近成交 UTC":fmt(ff.last),"快照时间 UTC":fmt(ss.iloc[0].time_ms) if not ss.empty else "—"})
    st.subheader("钱包总览")
    if rows:st.dataframe(pd.DataFrame(rows),use_container_width=True,hide_index=True)
    else:st.info("尚未添加钱包，请先进入钱包管理。")
    st.caption("周期净盈亏 = 已实现盈亏减手续费，未分摊资金费；权益为最新实际 REST 快照。")
def wallet_home(w):
    a=w["address"];header("钱包研究工作台 · "+label(w),"所有下属研究页面均围绕左侧当前钱包。切换钱包即可切换研究对象。")
    cyc=q("SELECT * FROM trade_cycles WHERE address=?",(a,)); closed=cyc[cyc.status=="CLOSED"].copy() if not cyc.empty else cyc
    if not closed.empty:closed["net"]=pd.to_numeric(closed.realized_pnl,errors="coerce").fillna(0)-pd.to_numeric(closed.fees,errors="coerce").fillna(0)
    net=float(closed.net.sum()) if not closed.empty else 0; wr=(closed.net>0).mean()*100 if not closed.empty else None
    snap=q("SELECT * FROM snapshots WHERE address=? ORDER BY time_ms DESC LIMIT 1",(a,))
    pos=q("""SELECT p.* FROM positions p WHERE p.address=? AND p.id IN (SELECT MAX(id) FROM positions WHERE address=? GROUP BY dex,coin) ORDER BY ABS(COALESCE(p.position_value,0)) DESC""",(a,a))
    live=int((pd.to_numeric(pos.szi,errors="coerce").fillna(0)!=0).sum()) if not pos.empty else 0
    m=st.columns(5);m[0].metric("账户权益",f"USD {snap.iloc[0].account_value:,.2f}" if not snap.empty and pd.notna(snap.iloc[0].account_value) else "—");m[1].metric("已完成周期净盈亏",f"USD {net:,.2f}");m[2].metric("已完成周期",len(closed));m[3].metric("胜率",f"{wr:.1f}%" if wr is not None else "—");m[4].metric("当前持仓数",live)
    c1,c2=st.columns(2)
    latest=q("SELECT * FROM fills WHERE address=? ORDER BY time_ms DESC,id DESC LIMIT 1",(a,))
    with c1:
        st.subheader("最近成交")
        if latest.empty:st.info("尚无成交记录。")
        else:st.write(f'{latest.iloc[0].coin} · {latest.iloc[0].side} · {fmt(latest.iloc[0].time_ms)}');st.caption(f'价格 {latest.iloc[0].px} · 数量 {latest.iloc[0].sz} · 已实现盈亏 {latest.iloc[0].closed_pnl}')
    with c2:
        st.subheader("最新账户快照")
        if snap.empty:st.info("尚无账户快照。")
        else:st.write(f'权益 USD {snap.iloc[0].account_value:,.2f} · 名义仓位 USD {snap.iloc[0].total_ntl_pos:,.2f}');st.caption(fmt(snap.iloc[0].time_ms))
    if not closed.empty:
        closed["结束时间"]=pd.to_datetime(closed.end_time_ms,unit="ms",utc=True);closed=closed.sort_values(["结束时间","id"]);closed["累计净盈亏"]=closed.net.cumsum()
        st.subheader("累计交易净盈亏");st.line_chart(closed.set_index("结束时间")[["累计净盈亏"]],use_container_width=True)
    st.subheader("当前持仓")
    if pos.empty or live==0:st.info("暂无非零持仓。")
    else:
        pos=pos[pd.to_numeric(pos.szi,errors="coerce").fillna(0)!=0].copy();pos["方向"]=pos.szi.apply(lambda x:"多" if float(x)>0 else "空")
        st.dataframe(pos[["dex","coin","方向","szi","entry_px","position_value","margin_used","leverage_setting","liquidation_px","return_on_equity","time_ms"]].rename(columns={"dex":"DEX","coin":"合约","szi":"数量","entry_px":"开仓均价","position_value":"名义价值 USD","margin_used":"保证金 USD","leverage_setting":"杠杆设置","liquidation_px":"预估强平价","return_on_equity":"ROE","time_ms":"快照时间戳"}),use_container_width=True,hide_index=True)
    st.caption("周期净盈亏暂未分摊资金费。账户权益、杠杆与回撤只基于已保存快照，无法还原开始采集前的历史状态。")
def live_page(address=None,selected_coin="全部合约"):
    st.subheader("实时交易记录");st.caption("用户级 WebSocket 成交 + REST 历史补录；此面板每 5 秒刷新。")
    @st.fragment(run_every="5s")
    def panel():
        ensure_authenticated()
        c1,c2=st.columns(2)
        with c1:period=st.selectbox("时间范围",["最近1小时","最近6小时","最近24小时","最近7天","全部记录"],index=2,key="v22_period_"+(address or "all"))
        with c2:action=st.selectbox("行为类型",["全部行为","开仓","加仓","减仓","平仓","反手","其他/待核验"],key="v22_action_"+(address or "all"))
        where,params=[],[]
        if address:where.append("f.address=?");params.append(address)
        if selected_coin!="全部合约":where.append("f.coin=?");params.append(selected_coin)
        win={"最近1小时":3600000,"最近6小时":21600000,"最近24小时":86400000,"最近7天":604800000}
        if period in win:where.append("f.time_ms>=?");params.append(int(datetime.now(timezone.utc).timestamp()*1000)-win[period])
        sql="SELECT f.*,w.label FROM fills f LEFT JOIN wallets w ON w.address=f.address"
        if where:sql+=" WHERE "+" AND ".join(where)
        sql+=" ORDER BY f.time_ms DESC,f.id DESC LIMIT 3000"
        df=fills_frame(q(sql,params))
        if not df.empty and action!="全部行为":
            if action in ("开仓","加仓","减仓","平仓","反手"):df=df[df.action.str.startswith({"开仓":"开","加仓":"加","减仓":"减","平仓":"平","反手":"反手"}[action])]
            else:df=df[df.action.str.contains("待核验|强平",regex=True)]
        m=st.columns(4);m[0].metric("成交笔数",len(df));m[1].metric("买入",int((df.side_label=="买入").sum()) if not df.empty else 0);m[2].metric("卖出",int((df.side_label=="卖出").sum()) if not df.empty else 0);m[3].metric("涉及钱包",df.address.nunique() if not df.empty else 0)
        if df.empty:st.info("当前筛选下没有成交记录。");return
        v=df.rename(columns={"time_label":"成交时间 UTC","wallet_label":"钱包","address":"钱包地址","dex":"DEX","coin":"合约","action":"行为","side_label":"买卖方向","px":"成交价格","sz":"成交数量","notional":"名义价值 USD","closed_pnl":"已实现盈亏","fee":"手续费","start_position":"成交前仓位","end_position":"成交后仓位"})
        cols=["成交时间 UTC","钱包","钱包地址","DEX","合约","行为","买卖方向","成交价格","成交数量","名义价值 USD","已实现盈亏","手续费","成交前仓位","成交后仓位"]
        st.dataframe(v[[x for x in cols if x in v.columns]],use_container_width=True,hide_index=True,height=480)
        with st.expander("查看原始成交数据"):
            opts={int(r.id):f"{r.time_label} · {r.wallet_label} · {r.coin} · {r.action}" for r in df.head(300).itertuples()}
            if opts:
                k=st.selectbox("选择成交",list(opts),format_func=lambda x:opts[x],key="v22_raw_"+(address or "all"))
                raw=df.loc[df.id==k,"raw_json"]
                if not raw.empty:
                    try:st.json(json.loads(raw.iloc[0]))
                    except (ValueError,TypeError):st.code(str(raw.iloc[0]))
    panel()
def market_trade_page(address,selected_coin):
    st.subheader("持仓与交易")
    st.caption("按市场类型分开展示最新持仓与历史成交。现货余额来自 spotClearinghouseState；永续仓位来自 clearinghouseState。")
    spot_names={int(x.pair_index):x.name for x in q("SELECT pair_index,name FROM spot_markets").itertuples()} if not q("SELECT name FROM sqlite_master WHERE type='table' AND name='spot_markets'").empty else {}
    fills=q("SELECT * FROM fills WHERE address=? ORDER BY time_ms DESC,id DESC",(address,))
    if selected_coin!="全部合约" and not fills.empty:
        fills=fills[(fills.coin==selected_coin)|(fills.coin.map(lambda x:spot_names.get(int(str(x)[1:]),"") if str(x).startswith("@") and str(x)[1:].isdigit() else "")==selected_coin)]
    pos=q("""SELECT p.* FROM positions p WHERE p.address=? AND p.id IN
        (SELECT MAX(id) FROM positions WHERE address=? GROUP BY dex,coin)
        ORDER BY ABS(COALESCE(p.position_value,0)) DESC""",(address,address))
    if not pos.empty: pos=pos[pd.to_numeric(pos.szi,errors="coerce").fillna(0).abs()>EPS]
    spot=q("""SELECT s.* FROM spot_snapshots s WHERE s.address=? AND s.id IN
        (SELECT MAX(id) FROM spot_snapshots WHERE address=? GROUP BY coin)
        ORDER BY ABS(COALESCE(s.total,0)) DESC""",(address,address))
    if not spot.empty: spot=spot[pd.to_numeric(spot.total,errors="coerce").fillna(0).abs()>EPS]
    def history(market_type):
        d=fills[fills.market_type==market_type].copy() if not fills.empty else pd.DataFrame()
        if d.empty:
            st.info("暂无该市场类型的历史成交。")
            return
        if market_type=="SPOT":
            d["交易对"]=d.coin.map(lambda x:spot_names.get(int(str(x)[1:]),x) if str(x).startswith("@") and str(x)[1:].isdigit() else x)
            d["操作"]=d.side.map({"B":"买入","A":"卖出"}).fillna(d.side)
            cols={"time_ms":"成交时间戳 UTC","交易对":"交易对","操作":"买卖方向","px":"成交价格","sz":"成交数量","fee":"手续费","fee_token":"手续费币种"}
            d["成交时间戳 UTC"]=pd.to_datetime(d.time_ms,unit="ms",utc=True).astype(str)
            st.dataframe(d[list(cols)].rename(columns=cols),use_container_width=True,hide_index=True)
        else:
            d=fills_frame(d)
            d["成交时间 UTC"]=pd.to_datetime(d.time_ms,unit="ms",utc=True).astype(str)
            st.dataframe(d[["成交时间 UTC","dex","coin","action","side_label","px","sz","closed_pnl","fee","start_position","end_position"]].rename(columns={"dex":"DEX","coin":"合约","action":"行为","side_label":"买卖方向","px":"价格","sz":"数量","closed_pnl":"已实现盈亏","fee":"手续费","start_position":"成交前仓位","end_position":"成交后仓位"}),use_container_width=True,hide_index=True)
    with st.expander("现货持仓与历史成交",expanded=True):
        if spot.empty: st.info("当前没有采集到非零现货余额。")
        else:
            st.dataframe(spot[["coin","total","hold","entry_ntl","time_ms"]].rename(columns={"coin":"资产","total":"持有总量","hold":"挂单冻结量","entry_ntl":"交易所成本名义值","time_ms":"快照时间戳"}),use_container_width=True,hide_index=True)
        history("SPOT")
        st.caption("现货成本和收益需结合完整的历史转入/转出、买卖成交及手续费币种核算；本页暂不把现货买入误算成永续开仓周期。")
    with st.expander("主站永续（期货）持仓与历史成交",expanded=False):
        native=pos[pos.dex.fillna("")==""] if not pos.empty else pd.DataFrame()
        if native.empty: st.info("当前没有主站永续非零仓位。")
        else: st.dataframe(native[["coin","szi","entry_px","position_value","margin_used","leverage_setting","leverage_type","liquidation_px","return_on_equity","time_ms"]].rename(columns={"coin":"合约","szi":"数量","entry_px":"开仓均价","position_value":"名义价值 USD","margin_used":"占用保证金 USD","leverage_setting":"杠杆","leverage_type":"保证金模式","liquidation_px":"强平价格","return_on_equity":"ROE","time_ms":"快照时间戳"}),use_container_width=True,hide_index=True)
        history("PERP")
    with st.expander("HIP-3 合约持仓与历史成交",expanded=False):
        hip=pos[pos.dex.fillna("")!=""] if not pos.empty else pd.DataFrame()
        if hip.empty: st.info("当前没有 HIP-3 非零仓位。")
        else: st.dataframe(hip[["dex","coin","szi","entry_px","position_value","margin_used","leverage_setting","leverage_type","liquidation_px","return_on_equity","time_ms"]].rename(columns={"dex":"DEX","coin":"合约","szi":"数量","entry_px":"开仓均价","position_value":"名义价值 USD","margin_used":"占用保证金 USD","leverage_setting":"杠杆","leverage_type":"保证金模式","liquidation_px":"强平价格","return_on_equity":"ROE","time_ms":"快照时间戳"}),use_container_width=True,hide_index=True)
        history("HIP3_PERP")
    st.caption("全部成交仍保存在统一 fills 数据表中，并通过 market_type 区分；市场筛选不会改变原始成交。")

def analysis_page(address,selected_coin):
    st.subheader("交易分析")
    st.caption("选择市场类型后，按相同市场口径统计；永续周期净盈亏 = 已实现盈亏 − 手续费，尚未分摊资金费。")
    market_view=st.selectbox("市场类型",["全部市场","现货","主站永续（期货）","HIP-3 永续合约"],key="v24_analysis_market")
    where,params=scope(address,selected_coin)
    if market_view=="主站永续（期货）": where.append("dex=''")
    elif market_view=="HIP-3 永续合约": where.append("dex<>''")
    sql="SELECT * FROM trade_cycles"
    if where:sql+=" WHERE "+" AND ".join(where)
    sql+=" ORDER BY COALESCE(end_time_ms,start_time_ms),id";cyc=q(sql,params)
    spot_fills=q("SELECT * FROM fills WHERE address=? AND market_type='SPOT' ORDER BY time_ms,id",(address,))
    if selected_coin!="全部合约" and not spot_fills.empty: spot_fills=spot_fills[spot_fills.coin==selected_coin]
    if market_view=="现货":
        st.info("现货不是带杠杆的多空持仓周期。下面先展示真实现货成交活动；在完整处理历史转账、成本基础和手续费币种前，不把现货成交量冒充已实现盈亏、胜率或 ROE。")
        if spot_fills.empty: st.info("当前筛选下没有现货成交。");return
        notionals=pd.to_numeric(spot_fills.px,errors="coerce").fillna(0)*pd.to_numeric(spot_fills.sz,errors="coerce").fillna(0)
        buys=int((spot_fills.side=="B").sum()); sells=int((spot_fills.side=="A").sum())
        m=st.columns(4);m[0].metric("现货成交笔数",len(spot_fills));m[1].metric("买入笔数",buys);m[2].metric("卖出笔数",sells);m[3].metric("成交名义金额",f"USD {notionals.sum():,.2f}")
        st.dataframe(spot_fills.assign(成交时间UTC=pd.to_datetime(spot_fills.time_ms,unit="ms",utc=True).astype(str),买卖方向=spot_fills.side.map({"B":"买入","A":"卖出"}),名义金额USD=notionals)[["成交时间UTC","coin","买卖方向","px","sz","名义金额USD","fee","fee_token"]].rename(columns={"coin":"现货交易对","px":"成交价格","sz":"成交数量","fee":"手续费","fee_token":"手续费币种"}),use_container_width=True,hide_index=True)
        return
    if cyc.empty:
        if market_view=="全部市场" and not spot_fills.empty:
            st.info("现货成交已采集，但现货收益率/胜率尚未按成本基础核算；当前没有可统计的永续交易周期。")
        else: st.info("当前市场筛选下暂无交易周期。")
        return
    if market_view=="全部市场" and not spot_fills.empty:
        st.caption(f"另有 {len(spot_fills)} 笔现货成交（未混入永续周期盈亏统计），请在「现货」筛选中单独查看。")
    cyc=cyc.copy();cyc["net"]=pd.to_numeric(cyc.realized_pnl,errors="coerce").fillna(0)-pd.to_numeric(cyc.fees,errors="coerce").fillna(0)
    closed=cyc[cyc.status=="CLOSED"].copy();wins=closed[closed.net>0];loss=closed[closed.net<0]
    pf=wins.net.sum()/abs(loss.net.sum()) if len(loss) and abs(loss.net.sum())>0 else None
    m=st.columns(5);m[0].metric("已完成周期",len(closed));m[1].metric("胜率",f"{len(wins)/len(closed)*100:.1f}%" if len(closed) else "—");m[2].metric("累计净盈亏",f"USD {closed.net.sum():,.2f}");m[3].metric("Profit Factor",f"{pf:.2f}" if pf is not None else "—");m[4].metric("未平仓周期",int((cyc.status!="CLOSED").sum()))
    if not closed.empty:
        closed["结束时间"]=pd.to_datetime(closed.end_time_ms,unit="ms",utc=True);closed=closed.sort_values(["结束时间","id"]);closed["累计净盈亏"]=closed.net.cumsum()
        st.subheader("累计净盈亏曲线");st.line_chart(closed.set_index("结束时间")[["累计净盈亏"]],use_container_width=True)
        a,b,c=st.columns(3);a.metric("平均盈利周期",f"USD {wins.net.mean():,.2f}" if len(wins) else "—");b.metric("平均亏损周期",f"USD {loss.net.mean():,.2f}" if len(loss) else "—");c.metric("盈利 / 亏损周期",f"{len(wins)} / {len(loss)}")
        st.subheader("不同合约的盈利贡献");st.dataframe(closed.groupby("coin").agg(周期数=("id","count"),净盈亏=("net","sum"),胜率=("net",lambda x:(x>0).mean()*100)).reset_index().sort_values("净盈亏",ascending=False),use_container_width=True,hide_index=True)
    v=cyc.copy();v["开仓时间 UTC"]=pd.to_datetime(v.start_time_ms,unit="ms",utc=True).astype(str);v["平仓时间 UTC"]=pd.to_datetime(v.end_time_ms,unit="ms",utc=True,errors="coerce").astype(str).replace("NaT","未平仓");v["净盈亏（未扣资金费）"]=v.net
    v=v.rename(columns={"dex":"DEX","coin":"合约","direction":"方向","avg_entry_px":"加权开仓均价","exit_avg_px":"加权退出均价","opened_size":"累计开仓数量","closed_size":"累计平仓数量","realized_pnl":"已实现盈亏","fees":"手续费","status":"状态","fill_count":"成交条数","raw_note":"重建备注"})
    cols=["DEX","合约","方向","开仓时间 UTC","平仓时间 UTC","加权开仓均价","加权退出均价","累计开仓数量","累计平仓数量","已实现盈亏","手续费","净盈亏（未扣资金费）","状态","成交条数","重建备注"]
    st.subheader("完整交易周期明细");st.dataframe(v[cols],use_container_width=True,hide_index=True,height=420)
    st.warning("周期重建依赖历史成交完整性和 startPosition。监控开始时已有持仓、历史成交缺失或仓位断点，都会影响周期均价与盈亏归属。请检查重建备注。")

def trade_page(address,selected_coin):
    st.subheader("持仓与交易")
    st.caption("按完整交易周期合并展示：一次开仓至仓位完全归零为一组；组内加仓、减仓等成交收纳在下拉明细中。")
    pos=q("""SELECT p.* FROM positions p
        WHERE p.address=? AND p.id IN (
            SELECT MAX(id) FROM positions WHERE address=? GROUP BY dex,coin
        ) ORDER BY ABS(COALESCE(p.position_value,0)) DESC""",(address,address))
    if selected_coin!="全部合约" and not pos.empty:pos=pos[pos.coin==selected_coin]
    if not pos.empty:
        pos=pos[pd.to_numeric(pos.szi,errors="coerce").fillna(0).abs()>EPS].copy()
    cyc=q("SELECT * FROM trade_cycles WHERE address=? ORDER BY start_time_ms,id",(address,))
    if selected_coin!="全部合约" and not cyc.empty:cyc=cyc[cyc.coin==selected_coin]
    if not cyc.empty:
        cyc["net"]=pd.to_numeric(cyc.realized_pnl,errors="coerce").fillna(0)-pd.to_numeric(cyc.fees,errors="coerce").fillna(0)

    def show_fill_details(detail,empty_message):
        if detail.empty:
            st.info(empty_message)
            return
        detail=fills_frame(detail).copy()
        detail["oid_key"]=detail["oid"].apply(
            lambda v: str(v) if pd.notna(v) and str(v).strip() else None
        )
        detail["order_key"]=detail.apply(
            lambda r: "oid:"+r["oid_key"] if r["oid_key"] else "fill:"+str(r["id"]),
            axis=1
        )
        order_groups=[]
        for order_key, group in detail.groupby("order_key",sort=False):
            group=group.sort_values(["time_ms","id"])
            sizes=pd.to_numeric(group["sz"],errors="coerce").fillna(0).abs()
            prices=pd.to_numeric(group["px"],errors="coerce").fillna(0)
            total_size=float(sizes.sum())
            avg_price=float((prices*sizes).sum()/total_size) if total_size>0 else None
            first=group.iloc[0]
            last=group.iloc[-1]
            merged_before=pd.to_numeric(pd.Series([first.get("start_position")]),errors="coerce").iloc[0]
            merged_after=pd.to_numeric(pd.Series([last.get("end_position")]),errors="coerce").iloc[0]
            side_values=group["side_label"].dropna().unique().tolist()
            action_values=group["action"].dropna().unique().tolist()
            side_label=side_values[0] if len(side_values)==1 else "混合"
            action_label=action_values[0] if len(action_values)==1 else "多种操作"
            order_groups.append((order_key,group,first,side_label,action_label,avg_price,total_size,merged_before,merged_after))
        st.caption("合并口径：同一订单 ID 的部分成交合并；时间为首笔成交时间，价格为按成交数量加权的均价。")
        for order_key,group,first,side_label,action_label,avg_price,total_size,merged_before,merged_after in order_groups:
            avg_text=f"{avg_price:,.8g}" if avg_price is not None else "—"
            oid_value=first.get("oid")
            oid_text=str(oid_value) if pd.notna(oid_value) else "无订单 ID"
            summary=pd.DataFrame([{
                "开始时间 UTC":first["time_label"],
                "操作":action_label,
                "买卖方向":side_label,
                "成交均价":avg_price,
                "成交总数量":total_size,
                "成交前仓位":merged_before,
                "成交后仓位":merged_after,
                "已实现盈亏 USD":pd.to_numeric(group["closed_pnl"],errors="coerce").fillna(0).sum(),
                "手续费":pd.to_numeric(group["fee"],errors="coerce").fillna(0).sum(),
                "逐笔数量":len(group)
            }])
            st.dataframe(summary,use_container_width=True,hide_index=True)
            with st.expander(f"逐笔明细（{len(group)} 笔）",expanded=False):
                st.caption(f"订单 ID：{oid_text}")
                view=group.rename(columns={
                    "time_label":"成交时间 UTC","action":"操作","side_label":"买卖方向",
                    "px":"成交价格","sz":"成交数量","closed_pnl":"已实现盈亏 USD",
                    "fee":"手续费","start_position":"成交前仓位","end_position":"成交后仓位"
                })
                cols=["成交时间 UTC","操作","买卖方向","成交价格","成交数量",
                      "已实现盈亏 USD","手续费","成交前仓位","成交后仓位","oid"]
                st.dataframe(view[[c for c in cols if c in view.columns]],
                    use_container_width=True,hide_index=True)

    current_tab,closed_tab=st.tabs(["当前持仓","已平仓"])
    with current_tab:
        st.markdown("#### 当前仍在持有的合约")
        if pos.empty:
            st.info("当前没有非零持仓。")
        else:
            for p in pos.itertuples():
                direction="多头" if float(p.szi)>0 else "空头"
                dex=str(p.dex or "")
                candidates=cyc[(cyc.dex.fillna("")==dex)&(cyc.coin==p.coin)&(cyc.status!="CLOSED")] if not cyc.empty else pd.DataFrame()
                with st.expander(f"{p.coin} · {direction} · 当前数量 {float(p.szi):,.8g}",expanded=True):
                    m=st.columns(4)
                    m[0].metric("当前持仓数量",f"{float(p.szi):,.8g}")
                    m[1].metric("当前持仓均价",f"{float(p.entry_px):,.8g}" if pd.notna(p.entry_px) else "—")
                    m[2].metric("名义价值 USD",f"{float(p.position_value):,.2f}" if pd.notna(p.position_value) else "—")
                    m[3].metric("ROE",f"{float(p.return_on_equity)*100:.2f}%" if pd.notna(p.return_on_equity) else "—")
                    leverage_label=f"{float(p.leverage_setting):g}x" if pd.notna(p.leverage_setting) else "—"
                    margin_mode_label={"cross":"全仓","isolated":"逐仓"}.get(str(p.leverage_type or "").lower(),str(p.leverage_type or "—"))
                    m=st.columns(4)
                    m[0].metric("杠杆",leverage_label)
                    m[1].metric("保证金模式",margin_mode_label)
                    m[2].metric("占用保证金 USD",f"{float(p.margin_used):,.2f}" if pd.notna(p.margin_used) else "—")
                    m[3].metric("强平价格",f"{float(p.liquidation_px):,.8g}" if pd.notna(p.liquidation_px) else "—")
                    st.caption(f"DEX：{dex or '默认 Perp'} · 最新持仓快照：{fmt(p.time_ms)}")
                    if candidates.empty:
                        st.warning("最新快照显示该合约仍有持仓，但没有匹配到 OPEN 交易周期。可能是监控开始前已有仓位、成交历史不完整或周期重建存在断点。")
                    else:
                        cycle=candidates.sort_values("start_time_ms",ascending=False).iloc[0]
                        incomplete="历史仓位接续" in str(cycle.raw_note or "")
                        time_label="首次观测时间" if incomplete else "开始时间"
                        avg_label="未知（历史仓位接续）" if pd.isna(cycle.avg_entry_px) else f"{float(cycle.avg_entry_px):,.8g}"
                        st.markdown("**本次持仓周期合并记录**")
                        current_avg=f"{float(p.entry_px):,.8g}" if pd.notna(p.entry_px) else "—"
                        st.write(f"{time_label}：{fmt(cycle.start_time_ms)}　｜　当前持仓均价：{current_avg}　｜　当前持仓数量：{float(p.szi):,.8g}")
                        if incomplete:
                            st.caption("该仓位在首次采集时已经存在；真实开仓时间和初始开仓均价未知。上方均价来自最新账户持仓快照。")
                        elif cycle.raw_note:
                            st.caption(str(cycle.raw_note))
                        fills=q("""SELECT * FROM fills WHERE address=? AND dex=? AND coin=? AND time_ms>=?
                            ORDER BY time_ms,id""",(address,dex,p.coin,int(cycle.start_time_ms)))
                        with st.expander(f"展开逐笔成交明细（{len(fills)} 笔）",expanded=False):
                            show_fill_details(fills,"该周期暂时没有可展示的逐笔成交。")
    with closed_tab:
        st.markdown("#### 已经完全结束的交易周期")
        closed=cyc[cyc.status=="CLOSED"].copy() if not cyc.empty else pd.DataFrame()
        if closed.empty:
            st.info("当前钱包/合约还没有已平仓交易周期。")
        else:
            closed=closed.sort_values(["end_time_ms","id"],ascending=[False,False])
            st.caption(f"共 {len(closed)} 个已平仓周期。每个合并记录代表一次从开仓到仓位归零的完整过程。")
            for _,cycle in closed.iterrows():
                net=float(cycle.net or 0)
                status_label="盈利" if net>0 else "亏损" if net<0 else "持平"
                incomplete="历史仓位接续" in str(cycle.raw_note or "")
                time_label="首次观测时间" if incomplete else "开始时间"
                avg_label="未知（历史仓位接续）" if pd.isna(cycle.avg_entry_px) else f"{float(cycle.avg_entry_px):,.8g}"
                title=f"{cycle.coin} · {'多头' if cycle.direction=='LONG' else '空头'} · {time_label} {fmt(cycle.start_time_ms)} · 均价 {avg_label} · {status_label} · 净盈亏 USD {net:,.2f}"
                with st.expander(title,expanded=False):
                    m=st.columns(4)
                    m[0].metric("周期开仓均价",avg_label)
                    m[1].metric("平仓均价",f"{float(cycle.exit_avg_px):,.8g}" if pd.notna(cycle.exit_avg_px) else "—")
                    m[2].metric("已实现盈亏",f"USD {float(cycle.realized_pnl or 0):,.2f}")
                    m[3].metric("净盈亏（未扣资金费）",f"USD {net:,.2f}")
                    historical_position=q("""SELECT * FROM positions
                        WHERE address=? AND dex=? AND coin=? AND time_ms>=? AND time_ms<=?
                          AND ABS(COALESCE(szi,0))>?
                        ORDER BY time_ms DESC,id DESC LIMIT 1""",
                        (address,str(cycle.dex or ""),str(cycle.coin),int(cycle.start_time_ms),int(cycle.end_time_ms),EPS))
                    st.markdown("**该交易周期最后一次采集到的杠杆与保证金信息**")
                    if historical_position.empty:
                        st.info("该周期内没有保存到非零持仓快照，因此无法还原这笔历史仓位的杠杆、保证金模式、占用保证金和强平价格。")
                    else:
                        hp=historical_position.iloc[0]
                        historical_leverage=f"{float(hp.leverage_setting):g}x" if pd.notna(hp.leverage_setting) else "—"
                        historical_mode={"cross":"全仓","isolated":"逐仓"}.get(str(hp.leverage_type or "").lower(),str(hp.leverage_type or "—"))
                        hm=st.columns(4)
                        hm[0].metric("杠杆",historical_leverage)
                        hm[1].metric("保证金模式",historical_mode)
                        hm[2].metric("占用保证金 USD",f"{float(hp.margin_used):,.2f}" if pd.notna(hp.margin_used) else "—")
                        hm[3].metric("强平价格",f"{float(hp.liquidation_px):,.8g}" if pd.notna(hp.liquidation_px) else "—")
                        st.caption(f"历史账户状态快照时间：{fmt(hp.time_ms)}。这是持仓期间最近一次采集记录，不保证等于最后一笔平仓成交瞬间的数值。")
                    st.caption(f"DEX：{cycle.dex or '默认 Perp'} · {time_label}：{fmt(cycle.start_time_ms)} · 结束：{fmt(cycle.end_time_ms)} · 成交条数：{int(cycle.fill_count or 0)}")
                    if cycle.raw_note:st.caption(str(cycle.raw_note))
                    params=[address,str(cycle.dex or ""),str(cycle.coin),int(cycle.start_time_ms)]
                    sql="SELECT * FROM fills WHERE address=? AND dex=? AND coin=? AND time_ms>=?"
                    if pd.notna(cycle.end_time_ms):
                        sql+=" AND time_ms<=?";params.append(int(cycle.end_time_ms))
                    sql+=" ORDER BY time_ms,id"
                    detail=q(sql,params)
                    with st.expander(f"展开逐笔成交明细（{len(detail)} 笔）",expanded=False):
                        show_fill_details(detail,"数据库中没有找到该周期对应的逐笔成交，无法展示完整流水。")
            st.caption("说明：每个合并记录按一次完整持仓周期组织；历史仓位接续不会虚构真实开仓时间和初始开仓均价。周期净盈亏暂未分摊资金费。")

def risk_page(address,selected_coin):
    st.subheader("风险分析");sn=q("SELECT * FROM snapshots WHERE address=? ORDER BY time_ms",(address,))
    if sn.empty:st.info("该钱包暂无账户快照；采集器运行后会逐步积累。");return
    dexes=sorted(sn.dex.fillna("").unique().tolist());dex=st.selectbox("DEX / 账户分区",dexes,format_func=lambda x:x or "默认 Perp DEX",key="v22_dex_"+address)
    s=sn[sn.dex.fillna("")==dex].copy().sort_values("time_ms").drop_duplicates("time_ms",keep="last")
    for c in ["account_value","total_ntl_pos","total_margin_used","withdrawable"]:s[c]=pd.to_numeric(s[c],errors="coerce")
    s["economic_leverage"]=s.apply(lambda r:abs(r.total_ntl_pos)/r.account_value if pd.notna(r.account_value) and r.account_value>0 and pd.notna(r.total_ntl_pos) else None,axis=1)
    s["peak_equity"]=s.account_value.cummax();s["drawdown_pct"]=(s.account_value/s.peak_equity-1)*100;last=s.iloc[-1];dd=s.drawdown_pct.dropna();lev=s.economic_leverage.dropna()
    margin=(s.total_margin_used/s.account_value*100).replace([float("inf"),-float("inf")],pd.NA).dropna()
    m=st.columns(5);m[0].metric("最新账户权益",f"USD {last.account_value:,.2f}" if pd.notna(last.account_value) else "—");m[1].metric("采样区间最大回撤",f"{abs(dd.min()):.2f}%" if len(dd) else "—");m[2].metric("当前经济杠杆",f"{last.economic_leverage:.2f}x" if pd.notna(last.economic_leverage) else "—");m[3].metric("采样最高经济杠杆",f"{lev.max():.2f}x" if len(lev) else "—");m[4].metric("保证金使用率峰值",f"{margin.max():.1f}%" if len(margin) else "—")
    s["采样时间 UTC"]=pd.to_datetime(s.time_ms,unit="ms",utc=True);st.subheader("账户权益曲线");st.line_chart(s.set_index("采样时间 UTC")[["account_value"]],use_container_width=True);st.subheader("经济杠杆与回撤");st.line_chart(s.set_index("采样时间 UTC")[["economic_leverage","drawdown_pct"]],use_container_width=True)
    args=[address,dex,address,dex]
    sql="""SELECT p.* FROM positions p WHERE p.address=? AND p.dex=? AND p.id IN (SELECT MAX(id) FROM positions WHERE address=? AND dex=? GROUP BY coin)"""
    if selected_coin!="全部合约":sql+=" AND p.coin=?";args.append(selected_coin)
    p=q(sql+" ORDER BY ABS(COALESCE(p.position_value,0)) DESC",args);p=p[pd.to_numeric(p.szi,errors="coerce").fillna(0)!=0] if not p.empty else p
    st.subheader("当前持仓风险")
    if p.empty:st.info("当前筛选下没有非零持仓。")
    else:
        p=p.copy();p["方向"]=p.szi.apply(lambda x:"多" if float(x)>0 else "空")
        st.dataframe(p[["coin","方向","szi","entry_px","position_value","margin_used","leverage_setting","leverage_type","liquidation_px","return_on_equity","time_ms"]].rename(columns={"coin":"合约","szi":"数量","entry_px":"开仓均价","position_value":"名义价值 USD","margin_used":"保证金 USD","leverage_setting":"杠杆设置","leverage_type":"保证金模式","liquidation_px":"预估强平价","return_on_equity":"ROE","time_ms":"快照时间戳"}),use_container_width=True,hide_index=True)
    ledger=q("SELECT time_ms,event_type,amount,hash FROM ledger_updates WHERE address=? ORDER BY time_ms DESC LIMIT 300",(address,));st.subheader("最近资金流水（非资金费事件）")
    if ledger.empty:st.info("暂无账本事件。")
    else:
        ledger["时间 UTC"]=pd.to_datetime(ledger.time_ms,unit="ms",utc=True).astype(str);st.dataframe(ledger[["时间 UTC","event_type","amount","hash"]],use_container_width=True,hide_index=True)
    st.warning("最大回撤仅按已保存权益快照计算；经济杠杆 = 总名义仓位绝对值 ÷ 账户权益，不等于交易所设置杠杆。不同 DEX 分开统计。资金流水未调整权益曲线，资金费未计入周期净盈亏。")
def account_page(address):
    st.subheader("账户与数据");s=q("SELECT * FROM snapshots WHERE address=? ORDER BY time_ms DESC LIMIT 100",(address,))
    if not s.empty:
        s["采样时间 UTC"]=pd.to_datetime(s.time_ms,unit="ms",utc=True).astype(str)
        st.dataframe(s[["采样时间 UTC","dex","account_value","total_ntl_pos","total_margin_used","withdrawable"]].rename(columns={"dex":"DEX","account_value":"账户权益 USD","total_ntl_pos":"名义仓位 USD","total_margin_used":"保证金使用 USD","withdrawable":"可提取 USD"}),use_container_width=True,hide_index=True)
    f=q("SELECT COUNT(*) n,MIN(time_ms) first,MAX(time_ms) last FROM fills WHERE address=?",(address,)).iloc[0];c=q("SELECT COUNT(*) n FROM trade_cycles WHERE address=?",(address,)).iloc[0];l=q("SELECT COUNT(*) n FROM ledger_updates WHERE address=?",(address,)).iloc[0]
    m=st.columns(4);m[0].metric("成交记录",int(f.n));m[1].metric("交易周期",int(c.n));m[2].metric("账本事件",int(l.n));m[3].metric("账户快照",len(s))
    st.caption(f"首笔成交：{fmt(f['first'])} · 最近成交：{fmt(f['last'])}")
    st.info("这里展示实际采集到的成交、快照与账本事件。历史成交补录不能反推出过去账户权益、杠杆或强平风险；缺失快照不会用估算值填充。")
def wallet_admin():
    st.subheader("钱包管理");st.caption("停用只停止后续采集，不删除历史成交、快照和交易周期。")
    with st.form("v22_add_wallet",clear_on_submit=True):
        a=st.text_input("钱包地址",placeholder="0x + 40 位十六进制");name=st.text_input("钱包标签");note=st.text_input("备注");ok=st.form_submit_button("添加钱包",type="primary")
        if ok:
            if not ADDR_RE.fullmatch(a.strip()):st.error("钱包地址格式不正确。")
            else:save_wallet(DB_PATH,a,name,True,note);st.success("已添加，采集器下一轮自动读取。");st.rerun()
    if wallets:
        st.dataframe(pd.DataFrame([{"标签":label(w),"地址":w["address"],"状态":"启用" if w["enabled"] else "停用","钉钉提醒":"开启" if w.get("notify_enabled") else "关闭","备注":w["notes"],"添加时间":w["added_at"]} for w in wallets]),use_container_width=True,hide_index=True)
        with st.form("v22_wallet_toggle"):
            a=st.selectbox("选择钱包",[w["address"] for w in wallets],format_func=lambda x:next((label(w) for w in wallets if w["address"]==x),x));cur=next(w for w in wallets if w["address"]==a);enabled=st.toggle("启用监控",value=bool(cur["enabled"]));notify=st.toggle("钉钉提醒此钱包",value=bool(cur.get("notify_enabled",0)));ok=st.form_submit_button("保存状态")
            if ok:set_wallet_enabled(DB_PATH,a,enabled);set_wallet_notify(DB_PATH,a,notify);st.success("钱包设置已更新。");st.rerun()

def dingtalk_page():
    st.subheader("钉钉通知设置")
    st.caption("只对钱包管理中单独开启提醒的钱包推送。每笔成交会发送 A 模式逐笔提醒；同一钱包、DEX、合约及持仓方向在连续成交静默 10 秒后，另发送 B 模式合并提醒。历史补录仅对最近 3 分钟内的新成交提醒，避免首次同步刷屏。")
    settings=get_dingtalk_settings(DB_PATH)
    configured=bool(settings.get("webhook"))
    st.write("机器人状态："+("已配置" if configured else "尚未配置"))
    with st.form("dingtalk_settings_form"):
        webhook=st.text_input("钉钉自定义机器人 Webhook",placeholder="https://oapi.dingtalk.com/robot/send?access_token=...",help="留空并保存不会覆盖已有地址。")
        secret=st.text_input("加签密钥（如机器人启用了加签）",type="password",placeholder="留空表示保持现有密钥")
        clear_secret=st.checkbox("清除现有加签密钥（机器人未启用加签时使用）")
        save=st.form_submit_button("保存钉钉配置",type="primary")
        if save:
            if webhook.strip() and not webhook.strip().startswith("https://"):
                st.error("Webhook 必须以 https:// 开头。")
            else:
                if webhook.strip():set_dingtalk_setting(DB_PATH,"webhook",webhook.strip())
                if clear_secret:set_dingtalk_setting(DB_PATH,"secret","")
                elif secret.strip():set_dingtalk_setting(DB_PATH,"secret",secret.strip())
                st.success("配置已保存。")
                st.rerun()
    c1,c2=st.columns(2)
    with c1:
        if st.button("发送测试消息",disabled=not configured):
            current=get_dingtalk_settings(DB_PATH)
            try:
                send_markdown(current["webhook"],current.get("secret",""),"Hyperliquid 机器人测试","### 钉钉通知测试成功\n你的 Hyperliquid 钱包监控系统已连接钉钉。")
                st.success("测试消息已发送，请检查钉钉群。")
            except Exception as e:st.error("发送失败："+str(e))
    with c2:
        if st.button("清除机器人配置",disabled=not configured):
            set_dingtalk_setting(DB_PATH,"webhook","");set_dingtalk_setting(DB_PATH,"secret","")
            st.success("钉钉配置已清除。");st.rerun()
    status=get_status(DB_PATH)
    st.caption("最近成功推送："+status.get("dingtalk_last_success_utc","尚无记录"))
    if status.get("dingtalk_last_error"):st.error("最近推送错误："+status["dingtalk_last_error"])
    st.markdown("**提醒内容**\n\n- **模式 A｜逐笔成交：** 每个 fill 单独推送，保留执行细节。\n- **模式 B｜合并仓位：** 同钱包、同 DEX、同合约、同持仓方向的连续成交合并，展示笔数、累计数量、加权均价和仓位变化；最后一笔成交后静默 10 秒发送。\n\n两种模式同时启用；钱包管理里的提醒开关控制该钱包是否同时接收两种提醒。")
    st.info("Webhook 和加签密钥保存在服务器 SQLite 数据库中，不写入 GitHub 源码；请勿把机器人地址或密钥发到公开仓库。")

if page=="全局总览":global_page()
elif page=="钱包管理":wallet_admin()
elif page=="钉钉通知":dingtalk_page()
elif wallet is None:header("尚未添加钱包","请先在钱包管理中添加一个地址。");wallet_admin()
elif page=="钱包概览":wallet_home(wallet)
elif page=="持仓与交易":market_trade_page(wallet["address"],coin)
elif page=="实时交易":live_page(wallet["address"],coin)
elif page=="交易分析":analysis_page(wallet["address"],coin)
elif page=="风险分析":risk_page(wallet["address"],coin)
elif page=="账户与数据":account_page(wallet["address"])
elif page=="系统状态":
    header("系统与采集状态","采集器独立运行；此页面只展示状态，不修改采集配置。")
    m=st.columns(5);m[0].metric("采集器",status.get("collector_status","未知"));m[1].metric("WebSocket",status.get("websocket_status","未知"));m[2].metric("WS覆盖钱包",status.get("websocket_wallets","0"));m[3].metric("启用钱包",sum(bool(w["enabled"]) for w in wallets));m[4].metric("最近成功采集",status.get("last_success_utc","—"))
    if status.get("last_error"):st.error("最近采集错误："+status["last_error"])
    with connect(DB_PATH) as db:counts={t:db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ["wallets","fills","snapshots","positions","ledger_updates","trade_cycles"]}
    st.dataframe(pd.DataFrame([{"数据表":k,"记录数":v} for k,v in counts.items()]),use_container_width=True,hide_index=True)
    st.caption("Dashboard 负责展示和钱包管理；collector 独立常驻运行。")
