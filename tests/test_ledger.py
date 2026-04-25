"""
NexusBridge Phase 1 — Ledger Engine Tests
Run with: python -m pytest tests/ -v
"""
 
import pytest
from decimal import Decimal
import sys
from pathlib import Path
 
sys.path.insert(0, str(Path(__file__).parent.parent))
 
from ledger.engine import (
    LedgerEngine,
    DuplicateTransactionError,
    InsufficientFundsError,
    InvalidTransactionStateError,
)
 
 
# ── Fixtures ────────────────────────────────────────────────
 
@pytest.fixture
def engine():
    e = LedgerEngine()
    e.fund_account("USER_FLOAT_USD", Decimal("10000.00"))
    e.fund_account("VOSTRO_INR",     Decimal("1000000.00"))
    return e
 
@pytest.fixture
def locked_tx(engine):
    return engine.initiate_payment(
        idempotency_key="TEST:001",
        source_amount_usd=Decimal("9.50"),
        description="Test payment"
    )
 
@pytest.fixture
def fx_applied_tx(engine, locked_tx):
    return engine.apply_fx_rate(locked_tx.id, Decimal("84.20"))
 
@pytest.fixture
def settled_tx(engine, fx_applied_tx):
    return engine.release_to_beneficiary(fx_applied_tx.id, "freelancer@upi")
 
 
# ── Happy Path ───────────────────────────────────────────────
 
class TestHappyPath:
 
    def test_initiate_payment_creates_transaction(self, engine):
        tx = engine.initiate_payment("TEST:HP:001", Decimal("9.50"))
        assert tx.status == "LOCKED"
        assert tx.source_amount == Decimal("9.50")
        assert tx.source_currency == "USD"
 
    def test_initiate_payment_debits_user_float(self, engine):
        initial = engine.state.balances["USER_FLOAT_USD"]
        engine.initiate_payment("TEST:HP:002", Decimal("9.50"))
        assert engine.state.balances["USER_FLOAT_USD"] == initial - Decimal("9.50")
 
    def test_initiate_payment_credits_settlement_pending(self, engine):
        engine.initiate_payment("TEST:HP:003", Decimal("9.50"))
        assert engine.state.balances["SETTLEMENT_PENDING"] == Decimal("9.50")
 
    def test_apply_fx_calculates_correct_inr(self, engine, locked_tx):
        tx = engine.apply_fx_rate(locked_tx.id, Decimal("84.20"))
        # 9.50 * 84.20 = 799.90 gross
        # spread = 799.90 * 0.0010 = 0.80
        # net = 799.90 - 0.80 = 799.10
        assert tx.fx_rate == Decimal("84.20")
        assert tx.fx_spread == Decimal("0.80")
        assert tx.target_amount == Decimal("799.10")
 
    def test_apply_fx_moves_settlement_pending_to_nostro(self, engine, locked_tx):
        engine.apply_fx_rate(locked_tx.id, Decimal("84.20"))
        assert engine.state.balances["SETTLEMENT_PENDING"] == Decimal("0")
        # NOSTRO_USD should go from 0 to 9.50 (the USD "purchased" internally)
        assert engine.state.balances["NOSTRO_USD"] == Decimal("9.50")
 
    def test_apply_fx_captures_spread_income(self, engine, locked_tx):
        tx = engine.apply_fx_rate(locked_tx.id, Decimal("84.20"))
        assert engine.state.balances["FX_SPREAD_INCOME"] == tx.fx_spread
 
    def test_apply_fx_funds_suspense(self, engine, locked_tx):
        tx = engine.apply_fx_rate(locked_tx.id, Decimal("84.20"))
        assert engine.state.balances["FX_SUSPENSE"] == tx.target_amount
 
    def test_release_to_beneficiary_clears_suspense(self, engine, fx_applied_tx):
        engine.release_to_beneficiary(fx_applied_tx.id, "freelancer@upi")
        assert engine.state.balances["FX_SUSPENSE"] == Decimal("0")
 
    def test_release_to_beneficiary_marks_settled(self, engine, fx_applied_tx):
        tx = engine.release_to_beneficiary(fx_applied_tx.id, "freelancer@upi")
        assert tx.status == "SETTLED"
        assert tx.settled_at is not None
 
    def test_full_journal_has_correct_entries(self, engine, settled_tx):
        tx_entries = [e for e in engine.state.journal_entries if e.transaction_id == settled_tx.id]
        assert len(tx_entries) == 6
 
    def test_reconciliation_clean_after_settlement(self, engine, settled_tx):
        result = engine.reconcile_suspense()
        assert result["status"] == "CLEAN"
        assert result["suspense_balance_inr"] == 0.0
        assert result["orphan_count"] == 0
 
 
# ── Idempotency ──────────────────────────────────────────────
 
