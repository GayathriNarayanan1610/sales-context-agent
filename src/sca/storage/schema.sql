-- Application tables. LangGraph's checkpoint tables are created separately by its saver.
-- Idempotent: safe to run on every start.

CREATE TABLE IF NOT EXISTS runs (
    run_id       TEXT PRIMARY KEY,
    account_key  TEXT NOT NULL,
    status       TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    profile      JSONB,
    health       JSONB,
    next_action  JSONB,
    trace_id     TEXT,
    trace_url    TEXT,
    error        TEXT
);
ALTER TABLE runs ADD COLUMN IF NOT EXISTS trace_id TEXT;
CREATE INDEX IF NOT EXISTS runs_account_idx ON runs (account_key, created_at DESC);
CREATE INDEX IF NOT EXISTS runs_status_idx ON runs (status);

CREATE TABLE IF NOT EXISTS proposals (
    id               TEXT PRIMARY KEY,
    run_id           TEXT NOT NULL REFERENCES runs (run_id),
    account_key      TEXT NOT NULL,
    payload          JSONB NOT NULL,
    idempotency_key  TEXT NOT NULL,
    status           TEXT NOT NULL,
    reviewer         TEXT,
    decided_at       TIMESTAMPTZ,
    applied_value    JSONB,
    result_note      TEXT
);
CREATE INDEX IF NOT EXISTS proposals_run_idx ON proposals (run_id);

-- One row per CRM change ever applied. The primary key is the idempotency guarantee:
-- a second writer for the same (record, field, old -> new) transition cannot claim it.
CREATE TABLE IF NOT EXISTS applied_changes (
    idempotency_key  TEXT PRIMARY KEY,
    proposal_id      TEXT NOT NULL,
    claimed_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS audit_log (
    id       BIGSERIAL PRIMARY KEY,
    at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    run_id   TEXT NOT NULL,
    actor    TEXT NOT NULL,
    action   TEXT NOT NULL,
    detail   JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS audit_run_idx ON audit_log (run_id, id);

-- The audit log is append-only: the database itself refuses updates and deletes.
CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_log_no_change ON audit_log;
CREATE TRIGGER audit_log_no_change BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();

-- Where each watcher got to (Gmail historyId, Salesforce LastModifiedDate)
CREATE TABLE IF NOT EXISTS event_cursors (
    name        TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
