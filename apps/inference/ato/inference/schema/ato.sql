-- Run as the postgres superuser on database postgres (in-pod socket):
--   kubectl exec -i -n postgres postgres-1 -- psql -U postgres -d postgres < ato/inference/schema/ato.sql
-- TCP user `app` cannot create these tables. Create them here, then grant DML + serial sequences.
-- The cron applies cron/schema.sql, which holds the same two tables.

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

CREATE INDEX IF NOT EXISTS ato_result_batch_id_idx ON ato_result (batch_id);

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE ato_batch TO app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE ato_result TO app;
GRANT USAGE, SELECT, UPDATE ON SEQUENCE ato_batch_id_seq TO app;
GRANT USAGE, SELECT, UPDATE ON SEQUENCE ato_result_id_seq TO app;