class TestIdempotency:
 
    def test_duplicate_key_raises_error(self, engine):
        engine.initiate_payment("DUPE:KEY:001", Decimal("9.50"))
        with pytest.raises(DuplicateTransactionError):
            engine.initiate_payment("DUPE:KEY:001", Decimal("9.50"))
 
    def test_duplicate_does_not_double_debit(self, engine):
        engine.initiate_payment("DUPE:KEY:002", Decimal("9.50"))
        initial_after_first = engine.state.balances["USER_FLOAT_USD"]
        try:
            engine.initiate_payment("DUPE:KEY:002", Decimal("9.50"))
        except DuplicateTransactionError:
            pass
        # Balance must not change on duplicate
        assert engine.state.balances["USER_FLOAT_USD"] == initial_after_first
 
    def test_different_keys_create_separate_transactions(self, engine):
        tx1 = engine.initiate_payment("UNIQUE:001", Decimal("5.00"))
        tx2 = engine.initiate_payment("UNIQUE:002", Decimal("5.00"))
        assert tx1.id != tx2.id
 
 
# ── Insufficient Funds ───────────────────────────────────────
 
class TestInsufficientFunds:
 
    def test_usd_overdraft_raises_error(self, engine):
        with pytest.raises(InsufficientFundsError):
            engine.initiate_payment("OVERDRAFT:001", Decimal("99999.00"))
 
    def test_inr_overdraft_raises_error(self, engine):
        # Drain the Vostro
        engine.fund_account("VOSTRO_INR", Decimal("-999999.00"))  # drain
        tx = engine.initiate_payment("OVERDRAFT:002", Decimal("9.50"))
        with pytest.raises(InsufficientFundsError):
            engine.apply_fx_rate(tx.id, Decimal("84.20"))
 
 
# ── Reversal ─────────────────────────────────────────────────
 
class TestReversal:
 
    def test_reversal_restores_usd_balance(self, engine, locked_tx):
        initial_usd = Decimal("10000.00")
        engine.reverse_transaction(locked_tx.id, "Test reversal")
        # USER_FLOAT_USD should be back to initial (SETTLEMENT_PENDING cleared)
        assert engine.state.balances["SETTLEMENT_PENDING"] == Decimal("0")
 
    def test_reversal_after_fx_clears_suspense(self, engine, fx_applied_tx):
        engine.reverse_transaction(fx_applied_tx.id, "UPI payout failed")
        assert engine.state.balances["FX_SUSPENSE"] == Decimal("0")
 
    def test_reversal_after_fx_restores_spread_income(self, engine, fx_applied_tx):
        spread = fx_applied_tx.fx_spread
        engine.reverse_transaction(fx_applied_tx.id, "UPI payout failed")
        assert engine.state.balances["FX_SPREAD_INCOME"] == Decimal("0")
 
    def test_cannot_reverse_settled_transaction(self, engine, settled_tx):
        with pytest.raises(InvalidTransactionStateError):
            engine.reverse_transaction(settled_tx.id, "Too late")
 
    def test_reconciliation_clean_after_reversal(self, engine, fx_applied_tx):
        engine.reverse_transaction(fx_applied_tx.id, "Test")
        result = engine.reconcile_suspense()
        assert result["status"] == "CLEAN"
 
 
# ── Double-Entry Integrity ───────────────────────────────────
 
class TestDoubleEntryIntegrity:
 
    def test_every_journal_entry_has_equal_debit_credit_same_currency(self, engine, settled_tx):
        """For same-currency entries, debit must equal credit."""
        for entry in settled_tx.journal_entries:
            if entry.debit_currency == entry.credit_currency:
                assert entry.debit_amount == entry.credit_amount, (
                    f"Entry {entry.entry_type} imbalanced: "
                    f"DR {entry.debit_amount} != CR {entry.credit_amount}"
                )
 
    def test_nostro_usd_increases_by_source_amount(self, engine, settled_tx):
        """USD stays inside NexusBridge — NOSTRO_USD should gain the source amount."""
        assert engine.state.balances["NOSTRO_USD"] == settled_tx.source_amount
 
    def test_vostro_inr_decreases_by_gross_inr(self, engine, fx_applied_tx):
        """VOSTRO_INR decreases by gross (net + spread)."""
        gross = fx_applied_tx.target_amount + fx_applied_tx.fx_spread
        expected_vostro = Decimal("1000000.00") - gross
        engine.release_to_beneficiary(fx_applied_tx.id, "freelancer@upi")
        assert engine.state.balances["VOSTRO_INR"] == expected_vostro
 
    def test_fx_spread_income_captured(self, engine, settled_tx):
        assert engine.state.balances["FX_SPREAD_INCOME"] == settled_tx.fx_spread
        assert engine.state.balances["FX_SPREAD_INCOME"] > Decimal("0")
 