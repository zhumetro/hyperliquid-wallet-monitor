from __future__ import annotations
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import streamlit as st

from db import connect, init_db, list_wallets, save_wallet, set_wallet_enabled, get_status
from auth import ensure_authenticated, require_login

ROOT = Path(__file__).resolve().parent
CFG = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
DB_PATH = str(ROOT / CFG.get('database_path', 'data/monitor.db'))
ADDR_RE = re.compile(r'^0x[a-fA-F0-9]{40}$')
EPS = 1e-10

st.set_page_config(page_title='Hyperliquid Trader Monitor V2', page_icon='📡', layout='wide')
require_login()
init_db(DB_PATH)


def query_df(sql: str, params=()) -> pd.DataFrame:
    with connect(DB_PATH) as db:
        return pd.read_sql_query(sql, db, params=params)


def wallet_options():
    rows = list_wallets(DB_PATH)
    return rows, {w['address']: (w['label'] or w['address'][:12] + '…') for w in rows}


def fmt_time(value):
    if pd.isna(value) or value is None:
        return '—'
    try:
        return pd.to_datetime(int(value), unit='ms', utc=True).strftime('%Y-%m-%d %H:%M:%S UTC')
    except Exception:
        return '—'


def classify_fill(row):
    """Infer action from explicit dir; use startPosition + side to distinguish partial/full closes."""
    direction = str(row.get('dir') or '').strip()
    d = direction.lower()
    before = after = None
    try:
        before = float(row.get('start_position'))
        qty = abs(float(row.get('sz') or 0))
        side = str(row.get('side') or '').upper()
        delta = qty if side in ('B', 'BUY') else -qty if side in ('A', 'SELL') else 0.0
        after = before + delta
    except (TypeError, ValueError):
        pass

    if 'liquidat' in d:
        return '强平相关'
    if 'open' in d and 'long' in d:
        return '开多'
    if 'open' in d and 'short' in d:
        return '开空'
    if 'close' in d and 'long' in d:
        if before is not None and after is not None:
            return '平多' if abs(after) < EPS else ('反手：平多开空' if after < -EPS else '减多')
        return '平多/减多（待核验）'
    if 'close' in d and 'short' in d:
        if before is not None and after is not None:
            return '平空' if abs(after) < EPS else ('反手：平空开多' if after > EPS else '减空')
        return '平空/减空（待核验）'
    if 'long' in d or 'short' in d:
        return direction

    if before is None or after is None:
        return '方向/动作待核验'
    if abs(before) < EPS and abs(after) < EPS:
        return '方向/动作待核验'
    if abs(before) < EPS:
        return '开多' if after > 0 else '开空'
    if before > 0:
        if after > before + EPS: return '加多'
        if after > EPS: return '减多'
        if after < -EPS: return '反手：平多开空'
        return '平多'
    else:
        if after < before - EPS: return '加空'
        if after < -EPS: return '减空'
        if after > EPS: return '反手：平空开多'
        return '平空'


