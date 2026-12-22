#!/usr/bin/env python3
"""
==============================================================================
Open Telecom Lab — Revenue & Charging REST API Daemon
==============================================================================
Provides high-fidelity 3GPP/BSS compliant charging REST endpoints on port 8085:
  - Account balance management (available, reserved, consumed)
  - Real-time rating quotes for domestic and roaming traffic
  - Double-entry immutable transaction journal
  - Financial reconciliation audit (zero-anomaly verification)
  - Health and telemetry metrics
==============================================================================
"""

import os
import sys
import json
import math
import re
import time
import sqlite3
import ipaddress
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from src.charging.models import ORIGINATING, TERMINATING, TERMINATING_SUFFIX, leg_key  # noqa: E402
from src.charging.rating_engine import calculate_charge  # noqa: E402
from src.charging import (
    Database, RatingEngine, BalanceManager, ReconciliationEngine,
    UsageEvent, RatedEvent, Transaction, Account, Tariff
)

PORT = int(os.environ.get("CHARGING_PORT", 8085))
# The API is unauthenticated (anyone who can reach it can credit accounts), so it
# listens on loopback only. A non-loopback CHARGING_HOST additionally requires
# CHARGING_ALLOW_REMOTE=1; the server refuses to start otherwise.
HOST = os.environ.get("CHARGING_HOST", "127.0.0.1")
ALLOW_REMOTE = os.environ.get("CHARGING_ALLOW_REMOTE", "").strip() == "1"

