"""Old-data / old-env migration regressions (armbian SB lessons applied)."""
from __future__ import annotations
import importlib.util, json, os, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "share_service.py")


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SRC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class OldEnvTests(unittest.TestCase):
    def test_bad_numeric_env_falls_back_not_crash(self):
        env = dict(os.environ, SHARE_PORT="abc", SHARE_CLEAN_INTERVAL="-5",
                   SHARE_MAX_FILE_MB="99999", SHARE_DESTROY_RETENTION="x")
        out = subprocess.run(
            [sys.executable, "-c",
             "import importlib.util;"
             f"s=importlib.util.spec_from_file_location('m',{SRC!r});"
             "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
             "print(m.PORT,m.CLEAN_INTERVAL,m.MAX_FILE_CONTENT//1048576,"
             "m.DESTROY_RETENTION)"],
            capture_output=True, text=True, env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "9443 300 16 86400")


class OldRecordTests(unittest.TestCase):
    def test_unknown_fields_and_wrong_types_normalized(self):
        m = _load("share_old_record_test")
        with tempfile.TemporaryDirectory() as td:
            m.DATA_DIR = td
            m.SHARES = os.path.join(td, "shares")
            m.LOCK = os.path.join(td, ".share.lock")
            d = os.path.join(m.SHARES, "xray")
            os.makedirs(d)
            token = "a" * 32
            # v-old record: unknown field, string numbers, missing new fields
            with open(os.path.join(d, token + ".json"), "w") as fh:
                json.dump({"token": token, "provider": "xray",
                           "content": "hello", "max_uses": "3",
                           "used_count": None, "future_field": {"x": 1},
                           "enabled": "true"}, fh)
            # duplicate/corrupt neighbours must not break listing
            with open(os.path.join(d, "b" * 32 + ".json"), "w") as fh:
                fh.write("{corrupt")
            with open(os.path.join(d, "c" * 32 + ".json"), "w") as fh:
                json.dump(["not", "a", "dict"], fh)
            recs = m.list_records("xray")
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["max_uses"], 3)
            self.assertEqual(recs[0]["used_count"], 0)
            self.assertTrue(recs[0]["enabled"])
            self.assertEqual(m.effective_state(recs[0], 1), "active")


if __name__ == "__main__":
    unittest.main()
