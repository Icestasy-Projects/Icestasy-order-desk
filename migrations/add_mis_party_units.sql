-- Which business unit a Tally ledger counts under in the MIS report, for parties that are not Order Desk clients
-- (walk-in and generic B2C ledgers, the company's own branch companies, clients whose Tally name differs).
-- Applied to the live project as "add_mis_party_units". Reports only; read through the service role.
create table sales.mis_party_units (
  party_key text primary key,          -- the Tally name, lower case, spaces collapsed
  party text not null,
  business_unit text not null,         -- "<city> - <B2B|B2C|Agent|Key Agent>" or "Inter-company"
  updated_at timestamptz not null default now()
);
alter table sales.mis_party_units enable row level security;
revoke all on sales.mis_party_units from anon, authenticated, public;
grant select, insert, update, delete on sales.mis_party_units to service_role;
