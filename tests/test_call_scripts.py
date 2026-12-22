"""Runs the real test-ims-call.sh and measure-kpis.sh against a fake IMS core.

See tests/fake_lab/run.sh. Needs unprivileged user namespaces; skipped where the kernel or the
distribution does not allow them.
"""
import importlib.util
import json
import os
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UNSHARE = ["unshare", "-rnmpf", "--mount-proc", "--kill-child"]


def namespaces_available():
    try:
        return subprocess.run([*UNSHARE, "true"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def start(command, **faults):
    return subprocess.Popen([*UNSHARE, "bash", "tests/fake_lab/run.sh", "bash", "-c", command], cwd=ROOT, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env={**os.environ, **{k: str(v) for k, v in faults.items()}})


def load_gui_server():
    spec = importlib.util.spec_from_file_location("allo_gui", os.path.join(ROOT, "services", "telecom-gui", "server.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CALL = "IMS_RESULTS_FILE=/tmp/r.json bash scripts/test-ims-call.sh {} >&2; rc=$?; python3 scripts/ims_checks.py calls /tmp/r.json; exit $rc"
KPIS = "KPI_CALLS=2 bash scripts/measure-kpis.sh {} --json"


@unittest.skipUnless(namespaces_available(), "unprivileged user namespaces are not available")
class CallScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        running = {
            "good call": start(CALL.format("all")),
            "one-way audio": start(CALL.format("1 2"), LOSS_TO_CALLER=100),
            "one packet lost": start(CALL.format("1 2"), LOSS_TO_CALLER=4),
            "rejected call": start(CALL.format("1 2"), REJECT_INVITES=1),
            "lost bye reply": start(CALL.format("1 2"), DROP_BYE_REPLY=1),
            "no charging": start(CALL.format("1 2"), NO_CHARGING=1),
            "good kpis": start(KPIS.format("all")),
            "bad kpis": start(KPIS.format("domestic"), REJECT_INVITES=1, LOSS_TO_CALLEE=20),
            "no audio": start(KPIS.format("domestic"), LOSS_TO_CALLEE=100, LOSS_TO_CALLER=100),
        }
        cls.runs = {}
        for name, process in running.items():
            out, err = process.communicate(timeout=90)
            cls.runs[name] = (process.returncode, out, err)

    def test_good_call_passes_and_bills_each_leg(self):
        rc, checks, log = self.runs["good call"]
        self.assertEqual(0, rc, log)
        self.assertNotIn("FAIL", checks)
        self.assertIn("[IMS-RTP] ue3 -> ue1: 25/25 packets received (100.0%", checks)
        self.assertIn("terminating leg (acc-ue2): Not charged", log)
        self.assertEqual(2, log.count("originating leg (acc-ue1)"))
        self.assertEqual(1, log.count("terminating leg (acc-ue3)"))

    def test_control_center_reads_the_output(self):
        gui = load_gui_server().parse_call_output(self.runs["good call"][2])
        self.assertEqual([("originating", "acc-ue1", 0.07), ("originating", "acc-ue1", 0.07), ("terminating", "acc-ue3", 0.14)],
                         [(c["leg"], c["account_id"], c["amount"]) for c in gui["charges"]])
        self.assertAlmostEqual(0.28, gui["rated_charge"])
        self.assertEqual({"direction": "ue1 -> ue2", "received": 25, "sent": 25}, gui["rtp"][0])
        self.assertGreater(gui["elapsed_seconds"], 0)

    def test_missing_audio_fails_the_call(self):
        rc, checks, log = self.runs["one-way audio"]
        self.assertEqual(1, rc, log)
        self.assertIn("PASS\t[IMS-RTP] ue1 -> ue2: 25/25", checks)
        self.assertIn("FAIL\t[IMS-RTP] ue2 -> ue1: 0/25", checks)
        self.assertNotIn("PASSED", log)

    def test_loss_within_the_documented_threshold_passes(self):
        rc, checks, log = self.runs["one packet lost"]
        self.assertEqual(0, rc, log)
        self.assertIn("PASS\t[IMS-RTP] ue2 -> ue1: 24/25 packets received (96.0%", checks)

    def test_rejected_call_fails_and_is_not_billed(self):
        rc, checks, log = self.runs["rejected call"]
        self.assertEqual(1, rc, log)
        self.assertIn("486 Busy Here", checks)
        self.assertNotIn("Rated Charge", log)

    def test_answered_call_is_billed_even_if_its_release_failed(self):
        rc, checks, log = self.runs["lost bye reply"]
        self.assertEqual(1, rc, log)
        self.assertIn("FAIL\t[IMS-CALL] ue1 -> ue2: caller: timed out", checks)
        self.assertEqual(1, log.count("originating leg (acc-ue1)"), log)

    def test_unbilled_call_is_not_a_success(self):
        rc, checks, log = self.runs["no charging"]
        self.assertEqual(1, rc, log)
        self.assertIn("PASS\t[IMS-RTP] ue1 -> ue2: 25/25", checks)
        self.assertIn("FAIL\t[IMS-CHG] ue1 -> ue2", checks)
        self.assertNotIn("PASSED", log)

    def test_good_kpis_exit_zero(self):
        rc, out, log = self.runs["good kpis"]
        reports = json.loads(out)
        self.assertEqual(["PASS", "PASS"], [r["overall_status"] for r in reports], out + log)
        self.assertEqual(0, rc)

    def test_failed_kpis_exit_non_zero_with_measured_values(self):
        rc, out, log = self.runs["bad kpis"]
        report = json.loads(out)[0]
        self.assertEqual(1, rc, log)
        self.assertEqual((50.0, "FAIL"), (report["sip_kpis"]["cssr_pct"], report["sip_kpis"]["cssr_status"]))
        self.assertEqual(20.0, report["rtp_kpis"]["forward_leg"]["loss_pct"])
        self.assertEqual("FAIL", report["overall_status"])

    def test_no_audio_means_no_mos(self):
        rc, out, log = self.runs["no audio"]
        report = json.loads(out)[0]
        self.assertEqual(1, rc, log)
        self.assertEqual((100.0, 100.0), (report["sip_kpis"]["cssr_pct"], report["rtp_kpis"]["overall_loss_pct"]))
        self.assertIsNone(report["voice_quality"]["estimated_mos"])


if __name__ == "__main__":
    unittest.main()
