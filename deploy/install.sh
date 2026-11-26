#!/usr/bin/env bash
# First installation only. Does not set passwords, start services, or expose ports.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo 'Run as root'; exit 1; }
cd -- "$(dirname -- "$0")/.."
target=/opt/hyperliquid-monitor
[[ ! -e "$target" ]] || { echo "$target already exists; refusing to overwrite"; exit 1; }
test -f requirements.lock.txt
apt-get update
apt-get install -y python3-venv ca-certificates
id hl-monitor >/dev/null 2>&1 || useradd --system --home-dir "$target" --shell /usr/sbin/nologin hl-monitor
install -d -m 0755 "$target" "$target/deploy"
install -m 0644 app.py collector.py db.py auth.py diagnostics_api.py diagnostics_link.py config.json requirements.txt requirements.lock.txt "$target/"
install -m 0644 deploy/backup.py deploy/finish.sh deploy/hyperliquid-http.conf "$target/deploy/"
install -d -o hl-monitor -g hl-monitor -m 0700 "$target/data" "$target/logs"
install -d -o root -g hl-monitor -m 0750 /etc/hyperliquid-monitor
python3 -m venv "$target/.venv"
"$target/.venv/bin/python" -m pip install -r "$target/requirements.lock.txt"
install -m 0644 deploy/hyperliquid-collector.service deploy/hyperliquid-dashboard.service deploy/hyperliquid-backup.service deploy/hyperliquid-backup.timer /etc/systemd/system/
systemctl daemon-reload
echo 'Installed. Services remain stopped. Create the access password interactively before starting.'
echo "$target/.venv/bin/python $target/auth.py /etc/hyperliquid-monitor/auth.json"
echo 'Then: chown root:hl-monitor /etc/hyperliquid-monitor/auth.json'
echo 'Then: chmod 640 /etc/hyperliquid-monitor/auth.json'
