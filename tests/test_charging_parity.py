"""Runs tests/charging-cases.json against the Python engine over HTTP.

services/charging-erlang/test/charging_parity_tests.erl runs the same file against the
Erlang engine. The rules are described in docs/charging/charging-rules.md.
"""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from src.charging import Database  # noqa: E402


class ChargingParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmp.name, "parity.sqlite")
        Database(cls.db_path)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith("CHARGING_")}
        env.update(CHARGING_DB_PATH=cls.db_path, CHARGING_PORT=str(port))
        cls.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "services", "charging-server.py")],
                                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.base + "/health", timeout=1).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("charging-server.py did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=5)
        cls.tmp.cleanup()

    def sql(self, *statements):
        con = sqlite3.connect(self.db_path, timeout=10)
        with con:
            for statement in statements:
                con.execute(*statement)
        con.close()

    def reset(self):
        self.sql(*((f"DELETE FROM {t}",) for t in ("charging_transactions", "charging_reservations", "rated_usage",
                                                    "data_usage_counters", "charging_accounts")))
        Database(self.db_path).seed_default_configurations()

    def step(self, step):
        for account, status in step.get("set_status", {}).items():
            self.sql(("UPDATE charging_accounts SET status = ? WHERE id = ?", (status, account)))
        if "expire_holds" in step:
            self.sql(("UPDATE charging_reservations SET created_at = '2000-01-01T00:00:00'",))
        path = step.get("post") or step.get("get")
        if not path:
            return
        data = json.dumps(step["body"]).encode() if "post" in step else None
        req = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                status, body = resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            with e:
                status, body = e.code, json.loads(e.read())
        self.assertEqual(step["status"], status, (step, body))
        for key, want in step.get("expect", {}).items():
            if isinstance(want, (int, float)):
                self.assertAlmostEqual(want, body.get(key, float("nan")), places=6, msg=(key, step, body))
            else:
                self.assertEqual(want, body.get(key), (key, step, body))

    def test_shared_cases(self):
        with open(os.path.join(ROOT, "tests", "charging-cases.json")) as f:
            cases = json.load(f)
        self.assertGreater(len(cases), 15)
        for case in cases:
            with self.subTest(case["name"]):
                self.reset()
                for step in case["steps"]:
                    self.step(step)


if __name__ == "__main__":
    unittest.main()