db = Database()
rating_engine = RatingEngine(db)
balance_manager = BalanceManager(db)
reconcile_engine = ReconciliationEngine(db)


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def is_loopback_host(host):
    host = (host or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def bind_rejection(host, allow_remote):
    """Error message when binding to ``host`` would expose the API unintentionally, else None."""
    if is_loopback_host(host) or allow_remote:
        return None
    return (f"Refusing to listen on {host}: the charging API is unauthenticated. Keep the default "
            "CHARGING_HOST=127.0.0.1, or set CHARGING_ALLOW_REMOTE=1 to accept exposing it on that "
            "interface (and list the names clients use in CHARGING_ALLOWED_HOSTS).")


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
    """Host header values served: loopback names, the bind address and CHARGING_ALLOWED_HOSTS."""
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    if bind_host and bind_host not in ("0.0.0.0", "::"):
        hosts.add(host_entry(bind_host, port))
    for item in (extra or "").split(","):
        entry = host_entry(item, port)
        if entry:
            hosts.add(entry)
    return hosts


ALLOWED_HOSTS = allowed_host_headers(PORT, HOST, os.environ.get("CHARGING_ALLOWED_HOSTS", ""))


class InvalidField(ValueError):
    """A request field is present but not a usable value (HTTP 400)."""


MAX_QUANTITY = 1.0e15  # larger numbers lose precision; the Erlang engine has the same limit
NUMBER_TEXT = re.compile(r"[+-]?[0-9]+(\.[0-9]+([eE][+-]?[0-9]+)?)?")


def parse_number(body, keys, default=None, required=False, allow_zero=True):
    """Reads the first present key in ``keys`` as a finite, non-negative float.

    JSON numbers and numeric strings are accepted. Missing values return
    ``default`` (or raise when ``required``); anything non-numeric, negative,
    NaN or infinite raises InvalidField instead of being coerced.
    """
    for key in keys:
        value = body.get(key)
        if value is None:
            continue
        # Text must be a plain decimal; float() alone would also take "1e1", "1_0" and ".5"
        if isinstance(value, str):
            value = float(value) if NUMBER_TEXT.fullmatch(value.strip()) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidField(f"Invalid numeric field: {key}")
        number = value
        if not 0 <= number <= MAX_QUANTITY or (number == 0 and not allow_zero):
            raise InvalidField(f"Invalid numeric field: {key}")
        return float(number)
    if required:
        raise InvalidField(f"Missing required field: {keys[0]}")
    return default


def optional_text(body, key, numbers=True):
    """The field as text, or None when it is missing or null. Ids may be sent as numbers."""
    value = body.get(key)
    if numbers and isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if value is not None and not isinstance(value, str):
        raise InvalidField(f"Invalid field: {key}")
    return value


def service_type(body):
    value = optional_text(body, "service_type", numbers=False)
    return "voice" if value is None else value


class ChargingApiHandler(BaseHTTPRequestHandler):

    def end_headers(self):
        # No CORS headers: this API is called by local services and scripts, never
        # by web pages, so browsers must not be allowed to read it cross-origin.
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def request_rejection(self):
        """Return (status, message) for requests that must be refused, else None.

        Legitimate clients (the Control Center backend, call and verify scripts)
        are not browsers: they send no Origin / Sec-Fetch-Site headers and use a
        loopback Host. Anything carrying a browser cross-site signal is refused,
        which blocks CSRF (including body-less and text/plain form POSTs) and
        DNS rebinding.
        """
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in ALLOWED_HOSTS:
            return 403, f"Host '{host}' is not served here; add it to CHARGING_ALLOWED_HOSTS if clients use that name"
        origin = self.headers.get("Origin")
        if origin is not None and origin.strip().lower() not in (f"http://{host}", f"https://{host}"):
            return 403, "Cross-origin browser requests are not accepted by the charging API"
        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site and fetch_site not in ("same-origin", "none"):
            return 403, "Cross-site browser requests are not accepted by the charging API"
        if self.command == "POST":
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return 400, "Invalid Content-Length"
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if length > 0 and ctype != "application/json":
                return 415, "Request bodies must be sent as application/json"
        return None

    def guard(self):
        rejection = self.request_rejection()
        if rejection is None:
            return True
        self.reply_error(rejection[1], rejection[0])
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
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        except ValueError:
            raise InvalidField("Malformed JSON payload")
        if not isinstance(body, dict):
            raise InvalidField("Invalid JSON body format")
        return body

    def do_GET(self):
        if not self.guard():
            return
        balance_manager.expire_reservations()
        url_path = self.path.split("?")[0].rstrip("/")
        if not url_path:
            url_path = "/"

        if url_path == "/":
            self.reply_json({
                "service": "ALLO Charging Engine",
                "version": "1.0.0",
                "status": "UP",
                "endpoints": {
                    "health": "GET /health",
                    "accounts": "GET /v1/accounts",
                    "tariffs": "GET /v1/tariffs",
                    "reconciliation": "GET /v1/reconciliation",
                    "rating_quote": "POST /v1/rating/quote",
                    "charge_call": "POST /v1/charging/events",
                    "reserve": "POST /v1/charging/reserve",
                    "consume": "POST /v1/charging/consume",
                    "metrics": "GET /metrics"
                }
            })
        elif url_path == "/health":
            self.handle_health()
        elif url_path == "/v1/accounts":
            self.handle_get_accounts()
        elif url_path == "/v1/tariffs":
            self.handle_get_tariffs()
        elif url_path == "/v1/reconciliation":
            self.handle_reconciliation()
        elif url_path.startswith("/v1/accounts/"):
            parts = [p for p in url_path.split("/") if p]
            # parts: ['v1', 'accounts', 'acc-ue1', 'transactions'] -> len is 4
            if len(parts) == 4 and parts[3] == "balance":
                self.handle_get_account_balance(parts[2])
            elif len(parts) == 4 and parts[3] == "transactions":
                self.handle_get_account_transactions(parts[2])
            elif len(parts) == 3:
                self.handle_get_account_balance(parts[2])
            else:
                self.reply_error("Endpoint not found", 404)
        elif url_path == "/metrics":
            self.handle_metrics()
        else:
            self.reply_error("Endpoint not found", 404)

    def do_POST(self):
        if not self.guard():
            return
        try:
            balance_manager.expire_reservations()
            self.route_post()
        except InvalidField as e:
            self.reply_error(str(e), 400)
        except Exception as e:  # keep the client informed instead of dropping the connection
            self.log_error("Unhandled error on POST %s: %r", self.path, e)
            self.reply_error("Internal charging error", 500)

    def route_post(self):
        url_path = self.path.split("?")[0].rstrip("/")

        if url_path == "/v1/rating/quote":
            self.handle_rating_quote()
        elif url_path in ["/v1/charging/events", "/v1/charging/call"]:
            self.handle_charge_call()
        elif url_path == "/v1/charging/reserve":
            self.handle_reserve()
        elif url_path == "/v1/charging/consume":
            self.handle_consume()
        elif url_path == "/v1/charging/refund":
            self.handle_refund()
        elif url_path.startswith("/v1/accounts/"):
            parts = [p for p in url_path.split("/") if p]
            if len(parts) == 4 and parts[3] in ["topup", "recharge"]:
                self.handle_topup(parts[2])
            else:
                self.reply_error("Endpoint not found", 404)
        else:
            self.reply_error("Endpoint not found", 404)

    # Handlers
    def handle_health(self):
        # Identify the implementation truthfully: this is the Python fallback,
        # not the Erlang/OTP service, and it persists to SQLite.
        self.reply_json({
            "status": "UP",
            "service": "charging-python",
            "implementation": "python-fallback",
            "persistence": "sqlite",
            "version": "1.0.0",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        })

    def handle_get_accounts(self):
        with db.get_connection() as con:
            cur = con.cursor()
            cur.execute("SELECT * FROM charging_accounts ORDER BY id ASC;")
            rows = [dict(r) for r in cur.fetchall()]

        accounts = []
        for r in rows:
            accounts.append({
                "account_id": r["id"],
                "name": r["name"],
                "imsi": r["imsi"],
                "msisdn": r.get("msisdn", ""),
                "sip_uri": r.get("sip_uri", ""),
                "plmn": r["plmn"],
                "serving_plmn": r.get("serving_plmn"),
                "rate_plan": r["rate_plan"],
                "balance_available": round(float(r["balance_available"]), 4),
                "balance_reserved": round(float(r["balance_reserved"]), 4),
                "balance_consumed": round(float(r["balance_consumed"]), 4),
                "currency": r.get("currency", "LAB"),
                "status": r.get("status", "ACTIVE"),
                "created_at": r.get("created_at", ""),
                "updated_at": r.get("updated_at", "")
            })
        self.reply_json({"accounts": accounts, "count": len(accounts)})

    def handle_get_account_balance(self, account_id):
        acc = balance_manager.get_account(account_id)
        if not acc:
            self.reply_error("Account not found", 404)
            return
        self.reply_json({
            "account_id": acc.id,
            "name": acc.name,
            "imsi": acc.imsi,
            "msisdn": acc.msisdn,
            "sip_uri": acc.sip_uri,
            "plmn": acc.plmn,
            "serving_plmn": acc.serving_plmn,
            "rate_plan": acc.rate_plan,
            "balance_available": round(acc.balance_available, 4),
            "balance_reserved": round(acc.balance_reserved, 4),
            "balance_consumed": round(acc.balance_consumed, 4),
            "currency": acc.currency,
            "status": acc.status
        })

    def handle_get_account_transactions(self, account_id):
        acc = balance_manager.get_account(account_id)
        if not acc:
            self.reply_error("Account not found", 404)
            return

        with db.get_connection() as con:
            cur = con.cursor()
            cur.execute("""
            SELECT * FROM charging_transactions 
            WHERE account_id = ? ORDER BY created_at DESC;
            """, (acc.id,))
            rows = [dict(r) for r in cur.fetchall()]

        txs = []
        for r in rows:
            txs.append({
                "transaction_id": r["id"],
                "account_id": r["account_id"],
                "transaction_type": r["transaction_type"],
                "amount": round(float(r["amount"]), 4),
                "balance_before": round(float(r["balance_before"]), 4),
                "balance_after": round(float(r["balance_after"]), 4),
                "reference_type": r.get("reference_type", ""),
                "reference_id": r.get("reference_id", ""),
                "description": r.get("description", ""),
                "created_at": r.get("created_at", "")
            })
        self.reply_json({"account_id": acc.id, "transactions": txs, "count": len(txs)})

    def handle_get_tariffs(self):
        with db.get_connection() as con:
            cur = con.cursor()
            cur.execute("SELECT * FROM tariffs ORDER BY id ASC;")
            rows = [dict(r) for r in cur.fetchall()]

        tariffs = []
        for r in rows:
            tariffs.append({
                "tariff_id": r["id"],
                "rate_plan_id": r["rate_plan_id"],
                "service_type": r["service_type"],
                "destination_type": r["destination_type"],
                "dnn": r.get("dnn", "any"),
                "setup_charge": round(float(r["setup_charge"]), 4),
                "unit_rate": round(float(r["unit_rate"]), 4),
                "unit_size": int(r["unit_size"]),
                "min_units": int(r["min_units"]),
                "granularity_units": int(r["granularity_units"]),
                "rounding_policy": r.get("rounding_policy", "CEIL")
            })
        self.reply_json({"tariffs": tariffs, "count": len(tariffs)})

    def handle_reconciliation(self):
        report = reconcile_engine.run_reconciliation()
        # Ensure parity with Erlang reconciliation format
        status = "PASS" if report.get("status") == "PASS" else "FAIL"
        anomalies = report.get("anomalies", [])
        self.reply_json({
            "status": status,
            "accounts_audited": report.get("accounts_audited", 0),
            "total_available": report.get("total_available_balance", 0.0),
            "total_reserved": report.get("total_reserved_balance", 0.0),
            "total_consumed": report.get("total_consumed_balance", 0.0),
            "total_topups": report.get("total_topup_credit", 0.0),
            "anomalies_count": len(anomalies),
            "anomalies": anomalies,
            "account_details": []
        })

    def handle_rating_quote(self):
        body = self.read_json_body()
        acc_id = optional_text(body, "account_id")
        if acc_id is None:
            self.reply_error("Missing required field: account_id", 400)
            return

        account = balance_manager.get_account(acc_id)
        if not account:
            self.reply_error("Account not found", 404)
            return

        dest = body.get("destination", "domestic")
        service = service_type(body)
        dnn = optional_text(body, "dnn", numbers=False)
        duration = parse_number(body, ["duration", "units"], default=0.0)

        # Same classification rule as the Erlang service: the price class is where the
        # subscriber is served. "roaming_vplmn" asks what a home subscriber would pay abroad.
        dest = "roaming_vplmn" if account.is_roaming or dest == "roaming_vplmn" else "domestic"

        # Match tariff, preferring exact destination and DNN over 'any' rules
        with db.get_connection() as con:
            cur = con.cursor()
            cur.execute("""
            SELECT * FROM tariffs
            WHERE rate_plan_id = ? AND service_type = ?
              AND (destination_type = ? OR destination_type = 'any')
              AND (dnn = ? OR dnn = 'any')
            ORDER BY (destination_type = ?) DESC, (dnn = ?) DESC, id ASC;
            """, (account.rate_plan, service, dest, dnn, dest, dnn))
            row = cur.fetchone()

        if not row:
            self.reply_error("Rating failed: tariff_not_found", 400)
            return

        t = dict(row)
        billable, setup_charge, usage_charge, total_charge = calculate_charge(Tariff(**t), duration)

        self.reply_json({
            "account_id": account.id,
            "tariff_id": t["id"],
            "service_type": service,
            "destination_type": dest,
            "source_units": duration,
            "billable_units": billable,
            "setup_charge": setup_charge,
            "usage_charge": usage_charge,
            "total_charge": total_charge,
            "currency": "LAB",
            "explanation": f"Rated under {t['id']}: setup {setup_charge} + {billable} units @ {t['unit_rate']} = {total_charge} LAB"
        })

    def handle_topup(self, account_id):
        body = self.read_json_body()
        amount = parse_number(body, ["amount"], required=True, allow_zero=False)
        description = body.get("description", "Manual Account Topup")
        reference_id = (optional_text(body, "reference_id") or optional_text(body, "idempotency_key")
                        or optional_text(body, "ref_id"))

        ok, msg, tx = balance_manager.topup_account(account_id, amount, description, reference_id)
        if not ok:
            self.reply_error(msg, 404 if "not found" in msg else 400)
            return

        acc = balance_manager.get_account(account_id)
        self.reply_json({
            "account_id": acc.id,
            "name": acc.name,
            "balance_available": round(acc.balance_available, 4),
            "balance_reserved": round(acc.balance_reserved, 4),
            "balance_consumed": round(acc.balance_consumed, 4),
            "currency": acc.currency,
            "status": acc.status,
            "transaction_id": tx.id if tx else "",
            "idempotent_replay": msg.startswith("Idempotent")
        })

    def read_leg_request(self, id_fields=("session_id",)):
        """Body, session id, leg and idempotency key of a charging request."""
        body = self.read_json_body()
        session_id = next((v for v in (optional_text(body, k) for k in id_fields) if v is not None), None)
        if not session_id:
            raise InvalidField(f"Missing required field: {' or '.join(id_fields)}")
        if TERMINATING_SUFFIX in session_id:
            raise InvalidField("Invalid field: session_id")
        leg = optional_text(body, "leg")
        if leg not in (None, ORIGINATING, TERMINATING):
            raise InvalidField("Invalid field: leg")
        return body, session_id, leg

    def reply_refusal(self, msg):
        """Maps a refusal of the balance manager to the status code the Erlang service uses."""
        for text, status in (("Insufficient", 402), ("not found", 404), ("does not match", 403),
                             ("not active", 403), ("Duplicate", 409), ("already", 409)):
            if text in msg:
                self.reply_error(msg, status)
                return
        self.reply_error(msg, 400)

    def handle_reserve(self):
        body, session_id, leg = self.read_leg_request()
        account_id = optional_text(body, "account_id")
        if account_id is None:
            raise InvalidField("Missing required field: account_id")
        amount = parse_number(body, ["estimated_amount", "amount"], required=True, allow_zero=False)
        account = rating_engine.lookup_account_by_identifier(account_id)
        if not account:
            self.reply_error("Account not found", 404)
            return

        leg = leg or ORIGINATING
        ok, msg, res = balance_manager.reserve_balance(account.id, amount, leg_key(session_id, leg),
                                                       service_type(body))
        if not ok:
            self.reply_refusal(msg)
            return
        acc = balance_manager.get_account(account.id)
        self.reply_json({
            "reservation_id": res.id,
            "account_id": res.account_id,
            "session_id": session_id,
            "leg": leg,
            "reserved_amount": res.reserved_amount,
            "available_balance": round(acc.balance_available, 4),
            "reserved_balance": round(acc.balance_reserved, 4),
            "status": res.status
        })

    def close_reservation(self, close):
        """Shared by consume and refund: ``close(reservation, account_id)`` does the work."""
        body, session_id, leg = self.read_leg_request()
        account_id = optional_text(body, "account_id")
        if account_id is None:
            raise InvalidField("Missing required field: account_id")
        res = balance_manager.find_reservation(leg_key(session_id, leg or ORIGINATING))
        account = rating_engine.lookup_account_by_identifier(account_id)
        if not res or not account:
            self.reply_error("Account not found" if res else "Active reservation not found", 404)
            return
        ok, msg, tx = close(body, res, account.id)
        if not ok:
            self.reply_refusal(msg)
            return
        acc = balance_manager.get_account(account.id)
        self.reply_json({
            "session_id": session_id,
            "leg": leg or ORIGINATING,
            "account_id": acc.id,
            "transaction_id": tx.id,
            "available_balance": round(acc.balance_available, 4),
            "reserved_balance": round(acc.balance_reserved, 4),
            "consumed_balance": round(acc.balance_consumed, 4),
            **({"status": "CONSUMED", "charged_amount": abs(tx.amount), "actual_charge": abs(tx.amount)}
               if tx.transaction_type == "CHARGE" else
               {"status": "RELEASED", "refunded_amount": res.reserved_amount})
        })

    def handle_consume(self):
        self.close_reservation(lambda body, res, account_id: balance_manager.consume_reservation(
            res.id, parse_number(body, ["actual_charge", "amount"], required=True), res.session_id, account_id))

    def handle_refund(self):
        self.close_reservation(lambda body, res, account_id: balance_manager.release_reservation(res.id, account_id))

    def resolve_payer(self, leg, account_id, caller, callee):
        """(account, None) or (None, reason). The caller pays the originating leg, the callee the
        terminating one. An unknown caller is refused on both: the recipient never pays instead."""
        lookup = rating_engine.lookup_account_by_identifier
        if caller and not lookup(caller):
            return None, "Account not found"
        party_id = callee if leg == TERMINATING else caller
        party = lookup(party_id)
        if account_id is None:
            return (party, None) if party else (None, "Account not found")
        account = lookup(account_id)
        if not account:
            return None, "Account not found"
        if party_id and (not party or party.id != account.id):
            return None, f"Account '{account.id}' does not match the {leg} party of this call"
        return account, None

    def handle_charge_call(self):
        """Bills one leg of a call, or one data session (docs/charging/charging-rules.md)."""
        body, session_id, leg = self.read_leg_request(("session_id", "call_id"))
        account_id = optional_text(body, "account_id")
        caller = optional_text(body, "caller", numbers=False)
        callee = optional_text(body, "callee", numbers=False)
        service = service_type(body)
        lookup = rating_engine.lookup_account_by_identifier

        if service != "voice":
            leg = ORIGINATING
        elif leg is None:
            account, callee_acc, caller_acc = lookup(account_id), lookup(callee), lookup(caller)
            is_callee = account and callee_acc and account.id == callee_acc.id
            leg = TERMINATING if is_callee and not (caller_acc and caller_acc.id == account.id) else ORIGINATING
        key = leg_key(session_id, leg)
        payer, problem = self.resolve_payer(leg, account_id, caller, callee)

        # A replay is answered from the first charge, even if the account no longer resolves.
        previous = balance_manager.find_charge(key, payer.id if payer else None)
        if previous:
            self.reply_charge("EXISTING", session_id, leg, previous.account_id, abs(previous.amount), previous.id)
            return
        if not payer:
            self.reply_error(problem, 403 if "does not match" in problem else 404)
            return

        quantity = parse_number(body, ["duration", "duration_seconds", "units"], required=True)
        dnn = optional_text(body, "dnn", numbers=False)
        hold = balance_manager.find_reservation(key)
        hold = hold if hold and hold.status == "ACTIVE" else None
        if hold and hold.account_id != payer.id:
            self.reply_error("Account does not match the reservation of this session", 403)
            return
        if service == "data" and not dnn:
            raise InvalidField("Missing required field: dnn")

        is_data = service == "data"
        rated = rating_engine.rate_event(UsageEvent(
            id=key, source="api", service_type=service, leg=leg, caller_id=payer.id, callee_id=payer.id,
            dnn=dnn, duration_seconds=0 if is_data else quantity,
            bytes_downloaded=math.ceil(quantity) if is_data else 0))
        if rated.rating_status == "NOT_CHARGED" or quantity == 0:
            if hold:
                balance_manager.release_reservation(hold.id)
            self.reply_charge("NOT_CHARGED", session_id, leg, payer.id, 0.0, tariff_id="NONE",
                              explanation="Not charged: unanswered or zero-length usage" if quantity == 0
                              else rated.rating_explanation)
            return
        if rated.rating_status != "RATED":
            self.reply_error(rated.rejection_reason or "Rating failed", 400)
            return

        ok, msg, tx = balance_manager.debit_account(payer.id, rated)
        if not ok:
            self.reply_refusal(msg)
            return
        self.reply_charge("EXISTING" if msg.startswith("Idempotent") else "CHARGED", session_id, leg,
                          tx.account_id, abs(tx.amount), tx.id, tariff_id=rated.tariff_id,
                          destination_type=rated.destination_type, billable_units=rated.billable_units,
                          explanation=rated.rating_explanation or "")

    def reply_charge(self, status, session_id, leg, account_id, charged, transaction_id=None, **details):
        acc = balance_manager.get_account(account_id)
        reply = {
            "status": status,
            "session_id": session_id,
            "leg": leg,
            "account_id": account_id,
            "charged_amount": charged,
            "total_charge": charged,
            "available_balance": round(acc.balance_available, 4),
            "consumed_balance": round(acc.balance_consumed, 4),
            "currency": acc.currency,
            **details
        }
        if transaction_id:
            reply["transaction_id"] = transaction_id
        self.reply_json(reply)

    def handle_metrics(self):
        with db.get_connection() as con:
            cur = con.cursor()
            cur.execute("SELECT SUM(balance_available) as a, SUM(balance_reserved) as r, SUM(balance_consumed) as c FROM charging_accounts;")
            row = cur.fetchone()
            cur.execute("SELECT COUNT(*) FROM charging_transactions;")
            tx_count = cur.fetchone()[0]

        a = round(float(row["a"] or 0), 4)
        r = round(float(row["r"] or 0), 4)
        c = round(float(row["c"] or 0), 4)

        metrics = f"""# HELP charging_revenue_total Total revenue charged to accounts
# TYPE charging_revenue_total counter
charging_revenue_total {c}
# HELP charging_balance_available Total available subscriber balance
# TYPE charging_balance_available gauge
charging_balance_available {a}
# HELP charging_balance_reserved Total reserved subscriber balance
# TYPE charging_balance_reserved gauge
charging_balance_reserved {r}
# HELP charging_transactions_total Total number of transactions
# TYPE charging_transactions_total counter
charging_transactions_total {tx_count}
"""
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(metrics.encode("utf-8"))))
        self.end_headers()
        self.wfile.write(metrics.encode("utf-8"))


def run():
    refusal = bind_rejection(HOST, ALLOW_REMOTE)
    if refusal:
        print(f"[✗] {refusal}", file=sys.stderr)
        sys.exit(2)
    server = ThreadedHTTPServer((HOST, PORT), ChargingApiHandler)
    print(f"[*] Telecom Charging REST API daemon running on http://{HOST}:{PORT}")
    if not is_loopback_host(HOST):
        print(f"[!] CHARGING_ALLOW_REMOTE=1: the unauthenticated API is reachable on {HOST}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    run()
