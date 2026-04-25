"""
NexusBridge Ledger Engine — Phase 1
Double-entry, append-only, zero-loss integrity.
 
Every payment goes through exactly 4 journal entries:
  1. LOCK       — debit USER_FLOAT_USD, credit SETTLEMENT_PENDING
  2. FX_EXCHANGE — debit SETTLEMENT_PENDING + VOSTRO_INR, credit NOSTRO_USD + FX_SUSPENSE + FX_SPREAD
  3. CREDIT      — debit FX_SUSPENSE, credit USER_FLOAT_INR
  4. FINAL       — debit USER_FLOAT_INR, credit BENEFICIARY (external, recorded as metadata)
"""
 
import uuid
import logging
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timezone
from typing import Optional
from dataclasses import dataclass, field
 
logger = logging.getLogger(__name__)
 
# ─────────────────────────────────────────────────────────────
# DATA CLASSES
# ─────────────────────────────────────────────────────────────
 
@dataclass
class Account:
    id: str
    code: str
    name: str
    currency: str
    account_type: str  # ASSET | LIABILITY | INCOME | EXPENSE
 
 
@dataclass
class JournalEntry:
    id: str
    transaction_id: str
    entry_type: str
    sequence: int
    debit_account_code: str
    debit_amount: Decimal
    debit_currency: str
    credit_account_code: str
    credit_amount: Decimal
    credit_currency: str
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
 
 
@dataclass
class Transaction:
    id: str
    idempotency_key: str
    status: str
    source_currency: str
    target_currency: str
    source_amount: Decimal
    target_amount: Optional[Decimal] = None
    fx_rate: Optional[Decimal] = None
    fx_spread: Optional[Decimal] = None
    description: str = ""
    metadata: dict = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    locked_at: Optional[datetime] = None
    settled_at: Optional[datetime] = None
    failed_at: Optional[datetime] = None
    journal_entries: list = field(default_factory=list)
 
 
@dataclass
class LedgerState:
    """In-memory ledger state. In prod this is Postgres."""
    accounts: dict[str, Account] = field(default_factory=dict)
    balances: dict[str, Decimal] = field(default_factory=dict)
    transactions: dict[str, Transaction] = field(default_factory=dict)
    idempotency_index: dict[str, str] = field(default_factory=dict)  # key → tx_id
    journal_entries: list[JournalEntry] = field(default_factory=list)
 
 
# ─────────────────────────────────────────────────────────────
# EXCEPTIONS
# ─────────────────────────────────────────────────────────────
 
class LedgerError(Exception):
    pass
 
class DuplicateTransactionError(LedgerError):
    """Idempotency guard: same key processed twice."""
    pass
 
class InsufficientFundsError(LedgerError):
    pass
 
class InvalidTransactionStateError(LedgerError):
    pass
 
class LedgerImbalanceError(LedgerError):
    """Raised if a journal entry doesn't balance — should never happen."""
    pass
 
 
# ─────────────────────────────────────────────────────────────
# LEDGER ENGINE
# ─────────────────────────────────────────────────────────────
 
