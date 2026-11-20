#!/usr/bin/python3 -I
"""Forced SSH command; no shell, forwarding, file paths, or arbitrary sudo commands."""
import os
import re


def main():
    command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    match = re.fullmatch(r"deploy ([0-9a-f]{40})", command)
    if not match:
        raise SystemExit("Only 'deploy FULL_COMMIT_SHA' is allowed")
    os.execv("/usr/bin/sudo", ["sudo", "-n", "/usr/local/sbin/hyperliquid-deploy", match[1]])


if __name__ == "__main__":
    main()
