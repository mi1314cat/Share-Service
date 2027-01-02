# proxy-share-service

当前版本 **1.5.5**（仓库根目录 `VERSION` 文件，与 `src/share_service.py` 的 `VERSION` 常量保持一致；`/api/v1/health` 亦回报该版本）。

一个**公共的分享链接服务**：只管"怎么存、怎么发 Token、怎么限制时间和次数、怎么访问"。

它**不生成也不解析**任何内核的配置。

```
                 proxy-share-service
                  (Token / TTL / max_uses
                   used_count / 存储 / 访问)
                          │
          ┌───────────────┼───────────────┐
          │               │               │
       mihomo         sing-box          xray
          │               │               │
      自己的面板      自己的面板      自己的面板
      只管理自己      只管理自己      只管理自己
```

本服务**自己**也有一个面板（`panel.sh`），管的是整个服务：
看得到全部 provider、能装/升级/卸载服务本身。两者职责不同，不要混。

## 一键安装

一条命令即可（无服务端/客户端角色概念）：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/mi1314cat/Share-Service/main/install.sh)
```

本地已克隆时 `bash install.sh`（幂等）；状态/升级/卸载等次要命令见下文。
给 AI Agent / 其他项目的接入约定见 [AGENT.md](AGENT.md)。

## 边界（硬边界，不接受商量）

| 公共服务负责 | 内核自己负责 |
|---|---|
| Token 生成 | 节点怎么生成 |
| TTL / 过期判断 | 完整配置怎么拼 |
| max_uses / used_count | 内容长什么样 |
| content 的存储与读取 | 什么时候创建、什么时候刷新 |
| 创建 / 查询 / 更新 / 删除 | 面板怎么展示 |
| 公开访问与访问控制 | 客户端要什么格式 |

**`content` 对它是不可解析的字节。** `provider` 与 `type` 都只是元数据，
内部**不允许**出现 `if provider == "mihomo"` 这类分支 —— 加第四个内核时，
`src/share_service.py` 一行都不用改。

## 三类资源

```
type=node     单节点 / 节点集合的分享
type=config   整个内核的完整配置分发
type=file     通用文件分享（不属于任何内核）
```

三者在公共服务眼里**行为完全一致**，只是标签不同。区别只在内核侧怎么生成内容、
面板怎么展示。

`type=file` 是"给一个路径，换一个链接"：把服务器上的某个文件（截图、PDF、
小压缩包、要发给别人的配置……）通过这套 token/TTL/次数 机制发出去，
不用另外架一个临时 HTTP 服务。

## 文件分享

```bash
# 给路径, stdout 直接是 URL
URL=$(bash panel.sh file /root/report.pdf --ttl 24 --max-uses 3)
# 浏览器打开就是下载; 也可以取回来
bash panel.sh fetch <token> --out /tmp/report.pdf
```

几个设计决定：

- **面板读路径，服务存字节**。不把路径交给服务端去读 —— 它跑在 root 下，
  那等于给管理 API 开了一个"读服务器上任意文件"的口子；而且文件一移动、
  备份一轮转，链接就静默失效。上传一次之后内容就是服务的，跟原文件无关了。
- **文本按 utf-8 存，二进制自动走 base64**（`content_encoding` 字段标明）。
  文本文件用浏览器打开是可读的，而不是一串 base64；二进制则保证逐字节不变。
  判定是"能否按 UTF-8 解码且不含 NUL"，也可以用 `--binary` 强制。
- **`filename` 会做净化**再进 `Content-Disposition`（去路径、去引号、去换行）。
  它来自上传方，一律不可信 —— 不净化就是一个 HTTP 头注入。中文名同时给
  ASCII 回退与 `filename*=UTF-8''…`，两种客户端都能存对名字。
- **上限按类型分**：`node`/`config` 4 MiB，`file` 默认 16 MiB
  （`SHARE_MAX_FILE_MB` 可调，改完 `install.sh upgrade` 生效）。
  `content` 是 JSON 里的一整块，读一次要整块进内存，所以别给小内存机器开太大。
  上限由 `/api/v1/health` 的 `max_file_bytes` 报出来，面板照着做本地预检 ——
  两边不各写一个默认值，否则面板会放行一个注定被拒的文件，用户白等一场。
- **`file` 是默认 provider**：它不属于任何内核，但记录必须有 provider（隔离
  不变量），所以单开一个。这样文件分享不会混进内核的列表，内核也看不到它。

## 安装 / 升级 / 卸载

```bash
bash install.sh              # 安装（幂等：已装且健康就什么都不做）
bash install.sh --check      # 只看状态，不做任何改动
bash install.sh upgrade      # 只刷新服务代码并重启（端口/数据/密钥/env 不动）
bash install.sh uninstall              # 没有记录时可直接卸载（数据保留）
bash install.sh uninstall --force      # 有记录时显式确认卸载（数据保留）
bash install.sh uninstall --purge      # 连数据一起删
```

**幂等**：已装过就只做检查，不重装、不改端口、不碰数据。
所以第一个装的内核（比如 M）把它装好之后，后装的 SB/X 会直接复用它。

**升级必须显式**：同一条幂等规则也意味着改了 `share_service.py` 之后再跑
`install.sh` 是**空操作** —— 你会以为升级了其实没有。所以要升级就
`bash install.sh upgrade`。它只换代码：端口、数据、管理密钥、env 一律不动，
替换是原子的（先落 `.new` 再 `mv`，不会让正在运行的进程读到半个文件）。

**`--force` 与 `--purge` 是两件事**：`--force` = "我知道已有链接会失效，仍要卸载
（数据留着）"；`--purge` = "连数据一起删"。有记录却不给任何一个时，卸载会被
拒绝 —— 因为服务一停，M/SB/X 已经发出去的链接会同时失效。

### 内核卸载会不会误删本服务？

**不会。** 这是硬边界：

- M 的 `uninstall_service` / `_uninstall_all` 只认历史遗留的 `mihomo-share`，
  并在 `_uninstall_unit` 里有一道兜底闸门：`proxy-share-service` 直接拒绝删除。
  （曾经这里取的是 `$SHARE_SERVICE`，而它在 `lib/env.sh` 里默认 `mihomo-share`、
  在 `share/share.sh` 里默认 `proxy-share-service` —— 谁生效看 source 顺序。
  一旦取到公共服务而 `SRV_ROOT` 又恰好是 unit 路径的前缀（实测 `SRV_ROOT=/opt`
  或 `/` 就会），卸载 M 会把公共服务一起删掉，SB 和 X 的链接同时断。）
- SB 的 `uninstall.sh` 的 `SERVICES` 里没有它，另有一道同样的兜底闸门，
  并在影响清单里**明说**"公共基础服务不在卸载范围内"。
- 两边的防火墙回收都只按各自的 `.fw-ports` 登记表走，9443 不在任何一张表里，
  所以卸载不会关掉分享端口。

说出来这件事很重要：如果不说，用户会以为面板漏删了，转头自己去
`systemctl disable` —— 那才是真正的事故现场。

## 管理面板

`panel.sh` 是**这个服务自己的**面板，和 M/SB/X 的面板是两回事：

| | 内核面板（M/SB/X 各自的） | 本面板 |
|---|---|---|
| 看得到谁 | 只有自己 provider 的记录 | 全部 provider |
| 能删谁 | 只有自己 provider 的记录 | 任何 provider（需显式指定） |
| 服务本身 | 不碰 | 可装 / 升级 / 重启 / 卸载 |

```bash
bash panel.sh                    # 交互菜单（仅 TTY）
bash panel.sh status [--json]    # 服务状态 + 各内核计数
bash panel.sh list [--provider P] [--json]
bash panel.sh show <token> --provider P
bash panel.sh create --provider P --file F [--tag T] [--ttl H | --expires-at EPOCH] [--max-uses N]
bash panel.sh set <token> --provider P [--file F] [--enable|--disable] [--used-count N]
bash panel.sh del <token> --provider P
bash panel.sh file <文件路径> [--provider file] [--ttl HOURS] [--max-uses N] [--name 名] [--binary]
bash panel.sh backup [--out 路径]   # 备份数据+env+管理密钥 (0600, 含密钥, 按密钥保管)
bash panel.sh restore <备份文件> --force
bash panel.sh fetch <token> [--out 路径]
bash panel.sh clean [--dry-run]
bash panel.sh url <token>
bash panel.sh check | install | upgrade | start | stop | restart | logs [N]
bash panel.sh uninstall [--force] [--purge]
```

### 给调用方脚本的约定

这是 `panel.sh` 存在的主要理由 —— 它能被别的脚本直接调：

1. **非交互优先**：每个动作都有子命令，不需要喂 stdin。
2. **stdout 只放数据**，提示/告警/进度一律走 stderr。
   所以 `TOK=$(panel.sh create ...)` 拿到的一定是 token 本身。
3. **非 TTY 自动关色**（也认 `NO_COLOR`）。
4. **退出码有语义**：

   | 码 | 含义 |
   |---|---|
   | 0 | 成功 |
   | 1 | 失败 / 服务返回错误 |
   | 2 | 用法错误（参数缺失或非法） |
   | 3 | 服务不可达（没装 / 没跑 / 端口不对） |
   | 4 | 记录不存在（**或 provider 不匹配** —— 跨内核的记录在结构上就看不到） |

5. `--json` 输出机器可读结果，字段与 HTTP API 一致。
6. **端口不写死**：从 env 文件与运行时端口文件读 —— 服务可能因端口回避
   而不是 9443。

注意 `list` 不带 `--provider` 时是**管理视角**（列全部并带 provider 列）。
服务端 `/api/v1/shares` 本身是强制要求 provider 的（不给就 400），
面板是先从 `/api/v1/health` 读出有哪些 provider、再逐个查、在本地合并的。
**不要为了省事去给服务端开这个口子** —— 那个 400 正是内核之间互不可见的保证。

**端口回避**：首选端口（默认 9443）被占就自动往后找一个空闲的，并把实际
端口写进 `/etc/proxy-share-service/env`。已装过的机器**沿用 env 里的端口**，
不会每次升级都换 —— 否则所有已发出去的分享链接全废。

## API

公开（不认证 —— 这就是分享链接本身）：

```
GET  /share/<token>      200 内容 / 404 不存在 / 410 失效 / 503 暂不可用
HEAD /share/<token>      200 预检，不消耗额度（Content-Length 是**真实大小**，
                         客户端能在下载前判断值不值得拉）
