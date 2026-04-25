# NexusBridge

Cross-border micro-payment infrastructure for the Indo-US gig economy corridor. Enables sub-50ms virtual settlement between FedNow (USD) and UPI (INR) for transactions under $50 — eliminating the $25–45 SWIFT fee that makes micro-gigs economically unviable.

## The Problem

SWIFT-based settlements take 2–5 business days and cost $25–45 per transaction. For a $9.50 freelancer payment, that fee is 47% of the transaction value. Indian freelancers on Upwork, Toptal, and Fiverr are effectively locked out of micro-gigs.

## The Solution

NexusBridge uses pre-funded Vostro/Nostro liquidity pools to enable instant local-to-local transfers with a 10 bps spread (₹0.80 on a $9.50 payment).

## Architecture

```
FedNow XML → ISO 20022 Translator → Double-Entry Ledger → UPI Payout
                                           ↓
                                    Postgres (persistent)
                                           ↓
                                  Batch Orchestrator (SQLite queue)
                                           ↓
                                  Flask API + Live Dashboard
```

### Components

- **Ledger Engine** (`ledger/engine.py`) — Append-only double-entry accounting with FX suspense integrity checks and idempotency guards
- **ISO 20022 Translator** (`ledger/translator.py`) — Parses FedNow pacs.008 XML and maps to UPI-compatible JSON in <1ms. P99 latency: 0.3ms
- **Batch Orchestrator** (`ledger/orchestrator.py`) — SQLite-backed crash-safe queue with FX pre-buy buffer and FEMA reconciliation
- **Postgres Engine** (`ledger/pg_engine.py`) — Production persistence layer, data survives restarts
- **Live FX** (`ledger/fx.py`) — Real USD/INR rates from ExchangeRate-API, cached 30s
- **Dashboard** (`dashboard/index.html` + `scripts/api.py`) — Flask REST API with live operations dashboard

## Performance

| Metric | Value |
|--------|-------|
| Translation latency (avg) | 0.13ms |
| Translation latency (P99) | 0.3ms |
| Throughput (single thread) | ~7,500 tx/sec |
| Target vs SWIFT | 18ms vs 2–5 days |

## Quick Start

### Prerequisites
- Python 3.10+
- PostgreSQL 15+

### Install

```bash
git clone https://github.com/YOUR_USERNAME/nexusbridge.git
cd nexusbridge
pip3 install flask psycopg2-binary requests python-dotenv pytest
```

### Database Setup

```bash
createdb nexusbridge
psql nexusbridge < schema.sql
```

### Environment

Create a `.env` file in the root:

```
EXCHANGE_RATE_API_KEY=your_key_here
```

Get a free API key at [exchangerate-api.com](https://www.exchangerate-api.com).

### Run Tests

```bash
python3 -m pytest tests/ -v
```

### Run Dashboard

```bash
python3 scripts/api.py
```

Open `http://localhost:5000`

### Run CLI Simulator

```bash
python3 scripts/simulate.py --all
```

## Project Structure

```
nexusbridge/
├── ledger/
│   ├── engine.py         # Double-entry ledger core
│   ├── translator.py     # ISO 20022 → UPI translator
│   ├── orchestrator.py   # Batch processing + SQLite queue
│   ├── pg_engine.py      # Postgres persistence layer
│   └── fx.py             # Live FX rate module
├── tests/
│   ├── test_ledger.py
│   ├── test_translator.py
│   └── test_orchestrator.py
├── scripts/
│   ├── api.py            # Flask REST API server
│   └── simulate.py       # CLI simulator
├── dashboard/
│   └── index.html        # Live operations dashboard
└── schema.sql            # Postgres schema
```

## Key Design Decisions

**Why Decimal not float for money?** Floating point arithmetic introduces rounding errors in financial calculations. `Decimal("9.50") * Decimal("84.20")` is exact. `9.50 * 84.20` is not.

**Why append-only ledger?** Reversals are new entries, never edits. This gives a complete audit trail for RBI and FinCEN reporting and makes the ledger tamper-evident.

**Why FX_SUSPENSE account?** Any non-zero balance at end-of-day indicates an orphaned transaction — a payment debited on the USD side but not yet credited on the INR side. It's the integrity sentinel.

**Why SQLite for the queue?** Crash safety without a Kafka server. If the process dies mid-batch, SQLite recovers all PROCESSING jobs on restart. Zero payments lost.

## Test Coverage

70 tests across 3 test files covering happy path, idempotency, insufficient funds, reversals, double-entry integrity, XML parsing, UPI mapping, validation, latency benchmarks, batch processing, and crash recovery.

## Built With

- Python 3.10
- PostgreSQL 15
- Flask
- psycopg2
- ISO 20022 (pacs.008.001.08)

## Author

Built as a portfolio project demonstrating fintech infrastructure engineering — specifically the Indo-US payment corridor problem.
