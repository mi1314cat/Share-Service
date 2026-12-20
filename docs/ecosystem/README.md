# Share-Service 生态总览（公共分享面）

> 本文档描述 Share-Service 在整个生态中的位置、目录边界、与 PCC/四内核的关系，以及跨项目统一遵守的防火墙联动契约。
> 本文档只描述架构与约定，不包含任何真实服务器地址、域名、IP、账号、token 或对话记录。

## 1. 生态分层中的位置

```
PCC（管理面：Web/UI/API/CLI/MCP，编排与审计）
   │
   │  HTTP 管理 API（Bearer + 默认回环）
   ▼
Share-Service（公共分享面，本项目）
   │  只负责：token / TTL / max_uses / 存储 / 公开访问
   │  不负责：生成/解析任何内核配置（content 不透明）
   │
   ├── 被 xray / mihomo / sing-box / hysteria2 的面板或脚本写入分享内容
   └── 被客户端通过 /share/<token> 公开读取（按 TTL/次数/启用状态）

基础设施（与本项目协作，但不由本项目实现）：
  - Argo：隧道入口层（把本地入口挂到域名；与分享内容无关）
  - Nginx：可选反向代理/TLS 终止（分享面或管理面前置）
  - catSafety：主机防火墙统一管理（若未来涉及端口放行，必须按契约委托）
```

Share-Service 是**独立服务**：有自己的 systemd 单元、数据目录、管理密钥、面板与 API；不嵌入 PCC，也不嵌入任何内核。

## 2. 角色边界

| 负责 | 不负责 |
|---|---|
| token 生成/轮换、TTL/过期、max_uses/used_count | 不生成节点/配置内容 |
| content 存储与读取（对内容不解析） | 不理解 YAML/JSON/订阅语义 |
| 创建/查询/更新/删除/公开访问 | 不管理内核服务生命周期 |
| provider/type 元数据隔离与记录管理 | 不做跨 provider 的隐式操作 |
| 文件分享（按路径上传字节后托管） | 不把服务器任意路径暴露为动态读取接口 |

## 3. 目录/子项目梳理（本仓库）

| 路径 | 职责 | 说明 |
|---|---|---|
| `src/share_service.py` | 服务端主体（HTTP API + 存储 + 清理 + 鉴权） | 纯标准库；`/share/<token>` 公开，`/api/v1/*` 管理面 |
| `install.sh` | 安装/升级/卸载/检查 | 幂等安装；`upgrade` 仅刷新代码；端口回避；不触碰其他内核 |
| `panel.sh` | 本服务管理面板（交互/非交互） | 可被脚本调用；stdout 只放数据；支持跨 provider 运维视角 |
| `client/share_client.py` | 接入参考客户端 | 给内核/脚本复用的轻量调用层（纯标准库） |
| `client/` | 客户端侧辅助 | 接入示例/适配 |
| `docs/INTEGRATION.md` | 内核接入指南 | 创建/刷新/清理/端口发现规则 |
| `docs/TLS.md` | TLS 相关说明 | 部署/证书注意事项 |
| `docs/ecosystem/README.md` | 生态总览（本文档） | 与 PCC/内核/基础设施的关系与契约 |
| `tests/` | 测试 | 服务行为回归 |

## 4. 与 PCC 的关系

- PCC 是 Share-Service 的**管理侧调用方之一**（不是运行时宿主）。
- PCC 通过 Share-Service 管理 API：创建分享、刷新内容、撤销/删除、读取索引元数据；用于“订阅/分享编排”。
- PCC **不**重建 Share-Service 数据库、**不**改 token、**不**改已发出的订阅/分享地址语义。
- Share-Service 的 provider 隔离保证不同内核记录互不误删；PCC/内核调用时必须显式带 provider。

## 5. 与四内核（xray / mihomo / sing-box / hysteria2）的关系

