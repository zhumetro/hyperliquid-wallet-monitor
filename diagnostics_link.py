#!/usr/bin/env python3
"""Create a short-lived HTTPS diagnostic link through a Cloudflare Quick Tunnel.

Run on the monitor server as root. The diagnostics API itself remains bound to
127.0.0.1; cloudflared only forwards the temporary public HTTPS hostname to it.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

LOCAL_API = "http://127.0.0.1:8765"
DEFAULT_ENV_FILE = "/etc/hyperliquid-monitor/diagnostics.env"
TUNNEL_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.I)


def read_token(env_file: str) -> str:
    token = os.environ.get("HL_DIAGNOSTICS_TOKEN", "")
    if token:
        return token
    path = Path(env_file)
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*HL_DIAGNOSTICS_TOKEN\s*=\s*['\"]?([^'\"#\s]+)", line)
        if match:
            return match.group(1)
    raise RuntimeError("HL_DIAGNOSTICS_TOKEN not found in environment or " + env_file)


def api_post(path: str, token: str, payload: dict | None = None) -> dict:
    body = json.dumps(payload or {}).encode("utf-8")
    request = Request(
        LOCAL_API + path,
        data=body,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a temporary HTTPS link to redacted read-only monitor diagnostics.")
    parser.add_argument("--days", type=int, choices=(1, 7), default=1, help="Log window: 1 or 7 days (default: 1)")
    parser.add_argument("--ttl-minutes", type=int, choices=range(5, 31), default=30, help="Link lifetime, 5-30 minutes (default: 30)")
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE, help="Root-readable diagnostics environment file")
    parser.add_argument("--cloudflared", default="cloudflared", help="cloudflared executable")
    args = parser.parse_args()

    if os.geteuid() != 0:
        print("Run this command with sudo/root so it can read the protected diagnostics token.", file=sys.stderr)
        return 2
    token = read_token(args.env_file)
    if len(token) < 32:
        raise RuntimeError("HL_DIAGNOSTICS_TOKEN must contain at least 32 characters")

    process = subprocess.Popen(
        [args.cloudflared, "tunnel", "--url", LOCAL_API, "--no-autoupdate"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    timer = threading.Timer(args.ttl_minutes * 60, process.terminate)
    timer.daemon = True
    timer.start()
    share_created = False
    output_queue: queue.Queue[str | None] = queue.Queue()

    def read_output():
        assert process.stdout is not None
        for output_line in process.stdout:
            output_queue.put(output_line)
        output_queue.put(None)

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    try:
        public_base = None
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                line = output_queue.get(timeout=0.5)
            except queue.Empty:
                if process.poll() is not None:
                    break
                continue
            if line is None:
                break
            match = TUNNEL_URL.search(line)
            if match:
                public_base = match.group(0)
                break
        if not public_base:
            raise RuntimeError("Could not obtain a trycloudflare.com HTTPS URL. Check cloudflared installation and network access.")
        result = api_post("/v1/share/create", token, {
            "public_base": public_base, "days": args.days, "ttl_minutes": args.ttl_minutes,
        })
        share_created = True
        print("\nTemporary diagnostic link (send this URL to ChatGPT):", flush=True)
        print(result["url"], flush=True)
        print("Expires at (UTC): " + result["expires_at_utc"], flush=True)
        print("Log window: %s day(s). Keep this command running while the link is being read." % args.days, flush=True)
        print("Press Ctrl+C to revoke the link and close the tunnel early. It also expires automatically.", flush=True)
        process.wait()
    except KeyboardInterrupt:
        print("\nStopping temporary diagnostic tunnel...", flush=True)
    finally:
        timer.cancel()
        if share_created:
            try:
                api_post("/v1/share/revoke", token)
            except (OSError, URLError):
                pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
