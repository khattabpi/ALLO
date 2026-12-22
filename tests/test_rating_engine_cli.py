"""CDR idempotency key and incremental data charging (scripts/rating-engine.py)."""
import importlib.util
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from src.charging import BalanceManager, Database, RatingEngine, ReconciliationEngine  # noqa: E402

spec = importlib.util.spec_from_file_location("rating_engine_cli", os.path.join(ROOT, "scripts", "rating-engine.py"))
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)
MB = 1048576


class RatingCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "c.sqlite"))
        self.db.seed_default_configurations()
        self.bm, self.re = BalanceManager(self.db), RatingEngine(self.db)
        self.cdrs = []
        cli.get_db = lambda: self.db
        cli.fetch_kamailio_cdrs = lambda: self.cdrs
        self.imsi = self.bm.get_account("acc-ue1").imsi

    def tearDown(self):
        self.assertEqual("PASS", ReconciliationEngine(self.db).run_reconciliation()["status"])
        self.tmp.cleanup()

    def cdr(self, id, callid, start="2026-01-01 10:00:00", end="2026-01-01 10:00:10", duration=10):
        return dict(id=id, callid=callid, caller="sip:ue1@ims.lab", callee="sip:ue2@ims.lab", start_time=start,
                    end_time=end, duration=duration, sip_code="200", sip_reason="OK")

    def rate(self, *cdrs):
        before = self.bm.get_account("acc-ue1").balance_available
        self.cdrs = list(cdrs)
        cli.cmd_rate_cdrs(None)
        return round(before - self.bm.get_account("acc-ue1").balance_available, 4)

    def data(self, total, **kw):
        rec = dict(imsi=self.imsi, plmn="602/03", dnn="internet", rx_bytes=total, tx_bytes=0)
        return cli.bill_data_usage(self.db, self.re, kw.get("bm", self.bm), rec)

    def legacy(self, usage_id, created_at):
        ev = cli.UsageEvent(id=usage_id, source="kamailio_cdr", service_type="voice", caller_id="acc-ue1",
                            duration_seconds=10)
        self.assertTrue(self.bm.debit_account("acc-ue1", self.re.rate_event(ev))[0])
        with self.db.transaction() as con:
            con.execute("UPDATE rated_usage SET created_at = ? WHERE source_record_id = ?", (created_at, usage_id))

    def test_calls_colliding_under_the_old_key_are_all_charged_once(self):
        a = self.cdr(1, "call-run-12345@10.46.0.10")
        b = self.cdr(1, "call-run-12399@10.46.0.10", start="2026-01-02 10:00:00", end="2026-01-02 10:00:10")
        self.assertEqual(0.5, self.rate(a, b))
        self.assertEqual(0, self.rate(a, b))
        self.assertEqual(0, self.rate(dict(a, id=77)), "same call under a new row id")

    def test_call_rated_under_the_old_key_is_not_charged_again(self):
        self.legacy("cdr-1-call-run-123", "2026-01-01T10:05:00")
        self.assertEqual(0, self.rate(self.cdr(1, "call-run-12345@x")))
        later = self.cdr(1, "call-run-12399@x", start="2026-01-03 10:00:00", end="2026-01-03 10:00:10")
        self.assertEqual(0.25, self.rate(later), "new call colliding with the old key")

    def balance(self, account_id):
        return self.bm.get_account(account_id).balance_available

    def test_call_to_roaming_subscriber_bills_both_legs_once(self):
        call = dict(self.cdr(3, "call-roam@x"), callee="sip:ue3@ims.lab")
        self.assertEqual(0.25, self.rate(call))
        self.assertAlmostEqual(29.5, self.balance("acc-ue3"), places=4)
        self.assertEqual(0, self.rate(call))
        self.assertAlmostEqual(29.5, self.balance("acc-ue3"), places=4)
        self.assertEqual(1, ReconciliationEngine(self.db).run_reconciliation(1)["rated_cdrs_count"])

    def test_no_incoming_leg_for_unanswered_or_unknown_callers(self):
        call = dict(self.cdr(4, "call-none@x", duration=0), callee="sip:ue3@ims.lab")
        self.assertEqual(0, self.rate(call))
        self.rate(dict(self.cdr(5, "call-alien@x"), caller="sip:alien@ims.lab", callee="sip:ue3@ims.lab"))
        self.assertEqual(30.0, self.balance("acc-ue3"))

    def test_call_billed_under_the_old_roaming_rule_gets_no_extra_leg(self):
        call = dict(self.cdr(6, "call-old@x"), callee="sip:ue3@ims.lab")
        with self.db.transaction() as con:
            con.execute("INSERT INTO rated_usage VALUES ('r-old', 'kamailio_cdr', ?, 'acc-ue1', 'voice', "
                        "'roaming_vplmn', 'tariff-roaming-voice', 10, 10, 0.15, 0.8, 0.95, 'LAB', 'RATED', NULL, "
                        "'', '2026-01-01T10:05:00')", (cli.cdr_usage_id(self.db, call),))
            con.execute("INSERT INTO charging_transactions VALUES ('tx-old', 'acc-ue1', 'CHARGE', -0.95, 50, 49.05, "
                        "'rated_usage', ?, '', '2026-01-01T10:05:00')", (cli.cdr_usage_id(self.db, call),))
            con.execute("UPDATE charging_accounts SET balance_available = 49.05, balance_consumed = 0.95 "
                        "WHERE id = 'acc-ue1'")
        self.assertEqual(0, self.rate(call))
        self.assertEqual(30.0, self.balance("acc-ue3"))

    def test_call_reported_to_the_api_is_not_billed_again(self):
        call = dict(self.cdr(7, "call-api@x"), callee="sip:ue3@ims.lab")
        for leg, account in (("originating", "acc-ue1"), ("terminating", "acc-ue3")):
            event = cli.UsageEvent(id=cli.leg_key("call-api@x", leg), source="api", service_type="voice", leg=leg,
                                   caller_id=account, callee_id=account, duration_seconds=10)
            self.assertTrue(self.bm.debit_account(account, self.re.rate_event(event))[0])
        self.assertEqual(0, self.rate(call))
        self.assertAlmostEqual(29.5, self.balance("acc-ue3"), places=4)
        later = dict(call, id=8, start_time="2999-01-01 10:00:00", end_time="2999-01-01 10:00:10")
        self.assertEqual(0.25, self.rate(later), "a later call with the same Call-ID")
        self.assertAlmostEqual(29.0, self.balance("acc-ue3"), places=4)

    def test_unanswered_call_writes_no_ledger_entry(self):
        before = len(self.bm.get_account_transactions("acc-ue1"))
        self.assertEqual(0, self.rate(self.cdr(9, "call-zero@x", duration=0)))
        self.assertEqual(before, len(self.bm.get_account_transactions("acc-ue1")))

    def test_simulations_of_older_versions_are_not_duplicates(self):
        for _ in range(2):  # they all used this one session id, which reserve_balance refuses today
            _, _, res = self.bm.reserve_balance("acc-ue1", 0.5, f"s{_}", "voice")
            self.assertTrue(self.bm.consume_reservation(res.id, 0.25, "x")[0])
        with self.db.transaction() as con:
            con.execute("UPDATE charging_reservations SET session_id = 'sess-sim-001'")
        self.assertEqual("PASS", ReconciliationEngine(self.db).run_reconciliation()["status"])

    def test_only_new_data_is_charged(self):
        self.assertEqual(10 * MB, self.data(10 * MB)[3])
        self.assertIsNone(self.data(10 * MB))
        self.assertEqual(5 * MB, self.data(15 * MB)[3])
        self.assertEqual(2 * MB, self.data(2 * MB)[3], "counter reset")
        self.assertAlmostEqual(0.17, self.bm.get_account("acc-ue1").balance_consumed, places=4)

    def test_data_billed_before_the_counter_table_is_kept(self):
        ev = cli.UsageEvent(id=f"data-usage-{self.imsi}-internet-b1", source="netns_data", service_type="data",
                            caller_id=self.imsi, origin_plmn="602/03", dnn="internet", bytes_downloaded=4 * MB)
        self.assertTrue(self.bm.debit_account("acc-ue1", self.re.rate_event(ev))[0])
        self.assertEqual(3 * MB, self.data(7 * MB)[3])

    def test_crash_before_or_after_the_debit(self):
        class Crash(BalanceManager):
            after = False

            def debit_account(self, *a):
                if self.after:
                    super().debit_account(*a)
                raise RuntimeError("crash")
        for after, charged in ((False, 6 * MB), (True, 1 * MB)):
            bm = Crash(self.db)
            bm.after = after
            with self.assertRaises(RuntimeError):
                self.data(5 * MB if not after else 11 * MB, bm=bm)
            self.assertEqual(charged, self.data(6 * MB if not after else 12 * MB)[3])
        self.assertAlmostEqual(0.12, self.bm.get_account("acc-ue1").balance_consumed, places=4)

    def test_rejected_data_stays_due(self):
        self.rate(self.cdr(9, "drain", duration=2495))  # leaves 0.05
        self.assertFalse(self.data(10 * MB)[1])
        self.assertTrue(self.bm.topup_account("acc-ue1", 5.0)[0])
        self.assertEqual(12 * MB, self.data(12 * MB)[3])


if __name__ == "__main__":
    unittest.main()
