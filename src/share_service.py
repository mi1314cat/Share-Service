#!/usr/bin/env python3
"""
share_service.py — 公共分享服务 (proxy-share-service)

职责边界 (硬边界, 不要越界):
    只做   : Token / TTL / max_uses / used_count / expires_at
             content 存储与读取 / 创建 / 查询 / 更新 / 删除 / 过期判断
    绝不做 : 解析 content / 认识 mihomo·sing-box·xray 的任何字段
             (唯一例外: /share/<token>/tun 变体 —— 它把 sing-box JSON
              内容注入 TUN 入站后下发, 见 make_tun_variant; 原链接的
              content 仍是不可解析字节, 原样下发)

    content 对本服务是**不可解析的字节**。provider 与 type 都只是元数据,
    只用于存储与过滤, 服务内部**不允许出现**任何按 provider 分支的逻辑。
    加第四个内核时, 本文件一行都不用改。

    "谁生成内容" 永远是内核自己的事:
        M  生成 mihomo 的节点/完整配置  → 交给本服务保存
        SB 生成 sing-box 的             → 同上
        X  生成 xray 的                 → 同上

两类资源 (行为完全一致, 只是标签不同):
    type=node    单节点 / 节点集合的分享
    type=config  整个内核的完整配置分发

路由:
    公开 (不认证, 这就是分享链接本身):
        GET  /share/<token>        200 内容 / 404 不存在 / 410 失效 / 503 暂不可用
        HEAD /share/<token>        200 预检, **不消耗额度**
        GET  /share/<token>/tun    sing-box JSON 内容注入 TUN 后下发
                                   (?platform=android|desktop, 默认 desktop;
                                    次数/TTL 与原链接同一条记录; 非 sing-box
                                    JSON 明确 422 且不消耗额度)
        HEAD /share/<token>/tun    同上预检, 不消耗额度
        GET  /api/v1/health        健康 + 版本 + 各 provider 计数

   管理 (需 Bearer 认证, 且默认只接受回环来源):
        POST   /api/v1/shares                    创建
        GET    /api/v1/shares                    列表 (必须带 provider)
        GET    /api/v1/shares/<token>            单条元数据 (必须带 provider)
        PUT    /api/v1/shares/<token>            更新 content / meta
        DELETE /api/v1/shares/<token>            删除 (必须带 provider)
        POST   /api/v1/shares/<token>/rotate     原子换 token (必须带 provider)

关键不变量 (照搬自 M 项目已验证的实现, 都是踩过坑的):
    * **先扣次数, 再发 body** —— 客户端拿到 200 就一定拿到完整 body;
      任何失败路径 (禁用/过期/用尽/无内容) 都不消耗额度。
    * 校验→扣减→保存在**双层锁**内完成:
        threading.Lock (进程内) + flock (跨进程)。
      只加 flock 时同进程多线程共享 fd, flock 根本不阻塞 —— 实测 12 个并发
      请求抢 1 次额度会全部返回 200 (超发 12 倍)。

端口回避:
    启动时若 SHARE_PORT 被占, 自动向后找一个空闲端口, 并把**实际端口**写进
    PORT_FILE, 供内核侧发现。首选端口在正常重启时不会变 (只有一个候选)。
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler

VERSION = "1.5.5"
API_VERSION = 1


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    """旧 env 里手改/迁移来的非法数值不能让服务启动即崩溃循环。

    解析失败或越界时回落默认值并在 stderr 留痕（启动前校验的自愈面）；
    合法值原样使用，不改变既有部署语义。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        print(f"warning: {name}={raw!r} 不是整数，回落 {default}",
              file=sys.stderr)
        return default
    if not lo <= val <= hi:
        print(f"warning: {name}={val} 超出 [{lo},{hi}]，回落 {default}",
              file=sys.stderr)
        return default
    return val


# ---- 配置 (全部来自环境变量; 安装器写 /etc/proxy-share-service/env) ----
def _default_data_dir():
    # 统一根 /root/catmi/share/data；未迁移旧机直跑仍认旧数据目录
    new = "/root/catmi/share/data"
    old = "/var/lib/proxy-share-service"
    if os.path.isdir(new) or not os.path.isdir(old):
        return new
    return old


DATA_DIR = os.environ.get("SHARE_DATA_DIR") or _default_data_dir()
PORT = _env_int("SHARE_PORT", 9443, 1, 65535)
# 对外可达地址, 只用于拼分享 URL 给调用方看。留空则健康检查里返回相对路径。
PUBLIC_BASE_RAW = os.environ.get("SHARE_PUBLIC_BASE", "").strip()
BIND_ADDR = os.environ.get("SHARE_BIND", "::")     # 默认双栈
# 可选原生 TLS：auto = 配了证书+私钥就启用；off = 显式关闭；require = 必须有 TLS
TLS_MODE = (os.environ.get("SHARE_TLS_MODE", "auto").strip().lower() or "auto")
TLS_CERT = os.environ.get("SHARE_TLS_CERT", "").strip()
TLS_KEY = os.environ.get("SHARE_TLS_KEY", "").strip()
# 反代信任边界：只有来源在 TRUSTED_PROXIES 且显式开启时才信 X-Forwarded-Proto
TRUST_PROXY = os.environ.get("SHARE_TRUST_PROXY", "0").strip().lower() in (
    "1", "true", "yes", "on")
TRUSTED_PROXIES = {
    p.strip() for p in os.environ.get(
        "SHARE_TRUSTED_PROXIES", "127.0.0.1,::1").split(",") if p.strip()
}
HSTS_MAX_AGE = _env_int("SHARE_HSTS_MAX_AGE", 15552000, 0, 63072000)
ADMIN_TOKEN_FILE = os.environ.get("SHARE_ADMIN_TOKEN_FILE",
                                  "/etc/proxy-share-service/admin.token")
PORT_FILE = os.environ.get("SHARE_PORT_FILE", "/run/proxy-share-service/port")
# 管理 API 是否只接受回环来源。默认开 —— 管理 API 与公开访问必须分离。
ADMIN_LOOPBACK_ONLY = os.environ.get("SHARE_ADMIN_LOOPBACK_ONLY", "1") == "1"
# 反代纵深防御: 管理请求带 Forwarded/X-Forwarded-* 头即拒绝 (默认开)。
# Nginx 在本机反代时来源变回环, 回环门会被绕过; 直连回环的管理调用不带
# 这些头, 经反代的必带。关掉它等于把管理面暴露面交给反代 location 配置。
ADMIN_REJECT_FORWARDED = os.environ.get(
    "SHARE_ADMIN_REJECT_FORWARDED", "1").strip().lower() in ("1", "true", "yes", "on")
# 端口被占时向后找多少个
PORT_SCAN_RANGE = _env_int("SHARE_PORT_SCAN", 200, 0, 5000)

# ---- 自动清理 (用完 / 过期 的记录默认删除) ----
#
# 内核的分享链接大多是**一次性**的 (默认 max_uses=1)。如果不清理, 用过的、
# 过期的记录会一直躺在数据目录和内核面板的列表里 —— 实测见过 4 条全是
# "已过期/已用尽"的历史记录, 没有任何用处却占着视线。
#
# 清理判据 (与"失效"判据完全一致, 不引入第二套语义):
#   expires_at > 0 且 now > expires_at       -> 过期
#   max_uses  > 0 且 used_count >= max_uses  -> 用尽
#   enabled == false 的**不删** —— 那是用户主动禁用的, 是记录不是垃圾
#
# SHARE_CLEAN_GRACE: 失效后保留多久再删 (默认 0 = 立即)。
#   留个可调的口子是为了"想回看这条被谁用过"的场景, 默认按需求走立即删除。
AUTO_CLEAN = os.environ.get("SHARE_AUTO_CLEAN", "1") == "1"
CLEAN_INTERVAL = _env_int("SHARE_CLEAN_INTERVAL", 300, 30, 86400)
CLEAN_GRACE = _env_int("SHARE_CLEAN_GRACE", 0, 0, 2592000)
# 销毁区保留时长: 用完/过期先移入销毁区 (活跃列表不再显示, 内容立即清除,
# 只留元数据可查), 满此时长后彻底删除记录。默认 24 小时。
DESTROY_RETENTION = _env_int("SHARE_DESTROY_RETENTION", 86400, 0, 2592000)

TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
# provider / type 都只是标签, 但必须限制形状 —— 它们会进**文件路径**
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
MAX_CONTENT = 4 * 1024 * 1024          # 4 MiB: 一份完整配置远远够用
# 文件分享要宽松得多 (截图/PDF/小压缩包)。上限可调, 因为"多大算合理"取决于
# 机器内存: content 是 JSON 里的一整块, 读一次要整块进内存。
MAX_FILE_CONTENT = _env_int("SHARE_MAX_FILE_MB", 16, 1, 1024) * 1024 * 1024
# 请求体上限: base64 把字节膨胀 4/3, 再留 JSON 包装的余量。
MAX_BODY = MAX_FILE_CONTENT * 2 + 65536

# node/config 是内核的配置; file 是**通用文件分享** —— 不属于任何内核,
# 只是借这套 token/TTL/次数 的机制把文件发出去。
VALID_TYPES = ("node", "config", "file")
VALID_TLS_MODES = ("auto", "off", "require")
CREATE_FIELDS = {"provider", "type", "content", "content_encoding",
                 "content_type", "filename", "meta", "ttl", "expires_at",
                 "max_uses", "token", "enabled"}
UPDATE_FIELDS = {"provider", "content", "content_encoding", "content_type",
                 "filename", "meta", "enabled", "max_uses", "used_count",
                 "ttl", "expires_at"}
MAX_META_BYTES = 64 * 1024
_CONTENT_TYPE_RE = re.compile(
    r"^[!#$&^_.+\-0-9A-Za-z]+/[!#$&^_.+\-0-9A-Za-z]+"
    r"(?:\s*;\s*[!#$&^_.+\-0-9A-Za-z]+="
    r"(?:[!#$&^_.+\-0-9A-Za-z]+|\"[^\"\r\n]*\"))*$")


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().strip("[]").lower()
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
        # 双栈绑定 :: 时 IPv4 回环 peer 是 ::ffff:127.0.0.1，
        # is_loopback 对它返回 False，管理 API 恒 401（清装实测）。
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        return ip.is_loopback
    except ValueError:
        return False


