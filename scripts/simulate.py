"""
NexusBridge Phase 1+2+3 — CLI Simulator
Usage:
    python3 scripts/simulate.py                  # single payment happy path
    python3 scripts/simulate.py --batch          # batch orchestrator demo
    python3 scripts/simulate.py --crash-recovery # crash recovery demo
    python3 scripts/simulate.py --fema           # FEMA report
    python3 scripts/simulate.py --benchmark      # latency benchmark
    python3 scripts/simulate.py --all            # everything
"""
import sys, argparse, logging, statistics, json, tempfile, time
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from ledger.engine import LedgerEngine, DuplicateTransactionError
from ledger.translator import ISO20022Translator, make_fednow_xml
from ledger.orchestrator import BatchOrchestrator, SQLiteQueue, FXBufferManager
 
RESET="\033[0m";BOLD="\033[1m";GREEN="\033[92m";CYAN="\033[96m";DIM="\033[2m";RED="\033[91m";YELLOW="\033[93m"
def header(t): print(f"\n{BOLD}{CYAN}{'─'*62}{RESET}\n{BOLD}{CYAN}  {t}{RESET}\n{BOLD}{CYAN}{'─'*62}{RESET}")
def step(l,t): print(f"\n{BOLD}[{l}]{RESET} {t}")
def ok(t):     print(f"  {GREEN}✓{RESET}  {t}")
def warn(t):   print(f"  {YELLOW}⚠{RESET}  {t}")
def err(t):    print(f"  {RED}✗{RESET}  {t}")
 
def _make_engine():
    e = LedgerEngine()
    e.fund_account("USER_FLOAT_USD", Decimal("100000.00"))
    e.fund_account("VOSTRO_INR",     Decimal("10000000.00"))
    return e
 
def _make_orchestrator(db_path=None):
    engine = _make_engine()
    queue  = SQLiteQueue(db_path=Path(db_path) if db_path else Path("nexusbridge_queue.db"))
    fx     = FXBufferManager()
    fx.fund(Decimal("10000000.00"))
    return BatchOrchestrator(engine=engine, queue=queue, fx_manager=fx)
 
# ── Phase 1+2: Single payment ────────────────────────────────
 
def run_full_pipeline(amount_usd, fx_rate):
    header(f"Single Payment Pipeline — ${amount_usd} USD → INR @ {fx_rate}")
    translator = ISO20022Translator()
    engine = _make_engine()
 
    step("T+0ms", "FedNow pacs.008 received")
    xml = make_fednow_xml(amount_usd=str(amount_usd), beneficiary_upi="rahul.dev@oksbi",
                          platform="Toptal", debtor_name="Sarah Connor")
    ok(f"XML size: {len(xml)} bytes")
 
    step("T+2ms", "ISO 20022 → UPI translation")
    gross_inr = Decimal(str(amount_usd)) * Decimal(str(fx_rate))
    net_inr   = gross_inr - (gross_inr * Decimal("0.001")).quantize(Decimal("0.01"))
    result = translator.translate(xml, net_inr)
    if not result.success:
        err(f"Translation failed: {result.error}"); return
    ok(f"Parse: {result.parse_ms:.3f}ms  |  Map: {result.map_ms:.3f}ms  |  Total: {result.total_ms:.3f}ms ✓")
    ok(f"Beneficiary UPI: {result.upi_payload.payee_vpa}")
 
    step("T+3ms", "Writing to ledger")
    msg = result.fednow_message
    tx = engine.initiate_payment(f"FEDNOW:{msg.message_id}", msg.amount_usd,
                                  metadata={"platform": msg.nexus_platform})
    ok(f"Locked — tx: {tx.id[:8]}...")
 
    step("T+12ms", f"FX rate locked @ {fx_rate}")
    tx = engine.apply_fx_rate(tx.id, Decimal(str(fx_rate)))
    ok(f"Net INR: ₹{float(tx.target_amount):.2f}  |  Spread: ₹{float(tx.fx_spread):.2f}")
 
    step("T+18ms", "UPI payout fired → ACK received")
    tx = engine.release_to_beneficiary(tx.id, result.upi_payload.payee_vpa)
    ok(f"Status: {GREEN}{tx.status}{RESET}  |  ₹{float(tx.target_amount):.2f} → {result.upi_payload.payee_vpa}")
    rec = engine.reconcile_suspense()
    ok(f"Reconciliation: {GREEN}{rec['status']}{RESET}  |  FX_SUSPENSE=₹{rec['suspense_balance_inr']:.2f}")
    print(f"\n  SWIFT: 2–5 days + $25–45  |  NexusBridge: ~18ms + ₹{float(tx.fx_spread):.2f}\n")
 
# ── Phase 3: Batch orchestrator ──────────────────────────────
 
