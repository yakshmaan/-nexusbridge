"""
NexusBridge — REST API Server
Run with: python3 scripts/api.py
Then open: http://localhost:5000
"""

import sys, json, logging
from pathlib import Path
from decimal import Decimal
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).parent.parent))

from flask import Flask, jsonify, request, send_from_directory
from ledger.engine import DuplicateTransactionError, InsufficientFundsError
from ledger.pg_engine import PostgresLedgerEngine
from ledger.translator import ISO20022Translator, make_fednow_xml
from ledger.orchestrator import BatchOrchestrator, SQLiteQueue, FXBufferManager
from ledger.fx import get_usd_inr_rate, get_rate_info

logging.basicConfig(level=logging.WARNING)

app = Flask(__name__, static_folder=str(Path(__file__).parent.parent / "dashboard"))

engine     = PostgresLedgerEngine()
translator = ISO20022Translator()
queue      = SQLiteQueue(db_path=Path("nexusbridge_demo.db"))
fx         = FXBufferManager()
orc        = BatchOrchestrator(engine=engine, queue=queue, fx_manager=fx)

engine.fund_account("USER_FLOAT_USD", Decimal("100000.00"))
engine.fund_account("VOSTRO_INR",     Decimal("10000000.00"))
fx.fund(Decimal("10000000.00"))

DEMO_FREELANCERS = [
    ("priya.sharma@oksbi", "Upwork",  9.50),
    ("rahul.dev@ybl",      "Toptal",  35.00),
    ("anjali.k@paytm",     "Fiverr",  8.75),
    ("vikram.r@apl",       "Upwork",  22.00),
    ("deepa.m@oksbi",      "Toptal",  45.00),
    ("arjun.v@oksbi",      "Fiverr",  12.00),
    ("neha.s@ybl",         "Upwork",  18.50),
    ("kiran.p@paytm",      "Toptal",  30.00),
]

_payment_counter = 0
_activity_log    = []

def log_activity(type_, msg, amount=None):
    _activity_log.insert(0, {
        "time":   datetime.now(timezone.utc).strftime("%H:%M:%S"),
        "type":   type_,
        "msg":    msg,
        "amount": amount,
    })
    if len(_activity_log) > 50:
        _activity_log.pop()

@app.route("/")
def index():
    return send_from_directory(
        str(Path(__file__).parent.parent / "dashboard"), "index.html"
    )

@app.route("/api/fx")
def fx_rate():
    return jsonify(get_rate_info())

@app.route("/api/status")
def status():
    sheet   = engine.get_balance_sheet()
    rec     = engine.reconcile_suspense()
    stats   = queue.stats()
    settled = stats.get("SETTLED", {})
    pending = stats.get("PENDING", {})
    failed  = stats.get("FAILED",  {})
    return jsonify({
        "balances": {k: round(v, 2) for k, v in sheet.items()},
        "reconciliation": rec,
        "queue": {
            "settled_count": settled.get("count", 0),
            "settled_usd":   round(settled.get("total_usd", 0) or 0, 2),
            "pending_count": pending.get("count", 0),
            "failed_count":  failed.get("count", 0),
        },
        "fx_buffer": {
            "available_inr": round(float(fx.available), 2),
            "last_rate":     float(fx.buffer.last_rate),
        },
        "fx": get_rate_info(),
    })

@app.route("/api/send", methods=["POST"])
def send_payment():
    global _payment_counter
    data       = request.json or {}
    amount_usd = Decimal(str(data.get("amount_usd", 9.50)))
    live_rate  = get_usd_inr_rate()
    fx_rate    = Decimal(str(data.get("fx_rate") or live_rate))
    upi        = data.get("beneficiary_upi", "freelancer@upi")
    platform   = data.get("platform", "Upwork")

    _payment_counter += 1
    key = f"DASH:{_payment_counter:06d}"

    xml    = make_fednow_xml(amount_usd=str(amount_usd), beneficiary_upi=upi, platform=platform)
    result = translator.translate(xml, amount_usd * fx_rate * Decimal("0.999"))

    if not result.success:
        return jsonify({"error": result.error}), 400

    try:
        tx = engine.initiate_payment(key, amount_usd, metadata={"platform": platform})
        tx = engine.apply_fx_rate(tx.id, fx_rate)
        tx = engine.release_to_beneficiary(tx.id, upi)
        log_activity("SETTLED", f"${float(amount_usd):.2f} → {upi} ({platform}) @ ₹{float(fx_rate):.2f}", float(amount_usd))
        return jsonify({
            "tx_id":        tx.id[:8],
            "status":       tx.status,
            "amount_usd":   float(amount_usd),
            "amount_inr":   float(tx.target_amount),
            "spread_inr":   float(tx.fx_spread),
            "fx_rate":      float(fx_rate),
            "upi_txn_id":   result.upi_payload.txn_id,
            "translate_ms": result.total_ms,
        })
    except (DuplicateTransactionError, InsufficientFundsError) as e:
        return jsonify({"error": str(e)}), 400

@app.route("/api/batch", methods=["POST"])
def run_batch():
    data      = request.json or {}
    count     = int(data.get("count", 10))
    live_rate = get_usd_inr_rate()
    rate      = Decimal(str(data.get("fx_rate") or live_rate))

    submitted = 0
    for i in range(count):
        upi, platform, amt = DEMO_FREELANCERS[i % len(DEMO_FREELANCERS)]
        job_id = orc.submit(
            idempotency_key=f"BATCH:{datetime.now().timestamp():.0f}:{i}",
            amount_usd=Decimal(str(amt)),
            fx_rate=rate,
            beneficiary_upi=upi,
            platform=platform,
        )
        if job_id:
            submitted += 1

    result = orc.run_batch()
    log_activity("BATCH", f"Settled {result.settled}/{result.total} @ ₹{float(rate):.2f} in {result.duration_ms:.0f}ms")

    return jsonify({
        "batch_id":    result.batch_id,
        "submitted":   submitted,
        "settled":     result.settled,
        "failed":      result.failed,
        "total_usd":   float(result.total_usd),
        "total_inr":   float(result.total_inr),
        "duration_ms": round(result.duration_ms, 1),
        "fx_rate":     float(rate),
    })

@app.route("/api/fema")
def fema_report():
    return jsonify(orc.fema_report())

@app.route("/api/activity")
def activity():
    return jsonify(_activity_log[:20])

@app.route("/api/history")
def history():
    return jsonify(engine.get_transaction_history(limit=20))

@app.route("/api/reset", methods=["POST"])
def reset():
    global engine, orc, fx, queue, _payment_counter
    engine = PostgresLedgerEngine()
    engine.fund_account("USER_FLOAT_USD", Decimal("100000.00"))
    engine.fund_account("VOSTRO_INR",     Decimal("10000000.00"))
    fx = FXBufferManager()
    fx.fund(Decimal("10000000.00"))
    queue.clear()
    orc = BatchOrchestrator(engine=engine, queue=queue, fx_manager=fx)
    _activity_log.clear()
    _payment_counter = 0
    log_activity("SYSTEM", "Demo reset")
    return jsonify({"status": "reset"})

if __name__ == "__main__":
    print("\n  NexusBridge Dashboard")
    print("  ─────────────────────────────")
    live = get_rate_info()
    print(f"  Live FX: 1 USD = ₹{live['usd_inr']} ({live['source']})")
    print("  http://localhost:5000\n")
    app.run(debug=False, port=5000)