GET  /share/<token>/tun  sing-box JSON 内容注入 TUN 后下发（见下）
HEAD /share/<token>/tun  同上预检，不消耗额度
GET  /api/v1/health      健康 + API 版本 + 各 provider 计数 + 各类上限

带 `filename` 的记录会回 `Content-Disposition: attachment; …`，浏览器点开即下载。
```

管理（`Authorization: Bearer <admin.token>`，且默认只接受回环来源）：

```
POST   /api/v1/shares                   创建
GET    /api/v1/shares?provider=…        列表（必须带 provider）
GET    /api/v1/shares/<token>?provider=…   单条元数据（不含 content）
PUT    /api/v1/shares/<token>           更新 content / meta / enabled / ttl / expires_at
DELETE /api/v1/shares/<token>?provider=…   删除（必须带 provider）
POST   /api/v1/shares/<token>/rotate?provider=…  原子换 token（保留 content/meta/有效期/次数）
```

程序根默认 `/root/catmi/share`、数据目录默认 `/root/catmi/share/data`（旧 `/opt/proxy-share-service`、`/var/lib/proxy-share-service` 自动迁移并留软链兼容；env/密钥仍 `/etc/proxy-share-service`，unit 仍 `/etc/systemd/system`，命令软链 `/usr/local/bin/proxy-share-service`）与 `shares/<provider>/` 在安装/启动时
幂等收紧为 `0700`，记录文件 `0600`；日志里 32hex token 统一脱敏为前 6 位 + `..`。
`rotate` 在锁内新建同内容的新 token 并删除旧记录，旧链接立即 404，`content_sha256` /
`expires_at` / `max_uses` / `used_count` / `meta` 不变。

创建：

```json
{
  "provider": "mihomo",
  "type": "node",
  "content": "proxies:\n  - name: …",
  "content_type": "text/yaml; charset=utf-8",
  "content_encoding": "utf-8",
  "filename": "report.pdf",
  "ttl": 86400,
  "max_uses": 10,
  "meta": { "tag": "all" }
}
```

`meta` 是**不透明元数据**，公共服务只存不读。内核用它记自己的东西
（比如"这条分享对应哪个节点范围"），用于之后的内容刷新。

`content_encoding` 取 `utf-8`（默认）或 `base64`；标了 `base64` 的内容必须
真能解码 —— 否则存进去是一串坏数据，下载方要等到拉取时才发现，排查毫无线索。

请求体超过上限时回 **413**（不是 400），并**关闭连接**：不读走 body 就应答、
连接又是 keep-alive 的话，服务端会把残留的 body 当成下一个请求行去解析 ——
既错位，又会把整段请求体写进日志。

`token` / `expires_at` 也可以由管理侧指定 —— 前者是给**迁移**用的
（沿用旧 token，已发出去的链接才不会失效），后者是给"已经过期"的记录
用的（`ttl` 表达不了过去的时间点）。

## 关键不变量

都是踩过坑才写下来的，改动时不要动：

1. **先扣次数，再发 body** —— 失败路径（禁用 / 过期 / 用尽 / 无内容）不消耗
   额度；但发送中途断开照扣（防超发优先，锁内扣减、出锁发送）。
2. **两层互斥**：`threading.Lock`（进程内）+ `flock`（跨进程）。
   只加 flock 时同进程多线程共享 fd，flock 根本不阻塞 ——
   实测 12 个并发请求抢 1 次额度会**全部返回 200**（超发 12 倍）。
3. **HEAD 不消耗额度**（客户端预检用）。
4. **provider 隔离（防误操作，非权限隔离）**：列表与删除强制带 provider，
   删除不匹配返回 **404** 不泄露存在性。但全服务共用一把 admin token，
   持有者改 provider 参数即可读写他人记录——这是同一信任域内的约定隔离，
   不是权限边界。

## 数据

```
/root/catmi/share/data/   （旧 /var/lib/proxy-share-service 软链兼容）
├── .share.lock
└── shares/
    ├── mihomo/<token>.json
    ├── sing-box/<token>.json
    └── xray/<token>.json
