"""Security and data-accuracy tests for the Control Center backend
(services/telecom-gui/server.py).

The GUI is started as a real process on a free loopback port. A fake ``sudo``
(plus fake ``kubectl`` and ``pgrep``) sits first in its PATH: it only records
its argument vector, its standard input and whether ALLO_SUDO_PASSWORD leaked
into its environment, then exits; nothing is ever executed with privileges.
The charging API and Prometheus are small in-process stub servers; Alertmanager
points at a closed port. No real credential is used: the password test uses a
dummy string and the fake sudo.

Run from the repository root:  python3 -m unittest discover -s tests -v
"""
import http.client
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUI_SERVER = os.path.join(REPO_ROOT, "services", "telecom-gui", "server.py")
CALL_SCRIPT = os.path.join(REPO_ROOT, "scripts", "test-ims-call.sh")
DUMMY_SUDO_SECRET = "dummy-not-a-real-password"  # only ever seen by the fake sudo

FAKE_SUDO = r'''#!{python}
import json, os, sys
stdin = "" if sys.stdin is None or sys.stdin.closed else sys.stdin.read()
with open({log!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "stdin": stdin,
                        "password_in_env": "ALLO_SUDO_PASSWORD" in os.environ}}) + "\n")
sys.exit(1)
'''
FAKE_FAIL = "#!/bin/sh\nexit 1\n"


def read_text(path):
    with open(path) as f:
        return f.read()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def closed_port_url():
    return f"http://127.0.0.1:{free_port()}"


