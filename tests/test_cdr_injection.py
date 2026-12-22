"""Guards for untrusted SIP text in CDRs (config and readers; no cluster needed)."""
import json
import os
import re
import subprocess
import types
import unittest

import yaml

from test_exporter_configmap_sync import load_exporter, parse_exposition

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts):
    with open(os.path.join(ROOT, *parts)) as f:
        return f.read()


class CdrInjectionTests(unittest.TestCase):
    def test_cdr_insert_doubles_quotes_in_every_header_value(self):
        cfg = yaml.safe_load(read("k8s", "ims", "configmap.yaml"))["data"]["scscf.cfg"]
        sql = next(l for l in cfg.splitlines() if "INSERT INTO cdrs" in l)
        for var in ("dlg_var(callid)", "dlg_var(caller)", "dlg_var(callee)", "dlg_var(from_tag)", "tt"):
            self.assertIn("'$(" + var + "{re.subst,/'/''/g})'", sql)
            self.assertNotIn("'$" + var + "'", sql)
        self.assertNotIn("{sql.val}", sql)  # backslash escaping is not safe in SQLite

    def test_caller_identity_is_asserted_and_pcscf_cannot_be_bypassed(self):
        data = yaml.safe_load(read("k8s", "ims", "configmap.yaml"))["data"]
        pcscf, scscf = data["pcscf.cfg"], data["scscf.cfg"]
        self.assertLess(pcscf.index("route(ASSERT_IDENTITY);"), pcscf.index("if (has_totag()) {"))
        self.assertIn("$sht(regs=>$si) != $fu", pcscf)
        self.assertEqual(2, scscf.count("route(VIA_PCSCF);"))
        self.assertIn('$du = "sip:10.46.0.1:5060";', scscf)

    def test_collector_never_embeds_data_in_python_source(self):
        self.assertNotIn("'''${", read("scripts", "collect-charging-records.sh"))

    def test_gui_escapes_cdr_fields(self):
        js = read("services", "telecom-gui", "static", "js", "app.js")
        for raw in ("<strong class=\"text-blue\">${c.caller}", "\"${latest.caller}\"", "${tx.reference_id ||",
                    "${item.sub}", "${item.badge}"):
            self.assertNotIn(raw, js)

    def test_exporter_output_survives_hostile_caller(self):
        module = load_exporter()

        def run(cmd, *a, **k):
            out = ""
            if "sqlite3" in str(cmd):
                caller = 'sip:a"} 1\\x\nevil 1'
                out = "\n".join(json.dumps(rows) for rows in (
                    [[caller, "sip:ue2@ims.lab", 1, 5, 1]], [[caller, "sip:ue2@ims.lab", 5]], []))
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        module.subprocess = types.SimpleNamespace(run=run)
        samples = parse_exposition(module.generate_prometheus_metrics())
        self.assertEqual(1, len(samples["charging_last_call_duration_seconds"]))


if __name__ == "__main__":
    unittest.main()