def validate_public_base(value) -> str:
    """校验并规范化 SHARE_PUBLIC_BASE; 不合法抛 ValueError。

    必须是 https://host[:port][/prefix] (回环测试可 http), 无 userinfo/
    query/fragment/空白。链接生成只信这个静态配置, 配错就该启动时报错,
    而不是把坏链接发出去。"""
    v = str(value or "").strip()
    if not v:
        return ""
    if any(ch.isspace() or ord(ch) < 0x20 for ch in v):
        raise ValueError("SHARE_PUBLIC_BASE contains whitespace/control chars")
    u = urllib.parse.urlsplit(v)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("SHARE_PUBLIC_BASE must be https://host[/prefix]")
    if u.username or u.password or u.query or u.fragment:
        raise ValueError("SHARE_PUBLIC_BASE must not contain userinfo/query/fragment")
    try:
        _ = u.port
    except ValueError:
        raise ValueError("SHARE_PUBLIC_BASE has an invalid port")
    if u.scheme == "http" and not _is_loopback_host(u.hostname):
        raise ValueError("SHARE_PUBLIC_BASE must use https (http only for loopback)")
    path = u.path.rstrip("/")
    if ".." in path.split("/"):
        raise ValueError("SHARE_PUBLIC_BASE path must not contain '..'")
    return urllib.parse.urlunsplit((u.scheme, u.netloc, path, "", ""))


try:
    PUBLIC_BASE = validate_public_base(PUBLIC_BASE_RAW)
    PUBLIC_BASE_ERROR = ""
except ValueError as _e:
    PUBLIC_BASE = ""
    PUBLIC_BASE_ERROR = str(_e)


def clean_content_type(value, default="text/plain; charset=utf-8"):
    """content_type 进响应头, 必须过形状校验 (防 CRLF 头注入); 不合法返回 None。"""
    if value is None:
        return default
    if not isinstance(value, str):
        return None
    v = value.strip()
    if not v:
        return default
    if len(v) > 200 or not v.isascii() or not _CONTENT_TYPE_RE.match(v):
        return None
    return v


