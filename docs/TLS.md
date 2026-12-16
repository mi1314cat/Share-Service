# Share-Service TLS 与反代接入

Share-Service 默认仍是 HTTP（`SHARE_BIND=::`、端口 9443），**保持兼容**。
本文给出两种加固方式，推荐 A。

## A. 推荐：Nginx 终止 TLS + 本服务只监听回环 HTTP

原因：内核的 `share_client.py` 目前固定走
`http://127.0.0.1:<port>` 管理 API，`/share` 链接也由调用方拼
`http://`；直接把 9443 改成 TLS 会先打断本机管理调用。先用反代隔离公网，
再逐项升级调用方。

1. 把对外证书放到宿主（Docker Nginx 场景：`/home/web/certs/`，挂到容器
   `/etc/nginx/certs/`）。占位域名 `share.example.com`：

```nginx
# /home/web/conf.d/share.example.com.conf（全部占位值）
server {
    listen 443 ssl http2;
    server_name share.example.com;

    ssl_certificate     /etc/nginx/certs/share.example.com.crt;
    ssl_certificate_key /etc/nginx/certs/share.example.com.key;

    # 只公开分享读取与健康检查；管理 API 绝不能暴露到公网
    location /share/ {
        proxy_pass http://127.0.0.1:9443;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
    location = /api/v1/health {
        proxy_pass http://127.0.0.1:9443;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
    location / { return 404; }
}
```

2. 如需服务端生成的分享 URL 带 https，设置：

```bash
SHARE_PUBLIC_BASE=https://share.example.com
```

3. `docker exec nginx nginx -t && docker exec nginx nginx -s reload` 后，验证：

```bash
curl -fsS --cacert /home/web/certs/share.example.com.crt \
  --resolve share.example.com:443:127.0.0.1 \
  https://share.example.com/api/v1/health
curl -fsS http://127.0.0.1:9443/api/v1/health
```

4. 新入口验收通过、旧链接迁移期结束后，再把 `/etc/proxy-share-service/env`
   的 `SHARE_BIND=::` 改为 `SHARE_BIND=127.0.0.1` 并重启服务
   （这一步会让旧的直连 `http://<host>:9443` 链接失效，务必先公告/保留回退）。

## B. 可选：服务内置原生 TLS（`SHARE_TLS_*`）

`src/share_service.py` 支持可选 TLS，默认关闭（`auto` 且未配证书 = HTTP）：

| 配置/参数 | 说明 |
|---|---|
| `SHARE_TLS_CERT` / `SHARE_TLS_KEY` | 证书/私钥路径（必须同时给；`--tls-cert`/`--tls-key` 可覆盖） |
| `SHARE_TLS_MODE` | `auto`（默认，有配对证书就启用）/ `off` / `require`（无证书则拒绝启动） |
| `SHARE_TRUST_PROXY` | `1` 且来源在 `SHARE_TRUSTED_PROXIES` 时采信 `X-Forwarded-Proto`（默认 `0`） |
| `SHARE_TRUSTED_PROXIES` | 默认 `127.0.0.1,::1` |
| `SHARE_HSTS_MAX_AGE` | 默认 `15552000`；`0` 关闭；只对 HTTPS 响应发送 |

启动校验：证书/私钥存在、PEM 可解析、`load_cert_chain` 配对、notBefore/notAfter
有效（OpenSSL 读取；有效期失败拒绝启动）。配置错误会记录明确错误并退出，
不会静默退回 HTTP。响应增加 `X-Content-Type-Options`、`Referrer-Policy: no-referrer`、
`X-Frame-Options: DENY`，HTTPS 时加 HSTS。
健康检查 `/api/v1/health` 新增 `scheme`、`tls`、`tls_mode`、`public_base` 字段。

安装器：

```bash
bash install.sh --tls-existing --cert /etc/ssl/share.example.com.crt \
  --key /etc/ssl/share.example.com.key \
  --public-base https://share.example.com
bash install.sh --check     # 会打印 协议: https
```

`install.sh` 会校验证书/私钥配对与有效期，重装/修复默认继承已有 env 里的
TLS 参数（不会因一次 repair 把 HTTPS 抹掉）。

> **兼容警告**：内核 `share_client.py` / 分享链接生成当前仍为 `http://`；
> 直接把 9443 切到 TLS 会导致本机内核管理 API 调用失败、旧链接打不开。
> 在调用方升级为跟随 scheme（或全部改走反代）之前，**优先采用方式 A**。

## 排障与健康检查

- `bash install.sh --check`：显示协议、端口、版本、各 provider 数量。
- 管理 API 永远只应走回环 + `SHARE_ADMIN_TOKEN_FILE`，且
  `SHARE_ADMIN_LOOPBACK_ONLY=1` 保持开启；反代模板只放行 `/share/` 与 health。
- 日志只保留 token 前缀（`_redact_secrets`），不要为排障临时关闭脱敏。
- 回退：改回 `SHARE_TLS_MODE=off`（或恢复 env 备份）并重启；旧数据/管理密钥/rotate
  行为不随 TLS 改动。
