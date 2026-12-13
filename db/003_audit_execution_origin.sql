alter table idempotency
    add column if not exists executed_at timestamptz,
    add column if not exists execution_trace_id text;

alter table audit_log add column if not exists executed_at timestamptz;
