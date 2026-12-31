-- One row per Tally agent: when it last reported and whether it could read each Tally company.
-- Applied to the live project as "add_tally_agent_status". Kept here for the record.
-- No audit trigger on purpose: the agent reports every few minutes and that would flood the Activity log.
create table sales.tally_agent_status (
  agent_id text primary key,
  last_seen_at timestamptz not null default now(),
  last_ok_at timestamptz,
  version text,
  companies jsonb not null default '[]'::jsonb,
  last_error text
);
alter table sales.tally_agent_status enable row level security;
create policy service_role_all on sales.tally_agent_status for all to service_role using (true) with check (true);
revoke all on sales.tally_agent_status from anon, authenticated;
grant all on sales.tally_agent_status to service_role;
