#!/usr/bin/env bash
# 用户级安装：不需要 root
set -euo pipefail
cd "$(dirname "$0")/.."

install -d -m 755 "$HOME/.local/bin"
install -d -m 755 "$HOME/.config/systemd/user"
install -m 755 doh360-proxy.py "$HOME/.local/bin/doh360-proxy.py"
install -m 644 doh360-proxy.service "$HOME/.config/systemd/user/doh360-proxy.service"

systemctl --user daemon-reload
systemctl --user enable --now doh360-proxy.service
systemctl --user status doh360-proxy --no-pager | head -20
