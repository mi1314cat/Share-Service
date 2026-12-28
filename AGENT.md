# AGENT.md — Share-Service 接入指南（给 AI Agent / 其他项目）

公共分享链接服务：只管 token、TTL、次数、存储与访问，不生成也不解析任何内核配置。X Core（provider=`xray`）、SB（provider=`sing-box`）、Mihomo（provider=`mihomo`）共用，provider 隔离、互不干扰。详细说明见 [README.md](README.md) 与 `docs/`。

## 安装

一条一键命令（无服务端/客户端角色概念）：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/mi1314cat/Share-Service/main/install.sh)
```

默认程序根 `/root/catmi/share`、数据 `/root/catmi/share/data`（旧 `/opt/proxy-share-service`+`/var/lib/proxy-share-service` 自动迁移+软链兼容，env/密钥 `/etc/proxy-share-service`、unit `/etc/systemd/system`、命令 `/usr/local/bin/proxy-share-service`；`PSS_INSTALL_DIR`/`PSS_DATA_DIR` 可覆盖）。本地已克隆时 `bash install.sh`（幂等）；`--check` 只看状态，`upgrade` 只刷新代码，`uninstall [--force|--purge]` 卸载。

## 非交互调用约定

- 管理 API：`POST/GET/PUT/DELETE /api/v1/shares`，Bearer 鉴权，**只允许回环调用**；公开访问 `GET /share/<token>`，健康检查 `GET /api/v1/health`。
- 内容由各内核本地生成后提交，`content` 对本服务是不可解析字节；不要在本服务里加 provider 分支。
- 错误带机器可读 `code`；创建支持幂等键；HEAD 不扣次数；次数/TTL 耗尽明确报错不假成功。
- `/share/<token>/tun?platform=android|desktop`：sing-box 内容生成带 TUN 入站的手机/电脑配置；非 sing-box 内容 422、非法 platform 400，均不扣次数。
- 向后兼容是硬要求：旧路由/字段/状态码保留，新功能只做增量。

## 反代与链接形态

- 可经 Nginx/KPanel 绑域名 HTTPS：白名单只放行 `location /share/`（天然覆盖 `/tun`），管理 API 永不暴露公网（带转发头的管理请求 403）。
- 配 `SHARE_PUBLIC_BASE=https://域名` 后分享链接自动变域名形态；未配用原地址。

## 安全边界

- 管理密钥只经环境变量/文件注入，不进 argv、不进仓库；日志脱敏。
- 部署前备份程序与数据，可回滚；卸载某 provider 的分享只吊销自己的。
