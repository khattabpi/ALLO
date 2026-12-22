"""
Prepaid Balance Manager and Transaction Journal for Telecom Charging.

Every balance mutation runs inside ``Database.transaction()`` (BEGIN IMMEDIATE),
so the balance read, the idempotency check and the write happen under SQLite's
write lock. Without that, concurrent API requests could read the same balance
and overwrite each other's update, or charge the same usage event twice.
"""

import math
import uuid
import datetime
from typing import Optional, Dict, Any, List, Tuple
from .models import Account, Transaction, Reservation, RatedEvent, TERMINATING_SUFFIX
from .database import Database

HOLD_TTL_SECONDS = 3600
# Mark the opening balance in the ledger, so they cannot be used as a top-up reference
RESERVED_REFERENCES = ("init", "initial_seed")
# The leg a CHARGE belongs to. Consumed reservations are stored under the reservation id.
CHARGED_LEG_SQL = """
    CASE WHEN reference_type = 'reservation_consumed'
         THEN (SELECT session_id FROM charging_reservations r WHERE r.id = reference_id)
         ELSE reference_id END"""


def _finite_number(value: Any) -> Optional[float]:
    """Returns value as float when it is a finite real number, else None.

    Rejects bool, NaN and +/-Infinity (Python's json module accepts the
    ``NaN``/``Infinity`` literals, so they can arrive from the HTTP API).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


class BalanceManager:
    def __init__(self, db: Optional[Database] = None):
        self.db = db or Database()

    @staticmethod
    def _find_charge(con, key: str, account_id: Optional[str] = None) -> Optional[Transaction]:
        """The CHARGE already booked for a leg, directly or by consuming a reservation.

        Older ledgers stored a roaming callee's incoming charge under the plain session
        id, so with ``account_id`` that entry also counts as its terminating leg.
        """
        session_id = key[:-len(TERMINATING_SUFFIX)] if key.endswith(TERMINATING_SUFFIX) else None
        row = con.execute(f"""
            SELECT * FROM charging_transactions WHERE transaction_type = 'CHARGE' AND
            ({CHARGED_LEG_SQL} = ? OR ({CHARGED_LEG_SQL} = ? AND account_id = ?)) ORDER BY rowid LIMIT 1;
            """, (key, session_id, account_id)).fetchone()
        return Transaction(**dict(row)) if row else None

    def find_charge(self, key: str, account_id: Optional[str] = None) -> Optional[Transaction]:
        with self.db.get_connection() as con:
            return self._find_charge(con, key, account_id)

    def find_reservation(self, key: str) -> Optional[Reservation]:
        """The newest reservation of a leg, open or closed."""
        with self.db.get_connection() as con:
            row = con.execute("SELECT * FROM charging_reservations WHERE session_id = ? ORDER BY rowid DESC LIMIT 1;",
                              (key,)).fetchone()
        return Reservation(**dict(row)) if row else None

    def expire_reservations(self) -> None:
        """Releases holds older than HOLD_TTL_SECONDS. The API calls this before every request."""
        with self.db.get_connection() as con:
            due = self._due_reservations(con)
        if due:
            with self.db.transaction() as con:
                self._expire_reservations(con)

    @staticmethod
    def _due_reservations(con) -> List[Reservation]:
        limit = datetime.datetime.utcnow() - datetime.timedelta(seconds=HOLD_TTL_SECONDS)
        rows = con.execute("SELECT * FROM charging_reservations WHERE status = 'ACTIVE' AND created_at <= ?;",
                           (limit.isoformat(),)).fetchall()
        return [Reservation(**dict(r)) for r in rows]

    def _expire_reservations(self, con) -> None:
        for res in self._due_reservations(con):
            self._release(con, res, "EXPIRED")

    def get_account(self, account_id: str) -> Optional[Account]:
        """Fetches account by ID, IMSI, or SIP URI."""
        with self.db.get_connection() as con:
            cur = con.cursor()
            cur.execute("SELECT * FROM charging_accounts WHERE id = ? OR imsi = ? OR sip_uri = ?;",
                        (account_id, account_id, account_id))
            row = cur.fetchone()
            if row:
                return Account(**dict(row))
        return None

    def topup_account(self, account_id: str, amount: float, description: str = "Prepaid top-up",
                      reference_id: Optional[str] = None) -> Tuple[bool, str, Optional[Transaction]]:
        """Adds funds to subscriber's available balance with an auditable transaction.

        When ``reference_id`` (voucher / idempotency key) is given, a repeated
        top-up with the same reference for the same account is not credited
        again; the original transaction is returned instead.
        """
        amount_f = _finite_number(amount)
        if amount_f is None or amount_f <= 0:
            return False, "Top-up amount must be a finite, strictly positive number.", None
        if reference_id in RESERVED_REFERENCES:
            return False, f"Reference '{reference_id}' is reserved for the opening balance.", None
        amount_f = round(amount_f, 4)

        with self.db.transaction() as con:
            cur = con.cursor()
            cur.execute("SELECT * FROM charging_accounts WHERE id = ? OR imsi = ?;", (account_id, account_id))
            row = cur.fetchone()
            if not row:
                return False, f"Account '{account_id}' not found.", None

            acc = Account(**dict(row))

            if reference_id:
                cur.execute("""
                SELECT * FROM charging_transactions
                WHERE account_id = ? AND transaction_type = 'TOPUP' AND reference_id = ?;
                """, (acc.id, reference_id))
                existing = cur.fetchone()
                if existing:
                    return True, f"Idempotent: top-up reference '{reference_id}' already applied in transaction {existing['id']}.", Transaction(**dict(existing))

            bal_before = acc.balance_available
            bal_after = round(bal_before + amount_f, 4)
            now_str = datetime.datetime.utcnow().isoformat()
            tx_id = f"tx-topup-{uuid.uuid4().hex[:8]}"
            stored_ref = reference_id or tx_id

            cur.execute("""
            UPDATE charging_accounts
            SET balance_available = ?, updated_at = ?
            WHERE id = ?;
            """, (bal_after, now_str, acc.id))

            cur.execute("""
            INSERT INTO charging_transactions
            (id, account_id, transaction_type, amount, balance_before, balance_after, reference_type, reference_id, description, created_at)
            VALUES (?, ?, 'TOPUP', ?, ?, ?, 'manual', ?, ?, ?);
            """, (tx_id, acc.id, amount_f, bal_before, bal_after, stored_ref, description, now_str))

            tx = Transaction(
                id=tx_id, account_id=acc.id, transaction_type="TOPUP",
                amount=amount_f, balance_before=bal_before, balance_after=bal_after,
                reference_type="manual", reference_id=stored_ref, description=description,
                created_at=now_str
            )
            return True, f"Successfully topped up {amount_f:.2f} {acc.currency}. New balance: {bal_after:.2f}", tx

    def debit_account(self, account_id: str, rated_event: RatedEvent) -> Tuple[bool, str, Optional[Transaction]]:
        """Books the one charge of a leg (``usage_id``) with ACID and idempotency protection.

        An active hold for the leg pays first and is closed; what is left of it goes
        back to the available balance.
        """
        amount = _finite_number(rated_event.total_charge)
        if amount is None or amount < 0:
            return False, f"Invalid rated charge for usage event '{rated_event.usage_id}'.", None

        with self.db.transaction() as con:
            self._expire_reservations(con)
            cur = con.cursor()

            # 1. Idempotency Check: Was this leg already charged?
            existing_tx = self._find_charge(con, rated_event.usage_id, account_id)
            if existing_tx:
                return True, f"Idempotent: Usage event '{rated_event.usage_id}' already charged in transaction {existing_tx.id}.", existing_tx

            # 2. Check Account
            cur.execute("SELECT * FROM charging_accounts WHERE id = ?;", (account_id,))
            row = cur.fetchone()
            if not row:
                return False, f"Account '{account_id}' not found.", None

            acc = Account(**dict(row))

            hold = cur.execute("SELECT * FROM charging_reservations WHERE session_id = ? AND status = 'ACTIVE';",
                               (rated_event.usage_id,)).fetchone()
            if hold and hold["account_id"] != acc.id:
                return False, f"Account '{acc.id}' does not match the reservation of this session.", None
            if not hold and acc.status != "ACTIVE":
                return False, f"Account '{acc.id}' is not active.", None
            held = hold["reserved_amount"] if hold else 0.0

            # 3. Check Balance
            if round(acc.balance_available + held - amount, 4) < 0:
                now_str = datetime.datetime.utcnow().isoformat()
                # Record rejected rating in rated_usage (committed with this transaction)
                cur.execute("""
                INSERT OR REPLACE INTO rated_usage
                (id, usage_source, source_record_id, account_id, service_type, destination_type, tariff_id, raw_quantity, billable_units, setup_charge, duration_charge, total_charge, currency, rating_status, rejection_reason, rating_explanation, created_at)
                VALUES (?, 'system', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'INSUFFICIENT_BALANCE', ?, ?, ?);
                """, (
                    rated_event.id, rated_event.usage_id, acc.id, rated_event.service_type,
                    rated_event.destination_type, rated_event.tariff_id, rated_event.raw_quantity,
                    rated_event.billable_units, rated_event.setup_charge, rated_event.duration_charge,
                    rated_event.total_charge, acc.currency,
                    f"Insufficient funds: available {acc.balance_available:.2f} < required {amount:.2f}",
                    rated_event.rating_explanation, now_str
                ))
                return False, f"Insufficient balance: available {acc.balance_available:.2f} {acc.currency} < required {amount:.2f} {acc.currency}", None

            # 4. Perform Atomic Balance Deduction
            bal_before = acc.balance_available
            bal_after = round(bal_before + held - amount, 4)
            reserved_after = round(acc.balance_reserved - held, 4)
            consumed_after = round(acc.balance_consumed + amount, 4)
            now_str = datetime.datetime.utcnow().isoformat()
            tx_id = f"tx-chg-{uuid.uuid4().hex[:8]}"

            cur.execute("""
            UPDATE charging_accounts
            SET balance_available = ?, balance_reserved = ?, balance_consumed = ?, updated_at = ?
            WHERE id = ?;
            """, (bal_after, reserved_after, consumed_after, now_str, acc.id))
            if hold:
                cur.execute("UPDATE charging_reservations SET consumed_amount = ?, status = 'CONSUMED', updated_at = ? "
                            "WHERE id = ?;", (amount, now_str, hold["id"]))

            # 5. Insert Rated Usage Record
            usage_src = getattr(rated_event, "usage_source", None) or "kamailio_cdr"
            cur.execute("""
            INSERT OR REPLACE INTO rated_usage
            (id, usage_source, source_record_id, account_id, service_type, destination_type, tariff_id, raw_quantity, billable_units, setup_charge, duration_charge, total_charge, currency, rating_status, rejection_reason, rating_explanation, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RATED', NULL, ?, ?);
            """, (
                rated_event.id, usage_src, rated_event.usage_id, acc.id, rated_event.service_type,
                rated_event.destination_type, rated_event.tariff_id, rated_event.raw_quantity,
                rated_event.billable_units, rated_event.setup_charge, rated_event.duration_charge,
                rated_event.total_charge, acc.currency, rated_event.rating_explanation, now_str
            ))

            # 6. Insert Transaction Record
            cur.execute("""
            INSERT INTO charging_transactions
            (id, account_id, transaction_type, amount, balance_before, balance_after, reference_type, reference_id, description, created_at)
            VALUES (?, ?, 'CHARGE', ?, ?, ?, 'rated_usage', ?, ?, ?);
            """, (
                tx_id, acc.id, -amount, bal_before, bal_after,
                rated_event.usage_id,
                f"Charge for {rated_event.service_type} ({rated_event.destination_type}): {amount:.4f} {acc.currency}",
                now_str
            ))

            tx = Transaction(
                id=tx_id, account_id=acc.id, transaction_type="CHARGE",
                amount=-amount, balance_before=bal_before, balance_after=bal_after,
                reference_type="rated_usage", reference_id=rated_event.usage_id,
                description=f"Charge for {rated_event.service_type}: {amount:.4f} {acc.currency}",
                created_at=now_str
            )
            return True, f"Charged {amount:.4f} {acc.currency}. Balance: {bal_after:.2f}", tx

    def reserve_balance(self, account_id: str, estimated_amount: float, session_id: str, service_type: str) -> Tuple[bool, str, Optional[Reservation]]:
        """Reserves balance before a session starts."""
        amount = _finite_number(estimated_amount)
        if amount is None or amount <= 0:
            return False, "Reservation amount must be a finite, strictly positive number.", None
        amount = round(amount, 4)
        if amount <= 0:
            return False, "Reservation amount must be a finite, strictly positive number.", None

        with self.db.transaction() as con:
            self._expire_reservations(con)
            cur = con.cursor()
            cur.execute("SELECT * FROM charging_accounts WHERE id = ?;", (account_id,))
            row = cur.fetchone()
            if not row:
                return False, f"Account '{account_id}' not found.", None

            # Consume/refund look reservations up by session_id; a second ACTIVE
            # hold for the same session would make that lookup ambiguous.
            cur.execute("SELECT id FROM charging_reservations WHERE session_id = ? AND status = 'ACTIVE';", (session_id,))
            if cur.fetchone():
                return False, f"Duplicate active reservation for session '{session_id}'.", None
            if self._find_charge(con, session_id):
                return False, f"Session '{session_id}' is already charged.", None

            acc = Account(**dict(row))
            if acc.status != "ACTIVE":
                return False, f"Account '{acc.id}' is not active.", None
            if acc.balance_available < amount:
                return False, f"Insufficient balance to reserve {amount:.2f} (available: {acc.balance_available:.2f})", None

            bal_avail_after = round(acc.balance_available - amount, 4)
            bal_res_after = round(acc.balance_reserved + amount, 4)
            now_str = datetime.datetime.utcnow().isoformat()
            res_id = f"res-{uuid.uuid4().hex[:8]}"
            tx_id = f"tx-res-{uuid.uuid4().hex[:8]}"

            cur.execute("""
            UPDATE charging_accounts
            SET balance_available = ?, balance_reserved = ?, updated_at = ?
            WHERE id = ?;
            """, (bal_avail_after, bal_res_after, now_str, acc.id))

            cur.execute("""
            INSERT INTO charging_reservations
            (id, account_id, session_id, service_type, reserved_amount, consumed_amount, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 0.0, 'ACTIVE', ?, ?);
            """, (res_id, acc.id, session_id, service_type, amount, now_str, now_str))

            cur.execute("""
            INSERT INTO charging_transactions
            (id, account_id, transaction_type, amount, balance_before, balance_after, reference_type, reference_id, description, created_at)
            VALUES (?, ?, 'RESERVE', 0.0, ?, ?, 'reservation', ?, ?, ?);
            """, (
                tx_id, acc.id, acc.balance_available, bal_avail_after,
                res_id, f"Session reservation hold for {service_type}: {amount:.2f}", now_str
            ))

            res = Reservation(
                id=res_id, account_id=acc.id, session_id=session_id,
                service_type=service_type, reserved_amount=amount,
                consumed_amount=0.0, status="ACTIVE", created_at=now_str, updated_at=now_str
            )
            return True, f"Reserved {amount:.2f} for session {session_id}", res

    @staticmethod
    def _open_reservation(con, reservation_id: str, account_id: Optional[str]) -> Tuple[Optional[Reservation], str]:
        """The reservation if ``account_id`` (when given) may settle it now, else the reason why not."""
        row = con.execute("SELECT * FROM charging_reservations WHERE id = ?;", (reservation_id,)).fetchone()
        if not row:
            return None, f"Reservation '{reservation_id}' not found."
        res = Reservation(**dict(row))
        if account_id is not None and account_id != res.account_id:
            return None, f"Account '{account_id}' does not match the reservation of this session."
        if res.status != "ACTIVE":
            return None, f"Reservation '{reservation_id}' is already {res.status.lower()}."
        return res, ""

    def consume_reservation(self, reservation_id: str, actual_amount: float, usage_id: str,
                            account_id: Optional[str] = None) -> Tuple[bool, str, Optional[Transaction]]:
        """Consumes a reservation upon session completion, adjusting the actual charge and refunding unused reserve."""
        actual = _finite_number(actual_amount)
        if actual is None or actual < 0:
            return False, "Actual charge must be a finite, non-negative number.", None
        actual = round(actual, 4)

        with self.db.transaction() as con:
            self._expire_reservations(con)
            cur = con.cursor()
            res, problem = self._open_reservation(con, reservation_id, account_id)
            if not res:
                return False, problem, None
            if self._find_charge(con, res.session_id):
                return False, f"Session '{res.session_id}' is already charged.", None
            cur.execute("SELECT * FROM charging_accounts WHERE id = ?;", (res.account_id,))
            acc = Account(**dict(cur.fetchone()))

            reserved = res.reserved_amount
            now_str = datetime.datetime.utcnow().isoformat()

            if actual <= reserved:
                refund = round(reserved - actual, 4)
                bal_avail_after = round(acc.balance_available + refund, 4)
            else:
                # Over-consumption is only allowed when the extra amount can be
                # collected; otherwise consumed revenue would exceed the money
                # actually debited and the ledger would no longer reconcile.
                extra = round(actual - reserved, 4)
                if acc.balance_available < extra:
                    return False, (f"Insufficient balance for over-consumption: available "
                                   f"{acc.balance_available:.4f} < extra {extra:.4f} {acc.currency}"), None
                bal_avail_after = round(acc.balance_available - extra, 4)
            bal_res_after = round(acc.balance_reserved - reserved, 4)
            bal_consumed_after = round(acc.balance_consumed + actual, 4)

            tx_id = f"tx-cons-{uuid.uuid4().hex[:8]}"

            cur.execute("""
            UPDATE charging_accounts
            SET balance_available = ?, balance_reserved = ?, balance_consumed = ?, updated_at = ?
            WHERE id = ?;
            """, (bal_avail_after, bal_res_after, bal_consumed_after, now_str, acc.id))

            cur.execute("""
            UPDATE charging_reservations
            SET consumed_amount = ?, status = 'CONSUMED', updated_at = ?
            WHERE id = ?;
            """, (actual, now_str, res.id))

            # balance_before/after record the available balance, as every other
            # journal entry type (TOPUP, CHARGE, RESERVE, RELEASE) does.
            cur.execute("""
            INSERT INTO charging_transactions
            (id, account_id, transaction_type, amount, balance_before, balance_after, reference_type, reference_id, description, created_at)
            VALUES (?, ?, 'CHARGE', ?, ?, ?, 'reservation_consumed', ?, ?, ?);
            """, (
                tx_id, acc.id, -actual, acc.balance_available, bal_avail_after,
                res.id, f"Consumed reservation: charge {actual:.4f} (refunded {max(0.0, reserved - actual):.4f})", now_str
            ))

            tx = Transaction(
                id=tx_id, account_id=acc.id, transaction_type="CHARGE",
                amount=-actual, balance_before=acc.balance_available,
                balance_after=bal_avail_after,
                reference_type="reservation_consumed", reference_id=res.id,
                description=f"Consumed reservation: {actual:.4f}", created_at=now_str
            )
            return True, f"Consumed {actual:.4f}. New available balance: {bal_avail_after:.2f}", tx

    def release_reservation(self, reservation_id: str,
                            account_id: Optional[str] = None) -> Tuple[bool, str, Optional[Transaction]]:
        """Releases an unconsumed reservation back to available balance."""
        with self.db.transaction() as con:
            self._expire_reservations(con)
            res, problem = self._open_reservation(con, reservation_id, account_id)
            if not res:
                return False, problem, None
            tx = self._release(con, res, "RELEASED")
            return True, f"Released {res.reserved_amount:.2f} back to available balance.", tx

    @staticmethod
    def _release(con, res: Reservation, new_status: str) -> Transaction:
        cur = con.cursor()
        cur.execute("SELECT * FROM charging_accounts WHERE id = ?;", (res.account_id,))
        acc = Account(**dict(cur.fetchone()))

        bal_avail_after = round(acc.balance_available + res.reserved_amount, 4)
        bal_res_after = round(acc.balance_reserved - res.reserved_amount, 4)
        now_str = datetime.datetime.utcnow().isoformat()
        tx_id = f"tx-rel-{uuid.uuid4().hex[:8]}"

        cur.execute("""
        UPDATE charging_accounts
        SET balance_available = ?, balance_reserved = ?, updated_at = ?
        WHERE id = ?;
        """, (bal_avail_after, bal_res_after, now_str, acc.id))

        cur.execute("""
        UPDATE charging_reservations
        SET status = ?, updated_at = ?
        WHERE id = ?;
        """, (new_status, now_str, res.id))

        cur.execute("""
        INSERT INTO charging_transactions
        (id, account_id, transaction_type, amount, balance_before, balance_after, reference_type, reference_id, description, created_at)
        VALUES (?, ?, 'RELEASE', 0.0, ?, ?, 'reservation_released', ?, ?, ?);
        """, (
            tx_id, acc.id, acc.balance_available, bal_avail_after,
            res.id, f"Reservation hold {new_status}: {res.reserved_amount:.2f}", now_str
        ))

        tx = Transaction(
            id=tx_id, account_id=acc.id, transaction_type="RELEASE",
            amount=0.0, balance_before=acc.balance_available,
            balance_after=bal_avail_after, reference_type="reservation_released",
            reference_id=res.id, description=f"Reservation {res.id} {new_status}", created_at=now_str
        )
        return tx

    def get_account_transactions(self, account_id: str) -> List[Transaction]:
        """Fetches complete transaction ledger for an account."""
        with self.db.get_connection() as con:
            cur = con.cursor()
            cur.execute("""
            SELECT * FROM charging_transactions
            WHERE account_id = ? OR account_id = (SELECT id FROM charging_accounts WHERE imsi = ? OR sip_uri = ?)
            ORDER BY created_at ASC;
            """, (account_id, account_id, account_id))
            return [Transaction(**dict(r)) for r in cur.fetchall()]
