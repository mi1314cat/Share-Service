"""Share-Service core behaviour tests (real HTTP on loopback, temp data dir)."""
from __future__ import annotations
import http.client, importlib.util, json, os, shutil, sys, tempfile, threading, time, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "share_service.py")

def _load():
    spec = importlib.util.spec_from_file_location("share_service_core_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["share_service_core_test"] = mod
    spec.loader.exec_module(mod)
    return mod

class CoreTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load()
        self.tmp = tempfile.mkdtemp(prefix="share-core-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        m = self.mod
        m.DATA_DIR = self.tmp
        m.SHARES = os.path.join(self.tmp, "shares")
        m.LOCK = os.path.join(self.tmp, ".share.lock")
        m.PUBLIC_BASE = "https://share.example.com"
        tok = os.path.join(self.tmp, "admin.token")
        with open(tok, "w") as fh: fh.write("test-admin-token\n")
        m.ADMIN_TOKEN_FILE = tok
        self.srv = m.Srv4(("127.0.0.1", 0), m.Handler)
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def req(self, method, path, body=None, headers=None, admin=True):
        h = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        if admin:
            h["Authorization"] = "Bearer test-admin-token"
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=data, headers=h)
        r = c.getresponse(); raw = r.read(); c.close()
        try: payload = json.loads(raw)
        except Exception: payload = raw.decode("utf-8", "replace")
        return r.status, payload

    def create(self, **kw):
        body = {"provider": "xray", "type": "node", "content": "hello",
                "ttl": 3600, "max_uses": 2}
        body.update(kw)
        return self.req("POST", "/api/v1/shares", body)

    def test_crud_remaining_and_public_url(self):
        st, rec = self.create()
        self.assertEqual(st, 201)
        self.assertEqual(rec["remaining_uses"], 2)
        self.assertEqual(rec["state"], "active")
        self.assertTrue(rec["url"].startswith("https://share.example.com/share/"))
        tok = rec["token"]
        st, body = self.req("HEAD", f"/share/{tok}", admin=False)
        self.assertEqual(st, 200)
        st, lst = self.req("GET", "/api/v1/shares?provider=xray")
        self.assertEqual(lst["shares"][0]["used_count"], 0)  # HEAD 不扣
        st, body = self.req("GET", f"/share/{tok}", admin=False)
        self.assertEqual((st, body), (200, "hello"))
        st, one = self.req("GET", f"/api/v1/shares/{tok}?provider=xray")
        self.assertEqual(one["remaining_uses"], 1)
        st, _ = self.req("DELETE", f"/api/v1/shares/{tok}?provider=xray")
        self.assertEqual(st, 200)
        st, _ = self.req("GET", f"/share/{tok}", admin=False)
        self.assertEqual(st, 404)

    def test_ttl_and_max_uses_states(self):
        st, rec = self.create(expires_at=int(time.time()) - 10, ttl=0)
        self.assertEqual(rec["state"], "expired")
        st, _ = self.req("GET", f"/share/{rec['token']}", admin=False)
        self.assertEqual(st, 410)
        st, rec2 = self.create(max_uses=1)
        self.req("GET", f"/share/{rec2['token']}", admin=False)
        st, _ = self.req("GET", f"/share/{rec2['token']}", admin=False)
        self.assertEqual(st, 410)
        st, one = self.req("GET", f"/api/v1/shares/{rec2['token']}?provider=xray")
        self.assertEqual((one["state"], one["remaining_uses"]), ("used_up", 0))

    def test_provider_isolation_and_error_codes(self):
        st, rec = self.create()
        st, err = self.req("GET", f"/api/v1/shares/{rec['token']}?provider=other")
        self.assertEqual((st, err["code"]), (404, "NOT_FOUND"))
        st, err = self.req("GET", "/api/v1/shares")
        self.assertEqual((st, err["code"]), (400, "PROVIDER_REQUIRED"))
        st, err = self.req("GET", "/api/v1/shares?provider=xray", admin=False)
        self.assertEqual((st, err["code"]), (401, "UNAUTHORIZED"))

    def test_strict_validation_no_silent_ignore(self):
        st, err = self.create(max_use=1)
        self.assertEqual((st, err["code"]), (400, "UNKNOWN_FIELD"))
        st, err = self.create(enabled="false")
        self.assertEqual((st, err["code"]), (400, "INVALID_ENABLED"))
        st, err = self.create(ttl="3600")
        self.assertEqual(st, 400)
        st, err = self.create(content_type="text/html\r\nSet-Cookie: x=1")
        self.assertEqual((st, err["code"]), (400, "INVALID_CONTENT_TYPE"))
        st, rec = self.create()
        st, err = self.req("PUT", f"/api/v1/shares/{rec['token']}",
                           {"provider": "xray", "max_uses": "abc"})
        self.assertEqual((st, err["code"]), (400, "INVALID_INTEGER"))
        st, err = self.req("PUT", f"/api/v1/shares/{rec['token']}",
                           {"provider": "xray", "enabled": "false"})
        self.assertEqual(st, 400)
        st, err = self.req("PUT", f"/api/v1/shares/{rec['token']}",
                           {"provider": "xray", "meta": "nope"})
        self.assertEqual(st, 400)

    def test_forwarded_headers_rejected_for_admin(self):
        for hdr in ("X-Forwarded-For", "X-Forwarded-Proto", "Forwarded"):
            st, err = self.req("GET", "/api/v1/shares?provider=xray",
                               headers={hdr: "203.0.113.9"})
            self.assertEqual((st, err["code"]), (403, "ADMIN_FORWARDED_REJECTED"), hdr)
        st, rec = self.create()
        st, _ = self.req("GET", f"/share/{rec['token']}", admin=False,
                         headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(st, 200)  # 公开面不受影响

    def test_idempotency_replay_and_conflict(self):
        body = {"provider": "xray", "content": "once", "ttl": 3600}
        st, r1 = self.req("POST", "/api/v1/shares", body,
                          headers={"Idempotency-Key": "k-1"})
        st2, r2 = self.req("POST", "/api/v1/shares", body,
                           headers={"Idempotency-Key": "k-1"})
        self.assertEqual((st, st2), (201, 200))
        self.assertEqual(r1["token"], r2["token"])
        self.assertTrue(r2["idempotent_replay"])
        st, lst = self.req("GET", "/api/v1/shares?provider=xray")
        self.assertEqual(lst["count"], 1)
        body2 = dict(body, content="different")
        st, err = self.req("POST", "/api/v1/shares", body2,
                           headers={"Idempotency-Key": "k-1"})
        self.assertEqual((st, err["code"]), (409, "IDEMPOTENCY_CONFLICT"))

    def test_bad_record_isolated(self):
        st, rec = self.create()
        d = os.path.join(self.mod.SHARES, "xray")
        with open(os.path.join(d, "a" * 32 + ".json"), "w") as fh:
            fh.write('["not", "a", "dict"]')
        with open(os.path.join(d, "b" * 32 + ".json"), "w") as fh:
            json.dump({"token": "b" * 32, "provider": "xray",
                       "expires_at": "junk", "max_uses": None,
                       "used_count": "x", "enabled": "false",
                       "content": 123, "meta": []}, fh)
        st, health = self.req("GET", "/api/v1/health", admin=False)
        self.assertEqual(st, 200)
        st, lst = self.req("GET", "/api/v1/shares?provider=xray")
        self.assertEqual(st, 200)
        self.assertGreaterEqual(lst["count"], 1)

    def test_cleanup_rechecks_inside_lock(self):
        st, rec = self.create(expires_at=int(time.time()) - 5, ttl=0, max_uses=0)
        # 清理前续期 -> 不应被删
        self.req("PUT", f"/api/v1/shares/{rec['token']}",
                 {"provider": "xray", "ttl": 3600})
        self.assertEqual(self.mod.cleanup_once(), 0)
        st, _ = self.req("GET", f"/api/v1/shares/{rec['token']}?provider=xray")
        self.assertEqual(st, 200)
        # 过期且禁用 -> 不删 (用户记录)
        st, rec2 = self.create(expires_at=int(time.time()) - 5, ttl=0,
                               max_uses=0, enabled=False)
        self.assertEqual(self.mod.cleanup_once(), 0)
        # 过期启用 -> 删
        st, rec3 = self.create(expires_at=int(time.time()) - 5, ttl=0, max_uses=0)
        self.assertEqual(self.mod.cleanup_once(), 1)

    def test_public_base_validation(self):
        v = self.mod.validate_public_base
        self.assertEqual(v("https://share.example.com/"), "https://share.example.com")
        self.assertEqual(v("http://127.0.0.1:9443"), "http://127.0.0.1:9443")
        for bad in ("http://share.example.com", "https://x/?a=1",
                    "https://u:p@x", "share.example.com", "https://x/\nInject: 1"):
            with self.assertRaises(ValueError, msg=bad):
                v(bad)

    def test_specified_token_conflict(self):
        tok = "0123456789abcdef" * 2
        st, _ = self.create(token=tok)
        self.assertEqual(st, 201)
        st, err = self.create(token=tok, provider="other")
        self.assertEqual((st, err["code"]), (409, "TOKEN_EXISTS"))

if __name__ == "__main__":
    unittest.main()
