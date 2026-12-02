# 教材：在龙芯 / AOSC 上用 systemd-resolved 接入 360 DoH（含断网回退）

本教材以一台 loongarch64 + AOSC OS 工作站为例，讲清楚「系统 DNS 怎么走 DoH、断网时怎么自动回退、为什么改了配置却没生效」。所有命令都可直接复制；需要 root 的部分单独标出，其余全部在用户态完成。

## 学习目标

学完本课后你应该能够：

1. 画出本机 DNS 查询链路，并说明每一跳的作用；
2. 解释 DoH 的“自举难题”以及为什么它会造成全网断网；
3. 用用户级代理把 DNS 查询转发到 360 DoH，并配置自动回退；
4. 正确修改 `nsswitch.conf` 与 `resolv.conf`，让普通程序真正走 systemd-resolved；
5. 用 `getent` / `resolvectl` / `dig` 三条独立路径验证结果；
6. 在出问题时按现象定位，并完整回滚。

## 前置知识

- 知道 DNS 是把域名变成 IP 的服务，UDP/TCP 53 端口；
- 知道 HTTPS 是 443 端口上的加密 HTTP；
- 能执行基本的 shell 命令，理解 `systemd --user` 是“用户级服务管理器”。

环境要求：systemd 247 以上（本机 259）、Python 3.10+、NetworkManager、`dig`（bind-utils）。

---

## 1. 原理：查询链路长什么样

改造完成后，一次 `getent hosts www.qq.com` 的完整路径是：

```
应用程序 (getaddrinfo)
  │
  ├─ /etc/nsswitch.conf: hosts: files mdns_minimal [...] resolve dns
  │      files → /etc/hosts（本地手工条目优先）
  │      resolve → libnss_resolve.so
  │
  ▼
systemd-resolved 监听 127.0.0.53:53        ← /etc/resolv.conf: nameserver 127.0.0.53
  │
  ▼  全局 DNS = 127.0.0.1:5353
本地 Python 代理 doh360-proxy.py
  │
  ├─ 正常：POST https://doh.360.cn/dns-query  (SNI=doh.360.cn, 直连 IP)
  └─ 失败：明文 DNS → 223.5.5.5 / 119.29.29.29 / 114.114.114.114 / …
```

要点：

- **systemd-resolved 本身支持原生 DoH（247+）**，但本机选择“用户级代理”方案，原因有两个：没有免密 root，无法随改 `/etc`；以及需要精细控制回退与冷却策略。
- `/etc/resolv.conf` 决定 glibc 程序把查询发给谁；`nsswitch.conf` 决定 glibc 先查谁。**两处都要改**，只改一处经常出现“`resolvectl query` 正常但 `getent` 不走 DoH”的怪现象。
- 360 DoH 的端点：`https://doh.360.cn/dns-query`，DoT 端点是 `dot.360.cn`，传统 DNS 是 `101.226.4.6` / `218.30.118.6`。

## 2. 关键概念：自举难题（本课最重要的坑）

DoH 把 DNS 查询装进 HTTPS 请求。HTTPS 要连 `doh.360.cn`，就需要先把这个域名解析成 IP —— 而解析又要靠 DNS。

如果系统里唯一的 DNS 服务器就是那个 DoH 代理，就会出现：

```
代理要问 doh.360.cn 的 IP → 问系统解析器 → 系统解析器问代理 → 代理还在等 doh.360.cn 的 IP
```

实际表现是代理日志刷屏：

```
Temporary failure in name resolution
```

并且**所有**域名都解析失败，客户端直接断网。网络切换时 `/etc/resolv.conf` 被改写，最容易触发这个循环。

解决办法：代理**不使用系统解析器**去查 DoH 域名，而是直接向明文 DNS 服务器（223.5.5.5 等）发一个原始 DNS 查询拿到 IP，再直连该 IP、用 SNI 带上 `doh.360.cn`。本教材附带的 `doh360-proxy.py` 已经实现。

## 3. 动手步骤

### 3.1 环境检查（只读）

