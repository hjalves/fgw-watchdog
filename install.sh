#!/usr/bin/env bash
# Install/upgrade fgw-watchdog on this host. Idempotent.
set -euo pipefail
cd "$(dirname "$0")"
sudo install -d -m 755 /usr/local/lib/fgw-watchdog
sudo install -m 755 fgw_watchdog.py /usr/local/lib/fgw-watchdog/fgw_watchdog.py
sudo install -m 644 fgw-watchdog.service /etc/systemd/system/fgw-watchdog.service
if [ ! -f /etc/fgw-watchdog.env ]; then
  sudo install -m 600 fgw-watchdog.env.example /etc/fgw-watchdog.env
  echo "Created /etc/fgw-watchdog.env — edit it to set ROUTER_USER / ROUTER_PASS."
fi
sudo systemctl daemon-reload
sudo systemctl enable --now fgw-watchdog
systemctl --no-pager status fgw-watchdog | head -5
