"""销毁区生命周期: 用完/过期移入销毁区, 24h 后彻底删除。"""
from __future__ import annotations
import http.client, importlib.util, json, os, shutil, sys, tempfile, threading, time, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "share_service.py")

def _load():
    spec = importlib.util.spec_from_file_location("share_service_destroy_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["share_service_destroy_test"] = mod
    spec.loader.exec_module(mod)
    return mod

class DestroyZoneTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load()
        self.tmp = tempfile.mkdtemp(prefix="share-destroy-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        m = self.mod
        m.DATA_DIR = self.tmp
        m.SHARES = os.path.join(self.tmp, "shares")
        m.LOCK = os.path.join(self.tmp, ".share.lock")
        tok = os.path.join(self.tmp, "admin.token")
        with open(tok, "w") as fh: fh.write("test-admin-token\n")
        m.ADMIN_TOKEN_FILE = tok
        self.srv = m.Srv4(("127.0.0.1", 0), m.Handler)
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def req(self, method, path, body=None, admin=True):
        h = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode(); h["Content-Type"] = "application/json"
        if admin: h["Authorization"] = "Bearer " + "test-admin" + "-token"
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=data, headers=h)
        r = c.getresponse(); raw = r.read(); c.close()
        try: payload = json.loads(raw)
        except Exception: payload = raw.decode("utf-8", "replace")
        return r.status, payload

    def create(self, **kw):
        body = {"provider": "xray", "type": "node", "content": "hello",
                "ttl": 3600, "max_uses": 1}
        body.update(kw)
        st, rec = self.req("POST", "/api/v1/shares", body)
        self.assertEqual(st, 201, rec)
        return rec

    def test_used_up_moves_to_destroy_zone(self):
        rec = self.create()
        tok = rec["token"]
        st, _ = self.req("GET", f"/share/{tok}", admin=False)
        self.assertEqual(st, 200)
        # 用完后再拉 404
        st, _ = self.req("GET", f"/share/{tok}", admin=False)
        self.assertEqual(st, 404)
        # 活跃列表不再显示
        st, lst = self.req("GET", "/api/v1/shares?provider=xray")
        self.assertEqual([s["token"] for s in lst["shares"]], [])
        # 销毁区可查, 带销毁时间与原因, 内容已清除
        st, lst = self.req("GET", "/api/v1/shares?provider=xray&state=destroyed")
        self.assertEqual(len(lst["shares"]), 1)
        d = lst["shares"][0]
        self.assertEqual(d["state"], "destroyed")
        self.assertEqual(d["destroy_reason"], "used_up")
        self.assertTrue(d["destroyed_at"])
        self.assertEqual(d["purge_at"], d["destroyed_at"] + 86400)
        self.assertEqual(d["content_bytes"], 0)
        # include_destroyed 向后兼容全量
        st, lst = self.req("GET", "/api/v1/shares?provider=xray&include_destroyed=1")
        self.assertEqual(len(lst["shares"]), 1)

    def test_expired_moves_and_purges_after_24h(self):
        rec = self.create(ttl=1, max_uses=0)
        tok = rec["token"]
        now = int(time.time()) + 10
        self.mod.cleanup_once(now)
        st, lst = self.req("GET", "/api/v1/shares?provider=xray")
        self.assertEqual(lst["shares"], [])
        st, lst = self.req("GET", "/api/v1/shares?provider=xray&state=destroyed")
        self.assertEqual(lst["shares"][0]["destroy_reason"], "expired")
        st, _ = self.req("GET", f"/share/{tok}", admin=False)
        self.assertEqual(st, 404)
        # 24h 未满不删, 满后彻底删除
        self.mod.cleanup_once(now + 86399)
        st, lst = self.req("GET", "/api/v1/shares?provider=xray&state=destroyed")
        self.assertEqual(len(lst["shares"]), 1)
        self.mod.cleanup_once(now + 86401)
        st, lst = self.req("GET", "/api/v1/shares?provider=xray&state=destroyed")
        self.assertEqual(lst["shares"], [])
        st, _ = self.req("GET", f"/api/v1/shares/{tok}?provider=xray")
        self.assertEqual(st, 404)

if __name__ == "__main__":
    unittest.main()
