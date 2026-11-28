"""Single-owner password gate. Missing configuration always denies access."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time

ITERATIONS = 600_000
SESSION_SECONDS = 8 * 3600
LOCK_SECONDS = 15 * 60
MAX_FAILURES = 5
SESSION_KEY = "_hl_authenticated"


def create_config(password: str) -> dict:
    if not 10 <= len(password) <= 256:
        raise ValueError("密码长度必须为 10–256 个字符")
    salt = secrets.token_bytes(32)
    return {
        "algorithm": "pbkdf2_sha256", "iterations": ITERATIONS,
        "salt": salt.hex(),
        "hash": hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS).hex(),
    }


def load_config(path=None) -> dict:
    path = path or os.environ.get("HL_AUTH_FILE")
    if not path:
        raise ValueError("HL_AUTH_FILE is required")
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    if cfg["algorithm"] != "pbkdf2_sha256" or not ITERATIONS <= cfg["iterations"] <= 2_000_000:
        raise ValueError("Invalid password algorithm")
    if len(bytes.fromhex(cfg["salt"])) < 16 or len(bytes.fromhex(cfg["hash"])) != 32:
        raise ValueError("Invalid password hash")
    return cfg


def fingerprint(cfg: dict) -> str:
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()


def verify_password(password: str, cfg: dict) -> bool:
    if not 1 <= len(password) <= 256:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(cfg["salt"]), cfg["iterations"])
    return hmac.compare_digest(digest, bytes.fromhex(cfg["hash"]))


def authenticate(password: str, cfg: dict, state_path, now=None) -> tuple[bool, int]:
    """Account-wide persistent throttling; opening a new browser cannot reset it."""
    now = time.time() if now is None else now
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA busy_timeout=30000")
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS login_guard (id TEXT PRIMARY KEY, failures INTEGER NOT NULL, started REAL NOT NULL, locked_until REAL NOT NULL)")
            db.execute("BEGIN IMMEDIATE")
            version = fingerprint(cfg)
            row = db.execute("SELECT failures,started,locked_until FROM login_guard WHERE id=?", (version,)).fetchone()
            failures, started, locked_until = row or (0, now, 0)
            if now < locked_until:
                return False, max(1, int(locked_until - now + 0.999))
            if now - started >= LOCK_SECONDS or locked_until:
                failures, started, locked_until = 0, now, 0
            valid = verify_password(password, cfg)
            if valid:
                db.execute("DELETE FROM login_guard WHERE id=?", (version,))
                return True, 0
            failures += 1
            if failures >= MAX_FAILURES:
                locked_until = now + LOCK_SECONDS
            db.execute("INSERT OR REPLACE INTO login_guard VALUES (?,?,?,?)", (version, failures, started, locked_until))
            return False, LOCK_SECONDS if locked_until else 0
    finally:
        db.close()


def session_valid(session: dict, cfg: dict, now=None) -> bool:
    now = time.time() if now is None else now
    auth = session.get(SESSION_KEY)
    return bool(isinstance(auth, dict) and auth.get("version") == fingerprint(cfg)
                and 0 <= now - auth.get("created", 0) < SESSION_SECONDS)


def ensure_authenticated() -> None:
    """Fragments must recheck before fetching fresh data independently of the app."""
    import streamlit as st
    try:
        valid = session_valid(st.session_state, load_config())
    except (OSError, ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        st.session_state.clear()
        st.rerun()


def require_login() -> None:
    import streamlit as st
    try:
        cfg = load_config()
    except (OSError, ValueError, KeyError, TypeError):
        st.error("访问保护尚未配置，请联系管理员。")
        st.stop()
    if session_valid(st.session_state, cfg):
        if st.sidebar.button("退出登录", key="_hl_logout"):
            st.session_state.clear()
            st.rerun()

        @st.fragment(run_every="30s")
        def check_expiry():
            ensure_authenticated()

        check_expiry()
        return
    st.session_state.pop(SESSION_KEY, None)
    st.title("Hyperliquid 钱包监控")
    st.caption("请输入访问密码。登录有效期为 8 小时，关闭会话后需要重新登录。")
    with st.form("_hl_login", clear_on_submit=True):
        password = st.text_input("访问密码", type="password", max_chars=256)
        submitted = st.form_submit_button("登录", type="primary")
    if submitted:
        try:
            allowed, retry = authenticate(password, cfg, os.environ.get("HL_AUTH_STATE", str(Path(__file__).parent / "data" / "auth-state.db")))
        except (OSError, sqlite3.Error):
            st.error("登录服务暂不可用，请稍后重试。")
            st.stop()
        if allowed:
            st.session_state.clear()
            st.session_state[SESSION_KEY] = {"version": fingerprint(cfg), "created": time.time()}
            st.rerun()
        elif retry:
            st.error(f"登录尝试过于频繁，请在 {max(1, (retry + 59) // 60)} 分钟后重试。")
        else:
            st.error("密码不正确。")
    st.stop()


def main():
    parser = argparse.ArgumentParser(description="创建访问密码哈希，不保存明文密码")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    while True:
        password = getpass.getpass("访问密码（至少10个字符）：")
        if password != getpass.getpass("再次输入："):
            print("两次密码不一致，请重新输入。")
            continue
        try:
            config = create_config(password)
        except ValueError as error:
            print(f"{error}，请重新输入。")
            continue
        break
    # Exclusive creation prevents accidental replacement of an existing credential.
    with open(args.output, "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        json.dump(config, f)
        f.write("\n")
    print("访问密码哈希已创建。")


if __name__ == "__main__":
    main()