def _strict_int(value):
    """严格整数: bool/float/字符串一律拒绝 (ttl:true->1、ttl:"3600" 都不该静默接受)。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _legacy_int(value):
    """兼容旧客户端的数字形态: int / 整数值 float / 数字字符串。
    返回 (值或None, 是否旧形态)。bool 拒绝 (ttl:true->1 是 bug 不是契约)。"""
    if isinstance(value, bool):
        return None, False
    if isinstance(value, int):
        return value, False
    if isinstance(value, float) and value.is_integer():
        return int(value), True
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        return int(value.strip()), True
    return None, False


def _legacy_bool(value):
    """兼容旧形态 enabled: bool / "true"/"false"/"1"/"0" / 0/1。
    字符串 "false" 正确解析为 False (旧版 bool("false")==True 是 bug)。"""
    if isinstance(value, bool):
        return value, False
    if isinstance(value, str) and value.strip().lower() in (
            "true", "false", "1", "0", "yes", "no"):
        return value.strip().lower() in ("true", "1", "yes"), True
    if isinstance(value, int) and value in (0, 1):
        return bool(value), True
    return None, False


def _safe_int(value, default=0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def tls_enabled() -> bool:
    """原生 TLS 是否生效（模式非 off 且证书与私钥都配置）。"""
    return TLS_MODE != "off" and bool(TLS_CERT and TLS_KEY)


def _is_loopback_bind(host: str) -> bool:
    h = (host or "").strip().strip("[]").lower()
    if not h:
        return False
    return h in ("localhost", "::1") or h.startswith("127.") \
        or h.startswith("::ffff:127.")


def _cert_validity_error(cert_path: str) -> str:
    """用 openssl 读 notBefore/notAfter（只返回错误描述，不含 PEM）。"""
    try:
        p = subprocess.run(
            ["openssl", "x509", "-in", cert_path, "-noout", "-dates"],
            capture_output=True, timeout=8)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ""
    if p.returncode != 0:
        return "certificate is not parseable"
    text = (p.stdout or b"").decode("utf-8", "replace")
    vals = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip()
    now = time.time()
    try:
        nb = ssl.cert_time_to_seconds(vals.get("notBefore", ""))
        na = ssl.cert_time_to_seconds(vals.get("notAfter", ""))
    except (ValueError, KeyError):
        return "certificate validity dates are unreadable"
    if na <= now:
        return "certificate is expired"
    if nb > now + 300:
        return "certificate is not valid yet (notBefore in the future)"
    return ""


def build_tls_context(cert: str | None = None, key: str | None = None):
    """校验并构造 TLS 上下文；失败抛 ValueError（不落到明文 HTTP）。"""
    cert = (TLS_CERT if cert is None else cert).strip()
    key = (TLS_KEY if key is None else key).strip()
    if not cert or not key:
        raise ValueError("TLS requires both SHARE_TLS_CERT and SHARE_TLS_KEY")
    for path, label, marker in ((cert, "certificate", b"BEGIN CERTIFICATE"),
                                (key, "private key", b"PRIVATE KEY")):
        if not os.path.isfile(path):
            raise ValueError(f"TLS {label} not found: {path}")
        try:
            with open(path, "rb") as fh:
                if marker not in fh.read(8192):
                    raise ValueError(f"TLS {label} is not PEM: {path}")
        except OSError as e:
            raise ValueError(f"TLS {label} unreadable: {path} ({e.strerror or e})")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        ctx.load_cert_chain(cert, key)
    except (ssl.SSLError, OSError) as e:
        raise ValueError(f"TLS certificate/key invalid or mismatched: {e}")
    reason = _cert_validity_error(cert)
    if reason:
        raise ValueError(f"TLS {reason}")
    return ctx


def resolve_tls_context(mode: str | None = None, cert: str | None = None,
                        key: str | None = None):
    """Resolve TLS mode into an SSLContext (None = HTTP) or raise ValueError."""
    mode = (TLS_MODE if mode is None else mode or "").strip().lower() or "auto"
    if mode not in VALID_TLS_MODES:
        raise ValueError("invalid SHARE_TLS_MODE=%r (allowed: %s)"
                         % (mode, "/".join(VALID_TLS_MODES)))
    cert = (TLS_CERT if cert is None else cert or "").strip()
    key = (TLS_KEY if key is None else key or "").strip()
    if mode == "off":
        return None
    if bool(cert) != bool(key):
        raise ValueError("SHARE_TLS_CERT and SHARE_TLS_KEY must be configured together")
    if not cert:
        if mode == "require":
            raise ValueError("SHARE_TLS_MODE=require but SHARE_TLS_CERT/KEY is empty")
        return None
    return build_tls_context(cert, key)


def _clean_filename(name) -> str:
    """文件名要进 HTTP 头, 所以这里做净化 —— 只留基名, 去掉引号/换行/控制字符。

    不做的话: 文件名里带 \r\n 就能往响应里注入任意头, 带引号就能破坏
    Content-Disposition 的语法。文件名来自上传方, 一律不可信。
    """
    s2 = str(name or "").replace("\\", "/").split("/")[-1]
    s2 = "".join(ch for ch in s2 if ch.isprintable() and ch not in '"\r\n')
    return s2[:200]


def content_disposition(rec: dict) -> str:
    """attachment; filename=... —— ASCII 与中文都要能用。"""
    fn = _clean_filename(rec.get("filename", ""))
    if not fn:
        return ""
    ascii_fn = fn.encode("ascii", "ignore").decode("ascii").replace('"', "").strip()
    # 纯中文名会被 ascii 过滤得只剩扩展名 (甚至什么都不剩)。留一个 ".txt"
    # 这种名字的话, 老客户端存下来的文件连名字都没有 —— 补成 download<ext>。
    if not ascii_fn or ascii_fn.startswith("."):
        ext = ""
        if "." in fn:
            ext = "." + fn.rsplit(".", 1)[-1].encode("ascii", "ignore").decode("ascii")
        ascii_fn = "download" + ext
    quoted = urllib.parse.quote(fn)
    return 'attachment; filename="%s"; filename*=UTF-8\'\'%s' % (ascii_fn, quoted)


def content_raw(rec: dict) -> bytes:
    """把记录里的 content 还原成**原始字节**。

    为什么要编码字段: content 存在 JSON 里, 只能是字符串。配置本来就是文本,
    直接存; 而文件可能是二进制 (png/pdf/zip), 塞进 JSON 会被破坏 ——
    所以二进制走 base64, 由 content_encoding 标明。解码失败一律当空内容,
    **不能抛** —— 一条坏记录不该让整个服务 500。
    """
    c = rec.get("content", "")
    if not isinstance(c, str):
        return b""
    if rec.get("content_encoding") == "base64":
        try:
            return base64.b64decode(c, validate=True)
        except Exception:
            return b""
    return c.encode("utf-8")


def content_size(rec: dict) -> int:
    return len(content_raw(rec))


def content_hash(rec: dict) -> str:
    return hashlib.sha256(content_raw(rec)).hexdigest()


def log(msg: str) -> None:
    # ★ 日志里绝不出现完整 token: 32hex token 只保留前 6 位 + ".."。
    #   `/share/<token>` 请求行、created/deleted 日志、异常文本都可能带 token;
    #   64hex 的 admin token 同样脱敏到前 6 位。
    #   在唯一出口统一脱敏, 避免以后新增日志时漏掉。
    sys.stderr.write("[share-service] %s\n" % _redact_secrets(msg))
    sys.stderr.flush()


_SECRET_TOKEN_RE = re.compile(
    r"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{32})(?![0-9a-fA-F])")


def _redact_secrets(text) -> str:
    return _SECRET_TOKEN_RE.sub(lambda m: m.group(0)[:6] + "..", str(text))


def _norm_ip(peer: str) -> str:
    p = (peer or "").strip().strip("[]").lower()
    if p.startswith("::ffff:"):
        p = p[len("::ffff:"):]
    return p


def _peer_trusted(peer: str) -> bool:
    """TRUSTED_PROXIES 精确 IP 或 CIDR; ::ffff:127.0.0.1 与 127.0.0.1 等价。"""
    p = _norm_ip(peer)
    if not p:
        return False
    for entry in TRUSTED_PROXIES:
        e = _norm_ip(entry)
        if e == p:
            return True
        if "/" in e:
            try:
                if ipaddress.ip_address(p) in ipaddress.ip_network(e, strict=False):
                    return True
            except ValueError:
                continue
    return False


def _handler_is_https(handler) -> bool:
    """浏览器可见的 scheme；只信真实 TLS 连接或显式受信反代头。"""
    try:
        if isinstance(getattr(handler, "connection", None), ssl.SSLSocket):
            return True
    except Exception:  # noqa: BLE001
        pass
    if not TRUST_PROXY:
        return False
    peer = ""
    try:
        peer = handler.client_address[0] if handler.client_address else ""
    except Exception:  # noqa: BLE001
        return False
    if not _peer_trusted(peer):
        return False
    proto = (handler.headers.get("X-Forwarded-Proto") or "").split(",")[0]
    return proto.strip().lower() == "https"


def load_admin_token() -> str:
    try:
        with open(ADMIN_TOKEN_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


# =============================================================
# 存储 —— 一条记录一个 JSON 文件, 按 provider 分目录
#
# 为什么不用 SQLite: 个人自用规模 (几十条), 文件更简单、可人工检查、
# 无依赖、坏一条不影响其它。分目录则天然完成 provider 隔离。
# =============================================================
SHARES = os.path.join(DATA_DIR, "shares")
LOCK = os.path.join(DATA_DIR, ".share.lock")
_THREAD_LOCK = threading.Lock()


def _chmod_best_effort(path: str, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


@contextlib.contextmanager
def share_lock():
    os.makedirs(DATA_DIR, exist_ok=True)
    with _THREAD_LOCK:
        fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        _chmod_best_effort(LOCK, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def provider_dir(provider: str) -> str:
    return os.path.join(SHARES, provider)


def record_path(provider: str, token: str) -> str:
    return os.path.join(provider_dir(provider), token + ".json")


def normalize_record(rec, provider: str, token: str):
    """把磁盘记录归一化; 结构性损坏返回 None (隔离单条, 不拖垮 health/list)。

    合法 JSON 但字段类型错 (列表/字符串/null) 以前会让 effective_state/
    public_view 抛错, 一条坏记录拖垮全服务。这里统一强制类型+默认值。"""
    if not isinstance(rec, dict):
        return None
    out = dict(rec)
    out["token"] = token
    out["provider"] = provider
    out["type"] = rec.get("type") if rec.get("type") in VALID_TYPES else "node"
    out["content"] = rec.get("content") if isinstance(rec.get("content"), str) else ""
    out["content_encoding"] = (rec.get("content_encoding")
                               if rec.get("content_encoding") in ("utf-8", "base64")
                               else "utf-8")
    out["content_type"] = clean_content_type(
        rec.get("content_type"), "text/yaml; charset=utf-8") \
        or "text/yaml; charset=utf-8"
    out["filename"] = _clean_filename(rec.get("filename", ""))
    out["meta"] = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
    for k in ("created_at", "expires_at", "max_uses", "used_count", "last_used_at",
              "destroyed_at"):
        out[k] = max(0, _safe_int(rec.get(k, 0)))
    en = rec.get("enabled", True)
    if isinstance(en, bool):
        out["enabled"] = en
    elif isinstance(en, str) and en.strip().lower() in ("true", "false"):
        out["enabled"] = en.strip().lower() == "true"
    elif en in (0, 1):
        out["enabled"] = bool(en)
    else:
        out["enabled"] = True
    out["destroy_reason"] = rec.get("destroy_reason") if rec.get(
        "destroy_reason") in ("expired", "used_up") else ""
    return out


def load_record(provider: str, token: str):
    if not LABEL_RE.match(provider or "") or not TOKEN_RE.match(token or ""):
        return None
    try:
        with open(record_path(provider, token), encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    norm = normalize_record(rec, provider, token)
    if norm is None:
        log("warning: skipping malformed record provider=%s token=%s"
            % (provider, token))
    return norm


def save_record(rec: dict) -> None:
    d = provider_dir(rec["provider"])
    os.makedirs(SHARES, exist_ok=True, mode=0o700)
    os.makedirs(d, exist_ok=True, mode=0o700)
    # 数据目录是 root 私有: 记录文件 0600, 目录 0700 —— 本地用户不能枚举
    # token 文件名 (它们就是 /share/<token> 的公开凭据)。
    _chmod_best_effort(SHARES, 0o700)
    _chmod_best_effort(d, 0o700)
    path = record_path(rec["provider"], rec["token"])
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rec, fh, indent=1, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    try:
        dfd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def delete_record(provider: str, token: str) -> bool:
    try:
        os.unlink(record_path(provider, token))
        return True
    except FileNotFoundError:
        return False


def iter_providers():
    try:
        for name in sorted(os.listdir(SHARES)):
            if LABEL_RE.match(name) and os.path.isdir(provider_dir(name)):
                yield name
    except FileNotFoundError:
        return


def harden_data_dirs() -> None:
    """收紧数据目录权限 (幂等; 启动/升级时调用)。

    旧安装的 DATA_DIR/SHARES/provider 目录是默认 umask 下的 0755, 任何本地
    用户都能列出 `<token>.json` 文件名。记录文件本身一直是 0600, 但文件名
    就是分享凭据, 目录必须一起收紧到 0700。
    """
    os.makedirs(DATA_DIR, exist_ok=True, mode=0o700)
    os.makedirs(SHARES, exist_ok=True, mode=0o700)
    _chmod_best_effort(DATA_DIR, 0o700)
    _chmod_best_effort(SHARES, 0o700)
    for provider in iter_providers():
        _chmod_best_effort(provider_dir(provider), 0o700)
    if os.path.exists(LOCK):
        _chmod_best_effort(LOCK, 0o600)


def list_records(provider: str, rtype: str = "") -> list:
    out = []
    d = provider_dir(provider)
    try:
        names = sorted(os.listdir(d))
    except FileNotFoundError:
        return out
    for n in names:
        if not n.endswith(".json"):
            continue
        rec = load_record(provider, n[:-len(".json")])
        if rec is None:
            continue
        if rtype and rec.get("type") != rtype:
            continue
        out.append(rec)
    return out


def effective_state(rec: dict, now: int) -> str:
    """有效 / 已禁用 / 已过期 / 已用尽 / 已销毁。只读判断, 不改记录。"""
    if _safe_int(rec.get("destroyed_at", 0)):
        return "destroyed"
    if not rec.get("enabled", True):
        return "disabled"
    exp = _safe_int(rec.get("expires_at", 0))
    if exp and now >= exp:
        return "expired"
    mu = _safe_int(rec.get("max_uses", 0))
    if mu and _safe_int(rec.get("used_count", 0)) >= mu:
        return "used_up"
    return "active"


def public_view(rec: dict, now: int) -> dict:
    """给调用方的元数据视图 —— 不含 content (列表接口不该拖几 MB 内容)。"""
    exp = _safe_int(rec.get("expires_at", 0))
    _mu = _safe_int(rec.get("max_uses", 0))
    _used = _safe_int(rec.get("used_count", 0))
    return {
        "token": rec.get("token"),
        "provider": rec.get("provider"),
        "type": rec.get("type"),
        "meta": rec.get("meta", {}),
        "created_at": rec.get("created_at", 0),
        "expires_at": exp,
        "max_uses": _mu,
        "used_count": _used,
        "remaining_uses": (max(0, _mu - _used) if _mu else None),
        "last_used_at": rec.get("last_used_at", 0),
        "destroyed_at": _safe_int(rec.get("destroyed_at", 0)) or None,
        "destroy_reason": rec.get("destroy_reason") or None,
        "purge_at": ((_safe_int(rec.get("destroyed_at", 0)) + DESTROY_RETENTION)
                     if _safe_int(rec.get("destroyed_at", 0)) else None),
        "enabled": rec.get("enabled", True),
        "state": effective_state(rec, now),
        "content_type": rec.get("content_type", "text/plain; charset=utf-8"),
        "content_encoding": rec.get("content_encoding", "utf-8"),
        "filename": rec.get("filename", ""),
        # content_bytes 报的是**解码后的真实字节数**, 不是 JSON 里那串 base64
        # 的长度 —— 否则二进制文件的大小会凭空多出 33%, 调用方对不上。
        "content_bytes": content_size(rec),
        # 内容哈希: 调用方用它判断"要不要 PUT", 避免无谓写盘。
        # 只暴露哈希, 不暴露内容 —— 列表接口不该拖几 MB。
        "content_sha256": content_hash(rec),
        "url_path": "/share/" + str(rec.get("token", "")),
        "url": (PUBLIC_BASE + "/share/" + str(rec.get("token", ""))) if PUBLIC_BASE else "",
        # /tun 变体与原链接共用同一条记录 (同一 token/TTL/次数);
        # 只有 sing-box JSON 内容能用, 其余内容访问它会得到明确 422。
        "tun_url_path": "/share/" + str(rec.get("token", "")) + "/tun",
        "tun_url": (PUBLIC_BASE + "/share/" + str(rec.get("token", "")) + "/tun") if PUBLIC_BASE else "",
    }


def _destroy_record(rec: dict, now: int, reason: str) -> None:
    """移入销毁区: 内容立即清除, 只留元数据 + 销毁时间/原因。"""
    rec["destroyed_at"] = now
    rec["destroy_reason"] = reason
    rec["content"] = ""
    save_record(rec)


def cleanup_once(now: int | None = None, dry: bool = False) -> int:
    """生命周期清理, 返回处理条数 (移入销毁区 + 彻底删除)。

    - 已过期 / 已用尽 (且未禁用): 移入销毁区 (destroyed_at=now, 内容清除),
      活跃列表从此不再显示, 销毁区可查 (state=destroyed)。
    - 销毁满 DESTROY_RETENTION (默认 24h): 彻底删除记录。
    - enabled == false 不动 (用户主动禁用是记录不是垃圾)。
    CLEAN_GRACE 是失效后移入销毁区前的宽限, 默认 0 立即。
    扫描+判定+写入全在 share_lock 内, 与扣次数互斥。
    """
    now = now or int(time.time())
    with share_lock():
        to_destroy, to_purge = [], []
        for provider in iter_providers():
            for rec in list_records(provider):
                destroyed_at = _safe_int(rec.get("destroyed_at", 0))
                if destroyed_at:
                    if now >= destroyed_at + DESTROY_RETENTION:
                        to_purge.append((provider, rec["token"]))
                    continue
                if not rec.get("enabled", True):
                    continue
                exp = _safe_int(rec.get("expires_at", 0))
                mu = _safe_int(rec.get("max_uses", 0))
                used = _safe_int(rec.get("used_count", 0))
                if exp and now >= exp + CLEAN_GRACE:
                    to_destroy.append((provider, rec, "expired"))
                elif mu and used >= mu:
                    base = _safe_int(rec.get("last_used_at", 0)) or _safe_int(rec.get("created_at", 0))
                    if now >= base + CLEAN_GRACE:
                        to_destroy.append((provider, rec, "used_up"))
        if dry:
            for provider, rec, why in to_destroy:
                log("cleanup(dry-run): 会移入销毁区 %s provider=%s token=%s.."
                    % (why, provider, rec["token"][:6]))
            for provider, token in to_purge:
                log("cleanup(dry-run): 会彻底删除 provider=%s token=%s.."
                    % (provider, token[:6]))
            return len(to_destroy) + len(to_purge)
        n = 0
        for provider, rec, why in to_destroy:
            _destroy_record(rec, now, why)
            n += 1
            log("cleanup: 移入销毁区 %s provider=%s token=%s.. (24h 后彻底删除)"
                % (why, provider, rec["token"][:6]))
        for provider, token in to_purge:
            if delete_record(provider, token):
                n += 1
                log("cleanup: 销毁期满彻底删除 provider=%s token=%s.."
                    % (provider, token[:6]))
        return n


def start_cleaner() -> None:
    """后台定时清理。AUTO_CLEAN=0 时完全不启动。"""
    if not AUTO_CLEAN:
        log("自动清理已关闭 (SHARE_AUTO_CLEAN=0)")
        return

    def loop():
        while True:
            time.sleep(max(30, CLEAN_INTERVAL))
            try:
                cleanup_once()
            except Exception as e:  # noqa: BLE001
                log("cleanup 异常: %s" % e)

    # 启动时先清一次: 上次停机期间失效的记录不该等到下个周期
    try:
        n = cleanup_once()
        if n:
            log("启动清理: 处理 %d 条记录 (移入销毁区/彻底删除)" % n)
    except Exception as e:  # noqa: BLE001
        log("启动清理异常: %s" % e)

    t = threading.Thread(target=loop, name="cleaner", daemon=True)
    t.start()
    log("自动清理已启用: 每 %ds 一次, 宽限期 %ds (用完/过期移入销毁区, %ds 后彻底删除)"
        % (CLEAN_INTERVAL, CLEAN_GRACE, DESTROY_RETENTION))



# =============================================================
# /share/<token>/tun —— sing-box JSON 内容的 TUN 变体
#
# 为什么在分享服务做而不是让每个内核各发一条: 手机 (SagerNet) 没有
# tun 入站就不会启动 VpnService (节点测速正常但流量不进代理), 而分享
# 内容 (SB 单节点 {outbounds:[...]} / 全量 {outbounds,route.final})
# 恰恰不带入站、DNS、路由规则。用户在原分享链接后加 /tun 就该拿到
# 能直接导入手机的完整配置, 不该再去面板里另建一条链接。
#
# 语义与 SB 客户端局域网分发 (sub_server.py /sub/<token>/tun) 对齐:
#   * tun 入站不写 stack (省略=system; mixed 需要 gVisor, 多数手机
#     内核没编; stack 字段本身新版已废弃)
#   * android 写 override_android_vpn=true (与 SB 分发对齐, 更新前
#     手机实测可用配置); desktop 摘除 (非 Android 内核会 FATAL)。
#     auto_detect_interface 保持 true
#   * hijack-dns 排到 ip_is_private 之前 (TUN 的 DNS 地址在私有段,
#     顺序反了 DNS 查询被当内网直连, 图标出来但完全打不开网页)
#   * DNS 上游 detour 走代理隧道 (防泄露 + 解析结果与出口匹配),
#     但 default_domain_resolver 那个上游保持直连 (引导解析不能
#     依赖还没建起来的隧道)
# 与 sub_server 的区别: 分享内容可能**完全没有** dns/route.rules/
# direct/PROXY (单节点与全量聚合都是), 这里必须把缺的补齐, 而不是
# 假设面板已经生成好。补齐只发生在 /tun 响应里, 存储的 content 不变。
# =============================================================
class TunVariantError(ValueError):
    """content 不是可注入 TUN 的 sing-box JSON。code 供客户端区分。"""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


_TUN_PLATFORMS = ("android", "desktop")
_DNS_NET_TYPES = ("https", "quic", "tls", "h3", "http", "tcp", "udp")


def _tun_is_foreign_resolver(srv):
    host = str(srv.get("server", "")).lower()
    if host in ("1.1.1.1", "1.0.0.1", "8.8.8.8", "8.8.4.4",
                "9.9.9.9", "149.112.112.112", "208.67.222.222"):
        return True
    name = str((srv.get("tls") or {}).get("server_name", "")).lower() \
        if isinstance(srv.get("tls"), dict) else ""
    return name.endswith(("cloudflare-dns.com", "dns.google",
                          "dns.quad9.net", "dns.nextdns.io"))


def _tun_sanitize_outbounds(cfg):
    """旧格式出站清理 (与 SB sub_server 同语义): SSR 删除并摘引用,
    旧 WireGuard outbound 转 endpoint。原样发给新版内核整份 check 失败。"""
    obs = cfg.get("outbounds") or []
    eps = cfg.get("endpoints") or []
    if not isinstance(eps, list):
        raise TunVariantError("TUN_CONTENT_UNSUPPORTED",
                              "endpoints is not a list")
    removed, keep = set(), []
    for o in obs:
        t = str(o.get("type") or "").lower()
        if t in ("ssr", "shadowsocksr"):
            if o.get("tag"):
                removed.add(o["tag"])
            continue
        if t == "wireguard":
            peer = {"address": o.get("server"), "port": o.get("server_port"),
                    "public_key": o.get("peer_public_key") or o.get("public_key"),
                    "allowed_ips": o.get("allowed_ips") or ["0.0.0.0/0", "::/0"]}
            addr = o.get("local_address") or o.get("address") or []
            if not (o.get("tag") and peer["address"] and peer["port"]
                    and peer["public_key"] and o.get("private_key") and addr):
                if o.get("tag"):
                    removed.add(o["tag"])
                continue
            ep = {"type": "wireguard", "tag": o["tag"], "address": addr,
                  "private_key": o["private_key"], "peers": [peer]}
            if o.get("mtu"):
                ep["mtu"] = o["mtu"]
            eps.append(ep)
            continue
        keep.append(o)
    if removed:
        pruned = []
        for o in keep:
            if o.get("type") in ("selector", "urltest") \
                    and isinstance(o.get("outbounds"), list):
                members = [m for m in o["outbounds"] if m not in removed]
                if not members:
                    continue
                o = dict(o, outbounds=members)
                if o.get("default") in removed or o.get("default") not in members:
                    if "default" in o:
                        o["default"] = members[0]
            pruned.append(o)
        keep = pruned
    cfg["outbounds"] = keep
    if eps:
        cfg["endpoints"] = eps
    else:
        cfg.pop("endpoints", None)


def make_tun_variant(raw: bytes, platform: str = "desktop") -> bytes:
    """sing-box JSON bytes -> 带 TUN 的完整配置 bytes。

    非 JSON / 不是 sing-box 形态 (如 mihomo YAML、xray JSON、文件分享)
    抛 TunVariantError —— 调用方必须明确报错且**不消耗次数**, 绝不能
    把原内容冒充 TUN 配置发出去 (手机导入后静默不走代理最难排查)。
    """
    if platform not in _TUN_PLATFORMS:
        raise TunVariantError(
            "INVALID_PLATFORM",
            "platform must be android or desktop, got %r" % (platform,))
    try:
        cfg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise TunVariantError(
            "TUN_CONTENT_UNSUPPORTED",
            "content is not sing-box JSON; /tun only works for "
            "sing-box JSON shares (use the plain link for YAML/file shares)")
    if not isinstance(cfg, dict):
        raise TunVariantError("TUN_CONTENT_UNSUPPORTED",
                              "content JSON is not a sing-box config object")
    obs = cfg.get("outbounds")
    eps = cfg.get("endpoints") or []
    # xray JSON 的出站用 protocol 不用 type; mihomo 是 YAML 根本进不来。
    # 认不出 sing-box 形态就明确拒绝, 不猜、不硬改别人的配置。
    if not isinstance(obs, list) or not obs \
            or not all(isinstance(o, dict) for o in obs) \
            or not any(o.get("type") for o in obs) \
            or any(o.get("protocol") and not o.get("type") for o in obs):
        raise TunVariantError(
            "TUN_CONTENT_UNSUPPORTED",
            "content JSON has no sing-box outbounds; /tun only works "
            "for sing-box JSON shares")
    if not isinstance(eps, list) or not all(isinstance(e, dict) for e in eps):
        raise TunVariantError("TUN_CONTENT_UNSUPPORTED",
                              "endpoints is not a list of objects")

    _tun_sanitize_outbounds(cfg)
    obs = cfg["outbounds"]
    eps = cfg.get("endpoints") or []
    tags = [o["tag"] for o in obs + eps if o.get("tag")]
    special = ("direct", "block", "dns")
    nodes = [o for o in obs + eps
             if o.get("tag") and o.get("type") not in special]
    if not nodes:
        raise TunVariantError("TUN_CONTENT_UNSUPPORTED",
                              "no usable proxy outbound in content")
    route = cfg.get("route")
    if route is None:
        route = cfg["route"] = {}
    if not isinstance(route, dict):
        raise TunVariantError("TUN_CONTENT_UNSUPPORTED",
                              "route is not a JSON object")
    # 代理目标: route.final (有效且非 direct) > PROXY > selector/urltest
    # > 第一个节点。单节点分享没有 final/PROXY, 靠最后一档。
    final = route.get("final")
    if final in tags and final not in special:
        target = final
    elif "PROXY" in tags:
        target = "PROXY"
    else:
        grp = [o["tag"] for o in obs
               if o.get("type") in ("selector", "urltest") and o.get("tag")]
        target = grp[0] if grp else nodes[0]["tag"]
    route["final"] = target

    # 路由规则引用的 direct 必须显式存在 (1.14.6+ 不再隐式兜底)
    if "direct" not in tags:
        obs.insert(0, {"type": "direct", "tag": "direct"})

    # 入站整份替换为 TUN: 原内容里的 mixed 等入站是生成方机器的监听
    # 安排, 发到手机上轻则端口冲突、重则把代理暴露到局域网。
    cfg["inbounds"] = [{
        "type": "tun", "tag": "tun-in",
        "address": ["172.19.0.1/30", "fdfe:dcba:9876::1/126"],
        "mtu": 9000, "auto_route": True, "strict_route": True,
    }]
    # clash_api 的 external_ui 是生成方本机绝对路径, 手机上不存在
    exp = cfg.get("experimental")
    if isinstance(exp, dict) and isinstance(exp.get("clash_api"), dict):
        exp["clash_api"].pop("external_ui", None)

    rules = route.get("rules")
    if rules is None:
        rules = route["rules"] = []
    if not isinstance(rules, list) \
            or not all(isinstance(r, dict) for r in rules):
        raise TunVariantError("TUN_CONTENT_UNSUPPORTED",
                              "route.rules is not a list of objects")
    # 缺的补齐: sniff (TUN 流量只有 IP) / hijack-dns (接管 53) /
    # ip_is_private 直连 (局域网不进隧道)
    if not any(r.get("action") == "hijack-dns" for r in rules):
        rules.insert(0, {"port": 53, "action": "hijack-dns"})
        rules.insert(0, {"protocol": "dns", "action": "hijack-dns"})
    if not any(r.get("ip_is_private") for r in rules):
        rules.append({"ip_is_private": True, "outbound": "direct"})
    # 重排: sniff 最前, 其次 hijack-dns, 然后才是其余 (含 ip_is_private)
    sniff = [r for r in rules if r.get("action") == "sniff"] or [{"action": "sniff"}]
    hijack = [r for r in rules if r.get("action") == "hijack-dns"]
    rest = [r for r in rules
            if r.get("action") not in ("sniff", "hijack-dns")]
    route["rules"] = sniff[:1] + hijack + rest

    route["auto_detect_interface"] = True
    # android 必须 override_android_vpn=true: 与 SB 局域网分发对齐,
    # 这是更新前手机直连实测可用的配置, 删除后只剩 CDN 节点能连。
    # desktop 摘除, 非 Android 内核写了会 FATAL。
    if platform == "android":
        route["override_android_vpn"] = True
    else:
        route.pop("override_android_vpn", None)

    # ---- DNS ----
    dns = cfg.get("dns")
    if dns is not None and not isinstance(dns, dict):
        raise TunVariantError("TUN_CONTENT_UNSUPPORTED",
                              "dns is not a JSON object")
    if not isinstance(dns, dict) or not dns.get("servers"):
        # 分享内容没有 DNS (SB 单节点/全量就是这样): 补一份能用的。
        # dns-remote 走隧道 (防泄露、结果与出口匹配); dns-direct 直连
        # 只做引导解析 (解析节点域名), 两者都是 IP 字面量不依赖系统 DNS。
        cfg["dns"] = {"servers": [
            {"type": "https", "tag": "dns-remote", "server": "1.1.1.1",
             "server_port": 443, "path": "/dns-query",
             "tls": {"enabled": True, "server_name": "cloudflare-dns.com"},
             "detour": target},
            {"type": "https", "tag": "dns-direct", "server": "223.5.5.5",
             "server_port": 443, "path": "/dns-query",
             "tls": {"enabled": True, "server_name": "dns.alidns.com"}},
        ], "final": "dns-remote"}
        route["default_domain_resolver"] = {"server": "dns-direct"}
    else:
        servers = dns["servers"]
        if not isinstance(servers, list) \
                or not all(isinstance(x, dict) for x in servers):
            raise TunVariantError("TUN_CONTENT_UNSUPPORTED",
                                  "dns.servers is not a list of objects")
        # 引导解析器: 已有就尊重 (保持直连), 没有就挑一个国内/本地上游
        # 保持直连并登记; 都没有才补 dns-direct。
        ddr = route.get("default_domain_resolver")
        resolver = ddr.get("server") if isinstance(ddr, dict) else ddr
        srv_tags = [x.get("tag") for x in servers]
        if resolver not in srv_tags:
            resolver = None
            for x in servers:
                if x.get("type") in ("local", "hosts") and x.get("tag"):
                    resolver = x["tag"]; break
            if resolver is None:
                for x in servers:
                    if x.get("type") in _DNS_NET_TYPES and x.get("tag") \
                            and not _tun_is_foreign_resolver(x):
                        resolver = x["tag"]; break
            if resolver is None:
                if "dns-direct" not in srv_tags:
                    servers.append({
                        "type": "https", "tag": "dns-direct",
                        "server": "223.5.5.5", "server_port": 443,
                        "path": "/dns-query",
                        "tls": {"enabled": True,
                                "server_name": "dns.alidns.com"}})
                resolver = "dns-direct"
            route["default_domain_resolver"] = {"server": resolver}
        elif isinstance(ddr, str):
            # 字符串形态新版内核可能报 deprecated, 统一成对象形态
            route["default_domain_resolver"] = {"server": resolver}
        for x in servers:
            if x.get("type") in _DNS_NET_TYPES:
                if x.get("tag") == resolver:
                    x.pop("detour", None)   # 引导解析必须直连
                else:
                    x["detour"] = target    # 其余 DNS 走隧道防泄露
        # final 优先境外上游 (结果与代理出口匹配), 但不能是引导解析器
        ordered = [x for x in servers if _tun_is_foreign_resolver(x)] + \
                  [x for x in servers if not _tun_is_foreign_resolver(x)]
        for x in ordered:
            if x.get("tag") and x["tag"] != resolver \
                    and x.get("type") in _DNS_NET_TYPES:
                dns["final"] = x["tag"]
                break
    return json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8")


# =============================================================
# HTTP
# =============================================================
class Handler(BaseHTTPRequestHandler):
    server_version = "proxy-share-service/" + VERSION
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30

    # ---------- 基础工具 ----------
    def log_message(self, fmt, *a):
        # ★ 必须截断: fmt%a 里是**客户端可控的任意数据** (请求行)。
        #   连接一旦错位, 打出来的就是整个请求体 —— 实测一个 20 MiB 的上传
        #   往 journal 里灌了 27 MB, 而且内容是调用方数据 (可能是密钥)。
        #   日志要能看, 但不能被调用方灌满。
        try:
            msg = fmt % a
        except Exception:
            msg = str(fmt)
        log("%s - %s" % (self.address_string(), " ".join(str(msg).split())[:200]))

    def _send(self, code: int, body: bytes = b"",
              ctype: str = "text/plain; charset=utf-8", extra: dict | None = None):
        ctype = clean_content_type(ctype) or "text/plain; charset=utf-8"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "sandbox")
        if HSTS_MAX_AGE > 0 and _handler_is_https(self):
            self.send_header("Strict-Transport-Security",
                             "max-age=%d" % HSTS_MAX_AGE)
        for k, v in (extra or {}).items():
            if any(c in str(k) + str(v) for c in "\r\n"):
                continue
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _err(self, http: int, code: str, message: str, **extra):
        """统一错误体: 旧 error 字符串保留兼容, 新增机器可读 code。"""
        body = {"error": message, "code": code}
        body.update(extra)
        return self._json(http, body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _peer_is_loopback(self) -> bool:
        ip = self.client_address[0] if self.client_address else ""
        return _is_loopback_host(ip)

    def _is_https(self) -> bool:
        return _handler_is_https(self)

    def _has_forwarded_headers(self) -> bool:
        try:
            keys = [k.lower() for k in self.headers.keys()]
        except Exception:  # noqa: BLE001
            return False
        return any(k == "forwarded" or k.startswith("x-forwarded-")
                   for k in keys)

    def _admin_check(self):
        """返回 (ok, http, code, message)。三道门: 非反代转发 + 回环 + Bearer。"""
        if ADMIN_REJECT_FORWARDED and self._has_forwarded_headers():
            return (False, 403, "ADMIN_FORWARDED_REJECTED",
                    "admin API must not be reached via a reverse proxy")
        if ADMIN_LOOPBACK_ONLY and not self._peer_is_loopback():
            return (False, 401, "UNAUTHORIZED", "unauthorized")
        want = load_admin_token()
        if not want:
            return (False, 401, "UNAUTHORIZED", "unauthorized")
        got = self.headers.get("Authorization", "")
        if not got.startswith("Bearer "):
            return (False, 401, "UNAUTHORIZED", "unauthorized")
        if not hmac.compare_digest(got[7:].strip(), want):
            return (False, 401, "UNAUTHORIZED", "unauthorized")
        return (True, 200, "", "")

    def _admin_ok(self) -> bool:
        return self._admin_check()[0]

    def _require_admin(self) -> bool:
        ok, http, code, msg = self._admin_check()
        if not ok:
            self._err(http, code, msg)
        return ok

    def _read_json(self):
        """返回 (data, err); err 为 None 表示成功。

        ★ 超限时**必须**把连接标记为关闭。

        踩过的坑: 请求体超过上限时直接回 400 而**没有读走 body**, 连接又是
        keep-alive, 服务端接着把残留在 socket 里的 body 当成**下一个请求行**
        去解析 —— 结果是 "Bad request version", 而且默认的 log_message 会把
        那整段请求行原样写进日志。实测一个 20 MiB 的上传往 journal 里灌了
        27 MB, 而且那内容是调用方数据 (可能是密钥)。
        凡是"没读完 body 就应答"的分支, 都要关连接。
        """
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.close_connection = True
            return None, "bad"
        if n <= 0:
            return None, "bad"
        if n > MAX_BODY:
            self.close_connection = True
            return None, "too_large"
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            # 读失败时 body 可能只消费了一半, 同样是错位隐患
            self.close_connection = True
            return None, "bad"
        return data, None

    def _qs(self):
        if "?" not in self.path:
            return {}
        from urllib.parse import parse_qs
        return {k: v[0] for k, v in parse_qs(self.path.split("?", 1)[1]).items()}

    # ---------- 公开: 健康 ----------
    def _health(self):
        provs = {}
        for p in iter_providers():
            recs = list_records(p)
            now = int(time.time())
            provs[p] = {
                "total": len(recs),
                "active": sum(1 for r in recs if effective_state(r, now) == "active"),
                "destroyed": sum(1 for r in recs if effective_state(r, now) == "destroyed"),
                "node": sum(1 for r in recs if r.get("type") == "node"),
                "config": sum(1 for r in recs if r.get("type") == "config"),
                "file": sum(1 for r in recs if r.get("type") == "file"),
            }
        self._json(200, {
            "status": "ok",
            "service": "proxy-share-service",
            "version": VERSION,
            "api_version": API_VERSION,
            "port": PORT,
            "scheme": "https" if tls_enabled() else "http",
            "tls": tls_enabled(),
            "tls_mode": TLS_MODE,
            "public_base": PUBLIC_BASE,
            "types": list(VALID_TYPES),
            "max_content_bytes": MAX_CONTENT,
            "max_file_bytes": MAX_FILE_CONTENT,
            "admin_configured": bool(load_admin_token()),
            "admin_reject_forwarded": ADMIN_REJECT_FORWARDED,
            "providers": provs,
        })

    # ---------- 公开: 分享访问 ----------
    def _serve_share(self, token: str, tun_platform=None):
        if not TOKEN_RE.match(token):
            return self._send(404, b"not found\n")
        # 锁内只做判定+扣减+取 body, 出锁再发送: 慢读客户端不能持锁
        # 阻塞全部 share/管理/清理。扣减仍在发送前 (断开照扣, 防超发)。
        with share_lock():
            rec = None
            for prov in iter_providers():
                rec = load_record(prov, token)
                if rec is not None:
                    break
            if rec is None:
                result = (404, b"not found\n", "text/plain; charset=utf-8", {})
            else:
                state = effective_state(rec, int(time.time()))
                if state in ("destroyed", "expired", "used_up"):
                    # 已销毁/失效链接对外一律 404, 不泄露曾经存在
                    result = (404, b"not found\n", "text/plain; charset=utf-8", {})
                elif state == "disabled":
                    result = (410, b"disabled\n", "text/plain; charset=utf-8", {})
                else:
                    body = content_raw(rec)
                    if not body:
                        result = (503, b"content unavailable\n",
                                  "text/plain; charset=utf-8", {})
                    else:
                        result = None
                        ctype = rec.get("content_type", "text/yaml; charset=utf-8")
                        extra = {}
                        cd = content_disposition(rec)
                        if cd:
                            extra["Content-Disposition"] = cd
                        if tun_platform is not None:
                            # 先变换成功才扣次数: 非 sing-box JSON / 平台
                            # 非法时明确报错且不消耗额度 (与 404/410 同
                            # 语义)。HEAD 同样走变换, Content-Length 是
                            # 变换后的真实大小, 但不扣次数。
                            try:
                                body = make_tun_variant(body, tun_platform)
                            except TunVariantError as e:
                                http = 400 if e.code == "INVALID_PLATFORM" else 422
                                err = json.dumps(
                                    {"error": str(e), "code": e.code},
                                    ensure_ascii=False).encode("utf-8")
                                result = (http, err,
                                          "application/json; charset=utf-8", {})
                            else:
                                ctype = "application/json; charset=utf-8"
                        if result is None and self.command != "HEAD":
                            rec["used_count"] = _safe_int(rec.get("used_count", 0)) + 1
                            rec["last_used_at"] = int(time.time())
                            save_record(rec)
                            # 次数刚用完: 立即移入销毁区, 活跃列表不再显示
                            _mu = _safe_int(rec.get("max_uses", 0))
                            if _mu and rec["used_count"] >= _mu:
                                _destroy_record(rec, int(time.time()), "used_up")
                        if result is None:
                            result = (200, body, ctype, extra)
        return self._send(*result)

    # ---------- 管理: 创建 ----------
    def _create(self):
        data, err = self._read_json()
        if err == "too_large":
            return self._err(413, "REQUEST_TOO_LARGE", "request body too large", limit=MAX_BODY)
        if err or not isinstance(data, dict):
            return self._err(400, "INVALID_JSON", "invalid json")
        warnings = []
        unknown = sorted(set(data) - CREATE_FIELDS)
        if unknown:
            # 兼容: 老客户端可能传额外字段, 警告不拒绝 (响应 warnings + 日志)
            warnings.append("unknown field(s) ignored: %s" % ", ".join(unknown))
            log("warning: create unknown fields %s provider=%s"
                % (",".join(unknown), data.get("provider", "")))
        provider = data.get("provider", "")
        rtype = data.get("type", "node")
        content = data.get("content", "")
        if not isinstance(provider, str) or not LABEL_RE.match(provider.strip()):
            return self._err(400, "INVALID_PROVIDER", "invalid provider", field="provider")
        provider = provider.strip()
        if rtype not in VALID_TYPES:
            return self._err(400, "INVALID_TYPE", "invalid type",
                             allowed=list(VALID_TYPES), field="type")
        if not isinstance(content, str) or not content:
            return self._err(400, "CONTENT_REQUIRED", "content required", field="content")
        enc = data.get("content_encoding", "utf-8")
        if enc not in ("utf-8", "base64"):
            return self._err(400, "INVALID_CONTENT_ENCODING",
                             "invalid content_encoding",
                             allowed=["utf-8", "base64"], field="content_encoding")
        limit = MAX_FILE_CONTENT if rtype == "file" else MAX_CONTENT
        # 上限按解码后字节数判 (base64 膨胀不该让 12-16MiB 文件被误拒)
        if enc == "base64":
            try:
                raw_len = len(base64.b64decode(content, validate=True))
            except Exception:
                return self._err(400, "INVALID_BASE64",
                                 "content is not valid base64", field="content")
        else:
            raw_len = len(content.encode("utf-8"))
        if raw_len > limit:
            return self._err(413, "CONTENT_TOO_LARGE", "content too large",
                             limit=limit, type=rtype, field="content")
        ctype = clean_content_type(data.get("content_type", "text/yaml; charset=utf-8"),
                                   "text/yaml; charset=utf-8")
        if ctype is None:
            return self._err(400, "INVALID_CONTENT_TYPE", "invalid content_type",
                             field="content_type")
        if "filename" in data and not isinstance(data["filename"], str):
            return self._err(400, "INVALID_FILENAME", "filename must be a string",
                             field="filename")
        meta = data.get("meta", {})
        if not isinstance(meta, dict):
            return self._err(400, "INVALID_META", "meta must be an object", field="meta")
        if len(json.dumps(meta, ensure_ascii=False).encode("utf-8")) > MAX_META_BYTES:
            return self._err(413, "META_TOO_LARGE", "meta too large",
                             limit=MAX_META_BYTES, field="meta")
        enabled, _leg = _legacy_bool(data.get("enabled", True))
        if enabled is None:
            return self._err(400, "INVALID_ENABLED", "enabled must be a boolean",
                             field="enabled")
        if _leg:
            warnings.append("enabled: legacy non-boolean form accepted")
        ttl, _l1 = _legacy_int(data.get("ttl", 0))
        max_uses, _l2 = _legacy_int(data.get("max_uses", 0))
        if ttl is None or max_uses is None:
            return self._err(400, "INVALID_INTEGER",
                             "ttl/max_uses must be integers")
        if _l1 or _l2:
            warnings.append("ttl/max_uses: legacy numeric form accepted")
        if ttl < 0 or max_uses < 0:
            return self._err(400, "INVALID_INTEGER", "ttl/max_uses must be >= 0")
        now = int(time.time())
        if data.get("expires_at") is not None:
            expires_at, _leg = _legacy_int(data["expires_at"])
            if _leg:
                warnings.append("expires_at: legacy numeric form accepted")
            if expires_at is None:
                return self._err(400, "INVALID_INTEGER",
                                 "expires_at must be an integer", field="expires_at")
            if expires_at < 0:
                return self._err(400, "INVALID_INTEGER",
                                 "expires_at must be >= 0", field="expires_at")
        else:
            expires_at = (now + ttl) if ttl else 0
        token_in = data.get("token", "")
        if not isinstance(token_in, str):
            return self._err(400, "INVALID_TOKEN", "invalid token (expect 32 hex)",
                             field="token")
        token = token_in.strip().lower()
        if token and not TOKEN_RE.match(token):
            return self._err(400, "INVALID_TOKEN", "invalid token (expect 32 hex)",
                             field="token")
        idem_key = (self.headers.get("Idempotency-Key") or "").strip()
        if idem_key and (len(idem_key) > 128
                         or any(ord(c) < 0x21 or ord(c) > 0x7e for c in idem_key)):
            return self._err(400, "INVALID_IDEMPOTENCY_KEY",
                             "invalid Idempotency-Key header")
        fingerprint = hashlib.sha256(json.dumps(
            data, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

        # 幂等重放/指定 token 唯一性/生成碰撞/保存 全在同一锁内 (防 TOCTOU)
        with share_lock():
            if idem_key:
                for rec0 in list_records(provider):
                    if rec0.get("idempotency_key") == idem_key:
                        if rec0.get("idempotency_fingerprint") == fingerprint:
                            body = public_view(rec0, now)
                            body["idempotent_replay"] = True
                            return self._json(200, body)
                        return self._err(
                            409, "IDEMPOTENCY_CONFLICT",
                            "Idempotency-Key already used with a different body")
            if token:
                for p_ in iter_providers():
                    if load_record(p_, token) is not None:
                        return self._err(409, "TOKEN_EXISTS",
                                         "token already exists", provider=p_)
                if len(set(token)) <= 4:
                    log("warning: low-entropy specified token provider=%s token=%s"
                        % (provider, token))
            else:
                token = secrets.token_hex(16)
                for _ in range(8):
                    if not any(load_record(p_, token) is not None
                               for p_ in iter_providers()):
                        break
                    token = secrets.token_hex(16)
                else:
                    return self._err(500, "TOKEN_ALLOC_FAILED",
                                     "could not allocate a new token")
            rec = {
                "token": token, "provider": provider, "type": rtype,
                "content": content, "content_encoding": enc,
                "content_type": ctype,
                "filename": _clean_filename(data.get("filename", "")),
                "meta": meta, "created_at": now, "expires_at": expires_at,
                "max_uses": max_uses, "used_count": 0, "enabled": enabled,
                "last_used_at": 0,
            }
            if idem_key:
                rec["idempotency_key"] = idem_key
                rec["idempotency_fingerprint"] = fingerprint
            save_record(rec)
        if ttl == 0 and max_uses == 0 and not expires_at:
            log("warning: permanent/unlimited share created provider=%s type=%s token=%s"
                % (provider, rtype, rec["token"]))
        log("created provider=%s type=%s token=%s ttl=%s max_uses=%s"
            % (provider, rtype, rec["token"], ttl, max_uses))
        body = public_view(rec, now)
        if idem_key:
            body["idempotent_replay"] = False
        if warnings:
            body["warnings"] = warnings
        self._json(201, body)

    def _provider_arg(self, provider: str):
        """返回错误响应已发送 True / 校验通过 False。"""
        if not provider:
            self._err(400, "PROVIDER_REQUIRED", "provider is required",
                      field="provider")
            return True
        if not LABEL_RE.match(provider):
            self._err(400, "INVALID_PROVIDER", "invalid provider", field="provider")
            return True
        return False

    # ---------- 管理: 列表 ----------
    def _list(self):
        q = self._qs()
        provider = q.get("provider", "").strip()
        if self._provider_arg(provider):
            return
        rtype = q.get("type", "").strip()
        if rtype and rtype not in VALID_TYPES:
            return self._err(400, "INVALID_TYPE", "invalid type",
                             allowed=list(VALID_TYPES), field="type")
        now = int(time.time())
        # 惰性清理: 过期/用尽的先移入销毁区, 销毁期满的彻底删除,
        # 保证列表即时准确, 不等后台周期。
        try:
            cleanup_once(now)
        except Exception as e:  # noqa: BLE001 - 清理失败不拖垮列表
            log("list 惰性清理异常: %s" % e)
        state_filter = q.get("state", "").strip()
        include_destroyed = q.get("include_destroyed", "") in ("1", "true", "yes")
        recs = []
        for r in list_records(provider, rtype):
            st = effective_state(r, now)
            if state_filter:
                if st != state_filter:
                    continue
            elif st == "destroyed" and not include_destroyed:
                continue  # 活跃列表不显示已销毁 (销毁区用 state=destroyed 查)
            recs.append(public_view(r, now))
        recs.sort(key=lambda r: _safe_int(r.get("created_at", 0)), reverse=True)
        self._json(200, {"provider": provider, "count": len(recs), "shares": recs})

    # ---------- 管理: 单条 ----------
    def _get_one(self, token: str):
        provider = self._qs().get("provider", "").strip()
        if self._provider_arg(provider):
            return
        rec = load_record(provider, token) if TOKEN_RE.match(token) else None
        if rec is None:
            return self._err(404, "NOT_FOUND", "not found")
        self._json(200, public_view(rec, int(time.time())))

    # ---------- 管理: 更新 ----------
    def _update(self, token: str):
        data, err = self._read_json()
        if err == "too_large":
            return self._err(413, "REQUEST_TOO_LARGE", "request body too large", limit=MAX_BODY)
        if err or not isinstance(data, dict):
            return self._err(400, "INVALID_JSON", "invalid json")
        warnings = []
        unknown = sorted(set(data) - UPDATE_FIELDS)
        if unknown:
            warnings.append("unknown field(s) ignored: %s" % ", ".join(unknown))
            log("warning: update unknown fields %s" % ",".join(unknown))
        provider = data.get("provider", self._qs().get("provider", ""))
        if not isinstance(provider, str):
            return self._err(400, "INVALID_PROVIDER", "invalid provider", field="provider")
        if self._provider_arg(provider.strip()):
            return
        provider = provider.strip()
        with share_lock():
            rec = load_record(provider, token) if TOKEN_RE.match(token) else None
            if rec is None:
                return self._err(404, "NOT_FOUND", "not found")
            updates = {}
            # 先全量校验再落盘, 任一字段非法都不改记录
            if "content_encoding" in data:
                if data["content_encoding"] not in ("utf-8", "base64"):
                    return self._err(400, "INVALID_CONTENT_ENCODING",
                                     "invalid content_encoding",
                                     allowed=["utf-8", "base64"],
                                     field="content_encoding")
                updates["content_encoding"] = data["content_encoding"]
            if "content" in data:
                c = data["content"]
                if not isinstance(c, str) or not c:
                    return self._err(400, "INVALID_CONTENT", "invalid content",
                                     field="content")
                updates["content"] = c
            final_content = updates.get("content", rec.get("content", ""))
            final_enc = updates.get("content_encoding",
                                    rec.get("content_encoding", "utf-8"))
            _lim = MAX_FILE_CONTENT if rec.get("type") == "file" else MAX_CONTENT
            if final_enc == "base64":
                try:
                    raw_len = len(base64.b64decode(final_content, validate=True))
                except Exception:
                    return self._err(400, "INVALID_BASE64",
                                     "content is not valid base64", field="content")
            else:
                raw_len = len(final_content.encode("utf-8"))
            if raw_len > _lim:
                return self._err(413, "CONTENT_TOO_LARGE", "content too large",
                                 limit=_lim, field="content")
            if "content_type" in data:
                ctype = clean_content_type(data["content_type"])
                if ctype is None:
                    return self._err(400, "INVALID_CONTENT_TYPE",
                                     "invalid content_type", field="content_type")
                updates["content_type"] = ctype
            if "filename" in data:
                if not isinstance(data["filename"], str):
                    return self._err(400, "INVALID_FILENAME",
                                     "filename must be a string", field="filename")
                updates["filename"] = _clean_filename(data["filename"])
            if "meta" in data:
                if not isinstance(data["meta"], dict):
                    # 兼容旧行为: 非 dict meta 忽略不改, 但明确警告不静默
                    warnings.append("meta: non-object ignored (legacy behaviour)")
                    data = {k: v for k, v in data.items() if k != "meta"}
                else:
                    if len(json.dumps(data["meta"], ensure_ascii=False).encode()) > MAX_META_BYTES:
                        return self._err(413, "META_TOO_LARGE", "meta too large",
                                         limit=MAX_META_BYTES, field="meta")
                    updates["meta"] = data["meta"]
            if "enabled" in data:
                _en, _leg = _legacy_bool(data["enabled"])
                if _en is None:
                    return self._err(400, "INVALID_ENABLED",
                                     "enabled must be a boolean", field="enabled")
                if _leg:
                    warnings.append("enabled: legacy non-boolean form accepted")
                updates["enabled"] = _en
            for field in ("max_uses", "used_count"):
                if field in data:
                    v, _leg = _legacy_int(data[field])
                    if v is None:
                        return self._err(400, "INVALID_INTEGER",
                                         "%s must be an integer" % field,
                                         field=field)
                    if _leg:
                        warnings.append("%s: legacy numeric form accepted" % field)
                    if v < 0:  # 兼容旧行为: 负数钳制为 0 并警告
                        warnings.append("%s: negative value clamped to 0" % field)
                        v = 0
                    updates[field] = v
            if "ttl" in data:
                ttl, _leg = _legacy_int(data["ttl"])
                if ttl is None:
                    return self._err(400, "INVALID_INTEGER",
                                     "ttl must be an integer", field="ttl")
                if _leg:
                    warnings.append("ttl: legacy numeric form accepted")
                if ttl < 0:
                    warnings.append("ttl: negative value clamped to 0")
                    ttl = 0
                updates["expires_at"] = (int(time.time()) + ttl) if ttl else 0
            if "expires_at" in data:
                exp, _leg = _legacy_int(data["expires_at"])
                if exp is None or exp < 0:
                    return self._err(400, "INVALID_INTEGER",
                                     "expires_at must be an integer >= 0",
                                     field="expires_at")
                if _leg:
                    warnings.append("expires_at: legacy numeric form accepted")
                updates["expires_at"] = exp
            rec.update(updates)
            save_record(rec)
        body = public_view(rec, int(time.time()))
        if warnings:
            body["warnings"] = warnings
        self._json(200, body)

    # ---------- 管理: 原子换 token ----------
    def _rotate(self, token: str):
        provider = self._qs().get("provider", "").strip()
        if self._provider_arg(provider):
            return
        with share_lock():
            rec = load_record(provider, token) if TOKEN_RE.match(token) else None
            if rec is None:
                return self._err(404, "NOT_FOUND", "not found")
            new_token = secrets.token_hex(16)
            for _ in range(8):
                if not any(load_record(p, new_token) is not None
                           for p in iter_providers()):
                    break
                new_token = secrets.token_hex(16)
            else:
                return self._err(500, "TOKEN_ALLOC_FAILED",
                                 "could not allocate a new token")
            new_rec = dict(rec)
            new_rec["token"] = new_token
            # 幂等键不随 rotate 迁移, 否则重放旧创建会拿到新 token 记录
            new_rec.pop("idempotency_key", None)
            new_rec.pop("idempotency_fingerprint", None)
            try:
                save_record(new_rec)
            except OSError as e:
                return self._err(500, "ROTATE_FAILED", "rotate failed: %s" % e)
            try:
                deleted = delete_record(provider, token)
                err = None
            except OSError as e:
                deleted, err = False, e
            if not deleted:
                try:
                    delete_record(provider, new_token)
                except OSError:
                    pass
                detail = str(err) if err else "old token disappeared"
                return self._err(500, "ROTATE_FAILED",
                                 "rotate failed: %s" % detail)
        log("rotated provider=%s token=%s -> %s"
            % (provider, token[:6] + "..", new_token[:6] + ".."))
        body = public_view(new_rec, int(time.time()))
        body["rotated_from"] = token
        self._json(200, body)

    # ---------- 管理: 删除 ----------
    def _delete(self, token: str):
        provider = self._qs().get("provider", "").strip()
        if self._provider_arg(provider):
            return
        with share_lock():
            ok = delete_record(provider, token) if TOKEN_RE.match(token) else False
        if not ok:
            return self._err(404, "NOT_FOUND", "not found")
        log("deleted provider=%s token=%s" % (provider, token))
        self._json(200, {"deleted": token, "provider": provider})

    # ---------- 路由 ----------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/v1/health":
            return self._health()
        if path == "/api/v1/shares":
            if not self._require_admin():
                return
            return self._list()
        m = re.match(r"^/api/v1/shares/([^/]+)$", path)
        if m:
            if not self._require_admin():
                return
            return self._get_one(m.group(1))
        m = re.match(r"^/share/([^/]+)(/tun)?$", path)
        if m:
            if m.group(2):
                # 默认 desktop (与 SB 局域网 /tun 一致); 手机链接应显式
                # 带 ?platform=android, 面板展示时就把参数拼好。
                platform = self._qs().get("platform", "desktop")
                return self._serve_share(m.group(1), tun_platform=platform)
            return self._serve_share(m.group(1))
        if path.startswith("/share/"):
            return self._send(404, b"not found\n")
        if path.startswith("/api/"):
            return self._err(404, "NOT_FOUND", "not found")
        return self._send(404, b"not found\n")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/v1/shares":
            if not self._require_admin():
                return
            return self._create()
        m = re.match(r"^/api/v1/shares/([^/]+)/rotate$", path)
        if m:
            if not self._require_admin():
                return
            return self._rotate(m.group(1))
        return self._err(404, "NOT_FOUND", "not found")

    def do_PUT(self):
        m = re.match(r"^/api/v1/shares/([^/]+)$", self.path.split("?", 1)[0])
        if not m:
            return self._err(404, "NOT_FOUND", "not found")
        if not self._require_admin():
            return
        return self._update(m.group(1))

    def do_DELETE(self):
        m = re.match(r"^/api/v1/shares/([^/]+)$", self.path.split("?", 1)[0])
        if not m:
            return self._err(404, "NOT_FOUND", "not found")
        if not self._require_admin():
            return
        return self._delete(m.group(1))


# =============================================================
# 监听 —— 含端口回避
# =============================================================
class _TLSMixin:
    """在工作线程里完成 TLS 握手，避免慢握手卡住 accept 循环。"""
    ssl_ctx = None
    handshake_timeout = 10.0
    _conn_sem = threading.BoundedSemaphore(64)

    def process_request_thread(self, request, client_address):
        if not self._conn_sem.acquire(timeout=5):
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            self._process_request_thread_inner(request, client_address)
        finally:
            self._conn_sem.release()

    def _process_request_thread_inner(self, request, client_address):
        if self.ssl_ctx is not None:
            try:
                request.settimeout(self.handshake_timeout)
                request = self.ssl_ctx.wrap_socket(request, server_side=True)
                # 恢复阻塞语义：握手超时只用于握手阶段，不改变原有请求超时行为。
                request.settimeout(30)
            except (ssl.SSLError, OSError, TimeoutError):
                try:
                    request.close()
                except OSError:
                    pass
                return
        super().process_request_thread(request, client_address)


class Srv6(_TLSMixin, socketserver.ThreadingTCPServer):
    address_family = socket.AF_INET6
    allow_reuse_address = True
    daemon_threads = True

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except OSError:
            pass
        super().server_bind()


class Srv4(_TLSMixin, socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def try_bind(port: int, ssl_ctx=None):
    """尝试绑定。返回 (server, family) 或 (None, None)。"""
    bind = (BIND_ADDR or "").strip()
    if bind in ("", "::", "0.0.0.0"):
        candidates = ((Srv6, "::"), (Srv4, "0.0.0.0"))
    else:
        # 允许显式回环/单地址（例如 SHARE_BIND=127.0.0.1 给 Nginx 反代）。
        # 之前只遍历 :: / 0.0.0.0，127.0.0.1 会被全部跳过，导致反代方案不可用。
        addr = bind[1:-1] if bind.startswith("[") and bind.endswith("]") else bind
        candidates = ((Srv6, addr),) if ":" in addr else ((Srv4, addr),)
    for cls, addr in candidates:
        try:
            srv = cls((addr, port), Handler)
            srv.ssl_ctx = ssl_ctx
            return srv, cls.address_family
        except OSError:
            continue
    return None, None


def write_port_file(port: int) -> None:
    try:
        os.makedirs(os.path.dirname(PORT_FILE), exist_ok=True)
        with open(PORT_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(port))
    except OSError as e:
        log("写端口文件失败 %s: %s" % (PORT_FILE, e))


def main() -> int:
    global PORT, TLS_CERT, TLS_KEY
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--data-dir", default=DATA_DIR)
    ap.add_argument("--tls-cert", default="", help="可选：TLS 证书路径（覆盖 SHARE_TLS_CERT）")
    ap.add_argument("--tls-key", default="", help="可选：TLS 私钥路径（覆盖 SHARE_TLS_KEY）")
    ap.add_argument("--print-port", action="store_true",
                    help="只做端口探测并打印可用端口, 不启动服务")
    ap.add_argument("--cleanup", action="store_true",
                    help="只清理一次 (过期/用尽的记录) 然后退出")
    ap.add_argument("--dry-run", action="store_true",
                    help="配合 --cleanup: 只报告会删哪些, 不真删")
    args = ap.parse_args()
    if args.tls_cert:
        TLS_CERT = args.tls_cert
    if args.tls_key:
        TLS_KEY = args.tls_key

    if args.cleanup:
        n = cleanup_once(dry=args.dry_run)
        print(n)
        return 0

    if PUBLIC_BASE_ERROR:
        log("SHARE_PUBLIC_BASE 配置错误: %s (收到 %r); 拒绝启动, 不生成坏链接"
            % (PUBLIC_BASE_ERROR, PUBLIC_BASE_RAW))
        return 1
    mode = (TLS_MODE or "auto").strip().lower() or "auto"
    cert = args.tls_cert or TLS_CERT
    key = args.tls_key or TLS_KEY
    if mode == "off" and (cert or key):
        log("警告: SHARE_TLS_MODE=off，忽略已配置的 TLS 证书/私钥（HTTP 回退）")
    try:
        ssl_ctx = resolve_tls_context(mode, cert, key)
    except ValueError as e:
        log("TLS 配置错误: %s" % e)
        return 1

    if args.print_port:
        srv, _ = try_bind(args.port, None)
        if srv:
            srv.server_close()
            print(args.port)
            return 0
        for p in range(args.port + 1, args.port + PORT_SCAN_RANGE + 1):
            srv, _ = try_bind(p, None)
            if srv:
                srv.server_close()
                print(p)
                return 0
        sys.stderr.write("端口区间内无可用端口\n")
        return 1

    PORT = args.port
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(SHARES, exist_ok=True)
    open(LOCK, "a").close()
    # 旧安装的数据目录是 0755, 启动时幂等收紧到 0700 (记录文件本来 0600).
    harden_data_dirs()

    if ssl_ctx is None and not _is_loopback_bind(BIND_ADDR):
        log("警告: 监听非回环地址 %s 但未启用 TLS；订阅/分享 token 会明文传输。"
            "请绑定 127.0.0.1 并由 HTTPS 反代终止，或配置 "
            "SHARE_TLS_CERT/SHARE_TLS_KEY" % BIND_ADDR)

    srv, fam = try_bind(PORT, ssl_ctx)
    if srv is None:
        # ★ 端口回避: 首选端口被占时向后找一个空闲的。
        #   找**连续**的空闲端口而不是随机, 这样日志里能给出可预期的范围;
        #   实际端口写进 PORT_FILE, 内核侧据此发现, 不必靠猜。
        log("首选端口 %d 被占用, 开始端口回避" % PORT)
        for p in range(PORT + 1, PORT + PORT_SCAN_RANGE + 1):
            srv, fam = try_bind(p, ssl_ctx)
            if srv:
                log("端口回避: %d -> %d" % (PORT, p))
                PORT = p
                break
    if srv is None:
        log("端口 %d 起的 %d 个端口全部不可用" % (PORT, PORT_SCAN_RANGE))
        return 1

    write_port_file(PORT)
    start_cleaner()
    log("已启动 %s://%s:%d (%s)  数据目录 %s" %
        ("https" if ssl_ctx is not None else "http", BIND_ADDR, PORT,
         "双栈 IPv4+IPv6" if fam == socket.AF_INET6 else "仅 IPv4", DATA_DIR))
    if not load_admin_token():
        log("警告: 未配置管理密钥 (%s) —— 管理 API 将拒绝一切请求"
            % ADMIN_TOKEN_FILE)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
