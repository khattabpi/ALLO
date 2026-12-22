"""Regression tests for the Python prepaid balance manager (src/charging).

Run from the repository root:  python3 -m unittest discover -s tests -v
Every test uses a throw-away SQLite file; data/charging.sqlite is never opened.
"""
import os
import sys
import json
import tempfile
import threading
import unittest

_TMP = tempfile.mkdtemp(prefix="allo-test-")
os.environ["CHARGING_DB_PATH"] = os.path.join(_TMP, "module-default.sqlite")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from src.charging import Database, BalanceManager, RatingEngine, ReconciliationEngine, UsageEvent  # noqa: E402


class BalanceManagerTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="charging-", suffix=".sqlite", dir=_TMP)
        os.close(fd)
        os.unlink(self.path)
        self.db = Database(self.path)
        self.db.seed_default_configurations()
        self.bm = BalanceManager(self.db)
        self.rating = RatingEngine(self.db)
        self.rec = ReconciliationEngine(self.db)

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.path + suffix)
            except FileNotFoundError:
                pass

    def avail(self, acc):
        return self.bm.get_account(acc).balance_available

    def assertReconciled(self):
        report = self.rec.run_reconciliation()
        self.assertEqual("PASS", report["status"], report["anomalies"])

    def test_concurrent_topups_are_not_lost(self):
        start = self.avail("acc-ue1")
        threads = [threading.Thread(target=self.bm.topup_account, args=("acc-ue1", 1.0, "race"))
                   for _ in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertAlmostEqual(start + 40.0, self.avail("acc-ue1"), places=4)
        self.assertReconciled()

    def test_concurrent_duplicate_debit_charges_once(self):
        event = UsageEvent(id="dup-call-1", source="api", service_type="voice",
                           caller_id="acc-ue2", duration_seconds=30)
        rated = self.rating.rate_event(event)
        before = self.avail("acc-ue2")
        threads = [threading.Thread(target=self.bm.debit_account, args=("acc-ue2", rated)) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        with self.db.get_connection() as con:
            rows = con.execute("SELECT COUNT(*) FROM charging_transactions WHERE reference_id = 'dup-call-1'").fetchone()[0]
        self.assertEqual(1, rows)
        self.assertAlmostEqual(before - rated.total_charge, self.avail("acc-ue2"), places=4)
        self.assertReconciled()

    def test_non_finite_and_non_positive_amounts_rejected(self):
        before = self.avail("acc-ue3")
        for bad in (json.loads("Infinity"), float("nan"), -1.0, 0.0, "10", None, True):
            ok, _, tx = self.bm.topup_account("acc-ue3", bad, "bad")
            self.assertFalse(ok, bad)
            self.assertIsNone(tx)
            ok, _, _ = self.bm.reserve_balance("acc-ue3", bad, f"sess-{bad!r}", "voice")
            self.assertFalse(ok, bad)
        self.assertEqual(before, self.avail("acc-ue3"))
        self.assertReconciled()

    def test_topup_reference_id_is_idempotent(self):
        before = self.avail("acc-ue1")
        ok1, _, tx1 = self.bm.topup_account("acc-ue1", 10.0, "voucher", reference_id="VOUCH-1")
        ok2, msg2, tx2 = self.bm.topup_account("acc-ue1", 10.0, "voucher", reference_id="VOUCH-1")
        self.assertTrue(ok1 and ok2)
        self.assertTrue(msg2.startswith("Idempotent"))
        self.assertEqual(tx1.id, tx2.id)
        self.assertAlmostEqual(before + 10.0, self.avail("acc-ue1"), places=4)
        self.assertReconciled()

    def test_concurrent_same_reference_topup_credits_once(self):
        before = self.avail("acc-ue2")
        results = []
        threads = [threading.Thread(target=lambda: results.append(
            self.bm.topup_account("acc-ue2", 7.0, "voucher", reference_id="VOUCH-RACE")))
            for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(20, len(results))
        self.assertTrue(all(ok for ok, _, _ in results))
        self.assertEqual(1, len({tx.id for _, _, tx in results}))
        self.assertAlmostEqual(before + 7.0, self.avail("acc-ue2"), places=4)
        self.assertReconciled()

    def test_concurrent_duplicate_reservations_hold_once(self):
        before = self.avail("acc-ue1")
        results = []
        threads = [threading.Thread(target=lambda: results.append(
            self.bm.reserve_balance("acc-ue1", 1.0, "sess-race", "voice")[0])) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(1, results.count(True))
        self.assertAlmostEqual(before - 1.0, self.avail("acc-ue1"), places=4)
        self.assertReconciled()

    def test_negative_consume_rejected_and_reservation_kept(self):
        self.bm.topup_account("acc-ue1", 100.0, "fund consumed balance")
        ok, _, res = self.bm.reserve_balance("acc-ue1", 1.0, "neg-1", "voice")
        self.assertTrue(ok)
        before = self.avail("acc-ue1")
        ok, _, _ = self.bm.consume_reservation(res.id, -5.0, "neg")
        self.assertFalse(ok)
        self.assertEqual(before, self.avail("acc-ue1"))
        ok, _, _ = self.bm.consume_reservation(res.id, 0.5, "pos")
        self.assertTrue(ok)
        self.assertAlmostEqual(before + 0.5, self.avail("acc-ue1"), places=4)
        self.assertReconciled()

    def test_over_consumption_beyond_funds_is_rejected(self):
        ok, _, res = self.bm.reserve_balance("acc-ue2", 1.0, "over-1", "voice")
        self.assertTrue(ok)
        acc = self.bm.get_account("acc-ue2")
        ok, msg, _ = self.bm.consume_reservation(res.id, acc.balance_available + 1.0 + 1000.0, "over")
        self.assertFalse(ok)
        self.assertIn("Insufficient", msg)
        after = self.bm.get_account("acc-ue2")
        self.assertEqual(acc.balance_available, after.balance_available)
        self.assertEqual(acc.balance_consumed, after.balance_consumed)
        # Over-consumption that can be collected is still allowed.
        ok, _, tx = self.bm.consume_reservation(res.id, 3.0, "over-ok")
        self.assertTrue(ok)
        self.assertAlmostEqual(acc.balance_available - 2.0, self.avail("acc-ue2"), places=4)
        self.assertEqual(tx.balance_before, acc.balance_available)
        self.assertReconciled()

    def test_duplicate_active_session_reservation_rejected(self):
        ok1, _, res = self.bm.reserve_balance("acc-ue1", 1.0, "sess-dup", "voice")
        ok2, msg, _ = self.bm.reserve_balance("acc-ue1", 1.0, "sess-dup", "voice")
        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertIn("Duplicate", msg)
        ok, _, _ = self.bm.release_reservation(res.id)
        self.assertTrue(ok)
        ok3, _, _ = self.bm.reserve_balance("acc-ue1", 1.0, "sess-dup", "voice")
        self.assertTrue(ok3)
        self.assertReconciled()

    def test_reconciliation_detects_a_leg_charged_twice(self):
        """Older versions could book a rated charge and a consumed reservation for one session."""
        _, _, res = self.bm.reserve_balance("acc-ue1", 1.0, "twice", "voice")
        self.assertTrue(self.bm.consume_reservation(res.id, 0.25, "twice")[0])
        self.assertReconciled()
        with self.db.transaction() as con:
            con.execute("INSERT INTO charging_transactions VALUES ('tx-dup', 'acc-ue1', 'CHARGE', -0.25, 49.75, 49.5, "
                        "'rated_usage', 'twice', '', '2026-01-01T00:00:00')")
            con.execute("UPDATE charging_accounts SET balance_available = 49.5, balance_consumed = 0.5 "
                        "WHERE id = 'acc-ue1'")
        report = self.rec.run_reconciliation()
        self.assertEqual("FAIL", report["status"])
        self.assertIn("reference_id='twice'", report["anomalies"][0])

    def test_concurrent_event_and_consume_bill_once(self):
        _, _, res = self.bm.reserve_balance("acc-ue1", 1.0, "race-leg", "voice")
        rated = self.rating.rate_event(UsageEvent(id="race-leg", source="api", service_type="voice",
                                                  caller_id="acc-ue1", duration_seconds=10))
        threads = [threading.Thread(target=self.bm.debit_account, args=("acc-ue1", rated)) for _ in range(8)]
        threads += [threading.Thread(target=self.bm.consume_reservation, args=(res.id, 0.25, "race-leg"))
                    for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        account = self.bm.get_account("acc-ue1")
        self.assertEqual((49.75, 0.0, 0.25),
                         (account.balance_available, account.balance_reserved, account.balance_consumed))
        self.assertReconciled()

    def test_failed_write_rolls_back(self):
        before = self.avail("acc-ue1")
        with self.assertRaises(RuntimeError):
            with self.db.transaction() as con:
                con.execute("UPDATE charging_accounts SET balance_available = 0 WHERE id = 'acc-ue1'")
                raise RuntimeError("boom")
        self.assertEqual(before, self.avail("acc-ue1"))


if __name__ == "__main__":
    unittest.main()
