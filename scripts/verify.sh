#!/usr/bin/env bash
# 三条独立路径验证：glibc/NSS、systemd-resolved、直接问 stub
set -euo pipefail

echo "== 用户级代理服务 =="
systemctl --user is-active doh360-proxy

echo "== systemd-resolved 状态 =="
resolvectl status | head -8

echo "== getent (glibc -> nsswitch -> resolved) =="
for d in www.qq.com www.baidu.com; do
    printf '%-20s ' "$d"
    getent hosts "$d" | head -2 | tr '\n' ' '
    echo
done

echo "== resolvectl query =="
for d in www.qq.com www.baidu.com; do
    echo "--- $d ---"
    resolvectl query "$d" | head -5
done

echo "== dig @127.0.0.53 =="
dig +short @127.0.0.53 www.qq.com A

echo "== 代理日志（应无 DoH unavailable / Temporary failure） =="
journalctl --user -u doh360-proxy --since '-5min' --no-pager | tail -20
