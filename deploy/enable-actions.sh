#!/usr/bin/env bash
# One-time privileged setup, reviewed and run by the server owner.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo 'Run as root'; exit 1; }
[[ $# -eq 1 ]] || { echo 'Usage: bash deploy/enable-actions.sh PUBLIC_KEY_FILE'; exit 1; }
public_key_file=$1
cd -- "$(dirname -- "$0")/.."
test -f /opt/hyperliquid-monitor/app.py
test -s /etc/hyperliquid-monitor/auth.json
test -f /etc/nginx/sites-available/hyperliquid-http.conf
test ! -e /etc/sudoers.d/hyperliquid-deploy
test ! -e /var/lib/hyperliquid-deploy/.ssh/authorized_keys
ssh-keygen -l -f "$public_key_file"
[[ $(wc -l < "$public_key_file") -eq 1 ]]
[[ $(cut -d ' ' -f1 "$public_key_file") == ssh-ed25519 ]]
id hl-deploy >/dev/null 2>&1 || useradd --system --home-dir /var/lib/hyperliquid-deploy --shell /bin/bash hl-deploy
id hl-build >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin hl-build
install -d -o root -g root -m 0755 /var/lib/hyperliquid-deploy /var/lib/hyperliquid-deploy/.ssh /usr/local/libexec
install -d -o hl-build -g hl-build -m 0700 /var/cache/hyperliquid-build
install -d -o root -g root -m 0700 /var/backups/hyperliquid-monitor /var/backups/hyperliquid-monitor/deployments
install -m 0755 deploy/deploy_manager.py /usr/local/sbin/hyperliquid-deploy
install -m 0755 deploy/ssh_receiver.py /usr/local/libexec/hyperliquid-deploy-ssh
sudoers_file=$(mktemp)
trap 'rm -f "$sudoers_file"' EXIT
printf 'hl-deploy ALL=(root) NOPASSWD: /usr/local/sbin/hyperliquid-deploy\n' > "$sudoers_file"
visudo -cf "$sudoers_file"
install -o root -g root -m 0440 "$sudoers_file" /etc/sudoers.d/hyperliquid-deploy
python3 - <<'PY'
from pathlib import Path
p=Path('/etc/nginx/sites-available/hyperliquid-http.conf')
text=p.read_text()
flag='    if (-f /run/hyperliquid-monitor-maintenance) { return 503; }\n'
if flag not in text:
    text=text.replace('server {\n', 'server {\n'+flag, 1)
    p.write_text(text)
PY
nginx -t
systemctl reload nginx
{ printf 'restrict,command="/usr/local/libexec/hyperliquid-deploy-ssh" '; cat "$public_key_file"; } > /var/lib/hyperliquid-deploy/.ssh/authorized_keys
chown root:root /var/lib/hyperliquid-deploy/.ssh/authorized_keys
chmod 0644 /var/lib/hyperliquid-deploy/.ssh/authorized_keys
echo 'ACTIONS_DEPLOY_ENABLED: SSH permits only the reviewed application deployment receiver.'
