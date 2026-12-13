create unique index if not exists audit_success_once
    on audit_log(who, what, outcome, idempotency_key)
    where idempotency_key is not null and outcome in ('executed', 'escalated');