```bash
systemctl --version | head -1
systemctl is-active systemd-resolved
resolvectl status
nmcli --version
grep '^hosts:' /etc/nsswitch.conf
readlink -f /etc/resolv.conf
```

记下当前状态，以便出问题时回滚。

### 3.2 安装用户级 DoH 代理（无需 root）

仓库中的 `doh360-proxy.py` 就是完整实现，核心只有三件事：

```python
# 1) 用明文 DNS 直连自举，拿到 doh.360.cn 的 IP（不经过系统解析器）
def refresh_doh_ips(force=False): ...

# 2) 直连 IP 发 DoH，SNI 写域名，证书校验仍针对 doh.360.cn
conn = SNIConnection(ip, "doh.360.cn", 2.5)
conn.request("POST", "/dns-query", body=query, headers={...})

# 3) 失败则回退明文 DNS，再失败则回 SERVFAIL 而不是丢包
def resolve(query):
    try:    return doh(query)
    except: return plain(query) or servfail(query)
```

安装：

```bash
git clone <本仓库地址>
cd doh360-loongarch64-guide
./scripts/install-user.sh
```

脚本会把代理装到 `~/.local/bin/doh360-proxy.py`，把 `doh360-proxy.service` 装到 `~/.config/systemd/user/`，然后 `systemctl --user enable --now`。

`doh360-proxy.service` 里设了 `Restart=always`，代理意外退出后 2 秒自动拉起，这是“断网自愈”的第一层。

### 3.3 让 systemd-resolved 指向代理（需 root）

新建 drop-in（不要直接改 `/etc/systemd/resolved.conf`）：

```ini
# /etc/systemd/resolved.conf.d/360-doh.conf
[Resolve]
DNS=127.0.0.1:5353
FallbackDNS=
DNSOverTLS=no
DNSSEC=no
Cache=yes
```

然后 `sudo systemctl restart systemd-resolved`。此时 `resolvectl status` 的 `Current DNS Server` 应显示 `127.0.0.1:5353`。

### 3.4 让所有程序走 resolved（需 root）

两处修改：

```bash
# 1) NSS：把 resolve 放在 dns 前面
hosts: files mdns_minimal [NOTFOUND=return] resolve dns

# 2) resolv.conf：指向 resolved 的 stub
nameserver 127.0.0.53
```

仓库的 `scripts/root-fix.sh` 自动完成备份 + 修改，并确认 NetworkManager 配置里已有 `dns=none`，避免它把 `resolv.conf` 改回运营商 DNS。

> 为什么 `dns=none` 很重要：NetworkManager 默认会接管 `/etc/resolv.conf`，网络一切换就把你的静态配置覆盖。本机在 `/etc/NetworkManager/conf.d/99-doh360.conf` 里关闭了这件事。

> 注意：`resolvectl status` 此时会显示 `resolv.conf mode: foreign`，因为 `/etc/resolv.conf` 不再是 systemd-resolved 自己的符号链接。这是正常的，不影响解析。

### 3.5 验证（三条独立路径）

```bash
./scripts/verify.sh
```

手工版：

```bash
getent hosts www.qq.com                  # glibc → nsswitch → resolved
resolvectl query www.qq.com              # 直接问 resolved
dig +short @127.0.0.53 www.qq.com A      # 直接问 stub
journalctl --user -u doh360-proxy --since '-5min' --no-pager
```

判定标准：

- 三条路径都能返回 IP；
- 日志里没有新增 `DoH unavailable` 或 `Temporary failure in name resolution`；
- `resolvectl status` 的 DNS Server 是 `127.0.0.1:5353`。

## 4. 断网回退怎样工作

代理的 `resolve()` 按下面顺序决策：

| 情况 | 行为 |
|---|---|
| DoH 正常 | POST 到 360 DoH，返回应答 |
| DoH 超时/证书错/HTTP 非 200 | 立刻改用明文 DNS，并把 DoH 冷却 60 秒 |
| 冷却期内 | 全部查询直接走明文 DNS，不再反复重试 DoH |
| 冷却结束 | 下一个查询重新试 DoH；成功则清除冷却状态 |
| 明文 DNS 也全失败 | 返回 `SERVFAIL` 而不是静默丢包，客户端能快速失败重试 |

