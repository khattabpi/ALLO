"""Consistency tests for the monitoring stack.

* Kubernetes runs the exporter copy embedded in k8s/monitoring/telecom-exporter.yaml;
  it must be byte-identical to scripts/telecom-exporter.py (the documented source).
* The exporter output must be valid Prometheus text exposition: one malformed
  line makes Prometheus reject the whole scrape.
* With nothing observable (no cluster, no UERANSIM), network functions must be
  reported down, never up, and every metric an alert rule or Grafana panel uses
  must still have samples.

Run from the repository root:  python3 -m unittest discover -s tests -v
No cluster, network service or root access is needed: every external command
the exporter runs is replaced by a stub that fails.
"""
import importlib.util
import json
import math
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXPORTER = os.path.join(REPO_ROOT, "scripts", "telecom-exporter.py")
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))
import ims_checks  # noqa: E402

MONITORING = os.path.join(REPO_ROOT, "k8s", "monitoring")

METRIC = r'[a-zA-Z_:][a-zA-Z0-9_:]*'
LABEL = r'[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\\n]|\\.)*"'
SAMPLE_RE = re.compile(rf'^({METRIC})(\{{{LABEL}(?:,{LABEL})*\}})? (\S+)$')
TYPE_RE = re.compile(rf'^# TYPE ({METRIC}) (counter|gauge|histogram|summary|untyped)$')
HELP_RE = re.compile(rf'^# HELP ({METRIC}) .*$')

# Tokens in PromQL / Grafana expressions that are not metric names.
PROMQL_KEYWORDS = {
    "sum", "rate", "irate", "increase", "by", "on", "without", "ignoring", "group_left",
    "group_right", "avg", "min", "max", "count", "absent", "and", "or", "unless", "bool",
    "offset", "histogram_quantile", "time", "vector", "scalar", "clamp_min", "clamp_max",
    "round", "abs", "delta", "deriv", "topk", "bottomk", "avg_over_time", "max_over_time",
    "min_over_time", "sum_over_time", "count_over_time", "changes", "resets", "sort",
    "sort_desc", "ceil", "floor", "label_replace", "predict_linear", "quantile",
}
NOT_FROM_EXPORTER = {"up", "ALERTS", "ALERTS_FOR_STATE"}


