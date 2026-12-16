"""Share-Service optional TLS / trust-boundary / header tests (no listener)."""
from __future__ import annotations

import importlib.util
import io
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "share_service.py")


def _load():
    spec = importlib.util.spec_from_file_location("share_service_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["share_service_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def _run(argv):
    return subprocess.run(argv, capture_output=True, text=True)


def _gen_self_signed(cert, key, cn="share.example.com", days=365, san=None):
    args = ["openssl", "req", "-x509", "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
            "-keyout", key, "-out", cert, "-days", str(days),
            "-subj", f"/CN={cn}"]
    if san:
        args += ["-addext", f"subjectAltName={san}"]
    p = _run(args)
    if p.returncode != 0:
        raise RuntimeError(p.stderr)


def _gen_dated(cert, key, cn, not_before, not_after):
    ca = tempfile.mkdtemp(prefix="share-tlstest-ca-")
    try:
        os.makedirs(os.path.join(ca, "newcerts"), exist_ok=True)
        open(os.path.join(ca, "index.txt"), "w").close()
        with open(os.path.join(ca, "serial"), "w", encoding="utf-8") as fh:
            fh.write("1000\n")
        cnf = os.path.join(ca, "openssl.cnf")
        with open(cnf, "w", encoding="utf-8") as fh:
            fh.write("[ca]\ndefault_ca = CA_default\n"
                     "[CA_default]\n"
                     "dir = {d}\ncerts = $dir\nnew_certs_dir = $dir/newcerts\n"
                     "database = $dir/index.txt\nserial = $dir/serial\n"
                     "default_md = sha256\npolicy = pol\nunique_subject = no\n"
                     "[pol]\ncommonName = supplied\n".format(d=ca))
        p = _run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt",
                  "ec_paramgen_curve:P-256", "-out", key])
        if p.returncode != 0:
            raise RuntimeError(p.stderr)
        csr = os.path.join(ca, "x.csr")
        _run(["openssl", "req", "-new", "-key", key, "-out", csr,
              "-subj", f"/CN={cn}"]).check_returncode()
        p = _run(["openssl", "ca", "-batch", "-selfsign", "-notext",
                  "-keyfile", key, "-in", csr, "-out", cert,
                  "-startdate", not_before, "-enddate", not_after,
                  "-md", "sha256", "-config", cnf])
        if p.returncode != 0:
            raise RuntimeError(p.stderr)
    finally:
        shutil.rmtree(ca, ignore_errors=True)


class _FakeHandler:
    def __init__(self, headers=None, peer="127.0.0.1", connection=None,
                 server=None):
        self.command = "GET"
        self.headers = headers or {}
        self.client_address = (peer, 12345)
        self.connection = connection if connection is not None else object()
        self.server = server
        self.wfile = io.BytesIO()
        self.sent = []
        self.status = 0
        self.ended = False
        self.out = None

    def send_response(self, code):
        self.status = code

    def send_header(self, k, v):
        self.sent.append((k, v))

    def end_headers(self):
        self.ended = True

    def _json(self, code, obj):
        self.out = (code, obj)


class ShareTLSTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load()
        self.tmp = tempfile.mkdtemp(prefix="share-tlstest-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cert = os.path.join(self.tmp, "cert.pem")
        self.key = os.path.join(self.tmp, "key.pem")
        self.other_key = os.path.join(self.tmp, "other.key")
        self.other_cert = os.path.join(self.tmp, "other.crt")
        _gen_self_signed(self.cert, self.key, "share.example.com",
                         san="DNS:share.example.com")
        _gen_self_signed(self.other_cert, self.other_key, "other.example.com",
                         san="DNS:other.example.com")
        self._saved = {k: getattr(self.mod, k) for k in
                       ("TLS_MODE", "TLS_CERT", "TLS_KEY", "TRUST_PROXY",
                        "TRUSTED_PROXIES", "HSTS_MAX_AGE", "PUBLIC_BASE",
                        "PORT", "SHARES")}
        self.mod.SHARES = os.path.join(self.tmp, "shares")

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(self.mod, k, v)

    def test_valid_cert_key_builds_tls12_context(self):
        ctx = self.mod.build_tls_context(self.cert, self.key)
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_missing_invalid_or_mismatched_pair_rejected(self):
        with self.assertRaises(ValueError):
            self.mod.build_tls_context(os.path.join(self.tmp, "none.crt"),
                                       self.key)
        with self.assertRaises(ValueError):
            self.mod.build_tls_context(self.cert, self.other_key)
        bad = os.path.join(self.tmp, "bad.pem")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write("not a pem")
        with self.assertRaises(ValueError):
            self.mod.build_tls_context(bad, self.key)

    def test_expired_and_not_yet_valid_certs_rejected(self):
        cert = os.path.join(self.tmp, "old.crt")
        key = os.path.join(self.tmp, "old.key")
        _gen_dated(cert, key, "share.example.com",
                   "20200101000000Z", "20200102000000Z")
        with self.assertRaises(ValueError) as cm:
            self.mod.build_tls_context(cert, key)
        self.assertIn("expired", str(cm.exception))
        cert2 = os.path.join(self.tmp, "future.crt")
        key2 = os.path.join(self.tmp, "future.key")
        _gen_dated(cert2, key2, "share.example.com",
                   "20990101000000Z", "20990102000000Z")
        with self.assertRaises(ValueError) as cm:
            self.mod.build_tls_context(cert2, key2)
        self.assertIn("not valid yet", str(cm.exception))

    def test_resolve_tls_modes(self):
        self.mod.TLS_MODE = "auto"
        self.mod.TLS_CERT = ""
        self.mod.TLS_KEY = ""
        self.assertIsNone(self.mod.resolve_tls_context())
        self.assertIsNotNone(self.mod.resolve_tls_context(
            "auto", self.cert, self.key))
        self.assertIsNone(self.mod.resolve_tls_context(
            "off", self.cert, self.key))
        with self.assertRaises(ValueError):
            self.mod.resolve_tls_context("require", "", "")
        with self.assertRaises(ValueError):
            self.mod.resolve_tls_context("bogus", self.cert, self.key)
        with self.assertRaises(ValueError):
            self.mod.resolve_tls_context("auto", self.cert, "")

    def test_tls_enabled_and_health_scheme(self):
        self.mod.TLS_MODE = "auto"
        self.mod.TLS_CERT = self.cert
        self.mod.TLS_KEY = self.key
        self.assertTrue(self.mod.tls_enabled())
        self.mod.TLS_MODE = "off"
        self.assertFalse(self.mod.tls_enabled())
        self.mod.TLS_MODE = "auto"
        self.mod.PORT = 9443
        self.mod.PUBLIC_BASE = "https://share.example.com"
        h = _FakeHandler()
        self.mod.Handler._health(h)
        self.assertEqual(h.out[0], 200)
        self.assertEqual(h.out[1]["scheme"], "https")
        self.assertTrue(h.out[1]["tls"])
        self.assertEqual(h.out[1]["public_base"], "https://share.example.com")
        self.mod.TLS_CERT = ""
        self.mod.TLS_KEY = ""
        h2 = _FakeHandler()
        self.mod.Handler._health(h2)
        self.assertEqual(h2.out[1]["scheme"], "http")
        self.assertFalse(h2.out[1]["tls"])

    def test_proxy_header_trust_boundary(self):
        self.mod.TRUST_PROXY = False
        self.mod.TRUSTED_PROXIES = {"127.0.0.1", "::1"}
        h = _FakeHandler(headers={"X-Forwarded-Proto": "https"})
        self.assertFalse(self.mod._handler_is_https(h))
        self.mod.TRUST_PROXY = True
        self.assertTrue(self.mod._handler_is_https(h))
        untrusted = _FakeHandler(headers={"X-Forwarded-Proto": "https"},
                                 peer="203.0.113.9")
        self.assertFalse(self.mod._handler_is_https(untrusted))
        http = _FakeHandler(headers={"X-Forwarded-Proto": "http"})
        self.assertFalse(self.mod._handler_is_https(http))

    def test_direct_tls_connection_detected(self):
        fake_ssl = mock.MagicMock(spec=ssl.SSLSocket)
        h = _FakeHandler(connection=fake_ssl)
        self.assertTrue(self.mod._handler_is_https(h))

    def test_security_headers_and_hsts(self):
        self.mod.TRUST_PROXY = True
        self.mod.TRUSTED_PROXIES = {"127.0.0.1"}
        self.mod.HSTS_MAX_AGE = 15552000
        h = _FakeHandler(headers={"X-Forwarded-Proto": "https"})
        self.mod.Handler._send(h, 200, b"ok")
        names = {k.lower(): v for k, v in h.sent}
        self.assertEqual(names.get("x-content-type-options"), "nosniff")
        self.assertEqual(names.get("referrer-policy"), "no-referrer")
        self.assertEqual(names.get("x-frame-options"), "DENY")
        self.assertEqual(names.get("strict-transport-security"),
                         "max-age=15552000")
        plain = _FakeHandler(headers={"X-Forwarded-Proto": "http"})
        self.mod.Handler._send(plain, 200, b"ok")
        self.assertNotIn("Strict-Transport-Security",
                         {k for k, _ in plain.sent})
        self.mod.HSTS_MAX_AGE = 0
        zero = _FakeHandler(headers={"X-Forwarded-Proto": "https"})
        self.mod.Handler._send(zero, 200, b"ok")
        self.assertNotIn("Strict-Transport-Security",
                         {k for k, _ in zero.sent})

    def test_log_redaction_and_errors_do_not_leak_tokens(self):
        tok = "0123456789abcdef0123456789abcdef"
        self.assertNotIn(tok, self.mod._redact_secrets("path /share/" + tok))
        self.assertIn("012345..", self.mod._redact_secrets(tok))
        err = io.StringIO()
        from contextlib import redirect_stderr
        with redirect_stderr(err):
            self.mod.log("created provider=x token=" + tok)
        self.assertNotIn(tok, err.getvalue())
        # error messages carry paths only, not PEM/key contents
        with self.assertRaises(ValueError) as cm:
            self.mod.build_tls_context(self.cert, self.other_key)
        self.assertNotIn("BEGIN PRIVATE KEY", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
