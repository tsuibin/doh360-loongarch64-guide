#!/usr/bin/env bash
# 在备用端口演示：强制明文 DNS、强制 DoH 故障后自动回退
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-/usr/bin/python3}"
pids=()
cleanup() { for p in "${pids[@]:-}"; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT

DOH360_PORT=15354 DOH360_FORCE_FALLBACK=1 "$PY" doh360-proxy.py 2>/tmp/doh360-fallback.log &
pids+=($!)
DOH360_PORT=15355 DOH360_FORCE_DOH_FAIL=1 "$PY" doh360-proxy.py 2>/tmp/doh360-failover.log &
pids+=($!)
sleep 1

echo "== 强制明文 DNS (15354) =="
dig @127.0.0.1 -p 15354 +time=5 +tries=1 www.qq.com A | grep -E 'status:|;; ANSWER SECTION'

echo "== 强制 DoH 故障 -> 自动回退 (15355) =="
dig @127.0.0.1 -p 15355 +time=5 +tries=1 www.qq.com A | grep -E 'status:|;; ANSWER SECTION'

echo "== 日志 =="
cat /tmp/doh360-fallback.log /tmp/doh360-failover.log
