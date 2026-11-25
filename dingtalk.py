from __future__ import annotations

import base64
import hashlib
import hmac
import time
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests


def signed_webhook(webhook: str, secret: str = "") -> str:
    if not secret:
        return webhook
    parts = urlsplit(webhook)
    timestamp = str(int(time.time() * 1000))
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
    sign = base64.b64encode(digest).decode("utf-8")
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update({"timestamp": timestamp, "sign": sign})
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def send_markdown(webhook: str, secret: str, title: str, markdown: str, timeout: int = 10) -> None:
    if not webhook or not webhook.startswith("https://"):
        raise ValueError("钉钉 Webhook 必须是 HTTPS 地址")
    response = requests.post(
        signed_webhook(webhook, secret),
        json={"msgtype": "markdown", "markdown": {"title": title, "text": markdown}},
        timeout=timeout,
    )
    response.raise_for_status()
    data = response.json()
    if data.get("errcode") != 0:
        raise RuntimeError(f"钉钉返回错误：{data.get('errcode')} {data.get('errmsg', '')}")


def fill_markdown(fill: dict) -> tuple[str, str]:
    coin = str(fill.get("coin") or "未知资产")
    is_spot = coin.startswith("@") or "/" in coin
    side = str(fill.get("side") or "").upper()
    if side in ("B", "BUY"):
        side_label = "买入"
        signed_delta = 1
    elif side in ("A", "SELL"):
        side_label = "卖出"
        signed_delta = -1
    else:
        side_label = str(fill.get("side") or "未知")
        signed_delta = None

    raw_before = fill.get("startPosition")
    before = _number(raw_before) if raw_before not in (None, "") else None
    size = abs(_number(fill.get("sz")))
    after = (
        before + signed_delta * size
        if before is not None and signed_delta is not None
        else None
    )

    if after is None:
        action = "仓位变化待核验"
    elif abs(before) < 1e-10:
        action = "开多" if after > 0 else "开空" if after < 0 else "仓位变化待核验"
    elif before > 0:
        action = (
            "加多" if after > before + 1e-10
            else "减多" if after > 1e-10
            else "反手：平多开空" if after < -1e-10
            else "平多"
        )
    else:
        action = (
            "加空" if after < before - 1e-10
            else "减空" if after < -1e-10
            else "反手：平空开多" if after > 1e-10
            else "平空"
        )

    if is_spot:
        action = "现货买入" if side in ("B", "BUY") else "现货卖出" if side in ("A", "SELL") else "现货成交待核验"
    wallet = str(fill.get("wallet_label") or fill.get("address", ""))
    address = str(fill.get("address") or "")
    wallet_text = f"{wallet}（{address[:8]}…{address[-6:]}）" if wallet else address
    time_ms = int(fill.get("time", fill.get("timestamp", 0)) or 0)
    time_text = (
        datetime.fromtimestamp(time_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if time_ms else "时间未知"
    )
    px = _number(fill.get("px"))
    notional = px * size
    dex = str(fill.get("dex") or "")

    lines = [
        f"### Hyperliquid 交易提醒 · {coin} {side_label} · {action}",
        f"> 钱包：{wallet_text}",
        f"> 市场：现货交易对 {coin}" if is_spot else f"> 合约：{coin}",
    ]
    if dex:
        lines.append(f"> DEX：{dex}")
    lines.extend([
        f"> 买卖方向：**{side_label}**",
        f"> {'资产变化' if is_spot else '仓位动作'}：**{action}**",
        f"> 成交价格：{px:,.8g}",
        f"> 成交数量：{size:,.8g}",
        f"> 成交金额：${notional:,.2f}",
        f"> 成交前持有量：{before:,.8g}" if is_spot and before is not None else f"> 成交前仓位：{before:,.8g}" if before is not None else "> 成交前数量：未知" if is_spot else "> 成交前仓位：未知",
        f"> 成交后持有量：{after:,.8g}" if is_spot and after is not None else f"> 成交后仓位：{after:,.8g}" if after is not None else "> 成交后数量：未知" if is_spot else "> 成交后仓位：未知",
        f"> 成交时间：{time_text}",
    ])
    title = f"{coin} {side_label} · {action}"
    return title, "\n".join(lines)


def _number(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def batch_markdown(fills: list[dict]) -> tuple[str, str]:
    if not fills:
        return "Hyperliquid 仓位合并提醒", "没有可展示的成交。"
    first, last = fills[0], fills[-1]
    sizes = [abs(_number(x.get("sz"))) for x in fills]
    total = sum(sizes)
    avg = sum(_number(x.get("px")) * q for x, q in zip(fills, sizes)) / total if total else 0
    before = first.get("startPosition")
    side = str(first.get("side") or "").upper()
    delta = 1 if side in ("B", "BUY") else -1 if side in ("A", "SELL") else 0
    final_side = str(last.get("side") or "").upper()
    final_delta = 1 if final_side in ("B", "BUY") else -1 if final_side in ("A", "SELL") else 0
    after = _number(last.get("startPosition")) + final_delta * abs(_number(last.get("sz"))) if last.get("startPosition") not in (None, "") and final_delta else None
    coin = str(first.get("coin") or "未知合约")
    wallet = str(first.get("wallet_label") or first.get("address") or "")
    dex = str(first.get("dex") or "")
    times = [int(x.get("time", x.get("timestamp", 0)) or 0) for x in fills]
    start = datetime.fromtimestamp(min(times)/1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if any(times) else "未知"
    end = datetime.fromtimestamp(max(times)/1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if any(times) else "未知"
    side_label = "买入" if delta > 0 else "卖出" if delta < 0 else "混合方向"
    before_num = _number(before) if before not in (None, "") else None
    after_num = after
    if before_num is None or after_num is None:
        action_label = "仓位动作待核验"
    elif abs(before_num) < 1e-10:
        action_label = "开仓/加仓"
    elif before_num * after_num < 0:
        action_label = "反手"
    elif abs(after_num) > abs(before_num):
        action_label = "加仓"
    else:
        action_label = "减仓/平仓"
    title = f"{coin} 仓位合并提醒 · {len(fills)} 笔"
    lines = [
        f"### Hyperliquid 仓位合并提醒 · {coin}",
        f"> 钱包：{wallet}",
        f"> 合约：{coin}",
        f"> DEX：{dex or '默认 Perp'}",
        f"> 成交笔数：**{len(fills)}**",
        f"> 成交方向：{side_label}",
        f"> 仓位动作：**{action_label}**",
        f"> 累计成交数量：**{total:,.8g}**",
        f"> 加权成交均价：**{avg:,.8g}**",
        f"> 成交前仓位：{_number(before):,.8g}" if before not in (None, "") else "> 成交前仓位：未知",
        f"> 最后一笔成交后仓位：{after:,.8g}" if after is not None else "> 最后一笔成交后仓位：未知",
        f"> 成交时间范围：{start} — {end}",
        "> 合并窗口：连续成交静默 10 秒后发送",
    ]
    return title, "\n".join(lines)