def add_fill_labels(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    df = df.copy()
    df['action'] = df.apply(classify_fill, axis=1)
    df['side_label'] = df['side'].map({'B': '买入', 'A': '卖出'}).fillna(df['side'].astype(str))
    df['notional'] = pd.to_numeric(df['px'], errors='coerce').fillna(0) * pd.to_numeric(df['sz'], errors='coerce').fillna(0)
    df['time_label'] = pd.to_datetime(df['time_ms'], unit='ms', utc=True).dt.strftime('%Y-%m-%d %H:%M:%S')
    df['wallet_label'] = df.apply(lambda r: r.get('label') or str(r.get('address', ''))[:12] + '…', axis=1)
    return df


def render_live_page(fixed_wallet=None):
    st.subheader('实时交易记录')
    st.caption('数据来自数据库中的用户级 WebSocket 成交和 REST 历史补录；页面每 5 秒自动刷新。')

    @st.fragment(run_every='5s')
    def live_panel():
        ensure_authenticated()
        wallets, labels = wallet_options()
        c1, c2, c3, c4 = st.columns([1.5, 1, 1, 1])
        if fixed_wallet:
            selected_wallet = fixed_wallet
            with c1:
                st.markdown('**当前研究钱包**')
                st.caption(labels.get(fixed_wallet, fixed_wallet[:12] + '…'))
        else:
            with c1:
                selected_wallet = st.selectbox('钱包筛选', ['全部钱包'] + [w['address'] for w in wallets],
                                               format_func=lambda x: '全部钱包' if x == '全部钱包' else labels.get(x, x[:12]), key='live_wallet')
        with c2:
            period = st.selectbox('时间范围', ['最近1小时', '最近6小时', '最近24小时', '最近7天', '全部记录'], index=2, key='live_period')
        with c3:
            action_filter = st.selectbox('行为类型', ['全部行为', '开仓', '加仓', '减仓', '平仓', '反手', '其他/待核验'], key='live_action')
        coin_sql = 'SELECT DISTINCT coin FROM fills'
        coin_params = ()
        if selected_wallet != '全部钱包':
            coin_sql += ' WHERE address=?'
            coin_params = (selected_wallet,)
        coin_rows = query_df(coin_sql + ' ORDER BY coin', coin_params)
        coin_options = ['全部合约'] + (coin_rows.coin.dropna().tolist() if not coin_rows.empty else [])
        with c4:
            selected_coin = st.selectbox('合约筛选', coin_options, key='live_coin_' + ('wallet' if fixed_wallet else 'global'))

        where, params = [], []
        if selected_wallet != '全部钱包':
            where.append('f.address=?'); params.append(selected_wallet)
        if selected_coin != '全部合约':
            where.append('f.coin=?'); params.append(selected_coin)
        windows = {'最近1小时': 3600000, '最近6小时': 21600000, '最近24小时': 86400000, '最近7天': 604800000}
        if period in windows:
            where.append('f.time_ms>=?'); params.append(int(datetime.now(timezone.utc).timestamp() * 1000) - windows[period])
        sql = 'SELECT f.*,w.label FROM fills f LEFT JOIN wallets w ON w.address=f.address'
        if where: sql += ' WHERE ' + ' AND '.join(where)
        sql += ' ORDER BY f.time_ms DESC,f.id DESC LIMIT 3000'
        df = add_fill_labels(query_df(sql, params))
        if not df.empty:
            if action_filter != '全部行为':
                if action_filter == '开仓': df = df[df.action.str.startswith('开')]
                elif action_filter == '加仓': df = df[df.action.str.startswith('加')]
                elif action_filter == '减仓': df = df[df.action.str.startswith('减')]
                elif action_filter == '平仓': df = df[df.action.str.startswith('平')]
                elif action_filter == '反手': df = df[df.action.str.startswith('反手')]
                else: df = df[df.action.str.contains('待核验|强平', regex=True)]

        total = len(df)
        m = st.columns(4)
        m[0].metric('当前筛选成交', f'{total:,}')
        m[1].metric('买入成交', f'{int((df.side_label == "买入").sum()):,}' if total else '0')
        m[2].metric('卖出成交', f'{int((df.side_label == "卖出").sum()):,}' if total else '0')
        m[3].metric('涉及钱包', f'{df.address.nunique() if total else 0}')
        if df.empty:
            st.info('当前筛选条件下没有成交记录。请确认采集器正在运行，并且钱包已启用。')
            return
        display = df.rename(columns={
            'time_label': '成交时间 UTC', 'wallet_label': '钱包标签', 'address': '钱包地址',
            'dex': 'DEX', 'coin': '合约', 'action': '行为类型', 'side_label': '买卖方向',
            'px': '成交价格', 'sz': '成交数量', 'notional': '成交名义价值 USD',
            'closed_pnl': '本次已实现盈亏', 'fee': '手续费', 'fee_token': '手续费币种',
            'start_position': '成交前仓位数量', 'tid': '成交ID', 'oid': '订单ID', 'hash': '交易哈希'
        })
        cols = ['成交时间 UTC','钱包标签','钱包地址','DEX','合约','行为类型','买卖方向','成交价格','成交数量','成交名义价值 USD','本次已实现盈亏','手续费','手续费币种','成交前仓位数量','成交ID','订单ID']
        st.dataframe(display[cols], use_container_width=True, hide_index=True, height=480)
        st.caption('行为类型优先采用交易所 dir 字段；缺失时根据 startPosition、side 和数量推断。反手成交可能同时包含平仓和反向开仓，需结合交易周期核验。')
        labels_by_id = {int(r['id']): f"{r['time_label']} | {r['wallet_label']} | {r['coin']} | {r['action']}" for _, r in df.head(500).iterrows()}
        if labels_by_id:
            chosen = st.selectbox('查看单笔成交原始详情', list(labels_by_id), format_func=lambda x: labels_by_id[x], key='live_detail')
            raw = df.loc[df.id == chosen, 'raw_json']
            if not raw.empty:
                with st.expander('展开原始成交数据'):
                    try: st.json(json.loads(raw.iloc[0]))
                    except Exception: st.code(str(raw.iloc[0]))

    live_panel()


def render_trade_analysis(fixed_wallet=None):
    st.subheader('交易分析')
    st.caption('以交易周期重建结果为基础；净盈亏暂按已实现盈亏减手续费计算，尚未分摊资金费。')
    wallets, labels = wallet_options()
    c1, c2 = st.columns(2)
    if fixed_wallet:
        selected_wallet = fixed_wallet
        with c1:
            st.markdown('**当前研究钱包**')
            st.caption(labels.get(fixed_wallet, fixed_wallet[:12] + '…'))
    else:
        with c1:
            selected_wallet = st.selectbox('选择钱包', ['全部钱包'] + [w['address'] for w in wallets],
                                           format_func=lambda x: '全部钱包' if x == '全部钱包' else labels.get(x, x[:12]), key='ta_wallet')
    coin_sql = 'SELECT DISTINCT coin FROM trade_cycles'
    coin_params = ()
    if selected_wallet != '全部钱包':
        coin_sql += ' WHERE address=?'
        coin_params = (selected_wallet,)
    coin_values = query_df(coin_sql + ' ORDER BY coin', coin_params)
    coins = ['全部合约'] + (coin_values.coin.dropna().tolist() if not coin_values.empty else [])
    with c2:
        selected_coin = st.selectbox('选择合约', coins, key='ta_coin_' + ('wallet' if fixed_wallet else 'global'))
    where, params = [], []
    if selected_wallet != '全部钱包': where.append('address=?'); params.append(selected_wallet)
    if selected_coin != '全部合约': where.append('coin=?'); params.append(selected_coin)
    sql = 'SELECT * FROM trade_cycles'
    if where: sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY COALESCE(end_time_ms,start_time_ms),id'
    cycles = query_df(sql, params)
    if cycles.empty:
        st.info('暂无交易周期。采集到成交后，采集器会自动重建交易周期。')
        return
    cycles = cycles.copy()
    cycles['net_pnl'] = pd.to_numeric(cycles.realized_pnl, errors='coerce').fillna(0) - pd.to_numeric(cycles.fees, errors='coerce').fillna(0)
    closed = cycles[cycles.status == 'CLOSED'].copy()
    wins = closed[closed.net_pnl > 0]
    losses = closed[closed.net_pnl < 0]
    total_net = closed.net_pnl.sum()
    win_rate = (len(wins) / len(closed) * 100) if len(closed) else 0
    gross_win = wins.net_pnl.sum()
    gross_loss = abs(losses.net_pnl.sum())
    pf = gross_win / gross_loss if gross_loss > 0 else None
    avg_win = wins.net_pnl.mean() if len(wins) else 0
    avg_loss = losses.net_pnl.mean() if len(losses) else 0
    metrics = st.columns(5)
    metrics[0].metric('已完成交易周期', f'{len(closed):,}')
    metrics[1].metric('胜率', f'{win_rate:.1f}%')
    metrics[2].metric('净盈亏（扣手续费）', f'${total_net:,.2f}')
    metrics[3].metric('盈亏比（Profit Factor）', f'{pf:.2f}' if pf is not None else '∞ / 无亏损样本')
    metrics[4].metric('未平仓周期', f'{int((cycles.status != "CLOSED").sum()):,}')

    if len(closed):
        closed['end_time'] = pd.to_datetime(closed.end_time_ms, unit='ms', utc=True)
        closed = closed.sort_values(['end_time','id'])
        closed['cumulative_net'] = closed.net_pnl.cumsum()
        chart = closed.set_index('end_time')[['cumulative_net']]
        st.markdown('**累计已完成交易净盈亏**')
        st.line_chart(chart, use_container_width=True)
        c1, c2, c3 = st.columns(3)
        c1.metric('平均盈利周期', f'${avg_win:,.2f}' if len(wins) else '—')
        c2.metric('平均亏损周期', f'${avg_loss:,.2f}' if len(losses) else '—')
        c3.metric('盈利 / 亏损周期', f'{len(wins)} / {len(losses)}')

        st.markdown('**不同合约的盈利贡献**')
        by_coin = closed.groupby('coin', dropna=False).agg(周期数=('id','count'),净盈亏=('net_pnl','sum'),胜率=('net_pnl',lambda s: (s > 0).mean()*100)).reset_index().sort_values('净盈亏', ascending=False)
        st.dataframe(by_coin, use_container_width=True, hide_index=True)

        st.markdown('**持仓时间统计**')
        timed = closed.dropna(subset=['end_time_ms']).copy()
        timed['持仓小时'] = (pd.to_numeric(timed.end_time_ms) - pd.to_numeric(timed.start_time_ms)) / 3600000
        if not timed.empty:
            st.dataframe(timed.groupby('coin').agg(交易周期数=('id','count'),平均持仓小时=('持仓小时','mean'),最长持仓小时=('持仓小时','max')).reset_index(), use_container_width=True, hide_index=True)

    st.markdown('**完整交易周期明细**')
    view = cycles.copy()
    view['开仓时间 UTC'] = pd.to_datetime(view.start_time_ms, unit='ms', utc=True).astype(str)
    view['平仓时间 UTC'] = pd.to_datetime(view.end_time_ms, unit='ms', utc=True, errors='coerce').astype(str).replace('NaT','未平仓')
    view['净盈亏（未扣资金费）'] = view.net_pnl
    view = view.rename(columns={'address':'钱包','dex':'DEX','coin':'合约','direction':'方向','avg_entry_px':'加权开仓均价','exit_avg_px':'加权退出均价','opened_size':'累计开仓数量','closed_size':'累计平仓数量','realized_pnl':'已实现盈亏','fees':'手续费','status':'状态','fill_count':'成交条数','raw_note':'重建备注'})
    cols = ['钱包','DEX','合约','方向','开仓时间 UTC','平仓时间 UTC','加权开仓均价','加权退出均价','累计开仓数量','累计平仓数量','已实现盈亏','手续费','净盈亏（未扣资金费）','状态','成交条数','重建备注']
    st.dataframe(view[cols], use_container_width=True, hide_index=True, height=420)
    st.warning('交易周期重建依赖历史成交完整性和 startPosition。若监控开始时已有持仓、历史成交缺失或出现仓位断点，周期均价、持仓时长和盈亏归属可能不完整；请重点检查“重建备注”。')


def render_risk_analysis(fixed_wallet=None):
    st.subheader('风险分析')
    st.caption('账户权益和持仓来自定时 REST 快照；图表仅反映实际保存的采样点，不代表连续逐笔历史。')
    wallets, labels = wallet_options()
    if not wallets:
        st.info('请先在钱包管理中添加钱包。')
        return
    if fixed_wallet:
        selected_wallet = fixed_wallet
        st.caption('当前研究钱包：' + labels.get(fixed_wallet, fixed_wallet[:12] + '…'))
    else:
        selected_wallet = st.selectbox('选择钱包', [w['address'] for w in wallets], format_func=lambda x: labels.get(x, x[:12]), key='ra_wallet')
    snaps = query_df('SELECT * FROM snapshots WHERE address=? ORDER BY time_ms', (selected_wallet,))
    if snaps.empty:
        st.info('该钱包暂无账户快照。请确认采集器运行，并等待账户状态轮询。')
        return
    dexes = sorted(snaps.dex.fillna('').unique().tolist())
    selected_dex = st.selectbox('DEX / 账户分区', dexes, format_func=lambda x: x if x else '默认 Perp DEX', key='ra_dex')
    snap = snaps[snaps.dex.fillna('') == selected_dex].copy().sort_values('time_ms')
    snap = snap.drop_duplicates(subset=['time_ms'], keep='last')
    for col in ['account_value','total_ntl_pos','total_margin_used','withdrawable']:
        snap[col] = pd.to_numeric(snap[col], errors='coerce')
    snap['economic_leverage'] = snap.apply(lambda r: abs(r.total_ntl_pos) / r.account_value if pd.notna(r.account_value) and r.account_value > 0 and pd.notna(r.total_ntl_pos) else None, axis=1)
    snap['peak_equity'] = snap.account_value.cummax()
    snap['drawdown_pct'] = (snap.account_value / snap.peak_equity - 1) * 100
    valid_dd = snap.drawdown_pct.dropna()
    max_dd = abs(valid_dd.min()) if len(valid_dd) else None
    latest = snap.iloc[-1]
    peak_lev = snap.economic_leverage.max()
    peak_margin = snap.apply(lambda r: r.total_margin_used / r.account_value * 100 if pd.notna(r.account_value) and r.account_value > 0 and pd.notna(r.total_margin_used) else None, axis=1).max()
    m = st.columns(5)
    m[0].metric('最新账户权益', f"${latest.account_value:,.2f}" if pd.notna(latest.account_value) else '—')
    m[1].metric('采样区间最大回撤', f'{max_dd:.2f}%' if max_dd is not None else '—')
    m[2].metric('当前经济杠杆', f'{latest.economic_leverage:.2f}x' if pd.notna(latest.economic_leverage) else '—')
    m[3].metric('采样最高经济杠杆', f'{peak_lev:.2f}x' if pd.notna(peak_lev) else '—')
    m[4].metric('保证金使用率峰值', f'{peak_margin:.1f}%' if pd.notna(peak_margin) else '—')

    st.markdown('**账户权益曲线（快照采样）**')
    equity = snap.dropna(subset=['account_value']).copy()
    if not equity.empty:
        equity['采样时间 UTC'] = pd.to_datetime(equity.time_ms, unit='ms', utc=True)
        st.line_chart(equity.set_index('采样时间 UTC')[['account_value']], use_container_width=True)
    st.markdown('**经济杠杆与回撤变化**')
    risk_chart = snap.copy()
    risk_chart['采样时间 UTC'] = pd.to_datetime(risk_chart.time_ms, unit='ms', utc=True)
    chart_cols = [c for c in ['economic_leverage','drawdown_pct'] if risk_chart[c].notna().any()]
    if chart_cols: st.line_chart(risk_chart.set_index('采样时间 UTC')[chart_cols], use_container_width=True)

    st.markdown('**最新账户与保证金数据**')
    st.dataframe(pd.DataFrame([{
        '账户权益 USD': latest.account_value, '总名义仓位 USD': latest.total_ntl_pos,
        '保证金使用 USD': latest.total_margin_used, '可提取 USD': latest.withdrawable,
        '快照时间 UTC': fmt_time(latest.time_ms)
    }]), use_container_width=True, hide_index=True)

    coin_rows = query_df('SELECT DISTINCT coin FROM positions WHERE address=? AND dex=? ORDER BY coin', (selected_wallet, selected_dex))
    coin_options = ['全部合约'] + (coin_rows.coin.dropna().tolist() if not coin_rows.empty else [])
    selected_coin = st.selectbox('持仓合约筛选', coin_options, key='ra_coin_' + ('wallet' if fixed_wallet else 'global'))
    positions = query_df('''SELECT p.* FROM positions p WHERE p.address=? AND p.dex=? AND p.id IN
        (SELECT MAX(id) FROM positions WHERE address=? AND dex=? GROUP BY coin) ORDER BY ABS(COALESCE(p.position_value,0)) DESC''',
        (selected_wallet, selected_dex, selected_wallet, selected_dex))
    if selected_coin != '全部合约' and not positions.empty:
        positions = positions[positions.coin == selected_coin]
    positions = positions[pd.to_numeric(positions.szi, errors='coerce').fillna(0) != 0] if not positions.empty else positions
    st.markdown('**当前持仓风险**')
    if positions.empty:
        st.info('当前没有非零持仓，或尚未采集到持仓快照。')
    else:
        positions = positions.copy()
        positions['方向'] = positions.szi.apply(lambda x: '多' if float(x) > 0 else '空')
        positions = positions.rename(columns={'coin':'合约','szi':'持仓数量','entry_px':'开仓均价','position_value':'名义价值 USD','margin_used':'仓位保证金 USD','leverage_setting':'杠杆设置','leverage_type':'保证金模式','liquidation_px':'预估强平价','return_on_equity':'ROE'})
        st.dataframe(positions[['合约','方向','持仓数量','开仓均价','名义价值 USD','仓位保证金 USD','杠杆设置','保证金模式','预估强平价','ROE','time_ms']].rename(columns={'time_ms':'快照时间戳 ms'}), use_container_width=True, hide_index=True)

    ledger = query_df('SELECT time_ms,event_type,amount,hash,raw_json FROM ledger_updates WHERE address=? ORDER BY time_ms DESC LIMIT 500', (selected_wallet,))
    st.markdown('**资金流水（最近500条）**')
    if ledger.empty:
        st.info('暂无已采集的非资金费账本事件。')
    else:
        ledger['事件时间 UTC'] = pd.to_datetime(ledger.time_ms, unit='ms', utc=True).astype(str)
        st.dataframe(ledger[['事件时间 UTC','event_type','amount','hash']].rename(columns={'event_type':'事件类型','amount':'金额（原始字段）','hash':'交易哈希'}), use_container_width=True, hide_index=True)

    st.warning('风险口径说明：最大回撤仅按当前数据库中该钱包、该 DEX 已保存的账户权益快照计算；若历史采集起点较晚或快照缺失，结果会低估真实历史风险。经济杠杆 = 总名义仓位绝对值 ÷ 账户权益，是计算值，不等于交易所杠杆设置。多 DEX 账户分开查看，避免把各分区账户权益错误相加。资金流水当前展示原始账本事件，尚未据此调整权益曲线；资金费率也尚未纳入周期净盈亏。')



def render_global_overview():
    st.subheader('全局监控总览')
    st.caption('先看系统整体运行与钱包分布；进入单个钱包后，再查看该交易员的独立档案。')
    wallets = list_wallets(DB_PATH)
    active = [w for w in wallets if w['enabled']]
    fills = query_df('SELECT COUNT(*) AS n, COUNT(DISTINCT address) AS wallets, MAX(time_ms) AS latest FROM fills')
    cycles = query_df("SELECT COUNT(*) AS n, SUM(CASE WHEN status='CLOSED' THEN 1 ELSE 0 END) AS closed, SUM(CASE WHEN status='OPEN' THEN 1 ELSE 0 END) AS opened FROM trade_cycles")
    metrics = st.columns(5)
    metrics[0].metric('钱包总数', f'{len(wallets):,}')
    metrics[1].metric('正在监控', f'{len(active):,}')
    metrics[2].metric('累计成交记录', f'{int(fills.iloc[0].n):,}' if not fills.empty else '0')
    metrics[3].metric('已完成交易周期', f'{int(cycles.iloc[0].closed or 0):,}' if not cycles.empty else '0')
    metrics[4].metric('未平仓交易周期', f'{int(cycles.iloc[0].opened or 0):,}' if not cycles.empty else '0')

    left, right = st.columns([1.2, 1])
    with left:
        st.markdown('**钱包监控列表**')
        if wallets:
            table = pd.DataFrame(wallets)[['label', 'address', 'enabled', 'added_at']]
            table = table.rename(columns={'label':'钱包标签','address':'钱包地址','enabled':'正在监控','added_at':'添加时间'})
            st.dataframe(table, use_container_width=True, hide_index=True)
        else:
            st.info('还没有添加钱包。请先进入“钱包管理”添加要研究的地址。')
    with right:
        st.markdown('**采集连接状态**')
        status = get_status(DB_PATH)
        st.metric('采集器', status.get('collector_status', '未启动'))
        st.metric('WebSocket', status.get('websocket_status', '未连接'))
        st.metric('WebSocket 钱包覆盖', f"{status.get('websocket_wallets', 0)}/10")
        if status.get('last_success_utc'):
            st.caption('最近成功采集：' + str(status.get('last_success_utc')))
        if status.get('last_error'):
            st.error(str(status['last_error']))

    st.markdown('**最近全局成交**')
    recent = query_df('''SELECT f.time_ms,w.label,f.address,f.dex,f.coin,f.side,f.px,f.sz,f.closed_pnl,f.fee
                         FROM fills f LEFT JOIN wallets w ON w.address=f.address
                         ORDER BY f.time_ms DESC,f.id DESC LIMIT 20''')
    if recent.empty:
        st.info('暂无成交记录。')
    else:
        recent['成交时间 UTC'] = pd.to_datetime(recent.time_ms, unit='ms', utc=True).astype(str)
        recent = recent.rename(columns={'label':'钱包标签','address':'钱包地址','dex':'DEX','coin':'合约','side':'方向','px':'成交价格','sz':'成交数量','closed_pnl':'已实现盈亏','fee':'手续费'})
        st.dataframe(recent[['成交时间 UTC','钱包标签','钱包地址','DEX','合约','方向','成交价格','成交数量','已实现盈亏','手续费']], use_container_width=True, hide_index=True)


def render_wallet_overview(address):
    wallets, labels = wallet_options()
    wallet = next((w for w in wallets if w['address'] == address), None)
    if not wallet:
        st.error('钱包不存在或已从钱包列表移除。')
        return
    label = labels.get(address, address[:12] + '…')
    st.subheader('钱包概览')
    st.markdown('**' + label + '**')
    st.code(address)
    fills = query_df('''SELECT COUNT(*) AS n, COUNT(DISTINCT coin) AS coins,
                        COALESCE(SUM(COALESCE(closed_pnl,0)),0) AS realized,
                        COALESCE(SUM(COALESCE(fee,0)),0) AS fees, MAX(time_ms) AS latest
                        FROM fills WHERE address=?''', (address,))
    cycles = query_df("SELECT * FROM trade_cycles WHERE address=? ORDER BY COALESCE(end_time_ms,start_time_ms),id", (address,))
    closed = cycles[cycles.status == 'CLOSED'].copy() if not cycles.empty else cycles
    if not closed.empty:
        closed['net_pnl'] = pd.to_numeric(closed.realized_pnl, errors='coerce').fillna(0) - pd.to_numeric(closed.fees, errors='coerce').fillna(0)
        win_rate = (closed.net_pnl > 0).mean() * 100
        net_pnl = closed.net_pnl.sum()
    else:
        win_rate, net_pnl = 0.0, 0.0
    positions = query_df('''SELECT p.* FROM positions p WHERE p.address=? AND p.id IN
        (SELECT MAX(id) FROM positions WHERE address=? GROUP BY dex,coin) ORDER BY ABS(COALESCE(p.position_value,0)) DESC''', (address, address))
    positions = positions[pd.to_numeric(positions.szi, errors='coerce').fillna(0) != 0] if not positions.empty else positions
    metrics = st.columns(5)
    metrics[0].metric('累计成交', f"{int(fills.iloc[0].n):,}")
    metrics[1].metric('已完成周期', f'{len(closed):,}')
    metrics[2].metric('周期胜率', f'{win_rate:.1f}%' if len(closed) else '—')
    metrics[3].metric('周期净盈亏', f'${net_pnl:,.2f}')
    metrics[4].metric('当前持仓数', f'{len(positions):,}')
    if not wallet['enabled']:
        st.warning('该钱包当前已暂停监控；历史数据仍保留。')
    st.caption(f"覆盖合约：{int(fills.iloc[0].coins or 0)} 个；最近成交：{fmt_time(fills.iloc[0].latest)}")
    st.markdown('**当前持仓**')
    if positions.empty:
        st.info('当前没有已采集到的非零持仓。')
    else:
        positions = positions.copy()
        positions['方向'] = positions.szi.apply(lambda x: '多' if float(x) > 0 else '空')
        positions = positions.rename(columns={'dex':'DEX','coin':'合约','szi':'持仓数量','entry_px':'开仓均价','position_value':'名义价值 USD','margin_used':'仓位保证金 USD','liquidation_px':'预估强平价','return_on_equity':'ROE'})
        st.dataframe(positions[['DEX','合约','方向','持仓数量','开仓均价','名义价值 USD','仓位保证金 USD','leverage_setting','leverage_type','预估强平价','ROE','time_ms']].rename(columns={'leverage_setting':'杠杆设置','leverage_type':'保证金模式','time_ms':'快照时间戳 ms'}), use_container_width=True, hide_index=True)
    st.markdown('**最近成交**')
    recent = query_df('SELECT time_ms,coin,side,dir,px,sz,closed_pnl,fee FROM fills WHERE address=? ORDER BY time_ms DESC,id DESC LIMIT 12', (address,))
    if recent.empty:
        st.info('该钱包尚无成交记录。')
    else:
        recent['成交时间 UTC'] = pd.to_datetime(recent.time_ms, unit='ms', utc=True).astype(str)
        recent = recent.rename(columns={'coin':'合约','side':'买卖方向','dir':'交易所动作标签','px':'成交价格','sz':'成交数量','closed_pnl':'已实现盈亏','fee':'手续费'})
        st.dataframe(recent[['成交时间 UTC','合约','买卖方向','交易所动作标签','成交价格','成交数量','已实现盈亏','手续费']], use_container_width=True, hide_index=True)
    if not closed.empty:
        closed['结束时间'] = pd.to_datetime(closed.end_time_ms, unit='ms', utc=True)
        closed = closed.sort_values(['结束时间','id'])
        closed['累计净盈亏'] = closed.net_pnl.cumsum()
        st.markdown('**该钱包累计已完成交易净盈亏**')
        st.line_chart(closed.set_index('结束时间')[['累计净盈亏']], use_container_width=True)
    st.info('净盈亏按已实现盈亏减手续费计算，尚未分摊资金费；胜率仅统计 CLOSED 周期。权益与回撤需依赖持续快照，不能由历史成交反推。')


def render_wallet_data(address):
    wallets, labels = wallet_options()
    st.subheader('账户与数据')
    st.caption('当前页面所有查询均限定在所选钱包；账户快照按 DEX 分区展示，不把不同账户权益简单相加。')
    fill_stats = query_df('SELECT COUNT(*) AS n, MIN(time_ms) AS first_ms, MAX(time_ms) AS last_ms FROM fills WHERE address=?', (address,))
    cycle_stats = query_df("SELECT COUNT(*) AS n FROM trade_cycles WHERE address=?", (address,))
    snapshot_stats = query_df('SELECT COUNT(*) AS n, MIN(time_ms) AS first_ms, MAX(time_ms) AS last_ms FROM snapshots WHERE address=?', (address,))
    position_stats = query_df('SELECT COUNT(*) AS n FROM positions WHERE address=?', (address,))
    ledger_stats = query_df('SELECT COUNT(*) AS n FROM ledger_updates WHERE address=?', (address,))
    m = st.columns(5)
    m[0].metric('成交记录', f"{int(fill_stats.iloc[0].n):,}")
    m[1].metric('交易周期', f"{int(cycle_stats.iloc[0].n):,}")
    m[2].metric('账户快照', f"{int(snapshot_stats.iloc[0].n):,}")
    m[3].metric('持仓快照', f"{int(position_stats.iloc[0].n):,}")
    m[4].metric('账本事件', f"{int(ledger_stats.iloc[0].n):,}")
    if not fill_stats.empty:
        st.caption(f"成交数据覆盖：{fmt_time(fill_stats.iloc[0].first_ms)} 至 {fmt_time(fill_stats.iloc[0].last_ms)}")
    if not snapshot_stats.empty:
        st.caption(f"账户快照覆盖：{fmt_time(snapshot_stats.iloc[0].first_ms)} 至 {fmt_time(snapshot_stats.iloc[0].last_ms)}")
    snaps = query_df('SELECT dex,time_ms,account_value,total_ntl_pos,total_margin_used,withdrawable FROM snapshots WHERE address=? ORDER BY time_ms DESC LIMIT 100', (address,))
    st.markdown('**最近账户状态快照**')
    if snaps.empty:
        st.info('暂无账户快照；请确认采集器运行。')
    else:
        snaps['采样时间 UTC'] = pd.to_datetime(snaps.time_ms, unit='ms', utc=True).astype(str)
        st.dataframe(snaps.rename(columns={'dex':'DEX','account_value':'账户权益 USD','total_ntl_pos':'总名义仓位 USD','total_margin_used':'保证金使用 USD','withdrawable':'可提取 USD'})[['采样时间 UTC','DEX','账户权益 USD','总名义仓位 USD','保证金使用 USD','可提取 USD']], use_container_width=True, hide_index=True)
    ledger = query_df('SELECT time_ms,event_type,amount,hash FROM ledger_updates WHERE address=? ORDER BY time_ms DESC LIMIT 200', (address,))
    st.markdown('**最近资金流水**')
    if ledger.empty:
        st.info('暂无已采集的账本事件。')
    else:
        ledger['事件时间 UTC'] = pd.to_datetime(ledger.time_ms, unit='ms', utc=True).astype(str)
        st.dataframe(ledger.rename(columns={'event_type':'事件类型','amount':'金额（原始字段）','hash':'交易哈希'})[['事件时间 UTC','事件类型','金额（原始字段）','交易哈希']], use_container_width=True, hide_index=True)
    st.caption('数据完整性提示：历史成交补录不等于历史权益快照补录；权益曲线、最大回撤和杠杆只覆盖数据库实际保存的快照区间。资金费率目前未分摊进交易周期净盈亏。')

st.title('Hyperliquid 多钱包研究系统 V2.2')
st.caption('全局监控与单钱包研究分离｜单钱包工作台统一筛选｜保留原有采集和历史数据')
status = get_status(DB_PATH)
wallets = list_wallets(DB_PATH)
active = [w for w in wallets if w['enabled']]
top = st.columns(5)
top[0].metric('监控钱包', len(active))
top[1].metric('钱包总数', len(wallets))
top[2].metric('WebSocket覆盖', f"{min(10, len(active))}/10")
top[3].metric('采集器', status.get('collector_status', '未启动'))
top[4].metric('WebSocket', status.get('websocket_status', '未连接'))
if status.get('last_error'):
    st.error('最近采集错误：' + str(status['last_error']))
if len(active) > 10:
    st.warning('同一公网 IP 的用户级订阅最多覆盖 10 个不同钱包；其余启用钱包仍通过 REST 补录/轮询。')

workspace = st.sidebar.radio('工作区', ['全局监控', '钱包研究', '系统与明细'], key='v22_workspace')
fixed_wallet = None
if workspace == '全局监控':
    section = st.sidebar.radio('全局监控', ['总览', '全部实时成交', '钱包管理'], key='v22_global_section')
    page = {'总览':'全局总览', '全部实时成交':'实时交易记录', '钱包管理':'钱包管理'}[section]
elif workspace == '钱包研究':
    if not wallets:
        st.info('当前还没有钱包。请先到“全局监控 → 钱包管理”添加钱包，再进入单钱包研究工作台。')
        page = None
    else:
        options = [w['address'] for w in wallets]
        selected = st.sidebar.selectbox('当前研究钱包', options,
            format_func=lambda x: next((w['label'] or x[:12] + '…' for w in wallets if w['address'] == x), x[:12] + '…'),
            key='v22_selected_wallet')
        fixed_wallet = selected
        current = next((w for w in wallets if w['address'] == selected), None)
        st.sidebar.caption(('监控中' if current and current['enabled'] else '已暂停') + ' · ' + selected[:10] + '…')
        section = st.sidebar.radio('钱包工作台', ['钱包概览', '实时交易', '交易分析', '风险分析', '账户与数据'], key='v22_wallet_section')
        page = {'钱包概览':'钱包概览', '实时交易':'钱包实时交易', '交易分析':'钱包交易分析',
                '风险分析':'钱包风险分析', '账户与数据':'账户与数据'}[section]
else:
    section = st.sidebar.radio('系统与明细', ['系统状态', '历史成交总表', '交易周期总表', '全局账户状态'], key='v22_system_section')
    page = {'系统状态':'系统状态', '历史成交总表':'历史成交', '交易周期总表':'交易周期', '全局账户状态':'账户状态'}[section]

if page == '全局总览':
    render_global_overview()

elif page == '钱包管理':
    st.subheader('钱包管理')
    with st.form('new_wallet', clear_on_submit=True):
        a = st.text_input('钱包地址', placeholder='0x + 40 位十六进制')
        label = st.text_input('标签')
        notes = st.text_input('备注')
        submit = st.form_submit_button('添加钱包')
        if submit:
            if not ADDR_RE.match(a.strip()): st.error('地址格式不正确')
            else:
                save_wallet(DB_PATH, a, label, True, notes)
                st.success('已添加；采集器下一轮自动读取，无需重启。')
                st.rerun()
    if wallets:
        st.dataframe(pd.DataFrame(wallets)[['address','label','enabled','notes','added_at']], use_container_width=True, hide_index=True)
        with st.form('toggle_wallet'):
            target = st.selectbox('选择钱包', [w['address'] for w in wallets], format_func=lambda x: next((w['label'] or x[:12] for w in wallets if w['address'] == x), x))
            enabled = st.toggle('启用监控', value=bool(next(w['enabled'] for w in wallets if w['address'] == target)))
            save = st.form_submit_button('保存状态')
            if save:
                set_wallet_enabled(DB_PATH, target, enabled)
                st.success('状态已更新；历史数据保留。')
                st.rerun()
    st.caption('暂停监控只停止后续采集，不删除历史成交、快照和交易周期。')

elif page == '实时交易记录':
    render_live_page()

elif page == '钱包概览':
    render_wallet_overview(fixed_wallet)

elif page == '钱包实时交易':
    render_live_page(fixed_wallet=fixed_wallet)

elif page == '钱包交易分析':
    render_trade_analysis(fixed_wallet=fixed_wallet)

elif page == '钱包风险分析':
    render_risk_analysis(fixed_wallet=fixed_wallet)

elif page == '账户与数据':
    render_wallet_data(fixed_wallet)

elif page == '交易分析':
    render_trade_analysis()

elif page == '风险分析':
    render_risk_analysis()

elif page == '账户状态':
    st.subheader('全局账户状态')
    with connect(DB_PATH) as db:
        snap = pd.read_sql_query('SELECT s.*,w.label FROM snapshots s LEFT JOIN wallets w ON w.address=s.address WHERE s.id IN (SELECT MAX(id) FROM snapshots GROUP BY address,dex) ORDER BY s.time_ms DESC', db)
        pos = pd.read_sql_query('SELECT p.*,w.label FROM positions p LEFT JOIN wallets w ON w.address=p.address WHERE p.id IN (SELECT MAX(id) FROM positions GROUP BY address,dex,coin) ORDER BY p.time_ms DESC', db)
    if not snap.empty:
        snap['快照时间UTC'] = pd.to_datetime(snap.time_ms, unit='ms', utc=True).astype(str)
        snap = snap.rename(columns={'label':'钱包标签','address':'钱包','dex':'DEX','account_value':'账户权益 USD','total_ntl_pos':'总名义仓位 USD','total_margin_used':'保证金使用 USD','withdrawable':'可提取 USD'})
        st.markdown('**账户级快照**')
        st.dataframe(snap[['钱包标签','钱包','DEX','账户权益 USD','总名义仓位 USD','保证金使用 USD','可提取 USD','快照时间UTC']], use_container_width=True, hide_index=True)
    if not pos.empty:
        pos['方向'] = pos.szi.apply(lambda x: '多' if x > 0 else ('空' if x < 0 else '空仓'))
        pos['快照时间UTC'] = pd.to_datetime(pos.time_ms, unit='ms', utc=True).astype(str)
        pos = pos.rename(columns={'label':'钱包标签','address':'钱包','dex':'DEX','coin':'合约','szi':'持仓数量','entry_px':'开仓均价','position_value':'名义价值 USD','margin_used':'仓位保证金 USD','leverage_setting':'杠杆设置','leverage_type':'保证金模式','liquidation_px':'预估强平价','return_on_equity':'ROE'})
        st.markdown('**各合约最新持仓**')
        st.dataframe(pos[['钱包标签','钱包','DEX','合约','方向','持仓数量','开仓均价','名义价值 USD','仓位保证金 USD','杠杆设置','保证金模式','预估强平价','ROE','快照时间UTC']], use_container_width=True, hide_index=True)
    st.info('账户状态来自 REST 轮询快照，不是每笔成交时的历史状态。杠杆设置与 Cross 模式下仓位保证金不能直接等同于逐笔实际经济杠杆。')

elif page == '历史成交':
    st.subheader('历史成交与补录结果')
    with connect(DB_PATH) as db:
        total = db.execute('SELECT COUNT(*) FROM fills').fetchone()[0]
        df = pd.read_sql_query('SELECT f.*,w.label FROM fills f LEFT JOIN wallets w ON w.address=f.address ORDER BY f.time_ms DESC LIMIT 10000', db)
    st.metric('数据库成交总数', f'{total:,}')
    if not df.empty:
        df['成交时间UTC'] = pd.to_datetime(df.time_ms, unit='ms', utc=True).astype(str)
        df = df.rename(columns={'label':'钱包标签','address':'钱包','dex':'DEX','coin':'合约','dir':'操作方向','px':'价格','sz':'数量','closed_pnl':'已实现盈亏','fee':'手续费','hash':'交易哈希'})
        st.dataframe(df[['成交时间UTC','钱包标签','钱包','DEX','合约','side','操作方向','价格','数量','已实现盈亏','手续费','交易哈希']], use_container_width=True, hide_index=True)
    st.caption('首次同步按 config.json 的 initial_history_days 回补；官方 userFillsByTime 历史查询范围有限，不能保证补齐任意久远历史。实时与补录成交通过唯一键去重。')

elif page == '交易周期':
    st.subheader('交易周期重建')
    with connect(DB_PATH) as db:
        df = pd.read_sql_query('SELECT t.*,w.label FROM trade_cycles t LEFT JOIN wallets w ON w.address=t.address ORDER BY start_time_ms DESC LIMIT 10000', db)
    if df.empty:
        st.info('暂无交易周期；采集到成交后自动重建。')
    else:
        df['开仓时间UTC'] = pd.to_datetime(df.start_time_ms, unit='ms', utc=True).astype(str)
        df['平仓时间UTC'] = pd.to_datetime(df.end_time_ms, unit='ms', utc=True).astype(str)
        df['净盈亏（未扣资金费）'] = df.realized_pnl - df.fees
        df = df.rename(columns={'label':'钱包标签','address':'钱包','dex':'DEX','coin':'合约','direction':'方向','avg_entry_px':'加权开仓均价','exit_avg_px':'加权退出均价','opened_size':'累计开仓数量','closed_size':'累计平仓数量','realized_pnl':'已实现盈亏','fees':'手续费','status':'状态','fill_count':'成交条数','raw_note':'重建备注'})
        st.dataframe(df[['钱包标签','钱包','DEX','合约','方向','开仓时间UTC','平仓时间UTC','加权开仓均价','加权退出均价','累计开仓数量','累计平仓数量','已实现盈亏','手续费','净盈亏（未扣资金费）','状态','成交条数','重建备注']], use_container_width=True, hide_index=True)
        st.caption('交易周期按成交方向、startPosition 和数量重建；当前净盈亏仅为已实现盈亏减手续费，尚未分摊资金费。历史起点缺失或仓位不连续时需人工核验。')

elif page == '系统状态':
    st.subheader('采集、补录和数据库状态')
    st.json(status)
    with connect(DB_PATH) as db:
        for table in ['wallets','fills','snapshots','positions','ledger_updates','trade_cycles']:
            st.metric(table, db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
    st.caption('collector 独立常驻运行；Streamlit 仅负责展示和管理。生产环境需定期备份 data/monitor.db。')