class StubCharging(BaseHTTPRequestHandler):
    """Charging API stub. Reconciliation FAILs with HTTP 500, as the Erlang service does."""

    health_status = 200
    health_body = {"status": "UP", "service": "charging-erlang"}
    posts = []  # every POST forwarded by the GUI to the charging API

    def do_GET(self):
        routes = {
            "/health": (self.health_status, self.health_body),
            "/v1/accounts": (200, {"accounts": [], "count": 0}),
            "/v1/reconciliation": (500, {"status": "FAIL", "anomalies_count": 2,
                                         "anomalies": ["Equity variance on acc-ue1", "Duplicate charge"]}),
        }
        status, body = routes.get(self.path, (404, {"error": True}))
        self.reply(status, body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).last_post = (self.path, body)
        type(self).posts.append((self.path, body))
        self.reply(200, {"echo": body, "tariff_id": "stub", "total_charge": 0.0})

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class StubPrometheus(BaseHTTPRequestHandler):
    """Prometheus stub: three NF series, all up, and no other data."""

    def do_GET(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("query", [""])[0]
        result = []
        if query == "open5gs_5gc_nf_status":
            result = [{"metric": {"nf_name": n}, "value": [0, "1"]} for n in ("amf", "smf", "upf")]
        data = json.dumps({"status": "success", "data": {"resultType": "vector", "result": result}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def start_stub(handler):
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class GuiProcess:
    """A GUI server process with a fake sudo/kubectl/pgrep first in PATH."""

    def __init__(self, workdir, name, env_overrides):
        self.bin = os.path.join(workdir, name + "-bin")
        os.makedirs(self.bin)
        self.sudo_log = os.path.join(workdir, name + "-sudo.log")
        self.out = open(os.path.join(workdir, name + "-gui.log"), "w+")
        with open(os.path.join(self.bin, "sudo"), "w") as f:
            f.write(FAKE_SUDO.format(python=sys.executable, log=self.sudo_log))
        for tool in ("kubectl", "pgrep"):
            with open(os.path.join(self.bin, tool), "w") as f:
                f.write(FAKE_FAIL)
        for tool in ("sudo", "kubectl", "pgrep"):
            os.chmod(os.path.join(self.bin, tool), 0o755)
        self.port = free_port()
        env = {k: v for k, v in os.environ.items() if k not in ("GUI_HOST", "ALLO_SUDO_PASSWORD")}
        env.update({"GUI_PORT": str(self.port), "PATH": self.bin + os.pathsep + env.get("PATH", ""),
                    "PYTHONUNBUFFERED": "1"})
        env.update(env_overrides)
        self.proc = subprocess.Popen([sys.executable, GUI_SERVER], env=env, stdout=self.out,
                                     stderr=subprocess.STDOUT, cwd=workdir)
        self.base = f"http://127.0.0.1:{self.port}"
        deadline = time.time() + 15
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("GUI exited: " + self.log())
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("GUI did not start: " + self.log())

    def log(self):
        self.out.flush()
        self.out.seek(0)
        return self.out.read()

    def sudo_calls(self):
        if not os.path.exists(self.sudo_log):
            return []
        with open(self.sudo_log) as f:
            return [json.loads(line) for line in f if line.strip()]

    def clear_sudo_log(self):
        if os.path.exists(self.sudo_log):
            os.unlink(self.sudo_log)

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.out.close()

    def csrf_token(self):
        if not getattr(self, "_token", None):
            with urllib.request.urlopen(self.base + "/api/csrf-token", timeout=10) as resp:
                self._token = json.loads(resp.read())["csrf_token"]
        return self._token

    def request(self, method, path, body=None, token=True):
        """A legitimate client request (like curl or the page's own JS): CSRF token, no Origin."""
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        if token and method == "POST":
            headers["X-CSRF-Token"] = self.csrf_token()
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def raw(self, method, path, headers=None, body=b""):
        """Send exactly these headers (Host included), as a browser or attacker page would."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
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

    def raw_get(self, raw_path):
        """GET with the path sent byte-for-byte (no client-side normalisation)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("GET", raw_path, skip_accept_encoding=True)
            conn.endheaders()
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()


@unittest.skipIf(os.geteuid() == 0, "as root the GUI runs the lab scripts directly instead of via sudo")
class GuiServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="allo-gui-test-")
        cls.charging = start_stub(StubCharging)
        cls.prometheus = start_stub(StubPrometheus)
        charging_url = f"http://127.0.0.1:{cls.charging.server_address[1]}"
        # 1. Prometheus and Alertmanager unreachable, no sudo password, GUI_HOST unset.
        cls.offline = GuiProcess(cls.tmp, "offline", {
            "CHARGING_URL": charging_url, "PROMETHEUS_URL": closed_port_url(),
            "ALERTMANAGER_URL": closed_port_url()})
        # 2. Prometheus reachable (all reported NFs up) and ALLO_SUDO_PASSWORD set.
        cls.online = GuiProcess(cls.tmp, "online", {
            "CHARGING_URL": charging_url,
            "PROMETHEUS_URL": f"http://127.0.0.1:{cls.prometheus.server_address[1]}",
            "ALERTMANAGER_URL": closed_port_url(), "ALLO_SUDO_PASSWORD": DUMMY_SUDO_SECRET})

    @classmethod
    def tearDownClass(cls):
        for gui in (cls.offline, cls.online):
            gui.stop()
        for server in (cls.charging, cls.prometheus):
            server.shutdown()
            server.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.offline.clear_sudo_log()
        self.online.clear_sudo_log()
        StubCharging.posts.clear()
        StubCharging.health_status, StubCharging.health_body = 200, {"status": "UP", "service": "charging-erlang"}

    # -- CSRF / cross-origin protection ---------------------------------------
    # Each attack is sent as raw HTTP with the exact headers a browser attaches
    # when a page on another origin submits a form or calls fetch().

    STATE_CHANGING = ["/api/actions/start-call", "/api/actions/trigger-call", "/api/actions/topup",
                      "/api/actions/recharge", "/api/actions/quote", "/api/actions/reconcile",
                      "/api/actions/measure-kpis", "/api/actions/does-not-exist"]
    ATTACKER = "http://evil.example"

    def post_paths(self):
        # hangup-call writes /tmp/active_call_status.json if it ever ran; include it
        # only when that file does not exist, so a live lab call is never affected.
        status_file = "/tmp/active_call_status.json"
        return self.STATE_CHANGING + ([] if os.path.exists(status_file) else ["/api/actions/hangup-call"])

    def assert_nothing_happened(self, gui, marker=None):
        self.assertEqual([], gui.sudo_calls(), "no privileged command may run")
        self.assertEqual([], StubCharging.posts, "no request may reach the charging API")
        if marker:
            self.assertFalse(os.path.exists(marker))

    def test_cross_site_form_and_fetch_posts_rejected(self):
        gui = self.online
        host = f"127.0.0.1:{gui.port}"
        marker = os.path.join(self.tmp, "csrf-pwned")
        form = f"caller=1&callee=2&duration=5%3B+touch+{marker}&account_id=acc-ue1&amount=1000".encode()
        json_body = json.dumps({"caller": "1", "callee": "3", "duration": 5,
                                "account_id": "acc-ue1", "amount": 1000}).encode()
        attacks = {
            "html form": ({"Host": host, "Origin": self.ATTACKER, "Sec-Fetch-Site": "cross-site",
                           "Content-Type": "application/x-www-form-urlencoded",
                           "Referer": self.ATTACKER + "/page"}, form),
            "fetch no-cors text/plain": ({"Host": host, "Origin": self.ATTACKER, "Sec-Fetch-Site": "cross-site",
                                          "Content-Type": "text/plain;charset=UTF-8"}, json_body),
            "multipart form": ({"Host": host, "Origin": self.ATTACKER,
                                "Content-Type": "multipart/form-data; boundary=x"}, b"--x--"),
            "sandboxed iframe (Origin: null)": ({"Host": host, "Origin": "null",
                                                 "Content-Type": "text/plain"}, json_body),
            "old browser, no Origin, no token": ({"Host": host, "Content-Type": "text/plain"}, json_body),
            "body-less form POST": ({"Host": host, "Origin": self.ATTACKER, "Sec-Fetch-Site": "cross-site"}, b""),
            "same-site subdomain": ({"Host": host, "Origin": "http://lab.127.0.0.1.nip.io",
                                     "Sec-Fetch-Site": "same-site", "Content-Type": "text/plain"}, json_body),
        }
        for name, (headers, body) in attacks.items():
            for path in self.post_paths():
                status, _, raw = gui.raw("POST", path, headers, body)
                self.assertEqual(403, status, (name, path, raw))
        self.assert_nothing_happened(gui, marker)

    def test_each_check_holds_even_with_a_valid_token(self):
        # The token alone is not trusted: Origin / Referer / Sec-Fetch-Site / Host
        # and Content-Type are enforced independently.
        gui = self.online
        host = f"127.0.0.1:{gui.port}"
        token = gui.csrf_token()
        body = json.dumps({"account_id": "acc-ue1", "amount": 5}).encode()
        cases = [
            ({"Host": host, "X-CSRF-Token": token, "Origin": self.ATTACKER,
              "Content-Type": "application/json"}, 403, "origin_not_allowed"),
            ({"Host": host, "X-CSRF-Token": token, "Origin": f"http://localhost:{gui.port}",
              "Content-Type": "application/json"}, 403, "origin_not_allowed"),
            ({"Host": host, "X-CSRF-Token": token, "Sec-Fetch-Site": "cross-site",
              "Content-Type": "application/json"}, 403, "cross_site_request"),
            ({"Host": host, "X-CSRF-Token": token, "Referer": self.ATTACKER + "/x",
              "Content-Type": "application/json"}, 403, "referer_not_allowed"),
            ({"Host": f"evil.example:{gui.port}", "X-CSRF-Token": token, "Origin": f"http://evil.example:{gui.port}",
              "Content-Type": "application/json"}, 403, "host_not_allowed"),
            ({"Host": host, "X-CSRF-Token": token, "Origin": f"http://{host}",
              "Content-Type": "text/plain"}, 415, "unsupported_media_type"),
            ({"Host": host, "X-CSRF-Token": token, "Content-Type": "application/x-www-form-urlencoded"},
             415, "unsupported_media_type"),
            ({"Host": host, "X-CSRF-Token": token[:-1] + ("A" if token[-1] != "A" else "B"),
              "Content-Type": "application/json"}, 403, "csrf_token_invalid"),
            ({"Host": host, "X-CSRF-Token": self.offline.csrf_token(),
              "Content-Type": "application/json"}, 403, "csrf_token_invalid"),
            ({"Host": host, "Content-Type": "application/json"}, 403, "csrf_token_invalid"),
        ]
        for headers, expected, code in cases:
            status, _, raw = gui.raw("POST", "/api/actions/topup", headers, body)
            self.assertEqual(expected, status, headers)
            self.assertEqual(code, json.loads(raw)["code"], headers)
        self.assert_nothing_happened(gui)

    def test_dns_rebinding_cannot_read_token_or_data(self):
        gui = self.online
        rebound = {"Host": f"evil.example:{gui.port}"}
        for path in ("/api/csrf-token", "/api/overview", "/api/charging/accounts", "/", "/js/app.js"):
            status, _, raw = gui.raw("GET", path, rebound)
            self.assertEqual(403, status, path)
            self.assertNotIn(gui.csrf_token().encode(), raw)
        status, _, _ = gui.raw("GET", "/api/csrf-token", {})  # no Host header at all
        self.assertEqual(403, status)

    def test_same_origin_browser_request_is_accepted(self):
        gui = self.online
        host = f"127.0.0.1:{gui.port}"
        headers = {"Host": host, "Origin": f"http://{host}", "Sec-Fetch-Site": "same-origin",
                   "Referer": f"http://{host}/", "X-CSRF-Token": gui.csrf_token(),
                   "Content-Type": "application/json"}
        body = json.dumps({"account_id": "acc-ue1", "service_type": "voice", "duration": 60}).encode()
        status, _, raw = gui.raw("POST", "/api/actions/quote", headers, body)
        self.assertEqual(200, status, raw)
        self.assertEqual("/v1/rating/quote", StubCharging.posts[-1][0])
        # Body-less POST from the page (Reconcile button): no Content-Type needed.
        no_body = {k: v for k, v in headers.items() if k != "Content-Type"}
        status, _, _ = gui.raw("POST", "/api/actions/reconcile", no_body)
        self.assertEqual(200, status)
        # The page can also be opened as localhost.
        local = f"localhost:{gui.port}"
        status, _, _ = gui.raw("POST", "/api/actions/quote", {**headers, "Host": local, "Origin": f"http://{local}",
                                                             "Referer": f"http://{local}/"}, body)
        self.assertEqual(200, status)

    def test_page_receives_token_and_cannot_be_framed(self):
        gui = self.online
        status, headers, html = gui.raw("GET", "/", {"Host": f"127.0.0.1:{gui.port}"})
        self.assertEqual(200, status)
        self.assertIn(f'<meta name="allo-csrf-token" content="{gui.csrf_token()}">'.encode(), html)
        self.assertEqual("DENY", headers["x-frame-options"])
        self.assertIn("frame-ancestors 'none'", headers["content-security-policy"])
        self.assertNotEqual(self.offline.csrf_token(), self.online.csrf_token(), "token is per server process")
        # A cross-site top-level navigation (a link from another site) still opens the page.
        status, _, _ = gui.raw("GET", "/", {"Host": f"127.0.0.1:{gui.port}", "Sec-Fetch-Site": "cross-site"})
        self.assertEqual(200, status)
        app_js = read_text(os.path.join(REPO_ROOT, "services", "telecom-gui", "static", "js", "app.js"))
        self.assertEqual(6, app_js.count('app.csrfFetch("/api/actions/'))
        self.assertNotRegex(app_js, r'await fetch\("/api/actions/(start-call|trigger-call|hangup-call|recharge|quote|reconcile)"')

    def test_wildcard_bind_refused_without_explicit_opt_in(self):
        for host in ("0.0.0.0", "::", "192.0.2.10"):
            env = {k: v for k, v in os.environ.items() if k not in ("GUI_ALLOW_REMOTE", "ALLO_SUDO_PASSWORD")}
            env.update(GUI_HOST=host, GUI_PORT=str(free_port()), CHARGING_URL=closed_port_url(),
                       PROMETHEUS_URL=closed_port_url(), ALERTMANAGER_URL=closed_port_url())
            res = subprocess.run([sys.executable, GUI_SERVER], env=env, capture_output=True, text=True,
                                 timeout=30, cwd=self.tmp)
            self.assertEqual(2, res.returncode, (host, res.stdout, res.stderr))
            self.assertIn("GUI_ALLOW_REMOTE=1", res.stderr)
            self.assertNotIn("listening on", res.stdout)

    # -- command injection -------------------------------------------------

    def test_injection_payloads_rejected_and_never_executed(self):
        marker = os.path.join(self.tmp, "pwned")
        payloads = [
            ("/api/actions/start-call", {"caller": "1", "callee": "2", "duration": f"5; touch {marker}"}),
            ("/api/actions/start-call", {"caller": "1;id", "callee": "2"}),
            ("/api/actions/start-call", {"caller": "1", "callee": f"2 $(touch {marker})"}),
            ("/api/actions/start-call", {"caller": "1", "callee": "1"}),
            ("/api/actions/start-call", {"caller": "1", "callee": "2", "duration": "99999"}),
            ("/api/actions/trigger-call", {"caller": "1", "callee": "2", "duration": f"5; touch {marker}"}),
            ("/api/actions/trigger-call", {"caller": "1;id", "callee": "2"}),
            ("/api/actions/trigger-call", {"caller": "1 && id", "callee": "3"}),
            ("/api/actions/trigger-call", {"caller": "2", "callee": "2", "scenario": "domestic"}),
            ("/api/actions/trigger-call", {"caller": "1", "callee": "3", "duration": "-4"}),
            ("/api/actions/trigger-call", {"caller": "1", "callee": "3", "duration": "manual"}),
        ]
        for gui in (self.offline, self.online):
            for path, body in payloads:
                status, _, raw = gui.request("POST", path, body)
                self.assertEqual(400, status, (path, body, raw))
            self.assertEqual([], gui.sudo_calls(), "no privileged command may run for rejected input")
        self.assertFalse(os.path.exists(marker))

    def test_valid_trigger_call_runs_fixed_argv_with_sudo_n(self):
        status, _, raw = self.offline.request("POST", "/api/actions/trigger-call",
                                              {"caller": "ue1", "callee": "ue3", "duration": 4})
        self.assertEqual(200, status, raw)
        self.assertFalse(json.loads(raw)["success"])  # the fake sudo exits 1
        calls = self.offline.sudo_calls()
        self.assertEqual(1, len(calls), calls)
        self.assertEqual(["-n", "--", "bash", CALL_SCRIPT, "1", "3", "4"], calls[0]["argv"])
        self.assertEqual("", calls[0]["stdin"])

    # start-call / hangup-call are not exercised end-to-end here: they read and
    # write /tmp/stop_ims_call.flag and /tmp/active_call_status.json, which a
    # live lab call uses. Their argv construction is covered in GuiHelperTests.

    def test_password_goes_to_sudo_stdin_never_argv_or_env(self):
        status, _, raw = self.online.request("POST", "/api/actions/trigger-call",
                                             {"caller": "2", "callee": "1", "duration": "2.5"})
        self.assertEqual(200, status, raw)
        calls = self.online.sudo_calls()
        self.assertEqual(1, len(calls), calls)
        self.assertEqual(["-S", "-p", "", "--", "bash", CALL_SCRIPT, "2", "1", "2.5"], calls[0]["argv"])
        self.assertEqual(DUMMY_SUDO_SECRET + "\n", calls[0]["stdin"])
        self.assertFalse(calls[0]["password_in_env"], "ALLO_SUDO_PASSWORD must not reach child processes")
        self.assertNotIn(DUMMY_SUDO_SECRET, self.online.log())

    def test_hardcoded_password_is_gone(self):
        src = read_text(GUI_SERVER)
        self.assertNotIn("12345", src)
        self.assertNotIn("sudo -S bash", src)
        self.assertNotIn("| sudo", src)

    # -- network exposure ---------------------------------------------------

    def test_default_bind_is_loopback(self):
        self.assertIn(f"listening on: http://127.0.0.1:{self.offline.port}", self.offline.log())
        if os.path.exists("/proc/net/tcp"):
            listening = [l.split() for l in read_text("/proc/net/tcp").splitlines()[1:]]
            local = {row[1] for row in listening if row[3] == "0A"}  # 0A = LISTEN
            self.assertIn("0100007F:%04X" % self.offline.port, local)
            self.assertNotIn("00000000:%04X" % self.offline.port, local)
        run_gui = read_text(os.path.join(REPO_ROOT, "scripts", "run-gui.sh"))
        self.assertIn('HOST="${GUI_HOST:-127.0.0.1}"', run_gui)

    def test_no_wildcard_cors(self):
        for method, path in (("GET", "/api/system/health"), ("OPTIONS", "/api/actions/topup"), ("GET", "/")):
            _, headers, _ = self.offline.request(method, path)
            self.assertNotIn("access-control-allow-origin", {k.lower() for k in headers})

    # -- truthful status reporting ------------------------------------------

    def test_reconciliation_fail_body_is_surfaced(self):
        status, _, raw = self.offline.request("GET", "/api/charging/reconciliation")
        body = json.loads(raw)
        self.assertEqual("FAIL", body["status"])
        self.assertEqual(2, body["anomalies_count"])
        self.assertNotIn("_offline", body)
        _, _, raw = self.offline.request("POST", "/api/actions/reconcile")
        self.assertEqual(2, json.loads(raw)["anomalies_count"])
        overview = json.loads(self.offline.request("GET", "/api/overview")[2])
        self.assertEqual("FAIL", overview["revenue"]["reconciliation_status"])
        self.assertEqual(2, overview["revenue"]["anomalies_count"])

    def test_no_fabricated_values_when_prometheus_unreachable(self):
        overview = json.loads(self.offline.request("GET", "/api/overview")[2])
        for key in ("mos_score", "mos_rating", "jitter_ms", "cssr_percent", "pdd_ms", "packet_loss_percent"):
            self.assertIsNone(overview["qoe_kpis"][key], key)
        self.assertEqual("UNKNOWN", overview["core_5g"]["status"])
        self.assertIsNone(overview["core_5g"]["active_nfs_count"])
        self.assertIsNone(overview["core_5g"]["total_nfs_count"])
        self.assertEqual("UNKNOWN", overview["ims"]["status"])
        self.assertIsNone(overview["subscribers"]["online"])
        self.assertIsNone(overview["alerts"]["active_firing"])
        self.assertEqual("DEGRADED", overview["status"])
        topology = json.loads(self.offline.request("GET", "/api/network/topology")[2])
        self.assertEqual({"UNKNOWN"}, {nf["status"] for nf in topology["core_5g"]})
        self.assertEqual({"UNKNOWN"}, {e["status"] for e in topology["ims"]})

    def test_core_status_computed_from_returned_series(self):
        overview = json.loads(self.online.request("GET", "/api/overview")[2])
        self.assertEqual("UP", overview["core_5g"]["status"])
        self.assertEqual(3, overview["core_5g"]["active_nfs_count"])
        self.assertEqual(3, overview["core_5g"]["total_nfs_count"])
        self.assertEqual("OPERATIONAL", overview["status"])
        self.assertIn('"status": "OPERATIONAL"', self.online.request("GET", "/api/overview")[2].decode())
        self.assertIsNone(overview["qoe_kpis"]["mos_score"])
        topology = json.loads(self.online.request("GET", "/api/network/topology")[2])
        states = {nf["nf"]: nf["status"] for nf in topology["core_5g"]}
        self.assertEqual("UP", states["AMF (Home)"])
        self.assertEqual("UNKNOWN", states["NRF"])  # not in the returned series

    def test_health_is_up_only_when_body_says_up(self):
        self.assertIn('"erlang_charging": "UP"', self.offline.request("GET", "/api/system/health")[2].decode())
        StubCharging.health_status, StubCharging.health_body = 503, {"status": "DOWN", "service": "charging-erlang"}
        health = json.loads(self.offline.request("GET", "/api/system/health")[2])
        self.assertEqual("DOWN", health["erlang_charging"])
        overview = json.loads(self.online.request("GET", "/api/overview")[2])
        self.assertEqual("DEGRADED", overview["status"])

    # -- static files and proxying ------------------------------------------

    def test_static_path_traversal_blocked(self):
        for raw_path in ("/../server.py", "/js/../../server.py", "/../../../../../../etc/passwd",
                         "/..%2fserver.py", "//etc/passwd"):
            status, headers, body = self.offline.raw_get(raw_path)
            self.assertNotIn(b"ThreadedHTTPServer", body, raw_path)
            self.assertNotIn(b"root:x:0:0", body, raw_path)
            self.assertIn(status, (200, 404), raw_path)
        status, headers, _ = self.offline.raw_get("/js/app.js")
        self.assertEqual(200, status)
        self.assertEqual("application/javascript", headers.get("Content-Type"))

    def test_quote_validation_and_dnn_passthrough(self):
        for bad in ("abc", -5, "nan", True):
            status, _, _ = self.offline.request("POST", "/api/actions/quote", {"account_id": "acc-ue1", "duration": bad})
            self.assertEqual(400, status, bad)
        status, _, _ = self.offline.request("POST", "/api/actions/quote",
                                            {"account_id": "acc-ue1", "service_type": "data",
                                             "duration": 1048576, "dnn": "internet"})
        self.assertEqual(200, status)
        path, body = StubCharging.last_post
        self.assertEqual("/v1/rating/quote", path)
        self.assertEqual("internet", body["dnn"])
        self.assertEqual(1048576.0, body["duration"])

    def test_body_that_is_not_a_json_object_is_rejected(self):
        gui = self.offline
        headers = {"Host": f"127.0.0.1:{gui.port}", "Origin": f"http://127.0.0.1:{gui.port}",
                   "X-CSRF-Token": gui.csrf_token(), "Content-Type": "application/json"}
        for path in ("start-call", "trigger-call", "recharge", "quote"):
            for body in (b'[]', b'["1", "2"]', b'"x"', b'7', b'null', b'{broken'):
                status, _, reply = gui.raw("POST", f"/api/actions/{path}", headers, body)
                self.assertEqual(400, status, (path, body, reply))
                self.assertIn(b"must be a JSON object", reply)
        self.assert_nothing_happened(gui)

    def test_topup_quotes_account_id_and_checks_currency(self):
        status, _, _ = self.offline.request("POST", "/api/actions/topup",
                                            {"account_id": "acc-ue1", "amount": 5, "currency": ["LAB"]})
        self.assertEqual(400, status)
        status, _, _ = self.offline.request("POST", "/api/actions/topup",
                                            {"account_id": "acc-ue1", "amount": "Infinity"})
        self.assertEqual(400, status)
        status, _, _ = self.offline.request("POST", "/api/actions/topup",
                                            {"account_id": "../../v1/fault/simulate?x=", "amount": 5,
                                             "reference_id": "ref-1"})
        self.assertEqual(200, status)
        path, body = StubCharging.last_post
        self.assertEqual("/v1/accounts/..%2F..%2Fv1%2Ffault%2Fsimulate%3Fx%3D/topup", path)
        self.assertEqual("ref-1", body["reference_id"])


class CallControlTests(unittest.TestCase):
    """Hang-up and call status, with a shell command in place of the running call."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("allo_gui_server_calls", GUI_SERVER)
        self.gui = importlib.util.module_from_spec(spec)
        with unittest.mock.patch.dict(os.environ):
            spec.loader.exec_module(self.gui)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.gui.CALL_STATUS_FILE = os.path.join(tmp.name, "status.json")
        self.gui.HANGUP_TIMEOUT = 0.5
        self.gui.http_get_json = lambda *a, **k: {}
        self.privileged = []
        self.gui.run_privileged = lambda argv, timeout: self.privileged.append(argv)
        self.handler = self.gui.TelecomApiHandler.__new__(self.gui.TelecomApiHandler)
        self.replies = []
        self.handler.reply_json = lambda data, status=200: self.replies.append(data)

    def call(self, command):
        self.gui.ACTIVE_CALL_PROCESS = process = subprocess.Popen(
            ["bash", "-c", command], stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def hang_up(self):
        self.handler.handle_action_hangup_call()
        return self.replies[-1]

    def test_hangup_reports_the_result_of_the_call(self):
        self.call("echo PASSED")
        self.assertTrue(self.hang_up()["success"])
        self.call("echo 'one-way audio'; exit 1")
        reply = self.hang_up()
        self.assertFalse(reply["success"])
        self.assertIn("one-way audio", reply["raw_output"])

    def test_hangup_without_a_call_or_with_a_stuck_one_is_not_a_success(self):
        self.gui.ACTIVE_CALL_PROCESS = None
        self.assertEqual((False, "No call was running"), (self.hang_up()["success"], self.replies[-1]["message"]))
        self.call("exec sleep 30")
        self.assertFalse(self.hang_up()["success"])
        self.assertIn(["pkill", "-9", "-f", "run_caller.py"], self.privileged)

    def test_status_poll_keeps_the_result_of_a_call_that_failed_early(self):
        self.call("echo '404 Not Found'; exit 1").wait()
        self.handler.handle_action_call_status()
        self.assertFalse(self.replies[-1]["active"])
        self.assertIn("404 Not Found", self.hang_up()["raw_output"])

    def test_call_list_shows_the_charge_of_both_legs(self):
        charge = lambda tx, account, ref, amount, kind="CHARGE": {
            "transaction_id": tx, "account_id": account, "reference_id": ref, "amount": amount, "transaction_type": kind}
        ledger = {"acc-ue1": [charge("t1", "acc-ue1", "c1", -0.07), charge("t0", "acc-ue1", "c1", -5, "RESERVE")],
                  "acc-ue3": [charge("t2", "acc-ue3", "c1#terminating", -0.1)]}
        self.gui.get_kamailio_cdrs = lambda limit: [{"id": 1, "callid": "c1", "caller": "ue1", "callee": "ue3"},
                                                    {"id": 2, "callid": "c2", "caller": "ue1", "callee": "ue2"}]
        self.gui.http_get_json = lambda url, timeout: (
            {"transactions": ledger[url.split("/")[-2]]} if url.endswith("/transactions")
            else {"accounts": [{"account_id": a} for a in ledger]})
        self.handler.handle_api_calls()
        first, second = [c["charging"] for c in self.replies[-1]["calls"]]
        self.assertEqual((0.17, "t1, t2", "acc-ue1, acc-ue3"),
                         (first["charged_amount"], first["transaction_id"], first["account_id"]))
        self.assertEqual((0, "RECORDED"), (second["charged_amount"], second["status"]))


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class PageScriptTests(unittest.TestCase):
    """app.js run by node on data with the field names of the API."""

    DATA = {
        "overview": {"core_5g": {"nfs_online": ["amf", "v_smf"]}},
        "calls": [{"id": 7, "call_id": "call-77@x", "caller": "ue1", "callee": "ue3", "call_type": "Vo5G-SIP",
                   "sip_code": 200, "sip_reason": "OK", "duration_seconds": 5}],
        "tariffs": [{"tariff_id": "tariff-standard-voice", "rate_plan_id": "plan-standard", "service_type": "voice",
                     "destination_type": "domestic", "dnn": None, "unit_rate": 0.05, "unit_size": 60}],
        "transactions": [{"transaction_id": "tx-abc", "account_id": "acc-ue1", "transaction_type": "TOPUP",
                          "amount": 25, "reference_id": "ref-9", "description": None}],
    }

    def run_js(self, expression):
        script = ("const vm = require('vm'), fs = require('fs');"
                  "const context = vm.createContext({document: {addEventListener() {}}, window: {}, console, visualizer: {}});"
                  "vm.runInContext(fs.readFileSync(process.argv[1], 'utf8') + ';globalThis.app = app;', context);"
                  "context.data = JSON.parse(process.argv[2]);"
                  "vm.runInContext('Object.assign(app.data, data)', context);"
                  "console.log(JSON.stringify(vm.runInContext(process.argv[3], context)));")
        app_js = os.path.join(REPO_ROOT, "services", "telecom-gui", "static", "js", "app.js")
        out = subprocess.run(["node", "-e", script, app_js, json.dumps(self.DATA), expression],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual("", out.stderr)
        return json.loads(out.stdout)

    def test_search_finds_every_kind_of_record(self):
        for query, title in (("smf", "V_SMF"), ("call-77", "CDR #7: ue1 → ue3"), ("plan-standard", "tariff-standard-voice"),
                             ("ref-9", "TOPUP: tx-abc"), ("topup", "TOPUP: tx-abc")):
            results = self.run_js(f"app._globalSearch({query!r})")
            self.assertEqual([title], [r["title"] for r in results], query)
            self.assertNotIn("undefined", json.dumps(results))

    def test_revenue_table_shows_the_transaction_type(self):
        self.assertIn("<td>TOPUP</td>", self.run_js("app.revenueRows().html"))


class GuiHelperTests(unittest.TestCase):
    """Pure helper functions, imported without starting a server."""

    @classmethod
    def setUpClass(cls):
        saved = os.environ.get("ALLO_SUDO_PASSWORD")
        spec = importlib.util.spec_from_file_location("allo_gui_server_helpers", GUI_SERVER)
        cls.gui = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.gui)
        if saved is not None:
            os.environ["ALLO_SUDO_PASSWORD"] = saved

    def test_ue_and_duration_validation(self):
        self.assertEqual("1", self.gui.normalize_ue("ue1"))
        self.assertEqual("3", self.gui.normalize_ue("UE-3"))
        self.assertEqual("2", self.gui.normalize_ue(2))
        for bad in ("4", "1;id", "1 $(id)", "", None, True, "ue12"):
            self.assertIsNone(self.gui.normalize_ue(bad), bad)
        self.assertEqual("10", self.gui.parse_call_duration(10, allow_manual=False))
        self.assertEqual("2.5", self.gui.parse_call_duration("2.5", allow_manual=False))
        self.assertEqual("3600", self.gui.parse_call_duration(3600, allow_manual=False))
        self.assertEqual("manual", self.gui.parse_call_duration("manual", allow_manual=True))
        self.assertIsNone(self.gui.parse_call_duration(None, allow_manual=False))
        for bad in ("5; touch /tmp/x", "$(id)", "nan", "inf", "-1", "0", "3600.5", True):
            with self.assertRaises(ValueError, msg=bad):
                self.gui.parse_call_duration(bad, allow_manual=False)
        with self.assertRaises(ValueError):
            self.gui.parse_call_duration("manual", allow_manual=False)

    def test_privileged_helpers_build_argv_and_feed_password_on_stdin(self):
        calls = []

        def record(argv, *args, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        real_subprocess, real_password = self.gui.subprocess, self.gui.SUDO_PASSWORD
        self.gui.subprocess = type("FakeSubprocess", (), {
            "run": staticmethod(record), "DEVNULL": subprocess.DEVNULL, "PIPE": subprocess.PIPE,
            "STDOUT": subprocess.STDOUT})
        try:
            self.gui.SUDO_PASSWORD = None
            self.gui.run_privileged(["pkill", "-9", "-f", "run_callee.py"], timeout=1)
            self.gui.SUDO_PASSWORD = DUMMY_SUDO_SECRET
            self.gui.run_privileged(["touch", "/tmp/stop_ims_call.flag"], timeout=1)
        finally:
            self.gui.subprocess, self.gui.SUDO_PASSWORD = real_subprocess, real_password
        if os.geteuid() == 0:
            self.assertEqual(["pkill", "-9", "-f", "run_callee.py"], calls[0][0])
            return
        (argv1, kw1), (argv2, kw2) = calls
        self.assertEqual(["sudo", "-n", "--", "pkill", "-9", "-f", "run_callee.py"], argv1)
        self.assertEqual(subprocess.DEVNULL, kw1["stdin"])
        self.assertNotIn("shell", kw1)
        self.assertEqual(["sudo", "-S", "-p", "", "--", "touch", "/tmp/stop_ims_call.flag"], argv2)
        self.assertEqual(DUMMY_SUDO_SECRET + "\n", kw2["input"])

    @unittest.skipIf(os.geteuid() == 0, "root can unlink files in a read-only directory")
    def test_clear_stop_flag_falls_back_to_privileged_rm(self):
        with tempfile.TemporaryDirectory() as tmp:
            flag = os.path.join(tmp, "stop.flag")
            calls = []
            real_flag, real_run = self.gui.STOP_CALL_FLAG, self.gui.run_privileged
            self.gui.STOP_CALL_FLAG = flag
            self.gui.run_privileged = lambda argv, timeout: calls.append(argv)
            try:
                self.gui.clear_stop_flag()  # missing flag: nothing to do
                self.assertEqual([], calls)
                open(flag, "w").close()
                self.gui.clear_stop_flag()  # own flag: plain unlink
                self.assertFalse(os.path.exists(flag))
                # Like a root-owned flag in sticky /tmp: unlink is not permitted.
                open(flag, "w").close()
                os.chmod(tmp, 0o500)
                self.gui.clear_stop_flag()
            finally:
                os.chmod(tmp, 0o700)
                self.gui.STOP_CALL_FLAG, self.gui.run_privileged = real_flag, real_run
            self.assertEqual([["rm", "-f", flag]], calls)

    def test_bind_and_host_allow_list_rules(self):
        for host in ("127.0.0.1", "127.0.0.2", "::1", "localhost", "[::1]"):
            self.assertIsNone(self.gui.bind_rejection(host, False), host)
        for host in ("0.0.0.0", "::", "192.168.1.20", "labhost"):
            self.assertIsNotNone(self.gui.bind_rejection(host, False), host)
            self.assertIsNone(self.gui.bind_rejection(host, True), host)
        self.assertEqual({"127.0.0.1:8088", "localhost:8088", "[::1]:8088"},
                         self.gui.allowed_host_headers(8088, "0.0.0.0", ""))
        self.assertEqual({"127.0.0.1:8088", "localhost:8088", "[::1]:8088", "192.168.1.20:8088",
                          "labhost:8088", "gui.lab:9000", "[fe80::1]:8088"},
                         self.gui.allowed_host_headers(8088, "192.168.1.20", "LabHost, gui.lab:9000, fe80::1"))

    def test_mos_rating_thresholds(self):
        cases = [(None, None), (4.4, "Excellent"), (4.0, "Excellent"), (3.99, "Good"), (3.6, "Good"),
                 (3.59, "Fair"), (3.1, "Fair"), (3.09, "Poor"), (1.0, "Poor")]
        for mos, expected in cases:
            self.assertEqual(expected, self.gui.mos_rating(mos), mos)


if __name__ == "__main__":
    unittest.main()
