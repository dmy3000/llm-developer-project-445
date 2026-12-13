-- Исторические строки без сведений о провайдере сохраняют NULL.
alter table llm_calls add column if not exists provider text;
alter table llm_calls add column if not exists cost_rub numeric;
alter table llm_calls add column if not exists outcome text;