```

一条记录一个 JSON 文件，按 provider 分目录。个人自用规模（几十条）下
比数据库更简单、可人工检查、无依赖、坏一条不影响其它。

## 文件

```
VERSION                 当前版本号（与 src/share_service.py 的 VERSION 一致）
install.sh              安装 / 升级 / 卸载（含端口回避、幂等）
panel.sh                管理面板（可被其它脚本非交互调用）
src/share_service.py    服务本体（纯标准库，零第三方依赖）
client/share_client.py  参考适配器（内核侧接入用，provider 由 env 决定）
docs/INTEGRATION.md     内核侧接入说明
```

## 接入方式（内核侧）

1. 读 `/etc/proxy-share-service/env` 的 `SHARE_PORT`；
   若存在 `/run/proxy-share-service/port` 以它为准（端口回避后的实际值）。
2. 读 `/etc/proxy-share-service/admin.token` 作为 Bearer 密钥。
3. 检测不到服务就调 `install.sh`（幂等，装过就是空操作）。
4. **只写自己的 `provider`**，不要碰别的。
5. 卸载自己时**只删自己的记录**，不要动本服务。

## 错误码 / 幂等 / 公开链接（1.3.0）

- 管理 API 错误体：`{"error": "人类可读", "code": "MACHINE_CODE", ...}`，
  code 如 `PROVIDER_REQUIRED` / `INVALID_PROVIDER` / `CONTENT_TOO_LARGE` / `TOKEN_EXISTS` / `UNAUTHORIZED` / `NOT_FOUND` /
  `ADMIN_FORWARDED_REJECTED`（管理请求带 Forwarded/X-Forwarded-* 头，403）。
  未知字段与旧类型形态（`enabled:"false"`、`ttl:"3600"`）兼容接受，
  在响应 `warnings` 里明确提示，不静默也不拒绝老客户端。
- 创建支持 `Idempotency-Key` 头：同 provider 同 key 同 body 重放返回 200
  原记录（`idempotent_replay:true`），同 key 不同 body 返回 409
  `IDEMPOTENCY_CONFLICT`。无人值守重试应带幂等键，不要盲重试造重复链接。
- 记录视图含 `state`（active/disabled/expired/used_up）与 `remaining_uses`
  （不限次为 `null`）。
- `SHARE_PUBLIC_BASE=https://域名` 决定返回的 `url` 与 `panel.sh url/file`
  的链接；格式错误启动拒绝。管理 API 恒走回环，永不经公开域名。
  反代挂域名见 `docs/TLS.md`（含 KPanel 绑定注意事项）。