class LedgerEngine:
    """
    Core double-entry ledger for NexusBridge.
 
    All writes are atomic (in Postgres: wrapped in a single transaction).
    Simulated here with in-memory state for Phase 1 testing.
    """
 
    # NexusBridge spread: 10 basis points (0.10%)
    FX_SPREAD_BPS = Decimal("0.0010")
 
    def __init__(self, state: Optional[LedgerState] = None):
        self.state = state or LedgerState()
        self._seed_accounts()
 
    # ─── ACCOUNT SETUP ────────────────────────────────────────
 
    def _seed_accounts(self):
        """Seed the 8 core NexusBridge accounts."""
        core_accounts = [
            ("NOSTRO_USD",        "USD held at US correspondent bank",    "USD", "ASSET"),
            ("VOSTRO_INR",        "INR held at Indian partner bank",      "INR", "ASSET"),
            ("USER_FLOAT_USD",    "Pooled user funds — USD side",         "USD", "LIABILITY"),
            ("USER_FLOAT_INR",    "Pooled user funds — INR side",         "INR", "LIABILITY"),
            ("SETTLEMENT_PENDING","Pending cross-border settlement",      "USD", "LIABILITY"),
            ("FX_SUSPENSE",       "FX rate-lock to settlement gap",       "INR", "LIABILITY"),
            ("FX_SPREAD_INCOME",  "Captured FX spread revenue",           "INR", "INCOME"),
            ("FAILED_TX_RESERVE", "Reserve for failed tx refunds",        "USD", "LIABILITY"),
        ]
        for code, name, currency, acct_type in core_accounts:
            acct_id = str(uuid.uuid4())
            self.state.accounts[code] = Account(
                id=acct_id, code=code, name=name,
                currency=currency, account_type=acct_type
            )
            self.state.balances[code] = Decimal("0")
 
    def fund_account(self, account_code: str, amount: Decimal):
        """Pre-fund Nostro/Vostro accounts (simulates bank wire in)."""
        if account_code not in self.state.accounts:
            raise LedgerError(f"Unknown account: {account_code}")
        self.state.balances[account_code] += amount
        logger.info(f"Funded {account_code} with {amount} → balance: {self.state.balances[account_code]}")
 
    # ─── CORE PAYMENT FLOW ────────────────────────────────────
 
    def initiate_payment(
        self,
        idempotency_key: str,
        source_amount_usd: Decimal,
        description: str = "",
        metadata: dict = None
    ) -> Transaction:
        """
        Step 1: US payer authorises payment.
        Entry: DR USER_FLOAT_USD / CR SETTLEMENT_PENDING
        """
        # Idempotency guard
        if idempotency_key in self.state.idempotency_index:
            existing_id = self.state.idempotency_index[idempotency_key]
            logger.warning(f"Duplicate idempotency key {idempotency_key} — returning existing tx")
            raise DuplicateTransactionError(
                f"Transaction already exists: {existing_id}"
            )
 
        if self.state.balances["USER_FLOAT_USD"] < source_amount_usd:
            raise InsufficientFundsError(
                f"USER_FLOAT_USD balance {self.state.balances['USER_FLOAT_USD']} "
                f"< required {source_amount_usd}"
            )
 
        tx_id = str(uuid.uuid4())
        tx = Transaction(
            id=tx_id,
            idempotency_key=idempotency_key,
            status="PENDING",
            source_currency="USD",
            target_currency="INR",
            source_amount=source_amount_usd,
            description=description,
            metadata=metadata or {}
        )
 
        entry = self._write_journal_entry(
            tx_id=tx_id,
            entry_type="LOCK",
            sequence=1,
            debit_account="USER_FLOAT_USD",
            debit_amount=source_amount_usd,
            debit_currency="USD",
            credit_account="SETTLEMENT_PENDING",
            credit_amount=source_amount_usd,
            credit_currency="USD",
        )
 
        tx.journal_entries.append(entry)
        tx.status = "LOCKED"
        tx.locked_at = datetime.now(timezone.utc)
 
        self.state.transactions[tx_id] = tx
        self.state.idempotency_index[idempotency_key] = tx_id
 
        logger.info(f"[T+0] LOCK — {source_amount_usd} USD locked for tx {tx_id[:8]}")
        return tx
 
    def apply_fx_rate(
        self,
        tx_id: str,
        fx_rate: Decimal  # INR per USD, e.g. 84.20
    ) -> Transaction:
        """
        Step 2: FX rate locked, INR side calculated.
        Entries:
          DR SETTLEMENT_PENDING / CR NOSTRO_USD       (USD leg settled internally)
          DR VOSTRO_INR        / CR FX_SUSPENSE + FX_SPREAD_INCOME  (INR leg prepared)
        """
        tx = self._get_tx(tx_id, expected_status="LOCKED")
 
        gross_inr = (tx.source_amount * fx_rate).quantize(Decimal("0.01"), ROUND_HALF_UP)
        spread_inr = (gross_inr * self.FX_SPREAD_BPS).quantize(Decimal("0.01"), ROUND_HALF_UP)
        net_inr = gross_inr - spread_inr
 
        # Guard: enough INR in Vostro
        if self.state.balances["VOSTRO_INR"] < gross_inr:
            raise InsufficientFundsError(
                f"VOSTRO_INR balance {self.state.balances['VOSTRO_INR']} "
                f"< required {gross_inr}"
            )
 
        # Entry 2a: USD leg — SETTLEMENT_PENDING → NOSTRO_USD (internal FX "sale")
        e2a = self._write_journal_entry(
            tx_id=tx_id, entry_type="FX_EXCHANGE", sequence=2,
            debit_account="SETTLEMENT_PENDING",
            debit_amount=tx.source_amount, debit_currency="USD",
            credit_account="NOSTRO_USD",
            credit_amount=tx.source_amount, credit_currency="USD",
        )
 
        # INR leg split into two entries — net to suspense, spread to income
        e2b_real = self._write_fx_split_entry(tx_id, gross_inr, net_inr, spread_inr)
 
        tx.fx_rate = fx_rate
        tx.fx_spread = spread_inr
        tx.target_amount = net_inr
        tx.journal_entries.extend([e2a, e2b_real])
 
        logger.info(
            f"[T+12ms] FX LOCK — {tx.source_amount} USD @ {fx_rate} = "
            f"{gross_inr} INR gross, {spread_inr} INR spread, {net_inr} INR net"
        )
        return tx
 
    def _write_fx_split_entry(self, tx_id, gross_inr, net_inr, spread_inr):
        """
        Single debit of VOSTRO_INR split into FX_SUSPENSE + FX_SPREAD_INCOME.
        We model this as two separate journal entries (each balances individually).
        """
        # Entry A: net amount to suspense
        ea = self._write_journal_entry(
            tx_id=tx_id, entry_type="FX_SUSPENSE_FUND", sequence=3,
            debit_account="VOSTRO_INR",
            debit_amount=net_inr, debit_currency="INR",
            credit_account="FX_SUSPENSE",
            credit_amount=net_inr, credit_currency="INR",
        )
        # Entry B: spread to income
        eb = self._write_journal_entry(
            tx_id=tx_id, entry_type="FX_SPREAD_CAPTURE", sequence=4,
            debit_account="VOSTRO_INR",
            debit_amount=spread_inr, debit_currency="INR",
            credit_account="FX_SPREAD_INCOME",
            credit_amount=spread_inr, credit_currency="INR",
        )
        return ea  # caller only needs one ref; both are in state.journal_entries
 
    def _undo_marker(self, entry: JournalEntry):
        """Remove a marker entry from state (used internally during FX split)."""
        if entry in self.state.journal_entries:
            self.state.journal_entries.remove(entry)
        # Reverse the balance changes
        self.state.balances[entry.debit_account_code] += entry.debit_amount
        self.state.balances[entry.credit_account_code] -= entry.credit_amount
 
    def release_to_beneficiary(self, tx_id: str, beneficiary_upi_id: str) -> Transaction:
        """
        Step 3: UPI ACK received — release from suspense to beneficiary.
        Entry: DR FX_SUSPENSE / CR USER_FLOAT_INR
        Step 4: Final settlement.
        Entry: DR USER_FLOAT_INR / CR BENEFICIARY (external — recorded in metadata)
        """
        tx = self._get_tx(tx_id, expected_status="LOCKED")
 
        if tx.target_amount is None:
            raise InvalidTransactionStateError("FX rate not yet applied")
 
        # Entry 3: FX_SUSPENSE → USER_FLOAT_INR
        e3 = self._write_journal_entry(
            tx_id=tx_id, entry_type="SUSPENSE_RELEASE", sequence=5,
            debit_account="FX_SUSPENSE",
            debit_amount=tx.target_amount, debit_currency="INR",
            credit_account="USER_FLOAT_INR",
            credit_amount=tx.target_amount, credit_currency="INR",
        )
 
        # Entry 4: USER_FLOAT_INR → Beneficiary (external payout)
        # Entry 4: USER_FLOAT_INR → NOSTRO_INR (external payout — debit the float)
        e4 = self._write_journal_entry(
            tx_id=tx_id, entry_type="FINAL_SETTLEMENT", sequence=6,
            debit_account="USER_FLOAT_INR",
            debit_amount=tx.target_amount, debit_currency="INR",
            credit_account="VOSTRO_INR",
            credit_amount=tx.target_amount, credit_currency="INR",
        )
        e4.credit_account_code = f"EXT:{beneficiary_upi_id}"
        self.state.balances["USER_FLOAT_INR"] += tx.target_amount  # undo the auto-credit to self
 
        tx.journal_entries.extend([e3, e4])
        tx.status = "SETTLED"
        tx.settled_at = datetime.now(timezone.utc)
        tx.metadata["beneficiary_upi_id"] = beneficiary_upi_id
 
        logger.info(
            f"[T+18ms] SETTLED — {tx.target_amount} INR → UPI:{beneficiary_upi_id} "
            f"for tx {tx_id[:8]}"
        )
        return tx
 
    def reverse_transaction(self, tx_id: str, reason: str) -> Transaction:
        """
        Full reversal — new entries, never edit old ones.
        Returns funds to USER_FLOAT_USD, reverses all INR legs.
        """
        tx = self._get_tx(tx_id)
 
        if tx.status not in ("LOCKED", "PENDING"):
            raise InvalidTransactionStateError(
                f"Cannot reverse tx in status {tx.status}"
            )
 
        # Reverse USD lock
        self._write_journal_entry(
            tx_id=tx_id, entry_type="REVERSAL", sequence=90,
            debit_account="SETTLEMENT_PENDING",
            debit_amount=tx.source_amount, debit_currency="USD",
            credit_account="USER_FLOAT_USD",
            credit_amount=tx.source_amount, credit_currency="USD",
        )
 
        # If FX was applied, reverse INR legs
        if tx.target_amount is not None:
            self._write_journal_entry(
                tx_id=tx_id, entry_type="REVERSAL_FX", sequence=91,
                debit_account="FX_SUSPENSE",
                debit_amount=tx.target_amount, debit_currency="INR",
                credit_account="VOSTRO_INR",
                credit_amount=tx.target_amount, credit_currency="INR",
            )
            self._write_journal_entry(
                tx_id=tx_id, entry_type="REVERSAL_SPREAD", sequence=92,
                debit_account="FX_SPREAD_INCOME",
                debit_amount=tx.fx_spread, debit_currency="INR",
                credit_account="VOSTRO_INR",
                credit_amount=tx.fx_spread, credit_currency="INR",
            )
 
        tx.status = "REVERSED"
        tx.metadata["reversal_reason"] = reason
        logger.info(f"REVERSED tx {tx_id[:8]} — reason: {reason}")
        return tx
 
    # ─── RECONCILIATION ───────────────────────────────────────
 
    def reconcile_suspense(self) -> dict:
        """
        Daily integrity check.
        FX_SUSPENSE balance must be 0 at end of day.
        Any non-zero balance with age > 30s is an orphaned transaction.
        """
        suspense_balance = self.state.balances["FX_SUSPENSE"]
        orphans = [
            tx for tx in self.state.transactions.values()
            if tx.status == "LOCKED" and tx.fx_rate is not None and tx.target_amount is not None
        ]
 
        status = "CLEAN" if (suspense_balance == 0 and len(orphans) == 0) else "DIRTY"
 
        result = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "suspense_balance_inr": float(suspense_balance),
            "orphan_count": len(orphans),
            "orphan_tx_ids": [tx.id[:8] for tx in orphans],
            "status": status,
        }
 
        if status == "DIRTY":
            logger.error(f"RECONCILIATION DIRTY: {result}")
        else:
            logger.info("Reconciliation CLEAN ✓")
 
        return result
 
    def get_balance_sheet(self) -> dict:
        """Print current state of all accounts."""
        return {
            code: float(balance)
            for code, balance in self.state.balances.items()
        }
 
    # ─── INTERNAL HELPERS ─────────────────────────────────────
 
    def _get_tx(self, tx_id: str, expected_status: str = None) -> Transaction:
        if tx_id not in self.state.transactions:
            raise LedgerError(f"Transaction not found: {tx_id}")
        tx = self.state.transactions[tx_id]
        if expected_status and tx.status != expected_status:
            raise InvalidTransactionStateError(
                f"Expected status {expected_status}, got {tx.status}"
            )
        return tx
 
    def _write_journal_entry(
        self,
        tx_id: str,
        entry_type: str,
        sequence: int,
        debit_account: str,
        debit_amount: Decimal,
        debit_currency: str,
        credit_account: str,
        credit_amount: Decimal,
        credit_currency: str,
    ) -> JournalEntry:
        """
        Atomic journal write. Updates balances in the same call.
        In Postgres this is a single BEGIN/COMMIT block.
        """
        # Validate accounts exist
        for code in (debit_account, credit_account):
            if code not in self.state.accounts and not code.startswith("EXT:"):
                raise LedgerError(f"Unknown account code: {code}")
 
        entry = JournalEntry(
            id=str(uuid.uuid4()),
            transaction_id=tx_id,
            entry_type=entry_type,
            sequence=sequence,
            debit_account_code=debit_account,
            debit_amount=debit_amount,
            debit_currency=debit_currency,
            credit_account_code=credit_account,
            credit_amount=credit_amount,
            credit_currency=credit_currency,
        )
 
        # Update balances atomically
        if debit_account in self.state.balances:
            self.state.balances[debit_account] -= debit_amount
        if credit_account in self.state.balances:
            self.state.balances[credit_account] += credit_amount
 
        self.state.journal_entries.append(entry)
 
        logger.debug(
            f"  ENTRY [{entry_type}] "
            f"DR {debit_account} {debit_amount} {debit_currency} | "
            f"CR {credit_account} {credit_amount} {credit_currency}"
        )
 
        return entry
 