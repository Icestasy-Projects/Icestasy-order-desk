-- Daily Tally export batches: each billable order goes into exactly one batch (so a daily file never repeats an order),
-- and the generated files are kept so a download is always the file that was made.
-- Applied to the live project as "add_tally_export_batches". Kept here for the record.
create table sales.tally_export_batches (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  created_by bigint references sales.users(id),
  trigger text not null check (trigger in ('auto','manual')),
  since date,
  order_count int not null default 0,
  voucher_count int not null default 0,
  mail_status text
);
create table sales.tally_export_files (
  id bigint generated always as identity primary key,
  batch_id bigint not null references sales.tally_export_batches(id) on delete cascade,
  filename text not null,
  voucher_count int not null,
  content text not null
);
create table sales.tally_export_orders (
  order_id bigint primary key references sales.orders(id) on delete cascade,
  batch_id bigint not null references sales.tally_export_batches(id) on delete cascade,
  order_updated_at timestamptz
);
create index tally_export_files_batch_idx on sales.tally_export_files (batch_id);
create index tally_export_orders_batch_idx on sales.tally_export_orders (batch_id);
alter table sales.tally_export_batches enable row level security;
alter table sales.tally_export_files enable row level security;
alter table sales.tally_export_orders enable row level security;
create policy service_role_all on sales.tally_export_batches for all to service_role using (true) with check (true);
create policy service_role_all on sales.tally_export_files for all to service_role using (true) with check (true);
create policy service_role_all on sales.tally_export_orders for all to service_role using (true) with check (true);
revoke all on sales.tally_export_batches, sales.tally_export_files, sales.tally_export_orders from anon, authenticated;
grant all on sales.tally_export_batches, sales.tally_export_files, sales.tally_export_orders to service_role;
create trigger trg_audit after insert or update or delete on sales.tally_export_batches
  for each row execute function public.audit_row('id', 'trigger,since,order_count,voucher_count,created_by');
