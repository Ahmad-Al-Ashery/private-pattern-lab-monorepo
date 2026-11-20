-- Run as the postgres superuser on database postgres (in-pod socket):
--   kubectl exec -i -n postgres postgres-1 -- psql -U postgres -d postgres < inference/schema/inference.sql
-- TCP user `app` cannot create these tables. Create them here, then grant DML + serial sequences.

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

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE inference_batch TO app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE inference_result TO app;
GRANT USAGE, SELECT, UPDATE ON SEQUENCE inference_batch_id_seq TO app;
GRANT USAGE, SELECT, UPDATE ON SEQUENCE inference_result_id_seq TO app;
