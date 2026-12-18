-- Связь между подтверждённым исполнением и квитанцией, без JWT, grant и персональных данных карточки.
create table if not exists action_attempts (
    attempt_id text primary key,
    generation bigint not null,
    session_id text not null,
    sub text not null,
    pending_id text not null,
    action text not null,
    request_hash text not null,
    idempotency_key text not null,
    trace_id text not null,
    expires_at timestamptz not null
);
