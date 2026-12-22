"""Tests for scripts/ims_checks.py, the logic behind test-ims-call.sh and measure-kpis.sh."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import ims_checks  # noqa: E402


class ChargeRequestTests(unittest.TestCase):
    def test_one_request_per_leg_and_no_chosen_payer(self):
        requests = ims_checks.charge_requests("ue1", "ue3", "call-1@x", 0)
        self.assertEqual(["originating", "terminating"], [r["leg"] for r in requests])
        for r in requests:
            self.assertNotIn("account_id", r)  # the engine picks the payer
            self.assertEqual(("sip:ue1@ims.lab", "sip:ue3@ims.lab", 0), (r["caller"], r["callee"], r["duration"]))


class MediaAndKpiTests(unittest.TestCase):
    @staticmethod
    def stream(seqs):
        return [{"seq": s, "ts": s * 160, "arr": 0.02 * i} for i, s in enumerate(seqs)]

    def attempt(self, received=25):
        rtp = ims_checks.analyze_rtp(self.stream(range(received)), 25)
        return {"error": None, "pdd_ms": 5.0, "cst_ms": 60.0, "forward": rtp, "reverse": rtp}

    def test_media_threshold(self):
        self.assertTrue(ims_checks.media_result("a", 100, 95)["ok"])
        self.assertFalse(ims_checks.media_result("a", 100, 94)["ok"])
        self.assertFalse(ims_checks.media_result("a", 0, 0)["ok"], "nothing sent is not a pass")

    def test_call_report_fails_what_was_not_measured(self):
        self.assertFalse(any(ok for ok, _ in ims_checks.call_report({})))

    def test_duplicates_do_not_hide_loss_and_order_is_checked(self):
        rtp = ims_checks.analyze_rtp(self.stream([0, 2, 1, 1]), 4)
        self.assertEqual((3, 1, 25.0, 1), (rtp["rx_packets"], rtp["missing"], rtp["loss_pct"], rtp["out_of_order"]))
        self.assertIsNone(ims_checks.analyze_rtp(self.stream([0]), 4)["jitter_ms"])

    def test_cssr_is_answered_over_dialled(self):
        good = ims_checks.kpi_result("Domestic", [self.attempt(), self.attempt()])
        self.assertEqual((100.0, "PASS"), (good["sip_kpis"]["cssr_pct"], good["overall_status"]))
        mixed = ims_checks.kpi_result("Domestic", [self.attempt(), {"error": "timed out"}])
        self.assertEqual((50.0, "FAIL"), (mixed["sip_kpis"]["cssr_pct"], mixed["overall_status"]))

    def test_nothing_answered_means_no_values(self):
        r = ims_checks.kpi_result("Domestic", [{"error": "timed out"}])
        self.assertEqual(0.0, r["sip_kpis"]["cssr_pct"])
        self.assertIsNone(r["sip_kpis"]["pdd_ms"])
        self.assertIsNone(r["voice_quality"]["estimated_mos"])
        self.assertEqual("FAIL", r["overall_status"])

    def test_kpi_report_does_not_pass_on_an_empty_measurement(self):
        self.assertFalse(any(ok for ok, _ in ims_checks.kpi_report([])))


if __name__ == "__main__":
    unittest.main()
