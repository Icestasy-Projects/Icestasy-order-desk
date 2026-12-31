-- Data behind the downloadable MIS report (mis_data.py, mis_report.py). Loaded from the admin "MIS data" card and
-- the Tally reports card; read only through the service role. Applied to the live project as "add_mis_report_data".

-- One row per day: total outstanding (primary = what clients owe us, secondary = also what the old distributors'
-- clients owe them) and days outstanding by city. History comes from the old outstandings workbook; the Pending
-- Bills upload adds today.
create table sales.mis_outstanding_daily (
  day date primary key,
  primary_os numeric,
  secondary_os numeric,
  days jsonb,
  source text not null default 'sheet',
  updated_at timestamptz not null default now()
);

-- Packaging and miscellaneous charges by month (typed in the old workbook).
create table sales.mis_pkg_misc (
  month date primary key,
  pkg numeric not null default 0,
  misc numeric not null default 0
);

-- Single typed figures: the old distributors' outstandings that only change when someone asks for it.
create table sales.mis_inputs (
  key text primary key,
  amount numeric not null,
  updated_at timestamptz not null default now()
);

-- Client lists shown in the report (Freezer Scheme, Cloud Kitchen), in the order they are typed.
create table sales.mis_client_lists (
  id bigint generated always as identity primary key,
  list_name text not null,
  position int not null,
  client_name text not null
);
create index mis_client_lists_idx on sales.mis_client_lists (list_name, position);

-- Latest Tally "Pending Bills" per company: what each party still owes, bill by bill. A new upload for the same
-- company replaces the old rows. Reports only: nothing here reaches orders, payments or Tally.
create table sales.pending_bills (
  id bigint generated always as identity primary key,
  company text not null,
  party text not null,
  ref_no text,
  bill_date date,
  pending numeric not null,   -- positive = the party owes us, negative = on account / advance
  as_on date not null,
  loaded_at timestamptz not null default now()
);
create index pending_bills_company_idx on sales.pending_bills (company);

alter table sales.mis_outstanding_daily enable row level security;
alter table sales.mis_pkg_misc enable row level security;
alter table sales.mis_inputs enable row level security;
alter table sales.mis_client_lists enable row level security;
alter table sales.pending_bills enable row level security;

revoke all on sales.mis_outstanding_daily, sales.mis_pkg_misc, sales.mis_inputs, sales.mis_client_lists, sales.pending_bills
  from anon, authenticated, public;
grant select, insert, update, delete on sales.mis_outstanding_daily, sales.mis_pkg_misc, sales.mis_inputs,
  sales.mis_client_lists, sales.pending_bills to service_role;
grant usage, select on all sequences in schema sales to service_role;