- 四内核负责生成自己要分享的 content（节点/配置/文件内容由调用方准备）。
- Share-Service 只存储与分发；内核侧“内容保鲜”通过更新已有分享记录实现（token/URL 不变）。
- 内核卸载只应删除**自己 provider** 的记录；不得停用/删除 `proxy-share-service` 服务本身（公共服务）。

## 6. 与 Argo / Nginx / catSafety（基础设施）

- **Argo**：隧道入口层，负责把入口挂到域名；不参与 Share-Service 的 token/内容逻辑。
- **Nginx**：可选前置反代/TLS；若用于暴露分享面，需要由部署方保证管理 API 不被公网暴露（管理 API 默认仅回环）。
- **catSafety**：统一防火墙入口；Share-Service 当前无端口放行逻辑（见第 7 节）。

## 7. 防火墙联动契约（统一遵守）

本契约适用于：xray / mihomo / sing-box / hysteria2 / pcc / share-service。Share-Service 当前**没有端口放行/防火墙操作逻辑**（`src/share_service.py` / `install.sh` / `panel.sh` 均不调用 ufw/iptables/nftables/catSafety），因此本次无代码接入；**若未来新增端口放行逻辑，必须按下列规则最小接入**（owner=`share-service`）。

### 7.1 检测与调用（唯一约定）

```sh
# 检测：命令存在 或 api.sh 存在 即视为 catSafety 可用
if command -v catSafety >/dev/null 2>&1 || [ -f /opt/catSafety/api.sh ]; then
  # shell 集成优先：source 后调用函数（幂等，v2 契约：owner 在前）
  [ -f /opt/catSafety/api.sh ] && . /opt/catSafety/api.sh
  catsafety_open  <owner> <portspec...>            # 如: catsafety_open share-service tcp:443
  catsafety_close <owner> <portspec...>            # 如: catsafety_close share-service tcp:443
  # 兼容命令形式（无 api.sh 函数时，v2：owner 在前）
  # catSafety port open  <owner> <port> --proto <tcp|udp|both>
  # catSafety port close <owner> <port> --proto <tcp|udp|both>
else
  echo "[hint] catSafety not installed; skip firewall auto-open (continue)." >&2
  # 继续原逻辑（不报错、不阻断）
fi
```

规则（必须遵守）：
- **owner 固定按项目**：`xray` / `mihomo` / `sing-box` / `hysteria2` / `pcc` / `share-service`（Share-Service 使用 `share-service`）。
- **未安装 catSafety**：不得报错、不得阻断安装/启动/节点创建；继续原逻辑，并打印一次小提示（避免刷屏）。
- **后端选择**：ufw / nftables / iptables 由 catSafety 内部处理；上层项目不得自行直写这些后端。
- **SSH 端口**：由 catSafety 自动检测，**不得写死**。
- **幂等**：重复 open/close 应安全；失败要可诊断，但“catSafety 未安装”分支不得失败。

### 7.2 建议接入位置（仅当未来需要放行端口时）

- `install.sh`：在服务安装/端口确定后（若要自动放行监听端口）按契约调用；失败不阻断安装。
- `panel.sh`：仅在明确的“放行/关闭端口”运维动作中调用；不得默认静默改防火墙。
- `src/share_service.py`：不直接调用系统防火墙命令；防火墙属于主机运维层。

## 8. 共用功能（跨项目）

| 能力 | 归属 | 说明 |
|---|---|---|
| 分享 token/生命周期 | Share-Service | TTL/max_uses/used_count/启用状态 |
| 内容生成 | PCC / 各内核 / 调用脚本 | content 由调用方生成，Share-Service 不解析 |
| 分享编排入口 | PCC | 统一管理面触发创建/刷新/撤销 |
| 内核节点真源 | 四内核 | 节点与配置事实来源不在 Share-Service |
| 防火墙放行 | catSafety（统一入口） | 后端与 SSH 保护由 catSafety 处理 |
