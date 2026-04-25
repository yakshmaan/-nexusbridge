"""
NexusBridge Phase 3 — Orchestrator Tests
Run with: python3 -m pytest tests/ -v
"""
 
import pytest
from decimal import Decimal
from pathlib import Path
import sys, tempfile, os
 
sys.path.insert(0, str(Path(__file__).parent.parent))
 
from ledger.engine import LedgerEngine
from ledger.orchestrator import BatchOrchestrator, SQLiteQueue, FXBufferManager, BATCH_SIZE
 
 
# ─── Fixtures ────────────────────────────────────────────────
 
@pytest.fixture
def tmp_db(tmp_path):
    return tmp_path / "test_queue.db"
 
@pytest.fixture
def queue(tmp_db):
    return SQLiteQueue(db_path=tmp_db)
 
@pytest.fixture
def engine():
    e = LedgerEngine()
    e.fund_account("USER_FLOAT_USD", Decimal("100000.00"))
    e.fund_account("VOSTRO_INR",     Decimal("10000000.00"))
    return e
 
@pytest.fixture
def fx(engine):
    fx = FXBufferManager()
    fx.fund(Decimal("10000000.00"))   # pre-fund buffer
    return fx
 
@pytest.fixture
def orchestrator(engine, queue, fx):
    return BatchOrchestrator(engine=engine, queue=queue, fx_manager=fx)
 
 
# ─── Queue Tests ─────────────────────────────────────────────
 
class TestSQLiteQueue:
 
    def test_enqueue_returns_true(self, queue):
        from ledger.orchestrator import QueueJob
        job = QueueJob(
            id="job-1", idempotency_key="KEY:001",
            amount_usd=Decimal("9.50"), fx_rate=Decimal("84.20"),
            amount_inr=Decimal("799.10"), beneficiary_upi="user@upi",
        )
        assert queue.enqueue(job) is True
 
    def test_duplicate_key_returns_false(self, queue):
        from ledger.orchestrator import QueueJob
        job = QueueJob(id="job-2", idempotency_key="KEY:DUPE",
            amount_usd=Decimal("9.50"), fx_rate=Decimal("84.20"),
            amount_inr=Decimal("799.10"), beneficiary_upi="user@upi")
        queue.enqueue(job)
        job2 = QueueJob(id="job-3", idempotency_key="KEY:DUPE",
            amount_usd=Decimal("9.50"), fx_rate=Decimal("84.20"),
            amount_inr=Decimal("799.10"), beneficiary_upi="user@upi")
        assert queue.enqueue(job2) is False
 
    def test_claim_batch_moves_to_processing(self, queue):
        from ledger.orchestrator import QueueJob
        for i in range(5):
            queue.enqueue(QueueJob(id=f"job-{i}", idempotency_key=f"KEY:{i}",
                amount_usd=Decimal("9.50"), fx_rate=Decimal("84.20"),
                amount_inr=Decimal("799.10"), beneficiary_upi="user@upi"))
        jobs = queue.claim_batch(3)
        assert len(jobs) == 3
        stats = queue.stats()
        assert stats["PROCESSING"]["count"] == 3
        assert stats["PENDING"]["count"] == 2
 
    def test_mark_settled(self, queue):
        from ledger.orchestrator import QueueJob
        job = QueueJob(id="settle-1", idempotency_key="KEY:SETTLE",
            amount_usd=Decimal("9.50"), fx_rate=Decimal("84.20"),
            amount_inr=Decimal("799.10"), beneficiary_upi="user@upi")
        queue.enqueue(job)
        queue.claim_batch(1)
        queue.mark_settled("settle-1")
        assert queue.stats()["SETTLED"]["count"] == 1
 
    def test_crash_recovery_reclaims_processing_jobs(self, queue):
        """Jobs stuck in PROCESSING (simulated crash) are reclaimed on next claim."""
        from ledger.orchestrator import QueueJob
        for i in range(3):
            queue.enqueue(QueueJob(id=f"crash-{i}", idempotency_key=f"CRASH:{i}",
                amount_usd=Decimal("9.50"), fx_rate=Decimal("84.20"),
                amount_inr=Decimal("799.10"), beneficiary_upi="user@upi"))
        # Claim but don't settle (simulate crash)
        queue.claim_batch(3)
        assert queue.stats().get("PROCESSING", {}).get("count", 0) == 3
 
        # Next claim should recover them
        recovered = queue.claim_batch(3)
        assert len(recovered) == 3
 
    def test_pending_inr_volume(self, queue):
        from ledger.orchestrator import QueueJob
        for i in range(3):
            queue.enqueue(QueueJob(id=f"vol-{i}", idempotency_key=f"VOL:{i}",
                amount_usd=Decimal("9.50"), fx_rate=Decimal("84.20"),
                amount_inr=Decimal("799.10"), beneficiary_upi="user@upi"))
        vol = queue.pending_inr_volume()
        assert vol == Decimal("2397.30")
 
 
