-- Tally vouchers read back from Tally and matched to Order Desk orders (by the order number in the voucher narration).
-- Applied to the live project as "add_tally_vouchers". Kept here for the record.
create table sales.tally_vouchers (
  id bigint generated always as identity primary key,
  company text not null,
  voucher_type text not null default '',
  voucher_no text not null,
  voucher_date date not null,
  party text,
  amount numeric(12,2),
  narration text,
  guid text,
  cancelled boolean not null default false,
  order_ref text,
  order_id bigint references sales.orders(id) on delete set null,
  status text not null default 'unmatched' check (status in ('matched','amount_mismatch','duplicate','unmatched','cancelled')),
  expected_amount numeric(12,2),
  first_seen_at timestamptz not null default now(),
  last_seen_at timestamptz not null default now(),
  unique (company, voucher_type, voucher_no, voucher_date)
);
create index tally_vouchers_order_idx on sales.tally_vouchers (order_id);
alter table sales.tally_vouchers enable row level security;
create policy service_role_all on sales.tally_vouchers for all to service_role using (true) with check (true);
revoke all on sales.tally_vouchers from anon, authenticated;
grant all on sales.tally_vouchers to service_role;
create trigger trg_audit after insert or update or delete on sales.tally_vouchers
  for each row execute function public.audit_row('id', 'company,voucher_type,voucher_no,voucher_date,order_id,status,amount');
