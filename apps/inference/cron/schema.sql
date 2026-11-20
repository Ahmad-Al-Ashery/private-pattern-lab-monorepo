-- Shared batch tables. Apply as the in-pod superuser ``postgres`` (socket).
-- TCP user ``app`` cannot create tables.

CREATE TABLE IF NOT EXISTS inference_batch (
    id BIGSERIAL PRIMARY KEY,
    start_txn_id TEXT NOT NULL,
    end_txn_id TEXT NOT NULL,
    start_txn_timestamp TIMESTAMPTZ,
    end_txn_timestamp TIMESTAMPTZ,
    row_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS inference_result (
    id BIGSERIAL PRIMARY KEY,
    batch_id BIGINT REFERENCES inference_batch(id),
    txn_id TEXT NOT NULL,
    customer_id TEXT,
    payer_account_number TEXT,
    payee_account_number TEXT,
    label TEXT,
    reason TEXT,
    confidence REAL,
    updates JSONB,
    raw_output TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- v1.3 intent LoRA: reason is a list of codes from intent/ETL/prompts/reason_codes.json.
-- ``reason`` keeps the same codes comma-joined for older readers.
ALTER TABLE inference_result ADD COLUMN IF NOT EXISTS reason_codes JSONB;

CREATE TABLE IF NOT EXISTS mule_result (
    id BIGSERIAL PRIMARY KEY,
    batch_id BIGINT REFERENCES inference_batch(id),
    account_id TEXT NOT NULL,
    call TEXT,
    score REAL,
    marks JSONB,
    activity JSONB,
    model_scored BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS sequence_result (
    id BIGSERIAL PRIMARY KEY,
    batch_id BIGINT REFERENCES inference_batch(id),
    entity_id TEXT NOT NULL,
    txn_id TEXT,
    ts TIMESTAMPTZ,
    direction TEXT,
    counterparty_id TEXT,
    novelty SMALLINT,
    sequence_likelihood_score REAL,
    sequence_anomaly_score REAL,
    behavioral_drift_score REAL,
    amount_surprise_score REAL,
    timing_surprise_score REAL,
    channel_surprise_score REAL,
    beneficiary_surprise_score REAL,
    counterparty_novelty_score REAL,
    sequence_reason_codes JSONB,
    normality_confidence REAL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS motif (
    id BIGSERIAL PRIMARY KEY,
    batch_id BIGINT REFERENCES inference_batch(id),
    entity_id TEXT NOT NULL,
    motif_id TEXT NOT NULL,
    sequence JSONB NOT NULL,
    window TEXT,
    start_event TEXT,
    end_event TEXT,
    start_ts TIMESTAMPTZ,
    end_ts TIMESTAMPTZ,
    conditions JSONB,
    intent_label TEXT,
    tactic_stage TEXT,
    reason_codes JSONB,
    evidence JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS ato_batch (
    id BIGSERIAL PRIMARY KEY,
    start_login_id TEXT NOT NULL,
    end_login_id TEXT NOT NULL,
    start_login_timestamp TIMESTAMPTZ,
    end_login_timestamp TIMESTAMPTZ,
    row_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS ato_result (
    id BIGSERIAL PRIMARY KEY,
    batch_id BIGINT REFERENCES ato_batch(id),
    login_id UUID NOT NULL,
    user_id TEXT,
    login_timestamp TIMESTAMPTZ,
    ip_address TEXT,
    login_successful BOOLEAN,
    score REAL,
    probability REAL,
    risk_band TEXT,
    is_ato BOOLEAN,
    label_mass REAL,
    n_sessions INTEGER,
    n_other_sessions INTEGER,
    n_linked_accounts INTEGER,
    freeman_score REAL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS mule_result_batch_id_idx ON mule_result (batch_id);
CREATE INDEX IF NOT EXISTS sequence_result_batch_id_idx ON sequence_result (batch_id);
CREATE INDEX IF NOT EXISTS motif_batch_id_idx ON motif (batch_id);
CREATE INDEX IF NOT EXISTS ato_result_batch_id_idx ON ato_result (batch_id);

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE inference_batch TO app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE inference_result TO app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE mule_result TO app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE sequence_result TO app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE motif TO app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE ato_batch TO app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE ato_result TO app;
GRANT USAGE, SELECT, UPDATE ON SEQUENCE inference_batch_id_seq TO app;
GRANT USAGE, SELECT, UPDATE ON SEQUENCE inference_result_id_seq TO app;
GRANT USAGE, SELECT, UPDATE ON SEQUENCE mule_result_id_seq TO app;
GRANT USAGE, SELECT, UPDATE ON SEQUENCE sequence_result_id_seq TO app;
GRANT USAGE, SELECT, UPDATE ON SEQUENCE motif_id_seq TO app;
GRANT USAGE, SELECT, UPDATE ON SEQUENCE ato_batch_id_seq TO app;
GRANT USAGE, SELECT, UPDATE ON SEQUENCE ato_result_id_seq TO app;
