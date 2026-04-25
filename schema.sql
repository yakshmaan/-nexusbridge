-- NexusBridge Phase 1: Double-Entry Ledger Schema
-- Append-only. No UPDATEs on journal_entries. Ever.
 
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
 
-- ─────────────────────────────────────────
-- ACCOUNTS
-- ─────────────────────────────────────────
CREATE TABLE accounts (
    id            UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    code          VARCHAR(40) UNIQUE NOT NULL,   -- e.g. 'NOSTRO_USD', 'VOSTRO_INR'
    name          VARCHAR(120) NOT NULL,
    currency      CHAR(3) NOT NULL,              -- ISO 4217
    account_type  VARCHAR(20) NOT NULL           -- ASSET | LIABILITY | INCOME | EXPENSE
                  CHECK (account_type IN ('ASSET','LIABILITY','INCOME','EXPENSE')),
    is_active     BOOLEAN DEFAULT TRUE,
    created_at    TIMESTAMPTZ DEFAULT NOW()
);
 
-- ─────────────────────────────────────────
-- TRANSACTIONS  (one per payment lifecycle)
-- ─────────────────────────────────────────
CREATE TABLE transactions (
    id               UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    idempotency_key  VARCHAR(128) UNIQUE NOT NULL, -- external_tx_id:leg prevents duplicate processing
    status           VARCHAR(20) NOT NULL DEFAULT 'PENDING'
                     CHECK (status IN ('PENDING','LOCKED','SETTLED','FAILED','REVERSED')),
    source_currency  CHAR(3) NOT NULL,
    target_currency  CHAR(3) NOT NULL,
    source_amount    NUMERIC(18,6) NOT NULL CHECK (source_amount > 0),
    target_amount    NUMERIC(18,6),              -- filled after FX lock
    fx_rate          NUMERIC(18,8),              -- rate at lock time
    fx_spread        NUMERIC(18,6),              -- captured spread in target currency
    description      TEXT,
    metadata         JSONB DEFAULT '{}',
    created_at       TIMESTAMPTZ DEFAULT NOW(),
    locked_at        TIMESTAMPTZ,
    settled_at       TIMESTAMPTZ,
    failed_at        TIMESTAMPTZ
);
 
-- ─────────────────────────────────────────
-- JOURNAL ENTRIES  (immutable double-entry)
-- ─────────────────────────────────────────
CREATE TABLE journal_entries (
    id             UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    transaction_id UUID NOT NULL REFERENCES transactions(id),
    entry_type     VARCHAR(30) NOT NULL,         -- LOCK | FX_EXCHANGE | CREDIT | REVERSAL
    sequence       SMALLINT NOT NULL,            -- ordering within a transaction (1,2,3...)
 
    -- Debit leg
    debit_account_id  UUID NOT NULL REFERENCES accounts(id),
    debit_amount      NUMERIC(18,6) NOT NULL CHECK (debit_amount > 0),
    debit_currency    CHAR(3) NOT NULL,
 
    -- Credit leg
    credit_account_id UUID NOT NULL REFERENCES accounts(id),
    credit_amount     NUMERIC(18,6) NOT NULL CHECK (credit_amount > 0),
    credit_currency   CHAR(3) NOT NULL,
 
    created_at     TIMESTAMPTZ DEFAULT NOW(),
 
    CONSTRAINT no_self_transfer CHECK (debit_account_id != credit_account_id)
);
 
-- Prevent any UPDATE or DELETE on journal_entries at DB level
CREATE RULE no_update_journal AS ON UPDATE TO journal_entries DO INSTEAD NOTHING;
CREATE RULE no_delete_journal AS ON DELETE TO journal_entries DO INSTEAD NOTHING;
 
-- ─────────────────────────────────────────
-- ACCOUNT BALANCES  (materialised, updated atomically)
-- ─────────────────────────────────────────
CREATE TABLE account_balances (
    account_id     UUID PRIMARY KEY REFERENCES accounts(id),
    balance        NUMERIC(18,6) NOT NULL DEFAULT 0,
    last_updated   TIMESTAMPTZ DEFAULT NOW()
);
 
-- ─────────────────────────────────────────
-- RECONCILIATION LOG  (daily suspense checks)
-- ─────────────────────────────────────────
CREATE TABLE reconciliation_log (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    checked_at      TIMESTAMPTZ DEFAULT NOW(),
    suspense_balance NUMERIC(18,6) NOT NULL,
    orphan_count    INTEGER NOT NULL DEFAULT 0,
    status          VARCHAR(10) NOT NULL CHECK (status IN ('CLEAN','DIRTY')),
    details         JSONB DEFAULT '{}'
);
 
-- ─────────────────────────────────────────
-- SEED: Core Accounts
-- ─────────────────────────────────────────
INSERT INTO accounts (code, name, currency, account_type) VALUES
    ('NOSTRO_USD',        'USD held at US correspondent bank',    'USD', 'ASSET'),
    ('VOSTRO_INR',        'INR held at Indian partner bank',      'INR', 'ASSET'),
    ('USER_FLOAT_USD',    'Pooled user funds — USD side',         'USD', 'LIABILITY'),
    ('USER_FLOAT_INR',    'Pooled user funds — INR side',         'INR', 'LIABILITY'),
    ('SETTLEMENT_PENDING','Pending cross-border settlement',      'USD', 'LIABILITY'),
    ('FX_SUSPENSE',       'FX rate-lock to settlement gap',       'INR', 'LIABILITY'),
    ('FX_SPREAD_INCOME',  'Captured FX spread revenue',           'INR', 'INCOME'),
    ('FAILED_TX_RESERVE', 'Reserve for failed transaction refunds','USD','LIABILITY');
 
-- Initialise balances for all accounts
INSERT INTO account_balances (account_id, balance)
SELECT id, 0 FROM accounts;
 
-- ─────────────────────────────────────────
-- INDEXES
-- ─────────────────────────────────────────
CREATE INDEX idx_journal_txn    ON journal_entries(transaction_id);
CREATE INDEX idx_txn_status     ON transactions(status);
CREATE INDEX idx_txn_idempotency ON transactions(idempotency_key);
CREATE INDEX idx_txn_created    ON transactions(created_at DESC);
 