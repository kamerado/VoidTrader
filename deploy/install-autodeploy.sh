#!/usr/bin/env bash
# Install the auto-deploy timer on the server:  sudo deploy/install-autodeploy.sh [minutes]
#
# Creates voidtrader-deploy.service and .timer, which run deploy/autodeploy.sh as the user
# who called sudo, every [minutes] (default 2) after the previous run finished.
# Settings go in /etc/default/voidtrader-deploy (created with defaults, never overwritten).
#
# Remove:  sudo systemctl disable --now voidtrader-deploy.timer
#          sudo rm /etc/systemd/system/voidtrader-deploy.{service,timer}
set -euo pipefail

if [ "$(id -u)" -ne 0 ] || [ -z "${SUDO_USER:-}" ] || [ "$SUDO_USER" = root ]; then
  echo "run it with sudo from your own account: sudo $0" >&2
  exit 1
fi
minutes="${1:-2}"
repo="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
script="$repo/deploy/autodeploy.sh"

if ! grep -qx docker < <(id -nG "$SUDO_USER" | tr " " "\n"); then
  echo "$SUDO_USER must be in the docker group (sudo usermod -aG docker $SUDO_USER)" >&2
  exit 1
fi
for tool in git curl python3 flock; do
  command -v "$tool" >/dev/null || { echo "missing: $tool" >&2; exit 1; }
done
chmod +x "$script"

cat >/etc/systemd/system/voidtrader-deploy.service <<EOF
[Unit]
Description=VoidTrader auto-deploy (follow the deploy branch, rebuild when it moves)
Wants=network-online.target
After=network-online.target docker.service

[Service]
Type=oneshot
User=$SUDO_USER
WorkingDirectory=$repo
EnvironmentFile=-/etc/default/voidtrader-deploy
ExecStart=$script
TimeoutStartSec=45min
EOF

cat >/etc/systemd/system/voidtrader-deploy.timer <<EOF
[Unit]
Description=Check for VoidTrader updates every $minutes minutes

[Timer]
OnActiveSec=30s
OnUnitInactiveSec=${minutes}min

[Install]
WantedBy=timers.target
EOF

if [ ! -e /etc/default/voidtrader-deploy ]; then
  cat >/etc/default/voidtrader-deploy <<'EOF'
# VoidTrader auto-deploy settings (see deploy/autodeploy.sh)
VT_DEPLOY_BRANCH=demo
VT_DEPLOY_REQUIRE_CI=true
VT_DEPLOY_HEALTH_TIMEOUT=300
#VT_DEPLOY_GITHUB_TOKEN=
EOF
  chmod 600 /etc/default/voidtrader-deploy
fi

systemctl daemon-reload
systemctl enable --now voidtrader-deploy.timer
echo "Installed. Follow it with:  journalctl -u voidtrader-deploy -f"