回退服务器按优先级排列：阿里 `223.5.5.5`、腾讯 `119.29.29.29`、114 `114.114.114.114`，最后可按实际网络追加运营商 DNS。

`doh360-proxy.py` 支持三个环境变量，方便在备用端口演示而不影响线上服务：

```bash
DOH360_PORT=15354   DOH360_FORCE_FALLBACK=1    python3 doh360-proxy.py   # 强制明文
DOH360_PORT=15355   DOH360_FORCE_DOH_FAIL=1    python3 doh360-proxy.py   # 模拟 DoH 故障
```

`scripts/test-fallback.sh` 会起这两个实例并用 `dig` 分别验证，退出时自动清理进程。

## 5. 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| 代理日志刷 `Temporary failure in name resolution` | DoH 域名解析绕回代理自身 | 确认脚本用 `refresh_doh_ips()` 直连自举，不要用 `urllib` 直接写域名 |
| `resolvectl query` 正常但 `getent` 失败或走运营商 DNS | `nsswitch.conf` 中 `dns` 在 `resolve` 前，或 `resolv.conf` 未改 | 按 3.4 修改两处 |
| 静态 `resolv.conf` 开机后被覆盖 | NetworkManager 接管了 DNS | 确认 `dns=none`，且配置文件在 `/etc/NetworkManager/conf.d/` |
| 代理起不来，端口被占用 | 5353 也是 mDNS 端口 | 改 `DOH360_PORT` 并同步修改 resolved 的 `DNS=` |
| DoH 一直失败但普通 DNS 可用 | 443 出口被拦截或证书链问题 | 回退机制已生效；检查 `curl -v https://doh.360.cn/dns-query` |
| 少量查询失败、多数正常 | 回退 DNS 中某台不可达 | 调整 `FALLBACK_DNS` 顺序或移除不可用项 |

排查时务必分清三条路径：`dig @127.0.0.1 -p 5353` 只测代理，`resolvectl query` 测 resolved，`getent` 测 glibc/NSS。不要用 `resolvectl query` 的结果判断 DoH 是否正常——它默认读 `/etc/hosts`，可能返回“合成”答案。

## 6. 回滚

```bash
sudo systemctl restart systemd-resolved
sudo mv /etc/nsswitch.conf.bak-doh360 /etc/nsswitch.conf
sudo mv /etc/resolv.conf.bak-doh360 /etc/resolv.conf
sudo rm -f /etc/systemd/resolved.conf.d/360-doh.conf
systemctl --user disable --now doh360-proxy
```

## 7. 思考题

1. 为什么 `/etc/hosts` 条目会覆盖 DoH 结果？什么情况下应该保留这种覆盖？
2. 冷却时间设成 60 秒太长或太短分别有什么问题？
3. 如果完全断网（连明文 DNS 都不通），本方案还能解析域名吗？应该怎么向用户解释？
4. systemd-resolved 原生 DoH（`DNS=https://…` + `DNSOverHTTPS=`）和本教材的用户级代理方案各有什么取舍？

---

## 附录：文件清单

| 文件 | 用途 |
|---|---|
| `doh360-proxy.py` | 代理主程序：自举 + DoH + 回退 + SERVFAIL |
| `doh360-proxy.service` | 用户级 systemd 单元（`Restart=always`） |
| `resolved.conf.d/360-doh.conf` | resolved drop-in，指向本地代理 |
| `scripts/install-user.sh` | 安装用户级代理与服务 |
| `scripts/root-fix.sh` | 需 root：drop-in、nsswitch、resolv.conf、NM 配置 |
| `scripts/verify.sh` | 三路径解析验证 |
| `scripts/test-fallback.sh` | 备用端口演示回退路径 |

所有配置均已脱敏：不包含本机主机名、内网地址或账号信息；回退 DNS 使用公共地址，请按所在网络调整。

许可：MIT。
