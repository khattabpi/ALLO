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


if __name__ == "__main__":
    unittest.main()
