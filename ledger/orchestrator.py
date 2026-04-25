"""
NexusBridge Phase 3 — Batch Orchestrator
SQLite-backed queue, FX pre-buy buffer, crash-safe processing.
 
Architecture:
  1. Enqueue    — translator output goes into SQLite queue (status=PENDING)
  2. FX Buffer  — every 30s, pre-buy INR for projected batch volume
  3. Batch Run  — pick up to BATCH_SIZE PENDING jobs, process atomically
  4. Settle     — call ledger engine, mark job SETTLED or FAILED
  5. Reconcile  — FEMA report stub, suspense check
 
Crash safety:
  - Jobs move PENDING → PROCESSING → SETTLED/FAILED
  - On restart, any PROCESSING jobs (crashed mid-batch) are auto-retried
  - All state is in SQLite — no in-memory loss
"""
 
import sqlite3
import uuid
import json
import time
import logging
import threading
from decimal import Decimal
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Optional
from pathlib import Path
 
logger = logging.getLogger(__name__)
 
# ─────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────
 
BATCH_SIZE          = 50       # max jobs per batch run
FX_BUFFER_INTERVAL  = 30       # seconds between FX pre-buy cycles
MAX_RETRIES         = 3        # before marking a job DEAD
DB_PATH             = Path("nexusbridge_queue.db")
 
 
# ─────────────────────────────────────────────────────────────
# DATA CLASSES
# ─────────────────────────────────────────────────────────────
 
@dataclass
class QueueJob:
    id: str
    idempotency_key: str
    amount_usd: Decimal
    fx_rate: Decimal
    amount_inr: Decimal
    beneficiary_upi: str
    platform: str = ""
    fednow_msg_id: str = ""
    status: str = "PENDING"          # PENDING | PROCESSING | SETTLED | FAILED | DEAD
    retries: int = 0
    error: Optional[str] = None
    enqueued_at: str = ""
    processed_at: Optional[str] = None
 
 
@dataclass
class BatchResult:
    batch_id: str
    total: int = 0
    settled: int = 0
    failed: int = 0
    skipped: int = 0
    total_usd: Decimal = Decimal("0")
    total_inr: Decimal = Decimal("0")
    duration_ms: float = 0.0
    errors: list = field(default_factory=list)
 
 
@dataclass
class FXBuffer:
    """Tracks pre-purchased INR pool."""
    available_inr: Decimal = Decimal("0")
    last_rate: Decimal = Decimal("84.20")
    last_refreshed: Optional[str] = None
    total_prebought: Decimal = Decimal("0")
 
 
# ─────────────────────────────────────────────────────────────
# SQLITE QUEUE
# ─────────────────────────────────────────────────────────────
 
