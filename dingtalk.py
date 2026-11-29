from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

_REDACT_PATTERNS = (
    (re.compile(r"(access_token=)[^&\s\"']+", re.I), r"\1[REDACTED]"),
    (re.compile(r"(sign=)[^&\s\"']+", re.I), r"\1[REDACTED]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]+=*", re.I), r"\1[REDACTED]"),
    (re.compile(r"((?:secret|token|password|webhook)\s*[=:]\s*)[^\s,;\"']+", re.I), r"\1[REDACTED]"),
)


def redact_secret(text: str) -> str:
    if not text:
        return ""
    out = str(text)
    for pattern, replacement in _REDACT_PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def mask_webhook(webhook: str) -> str:
    if not webhook:
        return ""
    parts = urlsplit(webhook)
    params = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        if k.lower() in ("access_token", "token", "sign", "secret"):
            masked = ("****" + v[-4:]) if len(v) > 4 else "****"
            params.append((k, masked))
        else:
            params.append((k, v))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params, safe="*"), ""))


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


def _wallet_display(fill: dict) -> str:
    wallet = str(fill.get("wallet_label") or "")
    address = str(fill.get("address") or "")
    if wallet and address:
        return f"{wallet}（{address[:8]}…{address[-6:]}）"
    return wallet or address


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
    wallet_text = _wallet_display(fill)
    time_ms = int(fill.get("time", fill.get("timestamp", 0)) or 0)
    time_text = (
        datetime.fromtimestamp(time_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if time_ms else "时间未知"
    )
    px = _number(fill.get("px"))
    notional = px * size
    dex = str(fill.get("dex") or "")

    market = f"现货交易对 · {coin}" if is_spot else f"{'HIP-3 永续' if dex else '主站永续'} · {coin}"
    holding_label = "持有量" if is_spot else "仓位"
    lines = [
        f"### {coin}｜{side_label} · {action}",
        "**Hyperliquid 交易提醒**",
        "",
        f"> **钱包**　{wallet_text}",
        f"> **市场**　{market}",
    ]
    if dex:
        lines.append(f"> **DEX**　{dex}")
    lines.extend([
        "",
        "---",
        "",
        "**成交详情**",
        f"- 成交价格：**{px:,.8g}**",
        f"- 成交数量：**{size:,.8g}**",
        f"- 成交金额：**${notional:,.2f}**",
        "",
        f"**{holding_label}变化**",
        f"- 成交前{holding_label}：{before:,.8g}" if before is not None else f"- 成交前{holding_label}：未知",
        f"- **成交后{holding_label}：{after:,.8g}**" if after is not None else f"- 成交后{holding_label}：未知",
        "",
        f"> {time_text}",
    ])
    title = f"{coin} {side_label} · {action}"
    return title, "\n".join(lines)


def _number(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _fill_sort_key(item: dict) -> tuple[int, int, str]:
    ts = int(item.get("time", item.get("timestamp", 0)) or 0)
    raw_tid = str(item.get("tid") or "")
    return (ts, int(raw_tid) if raw_tid.isdigit() else 0, raw_tid)


def batch_markdown(fills: list[dict]) -> tuple[str, str]:
    if not fills:
        return "Hyperliquid 仓位合并提醒", "没有可展示的成交。"
    ordered = sorted(fills, key=_fill_sort_key)
    first, last = ordered[0], ordered[-1]
    sizes = [abs(_number(x.get("sz"))) for x in ordered]
    total = sum(sizes)
    avg = sum(_number(x.get("px")) * q for x, q in zip(ordered, sizes)) / total if total else 0
    before = first.get("startPosition")
    sides = set()
    for x in ordered:
        s = str(x.get("side") or "").upper()
        if s in ("B", "BUY"):
            sides.add("BUY")
        elif s in ("A", "SELL"):
            sides.add("SELL")
        else:
            sides.add("OTHER")
    side_label = "买入" if sides == {"BUY"} else "卖出" if sides == {"SELL"} else "混合方向"
    final_side = str(last.get("side") or "").upper()
    final_delta = 1 if final_side in ("B", "BUY") else -1 if final_side in ("A", "SELL") else 0
    after = (
        _number(last.get("startPosition")) + final_delta * abs(_number(last.get("sz")))
        if last.get("startPosition") not in (None, "") and final_delta
        else None
    )
    coin = str(first.get("coin") or "未知合约")
    wallet_text = _wallet_display(first)
    dex = str(first.get("dex") or "")
    valid_times = [int(x.get("time", x.get("timestamp", 0)) or 0) for x in ordered if int(x.get("time", x.get("timestamp", 0)) or 0) > 0]
    start = datetime.fromtimestamp(min(valid_times) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if valid_times else "未知"
    end = datetime.fromtimestamp(max(valid_times) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if valid_times else "未知"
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
    title = f"{coin} {action_label} · {len(ordered)} 笔合并"
    market = f"{'HIP-3 永续' if dex else '主站永续'} · {coin}"
    lines = [
        f"### {coin}｜{action_label}",
        f"**Hyperliquid 仓位合并提醒 · {len(ordered)} 笔**",
        "",
        f"> **钱包**　{wallet_text}",
        f"> **市场**　{market}",
    ]
    if dex:
        lines.append(f"> **DEX**　{dex}")
    lines.extend([
        "",
        "---",
        "",
        "**成交汇总**",
        f"- 成交笔数：**{len(ordered)} 笔**",
        f"- 成交方向：**{side_label}**",
        f"- 累计成交数量：**{total:,.8g}**",
        f"- 加权成交均价：**{avg:,.8g}**",
        "",
        "**仓位变化**",
        f"- 成交前仓位：{_number(before):,.8g}" if before not in (None, "") else "- 成交前仓位：未知",
        f"- **最后一笔成交后仓位：{after:,.8g}**" if after is not None else "- 最后一笔成交后仓位：未知",
        "",
        "---",
        "",
        f"> {start} — {end}",
        "> 连续成交静默 10 秒后合并发送",
    ])
    return title, "\n".join(lines)
