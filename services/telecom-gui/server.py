#!/usr/bin/env python3
"""
==============================================================================
Open Telecom Lab — Telecom Operations & Revenue Control Center Backend Server
==============================================================================
Provides real-time REST APIs and static web hosting for the 5G-IMS-Lab GUI:
  - 5G SA Core & IMS network telemetry (Prometheus & Kubernetes)
  - Subscriber profiles, IP allocations, and network namespace status
  - Real-time Kamailio IMS CDRs and SIP/RTP media statistics
  - Erlang/OTP Revenue & Charging engine integration (:8085)
  - Interactive end-to-end call triggering, rating, and balance updates
  - Automated financial reconciliation and tariff quote simulation
==============================================================================
"""

import os
import sys
import hmac
import json
import math
import secrets
import ipaddress
import time
import re
import socket
import threading
import subprocess
import urllib.parse
import urllib.request
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

# Configuration & Paths
PORT = int(os.environ.get("GUI_PORT", 8088))
# Loopback by default: the API can start calls and credit accounts without
# authentication. Set GUI_HOST=0.0.0.0 explicitly to expose it on a lab network.
HOST = os.environ.get("GUI_HOST", "127.0.0.1")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(BASE_DIR))
STATIC_DIR = os.path.join(BASE_DIR, "static")

ERLANG_CHARGING_URL = os.environ.get("CHARGING_URL", "http://127.0.0.1:8085")
PROMETHEUS_URL = os.environ.get("PROMETHEUS_URL", "http://172.19.0.2:30090")
ALERTMANAGER_URL = os.environ.get("ALERTMANAGER_URL", "http://172.19.0.2:30093")
GRAFANA_URL = os.environ.get("GRAFANA_URL", "http://172.19.0.2:30300")

# Active Call Tracking
ACTIVE_CALL_LOCK = threading.Lock()
ACTIVE_CALL_PROCESS = None
ACTIVE_CALL_META = {}

# Privileged lab actions (IMS calls, KPI measurement) need root for the UE
# network namespaces. Preferred: run the GUI as root or grant a sudoers
# NOPASSWD rule for scripts/test-ims-call.sh and scripts/measure-kpis.sh.
# Alternatively export ALLO_SUDO_PASSWORD before starting the GUI. No password
# is ever stored in the repository or placed on a command line.
SUDO_PASSWORD = os.environ.pop("ALLO_SUDO_PASSWORD", None) or None  # not inherited by child processes
STOP_CALL_FLAG = "/tmp/stop_ims_call.flag"
HANGUP_TIMEOUT = 15.0  # seconds for the BYE, the result check and the billing
CALL_STATUS_FILE = "/tmp/active_call_status.json"  # written by test-ims-call.sh
VALID_UES = ("1", "2", "3")
MAX_CALL_SECONDS = 3600


def privileged_argv(argv):
    """Prefix an argument vector with sudo unless already running as root."""
    if os.geteuid() == 0:
        return list(argv)
    if SUDO_PASSWORD:
        return ["sudo", "-S", "-p", "", "--", *argv]
    return ["sudo", "-n", "--", *argv]


def _sudo_stdin():
    return SUDO_PASSWORD + "\n" if (SUDO_PASSWORD and os.geteuid() != 0) else None


def run_privileged(argv, timeout):
    """Run a fixed argument vector (never a shell string) with root privileges."""
    secret = _sudo_stdin()
    stdin_kw = {"input": secret} if secret else {"stdin": subprocess.DEVNULL}
    return subprocess.run(privileged_argv(argv), capture_output=True, text=True, timeout=timeout,
                          **stdin_kw)


def clear_stop_flag():
    """Remove the call stop flag; it is usually root-owned (created via sudo touch)."""
    try:
        os.remove(STOP_CALL_FLAG)
    except FileNotFoundError:
        pass
    except PermissionError:
        try:
            run_privileged(["rm", "-f", STOP_CALL_FLAG], timeout=5.0)
        except Exception:
            pass  # test-ims-call.sh also removes a stale flag when it starts


