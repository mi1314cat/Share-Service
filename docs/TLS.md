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
# token 脱敏日志格式 (http 段定义一次; 或对 /share/ 直接 access_log off)
# log_format share_redacted '$remote_addr - [$time_local] "$request_method '
#   '$uri_redacted $server_protocol" $status $body_bytes_sent';
# map $request_uri $uri_redacted { "~^/share/" "/share/<redacted>"; default $request_uri; }
server {
    listen 443 ssl;
    http2 on;
    server_name share.example.com;

    ssl_certificate     /etc/nginx/certs/share.example.com.crt;
    ssl_certificate_key /etc/nginx/certs/share.example.com.key;
    add_header Strict-Transport-Security "max-age=15552000" always;

    # 只公开分享读取与健康检查；管理 API 绝不能暴露到公网。
    # proxy_pass 不带 URI 部分, 原样保留 /share/<token> 路径。
    # 前缀形态同时覆盖 /share/<token>/tun 变体 (手机 TUN 配置);
    # 不要改成 location ~ ^/share/[0-9a-f]{32}$ 精确匹配, /tun 会被 404。
    location /share/ {
        limit_except GET HEAD { deny all; }
        access_log off;            # token 不进日志 (或用上面的脱敏格式)
        proxy_cache off;           # 缓存会吞掉次数扣减语义
        proxy_pass http://127.0.0.1:9443;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
    location = /api/v1/health {
        limit_except GET { deny all; }
        proxy_cache off;
        proxy_pass http://127.0.0.1:9443;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
    location / { return 404; }
}
```

2. 设置对外公开 base 并收紧监听（管理 API 恒走回环，不经域名）：

```bash
bash install.sh --public-base https://share.example.com \
  --bind 127.0.0.1 --trust-proxy
# --public-base 只接受 https://域名[/前缀] (回环测试可 http),
# 格式错误 install 与服务启动都会拒绝, 不会生成坏链接。
# SHARE_TRUST_PROXY=1 只让服务采信受信来源的 X-Forwarded-Proto 发 HSTS;
# 管理 API 另有纵深防御: 带 Forwarded/X-Forwarded-* 头的管理请求一律 403
# (SHARE_ADMIN_REJECT_FORWARDED=1 默认开), 即使反代 location 被改成整站
# 转发, 管理面也不会经域名打开。直连回环的管理调用不带这些头, 不受影响。
```

3. `docker exec nginx nginx -t && docker exec nginx nginx -s reload` 后，验证：

```bash
curl -fsS --cacert /home/web/certs/share.example.com.crt \
  --resolve share.example.com:443:127.0.0.1 \
  https://share.example.com/api/v1/health
curl -fsS http://127.0.0.1:9443/api/v1/health
```

4. 验收（缺一不可）：

```bash
curl -fsS https://share.example.com/api/v1/health          # 200
curl -fsSI https://share.example.com/share/<测试token>     # 200 (HEAD 不耗额度)
curl -fsSI "https://share.example.com/share/<测试token>/tun?platform=android"  # sing-box JSON 分享应 200; 非 JSON 应 422 (均不耗额度)
curl -s -o /dev/null -w '%{http_code}\n' https://share.example.com/api/v1/shares  # 必须 404
curl -fsS http://127.0.0.1:9443/api/v1/health             # 回环管理面仍通
```

   注意 `--bind 127.0.0.1` 后旧的直连 `http://<host>:9443` 链接失效，
   务必先公告/保留迁移期。若 Nginx 在 Docker 容器里，`127.0.0.1` 指容器
   自身：upstream 要写宿主机网关地址（如 `host.docker.internal` 或网桥 IP），
   且服务绑定地址要让容器能到达（绑网桥地址或 `::` + 防火墙限制来源），
   上线时实测管理 API 经域名返回 404、且服务日志里反代来源符合预期。

## A2. KPanel / Kejilion 域名绑定注意事项

KPanel「域名绑定」默认是**整站反代**到应用端口，生成的 Nginx 配置没有
location 白名单——直接绑 `127.0.0.1:9443` 会把 `/api/v1/shares` 管理 API
一并公开（服务看到的来源是 Nginx 回环地址，回环门被绕过，只剩 Bearer）。
绑定后必须人工核对生成的站点 conf，改成上面 A 节的白名单形态：

1. 只放行 `location /share/`（GET/HEAD，前缀形态覆盖 `/share/<token>/tun`
   变体；不要用精确匹配正则把 `/tun` 挡在外面）与 `location = /api/v1/health`（GET），
   `location / { return 404; }`；`proxy_pass` 不带 URI；`proxy_cache off`；
   `/share/` 关闭或脱敏 access log（token 不进日志）。
2. 必须绑**独立子域名根路径**（如 `share.example.com/`），不能挂子路径
   （服务路由是绝对路径，无 base-path 支持）。
3. 端口钉死：确认实际端口（`/run/proxy-share-service/port`）与反代 upstream
   一致；端口回避触发后反代会指错端口，绑定/重启后都要复核 health.port。
4. 改完跑 A 节第 4 步四条验收；面板重新生成站点配置后要重新核对白名单
   （纵深防御的 forwarded 头拒绝能兜底管理面，但 health/路径暴露仍要靠白名单）。
5. 最后 `install.sh --public-base https://<域名> --bind <回环或网桥> --trust-proxy`
   并确认 `panel.sh url <token>` 与各内核 list 输出的都是 https 域名链接。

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