def read_text(path):
    with open(path) as f:
        return f.read()


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def load_exporter():
    """Import the exporter with every external dependency unavailable."""
    os.environ["RTPENGINE_HOST"] = "127.0.0.1"
    os.environ["RTPENGINE_PORT"] = str(free_udp_port())
    os.environ["PCSCF_HOST"] = "127.0.0.1"
    os.environ["PCSCF_PORT"] = str(free_udp_port())
    os.environ["KPI_FILE"] = os.path.join(tempfile.gettempdir(), "allo-test-no-such-kpi-file.json")
    spec = importlib.util.spec_from_file_location("allo_exporter_under_test", EXPORTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def no_cluster(cmd, *args, **kwargs):
        # kubectl / docker / ip netns fail with no output; counting commands
        # (pgrep -c, grep -c) print 0 and exit 1 when nothing matches.
        text = str(cmd)
        counting = text.startswith("pgrep -c") or "grep -c" in text
        return subprocess.CompletedProcess(cmd, 1, stdout="0\n" if counting else "", stderr="")

    module.subprocess = types.SimpleNamespace(run=no_cluster)
    return module


def metric_names(expr):
    expr = re.sub(r'\{[^}]*\}', "", expr)          # label matchers
    expr = re.sub(r'"[^"]*"', "", expr)            # string literals
    expr = re.sub(r'\[[^\]]*\]', "", expr)         # range selectors
    expr = re.sub(r'\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)', "", expr)
    names = set()
    for token in re.findall(METRIC, expr):
        if token in PROMQL_KEYWORDS or token.startswith("$") or re.fullmatch(r'\d+[smhdwy]?', token):
            continue
        names.add(token)
    return names


def alert_rules():
    for doc in yaml.safe_load_all(read_text(os.path.join(MONITORING, "prometheus-alert-rules.yaml"))):
        if not doc or doc.get("kind") != "ConfigMap":
            continue
        for content in doc["data"].values():
            for group in yaml.safe_load(content).get("groups", []):
                for rule in group.get("rules", []):
                    yield rule


def dashboard_exprs():
    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "expr" and isinstance(value, str):
                    yield value
                else:
                    yield from walk(value)
        elif isinstance(node, list):
            for value in node:
                yield from walk(value)

    yield from walk(json.loads(read_text(os.path.join(MONITORING, "dashboard-telecom-overview.json"))))
    for doc in yaml.safe_load_all(read_text(os.path.join(MONITORING, "grafana-dashboard-configmap.yaml"))):
        if doc and doc.get("kind") == "ConfigMap":
            for key, value in (doc.get("data") or {}).items():
                if key.endswith(".json"):
                    yield from walk(json.loads(value))


def parse_exposition(text):
    """Strict parser for the subset of the text format the exporter produces.

    Returns {metric_name: [(labels, value), ...]} and raises AssertionError on any
    line Prometheus would reject.
    """
    types_seen, samples, series = {}, {}, set()
    for number, line in enumerate(text.splitlines(), 1):
        if not line:
            continue
        if line.startswith("#"):
            type_match = TYPE_RE.match(line)
            if type_match:
                if type_match.group(1) in types_seen:
                    raise AssertionError(f"line {number}: duplicate TYPE for {type_match.group(1)}")
                types_seen[type_match.group(1)] = type_match.group(2)
            elif not HELP_RE.match(line):
                raise AssertionError(f"line {number}: malformed comment: {line!r}")
            continue
        match = SAMPLE_RE.match(line)
        if not match:
            raise AssertionError(f"line {number}: malformed sample: {line!r}")
        name, labels, value = match.group(1), match.group(2) or "", match.group(3)
        try:
            float(value)
        except ValueError:
            raise AssertionError(f"line {number}: non-numeric value: {line!r}")
        if name not in types_seen:
            raise AssertionError(f"line {number}: sample for {name} before its # TYPE line")
        if (name, labels) in series:
            raise AssertionError(f"line {number}: duplicate series {name}{labels}")
        series.add((name, labels))
        samples.setdefault(name, []).append((labels, float(value)))
    return samples


class ExporterConfigMapSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.exporter = load_exporter()
        cls.output = cls.exporter.generate_prometheus_metrics()
        cls.samples = parse_exposition(cls.output)

    def test_configmap_embeds_exporter_source_verbatim(self):
        docs = [d for d in yaml.safe_load_all(read_text(os.path.join(MONITORING, "telecom-exporter.yaml"))) if d]
        cm = next(d for d in docs if d["kind"] == "ConfigMap")
        self.assertEqual(read_text(EXPORTER), cm["data"]["telecom-exporter.py"],
                         "k8s/monitoring/telecom-exporter.yaml is out of sync: "
                         "run python3 scripts/sync-exporter-configmap.py")

    def test_sync_script_check_mode_agrees(self):
        res = subprocess.run(["python3", os.path.join(REPO_ROOT, "scripts", "sync-exporter-configmap.py"), "--check"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(0, res.returncode, res.stdout + res.stderr)

    def test_exposition_output_parses(self):
        self.assertGreater(len(self.samples), 30)
        for name, values in self.samples.items():
            for labels, value in values:
                self.assertTrue(math.isfinite(value), f"{name}{labels} = {value}")

    def test_nf_status_is_down_not_up_when_deployments_unreadable(self):
        nf = self.samples.get("open5gs_5gc_nf_status", [])
        self.assertEqual(11, len(nf), "one sample per configured NF")
        self.assertEqual({0.0}, {v for _, v in nf}, "unobservable NFs must be reported 0, not 1")

    def test_nf_status_exception_fallback_is_zero(self):
        module = load_exporter()

        def broken_kubectl(cmd, *args, **kwargs):
            if "kubectl get deploy" in str(cmd):
                return subprocess.CompletedProcess(cmd, 0, stdout="{not json", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="0\n" if "-c" in str(cmd) else "", stderr="")

        module.subprocess = types.SimpleNamespace(run=broken_kubectl)
        core = module.query_5g_core_status()
        self.assertEqual(11, len(core["nfs"]))
        self.assertTrue(all(info["status"] == 0 for info in core["nfs"].values()), core["nfs"])

    def test_nf_status_reflects_ready_replicas(self):
        module = load_exporter()
        deploys = {"items": [{"metadata": {"name": "open5gs-amf"}, "status": {"readyReplicas": 1}},
                             {"metadata": {"name": "open5gs-smf"}, "status": {}}]}

        def kubectl(cmd, *args, **kwargs):
            if "kubectl get deploy" in str(cmd):
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(deploys), stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        module.subprocess = types.SimpleNamespace(run=kubectl)
        nfs = module.query_5g_core_status()["nfs"]
        self.assertEqual(1, nfs["amf"]["status"])
        self.assertEqual(0, nfs["smf"]["status"])
        self.assertEqual(0, nfs["nrf"]["status"])

    def test_n2_state_measured_from_log_when_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok_log, bad_log = os.path.join(tmp, "ok.log"), os.path.join(tmp, "bad.log")
            with open(ok_log, "w") as f:
                f.write("[ngap] [info] NG Setup procedure is successful\n")
            with open(bad_log, "w") as f:
                f.write("[sctp] [error] Connection refused\n")
            self.assertEqual(1, self.exporter.gnb_n2_state(ok_log))
            self.assertEqual(0, self.exporter.gnb_n2_state(bad_log))
            self.assertEqual(self.exporter.N2_SCENARIO_VALUE,
                             self.exporter.gnb_n2_state(os.path.join(tmp, "missing.log")))

    def test_no_sample_claims_icscf_or_scscf_up_without_pod_data(self):
        self.assertNotRegex(self.output, r'(?m)^ims_sip_server_status\{component="(icscf|scscf)"\}')
        self.assertRegex(self.output, r'(?m)^ims_sip_server_status\{component="pcscf"\} 0$')
        self.assertRegex(self.output, r'(?m)^ims_sip_registered_subscribers\{[^}]*\} 0$')

    def test_cdr_totals_cover_every_direction_and_bill_each_leg(self):
        ue1, ue2, ue3 = "sip:ue1@ims.lab", "sip:ue2@ims.lab", "sip:ue3@ims.lab"
        totals = self.exporter.cdr_totals([
            [ue1, ue2, 1, 10, 1], [ue2, ue1, 1, 10, 1],   # domestic, both directions: 2 x 0.25
            [ue1, ue3, 1, 10, 1],                         # 0.25 for UE1 + 0.50 for UE3
            [ue3, ue1, 2, 10, 1],                         # one answered, one unanswered: 0.50
            ["sip:alien@ims.lab", ue3, 1, 10, 1],         # unknown caller: counted, not billed
        ])
        self.assertEqual((6, 2, 4), (totals["total_cdrs"], totals["domestic_cdrs"], totals["roaming_cdrs"]))
        self.assertEqual(50, totals["total_duration"])
        self.assertAlmostEqual(0.75, totals["revenue_domestic"])
        self.assertAlmostEqual(1.0, totals["revenue_roaming"])

    def test_exporter_prices_match_the_tariffs(self):
        with open(os.path.join(REPO_ROOT, "configs", "charging", "tariffs.yaml")) as f:
            tariffs = {t["id"]: (t["setup_charge"], t["unit_rate"]) for t in yaml.safe_load(f)["tariffs"]}
        self.assertEqual(tariffs["tariff-domestic-voice"], self.exporter.DOMESTIC_VOICE)
        self.assertEqual(tariffs["tariff-premium-roaming-voice"], self.exporter.UE3_ROAMING_VOICE)

    def test_cdr_query_runs_and_survives_hostile_uris(self):
        """Runs the exporter's real in-pod query against a real database."""
        module = load_exporter()
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "kamailio.sqlite")
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE cdrs (id INTEGER PRIMARY KEY, caller TEXT, callee TEXT, duration INTEGER)")
            con.execute("CREATE TABLE acc (method TEXT)")
            con.executemany("INSERT INTO cdrs (caller, callee, duration) VALUES (?, ?, ?)",
                            [("sip:ue2@ims.lab", "sip:ue1@ims.lab", 10), ('sip:x"} 1\nevil', "sip:ue3@ims.lab", 5)])
            con.execute("INSERT INTO acc VALUES ('BYE')")
            con.commit()
            con.close()

            def local_pod(cmd, *args, **kwargs):
                if "SELECT caller, callee, COUNT" not in str(cmd):
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
                local = cmd.split(" -- ", 1)[1].replace("/etc/kamailio/db/kamailio.sqlite", db)
                return subprocess.run(local, *args, **kwargs)

            module.subprocess = types.SimpleNamespace(run=local_pod)
            samples = parse_exposition(module.generate_prometheus_metrics())
        self.assertIn(('{call_type="domestic",sip_code="200"}', 1.0), samples["charging_cdr_records_total"])
        self.assertIn(('{call_type="roaming",sip_code="200"}', 1.0), samples["charging_cdr_records_total"])
        self.assertEqual(0.25, samples["charging_revenue_total"][0][1])
        self.assertIn(('{sip_method="BYE",component="scscf"}', 1.0), samples["ims_sip_requests_total"])

    @staticmethod
    def referenced_metrics():
        referenced = {}
        for rule in alert_rules():
            for name in metric_names(rule["expr"]):
                referenced.setdefault(name, set()).add("alert " + rule.get("alert", "?"))
        for expr in dashboard_exprs():
            for name in metric_names(expr):
                referenced.setdefault(name, set()).add("dashboard")
        return {n: s for n, s in referenced.items() if n not in NOT_FROM_EXPORTER}

    def test_alert_and_dashboard_metrics_emitted_without_cluster(self):
        referenced = self.referenced_metrics()
        self.assertGreater(len(referenced), 20, "expression parser found too few metric names")
        # Per-pod series exist only for pods the exporter can list; everything
        # else must have samples even when nothing at all is observable.
        # QoE has samples only after a measurement; it must still be a known metric.
        missing = {n: sorted(s) for n, s in referenced.items()
                   if n not in self.samples and not n.startswith(("k8s_infra_", "qoe_telecom_"))}
        self.assertEqual({}, missing, "metrics used by alerts/dashboards but not emitted")
        for name in referenced:
            if name.startswith("qoe_telecom_"):
                self.assertIn(f"# TYPE {name} gauge", self.output)

    def test_alert_and_dashboard_metrics_emitted_with_pod_list(self):
        module = load_exporter()

        def pod(name, app):
            return {"metadata": {"name": name, "labels": {"app": app}},
                    "status": {"phase": "Running", "containerStatuses": [{"ready": True, "restartCount": 0}]}}

        pods = {"open5gs": {"items": [pod("open5gs-amf-0", "open5gs-amf")]},
                "ims": {"items": [pod("kamailio-icscf-0", "kamailio-icscf"),
                                  pod("kamailio-scscf-0", "kamailio-scscf")]}}

        def pods_only(cmd, *args, **kwargs):
            for ns, body in pods.items():
                if f"kubectl get pods -n {ns} -o json" in str(cmd):
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(body), stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="0\n" if str(cmd).startswith("pgrep -c") else "",
                                               stderr="")

        module.subprocess = types.SimpleNamespace(run=pods_only)
        with tempfile.TemporaryDirectory() as tmp:
            module.KPI_FILE = self.kpi_file(tmp)
            samples = parse_exposition(module.generate_prometheus_metrics())
        missing = {n: sorted(s) for n, s in self.referenced_metrics().items() if n not in samples}
        self.assertEqual({}, missing, "metrics used by alerts/dashboards but not emitted")
        self.assertIn(('{component="icscf"}', 1.0), samples["ims_sip_server_status"])

    def kpi_file(self, folder, **voice):
        """A report as measure-kpis.sh writes it."""
        rtp = ims_checks.analyze_rtp([{"seq": i, "ts": i * 160, "arr": i * 0.02} for i in range(24)], 25)
        reports = [ims_checks.kpi_result(label, [{"error": None, "pdd_ms": 5.0, "cst_ms": 60.0, "forward": rtp, "reverse": rtp}])
                   for label in ("Domestic", "Roaming")]
        for r in reports:
            r["voice_quality"].update(voice)
        path = os.path.join(folder, "kpi.json")
        with open(path, "w") as out:
            json.dump(reports, out)
        return path

    def test_qoe_is_published_only_when_measured_recently(self):
        self.assertFalse([n for n in self.samples if n.startswith("qoe_")], "no measurement, no value")
        module = load_exporter()
        with tempfile.TemporaryDirectory() as tmp:
            module.KPI_FILE = self.kpi_file(tmp)
            samples = parse_exposition("\n".join(module.qoe_metrics()))
            self.assertIn(('{call_type="domestic",direction="reverse"}', 0.04), samples["qoe_telecom_packet_loss_ratio"])
            self.assertIn(('{call_type="roaming"}', 0.005), samples["qoe_telecom_pdd_seconds"])

            module.KPI_FILE = self.kpi_file(tmp, estimated_mos=None)
            samples = parse_exposition("\n".join(module.qoe_metrics()))
            self.assertNotIn("qoe_telecom_mos_estimated", samples)
            self.assertIn("qoe_telecom_cssr_percent", samples)

            two_hours_ago = time.time() - 7200
            os.utime(module.KPI_FILE, (two_hours_ago, two_hours_ago))
            self.assertEqual({}, parse_exposition("\n".join(module.qoe_metrics())))

            with open(module.KPI_FILE, "w") as out:
                out.write('["broken"]')
            self.assertEqual({}, parse_exposition("\n".join(module.qoe_metrics())))

    def test_every_alert_uses_measured_values(self):
        """An alert on a constant, or on a value derived from one, can never fire."""
        help_text = dict(re.findall(r"(?m)^# HELP (\S+) (.*)$", self.output))
        for rule in alert_rules():
            for name in metric_names(rule["expr"]) - NOT_FROM_EXPORTER:
                if name.startswith("k8s_infra_"):
                    continue
                self.assertNotRegex(help_text[name], "scenario value|not measured|derived|seed", f"{rule['alert']} uses {name}")
            # One-to-one matching on an empty label set fails as soon as the left side has
            # more than one series.
            self.assertNotIn("on()", rule["expr"].replace(" ", ""), rule["alert"])

    def test_documentation_lists_exactly_the_deployed_rules(self):
        names = [r["alert"] for r in alert_rules()]
        doc = read_text(os.path.join(REPO_ROOT, "docs", "observability", "alerting.md"))
        self.assertIn(f"All {len(names)} alert rules", doc)
        self.assertEqual(sorted(names), sorted(re.findall(r"(?m)^\| \*\*`(\w+)`\*\*", doc)))


if __name__ == "__main__":
    unittest.main()