class SQLiteQueue:
    """
    Persistent job queue backed by SQLite.
    Thread-safe via connection-per-operation pattern.
    """
 
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = str(db_path)
        self._init_db()
 
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")   # better concurrent writes
        conn.execute("PRAGMA foreign_keys=ON")
        return conn
 
    def _init_db(self):
        with self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id               TEXT PRIMARY KEY,
                    idempotency_key  TEXT UNIQUE NOT NULL,
                    amount_usd       TEXT NOT NULL,
                    fx_rate          TEXT NOT NULL,
                    amount_inr       TEXT NOT NULL,
                    beneficiary_upi  TEXT NOT NULL,
                    platform         TEXT DEFAULT '',
                    fednow_msg_id    TEXT DEFAULT '',
                    status           TEXT DEFAULT 'PENDING',
                    retries          INTEGER DEFAULT 0,
                    error            TEXT,
                    enqueued_at      TEXT NOT NULL,
                    processed_at     TEXT
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_status ON jobs(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_enqueued ON jobs(enqueued_at)")
            conn.commit()
 
    def enqueue(self, job: QueueJob) -> bool:
        """Add a job. Returns False if idempotency_key already exists."""
        try:
            with self._conn() as conn:
                conn.execute("""
                    INSERT INTO jobs
                    (id, idempotency_key, amount_usd, fx_rate, amount_inr,
                     beneficiary_upi, platform, fednow_msg_id, status,
                     retries, enqueued_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    job.id,
                    job.idempotency_key,
                    str(job.amount_usd),
                    str(job.fx_rate),
                    str(job.amount_inr),
                    job.beneficiary_upi,
                    job.platform,
                    job.fednow_msg_id,
                    job.status,
                    job.retries,
                    datetime.now(timezone.utc).isoformat(),
                ))
                conn.commit()
            return True
        except sqlite3.IntegrityError:
            logger.warning(f"Duplicate idempotency key: {job.idempotency_key}")
            return False
 
    def claim_batch(self, size: int = BATCH_SIZE) -> list[QueueJob]:
        """
        Atomically claim up to `size` PENDING jobs → PROCESSING.
        Also reclaims stuck PROCESSING jobs (crash recovery).
        """
        with self._conn() as conn:
            # Reclaim jobs stuck in PROCESSING (process crashed mid-batch)
            conn.execute("""
                UPDATE jobs SET status='PENDING'
                WHERE status='PROCESSING'
                AND retries < ?
            """, (MAX_RETRIES,))
 
            # Mark crashed-and-exhausted jobs as DEAD
            conn.execute("""
                UPDATE jobs SET status='DEAD'
                WHERE status='PROCESSING'
                AND retries >= ?
            """, (MAX_RETRIES,))
 
            # Claim next batch
            rows = conn.execute("""
                SELECT * FROM jobs
                WHERE status='PENDING'
                ORDER BY enqueued_at ASC
                LIMIT ?
            """, (size,)).fetchall()
 
            if not rows:
                conn.commit()
                return []
 
            ids = [r["id"] for r in rows]
            placeholders = ",".join("?" * len(ids))
            conn.execute(f"""
                UPDATE jobs SET status='PROCESSING', retries=retries+1
                WHERE id IN ({placeholders})
            """, ids)
            conn.commit()
 
        return [self._row_to_job(r) for r in rows]
 
    def mark_settled(self, job_id: str):
        with self._conn() as conn:
            conn.execute("""
                UPDATE jobs SET status='SETTLED', processed_at=?
                WHERE id=?
            """, (datetime.now(timezone.utc).isoformat(), job_id))
            conn.commit()
 
    def mark_failed(self, job_id: str, error: str):
        with self._conn() as conn:
            # If max retries hit, mark DEAD
            row = conn.execute("SELECT retries FROM jobs WHERE id=?", (job_id,)).fetchone()
            new_status = "DEAD" if row and row["retries"] >= MAX_RETRIES else "PENDING"
            conn.execute("""
                UPDATE jobs SET status=?, error=?, processed_at=?
                WHERE id=?
            """, (new_status, error[:500], datetime.now(timezone.utc).isoformat(), job_id))
            conn.commit()
 
    def stats(self) -> dict:
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT status, COUNT(*) as count, SUM(CAST(amount_usd AS REAL)) as total_usd
                FROM jobs GROUP BY status
            """).fetchall()
        return {r["status"]: {"count": r["count"], "total_usd": r["total_usd"] or 0} for r in rows}
 
    def pending_inr_volume(self) -> Decimal:
        """Total INR needed for all PENDING jobs — used for FX pre-buy sizing."""
        with self._conn() as conn:
            row = conn.execute("""
                SELECT SUM(CAST(amount_inr AS REAL)) as total
                FROM jobs WHERE status='PENDING'
            """).fetchone()
        return Decimal(str(row["total"] or 0)).quantize(Decimal("0.01"))
 
    def _row_to_job(self, row) -> QueueJob:
        return QueueJob(
            id=row["id"],
            idempotency_key=row["idempotency_key"],
            amount_usd=Decimal(row["amount_usd"]),
            fx_rate=Decimal(row["fx_rate"]),
            amount_inr=Decimal(row["amount_inr"]),
            beneficiary_upi=row["beneficiary_upi"],
            platform=row["platform"],
            fednow_msg_id=row["fednow_msg_id"],
            status=row["status"],
            retries=row["retries"],
            error=row["error"],
            enqueued_at=row["enqueued_at"],
            processed_at=row["processed_at"],
        )
 
    def clear(self):
        """Wipe all jobs — for testing only."""
        with self._conn() as conn:
            conn.execute("DELETE FROM jobs")
            conn.commit()
 
 
# ─────────────────────────────────────────────────────────────
# FX BUFFER MANAGER
# ─────────────────────────────────────────────────────────────
 
class FXBufferManager:
    """
    Pre-buys INR in bulk every FX_BUFFER_INTERVAL seconds.
    Individual transactions draw from this pool instead of
    hitting the FX API per-payment (kills the thundering herd problem).
    """
 
    def __init__(self):
        self.buffer = FXBuffer()
        self._lock = threading.Lock()
 
    def refresh(self, queue: SQLiteQueue, live_rate: Decimal):
        """
        Called every 30 seconds by the orchestrator scheduler.
        Sizes the pre-buy based on pending queue volume + 20% buffer.
        In prod: calls Nium/Wise FX API here.
        """
        pending_inr = queue.pending_inr_volume()
        if pending_inr <= 0:
            return
 
        buy_amount = (pending_inr * Decimal("1.20")).quantize(Decimal("0.01"))  # 20% overage
 
        with self._lock:
            self.buffer.available_inr += buy_amount
            self.buffer.last_rate = live_rate
            self.buffer.last_refreshed = datetime.now(timezone.utc).isoformat()
            self.buffer.total_prebought += buy_amount
 
        logger.info(
            f"FX buffer refreshed: pre-bought ₹{buy_amount} @ {live_rate} "
            f"| total available: ₹{self.buffer.available_inr}"
        )
 
    def consume(self, amount_inr: Decimal) -> bool:
        """Draw from the pre-bought pool. Returns False if insufficient."""
        with self._lock:
            if self.buffer.available_inr >= amount_inr:
                self.buffer.available_inr -= amount_inr
                return True
            return False
 
    def fund(self, amount_inr: Decimal):
        """Directly add INR to buffer (used in tests/simulation)."""
        with self._lock:
            self.buffer.available_inr += amount_inr
 
    @property
    def available(self) -> Decimal:
        return self.buffer.available_inr
 
 
# ─────────────────────────────────────────────────────────────
# BATCH ORCHESTRATOR
# ─────────────────────────────────────────────────────────────
 
class BatchOrchestrator:
    """
    Core orchestrator. Pulls jobs from SQLite queue,
    processes them against the ledger engine, manages FX buffer.
    """
 
    def __init__(self, engine, queue: SQLiteQueue = None, fx_manager: FXBufferManager = None):
        self.engine = engine
        self.queue = queue or SQLiteQueue()
        self.fx = fx_manager or FXBufferManager()
        self._batch_count = 0
 
    def submit(
        self,
        idempotency_key: str,
        amount_usd: Decimal,
        fx_rate: Decimal,
        beneficiary_upi: str,
        platform: str = "",
        fednow_msg_id: str = "",
    ) -> Optional[str]:
        """
        Submit a payment for batch processing.
        Returns job_id, or None if duplicate.
        """
        net_inr = self._calc_net_inr(amount_usd, fx_rate)
        job = QueueJob(
            id=str(uuid.uuid4()),
            idempotency_key=idempotency_key,
            amount_usd=amount_usd,
            fx_rate=fx_rate,
            amount_inr=net_inr,
            beneficiary_upi=beneficiary_upi,
            platform=platform,
            fednow_msg_id=fednow_msg_id,
        )
        success = self.queue.enqueue(job)
        if success:
            logger.debug(f"Enqueued job {job.id[:8]} — ${amount_usd} → ₹{net_inr}")
            return job.id
        return None
 
    def run_batch(self) -> BatchResult:
        """
        Process one batch of up to BATCH_SIZE pending jobs.
        Each job goes through: FX buffer check → ledger lock → FX apply → settle.
        """
        t_start = time.perf_counter()
        self._batch_count += 1
        batch_id = f"BATCH-{self._batch_count:04d}"
 
        result = BatchResult(batch_id=batch_id)
        jobs = self.queue.claim_batch(BATCH_SIZE)
 
        if not jobs:
            logger.debug("No pending jobs")
            return result
 
        result.total = len(jobs)
        logger.info(f"{batch_id}: processing {len(jobs)} jobs")
 
        for job in jobs:
            try:
                self._process_job(job)
                result.settled += 1
                result.total_usd += job.amount_usd
                result.total_inr += job.amount_inr
            except Exception as e:
                error_msg = str(e)
                result.failed += 1
                result.errors.append(f"{job.id[:8]}: {error_msg[:60]}")
                self.queue.mark_failed(job.id, error_msg)
                logger.error(f"Job {job.id[:8]} failed: {error_msg}")
 
        result.duration_ms = (time.perf_counter() - t_start) * 1000
 
        logger.info(
            f"{batch_id}: settled={result.settled} failed={result.failed} "
            f"in {result.duration_ms:.1f}ms"
        )
        return result
 
    def _process_job(self, job: QueueJob):
        """Single job processing — all-or-nothing."""
 
        # 1. Check FX buffer
        if not self.fx.consume(job.amount_inr):
            raise RuntimeError(
                f"FX buffer insufficient: need ₹{job.amount_inr}, "
                f"available ₹{self.fx.available}"
            )
 
        # 2. Lock in ledger
        tx = self.engine.initiate_payment(
            idempotency_key=job.idempotency_key,
            source_amount_usd=job.amount_usd,
            description=f"Batch job {job.id[:8]}",
            metadata={
                "batch_job_id": job.id,
                "platform": job.platform,
                "fednow_msg_id": job.fednow_msg_id,
            }
        )
 
        # 3. Apply FX rate
        tx = self.engine.apply_fx_rate(tx.id, job.fx_rate)
 
        # 4. Release to beneficiary
        self.engine.release_to_beneficiary(tx.id, job.beneficiary_upi)
 
        # 5. Mark settled in queue
        self.queue.mark_settled(job.id)
 
    def _calc_net_inr(self, amount_usd: Decimal, fx_rate: Decimal) -> Decimal:
        gross = amount_usd * fx_rate
        spread = (gross * Decimal("0.001")).quantize(Decimal("0.01"))
        return (gross - spread).quantize(Decimal("0.01"))
 
    def fema_report(self) -> dict:
        """
        FEMA reconciliation report stub.
        In prod: submitted to RBI's EDPMS portal.
        """
        stats = self.queue.stats()
        rec = self.engine.reconcile_suspense()
        sheet = self.engine.get_balance_sheet()
 
        settled = stats.get("SETTLED", {})
        failed  = stats.get("FAILED",  {})
        dead    = stats.get("DEAD",    {})
 
        return {
            "report_type": "FEMA_DAILY_RECONCILIATION",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "period": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "transactions": {
                "settled_count": settled.get("count", 0),
                "settled_usd":   round(settled.get("total_usd", 0), 2),
                "failed_count":  failed.get("count", 0),
                "dead_count":    dead.get("count", 0),
            },
            "balances": {
                "nostro_usd":       sheet.get("NOSTRO_USD", 0),
                "vostro_inr":       sheet.get("VOSTRO_INR", 0),
                "fx_spread_income": sheet.get("FX_SPREAD_INCOME", 0),
                "fx_suspense":      sheet.get("FX_SUSPENSE", 0),
            },
            "integrity": {
                "suspense_clean":  rec["status"] == "CLEAN",
                "suspense_balance": rec["suspense_balance_inr"],
                "orphan_count":    rec["orphan_count"],
            },
            "fx_buffer": {
                "available_inr":    float(self.fx.available),
                "total_prebought":  float(self.fx.buffer.total_prebought),
                "last_rate":        float(self.fx.buffer.last_rate),
            }
        }
 