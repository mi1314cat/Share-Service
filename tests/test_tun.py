"""GET/HEAD /share/<token>/tun 变体测试 (真 HTTP 回环 + 变换单测)。"""
from __future__ import annotations
import http.client, importlib.util, json, os, shutil, sys, tempfile, threading, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "share_service.py")

def _load():
    spec = importlib.util.spec_from_file_location("share_service_tun_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["share_service_tun_test"] = mod
    spec.loader.exec_module(mod)
    return mod

NODE = {"type": "shadowsocks", "tag": "ss01", "server": "192.0.2.1",
        "server_port": 8388, "method": "aes-128-gcm", "password": "pw"}
SINGLE = json.dumps({"outbounds": [NODE]})
ALL = json.dumps({
    "outbounds": [NODE,
                  {"type": "selector", "tag": "PROXY",
                   "outbounds": ["ss01"], "default": "ss01"},
                  {"type": "urltest", "tag": "AUTO", "outbounds": ["ss01"],
                   "url": "https://www.gstatic.com/generate_204",
                   "interval": "3m"}],
    "route": {"final": "PROXY"}})
FULL_DNS = json.dumps({
    "dns": {"servers": [
        {"type": "https", "tag": "doh-main", "server": "223.5.5.5",
         "tls": {"enabled": True, "server_name": "dns.alidns.com"}},
        {"type": "https", "tag": "doh-fallback", "server": "1.1.1.1",
         "tls": {"enabled": True, "server_name": "cloudflare-dns.com"}}],
        "final": "doh-fallback"},
    "inbounds": [{"type": "mixed", "tag": "mixed-in",
                  "listen": "127.0.0.1", "listen_port": 7890}],
    "outbounds": [{"type": "direct", "tag": "direct"}, NODE,
                  {"type": "selector", "tag": "PROXY",
                   "outbounds": ["ss01"], "default": "ss01"}],
    "route": {"final": "PROXY",
              "default_domain_resolver": {"server": "doh-main"},
              "rules": [{"ip_is_private": True, "outbound": "direct"},
                        {"protocol": "dns", "action": "hijack-dns"},
                        {"port": 53, "action": "hijack-dns"}]}})


class TransformTests(unittest.TestCase):
    def setUp(self):
        self.m = _load()

    def tun(self, content, platform="desktop"):
        return json.loads(self.m.make_tun_variant(
            content.encode(), platform))

    def test_single_node_android(self):
        cfg = self.tun(SINGLE, "android")
        self.assertEqual(cfg["inbounds"][0]["type"], "tun")
        self.assertNotIn("stack", cfg["inbounds"][0])
        self.assertNotIn("override_android_vpn", cfg["route"])
        self.assertTrue(cfg["route"]["auto_detect_interface"])
        self.assertEqual(cfg["route"]["final"], "ss01")
        self.assertIn("direct", [o["tag"] for o in cfg["outbounds"]])
        actions = [r.get("action") or r.get("outbound")
                   for r in cfg["route"]["rules"]]
        self.assertEqual(actions[:2], ["sniff", "hijack-dns"])
        self.assertLess(actions.index("hijack-dns"), actions.index("direct"))
        dns = {s["tag"]: s for s in cfg["dns"]["servers"]}
        self.assertEqual(dns["dns-remote"]["detour"], "ss01")
        self.assertNotIn("detour", dns["dns-direct"])
        self.assertEqual(cfg["dns"]["final"], "dns-remote")
        self.assertEqual(cfg["route"]["default_domain_resolver"],
                         {"server": "dns-direct"})

    def test_all_desktop_no_android_field(self):
        cfg = self.tun(ALL, "desktop")
        self.assertNotIn("override_android_vpn", cfg["route"])
        self.assertEqual(cfg["route"]["final"], "PROXY")
        dns = {s["tag"]: s for s in cfg["dns"]["servers"]}
        self.assertEqual(dns["dns-remote"]["detour"], "PROXY")

    def test_existing_dns_resolver_stays_direct(self):
        cfg = self.tun(FULL_DNS, "android")
        # 原 mixed 入站被 TUN 替换, 不把生成方的监听带到手机
        self.assertEqual([i["type"] for i in cfg["inbounds"]], ["tun"])
        dns = {s["tag"]: s for s in cfg["dns"]["servers"]}
        self.assertNotIn("detour", dns["doh-main"])      # 引导解析直连
        self.assertEqual(dns["doh-fallback"]["detour"], "PROXY")
        self.assertEqual(cfg["dns"]["final"], "doh-fallback")
        actions = [r.get("action") or r.get("outbound")
                   for r in cfg["route"]["rules"]]
        self.assertEqual(actions, ["sniff", "hijack-dns", "hijack-dns",
                                   "direct"])

    def test_non_singbox_rejected(self):
        for raw in ("proxies:\n  - name: x\n",                  # mihomo YAML
                    '{"outbounds":[{"protocol":"vless","tag":"x"}]}',  # xray
                    '{"foo":1}', "not json at all", "[1,2]"):
            with self.assertRaises(self.m.TunVariantError) as cm:
                self.m.make_tun_variant(raw.encode(), "android")
            self.assertEqual(cm.exception.code, "TUN_CONTENT_UNSUPPORTED")
        with self.assertRaises(self.m.TunVariantError) as cm:
            self.m.make_tun_variant(SINGLE.encode(), "ios")
        self.assertEqual(cm.exception.code, "INVALID_PLATFORM")


class HttpTunTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load()
        self.tmp = tempfile.mkdtemp(prefix="share-tun-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        m = self.mod
        m.DATA_DIR = self.tmp
        m.SHARES = os.path.join(self.tmp, "shares")
        m.LOCK = os.path.join(self.tmp, ".share.lock")
        m.PUBLIC_BASE = "https://share.example.com"
        tok = os.path.join(self.tmp, "admin.token")
        with open(tok, "w") as fh:
            fh.write("test-admin-token\n")
        m.ADMIN_TOKEN_FILE = tok
        self.srv = m.Srv4(("127.0.0.1", 0), m.Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def req(self, method, path, body=None, admin=True):
        h, data = {}, None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        if admin:
            h["Authorization"] = "Bearer test-admin-token"
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=data, headers=h)
        r = c.getresponse(); raw = r.read(); hdrs = dict(r.getheaders())
        c.close()
        try:
            payload = json.loads(raw)
        except Exception:
            payload = raw.decode("utf-8", "replace")
        return r.status, payload, hdrs, raw

    def create(self, content, **kw):
        body = {"provider": "sing-box", "type": "node", "content": content,
                "content_type": "application/json", "ttl": 3600,
                "max_uses": 2}
        body.update(kw)
        st, rec, _, _ = self.req("POST", "/api/v1/shares", body)
        self.assertEqual(st, 201)
        return rec

    def used(self, token):
        st, one, _, _ = self.req(
            "GET", f"/api/v1/shares/{token}?provider=sing-box")
        return one["used_count"]

    def test_tun_get_head_and_counts(self):
        rec = self.create(ALL)
        tok = rec["token"]
        self.assertTrue(rec["tun_url"].endswith(f"/share/{tok}/tun"))
        # HEAD: 变换后大小, 不扣次数
        st, _, hdrs, raw = self.req(
            "HEAD", f"/share/{tok}/tun?platform=android", admin=False)
        self.assertEqual(st, 200)
        self.assertEqual(raw, b"")
        self.assertEqual(self.used(tok), 0)
        st, cfg, hdrs, raw = self.req(
            "GET", f"/share/{tok}/tun?platform=android", admin=False)
        self.assertEqual(st, 200)
        self.assertEqual(int(hdrs["Content-Length"]), len(raw))
        self.assertNotIn("override_android_vpn", cfg["route"])
        self.assertEqual(self.used(tok), 1)      # 与原链接同一计数
        # 原链接仍原样下发, 且共用剩余额度
        st, plain, _, _ = self.req("GET", f"/share/{tok}", admin=False)
        self.assertEqual(st, 200)
        self.assertNotIn("inbounds", plain)
        self.assertEqual(self.used(tok), 2)
        st, _, _, _ = self.req("GET", f"/share/{tok}/tun", admin=False)
        self.assertEqual(st, 404)                # 用尽语义一致

    def test_tun_default_desktop_and_bad_platform_free(self):
        rec = self.create(SINGLE)
        tok = rec["token"]
        st, err, _, _ = self.req(
            "GET", f"/share/{tok}/tun?platform=ios", admin=False)
        self.assertEqual((st, err["code"]), (400, "INVALID_PLATFORM"))
        self.assertEqual(self.used(tok), 0)      # 报错不扣次数
        st, cfg, _, _ = self.req("GET", f"/share/{tok}/tun", admin=False)
        self.assertEqual(st, 200)
        self.assertNotIn("override_android_vpn", cfg["route"])

    def test_tun_yaml_422_no_consume_plain_still_works(self):
        rec = self.create("proxies:\n  - name: x\n",
                          content_type="text/yaml; charset=utf-8")
        tok = rec["token"]
        st, err, _, _ = self.req(
            "GET", f"/share/{tok}/tun?platform=android", admin=False)
        self.assertEqual((st, err["code"]),
                         (422, "TUN_CONTENT_UNSUPPORTED"))
        self.assertIn("sing-box", err["error"])
        self.assertEqual(self.used(tok), 0)
        st, body, _, _ = self.req("GET", f"/share/{tok}", admin=False)
        self.assertEqual((st, body), (200, "proxies:\n  - name: x\n"))

    def test_tun_unknown_token_and_subpath_404(self):
        rec = self.create(ALL)
        st, _, _, _ = self.req("GET", "/share/" + "0" * 32 + "/tun",
                               admin=False)
        self.assertEqual(st, 404)
        st, _, _, _ = self.req("GET", f"/share/{rec['token']}/tun/extra",
                               admin=False)
        self.assertEqual(st, 404)
        st, _, _, _ = self.req("GET", f"/share/{rec['token']}/other",
                               admin=False)
        self.assertEqual(st, 404)
        self.assertEqual(self.used(rec["token"]), 0)


if __name__ == "__main__":
    unittest.main()
