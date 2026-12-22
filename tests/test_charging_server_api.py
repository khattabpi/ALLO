"""HTTP contract tests for the Python charging fallback (services/charging-server.py).

The server is started as a real process on a free loopback port with
CHARGING_DB_PATH pointing at a throw-away SQLite file that the test seeds from
configs/charging first (as `scripts/rating-engine.py init-db` would).
data/charging.sqlite is never opened.

Run from the repository root:  python3 -m unittest discover -s tests -v
"""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import importlib.util
import urllib.error
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(REPO_ROOT, "services", "charging-server.py")
_TMP = tempfile.mkdtemp(prefix="allo-charging-api-test-")
os.environ["CHARGING_DB_PATH"] = os.path.join(_TMP, "module-default.sqlite")
sys.path.insert(0, REPO_ROOT)

from src.charging import Database  # noqa: E402


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ChargingServerApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_path = os.path.join(_TMP, "api.sqlite")
        Database(cls.db_path).seed_default_configurations()
        cls.port = free_port()
        # No CHARGING_HOST: the tests exercise the default bind address.
        env = {k: v for k, v in os.environ.items()
               if k not in ("CHARGING_HOST", "CHARGING_ALLOW_REMOTE", "CHARGING_ALLOWED_HOSTS")}
        env.update(CHARGING_DB_PATH=cls.db_path, CHARGING_PORT=str(cls.port), PYTHONUNBUFFERED="1")
        cls.log = open(os.path.join(_TMP, "server.log"), "w+")
        cls.proc = subprocess.Popen([sys.executable, SERVER], env=env, stdout=cls.log,
                                    stderr=subprocess.STDOUT, cwd=_TMP)
        cls.base = f"http://127.0.0.1:{cls.port}"
        deadline = time.time() + 15
        while time.time() < deadline:
            if cls.proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.1)
        cls.log.seek(0)
        raise RuntimeError("charging-server.py did not start: " + cls.log.read())

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
            cls.proc.wait()
        cls.log.close()
        shutil.rmtree(_TMP, ignore_errors=True)

    def request(self, method, path, body=None):
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def balance(self, acc):
        return self.request("GET", f"/v1/accounts/{acc}/balance")[1]["balance_available"]

    def raw(self, method, path, headers=None, body=b""):
        """Send a request with exactly these headers (Host included), like a browser would."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in (headers or {}).items():
                conn.putheader(name, value)
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()

    # -- network exposure and cross-site requests -----------------------------

    def test_default_bind_is_loopback(self):
        self.log.flush()
        self.log.seek(0)
        self.assertIn(f"running on http://127.0.0.1:{self.port}", self.log.read())
        if os.path.exists("/proc/net/tcp"):
            with open("/proc/net/tcp") as f:
                rows = [line.split() for line in f.read().splitlines()[1:]]
            listening = {row[1] for row in rows if row[3] == "0A"}
            self.assertIn("0100007F:%04X" % self.port, listening)
            self.assertNotIn("00000000:%04X" % self.port, listening)

    def test_wildcard_bind_refused_without_explicit_opt_in(self):
        port = free_port()
        for host in ("0.0.0.0", "::", "192.0.2.10"):
            env = {k: v for k, v in os.environ.items() if k != "CHARGING_ALLOW_REMOTE"}
            env.update(CHARGING_DB_PATH=self.db_path, CHARGING_PORT=str(port), CHARGING_HOST=host)
            res = subprocess.run([sys.executable, SERVER], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(2, res.returncode, (host, res.stdout, res.stderr))
            self.assertIn("CHARGING_ALLOW_REMOTE=1", res.stderr)
        # The opt-in is honoured (checked without opening a wildcard listener in a test).
        spec = importlib.util.spec_from_file_location("allo_charging_server_bind", SERVER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertIsNone(module.bind_rejection("127.0.0.1", False))
        self.assertIsNone(module.bind_rejection("::1", False))
        self.assertIsNone(module.bind_rejection("localhost", False))
        self.assertIsNotNone(module.bind_rejection("0.0.0.0", False))
        self.assertIsNone(module.bind_rejection("0.0.0.0", True))
        self.assertEqual({"127.0.0.1:8085", "localhost:8085", "[::1]:8085", "charging.lab:8085", "10.0.0.5:9000"},
                         module.allowed_host_headers(8085, "0.0.0.0", "charging.lab, 10.0.0.5:9000"))

    def test_no_cors_headers(self):
        for method, path, extra in (("GET", "/health", {}), ("GET", "/v1/accounts", {}),
                                    ("OPTIONS", "/v1/accounts/acc-ue1/topup",
                                     {"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"})):
            _, headers, _ = self.raw(method, path, {"Host": f"127.0.0.1:{self.port}", **extra})
            self.assertFalse([h for h in headers if h.startswith("access-control-")], (method, path, headers))

    def test_cross_origin_and_form_posts_rejected(self):
        before = self.balance("acc-ue3")
        host = f"127.0.0.1:{self.port}"
        json_body = b'{"amount": 50}'
        cases = [
            ({"Host": host, "Origin": "http://evil.example", "Content-Type": "application/json"}, json_body, 403),
            ({"Host": host, "Origin": "null", "Content-Type": "application/json"}, json_body, 403),
            ({"Host": host, "Origin": "http://evil.example",
              "Content-Type": "application/x-www-form-urlencoded"}, b"amount=50", 403),
            ({"Host": host, "Sec-Fetch-Site": "cross-site", "Content-Type": "application/json"}, json_body, 403),
            ({"Host": host, "Sec-Fetch-Site": "same-site", "Content-Type": "application/json"}, json_body, 403),
            ({"Host": host, "Content-Type": "text/plain"}, json_body, 415),  # browser that omits Origin
            ({"Host": host}, json_body, 415),
        ]
        for headers, body, expected in cases:
            status, _, _ = self.raw("POST", "/v1/accounts/acc-ue3/topup", headers, body)
            self.assertEqual(expected, status, headers)
        self.assertEqual(before, self.balance("acc-ue3"))

    def test_dns_rebinding_host_rejected(self):
        status, _, body = self.raw("GET", "/v1/accounts", {"Host": f"evil.example:{self.port}"})
        self.assertEqual(403, status)
        self.assertNotIn(b"acc-ue1", body)
        status, _, _ = self.raw("POST", "/v1/accounts/acc-ue1/topup",
                                {"Host": f"evil.example:{self.port}", "Content-Type": "application/json"},
                                b'{"amount": 50}')
        self.assertEqual(403, status)
        status, _, _ = self.raw("GET", "/health", {})
        self.assertEqual(403, status)
        status, _, _ = self.raw("GET", "/health", {"Host": f"localhost:{self.port}", "Sec-Fetch-Site": "none"})
        self.assertEqual(200, status)

    def test_server_uses_the_temporary_database(self):
        self.assertTrue(os.path.exists(self.db_path))
        self.assertEqual(4, self.request("GET", "/v1/accounts")[1]["count"])

    def test_health_identifies_python_fallback(self):
        status, body = self.request("GET", "/health")
        self.assertEqual(200, status)
        self.assertEqual("UP", body["status"])
        self.assertEqual("charging-python", body["service"])
        self.assertNotIn("otp_release", body)
        self.assertNotIn("erlang", json.dumps(body).lower())

    def test_invalid_numbers_return_400_not_dropped_connection(self):
        before = self.balance("acc-ue1")
        for payload in ({"amount": "abc"}, {"amount": -1}, {"amount": 0}, {"amount": True},
                        {"amount": [5]}, {"amount": {"x": 1}}):
            status, body = self.request("POST", "/v1/accounts/acc-ue1/topup", payload)
            self.assertEqual(400, status, payload)
            self.assertTrue(body["error"])
        for raw in (b'{"amount": Infinity}', b'{"amount": NaN}', b'{"amount": -Infinity}', b"not json"):
            status, _ = self.request("POST", "/v1/accounts/acc-ue1/topup", raw)
            self.assertEqual(400, status, raw)
        for bad in ("x", -5, "Infinity"):
            status, _ = self.request("POST", "/v1/rating/quote", {"account_id": "acc-ue1", "duration": bad})
            self.assertEqual(400, status, bad)
        status, _ = self.request("POST", "/v1/charging/events",
                                 {"account_id": "acc-ue1", "session_id": "api-bad-1", "duration": "ten"})
        self.assertEqual(400, status)
        status, _ = self.request("POST", "/v1/charging/reserve",
                                 {"account_id": "acc-ue1", "session_id": "api-bad-2", "estimated_amount": "NaN"})
        self.assertEqual(400, status)
        self.assertEqual(before, self.balance("acc-ue1"))

    def test_unknown_account_is_404(self):
        status, _ = self.request("POST", "/v1/accounts/acc-nope/topup", {"amount": 5})
        self.assertEqual(404, status)
        status, _ = self.request("POST", "/v1/charging/events",
                                 {"account_id": "acc-nope", "session_id": "api-c-0", "duration": 10})
        self.assertEqual(404, status)

    def test_topup_reference_id_is_idempotent(self):
        before = self.balance("acc-ue2")
        body = {"amount": 5, "reference_id": "API-VOUCH-1"}
        s1, b1 = self.request("POST", "/v1/accounts/acc-ue2/topup", body)
        s2, b2 = self.request("POST", "/v1/accounts/acc-ue2/topup", body)
        self.assertEqual((200, 200), (s1, s2))
        self.assertFalse(b1["idempotent_replay"])
        self.assertTrue(b2["idempotent_replay"])
        self.assertEqual(b1["transaction_id"], b2["transaction_id"])
        self.assertAlmostEqual(before + 5, self.balance("acc-ue2"), places=4)

    def test_reserve_and_refund_round_trip(self):
        before = self.balance("acc-ue3")
        s, _ = self.request("POST", "/v1/charging/reserve",
                            {"account_id": "acc-ue3", "session_id": "api-res-1", "estimated_amount": 2})
        self.assertEqual(200, s)
        s, _ = self.request("POST", "/v1/charging/reserve",
                            {"account_id": "acc-ue3", "session_id": "api-res-1", "estimated_amount": 2})
        self.assertEqual(409, s)
        s, body = self.request("POST", "/v1/charging/refund", {"account_id": "acc-ue3", "session_id": "api-res-1"})
        self.assertEqual(200, s)
        self.assertEqual("RELEASED", body["status"])
        self.assertEqual(before, self.balance("acc-ue3"))

    def test_charge_event_requires_session_and_duration(self):
        s, body = self.request("POST", "/v1/charging/events", {"account_id": "acc-ue1", "duration": 10})
        self.assertEqual(400, s)
        self.assertIn("session_id", body["message"])
        s, body = self.request("POST", "/v1/charging/events", {"account_id": "acc-ue1", "session_id": "api-c-1"})
        self.assertEqual(400, s)
        self.assertIn("duration", body["message"])
        s, body = self.request("POST", "/v1/charging/events", {"account_id": "acc-ue1", "call_id": "api-c-1b"})
        self.assertEqual(400, s)
        self.assertIn("duration", body["message"])

    def test_charge_event_response_fields_and_existing_on_replay(self):
        before = self.balance("acc-ue1")
        call = {"account_id": "acc-ue1", "call_id": "api-c-2@10.46.0.10", "duration": 10,
                "caller": "sip:ue1@ims.lab", "callee": "sip:ue2@ims.lab"}
        s1, first = self.request("POST", "/v1/charging/events", call)
        s2, replay = self.request("POST", "/v1/charging/events", call)
        self.assertEqual((200, 200), (s1, s2))
        # Fields scripts/test-ims-call.sh reads from the response.
        for key in ("status", "session_id", "account_id", "total_charge", "charged_amount", "tariff_id",
                    "destination_type", "available_balance", "consumed_balance", "currency",
                    "transaction_id", "explanation"):
            self.assertIn(key, first, key)
        self.assertEqual("CHARGED", first["status"])
        self.assertEqual("api-c-2@10.46.0.10", first["session_id"])
        self.assertEqual(0.25, first["total_charge"])
        self.assertEqual("tariff-domestic-voice", first["tariff_id"])
        self.assertTrue(first["explanation"])
        self.assertAlmostEqual(before - 0.25, first["available_balance"], places=4)
        self.assertEqual("EXISTING", replay["status"])
        self.assertEqual(first["transaction_id"], replay["transaction_id"])
        self.assertEqual(first["total_charge"], replay["total_charge"])
        self.assertAlmostEqual(before - 0.25, self.balance("acc-ue1"), places=4)
        s, report = self.request("GET", "/v1/reconciliation")
        self.assertEqual("PASS", report["status"], report["anomalies"])

    def test_quote_classifies_roaming_subscriber(self):
        s, body = self.request("POST", "/v1/rating/quote",
                               {"account_id": "acc-ue3", "destination": "domestic", "duration": 10})
        self.assertEqual(200, s)
        self.assertEqual("roaming_vplmn", body["destination_type"])
        self.assertEqual("tariff-premium-roaming-voice", body["tariff_id"])
        self.assertEqual(0.5, body["total_charge"])


if __name__ == "__main__":
    unittest.main()