- 备份：`bash panel.sh backup`（数据+env+管理密钥，0600）；恢复
  `bash panel.sh restore <文件> --force`。建议定期备份到异地并加密保管。

## /tun 变体（1.4.0）

原分享链接后加 `/tun`，同一条记录（同一 token / TTL / 次数，GET 扣 1 次、
HEAD 不扣）下发**带 TUN 入站的完整 sing-box 配置**，给手机 SagerNet /
桌面命令行 sing-box 直接导入——没有 tun 入站，SagerNet 不会启动
VpnService，表现为节点测速正常但流量不进代理。

- `?platform=android`：手机用。面板展示手机链接时应把参数拼好。
- `?platform=desktop`（默认）：Windows/Linux/macOS 用。
- `platform=android` 写 `override_android_vpn=true`（与 SB 局域网分发
  对齐，更新前手机直连实测可用配置）；desktop 摘除（非 Android 内核
  写了会 FATAL）。`auto_detect_interface` 保持 true。
- 内容是 sing-box JSON（单节点 `{outbounds:[…]}`、全量聚合、完整客户端
  配置都行）时注入：TUN 入站（不写 `stack`）、sniff + hijack-dns 排到
  `ip_is_private` 之前、缺失时补 direct/DNS（境外 DoH 走隧道防泄露，
  引导解析直连）/`route.final`。
- 内容不是 sing-box JSON（mihomo YAML、xray JSON、文件分享）时明确
  `422 {"code":"TUN_CONTENT_UNSUPPORTED"}`，**不消耗次数**；平台参数
  非法 `400 INVALID_PLATFORM`，同样不扣。原链接行为不变、原样下发。
- 记录视图新增 `tun_url` / `tun_url_path`（与 `url` 同源拼法）。
- 反代白名单：`location /share/` 前缀形态天然覆盖 `/tun` 子路径，
  不要写成 `location ~ ^/share/[0-9a-f]{32}$` 这类精确匹配，否则
  `/tun` 会被反代 404（见 `docs/TLS.md`）。
