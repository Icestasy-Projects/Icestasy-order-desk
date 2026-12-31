-- Past sales from the old sales workbook (before Order Desk), for the Sales MIS Analysis view.
-- Loaded from the admin import page (sales_history.py). Applied to the live project as "add_sales_history".
-- Not in the backup (the workbook is the source) and not touched by orders, Tally or the audit log.
create table sales.history_invoices (
  id bigint primary key,
  invoice_date date not null,
  business_unit text,
  invoice_no text,
  billing_party text,
  client_name text,
  rep text,
  billed_by text,
  is_credit boolean not null default false,
  qty numeric,
  pre_gst numeric not null,
  post_gst numeric,
  imported_at timestamptz not null default now()
);
create index history_invoices_date_idx on sales.history_invoices (invoice_date);

create table sales.history_lines (
  id bigint generated always as identity primary key,
  invoice_id bigint not null references sales.history_invoices(id) on delete cascade,
  flavour text,
  pack text,
  product text,
  qty numeric,
  amount numeric not null
);
create index history_lines_invoice_idx on sales.history_lines (invoice_id);

alter table sales.history_invoices enable row level security;
alter table sales.history_lines enable row level security;

create view sales.v_history_order_facts as
select i.id as order_id, i.invoice_date as order_date, i.client_name,
       split_part(i.business_unit, ' - ', 1) as client_city,
       i.business_unit, 'sheet'::text as business_unit_source,
       i.rep as salesperson_name, i.pre_gst as total_amount
from sales.history_invoices i
where not i.is_credit;

create view sales.v_history_line_facts as
select l.id as line_id, l.invoice_id as order_id, i.invoice_date as order_date,
       l.flavour, l.pack, l.qty as quantity, l.amount as line_total
from sales.history_lines l
join sales.history_invoices i on i.id = l.invoice_id
where not i.is_credit;

create view sales.v_history_credit_facts as
select i.id, i.invoice_date as order_date, i.client_name, split_part(i.business_unit, ' - ', 1) as client_city,
       i.business_unit, -i.pre_gst as amount
from sales.history_invoices i
where i.is_credit;

revoke all on sales.history_invoices, sales.history_lines,
  sales.v_history_order_facts, sales.v_history_line_facts, sales.v_history_credit_facts from anon, authenticated, public;
grant select, insert, update, delete on sales.history_invoices, sales.history_lines to service_role;
grant usage, select on all sequences in schema sales to service_role;
grant select on sales.v_history_order_facts, sales.v_history_line_facts, sales.v_history_credit_facts to service_role;
