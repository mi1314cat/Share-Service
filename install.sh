#!/usr/bin/env bash
# =============================================================
# proxy-share-service · 安装 / 升级 / 卸载
#
# 这是一个**公共基础服务**, 不属于任何内核。M / SB / X 都只是它的调用方:
#
#     M ─┐
#     SB ├──→ proxy-share-service  (只做 Token/TTL/max_uses/存储/访问)
#     X ─┘
#
# 三条设计原则:
#   1. **幂等**: 已装过就只做检查, 不重装、不改端口、不碰数据。
#      SB/X 后装时必须能直接复用 M 装好的那一份。
#   2. **端口回避**: 首选端口被占就自动往后找一个空闲的, 并把实际端口
#      落到 env 文件 —— 服务器上已经有别的服务占着 9443 也不会装不上。
#   3. **内核不拥有它**: 卸载内核时不删它。只有这里能卸载。
#
# 用法:
#   bash install.sh               # 安装或升级 (幂等)
#   bash install.sh --check       # 只检查状态, 不做任何改动
#   bash install.sh upgrade       # 只刷新服务代码并重启 (端口/数据/密钥不动)
#   bash install.sh uninstall --force   # 卸载服务 (数据保留; 有记录时必须显式确认)
#   bash install.sh uninstall --purge   # 连数据一起删
#   bash install.sh uninstall           # 没有记录时可直接卸载
#
# 环境变量:
#   PSS_SRC_DIR=<目录>   从本地目录取源码 (不下载); 默认用脚本自身所在目录
#   PSS_PORT=<端口>      首选端口, 默认 9443
#   PSS_REPO_RAW=<URL>   从远端取源码时的 raw 前缀
#   PSS_TLS_CERT/PSS_TLS_KEY   可选 TLS 证书/私钥路径 (也可用 --cert/--key)
#   PSS_TLS_MODE=auto|off|require  默认 auto: 配了 cert+key 就启用原生 TLS
#   PSS_PUBLIC_BASE=URL  分享链接的对外前缀 (如 https://share.example.com)
#   PSS_BIND=ADDR        监听地址，默认 ::（双栈）；反代场景可设 127.0.0.1
#   PSS_INSTALL_DIR=目录 程序根，默认 /root/catmi/share（统一根；旧
#                        /opt/proxy-share-service 自动迁移+软链兼容）
#   PSS_DATA_DIR=目录    数据根，默认 $PSS_INSTALL_DIR/data（旧
#                        /var/lib/proxy-share-service 自动迁移+软链）
#                        env/密钥仍 /etc/proxy-share-service，unit 仍
#                        /etc/systemd/system，命令软链 /usr/local/bin
#   PSS_TRUST_PROXY=1    只有部署在受信反代后才开启 X-Forwarded-Proto 信任
# 注意: 内核 share_client 当前走 http://127.0.0.1:<port> 管理 API；启用原生
#       TLS 前请先升级调用方，或优先用 Nginx 在 443 终止 TLS 并反代到 HTTP 回环。
# =============================================================
set -uo pipefail

SERVICE="${PSS_SERVICE:-proxy-share-service}"
ETC="${PSS_ETC_DIR:-/etc/$SERVICE}"
ENV_FILE=$ETC/env
TOKEN_FILE=$ETC/admin.token
# 统一根 /root/catmi/share。显式覆盖保留；仅默认根（或显式
# PSS_MIGRATE_FROM/PSS_DATA_MIGRATE_FROM）才迁移旧路径，隔离安装
# （PSS_INSTALL_DIR=/tmp/...）绝不搬动/劫持现网旧目录。
INSTALL_DIR_EXPLICIT=0; [[ -n "${PSS_INSTALL_DIR:-}" ]] && INSTALL_DIR_EXPLICIT=1
DATA_DIR_EXPLICIT=0; [[ -n "${PSS_DATA_DIR:-}" ]] && DATA_DIR_EXPLICIT=1
INSTALL_DIR="${PSS_INSTALL_DIR:-/root/catmi/share}"
DATA_DIR="${PSS_DATA_DIR:-$INSTALL_DIR/data}"
OLD_INSTALL_DIR="${PSS_MIGRATE_FROM:-/opt/$SERVICE}"
OLD_DATA_DIR="${PSS_DATA_MIGRATE_FROM:-/var/lib/$SERVICE}"
MIGRATED=0
UNIT="${PSS_UNIT_FILE:-/etc/systemd/system/$SERVICE.service}"
PORT_FILE="${PSS_PORT_FILE:-/run/$SERVICE/port}"
PREFERRED_PORT="${PSS_PORT:-9443}"
REPO_RAW="${PSS_REPO_RAW:-https://raw.githubusercontent.com/mi1314cat/Share-Service/main}"
TLS_MODE="${PSS_TLS_MODE:-}"
TLS_CERT="${PSS_TLS_CERT:-}"
TLS_KEY="${PSS_TLS_KEY:-}"
PUBLIC_BASE="${PSS_PUBLIC_BASE:-}"
BIND_ADDR="${PSS_BIND:-}"
TRUST_PROXY="${PSS_TRUST_PROXY:-}"
UNINSTALL_ARGS=()

_c(){ [[ -t 1 ]] && printf '\033[%sm%s\033[0m\n' "$1" "$2" || printf '%s\n' "$2"; }
ok(){ _c 32 "  ✓ $1"; }
warn(){ _c 33 "  ! $1"; }
err(){ _c 31 "  ✗ $1"; }
dim(){ _c 90 "    $1"; }

need_root(){ [[ "${EUID:-$(id -u)}" -eq 0 ]] || { err "需要 root"; exit 1; }; }

