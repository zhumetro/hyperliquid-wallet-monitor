from __future__ import annotations
import json,re
from pathlib import Path
import pandas as pd
import streamlit as st
from db import connect,init_db,list_wallets,save_wallet,set_wallet_enabled,get_status
ROOT=Path(__file__).resolve().parent;CFG=json.loads((ROOT/'config.json').read_text(encoding='utf-8'));DB_PATH=str(ROOT/CFG.get('database_path','data/monitor.db'));ADDR_RE=re.compile(r'^0x[a-fA-F0-9]{40}$')
st.set_page_config(page_title='Hyperliquid Trader Monitor V2',page_icon='📡',layout='wide');init_db(DB_PATH)
st.title('Hyperliquid 多钱包研究系统 V2.0');st.caption('用户级 WebSocket 实时成交 + REST 历史补录 + 账户状态快照 + 交易周期重建')
status=get_status(DB_PATH);wallets=list_wallets(DB_PATH);active=[w for w in wallets if w['enabled']]
c=st.columns(5);c[0].metric('启用钱包',len(active));c[1].metric('WebSocket覆盖',f'{min(10,len(active))}/10');c[2].metric('REST兜底钱包',max(0,len(active)-10));c[3].metric('采集器',status.get('collector_status','未启动'));c[4].metric('WebSocket',status.get('websocket_status','未连接'))
if status.get('last_error'):st.error('最近采集错误：'+status['last_error'])
if len(active)>10:st.warning('同一公网 IP 的用户级订阅最多覆盖 10 个不同钱包；其余启用钱包仍通过 REST 补录/轮询。')
page=st.sidebar.radio('功能页面',['钱包管理','账户状态','历史成交','交易周期','系统状态'])
if page=='钱包管理':
    st.subheader('钱包动态管理')
    with st.form('new_wallet',clear_on_submit=True):
        a=st.text_input('钱包地址',placeholder='0x + 40 位十六进制');label=st.text_input('标签');notes=st.text_input('备注');submit=st.form_submit_button('添加钱包')
        if submit:
            if not ADDR_RE.match(a.strip()):st.error('地址格式不正确')
            else:save_wallet(DB_PATH,a,label,True,notes);st.success('已添加；采集器下一轮自动读取，无需重启。');st.rerun()
    if wallets:
        st.dataframe(pd.DataFrame(wallets)[['address','label','enabled','notes','added_at']],use_container_width=True,hide_index=True)
        with st.form('toggle_wallet'):
            target=st.selectbox('选择钱包',[w['address'] for w in wallets],format_func=lambda x:next((w['label'] or x[:12] for w in wallets if w['address']==x),x));enabled=st.toggle('启用监控',value=bool(next(w['enabled'] for w in wallets if w['address']==target)));save=st.form_submit_button('保存状态')
            if save:set_wallet_enabled(DB_PATH,target,enabled);st.success('状态已更新；历史数据保留。');st.rerun()
    st.caption('停用钱包只停止后续采集，不删除历史成交、快照和交易周期。')
elif page=='账户状态':
    st.subheader('账户资产、持仓、保证金与杠杆')
    with connect(DB_PATH) as db:
        snap=pd.read_sql_query('SELECT s.*,w.label FROM snapshots s LEFT JOIN wallets w ON w.address=s.address WHERE s.id IN (SELECT MAX(id) FROM snapshots GROUP BY address,dex) ORDER BY s.time_ms DESC',db)
        pos=pd.read_sql_query('SELECT p.*,w.label FROM positions p LEFT JOIN wallets w ON w.address=p.address WHERE p.id IN (SELECT MAX(id) FROM positions GROUP BY address,dex,coin) ORDER BY p.time_ms DESC',db)
    if not snap.empty:
        snap['快照时间UTC']=pd.to_datetime(snap.time_ms,unit='ms',utc=True).astype(str);snap=snap.rename(columns={'label':'钱包标签','address':'钱包','dex':'DEX','account_value':'账户权益 USD','total_ntl_pos':'总名义仓位 USD','total_margin_used':'保证金使用 USD','withdrawable':'可提取 USD'});st.markdown('**账户级快照**');st.dataframe(snap[['钱包标签','钱包','DEX','账户权益 USD','总名义仓位 USD','保证金使用 USD','可提取 USD','快照时间UTC']],use_container_width=True,hide_index=True)
    if not pos.empty:
        pos['方向']=pos.szi.apply(lambda x:'多' if x>0 else ('空' if x<0 else '空仓'));pos['快照时间UTC']=pd.to_datetime(pos.time_ms,unit='ms',utc=True).astype(str);pos=pos.rename(columns={'label':'钱包标签','address':'钱包','dex':'DEX','coin':'合约','szi':'持仓数量','entry_px':'开仓均价','position_value':'名义价值 USD','margin_used':'仓位保证金 USD','leverage_setting':'杠杆设置','leverage_type':'保证金模式','liquidation_px':'预估强平价','return_on_equity':'ROE'});st.markdown('**各合约最新持仓**');st.dataframe(pos[['钱包标签','钱包','DEX','合约','方向','持仓数量','开仓均价','名义价值 USD','仓位保证金 USD','杠杆设置','保证金模式','预估强平价','ROE','快照时间UTC']],use_container_width=True,hide_index=True)
    st.info('账户状态来自 REST 轮询快照，不是每笔成交时的历史状态。杠杆设置与 Cross 模式下仓位保证金不能直接等同于逐笔实际经济杠杆。')
