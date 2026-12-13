-- План и подтверждение проходят в разных HTTP-запросах.
create table if not exists chat_plans(
    trace_id text primary key,
    session_id text not null,
    agents text[] not null,
    ts timestamptz not null default now()
);
alter table policy_events add column if not exists pending_id text;
create index if not exists policy_events_card on policy_events(session_id, pending_id);
