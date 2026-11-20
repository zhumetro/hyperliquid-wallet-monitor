#!/usr/bin/env bash
# The owner enters the initial application password interactively.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo 'Run as root'; exit 1; }
cd -- "$(dirname -- "$0")/.."
if [[ ! -e /etc/hyperliquid-monitor/auth.json ]]; then
    /opt/hyperliquid-monitor/.venv/bin/python /opt/hyperliquid-monitor/auth.py /etc/hyperliquid-monitor/auth.json
fi
chown root:hl-monitor /etc/hyperliquid-monitor/auth.json
chmod 640 /etc/hyperliquid-monitor/auth.json
systemctl enable --now hyperliquid-collector.service hyperliquid-dashboard.service hyperliquid-backup.timer
if [[ ! -e /etc/nginx/sites-enabled/hyperliquid-http.conf ]]; then
    test ! -e /etc/nginx/sites-available/hyperliquid-http.conf
    install -m 0644 deploy/hyperliquid-http.conf /etc/nginx/sites-available/
    ln -s /etc/nginx/sites-available/hyperliquid-http.conf /etc/nginx/sites-enabled/
fi
nginx -t
systemctl reload nginx
systemctl is-active hyperliquid-collector.service hyperliquid-dashboard.service
curl --fail --silent --show-error --max-time 20 http://47.93.63.100/_stcore/health
echo
echo 'Open http://47.93.63.100 and sign in with the password you just set.'
