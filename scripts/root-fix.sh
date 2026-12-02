#!/usr/bin/env bash
# 需要 sudo：resolved drop-in / nsswitch.conf / resolv.conf / NetworkManager
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== 安装 resolved drop-in =="
sudo install -d -m 755 /etc/systemd/resolved.conf.d
sudo install -m 644 resolved.conf.d/360-doh.conf /etc/systemd/resolved.conf.d/360-doh.conf

echo "== 备份并修改 nsswitch.conf =="
sudo cp -a /etc/nsswitch.conf /etc/nsswitch.conf.bak-doh360
sudo sed -i 's/^hosts:.*/hosts: files mdns_minimal [NOTFOUND=return] resolve dns/' /etc/nsswitch.conf

echo "== 备份并替换 resolv.conf =="
sudo cp -a /etc/resolv.conf /etc/resolv.conf.bak-doh360
sudo rm -f /etc/resolv.conf
printf 'nameserver 127.0.0.53\n' | sudo tee /etc/resolv.conf >/dev/null
sudo chmod 644 /etc/resolv.conf

echo "== 关闭 NetworkManager 对 resolv.conf 的接管 =="
NM_CONF=/etc/NetworkManager/conf.d/99-doh360.conf
if [ -f "$NM_CONF" ] && grep -q '^dns=none' "$NM_CONF"; then
    echo "dns=none already set"
else
    printf '[main]\ndns=none\n' | sudo tee "$NM_CONF" >/dev/null
    sudo systemctl reload NetworkManager || true
fi

echo "== 重启 systemd-resolved =="
sudo systemctl restart systemd-resolved

echo "完成。请运行 ./scripts/verify.sh 验证。"