elif page=='历史成交':
    st.subheader('历史成交与补录结果')
    with connect(DB_PATH) as db:total=db.execute('SELECT COUNT(*) FROM fills').fetchone()[0];df=pd.read_sql_query('SELECT f.*,w.label FROM fills f LEFT JOIN wallets w ON w.address=f.address ORDER BY f.time_ms DESC LIMIT 10000',db)
    st.metric('数据库成交总数',f'{total:,}')
    if not df.empty:
        df['成交时间UTC']=pd.to_datetime(df.time_ms,unit='ms',utc=True).astype(str);df=df.rename(columns={'label':'钱包标签','address':'钱包','dex':'DEX','coin':'合约','dir':'操作方向','px':'价格','sz':'数量','closed_pnl':'已实现盈亏','fee':'手续费','hash':'交易哈希'});st.dataframe(df[['成交时间UTC','钱包标签','钱包','DEX','合约','side','操作方向','价格','数量','已实现盈亏','手续费','交易哈希']],use_container_width=True,hide_index=True)
    st.caption('首次同步按 config.json 的 initial_history_days 回补；官方 userFillsByTime 历史查询范围有限，不能保证补齐任意久远历史。实时与补录成交通过唯一键去重。')
elif page=='交易周期':
    st.subheader('交易周期重建')
    with connect(DB_PATH) as db:df=pd.read_sql_query('SELECT t.*,w.label FROM trade_cycles t LEFT JOIN wallets w ON w.address=t.address ORDER BY start_time_ms DESC LIMIT 10000',db)
    if df.empty:st.info('暂无交易周期；采集到成交后自动重建。')
    else:
        df['开仓时间UTC']=pd.to_datetime(df.start_time_ms,unit='ms',utc=True).astype(str);df['平仓时间UTC']=pd.to_datetime(df.end_time_ms,unit='ms',utc=True).astype(str);df['净盈亏（未扣资金费）']=df.realized_pnl-df.fees;df=df.rename(columns={'label':'钱包标签','address':'钱包','dex':'DEX','coin':'合约','direction':'方向','avg_entry_px':'加权开仓均价','exit_avg_px':'加权退出均价','opened_size':'累计开仓数量','closed_size':'累计平仓数量','realized_pnl':'已实现盈亏','fees':'手续费','status':'状态','fill_count':'成交条数','raw_note':'重建备注'});st.dataframe(df[['钱包标签','钱包','DEX','合约','方向','开仓时间UTC','平仓时间UTC','加权开仓均价','加权退出均价','累计开仓数量','累计平仓数量','已实现盈亏','手续费','净盈亏（未扣资金费）','状态','成交条数','重建备注']],use_container_width=True,hide_index=True)
        st.caption('交易周期按成交方向、startPosition 和数量重建；当前净盈亏仅为已实现盈亏减手续费，尚未分摊资金费。历史起点缺失或仓位不连续时需人工核验。')
elif page=='系统状态':
    st.subheader('采集、补录和数据库状态');st.json(status)
    with connect(DB_PATH) as db:
        for table in ['wallets','fills','snapshots','positions','ledger_updates','trade_cycles']:st.metric(table,db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
    st.caption('collector 独立常驻运行；Streamlit 仅负责展示和管理。生产环境需定期备份 data/monitor.db。')