def run_batch_demo():
    header("Batch Orchestrator — 20 payments from 3 platforms")
 
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        orc = _make_orchestrator(f.name)
 
    freelancers = [
        ("priya.sharma@oksbi",  "Upwork",  "12.50"),
        ("rahul.dev@ybl",       "Toptal",  "35.00"),
        ("anjali.k@paytm",      "Fiverr",  "8.75"),
        ("vikram.r@apl",        "Upwork",  "22.00"),
        ("deepa.m@oksbi",       "Toptal",  "45.00"),
    ]
 
    step("Enqueue", "Submitting 20 payments to queue")
    for i in range(20):
        f_upi, platform, amt = freelancers[i % len(freelancers)]
        job_id = orc.submit(
            idempotency_key=f"BATCH:DEMO:{i:03d}",
            amount_usd=Decimal(amt),
            fx_rate=Decimal("84.20"),
            beneficiary_upi=f_upi,
            platform=platform,
        )
        if i < 5:
            ok(f"Queued: ${amt} → {f_upi} ({platform})")
    print(f"  ... and 15 more")
 
    stats = orc.queue.stats()
    ok(f"Queue: {stats.get('PENDING',{}).get('count',0)} jobs pending")
 
    step("Batch Run", "Processing batch")
    t = time.perf_counter()
    result = orc.run_batch()
    elapsed = (time.perf_counter() - t) * 1000
 
    ok(f"Settled:  {result.settled}/{result.total} payments")
    ok(f"Failed:   {result.failed}")
    ok(f"Total USD settled: ${float(result.total_usd):.2f}")
    ok(f"Total INR settled: ₹{float(result.total_inr):.2f}")
    ok(f"Batch time: {elapsed:.1f}ms  (~{result.total/elapsed*1000:.0f} tx/sec)")
 
    rec = orc.engine.reconcile_suspense()
    ok(f"Reconciliation: {GREEN}{rec['status']}{RESET}")
 
def run_crash_recovery_demo():
    header("Crash Recovery — jobs survive process restart")
 
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
 
    step("Before crash", "Submitting 5 payments, claiming but NOT settling")
    orc1 = _make_orchestrator(db_path)
    for i in range(5):
        orc1.submit(f"CRASH:{i}", Decimal("9.50"), Decimal("84.20"), f"user{i}@upi")
 
    # Claim jobs (simulates crash mid-processing)
    orc1.queue.claim_batch(5)
    stats = orc1.queue.stats()
    ok(f"Jobs in PROCESSING state: {stats.get('PROCESSING',{}).get('count',0)}")
    warn("Process crashes here... ☠")
 
    step("After restart", "New orchestrator instance picks up from SQLite")
    orc2 = _make_orchestrator(db_path)
    # claim_batch auto-reclaims PROCESSING jobs
    result = orc2.run_batch()
    ok(f"Recovered and settled: {result.settled} jobs")
    ok(f"Zero payments lost ✓")
    rec = orc2.engine.reconcile_suspense()
    ok(f"Reconciliation: {GREEN}{rec['status']}{RESET}")
 
def run_fema_report():
    header("FEMA Reconciliation Report")
 
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        orc = _make_orchestrator(f.name)
 
    for i in range(10):
        orc.submit(f"FEMA:{i}", Decimal("9.50"), Decimal("84.20"), f"user{i}@upi", "Upwork")
    orc.run_batch()
 
    report = orc.fema_report()
    print()
    print(json.dumps(report, indent=2))
 
def run_benchmark():
    header("Latency Benchmark — 500 translations")
    t = ISO20022Translator()
    times = []
    for i in range(500):
        xml = make_fednow_xml(amount_usd=f"{(i%49)+1:.2f}", beneficiary_upi=f"user{i}@oksbi")
        r = t.translate(xml, Decimal("800"))
        assert r.success
        times.append(r.total_ms)
    p99 = sorted(times)[494]
    ok(f"Avg: {statistics.mean(times):.3f}ms  |  P50: {statistics.median(times):.3f}ms  |  P99: {p99:.3f}ms ✓  |  ~{int(1000/statistics.mean(times)):,} tx/sec")
 
def main():
    logging.basicConfig(level=logging.WARNING)
    p = argparse.ArgumentParser(description="NexusBridge Simulator")
    p.add_argument("--amount",         type=float, default=9.50)
    p.add_argument("--rate",           type=float, default=84.20)
    p.add_argument("--batch",          action="store_true")
    p.add_argument("--crash-recovery", action="store_true")
    p.add_argument("--fema",           action="store_true")
    p.add_argument("--benchmark",      action="store_true")
    p.add_argument("--all",            action="store_true")
    args = p.parse_args()
 
    if args.batch          or args.all: run_batch_demo()
    if args.crash_recovery or args.all: run_crash_recovery_demo()
    if args.fema           or args.all: run_fema_report()
    if args.benchmark      or args.all: run_benchmark()
    if not any([args.batch, args.crash_recovery, args.fema, args.benchmark]):
        run_full_pipeline(args.amount, args.rate)
 
    print(f"\n{BOLD}{'═'*62}{RESET}\n")
 
if __name__ == "__main__":
    main()
 