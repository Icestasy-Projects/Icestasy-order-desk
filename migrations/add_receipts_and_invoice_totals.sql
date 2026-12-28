-- Client payments: receipts kept per client, an opening balance, and the GST-inclusive invoice value per order.
-- Already applied to the live project as "receipts_and_invoice_totals". Kept here for the record.
create table sales.receipts (
  id bigint generated always as identity primary key,
  client_id bigint not null references sales.clients(id),
  amount numeric(12,2) not null check (amount > 0),
  mode text not null check (mode in ('upi','neft','rtgs','imps','cheque','cash','other')),
  reference text,
  received_on date not null,
  bank_credit_date date,
  status text not null default 'collected' check (status in ('collected','confirmed','bounced')),
  note text,
  recorded_by bigint references sales.users(id),
  confirmed_by bigint references sales.users(id),
  confirmed_at timestamptz,
  created_at timestamptz not null default now()
);
create index receipts_client_idx on sales.receipts (client_id, received_on);
alter table sales.receipts enable row level security;
create policy service_role_all on sales.receipts for all to service_role using (true) with check (true);
revoke all on sales.receipts from anon, authenticated;
grant all on sales.receipts to service_role;
create trigger trg_audit after insert or update or delete on sales.receipts
  for each row execute function audit_row('id', 'client_id,amount,mode,reference,received_on,bank_credit_date,status');

alter table sales.clients add column if not exists opening_balance numeric(12,2) not null default 0;

create view sales.v_order_invoice_totals with (security_invoker = true) as
with per_rate as (
  select ol.order_id, coalesce(s.gst_rate, 5) as gst_rate, sum(ol.line_total) as taxable
  from sales.order_lines ol left join sales.skus s on s.id = ol.sku_id
  where ol.status in ('active','delivered')
  group by ol.order_id, coalesce(s.gst_rate, 5)
), tax as (
  select order_id, sum(taxable) as taxable, sum(round(taxable * gst_rate / 200, 2)) * 2 as gst
  from per_rate group by order_id
)
select order_id, taxable, gst, round(taxable + gst, 0) as invoice_total from tax;
revoke all on sales.v_order_invoice_totals from anon, authenticated;
grant select on sales.v_order_invoice_totals to service_role;
