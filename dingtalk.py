from __future__ import annotations

import base64
import hashlib
import hmac
import time
from urllib.parse import quote, urlencode, urlsplit, urlunsplit, parse_qsl
from datetime import datetime, timezone

import requests


def signed_webhook(webhook: str, secret: str = "") -> str:
    if not secret:
        return webhook
    parts = urlsplit(webhook)
    timestamp = str(int(time.time() * 1000))
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
    sign = quote(base64.b64encode(digest).decode("utf-8"), safe="")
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
    side = str(fill.get("side") or "").upper()
    side_label = "买入" if side in ("B", "BUY") else "卖出" if side in ("A", "SELL") else str(fill.get("side") or "未知")
    raw_before = fill.get("startPosition")
    before = _number(raw_before)
    size = abs(_number(fill.get("sz")))
    after = None if raw_before in (None, "") else before + (size if side_label == "买入" else -size if side_label == "卖出" else 0)
    if after is None:
        action = "仓位变化待核验"
    elif abs(before) < 1e-10:
        action = "开多" if after > 0 else "开空" if after < 0 else "仓位变化待核验"
    elif before > 0:
        action = "加多" if after > before + 1e-10 else "减多" if after > 1e-10 else "反手：平多开空" if after < -1e-10 else "平多"
    else:
        action = "加空" if after < before - 1e-10 else "减空" if after < -1e-10 else "反手：平空开多" if after > 1e-10 else "平空"
    coin = str(fill.get("coin") or "未知合约")
    wallet = str(fill.get("wallet_label") or fill.get("address", ""))
    address = str(fill.get("address") or "")
    wallet_text = f"{wallet}（{address[:8]}…{address[-6:]}）" if wallet else address
    time_ms = int(fill.get("time", fill.get("timestamp", 0)) or 0)
    time_text = datetime.fromtimestamp(time_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if time_ms else "时间未知"
    px = _number(fill.get("px"))
    notional = px * size
    dex = str(fill.get("dex") or "")
    dex_text = f"\n> DEX：{dex}" if dex else ""
    title = f"{coin} {side_label} · {action}"
    markdown = (
        f"### Hyperliquid 交易提醒 · {title}\n"
        f"> 钱包：{wallet_text}\n"
        f"> 合约：{coin}{dex_text}\n"
        f"> 买卖方向：**{side_label}**\n"
        f"> 仓位动作：**{action}**\n"
        f"> 成交价格：{px:,.8g}\n"
        f"> 成交数量：{size:,.8g}\n"
        f"> 成交金额：${notional:,.2f}\n"
        (f"> 成交前仓位：{before:,.8g}\n" if raw_before not in (None, "") else "> 成交前仓位：未知\n")
        + (f"> 成交后仓位：{after:,.8g}\n" if after is not None else "> 成交后仓位：未知\n")
        f"> 成交时间：{time_text}"
    )
    return title, markdown


def _number(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0