def popen_privileged(argv):
    """Start a long-running privileged process; stdout and stderr are merged."""
    proc = subprocess.Popen(privileged_argv(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    try:
        secret = _sudo_stdin()
        if secret:
            proc.stdin.write(secret)
        proc.stdin.close()
    except OSError:
        pass
    return proc


def normalize_ue(value):
    """Map '1', 'ue1', 'UE-1', 1 ... to '1'; anything else to None."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().lower().replace("-", "")
    if text.startswith("ue"):
        text = text[2:]
    return text if text in VALID_UES else None


def parse_call_duration(value, allow_manual):
    """Validate a call duration request argument.

    Returns None when not supplied, "manual" for continuous calls (when
    allowed) or a positive number of seconds formatted for the call script.
    Raises ValueError for anything else, so request data never reaches a
    command line unvalidated.
    """
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return None
    if isinstance(value, bool):
        raise ValueError("invalid duration")
    text = str(value).strip().lower()
    if allow_manual and text in ("manual", "inf", "continuous"):
        return "manual"
    seconds = float(text)
    if not math.isfinite(seconds) or seconds <= 0 or seconds > MAX_CALL_SECONDS:
        raise ValueError("invalid duration")
    return f"{seconds:g}"

UE_CONFIGS = [
    {
        "id": "ue1",
        "name": "UE1 (Egypt Home)",
        "account_id": "acc-ue1",
        "imsi": "602030000000001",
        "msisdn": "+201000000001",
        "sip_uri": "sip:ue1@ims.lab",
        "hplmn": "602/03",
        "splmn": "602/03",
        "roaming": False,
        "role": "Home Subscriber",
        "rate_plan": "standard-prepaid",
        "internet_ip": "10.45.0.10",
        "ims_ip": "10.46.0.10",
        "gnb": "gNodeB-Home (:38412)"
    },
    {
        "id": "ue2",
        "name": "UE2 (Egypt Home)",
        "account_id": "acc-ue2",
        "imsi": "602040000000002",
        "msisdn": "+201000000002",
        "sip_uri": "sip:ue2@ims.lab",
        "hplmn": "602/04",
        "splmn": "602/04",
        "roaming": False,
        "role": "Home Subscriber",
        "rate_plan": "standard-prepaid",
        "internet_ip": "10.45.0.11",
        "ims_ip": "10.46.0.11",
        "gnb": "gNodeB-Home (:38412)"
    },
    {
        "id": "ue3",
        "name": "UE3 (Bosnia Roaming)",
        "account_id": "acc-ue3",
        "imsi": "602030000000003",
        "msisdn": "+201000000003",
        "sip_uri": "sip:ue3@ims.lab",
        "hplmn": "602/03",
        "splmn": "218/90",
        "roaming": True,
        "role": "In-Roaming Subscriber (LBO)",
        "rate_plan": "premium-roaming",
        "internet_ip": "10.45.0.100",
        "ims_ip": "10.46.0.100",
        "gnb": "gNodeB-Visited (:38413)"
    }
]


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    """Handle requests in separate threads for responsiveness."""
    daemon_threads = True
    allow_reuse_address = True


def http_get_json(url, timeout=2.5):
    """Helper to fetch JSON from internal services with strict timeouts."""
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "Telecom-GUI/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # The service answered: keep its JSON body. The charging API reports a
        # failed reconciliation as HTTP 500 with the full audit report, which
        # must reach the dashboard as FAIL rather than as "offline".
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            body = None
        if isinstance(body, dict):
            body.setdefault("_http_status", e.code)
            return body
        return {"error": f"HTTP {e.code}: {e.reason}", "_http_status": e.code}
    except Exception as e:
        return {"error": str(e), "_offline": True}


def http_endpoint_ready(url, timeout=1.5):
    """Check HTTP readiness endpoints that return plain text instead of JSON."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Telecom-GUI/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def http_post_json(url, payload, timeout=3.5):
    """Helper to POST JSON to internal services."""
    try:
        data_bytes = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data_bytes,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8")), resp.status
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
            return body, e.code
        except Exception:
            return {"error": f"HTTP {e.code}: {e.reason}"}, e.code
    except Exception as e:
        return {"error": str(e)}, 500


def query_prometheus(expr):
    """Query Prometheus PromQL expression."""
    encoded_expr = urllib.parse.quote(expr)
    url = f"{PROMETHEUS_URL}/api/v1/query?query={encoded_expr}"
    data = http_get_json(url, timeout=2.0)
    if data.get("status") == "success":
        return data.get("data", {}).get("result", [])
    return []


def prometheus_values(expr):
    """Return [(labels, float_value)] for an instant query; [] when unavailable."""
    values = []
    for r in query_prometheus(expr):
        try:
            values.append((r.get("metric", {}), float(r.get("value", [0, "nan"])[1])))
        except (TypeError, ValueError, IndexError):
            continue
    return [(m, v) for m, v in values if math.isfinite(v)]


def prometheus_scalar(expr, agg=max):
    """Aggregate an instant query to one number, or None when there is no data."""
    vals = [v for _, v in prometheus_values(expr)]
    return agg(vals) if vals else None


def up_down_unknown(values):
    """Summarise 0/1 status samples: UP (all 1), DOWN (any 0) or UNKNOWN (no data)."""
    if not values:
        return "UNKNOWN"
    return "UP" if all(v >= 1 for v in values) else "DOWN"


def mos_rating(mos):
    if mos is None:
        return None
    if mos >= 4.0:
        return "Excellent"
    if mos >= 3.6:
        return "Good"
    if mos >= 3.1:
        return "Fair"
    return "Poor"


def parse_call_output(stdout):
    """What test-ims-call.sh printed about a call: one charge per billed leg and the received RTP."""
    legs = re.findall(r"Charging, (\w+) leg \(([\w-]+)\):(?:\x1b\[0m)?\s*\n"
                      r"\s*Status: \w+ \| Rated Charge: ([0-9.]+) LAB \(([^)]+)\)\s*\n"
                      r"\s*Balance Available: ([0-9.]+) LAB .*?Tx: ([\w-]+)", stdout)
    charges = [{"leg": leg, "account_id": account, "amount": float(amount), "tariff_id": tariff,
                "available_balance": float(available), "transaction_id": tx}
               for leg, account, amount, tariff, available, tx in legs]
    rtp = [{"direction": d, "received": int(r), "sent": int(s)}
           for d, r, s in re.findall(r"RTP (ue\d -> ue\d): received (\d+)/(\d+) packets", stdout)]
    duration = re.search(r"Duration:\s*([0-9.]+)s", stdout)
    return {
        "elapsed_seconds": float(duration.group(1)) if duration else None,
        "rated_charge": round(sum(c["amount"] for c in charges), 4),
        "tariff_id": ", ".join(c["tariff_id"] for c in charges) or "N/A",
        "transaction_id": ", ".join(c["transaction_id"] for c in charges) or "N/A",
        "new_available_balance": charges[0]["available_balance"] if charges else None,
        "charges": charges,
        "rtp": rtp,
    }


def get_netns_stats(imsi, dnn, psi):
    """Fetch real byte/packet counters for a UE TUN interface in network namespace.

    Entering a network namespace requires root. When the GUI runs as a normal
    user the session state cannot be observed, so it is reported as UNKNOWN
    with no counters instead of as DOWN.
    """
    ns = f"ueransim-{imsi}-{dnn}-{psi}"
    if os.geteuid() != 0:
        return {"active": None, "rx_bytes": None, "tx_bytes": None, "ns": ns}
    try:
        res = subprocess.run(["ip", "netns", "exec", ns, "ip", "-s", "link", "show", "uesimtun0"],
                             capture_output=True, text=True, timeout=1.5)
        if res.returncode == 0:
            lines = res.stdout.splitlines()
            rx_bytes, tx_bytes = 0, 0
            for i, line in enumerate(lines):
                if "RX:" in line and i + 1 < len(lines):
                    parts = lines[i + 1].strip().split()
                    if parts:
                        rx_bytes = int(parts[0])
                if "TX:" in line and i + 1 < len(lines):
                    parts = lines[i + 1].strip().split()
                    if parts:
                        tx_bytes = int(parts[0])
            return {"active": True, "rx_bytes": rx_bytes, "tx_bytes": tx_bytes, "ns": ns}
    except Exception:
        pass
    return {"active": False, "rx_bytes": 0, "tx_bytes": 0, "ns": ns}


def session_status(stats):
    if stats["active"] is None:
        return "UNKNOWN"
    return "UP" if stats["active"] else "DOWN"


def get_kamailio_cdrs(limit=25):
    """Retrieve Call Detail Records from Kamailio S-CSCF SQLite DB."""
    cmd = f"""kubectl -n ims exec deploy/kamailio-scscf -c scscf 2>/dev/null -- python3 -c "
import sqlite3, json
try:
    con = sqlite3.connect('/etc/kamailio/db/kamailio.sqlite')
    con.row_factory = sqlite3.Row
    rows = con.execute('SELECT id, callid, caller, callee, start_time, end_time, duration, sip_code, sip_reason, call_type FROM cdrs ORDER BY id DESC LIMIT {limit}').fetchall()
    print(json.dumps([dict(r) for r in rows]))
except Exception as e:
    print('[]')
" """
    try:
        res = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=2.5)
        if res.returncode == 0 and res.stdout.strip():
            return json.loads(res.stdout.strip())
    except Exception:
        pass
    return []


# ----------------------------------------------------------------------------
# Network exposure & CSRF protection
# ----------------------------------------------------------------------------
# The API is unauthenticated, so it is only safe while other machines and other
# web sites open in the operator's browser cannot drive it:
#   * bind: loopback unless GUI_ALLOW_REMOTE=1 explicitly accepts the exposure;
#   * Host: only known names are served, which defeats DNS rebinding;
#   * state-changing requests need a same-origin Origin / Referer /
#     Sec-Fetch-Site and the per-process CSRF token in X-CSRF-Token. A custom
#     header cannot be sent cross-site without a CORS preflight, which this
#     server never grants, so a cross-site form or fetch() cannot supply it;
#   * request bodies must be JSON, and pages may not be framed (clickjacking).
ALLOW_REMOTE = os.environ.get("GUI_ALLOW_REMOTE", "").strip() == "1"
CSRF_HEADER = "X-CSRF-Token"
CSRF_TOKEN = secrets.token_urlsafe(32)
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def is_loopback_host(host):
    host = (host or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def host_entry(value, port):
    """Normalise 'name', 'name:port', '[v6]', '[v6]:port' or a bare IPv6 address to a Host header value."""
    value = (value or "").strip().lower()
    if not value:
        return None
    if value.startswith("["):
        return value if "]:" in value else f"{value}:{port}"
    if value.count(":") == 1:
        return value
    if ":" in value:
        return f"[{value}]:{port}"
    return f"{value}:{port}"


def allowed_host_headers(port, bind_host, extra):
    """Host header values this server answers to: loopback names, the bind address and GUI_ALLOWED_HOSTS."""
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    if bind_host and bind_host not in ("0.0.0.0", "::"):
        hosts.add(host_entry(bind_host, port))
    for item in (extra or "").split(","):
        entry = host_entry(item, port)
        if entry:
            hosts.add(entry)
    return hosts


def bind_rejection(host, allow_remote):
    """Error message when binding to ``host`` would expose the API unintentionally, else None."""
    if is_loopback_host(host) or allow_remote:
        return None
    return (f"Refusing to listen on {host}: the Control Center API is unauthenticated and can start "
            "calls and credit accounts. Keep the default GUI_HOST=127.0.0.1, or set GUI_ALLOW_REMOTE=1 "
            "to accept exposing it on that interface (and list the names clients use in GUI_ALLOWED_HOSTS).")


ALLOWED_HOSTS = allowed_host_headers(PORT, HOST, os.environ.get("GUI_ALLOWED_HOSTS", ""))
CSRF_META = f'<meta name="allo-csrf-token" content="{CSRF_TOKEN}">'.encode("ascii")


class TelecomApiHandler(BaseHTTPRequestHandler):
    """HTTP Request Handler for Telecom Operations Control Center."""

    def end_headers(self):
        # The Control Center UI is served from this same origin, so no CORS
        # headers are sent: other web pages open in the operator's browser must
        # not be able to read this API or send it pre-flighted JSON requests.
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("Referrer-Policy", "same-origin")
        super().end_headers()

    def request_rejection(self):
        """Return (status, code, message) when the request must be refused, else None."""
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in ALLOWED_HOSTS:
            return (403, "host_not_allowed",
                    f"Host '{host}' is not served here; add it to GUI_ALLOWED_HOSTS if clients use that name")
        if self.command in SAFE_METHODS:
            return None
        own_origins = (f"http://{host}", f"https://{host}")
        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site and fetch_site not in ("same-origin", "none"):
            return 403, "cross_site_request", "Cross-site requests are not accepted"
        origin = self.headers.get("Origin")
        if origin is not None:
            if origin.strip().lower() not in own_origins:
                return 403, "origin_not_allowed", "Request Origin does not match this server"
        else:
            referer = (self.headers.get("Referer") or "").strip()
            if referer:
                parts = urllib.parse.urlsplit(referer)
                if f"{parts.scheme}://{parts.netloc}".lower() not in own_origins:
                    return 403, "referer_not_allowed", "Request Referer does not match this server"
        supplied = (self.headers.get(CSRF_HEADER) or "").encode("latin-1", "replace")
        if not hmac.compare_digest(supplied, CSRF_TOKEN.encode("ascii")):
            return (403, "csrf_token_invalid",
                    f"Missing or invalid {CSRF_HEADER} header (GET /api/csrf-token returns the token)")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return 400, "bad_content_length", "Invalid Content-Length"
        if length > 0:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return 415, "unsupported_media_type", "Request bodies must be sent as application/json"
        return None

    def guard(self):
        """Reply with an error and return False for requests that fail request_rejection()."""
        rejection = self.request_rejection()
        if rejection is None:
            return True
        status, code, message = rejection
        self.reply_json({"error": True, "code": code, "message": message, "status": status}, status=status)
        return False

    def do_OPTIONS(self):
        if not self.guard():
            return
        self.send_response(204)
        self.end_headers()

    def reply_json(self, data, status=200):
        body = json.dumps(data, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply_error(self, message, status=400):
        self.reply_json({"error": True, "message": message, "status": status}, status=status)

    def read_json_body(self):
        """The request's JSON object ({} for an empty body), or None after answering 400."""
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict):
            self.reply_error("The request body must be a JSON object", status=400)
            return None
        return body

    def do_GET(self):
        if not self.guard():
            return
        url_path = self.path.split("?")[0]

        # ------------------------------------------------------------------
        # API Routes
        # ------------------------------------------------------------------
        if url_path == "/api/csrf-token":
            # Readable only by same-origin pages (no CORS) on an allowed Host.
            self.reply_json({"csrf_token": CSRF_TOKEN, "header": CSRF_HEADER})
        elif url_path == "/api/overview":
            self.handle_api_overview()
        elif url_path == "/api/subscribers":
            self.handle_api_subscribers()
        elif url_path == "/api/calls":
            self.handle_api_calls()
        elif url_path == "/api/charging/overview":
            self.handle_api_charging_overview()
        elif url_path == "/api/charging/accounts":
            self.handle_api_charging_accounts()
        elif url_path == "/api/charging/tariffs":
            self.handle_api_charging_tariffs()
        elif url_path == "/api/charging/transactions":
            self.handle_api_charging_transactions()
        elif url_path == "/api/charging/reconciliation":
            self.handle_api_charging_reconciliation()
        elif url_path == "/api/network/topology":
            self.handle_api_network_topology()
        elif url_path == "/api/system/health":
            self.handle_api_system_health()
        elif url_path == "/api/status":
            self.handle_api_system_health()
        elif url_path == "/api/actions/call-status":
            self.handle_action_call_status()
        elif url_path.startswith("/api/"):
            self.reply_error("API endpoint not found", status=404)
        else:
            # --------------------------------------------------------------
            # Static File Serving
            # --------------------------------------------------------------
            self.serve_static(url_path)

    def do_POST(self):
        # Every POST endpoint either changes lab state (calls, top-ups, KPI runs)
        # or proxies to the charging API, so all of them require the CSRF checks.
        if not self.guard():
            return
        url_path = self.path.split("?")[0]

        if url_path == "/api/actions/trigger-call":
            self.handle_action_trigger_call()
        elif url_path == "/api/actions/start-call":
            self.handle_action_start_call()
        elif url_path == "/api/actions/hangup-call":
            self.handle_action_hangup_call()
        elif url_path in ["/api/actions/topup", "/api/actions/recharge"]:
            self.handle_action_topup()
        elif url_path == "/api/actions/quote":
            self.handle_action_quote()
        elif url_path == "/api/actions/reconcile":
            self.handle_action_reconcile()
        elif url_path == "/api/actions/measure-kpis":
            self.handle_action_measure_kpis()
        else:
            self.reply_error("POST endpoint not found", status=404)

    # ----------------------------------------------------------------------
    # API Implementations
    # ----------------------------------------------------------------------

    def handle_api_overview(self):
        """Aggregate high-level health, subscribers, calls, revenue, and KPIs.

        Every value comes from a live source (charging API, Prometheus,
        Alertmanager, Kamailio). When a source is unavailable the field is
        null / "UNKNOWN" instead of a plausible-looking default.
        """
        # 1. Charging Summary
        charging_health = http_get_json(f"{ERLANG_CHARGING_URL}/health", timeout=1.5)
        accounts_data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/accounts", timeout=1.5)
        reconcile_data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/reconciliation", timeout=1.5)
        charging_up = charging_health.get("status") == "UP"

        total_avail = 0.0
        total_consumed = 0.0
        total_reserved = 0.0
        active_accounts = 0
        accounts = accounts_data.get("accounts", [])
        for acc in accounts:
            total_avail += float(acc.get("balance_available", 0.0))
            total_consumed += float(acc.get("balance_consumed", 0.0))
            total_reserved += float(acc.get("balance_reserved", 0.0))
            if acc.get("status") == "ACTIVE":
                active_accounts += 1
        have_accounts = "accounts" in accounts_data

        # 2. Prometheus Telemetry Indicators
        nf_status_res = prometheus_values("open5gs_5gc_nf_status")
        up_nfs = [m.get("nf_name", "") for m, v in nf_status_res if v >= 1]
        if not nf_status_res:
            core_status = "UNKNOWN"
        elif len(up_nfs) == len(nf_status_res):
            core_status = "UP"
        else:
            core_status = "DEGRADED"

        ims_values = [v for _, v in prometheus_values("ims_sip_server_status")]
        ims_values += [v for _, v in prometheus_values("ims_rtp_proxy_status")]
        reg_values = prometheus_values("ims_sip_subscriber_reg_status")

        mos_val = prometheus_scalar("qoe_telecom_mos_estimated", agg=min)
        jitter_val = prometheus_scalar("qoe_telecom_jitter_ms")
        cssr_val = prometheus_scalar("qoe_telecom_cssr_percent", agg=min)
        pdd_val = prometheus_scalar("qoe_telecom_pdd_seconds")
        loss_val = prometheus_scalar("qoe_telecom_packet_loss_ratio")

        alerts_data = http_get_json(f"{ALERTMANAGER_URL}/api/v2/alerts", timeout=1.5)
        active_alerts = len(alerts_data) if isinstance(alerts_data, list) else None

        # 3. Recent Call Record
        cdrs = get_kamailio_cdrs(limit=5)

        # OPERATIONAL requires a healthy charging service and every observed 5GC
        # NF up; IMS state is reported separately under "ims".
        degraded = (not charging_up) or core_status != "UP"
        response = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "status": "DEGRADED" if degraded else "OPERATIONAL",
            "core_5g": {
                "status": core_status,
                "active_nfs_count": len(up_nfs) if nf_status_res else None,
                "total_nfs_count": len(nf_status_res) if nf_status_res else None,
                "nfs_online": up_nfs
            },
            "ims": {
                "status": up_down_unknown(ims_values),
                "pcscf": "10.46.0.1:5060",
                "icscf": "kamailio-icscf.ims.svc.cluster.local:5060",
                "scscf": "kamailio-scscf.ims.svc.cluster.local:5060",
                "rtpengine": "127.0.0.1:22222 (node)"
            },
            "subscribers": {
                "total": len(UE_CONFIGS),
                "online": sum(1 for _, v in reg_values if v >= 1) if reg_values else None,
                "home_count": sum(1 for c in UE_CONFIGS if not c["roaming"]),
                "roaming_count": sum(1 for c in UE_CONFIGS if c["roaming"])
            },
            "revenue": {
                "status": charging_health.get("status", "OFFLINE") if not charging_health.get("_offline") else "OFFLINE",
                "service": charging_health.get("service"),
                "currency": "LAB",
                "total_available": round(total_avail, 4) if have_accounts else None,
                "total_consumed": round(total_consumed, 4) if have_accounts else None,
                "total_reserved": round(total_reserved, 4) if have_accounts else None,
                "active_accounts": active_accounts if have_accounts else None,
                "reconciliation_status": reconcile_data.get("status", "UNKNOWN"),
                "anomalies_count": reconcile_data.get("anomalies_count")
            },
            "qoe_kpis": {
                "mos_score": round(mos_val, 2) if mos_val is not None else None,
                "mos_rating": mos_rating(mos_val),
                "jitter_ms": round(jitter_val, 2) if jitter_val is not None else None,
                "cssr_percent": round(cssr_val, 1) if cssr_val is not None else None,
                "pdd_ms": round(pdd_val * 1000, 1) if pdd_val is not None else None,
                "packet_loss_percent": round(loss_val * 100, 2) if loss_val is not None else None
            },
            "alerts": {
                "active_firing": active_alerts,
                "alertmanager_url": ALERTMANAGER_URL
            },
            "recent_calls": cdrs[:3]
        }
        self.reply_json(response)

    def handle_api_subscribers(self):
        """Detailed subscriber information merging configs, netns traffic, and Erlang balances."""
        accounts_data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/accounts", timeout=2.0)
        accounts_map = {a.get("account_id"): a for a in accounts_data.get("accounts", [])}

        subscribers = []
        for cfg in UE_CONFIGS:
            acc = accounts_map.get(cfg["account_id"], {})
            netns_internet = get_netns_stats(cfg["imsi"], "internet", "psi1")
            netns_ims = get_netns_stats(cfg["imsi"], "ims", "psi2")

            subscribers.append({
                "id": cfg["id"],
                "name": cfg["name"],
                "account_id": cfg["account_id"],
                "imsi": cfg["imsi"],
                "msisdn": cfg["msisdn"],
                "sip_uri": cfg["sip_uri"],
                "hplmn": cfg["hplmn"],
                "serving_plmn": cfg["splmn"],
                "roaming": cfg["roaming"],
                "role": cfg["role"],
                "rate_plan": cfg["rate_plan"],
                "gnb": cfg["gnb"],
                "internet": {
                    "ip": cfg["internet_ip"],
                    "dnn": "internet",
                    "sst": 1,
                    "sd": "0xFFFFFF",
                    "status": session_status(netns_internet),
                    "rx_bytes": netns_internet["rx_bytes"],
                    "tx_bytes": netns_internet["tx_bytes"],
                    "namespace": netns_internet["ns"]
                },
                "ims": {
                    "ip": cfg["ims_ip"],
                    "dnn": "ims",
                    "sst": 1,
                    "sd": "0xFFFFFF",
                    "status": session_status(netns_ims),
                    "rx_bytes": netns_ims["rx_bytes"],
                    "tx_bytes": netns_ims["tx_bytes"],
                    "namespace": netns_ims["ns"]
                },
                "balance": {
                    "currency": acc.get("currency", "LAB"),
                    # No account record (charging service unreachable) -> unknown, not 0.0.
                    "available": float(acc["balance_available"]) if "balance_available" in acc else None,
                    "consumed": float(acc["balance_consumed"]) if "balance_consumed" in acc else None,
                    "reserved": float(acc["balance_reserved"]) if "balance_reserved" in acc else None,
                    "status": acc.get("status", "UNKNOWN")
                }
            })

        # Also add broke test account if present
        if "acc-test-broke" in accounts_map:
            b_acc = accounts_map["acc-test-broke"]
            subscribers.append({
                "id": "ue-broke",
                "name": b_acc.get("name", "Zero Balance Test Subscriber"),
                "account_id": "acc-test-broke",
                "imsi": b_acc.get("imsi", "602030000000999"),
                "msisdn": b_acc.get("msisdn", "+201000000999"),
                "sip_uri": b_acc.get("sip_uri", "sip:broke@ims.lab"),
                "hplmn": "602/03",
                "serving_plmn": "602/03",
                "roaming": False,
                "role": "Zero-Balance Fault Test",
                "rate_plan": b_acc.get("rate_plan", "standard-prepaid"),
                "gnb": "Simulation Test Node",
                "internet": {"ip": "10.45.0.99", "dnn": "internet", "status": "VIRTUAL", "rx_bytes": 0, "tx_bytes": 0, "namespace": "test"},
                "ims": {"ip": "10.46.0.99", "dnn": "ims", "status": "VIRTUAL", "rx_bytes": 0, "tx_bytes": 0, "namespace": "test"},
                "balance": {
                    "currency": "LAB",
                    "available": float(b_acc.get("balance_available", 0.02)),
                    "consumed": float(b_acc.get("balance_consumed", 0.0)),
                    "reserved": float(b_acc.get("balance_reserved", 0.0)),
                    "status": b_acc.get("status", "ACTIVE")
                }
            })

        self.reply_json({"subscribers": subscribers, "count": len(subscribers)})

    def handle_api_calls(self):
        """Retrieve real IMS Call Detail Records matched with Erlang transaction ledger entries."""
        cdrs = get_kamailio_cdrs(limit=50)

        # Get all transactions from all accounts to cross-reference call rating
        accounts_data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/accounts", timeout=2.0)
        charges_by_key = {}
        for acc in accounts_data.get("accounts", []):
            acc_id = acc.get("account_id")
            tx_data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/accounts/{acc_id}/transactions", timeout=1.5)
            for tx in tx_data.get("transactions", []):
                if tx.get("transaction_type") == "CHARGE" and tx.get("reference_id"):
                    charges_by_key[tx["reference_id"]] = tx

        calls = []
        for cdr in cdrs:
            cid = cdr.get("callid", "")
            # One charge per billed leg; the second is what a roaming recipient paid
            legs = [charges_by_key[k] for k in (cid, f"{cid}#terminating") if k in charges_by_key]

            # Roaming check
            is_roaming = ("ue3" in cdr.get("caller", "")) or ("ue3" in cdr.get("callee", ""))
            scenario = "Inter-PLMN Roaming (Egypt <-> Bosnia)" if is_roaming else "Domestic Call (Egypt 602/03 <-> 602/04)"

            calls.append({
                "id": cdr.get("id"),
                "call_id": cid,
                "caller": cdr.get("caller"),
                "callee": cdr.get("callee"),
                "start_time": cdr.get("start_time"),
                "end_time": cdr.get("end_time"),
                "duration_seconds": cdr.get("duration", 0),
                "sip_code": cdr.get("sip_code", "200"),
                "sip_reason": cdr.get("sip_reason", "OK"),
                "call_type": cdr.get("call_type", "Vo5G-SIP"),
                "scenario": scenario,
                "is_roaming": is_roaming,
                # Per-call RTP statistics are not stored in the CDR; report them as
                # unknown rather than as a fixed packet count with zero loss.
                "rtp_packets": None,
                "packet_loss": None,
                "codec": "G.711 PCMU (8000 Hz)",
                "media_proxy": "RTPEngine on 10.46.0.1",
                "charging": {
                    "status": "CHARGED" if legs else "RECORDED",
                    "transaction_id": ", ".join(t["transaction_id"] for t in legs) or "N/A",
                    "account_id": ", ".join(t["account_id"] for t in legs) or "N/A",
                    "charged_amount": round(sum(abs(float(t["amount"])) for t in legs), 4),
                    "currency": "LAB",
                    "description": "; ".join(t.get("description") or "" for t in legs)
                                   or "Recorded in Kamailio S-CSCF SQLite CDR"
                }
            })

        self.reply_json({"calls": calls, "count": len(calls)})

    def handle_api_charging_overview(self):
        """Overview of Erlang/OTP Charging Engine state, balances, tariffs, and reconciliation."""
        erlang_health = http_get_json(f"{ERLANG_CHARGING_URL}/health", timeout=2.0)
        accounts_data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/accounts", timeout=2.0)
        tariffs_data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/tariffs", timeout=2.0)
        reconcile_data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/reconciliation", timeout=2.0)

        self.reply_json({
            "service": erlang_health,
            "accounts_count": accounts_data.get("count", 0),
            "tariffs_count": tariffs_data.get("count", 0),
            "reconciliation": reconcile_data,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        })

    def handle_api_charging_accounts(self):
        """Fetch all subscriber accounts from Erlang server."""
        data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/accounts", timeout=2.5)
        self.reply_json(data)

    def handle_api_charging_tariffs(self):
        """Fetch all telecom tariff models."""
        data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/tariffs", timeout=2.5)
        self.reply_json(data)

    def handle_api_charging_transactions(self):
        """Aggregate full transaction audit ledger across all accounts."""
        accounts_data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/accounts", timeout=2.0)
        all_txs = []
        for acc in accounts_data.get("accounts", []):
            acc_id = acc.get("account_id")
            tx_data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/accounts/{acc_id}/transactions", timeout=1.5)
            for tx in tx_data.get("transactions", []):
                tx["account_name"] = acc.get("name", acc_id)
                tx["plmn"] = acc.get("plmn", "N/A")
                all_txs.append(tx)

        # Sort newest first
        all_txs.sort(key=lambda t: t.get("created_at", ""), reverse=True)
        self.reply_json({"transactions": all_txs, "count": len(all_txs)})

    def handle_api_charging_reconciliation(self):
        """Fetch financial and double-entry reconciliation audit report."""
        data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/reconciliation", timeout=2.5)
        self.reply_json(data)

    def handle_api_network_topology(self):
        """Topological architecture map with per-element status from live sources.

        NF and IMS states come from Prometheus, gNodeB states from the local
        UERANSIM processes and the charging state from its health endpoint;
        anything that cannot be observed is reported as UNKNOWN.
        """
        nf_map = {m.get("nf_name", ""): v >= 1 for m, v in prometheus_values("open5gs_5gc_nf_status")}
        ims_map = {m.get("component", ""): v >= 1 for m, v in prometheus_values("ims_sip_server_status")}
        rtp_vals = [v for _, v in prometheus_values("ims_rtp_proxy_status")]
        charging_h = http_get_json(f"{ERLANG_CHARGING_URL}/health", timeout=1.5)

        def nf(name):
            if name not in nf_map:
                return "UNKNOWN"
            return "UP" if nf_map[name] else "DOWN"

        def ims(component):
            if component not in ims_map:
                return "UNKNOWN"
            return "UP" if ims_map[component] else "DOWN"

        def gnb(config_pattern):
            try:
                res = subprocess.run(["pgrep", "-f", f"nr-gnb.*{config_pattern}"], capture_output=True, timeout=1.0)
                return "ACTIVE" if res.returncode == 0 else "DOWN"
            except Exception:
                return "UNKNOWN"

        is_python = charging_h.get("service") == "charging-python"
        topology = {
            "cluster": {
                "name": "open5gs-cluster (kind)",
                "node_ip": "172.19.0.2",
                "status": "READY" if nf_map else "UNKNOWN"
            },
            "ran": [
                {
                    "name": "gNodeB-Home",
                    "plmns": ["602/03"],
                    "sctp_endpoint": "127.0.0.1:38412",
                    "amf_target": "172.19.0.2:38412",
                    "status": gnb("gnb-home\\.yaml"),
                    "connected_ues": ["UE1"]
                },
                {
                    "name": "gNodeB-Home2",
                    "plmns": ["602/04"],
                    "sctp_endpoint": "127.0.0.3:38412",
                    "amf_target": "172.19.0.2:38412",
                    "status": gnb("gnb-home2\\.yaml"),
                    "connected_ues": ["UE2"]
                },
                {
                    "name": "gNodeB-Visited",
                    "plmns": ["218/90 (BH Telecom Bosnia)"],
                    "sctp_endpoint": "127.0.0.2:38413",
                    "amf_target": "172.19.0.2:38413",
                    "status": gnb("gnb-visited\\.yaml"),
                    "connected_ues": ["UE3 (Roaming)"]
                }
            ],
            "core_5g": [
                {"nf": "AMF (Home)", "port": 38412, "status": nf("amf")},
                {"nf": "V-AMF (Visited)", "port": 38413, "status": nf("v_amf")},
                {"nf": "SMF (Home)", "port": 7777, "status": nf("smf")},
                {"nf": "V-SMF (Visited)", "port": 7777, "status": nf("v_smf")},
                {"nf": "UPF (GTP-U/PFCP)", "port": 2152, "pfcp_port": 8805, "status": nf("upf")},
                {"nf": "UDM", "status": nf("udm")},
                {"nf": "UDR", "status": nf("udr")},
                {"nf": "AUSF", "status": nf("ausf")},
                {"nf": "PCF", "status": nf("pcf")},
                {"nf": "BSF", "status": nf("bsf")},
                {"nf": "NRF", "status": nf("nrf")}
            ],
            "ims": [
                {"name": "P-CSCF (Proxy)", "sip_port": 5060, "ip": "10.46.0.1", "status": ims("pcscf")},
                {"name": "I-CSCF (Interrogating)", "sip_port": 5060, "ip": "kamailio-icscf.ims.svc", "status": ims("icscf")},
                {"name": "S-CSCF (Serving/Registrar)", "sip_port": 5060, "ip": "kamailio-scscf.ims.svc", "status": ims("scscf")},
                {"name": "RTPEngine (Media Proxy)", "ng_port": 22222, "media_ports": "20000-20100", "ip": "10.46.0.1",
                 "status": up_down_unknown(rtp_vals)}
            ],
            "charging_engine": {
                "name": "Python Charging Service (SQLite fallback)" if is_python else "Erlang/OTP Telecom Charging Service",
                "port": 8085,
                "node": "127.0.0.1",
                "otp_release": charging_h.get("otp_release"),
                "status": "UP" if charging_h.get("status") == "UP" else ("OFFLINE" if charging_h.get("_offline") else "DOWN")
            },
            "observability": {
                "exporter": "http://172.19.0.2:9100/metrics",
                "prometheus": PROMETHEUS_URL,
                "grafana": GRAFANA_URL,
                "alertmanager": ALERTMANAGER_URL
            }
        }
        self.reply_json(topology)

    def handle_api_system_health(self):
        """Direct health verification of all external dependency endpoints."""
        charging_h = http_get_json(f"{ERLANG_CHARGING_URL}/health", timeout=1.5)
        prom_ready = http_endpoint_ready(f"{PROMETHEUS_URL}/-/ready", timeout=1.5)
        am_ready = http_endpoint_ready(f"{ALERTMANAGER_URL}/-/ready", timeout=1.5)

        self.reply_json({
            "gui_server": "UP",
            "erlang_charging": "UP" if charging_h.get("status") == "UP" else "DOWN",
            "prometheus": "UP" if prom_ready else "DOWN",
            "alertmanager": "UP" if am_ready else "DOWN"
        })

    # ----------------------------------------------------------------------
    # Interactive Actions
    # ----------------------------------------------------------------------

    def handle_action_call_status(self):
        """Return current real-time call status and metrics."""
        st = {"active": False, "state": "IDLE"}
        if os.path.exists(CALL_STATUS_FILE):
            try:
                with open(CALL_STATUS_FILE, "r") as f:
                    st = json.load(f)
            except:
                pass

        # A call that has ended by itself is kept: hang-up reports its result
        with ACTIVE_CALL_LOCK:
            if ACTIVE_CALL_PROCESS and ACTIVE_CALL_PROCESS.poll() is None:
                st["active"] = True
                if st.get("state") in ["IDLE", None]:
                    st["state"] = "CONNECTED"

        self.reply_json(st)

    def handle_action_start_call(self):
        """Start a live interactive or continuous IMS voice call."""
        body = self.read_json_body()
        if body is None:
            return
        caller = normalize_ue(body.get("caller", "1"))
        callee = normalize_ue(body.get("callee", "2"))
        if caller is None or callee is None:
            self.reply_error("caller and callee must be one of ue1, ue2, ue3", status=400)
            return
        if caller == callee:
            self.reply_error("Caller and Callee must be different UEs", status=400)
            return
        try:
            dur_arg = parse_call_duration(body.get("duration", "manual"), allow_manual=True) or "manual"
        except ValueError:
            self.reply_error(f"duration must be 'manual' or a number of seconds between 0 and {MAX_CALL_SECONDS}", status=400)
            return
        script_path = os.path.join(REPO_ROOT, "scripts", "test-ims-call.sh")

        # Clean old flags
        clear_stop_flag()

        global ACTIVE_CALL_PROCESS, ACTIVE_CALL_META
        with ACTIVE_CALL_LOCK:
            if ACTIVE_CALL_PROCESS and ACTIVE_CALL_PROCESS.poll() is None:
                try:
                    run_privileged(["touch", STOP_CALL_FLAG], timeout=5.0)
                    ACTIVE_CALL_PROCESS.wait(timeout=2.0)
                except Exception:
                    pass
            ACTIVE_CALL_PROCESS = popen_privileged(["bash", script_path, caller, callee, dur_arg])
            ACTIVE_CALL_META = {
                "caller": f"ue{caller}",
                "callee": f"ue{callee}",
                "duration": dur_arg,
                "start_time": time.time()
            }

        self.reply_json({
            "success": True,
            "message": f"Interactive IMS call initiated (UE{caller} -> UE{callee})",
            "caller": f"ue{caller}",
            "callee": f"ue{callee}",
            "duration_mode": dur_arg
        })

    def handle_action_hangup_call(self):
        """End the running call with a SIP BYE and report how the call script judged it."""
        try:
            run_privileged(["touch", STOP_CALL_FLAG], timeout=5.0)
        except Exception:
            pass

        global ACTIVE_CALL_PROCESS, ACTIVE_CALL_META
        stdout, success, message = "", False, "No call was running"
        with ACTIVE_CALL_LOCK:
            if ACTIVE_CALL_PROCESS:
                try:
                    stdout, _ = ACTIVE_CALL_PROCESS.communicate(timeout=HANGUP_TIMEOUT)
                    success = ACTIVE_CALL_PROCESS.returncode == 0
                    message = "Call ended and passed its checks" if success else "The call failed, see the log"
                except subprocess.TimeoutExpired:
                    message = "The call did not end in time and was stopped; it may not be billed"
                    for helper in ("run_callee.py", "run_caller.py"):
                        try:
                            run_privileged(["pkill", "-9", "-f", helper], timeout=5.0)
                        except Exception:
                            pass
                ACTIVE_CALL_PROCESS = None
        stdout = stdout or ""

        # Clean active status
        try:
            with open(CALL_STATUS_FILE, "w") as f:
                json.dump({"active": False, "state": "IDLE"}, f)
        except OSError:
            pass

        acc_data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/accounts", timeout=2.0)

        self.reply_json({
            "success": success,
            "message": message,
            **parse_call_output(stdout),
            "raw_output": stdout,
            "accounts": acc_data.get("accounts", [])
        })

    def handle_action_trigger_call(self):
        """Trigger a real IMS SIP/RTP voice call and Erlang charging event with full pair & duration support."""
        body = self.read_json_body()
        if body is None:
            return
        scenario = body.get("scenario", "")
        raw_caller, raw_callee = body.get("caller", ""), body.get("callee", "")
        caller = normalize_ue(raw_caller) if str(raw_caller).strip() else ""
        callee = normalize_ue(raw_callee) if str(raw_callee).strip() else ""
        if caller is None or callee is None:
            self.reply_error("caller and callee must be one of ue1, ue2, ue3", status=400)
            return
        if caller and callee and caller == callee:
            self.reply_error("Caller and Callee must be different UEs", status=400)
            return
        try:
            dur_arg = parse_call_duration(body.get("duration"), allow_manual=False)
        except ValueError:
            self.reply_error(f"duration must be a number of seconds between 0 and {MAX_CALL_SECONDS}", status=400)
            return

        if scenario == "domestic" or (caller == "1" and callee == "2"):
            caller_arg, callee_arg = "1", "2"
            scenario_name = "Domestic Call (UE1 Egypt 602/03 -> UE2 Egypt 602/04)"
        elif scenario == "reverse-domestic" or (caller == "2" and callee == "1"):
            caller_arg, callee_arg = "2", "1"
            scenario_name = "Reverse Domestic Call (UE2 Egypt 602/04 -> UE1 Egypt 602/03)"
        elif scenario == "roaming" or (caller == "1" and callee == "3"):
            caller_arg, callee_arg = "1", "3"
            scenario_name = "Inter-PLMN Roaming Call (UE1 Egypt 602/03 -> UE3 Bosnia 218/90)"
        elif scenario == "reverse-roaming" or (caller == "3" and callee == "1"):
            caller_arg, callee_arg = "3", "1"
            scenario_name = "Reverse Roaming Call (UE3 Bosnia 218/90 -> UE1 Egypt 602/03)"
        elif scenario in ["cross-plmn-23", "ue2-ue3"] or (caller == "2" and callee == "3"):
            caller_arg, callee_arg = "2", "3"
            scenario_name = "Cross-PLMN Roaming Call (UE2 Egypt 602/04 -> UE3 Bosnia 218/90)"
        elif scenario in ["cross-plmn-32", "ue3-ue2"] or (caller == "3" and callee == "2"):
            caller_arg, callee_arg = "3", "2"
            scenario_name = "Cross-PLMN Roaming Call (UE3 Bosnia 218/90 -> UE2 Egypt 602/04)"
        else:
            caller_arg, callee_arg = "1", "2"
            scenario_name = "Domestic Call (UE1 Egypt 602/03 -> UE2 Egypt 602/04)"

        script_path = os.path.join(REPO_ROOT, "scripts", "test-ims-call.sh")
        argv = ["bash", script_path, caller_arg, callee_arg] + ([dur_arg] if dur_arg else [])

        # Dynamic timeout based on requested duration
        req_dur = float(dur_arg) if dur_arg else 1.0
        timeout_limit = max(req_dur + 20.0, 30.0)

        try:
            res = run_privileged(argv, timeout=timeout_limit)
            stdout = res.stdout
            success = (res.returncode == 0) and ("PASSED" in stdout or "ALL IMS REGISTRATIONS" in stdout)

            # Get updated accounts
            acc_data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/accounts", timeout=2.0)

            self.reply_json({
                "success": success,
                "scenario": scenario_name,
                **parse_call_output(stdout),
                "raw_output": stdout if stdout else res.stderr,
                "accounts": acc_data.get("accounts", [])
            })
        except subprocess.TimeoutExpired:
            self.reply_error(f"Call execution timed out after {timeout_limit}s", status=504)
        except Exception as e:
            self.reply_error(f"Execution error: {str(e)}", status=500)

    def handle_action_topup(self):
        """Top up / Recharge account balance on Erlang charging engine with idempotency support."""
        body = self.read_json_body()
        if body is None:
            return
        account_id = body.get("account_id")
        amount = body.get("amount")
        desc = body.get("description", "Operator Balance Credit")
        ref_id = body.get("reference_id") or body.get("idempotency_key") or body.get("ref_id")
        currency = body.get("currency")

        if not isinstance(account_id, str) or not account_id or amount is None:
            self.reply_error("account_id and amount are required", status=400)
            return

        if currency is not None and (not isinstance(currency, str) or currency.upper() != "LAB"):
            self.reply_error(f"Unsupported currency '{currency}'. Only 'LAB' currency is supported.", status=400)
            return

        try:
            if isinstance(amount, bool):
                raise TypeError("bool is not an amount")
            amt_float = float(amount)
            if math.isnan(amt_float) or math.isinf(amt_float):
                self.reply_error("Amount must be a finite number", status=400)
                return
            if amt_float <= 0:
                self.reply_error("Amount must be greater than 0", status=400)
                return
        except (ValueError, TypeError):
            self.reply_error("Invalid amount number", status=400)
            return

        payload = {"amount": amt_float, "description": desc}
        if ref_id:
            payload["reference_id"] = str(ref_id)

        url = f"{ERLANG_CHARGING_URL}/v1/accounts/{urllib.parse.quote(account_id, safe='')}/topup"
        data, status = http_post_json(url, payload)
        self.reply_json(data, status=status)

    def handle_action_quote(self):
        """Calculate rate quote on Erlang charging engine."""
        body = self.read_json_body()
        if body is None:
            return
        account_id = body.get("account_id", "acc-ue1")
        destination = body.get("destination", "domestic")
        service_type = body.get("service_type", "voice")
        dnn = body.get("dnn")

        raw_duration = body.get("duration", 60.0)
        try:
            if isinstance(raw_duration, bool):
                raise TypeError("bool is not a duration")
            duration = float(raw_duration)
            if not math.isfinite(duration) or duration < 0:
                raise ValueError("negative duration")
        except (ValueError, TypeError):
            # Same rule as the charging API's quote endpoint: a non-negative number.
            self.reply_error("duration must be a non-negative number", status=400)
            return

        url = f"{ERLANG_CHARGING_URL}/v1/rating/quote"
        payload = {
            "account_id": str(account_id),
            "destination": str(destination),
            "service_type": str(service_type),
            "duration": duration
        }
        if dnn:
            # Data tariffs are DNN-specific (internet / ims); without a DNN the
            # charging API only matches DNN-agnostic tariffs.
            payload["dnn"] = str(dnn)
        data, status = http_post_json(url, payload)
        self.reply_json(data, status=status)

    def handle_action_reconcile(self):
        """Trigger instant double-entry financial reconciliation."""
        data = http_get_json(f"{ERLANG_CHARGING_URL}/v1/reconciliation", timeout=3.0)
        self.reply_json(data)

    def handle_action_measure_kpis(self):
        """Run measure-kpis.sh and return exact RFC 3550 & ITU-T G.107 telemetry."""
        script_path = os.path.join(REPO_ROOT, "scripts", "measure-kpis.sh")
        try:
            res = run_privileged(["bash", script_path, "--json"], timeout=120.0)
            # The script prints the JSON report and exits 1 when a KPI missed its target.
            try:
                data = json.loads(res.stdout)
            except ValueError:
                data = None
            if data:
                self.reply_json({"success": True, "all_passed": res.returncode == 0, "kpi_reports": data})
                return
            self.reply_error(f"KPI measurement failed: {res.stderr or res.stdout}", status=500)
        except Exception as e:
            self.reply_error(f"Measurement execution error: {str(e)}", status=500)

    # ----------------------------------------------------------------------
    # Static File Serving
    # ----------------------------------------------------------------------

    def serve_static(self, path):
        """Serve frontend static files (HTML, CSS, JS, Images)."""
        if path in ["", "/", "/index.html"]:
            filepath = os.path.join(STATIC_DIR, "index.html")
            mime_type = "text/html"
        else:
            rel_path = path.lstrip("/")
            filepath = os.path.join(STATIC_DIR, rel_path)
            if filepath.endswith(".css"):
                mime_type = "text/css"
            elif filepath.endswith(".js"):
                mime_type = "application/javascript"
            elif filepath.endswith(".png"):
                mime_type = "image/png"
            elif filepath.endswith(".jpg") or filepath.endswith(".jpeg"):
                mime_type = "image/jpeg"
            elif filepath.endswith(".webp"):
                mime_type = "image/webp"
            elif filepath.endswith(".svg"):
                mime_type = "image/svg+xml"
            elif filepath.endswith(".json"):
                mime_type = "application/json"
            else:
                mime_type = "text/plain"

        # Prevent directory traversal
        real_filepath = os.path.realpath(filepath)
        real_static_dir = os.path.realpath(STATIC_DIR)
        inside_static = os.path.commonpath([real_filepath, real_static_dir]) == real_static_dir
        if not inside_static or not os.path.isfile(real_filepath):
            # Fallback to index.html for SPA routing
            index_path = os.path.join(STATIC_DIR, "index.html")
            if os.path.exists(index_path):
                self.serve_file(index_path, "text/html")
            else:
                self.reply_error("File not found", status=404)
            return

        self.serve_file(real_filepath, mime_type)

    def serve_file(self, filepath, mime_type):
        try:
            with open(filepath, "rb") as f:
                content = f.read()
            if mime_type == "text/html":
                # Hand the CSRF token to the same-origin page (js/app.js reads it).
                content = content.replace(b"</head>", CSRF_META + b"\n</head>", 1)
            self.send_response(200)
            self.send_header("Content-Type", mime_type)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        except Exception as e:
            self.reply_error(f"Failed to read file: {str(e)}", status=500)


def main():
    refusal = bind_rejection(HOST, ALLOW_REMOTE)
    if refusal:
        print(f"[✗] {refusal}", file=sys.stderr)
        sys.exit(2)
    print("=" * 70)
    print("  Open Telecom Lab — Telecom Operations & Revenue Control Center")
    print("=" * 70)
    print(f"  [+] HTTP Server listening on: http://{HOST}:{PORT}")
    print(f"  [+] Erlang Charging Backend:  {ERLANG_CHARGING_URL}")
    print(f"  [+] Prometheus Telemetry:     {PROMETHEUS_URL}")
    print(f"  [+] Alertmanager:             {ALERTMANAGER_URL}")
    print(f"  [+] Grafana Proxy:            {GRAFANA_URL}")
    if not is_loopback_host(HOST):
        print(f"  [!] GUI_ALLOW_REMOTE=1: the unauthenticated API is reachable on {HOST}:{PORT}")
        print(f"  [!] Accepted Host headers: {', '.join(sorted(ALLOWED_HOSTS))}")
    print("=" * 70)

    server = ThreadedHTTPServer((HOST, PORT), TelecomApiHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[+] Shutting down Telecom Control Center GUI server...")
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