# ─── FX Buffer Tests ─────────────────────────────────────────
 
class TestFXBuffer:
 
    def test_consume_reduces_balance(self, fx):
        initial = fx.available
        fx.consume(Decimal("1000.00"))
        assert fx.available == initial - Decimal("1000.00")
 
    def test_consume_returns_false_if_insufficient(self):
        fx = FXBufferManager()
        fx.fund(Decimal("100.00"))
        assert fx.consume(Decimal("200.00")) is False
 
    def test_consume_returns_true_if_sufficient(self, fx):
        assert fx.consume(Decimal("500.00")) is True
 
    def test_refresh_adds_to_buffer(self, tmp_db):
        from ledger.orchestrator import QueueJob
        q = SQLiteQueue(db_path=tmp_db)
        for i in range(5):
            q.enqueue(QueueJob(id=f"fx-{i}", idempotency_key=f"FX:{i}",
                amount_usd=Decimal("9.50"), fx_rate=Decimal("84.20"),
                amount_inr=Decimal("799.10"), beneficiary_upi="user@upi"))
        fx = FXBufferManager()
        fx.refresh(q, Decimal("84.20"))
        assert fx.available > Decimal("0")
 
 
# ─── Orchestrator Tests ───────────────────────────────────────
 
class TestBatchOrchestrator:
 
    def test_submit_returns_job_id(self, orchestrator):
        job_id = orchestrator.submit(
            idempotency_key="ORC:001",
            amount_usd=Decimal("9.50"),
            fx_rate=Decimal("84.20"),
            beneficiary_upi="freelancer@upi",
        )
        assert job_id is not None
 
    def test_duplicate_submit_returns_none(self, orchestrator):
        orchestrator.submit("ORC:DUPE", Decimal("9.50"), Decimal("84.20"), "u@upi")
        result = orchestrator.submit("ORC:DUPE", Decimal("9.50"), Decimal("84.20"), "u@upi")
        assert result is None
 
    def test_run_batch_settles_jobs(self, orchestrator):
        for i in range(5):
            orchestrator.submit(f"ORC:BATCH:{i}", Decimal("9.50"), Decimal("84.20"), f"user{i}@upi")
        result = orchestrator.run_batch()
        assert result.settled == 5
        assert result.failed == 0
 
    def test_run_batch_empty_queue(self, orchestrator):
        result = orchestrator.run_batch()
        assert result.total == 0
        assert result.settled == 0
 
    def test_batch_respects_batch_size(self, orchestrator):
        for i in range(BATCH_SIZE + 10):
            orchestrator.submit(f"ORC:SIZE:{i}", Decimal("9.50"), Decimal("84.20"), f"u{i}@upi")
        result = orchestrator.run_batch()
        assert result.total == BATCH_SIZE
 
    def test_run_batch_reconciliation_clean(self, orchestrator):
        for i in range(3):
            orchestrator.submit(f"ORC:REC:{i}", Decimal("9.50"), Decimal("84.20"), f"u{i}@upi")
        orchestrator.run_batch()
        rec = orchestrator.engine.reconcile_suspense()
        assert rec["status"] == "CLEAN"
 
    def test_fx_buffer_depleted_fails_job(self, engine, queue):
        empty_fx = FXBufferManager()  # no funds
        orc = BatchOrchestrator(engine=engine, queue=queue, fx_manager=empty_fx)
        orc.submit("FX:EMPTY:001", Decimal("9.50"), Decimal("84.20"), "u@upi")
        result = orc.run_batch()
        assert result.failed == 1
 
    def test_batch_total_usd_correct(self, orchestrator):
        for i in range(3):
            orchestrator.submit(f"ORC:USD:{i}", Decimal("10.00"), Decimal("84.20"), f"u{i}@upi")
        result = orchestrator.run_batch()
        assert result.total_usd == Decimal("30.00")
 
    def test_fema_report_structure(self, orchestrator):
        orchestrator.submit("FEMA:001", Decimal("9.50"), Decimal("84.20"), "u@upi")
        orchestrator.run_batch()
        report = orchestrator.fema_report()
        assert report["report_type"] == "FEMA_DAILY_RECONCILIATION"
        assert "transactions" in report
        assert "balances" in report
        assert "integrity" in report
        assert report["integrity"]["suspense_clean"] is True
        assert report["transactions"]["settled_count"] == 1
 
    def test_fema_report_captures_spread_income(self, orchestrator):
        orchestrator.submit("FEMA:002", Decimal("9.50"), Decimal("84.20"), "u@upi")
        orchestrator.run_batch()
        report = orchestrator.fema_report()
        assert report["balances"]["fx_spread_income"] > 0
 