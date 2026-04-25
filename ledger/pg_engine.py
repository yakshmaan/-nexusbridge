"""
NexusBridge — Postgres Ledger Engine
"""
 
import os, uuid, json, logging
import psycopg2, psycopg2.extras
from decimal import Decimal
from datetime import datetime, timezone
 
from ledger.engine import (
    LedgerEngine, LedgerState, Account, Transaction, JournalEntry,
    LedgerError, DuplicateTransactionError, InsufficientFundsError,
)
 
logger = logging.getLogger(__name__)
DEFAULT_DSN = os.environ.get("DATABASE_URL", "postgresql://localhost/nexusbridge")
 
 
class PostgresLedgerEngine(LedgerEngine):
 
    def __init__(self, dsn: str = DEFAULT_DSN):
        self.dsn = dsn
        self._conn = None
        self.state = LedgerState()
        self._ensure_connection()
        self._load_accounts()
        self._load_transactions()
 
    def _ensure_connection(self):
        try:
            if self._conn is None or self._conn.closed:
                self._conn = psycopg2.connect(self.dsn)
                self._conn.autocommit = False
                psycopg2.extras.register_uuid()
            elif self._conn.status == psycopg2.extensions.STATUS_IN_TRANSACTION:
                self._conn.rollback()
        except psycopg2.OperationalError as e:
            raise LedgerError(f"Cannot connect to Postgres: {e}")
 
    def _cursor(self):
        self._ensure_connection()
        return self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
 
    def _load_accounts(self):
        with self._cursor() as cur:
            cur.execute("SELECT * FROM accounts WHERE is_active = TRUE")
            rows = cur.fetchall()
        for row in rows:
            self.state.accounts[row["code"]] = Account(
                id=str(row["id"]), code=row["code"], name=row["name"],
                currency=row["currency"], account_type=row["account_type"],
            )
        self._refresh_balances()
 
    def _refresh_balances(self):
        try:
            with self._cursor() as cur:
                cur.execute("""
                    SELECT a.code, ab.balance FROM account_balances ab
                    JOIN accounts a ON a.id = ab.account_id
                """)
                rows = cur.fetchall()
            for row in rows:
                self.state.balances[row["code"]] = Decimal(str(row["balance"]))
        except Exception as e:
            self._conn.rollback()
            raise e
 
    def _load_transactions(self):
        """Load existing LOCKED transactions into memory so base class can process them."""
        try:
            with self._cursor() as cur:
                cur.execute("""
                    SELECT id, idempotency_key, status, source_currency, target_currency,
                           source_amount, target_amount, fx_rate, description, metadata
                    FROM transactions WHERE status = 'LOCKED'
                """)
                rows = cur.fetchall()
            for row in rows:
                tx = Transaction(
                    id=str(row["id"]),
                    idempotency_key=row["idempotency_key"],
                    status=row["status"],
                    source_currency=row["source_currency"],
                    target_currency=row["target_currency"],
                    source_amount=Decimal(str(row["source_amount"])),
                    target_amount=Decimal(str(row["target_amount"])) if row["target_amount"] else None,
                    fx_rate=Decimal(str(row["fx_rate"])) if row["fx_rate"] else None,
                    description=row["description"] or "",
                    metadata=row["metadata"] if isinstance(row["metadata"], dict) else {},
                )
                self.state.transactions[tx.id] = tx
                self.state.idempotency_index[tx.idempotency_key] = tx.id
        except Exception as e:
            self._conn.rollback()
            raise e
 
    def _seed_accounts(self):
        pass
 
    def fund_account(self, account_code: str, amount: Decimal):
        if account_code not in self.state.accounts:
            raise LedgerError(f"Unknown account: {account_code}")
        acct_id = self.state.accounts[account_code].id
        with self._cursor() as cur:
            cur.execute("""
                UPDATE account_balances SET balance = balance + %s, last_updated = NOW()
                WHERE account_id = %s
            """, (amount, acct_id))
        self._conn.commit()
        self.state.balances[account_code] += amount
 
    def _write_journal_entry(self, tx_id, entry_type, sequence,
                              debit_account, debit_amount, debit_currency,
                              credit_account, credit_amount, credit_currency):
        for code in (debit_account, credit_account):
            if code not in self.state.accounts and not code.startswith("EXT:"):
                raise LedgerError(f"Unknown account code: {code}")
 
        entry_id = str(uuid.uuid4())
        debit_acct_id  = self.state.accounts[debit_account].id  if debit_account  in self.state.accounts else None
        credit_acct_id = self.state.accounts[credit_account].id if credit_account in self.state.accounts else None
 
        try:
            with self._cursor() as cur:
                cur.execute("""
                    INSERT INTO journal_entries (id, transaction_id, entry_type, sequence,
                        debit_account_id, debit_amount, debit_currency,
                        credit_account_id, credit_amount, credit_currency)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, (entry_id, tx_id, entry_type, sequence,
                      debit_acct_id, debit_amount, debit_currency,
                      credit_acct_id, credit_amount, credit_currency))
                if debit_acct_id:
                    cur.execute("""
                        UPDATE account_balances SET balance = balance - %s, last_updated = NOW()
                        WHERE account_id = %s
                    """, (debit_amount, debit_acct_id))
                if credit_acct_id:
                    cur.execute("""
                        UPDATE account_balances SET balance = balance + %s, last_updated = NOW()
                        WHERE account_id = %s
                    """, (credit_amount, credit_acct_id))
        except Exception as e:
            self._conn.rollback()
            raise e
 
        if debit_account  in self.state.balances: self.state.balances[debit_account]  -= debit_amount
        if credit_account in self.state.balances: self.state.balances[credit_account] += credit_amount
 
        entry = JournalEntry(id=entry_id, transaction_id=tx_id, entry_type=entry_type,
                             sequence=sequence, debit_account_code=debit_account,
                             debit_amount=debit_amount, debit_currency=debit_currency,
                             credit_account_code=credit_account, credit_amount=credit_amount,
                             credit_currency=credit_currency)
        self.state.journal_entries.append(entry)
        return entry
 
    def initiate_payment(self, idempotency_key, source_amount_usd, description="", metadata=None):
        try:
            with self._cursor() as cur:
                cur.execute("SELECT id FROM transactions WHERE idempotency_key = %s", (idempotency_key,))
                existing = cur.fetchone()
        except Exception as e:
            self._conn.rollback()
            raise e
 
        if existing:
            raise DuplicateTransactionError(f"Transaction already exists: {existing['id']}")
 
        self._refresh_balances()
        if self.state.balances["USER_FLOAT_USD"] < source_amount_usd:
            raise InsufficientFundsError("Insufficient funds")
 
        tx_id = str(uuid.uuid4())
        try:
            with self._cursor() as cur:
                cur.execute("""
                    INSERT INTO transactions (id, idempotency_key, status, source_currency,
                        target_currency, source_amount, description, metadata)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                """, (tx_id, idempotency_key, "PENDING", "USD", "INR",
                      source_amount_usd, description, json.dumps(metadata or {})))
            self._conn.commit()
        except Exception as e:
            self._conn.rollback()
            raise e
 
        tx = Transaction(id=tx_id, idempotency_key=idempotency_key, status="PENDING",
                         source_currency="USD", target_currency="INR",
                         source_amount=source_amount_usd, description=description,
                         metadata=metadata or {})
        self.state.transactions[tx_id] = tx
        self.state.idempotency_index[idempotency_key] = tx_id
 
        entry = self._write_journal_entry(
            tx_id=tx_id, entry_type="LOCK", sequence=1,
            debit_account="USER_FLOAT_USD", debit_amount=source_amount_usd, debit_currency="USD",
            credit_account="SETTLEMENT_PENDING", credit_amount=source_amount_usd, credit_currency="USD",
        )
 
        try:
            with self._cursor() as cur:
                cur.execute("UPDATE transactions SET status='LOCKED', locked_at=NOW() WHERE id=%s", (tx_id,))
            self._conn.commit()
        except Exception as e:
            self._conn.rollback()
            raise e
 
        tx.journal_entries.append(entry)
        tx.status = "LOCKED"
        tx.locked_at = datetime.now(timezone.utc)
        return tx
 
    def apply_fx_rate(self, tx_id: str, fx_rate: Decimal) -> Transaction:
        tx = super().apply_fx_rate(tx_id, fx_rate)
        try:
            with self._cursor() as cur:
                cur.execute("""
                    UPDATE transactions SET fx_rate=%s, target_amount=%s, metadata=%s
                    WHERE id=%s
                """, (tx.fx_rate, tx.target_amount, json.dumps(tx.metadata), tx_id))
            self._conn.commit()
        except Exception as e:
            self._conn.rollback()
            raise e
        return tx
 
    def release_to_beneficiary(self, tx_id: str, beneficiary_upi_id: str) -> Transaction:
        tx = super().release_to_beneficiary(tx_id, beneficiary_upi_id)
        try:
            with self._cursor() as cur:
                cur.execute("""
                    UPDATE transactions
                    SET status='SETTLED', settled_at=NOW(), fx_rate=%s, target_amount=%s, metadata=%s
                    WHERE id=%s
                """, (tx.fx_rate, tx.target_amount, json.dumps(tx.metadata), tx_id))
            self._conn.commit()
        except Exception as e:
            self._conn.rollback()
            raise e
        logger.info(f"[PG] SETTLED tx {tx_id[:8]}")
        return tx
 
    def reverse_transaction(self, tx_id: str, reason: str) -> Transaction:
        tx = super().reverse_transaction(tx_id, reason)
        try:
            with self._cursor() as cur:
                cur.execute("""
                    UPDATE transactions SET status='REVERSED', metadata=%s WHERE id=%s
                """, (json.dumps(tx.metadata), tx_id))
            self._conn.commit()
        except Exception as e:
            self._conn.rollback()
            raise e
        return tx
 
    def get_balance_sheet(self) -> dict:
        self._refresh_balances()
        return {code: float(bal) for code, bal in self.state.balances.items()}
 
    def reconcile_suspense(self) -> dict:
        self._refresh_balances()
        return super().reconcile_suspense()
 
    def get_transaction_history(self, limit: int = 50) -> list:
        try:
            with self._cursor() as cur:
                cur.execute("""
                    SELECT id, idempotency_key, status, source_amount, target_amount,
                           fx_rate, description, metadata, created_at, settled_at
                    FROM transactions ORDER BY created_at DESC LIMIT %s
                """, (limit,))
                rows = cur.fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            self._conn.rollback()
            raise e
 
    def close(self):
        if self._conn and not self._conn.closed:
            self._conn.close()
 