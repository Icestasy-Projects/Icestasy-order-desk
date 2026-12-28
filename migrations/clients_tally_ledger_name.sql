-- Exact name of a client's ledger in Tally, when it differs from business_name. Blank means business_name is used.
-- Already applied to the live project as "clients_tally_ledger_name".
alter table sales.clients add column if not exists tally_ledger_name text;
comment on column sales.clients.tally_ledger_name is 'Exact name of this client''s ledger in Tally, when it differs from business_name. Blank means the business name is used.';