# /root 默认 0700：非 root 调用方（PCC/各内核面板）要能穿到
# /root/catmi/share/panel.sh。只加 o+x（711 穿透、不可列目录），
# 数据/env/密钥目录本身仍 0700/0600。
ensure_traverse(){
    local d="$1"
    while [[ "$d" == /root || "$d" == /root/* ]]; do
        chmod o+x "$d" 2>/dev/null || true
        [[ "$d" == /root ]] && break
        d="$(dirname "$d")"
    done
}
# 旧路径 -> 新路径：整目录 mv + 旧处留软链兼容。两边都有内容时
# 不自动合并（防数据丢失），只告警。返回 0=已迁移/已兼容。
migrate_dir(){ # <old> <new> <label>
    local old="$1" new="$2" label="$3"
    [[ "$old" != "$new" ]] || return 0
    if [[ -L "$old" ]]; then
        [[ "$(readlink -f "$old" 2>/dev/null)" == "$(readlink -f "$new" 2>/dev/null)" ]] && return 0
        warn "旧${label} $old 是指向别处的软链，未动它"; return 0
    fi
    if [[ -d "$old" ]]; then
        if [[ -e "$new" && -n "$(ls -A "$new" 2>/dev/null)" ]]; then
            warn "旧${label} $old 与新 $new 同时存在且新目录非空，不自动合并；本次用 $new，旧数据请人工核对"
            return 0
        fi
        mkdir -p "$(dirname "$new")" || return 1
        rmdir "$new" 2>/dev/null || true
        ok "迁移旧${label}: $old -> $new（旧路径留软链兼容）"
        mv "$old" "$new" || { err "迁移失败: $old -> $new"; return 1; }
        ln -s "$new" "$old" 2>/dev/null || warn "旧路径软链创建失败: $old"
        MIGRATED=1
    elif [[ -d "$new" && ! -e "$old" && -w "$(dirname "$old")" ]]; then
        ln -s "$new" "$old" 2>/dev/null || true
    fi
    return 0
}
migrate_legacy(){
    if [[ "$INSTALL_DIR_EXPLICIT" == 0 || -n "${PSS_MIGRATE_FROM:-}" ]]; then
        migrate_dir "$OLD_INSTALL_DIR" "$INSTALL_DIR" "程序目录" || return 1
    fi
    if [[ "$DATA_DIR_EXPLICIT" == 0 || -n "${PSS_DATA_MIGRATE_FROM:-}" ]]; then
        # 数据在程序目录内：先迁程序再迁数据，顺序不可反
        migrate_dir "$OLD_DATA_DIR" "$DATA_DIR" "数据目录" || return 1
    fi
    ensure_traverse "$(dirname "$INSTALL_DIR")"
    return 0
}
# 命令软链 /usr/local/bin/proxy-share-service -> panel.sh；
# 隔离安装不抢现网已指向别处的软链。
link_command(){
    local link=/usr/local/bin/$SERVICE
    [[ -w /usr/local/bin ]] || return 0
    if [[ ! -e "$link" && ! -L "$link" ]] \
       || [[ "$(readlink -f "$link" 2>/dev/null)" == "$INSTALL_DIR/panel.sh" ]] \
       || [[ "$INSTALL_DIR_EXPLICIT" == 0 ]]; then
        ln -sf "$INSTALL_DIR/panel.sh" "$link" 2>/dev/null || true
    fi
}

# 下载：先尊重现有代理变量，失败再直连重试。家里 TUN/旧客户端留下的
# http_proxy 指向已失效端口时，一键不能因此装不上（SB 实锤同类问题）。
dl_file() { # <url> <dest>
    local url="$1" dest="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --max-time 30 "$url" -o "$dest" 2>/dev/null && return 0
        curl -fsSL --noproxy '*' --max-time 30 "$url" -o "$dest" 2>/dev/null && return 0
    fi
    if command -v wget >/dev/null 2>&1; then
        wget -qO "$dest" --timeout=30 "$url" 2>/dev/null && return 0
        wget -qO "$dest" --no-proxy --timeout=30 "$url" 2>/dev/null && return 0
    fi
    rm -f "$dest"; return 1
}

# 启动前校验：新代码先验语法+关键标记，坏文件/旧缓存截断文件绝不替换现网。
validate_service_src() { # <file>
    [[ -s "$1" ]] || return 1
    grep -q '^VERSION = ' "$1" && grep -q 'class Handler' "$1" || return 1
    python3 - "$1" <<'PY' 2>/dev/null
import sys
compile(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1], "exec")
PY
}

# ---------------------------------------------------------------- 端口工具
#
# 用**真正 bind 一次**来判断, 而不是 grep ss:
#   - ss 会把 TIME_WAIT 也算成"占用", 于是明明能绑却说不行
#   - 反过来说, 只 listen 在 IPv4 的进程不挡 IPv6 绑定, 只看 ss 容易误判
port_free() { # <port>  0=空闲
    python3 - "$1" <<'PY' 2>/dev/null
import socket, sys
p = int(sys.argv[1])
for fam, addr in ((socket.AF_INET6, "::"), (socket.AF_INET, "0.0.0.0")):
    try:
        s = socket.socket(fam, socket.SOCK_STREAM)
        if fam == socket.AF_INET6:
            try: s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except OSError: pass
        s.bind((addr, p)); s.close()
    except OSError:
        sys.exit(1)
sys.exit(0)
PY
}

pick_port() { # <preferred> -> 打印一个空闲端口
    local p="$1" i
    if port_free "$p"; then printf '%s' "$p"; return 0; fi
    for ((i = p + 1; i <= p + 200; i++)); do
        if port_free "$i"; then printf '%s' "$i"; return 0; fi
    done
    return 1
}

port_in_use_by() { # <port> -> 打印占用者 (尽力而为, 仅用于提示)
    ss -lntp 2>/dev/null | awk -v p=":$2" '$4 ~ p"$" {print $6}' | head -1
}

# ---------------------------------------------------------------- 运行状态
svc_active(){ systemctl is-active --quiet "$SERVICE" 2>/dev/null; }
svc_installed(){ [[ -f "$UNIT" ]]; }
current_port(){
    # 运行时端口文件优先 (实际绑定值, 端口回避后与 env 可能不同), 与 panel/client 一致
    local p=""
    [[ -f "$PORT_FILE" ]] && p=$(head -1 "$PORT_FILE" 2>/dev/null)
    [[ -z "$p" && -f "$ENV_FILE" ]] && p=$(sed -n 's/^SHARE_PORT=//p' "$ENV_FILE" | head -1)
    printf '%s' "${p:-$PREFERRED_PORT}"
}

validate_public_base(){ # <url> 空=合法(未配置); https 或回环 http, 无 userinfo/query/fragment/空白
    local b="$1"
    [[ -z "$b" ]] && return 0
    python3 - "$b" <<'PY'
import sys, urllib.parse
v = sys.argv[1]
if any(c.isspace() or ord(c) < 0x20 for c in v): sys.exit(1)
u = urllib.parse.urlsplit(v)
if u.scheme not in ("http", "https") or not u.hostname: sys.exit(1)
if u.username or u.password or u.query or u.fragment: sys.exit(1)
try: _ = u.port
except ValueError: sys.exit(1)
if u.scheme == "http" and u.hostname not in ("127.0.0.1", "::1", "localhost"):
    sys.exit(1)
PY
}

validate_env_value(){ # <name> <value> env 文件无引号展开, 空白/换行即注入
    case "$2" in
        *[[:space:]]*) err "$1 含空白字符, 拒绝写入 env: $2"; return 1 ;;
    esac
    return 0
}

env_val(){ # <file> <key>
    [[ -f "$1" ]] || return 0
    sed -n "s/^$2=//p" "$1" | head -1
}

validate_share_tls_pair(){
    local cert="${1:-}" key="${2:-}"
    [[ -n "$cert" && -n "$key" ]] || { err "TLS 需要同时提供 --cert 与 --key"; return 1; }
    [[ -f "$cert" && -f "$key" ]] || { err "证书或私钥不存在: $cert / $key"; return 1; }
    python3 - "$cert" "$key" <<'PY' || return 1
import ssl, sys
cert, key = sys.argv[1], sys.argv[2]
try:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
except Exception as e:
    print("TLS 证书/私钥无效或不配对: %s" % e, file=sys.stderr)
    sys.exit(1)
PY
    openssl x509 -in "$cert" -noout -checkend 0 >/dev/null 2>&1 \
        || { err "TLS 证书已过期或无法解析: $cert"; return 1; }
    return 0
}

_probe_host_from_cert(){
    local cert="$1" host
    host="$(openssl x509 -in "$cert" -noout -ext subjectAltName 2>/dev/null \
        | tr ',' '\n' | sed -n 's/.*DNS:\([^ ]*\).*/\1/p' | head -1)"
    if [[ -z "$host" ]]; then
        host="$(openssl x509 -in "$cert" -noout -subject 2>/dev/null \
            | sed -n 's/.*CN *= *\([^,/]*\).*/\1/p' | head -1 | tr -d ' ')"
    fi
    [[ -z "$host" ]] && host="127.0.0.1"
    [[ "$host" == \** ]] && host="www.${host#\*.}"
    printf '%s' "$host"
}

https_json(){ # <port> <path> <cert>  信任校验证书，绝不 -k
    local port="$1" path="$2" cert="$3" host out
    host="$(_probe_host_from_cert "$cert")"
    # 1) 系统 CA（公网证书/内网已信任 CA）
    out="$(curl -sS --noproxy '*' --max-time 5 --resolve "$host:$port:127.0.0.1" \
        "https://$host:$port$path" 2>/dev/null)" && { printf '%s' "$out"; return 0; }
    # 2) 显式信任该证书本身（自签/内网证书）
    out="$(curl -sS --noproxy '*' --max-time 5 --cacert "$cert" --resolve "$host:$port:127.0.0.1" \
        "https://$host:$port$path" 2>/dev/null)" && { printf '%s' "$out"; return 0; }
    return 1
}

health_json(){
    local port cert key mode
    port="$(current_port)"
    cert="$(env_val "$ENV_FILE" SHARE_TLS_CERT)"
    key="$(env_val "$ENV_FILE" SHARE_TLS_KEY)"
    mode="$(env_val "$ENV_FILE" SHARE_TLS_MODE)"; [[ -z "$mode" ]] && mode="auto"
    if [[ -n "$cert" && -n "$key" && "$mode" != "off" ]]; then
        https_json "$port" "/api/v1/health" "$cert"
    else
        curl -s --noproxy '*' --max-time 5 "http://127.0.0.1:$port/api/v1/health" 2>/dev/null
    fi
}

do_check() {
    echo "════ $SERVICE 状态 ════"
    if svc_installed; then ok "已安装 ($UNIT)"; else warn "未安装"; return 1; fi
    local p; p=$(current_port)
    printf '  端口      : %s\n' "$p"
    local scheme="http" cert mode
    cert="$(env_val "$ENV_FILE" SHARE_TLS_CERT)"
    mode="$(env_val "$ENV_FILE" SHARE_TLS_MODE)"; [[ -z "$mode" ]] && mode="auto"
    [[ -n "$cert" && "$mode" != "off" ]] && scheme="https"
    printf '  协议      : %s\n' "$scheme"
    if [[ -f "$PORT_FILE" ]] && [[ "$(head -1 "$PORT_FILE" 2>/dev/null)" != "$p" ]]; then
        printf '  实际端口  : %s (端口回避后的值)\n' "$(head -1 "$PORT_FILE")"
    fi
    if svc_active; then ok "运行中"; else err "未运行"; fi
    local h; h=$(health_json)
    if [[ -n "$h" ]]; then
        ok "健康检查通过"
        printf '  API 版本  : %s\n' "$(printf '%s' "$h" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("api_version","?"))' 2>/dev/null)"
        printf '  版本      : %s\n' "$(printf '%s' "$h" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("version","?"))' 2>/dev/null)"
        printf '  各内核分享: %s\n' "$(printf '%s' "$h" | python3 -c 'import sys,json;d=json.load(sys.stdin).get("providers",{});print(", ".join("%s=%d"%(k,v["total"]) for k,v in d.items()) or "（无）")' 2>/dev/null)"
    else
        warn "健康检查未通过 (端口可能还没起来)"
    fi
    [[ -f "$TOKEN_FILE" ]] && ok "管理密钥已配置" || warn "管理密钥缺失"
}

# ---------------------------------------------------------------- 取源码
fetch_src() { # <目标目录>  结果经 validate_service_src 校验才算成功
    local dest="$1" self_dir src local_ver="" remote_ver="" vtmp
    self_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    src="${PSS_SRC_DIR:-$self_dir}"
    mkdir -p "$dest" || return 1
    if [[ -f "$src/src/share_service.py" ]]; then
        # 旧缓存防护：本地目录可能是很久以前的克隆/缓存。新 install.sh 配旧
        # 源码静默装旧文件是 SB 实锤过的坑——与远端 VERSION 比对，不一致
        # 就拉远端；远端不可达才用本地（离线安装不被拖死）。显式
        # PSS_SRC_DIR 表示调用方指定源码，不做比对。
        if [[ -z "${PSS_SRC_DIR:-}" && "$src" != "$INSTALL_DIR" ]]; then
            local_ver=$(grep -m1 '^VERSION' "$src/src/share_service.py" | cut -d'"' -f2)
            vtmp=$(mktemp)
            if dl_file "$REPO_RAW/VERSION" "$vtmp"; then
                remote_ver=$(head -1 "$vtmp" | tr -d ' \r')
            fi
            rm -f "$vtmp"
            if [[ -n "$remote_ver" && -n "$local_ver" && "$remote_ver" != "$local_ver" ]]; then
                warn "本地源码版本 $local_ver 与远端 $remote_ver 不一致（旧缓存？），改拉远端"
                if dl_file "$REPO_RAW/src/share_service.py" "$dest/share_service.py" \
                   && validate_service_src "$dest/share_service.py"; then
                    return 0
                fi
                warn "远端拉取失败，回落本地源码 $local_ver"
            fi
        fi
        cp -f "$src/src/share_service.py" "$dest/share_service.py" || return 1
        validate_service_src "$dest/share_service.py" || {
            err "本地 share_service.py 校验失败（语法/标记），拒绝安装"; return 1; }
        return 0
    fi
    dl_file "$REPO_RAW/src/share_service.py" "$dest/share_service.py" || return 1
    validate_service_src "$dest/share_service.py" || {
        err "下载的 share_service.py 校验失败，拒绝安装"; return 1; }
}

# 面板与安装器本体也要落到 $INSTALL_DIR：一键新装后用户靠 panel.sh 进菜单，
# PCC 也固定调用 $INSTALL_DIR/panel.sh；panel 的 install/upgrade/uninstall
# 又靠同目录 install.sh。只装 share_service.py 会让三者全部找不到文件。
# 原子替换（tmp+mv），避免覆盖正在运行的 install.sh 本体；替换前 bash -n。
fetch_aux() {
    local self_dir src f tmp
    self_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    src="${PSS_SRC_DIR:-$self_dir}"
    mkdir -p "$INSTALL_DIR" || return 1
    for f in panel.sh install.sh; do
        tmp="$INSTALL_DIR/.$f.tmp.$$"
        if [[ -f "$src/$f" && "$src" != "$INSTALL_DIR" ]]; then
            cp -f "$src/$f" "$tmp" || { rm -f "$tmp"; return 1; }
        elif [[ "$src" == "$INSTALL_DIR" && -f "$INSTALL_DIR/$f" && -z "${PSS_SRC_DIR:-}" ]]; then
            # 从已安装目录运行（如 panel 调 upgrade）：本地没有更新源，
            # 尝试远端刷新，拉不到就保留现有文件不算失败。
            dl_file "$REPO_RAW/$f" "$tmp" || { rm -f "$tmp"; continue; }
        else
            dl_file "$REPO_RAW/$f" "$tmp" || { rm -f "$tmp"; return 1; }
        fi
        if ! bash -n "$tmp" 2>/dev/null; then
            rm -f "$tmp"; err "$f 语法校验失败，拒绝替换"; return 1
        fi
        chmod 755 "$tmp" && mv -f "$tmp" "$INSTALL_DIR/$f" || { rm -f "$tmp"; return 1; }
    done
    return 0
}

# ---------------------------------------------------------------- 安装
do_install() {
    echo "════ 安装 $SERVICE ════"
    migrate_legacy || return 1
    # 显式请求的配置与现有 env 不同才算变更 (含 --bind/--trust-proxy,
    # 以前单独改这两项会被幂等逻辑吞掉, 误以为已生效)
    local tls_change=0 _k _req _old
    for _pair in "SHARE_TLS_CERT:${TLS_CERT:-}" "SHARE_TLS_KEY:${TLS_KEY:-}" \
                 "SHARE_TLS_MODE:${TLS_MODE:-}" "SHARE_PUBLIC_BASE:${PUBLIC_BASE:-}" \
                 "SHARE_BIND:${BIND_ADDR:-}" "SHARE_TRUST_PROXY:${TRUST_PROXY:-}"; do
        _k="${_pair%%:*}"; _req="${_pair#*:}"
        [[ -z "$_req" ]] && continue
        _old="$(env_val "$ENV_FILE" "$_k")"
        [[ "$_req" != "$_old" ]] && tls_change=1
    done
    if [[ -n "${PUBLIC_BASE:-}" ]] && ! validate_public_base "$PUBLIC_BASE"; then
        err "--public-base 不合法: $PUBLIC_BASE (应为 https://域名[/前缀], 回环测试可 http)"
        return 1
    fi

    # ---- 幂等: 已装过就只做检查 ----
    #
    # ★ 这是"多内核共存"的关键路径: SB/X 后装时必须直接复用 M 装好的那一份。
    #   所以**只要服务在跑且健康, 就绝不重装、不改端口、不碰数据**。
    if svc_installed; then
        local h; h=$(health_json)
        if [[ -n "$h" && "$h" == *'"status"'* ]] && (( tls_change == 0 )) && (( MIGRATED == 0 )); then
            # 服务不动，但补齐/刷新 panel.sh + install.sh（旧一键没装面板，
            # PCC 与用户菜单都靠它）；拉不到只告警，不影响已运行服务。
            if fetch_aux; then
                ok "面板已就位 $INSTALL_DIR/panel.sh"
            else
                warn "panel.sh/install.sh 刷新失败（服务本身不受影响）"
            fi
            # 健康不等于最新：用户重跑一键多半是来更新的。旧逻辑直接复用
            # 旧代码且不重启，用户以为升级了其实没有（SB 同类实锤）。
            # 拉一份新代码比对：不同就走 upgrade（保端口/数据/密钥并重启，
            # 健康失败自动回滚）；拉不到才纯复用并明说。
            link_command; ensure_traverse "$(dirname "$INSTALL_DIR")"
            local _utmp; _utmp=$(mktemp -d)
            if fetch_src "$_utmp" && ! cmp -s "$_utmp/share_service.py" "$INSTALL_DIR/share_service.py"; then
                rm -rf "$_utmp"
                warn "检测到新版本代码 —— 自动升级并重启（端口/数据/密钥不变）"
                do_upgrade; return $?
            fi
            rm -rf "$_utmp"
            ok "已存在且运行正常 —— 直接复用（代码已是最新或远端暂不可达）"
            local p; p=$(current_port)
            printf '  端口: %s\n' "$p"
            printf '  版本: %s\n' "$(printf '%s' "$h" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("version","?"))' 2>/dev/null)"
            dim "（内核侧只需读取 $ENV_FILE 里的 SHARE_PORT 即可接入）"
            return 0
        fi
        if (( MIGRATED == 1 )); then
            warn "已迁移到统一根 $INSTALL_DIR —— 将更新 env/unit 路径并重启（端口/数据/密钥保持不变）"
        elif (( tls_change == 1 )); then
            warn "检测到配置变更请求 (TLS/公开地址/绑定/反代信任) —— 将更新 env 并重启（端口与数据保持不变）"
        else
            warn "已安装但健康检查未通过 —— 将修复 (端口与数据保持不变)"
        fi
    fi

    # ---- 端口 ----
    #
    # ★ 端口回避: 首选端口被别人占了就自动换一个。
    #   已装过的机器**沿用 env 里记着的端口**, 不能每次升级都换
    #   —— 否则所有已发出去的分享链接全废。
    local port
    if [[ -f "$ENV_FILE" ]]; then
        port=$(sed -n 's/^SHARE_PORT=//p' "$ENV_FILE" | head -1)
    fi
    if [[ -z "${port:-}" ]]; then
        if port_free "$PREFERRED_PORT"; then
            port="$PREFERRED_PORT"
            ok "端口 $port 可用"
        else
            local who; who=$(port_in_use_by "$PREFERRED_PORT" "$PREFERRED_PORT")
            warn "首选端口 $PREFERRED_PORT 已被占用${who:+ ($who)}"
            port=$(pick_port "$PREFERRED_PORT") || { err "端口区间内无可用端口"; return 1; }
            ok "端口回避: $PREFERRED_PORT -> $port"
        fi
    else
        ok "沿用已有端口 $port"
        if ! port_free "$port"; then
            local who; who=$(port_in_use_by "$port" "$port")
            warn "端口 $port 当前不可用${who:+ (被 $who 占用)} —— 服务启动时会自行回避"
        fi
    fi

    # ---- 目录与密钥 ----
    mkdir -p "$ETC" "$DATA_DIR" "$DATA_DIR/shares" "$INSTALL_DIR" /run/$SERVICE
    # 分享记录的文件名就是 <token>.json —— token 是公开 /share 的凭据,
    # 数据目录必须 root 私有 (0700); 记录文件由服务以 0600 写入.
    chmod 700 "$ETC" "$DATA_DIR" "$DATA_DIR/shares" 2>/dev/null || true
    if [[ -d "$DATA_DIR/shares" ]]; then
        for pdir in "$DATA_DIR"/shares/*/; do
            [[ -d "$pdir" ]] || continue
            chmod 700 "$pdir" 2>/dev/null || true
        done
    fi
    [[ -f "$DATA_DIR/.share.lock" ]] && chmod 600 "$DATA_DIR/.share.lock" 2>/dev/null || true

    if [[ ! -f "$TOKEN_FILE" ]]; then
        # 32 字节 hex, 权限 0600。管理 API 与公开访问靠它分离。
        ( umask 077; openssl rand -hex 32 > "$TOKEN_FILE" ) 2>/dev/null \
            || ( umask 077; head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$TOKEN_FILE" )
        chmod 600 "$TOKEN_FILE"
        ok "已生成管理密钥 $TOKEN_FILE"
    else
        ok "沿用已有管理密钥"
    fi

    # ---- 代码 ---- 先落临时目录校验，再原子替换；旧版留 .bak 供回滚。
    local _ctmp; _ctmp=$(mktemp -d) || return 1
    if ! fetch_src "$_ctmp"; then
        err "取不到 share_service.py (本地没有, 远端也拉不到)"
        rm -rf "$_ctmp"; return 1
    fi
    [[ -f "$INSTALL_DIR/share_service.py" ]] && \
        cp -f "$INSTALL_DIR/share_service.py" "$INSTALL_DIR/share_service.py.bak"
    install -m 755 "$_ctmp/share_service.py" "$INSTALL_DIR/.share_service.py.new" \
        && mv -f "$INSTALL_DIR/.share_service.py.new" "$INSTALL_DIR/share_service.py" \
        || { err "写入服务代码失败"; rm -rf "$_ctmp"; return 1; }
    rm -rf "$_ctmp"
    chmod 755 "$INSTALL_DIR/share_service.py"
    ok "服务代码已就位 $INSTALL_DIR/share_service.py"
    dim "版本: $(grep -m1 '^VERSION' "$INSTALL_DIR/share_service.py" | cut -d'"' -f2)"
    if fetch_aux; then
        ok "面板已就位 $INSTALL_DIR/panel.sh（bash $INSTALL_DIR/panel.sh 进菜单）"
    else
        warn "panel.sh/install.sh 拉取失败（服务可运行，但菜单/PCC 状态不可用）"
    fi

    # ---- TLS（可选）----
    # 修复/重装时默认继承已有 env 里的 TLS 配置，不能因为一次 repair 把 HTTPS 抹掉。
    local old_tls_mode old_tls_cert old_tls_key old_public_base old_bind old_trust
    old_tls_mode="$(env_val "$ENV_FILE" SHARE_TLS_MODE)"
    old_tls_cert="$(env_val "$ENV_FILE" SHARE_TLS_CERT)"
    old_tls_key="$(env_val "$ENV_FILE" SHARE_TLS_KEY)"
    old_public_base="$(env_val "$ENV_FILE" SHARE_PUBLIC_BASE)"
    old_bind="$(env_val "$ENV_FILE" SHARE_BIND)"
    old_trust="$(env_val "$ENV_FILE" SHARE_TRUST_PROXY)"
    local tls_mode="${TLS_MODE:-${old_tls_mode:-auto}}"
    local tls_cert="${TLS_CERT:-$old_tls_cert}"
    local tls_key="${TLS_KEY:-$old_tls_key}"
    local public_base="${PUBLIC_BASE:-$old_public_base}"
    local bind_addr="${BIND_ADDR:-${old_bind:-::}}"
    local trust_proxy="${TRUST_PROXY:-${old_trust:-0}}"
    # 修复/重装保留自定义值, 不重置回默认
    local old_max_file old_auto_clean old_clean_int old_clean_grace old_trusted old_hsts old_reject_fwd
    old_max_file="$(env_val "$ENV_FILE" SHARE_MAX_FILE_MB)"; old_max_file="${old_max_file:-16}"
    old_auto_clean="$(env_val "$ENV_FILE" SHARE_AUTO_CLEAN)"; old_auto_clean="${old_auto_clean:-1}"
    old_clean_int="$(env_val "$ENV_FILE" SHARE_CLEAN_INTERVAL)"; old_clean_int="${old_clean_int:-300}"
    old_clean_grace="$(env_val "$ENV_FILE" SHARE_CLEAN_GRACE)"; old_clean_grace="${old_clean_grace:-0}"
    old_trusted="$(env_val "$ENV_FILE" SHARE_TRUSTED_PROXIES)"; old_trusted="${old_trusted:-127.0.0.1,::1}"
    old_hsts="$(env_val "$ENV_FILE" SHARE_HSTS_MAX_AGE)"; old_hsts="${old_hsts:-15552000}"
    old_reject_fwd="$(env_val "$ENV_FILE" SHARE_ADMIN_REJECT_FORWARDED)"; old_reject_fwd="${old_reject_fwd:-1}"
    validate_public_base "$public_base" || { err "SHARE_PUBLIC_BASE 不合法: $public_base"; return 1; }
    local _v
    for _v in "$tls_cert" "$tls_key" "$public_base" "$bind_addr"; do
        validate_env_value "env 值" "$_v" || return 1
    done
    case "$bind_addr" in
        ::|0.0.0.0|127.0.0.1|::1|*.*|*:*) ;;
        *) err "SHARE_BIND 只接受 IPv4/IPv6 字面量（收到: $bind_addr）"; return 1 ;;
    esac
    case "$trust_proxy" in
        0|1|true|false|yes|no|on|off) ;;
        *) err "SHARE_TRUST_PROXY 只接受 0/1（收到: $trust_proxy）"; return 1 ;;
    esac
    case "$tls_mode" in
        auto|off|require) ;;
        *) err "SHARE_TLS_MODE 只接受 auto|off|require（收到: $tls_mode）"; return 1 ;;
    esac
    if [[ -n "$tls_cert" || -n "$tls_key" ]]; then
        if [[ "$tls_mode" != "off" ]]; then
            validate_share_tls_pair "$tls_cert" "$tls_key" || return 1
        fi
    elif [[ "$tls_mode" == "require" ]]; then
        err "SHARE_TLS_MODE=require 但未配置 SHARE_TLS_CERT/SHARE_TLS_KEY"
        return 1
    fi

    # ---- env ----
    local old_env_snapshot=""
    if [[ -f "$ENV_FILE" ]]; then
        old_env_snapshot=$(mktemp) && cp -f "$ENV_FILE" "$old_env_snapshot"
    fi
    cat > "$ENV_FILE" <<EOF
# proxy-share-service 配置 (由 install.sh 维护)
# 内核侧接入时读这里的 SHARE_PORT —— 端口回避后的实际值就在这
SHARE_PORT=$port
SHARE_DATA_DIR=$DATA_DIR
SHARE_ADMIN_TOKEN_FILE=$TOKEN_FILE
SHARE_PORT_FILE=$PORT_FILE
SHARE_ADMIN_LOOPBACK_ONLY=1
SHARE_BIND=$bind_addr
SHARE_PUBLIC_BASE=$public_base

# 可选原生 TLS（默认 auto：配了 cert+key 就启用；升级/修复会保留已有值）
# 注意: 内核 share_client 当前走 http://127.0.0.1:<port>；推荐优先用 Nginx
# 在 443 终止 TLS 并反代到本服务的 HTTP 回环端口，避免破坏内核管理调用。
SHARE_TLS_MODE=$tls_mode
SHARE_TLS_CERT=$tls_cert
SHARE_TLS_KEY=$tls_key
SHARE_TRUST_PROXY=$trust_proxy
SHARE_TRUSTED_PROXIES=$old_trusted
SHARE_HSTS_MAX_AGE=$old_hsts
# 管理 API 拒绝带 Forwarded/X-Forwarded-* 头的请求 (防反代回环绕过), 默认开
SHARE_ADMIN_REJECT_FORWARDED=$old_reject_fwd

# 文件分享 (type=file) 的单条内容上限。node/config 固定 4 MiB。
# content 是 JSON 里的一整块, 读一次要整块进内存, 所以别给小内存机器开太大。
SHARE_MAX_FILE_MB=$old_max_file

# 自动清理: 用完 / 过期的记录会被删除 (已禁用的保留 —— 那是用户的记录)
SHARE_AUTO_CLEAN=$old_auto_clean
SHARE_CLEAN_INTERVAL=$old_clean_int
SHARE_CLEAN_GRACE=$old_clean_grace
EOF
    chmod 600 "$ENV_FILE"
    # 保留旧 env 里未知的 SHARE_* 自定义键 (不静默丢配置)
    if [[ -n "${old_env_snapshot:-}" && -f "$old_env_snapshot" ]]; then
        while IFS= read -r _line; do
            case "$_line" in
                SHARE_*=*)
                    _k="${_line%%=*}"
                    grep -q "^${_k}=" "$ENV_FILE" || printf '%s\n' "$_line" >> "$ENV_FILE" ;;
            esac
        done < "$old_env_snapshot"
        rm -f "$old_env_snapshot"
    fi
    if [[ "$tls_mode" == "off" || -z "$tls_cert" ]]; then
        if [[ "$bind_addr" == "::" || "$bind_addr" == "0.0.0.0" ]]; then
            warn "当前 SHARE_BIND=$bind_addr 对外监听且未启用 TLS：/share/<token> 为明文 HTTP"
            dim "  推荐用 Nginx 在 443 终止 TLS 反代到 127.0.0.1:$port，并保留旧 http 链接迁移期"
        else
            dim "未启用 TLS；监听 $bind_addr:$port（建议由受信反代终止 TLS）"
        fi
    else
        ok "TLS 已启用（https；请确认内核/客户端使用 https 或走反代）"
    fi

    # ---- systemd ----
    cat > "$UNIT" <<EOF
# 由 install.sh 生成
[Unit]
Description=Proxy Share Service (token/TTL/max_uses; provider-agnostic)
Documentation=https://github.com/mi1314cat/Share-Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=$ENV_FILE
RuntimeDirectory=$SERVICE
ExecStart=/usr/bin/python3 $INSTALL_DIR/share_service.py
Restart=on-failure
RestartSec=3
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full
ProtectHome=read-only
ReadWritePaths=-$DATA_DIR

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    systemctl enable "$SERVICE" >/dev/null 2>&1
    systemctl restart "$SERVICE" >/dev/null 2>&1
    sleep 1

    if svc_active && [[ -n "$(health_json)" ]]; then
        ok "服务已启动并通过健康检查 (端口 $port)"
        if [[ -f "$PORT_FILE" ]]; then
            dim "实际绑定端口: $(head -1 "$PORT_FILE")"
        fi
    else
        err "服务未通过健康检查 —— 看 journalctl -u $SERVICE -n 30"
        if [[ -f "$INSTALL_DIR/share_service.py.bak" ]]; then
            warn "回滚旧版代码并重启"
            mv -f "$INSTALL_DIR/share_service.py.bak" "$INSTALL_DIR/share_service.py"
            systemctl restart "$SERVICE" >/dev/null 2>&1; sleep 1
            svc_active && [[ -n "$(health_json)" ]] && ok "已回滚并恢复健康" \
                || err "回滚后仍不健康 —— 看 journalctl -u $SERVICE -n 30"
        fi
        return 1
    fi

    link_command; ensure_traverse "$(dirname "$INSTALL_DIR")"
    echo
    echo "  内核侧接入方式 (以 M 为例):"
    printf '    端口     : 读 %s 的 SHARE_PORT\n' "$ENV_FILE"
    printf '    管理密钥 : %s\n' "$TOKEN_FILE"
    printf '    创建分享 : POST http://127.0.0.1:<端口>/api/v1/shares\n'
    echo
    dim "卸载: bash install.sh uninstall      (数据默认保留)"
    dim "卸载最后一个内核**不会**删除本服务 —— 只有这里能卸载"
    return 0
}

# ---------------------------------------------------------------- 升级
# 为什么单独要一个动作: do_install 是**幂等**的 —— 已装且健康就什么都不做,
# 那是"多内核共存"的关键 (SB/X 后装时必须直接复用 M 装好的那份)。
# 但同一条规则也意味着**代码永远不会被刷新**: 改了 share_service.py 之后
# 再跑 install.sh 是空操作, 用户会以为升级了其实没有。
# 所以升级必须显式: 只换代码, 端口/数据/密钥/env 一律不动。
do_upgrade() {
    echo "════ 升级 $SERVICE ════"
    migrate_legacy || return 1
    if (( MIGRATED == 1 )); then
        warn "已迁移到统一根 $INSTALL_DIR —— 走完整安装刷新 env/unit 路径（端口/数据/密钥不变）"
        do_install; return $?
    fi
    svc_installed || { err "还没安装 —— 先跑: bash install.sh"; return 1; }

    local before="" after="" tmp
    [[ -f "$INSTALL_DIR/share_service.py" ]] \
        && before=$(grep -m1 '^VERSION' "$INSTALL_DIR/share_service.py" | cut -d'"' -f2)
    tmp=$(mktemp -d) || return 1
    if ! fetch_src "$tmp"; then
        err "取不到新代码 (本地没有, 远端也拉不到)"
        rm -rf "$tmp"; return 1
    fi
    after=$(grep -m1 '^VERSION' "$tmp/share_service.py" | cut -d'"' -f2)

    if cmp -s "$tmp/share_service.py" "$INSTALL_DIR/share_service.py" 2>/dev/null; then
        fetch_aux && ok "面板已就位 $INSTALL_DIR/panel.sh" \
            || warn "panel.sh/install.sh 刷新失败（服务本身不受影响）"
        link_command
        ok "已是最新 (版本 ${before:-?}), 服务未做任何改动"
        rm -rf "$tmp"; return 0
    fi
    # 升级前留 .bak, 健康检查失败自动回滚旧版
    [[ -f "$INSTALL_DIR/share_service.py" ]] && \
        cp -f "$INSTALL_DIR/share_service.py" "$INSTALL_DIR/share_service.py.bak"
    # 原子替换: 先落到 .new 再 mv, 避免"正跑着被写了一半"的文件被下次启动读到
    install -m 755 "$tmp/share_service.py" "$INSTALL_DIR/share_service.py.new" || {
        err "写入失败"; rm -rf "$tmp"; return 1; }
    mv -f "$INSTALL_DIR/share_service.py.new" "$INSTALL_DIR/share_service.py"
    rm -rf "$tmp"
    ok "代码已更新: ${before:-?} -> ${after:-?}"
    fetch_aux && ok "面板已就位 $INSTALL_DIR/panel.sh" \
        || warn "panel.sh/install.sh 刷新失败（服务本身不受影响）"
    dim "端口/数据/管理密钥/env 均未改动"

    systemctl restart "$SERVICE" >/dev/null 2>&1
    sleep 1
    if svc_active && [[ -n "$(health_json)" ]]; then
        ok "服务已重启并通过健康检查 (端口 $(current_port))"
    else
        err "重启后健康检查未通过 —— 回滚旧版并重启"
        if [[ -f "$INSTALL_DIR/share_service.py.bak" ]]; then
            mv -f "$INSTALL_DIR/share_service.py.bak" "$INSTALL_DIR/share_service.py"
            systemctl restart "$SERVICE" >/dev/null 2>&1
            sleep 1
            svc_active && [[ -n "$(health_json)" ]] && ok "已回滚到 ${before:-?} 并恢复健康" \
                || err "回滚后仍不健康 —— 看 journalctl -u $SERVICE -n 30"
        fi
        return 1
    fi
    return 0
}

# ---------------------------------------------------------------- 卸载
do_uninstall() {
    # --force = 我确认知道已有链接会失效 (仍然保留数据)
    # --purge = 连数据一起删 (本身就等于确认, 不需要再给 --force)
    #
    # 两个开关**解耦**: 以前只有 --purge 能过闸门, 于是"想卸载但想留数据"
    # 的人被迫连记录一起删掉 —— 那是把"确认危险"和"删数据"绑成了一件事。
    local force=0 purge=0 a
    for a in "$@"; do
        case "$a" in
            --force) force=1 ;;
            --purge) purge=1 ;;
            "") ;;
            *) err "未知参数: $a"; return 2 ;;
        esac
    done
    echo "════ 卸载 $SERVICE ════"

    local n=0
    if [[ -d "$DATA_DIR/shares" ]]; then
        n=$(find "$DATA_DIR/shares" -name '*.json' 2>/dev/null | wc -l)
    fi
    if (( n > 0 )) && (( force == 0 )) && (( purge == 0 )); then
        warn "还有 $n 条分享记录"
        dim "M/SB/X 可能仍在引用它们 —— 服务一停, 这些链接立刻全部失效。"
        dim "确认要卸载 (数据保留): bash install.sh uninstall --force"
        dim "连数据一起删        : bash install.sh uninstall --purge"
        return 1
    fi

    systemctl stop "$SERVICE" 2>/dev/null
    systemctl disable "$SERVICE" 2>/dev/null
    rm -f "$UNIT"
    systemctl daemon-reload 2>/dev/null
    # 只删指向本安装的命令/旧路径兼容软链，不动别处的
    local _link=/usr/local/bin/$SERVICE
    if [[ -L "$_link" && "$(readlink -f "$_link" 2>/dev/null)" == "$INSTALL_DIR/panel.sh" ]]; then
        rm -f "$_link"
    fi
    for _old in "$OLD_INSTALL_DIR" "$OLD_DATA_DIR"; do
        if [[ -L "$_old" ]]; then
            case "$(readlink -f "$_old" 2>/dev/null)" in
                "$INSTALL_DIR"|"$DATA_DIR") rm -f "$_old" ;;
            esac
        fi
    done
    ok "服务已移除"

    if (( purge == 1 )); then
        rm -rf "$DATA_DIR" "$ETC" "$INSTALL_DIR"
        ok "数据与配置已删除"
    else
        dim "数据保留在 $DATA_DIR (要连数据一起删: --purge)"
    fi
    return 0
}

# ---------------------------------------------------------------- 入口
need_root
ACTION="install"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --check)        ACTION="check"; shift ;;
        upgrade)        ACTION="upgrade"; shift ;;
        uninstall)      ACTION="uninstall"; shift ;;
        --force|--purge) UNINSTALL_ARGS+=("$1"); shift ;;
        --tls-existing) shift ;;
        --cert)         TLS_CERT="${2:-}"; [[ -n "${2:-}" ]] || { err "--cert 需要路径"; exit 2; }; shift 2 ;;
        --key)          TLS_KEY="${2:-}"; [[ -n "${2:-}" ]] || { err "--key 需要路径"; exit 2; }; shift 2 ;;
        --tls-mode)     TLS_MODE="${2:-}"; [[ -n "${2:-}" ]] || { err "--tls-mode 需要 auto|off|require"; exit 2; }; shift 2 ;;
        --tls-off)      TLS_MODE="off"; shift ;;
        --public-base)  PUBLIC_BASE="${2:-}"; [[ -n "${2:-}" ]] || { err "--public-base 需要 URL"; exit 2; }; shift 2 ;;
        --bind)         BIND_ADDR="${2:-}"; [[ -n "${2:-}" ]] || { err "--bind 需要地址"; exit 2; }; shift 2 ;;
        --trust-proxy)  TRUST_PROXY=1; shift ;;
        --no-trust-proxy) TRUST_PROXY=0; shift ;;
        -h|--help)
            sed -n '6,28p' "$0"; exit 0 ;;
        "")             shift ;;
        *)              err "未知参数: $1"; exit 2 ;;
    esac
done

case "$ACTION" in
    check)      do_check ;;
    upgrade)    do_upgrade ;;
    uninstall)  do_uninstall "${UNINSTALL_ARGS[@]}" ;;
    install)    do_install ;;
esac
