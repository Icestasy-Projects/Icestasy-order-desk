-- Monthly and daily totals of past sales for the downloadable MIS report (mis_report.py). Read-only views over
-- sales.history_invoices; service role only. Applied to the live project as "add_mis_report_views".
-- Net of credit notes (credit invoices are stored negative). The old distributors' own billing (other billing
-- names in the old workbook) is left out, as the old MIS did: only "Icestasy..." invoices and credit notes count.

create view sales.v_history_net_monthly as
select date_trunc('month', invoice_date)::date as month, business_unit, sum(pre_gst) as net
from sales.history_invoices
where billed_by ilike 'icestasy%' or billed_by ilike 'credit note%'
group by 1, 2;

create view sales.v_history_net_daily as
select invoice_date as day, business_unit, sum(pre_gst) as net
from sales.history_invoices
where billed_by ilike 'icestasy%' or billed_by ilike 'credit note%'
group by 1, 2;

-- Item lines by month, business unit and the three product groups of the old report. A line can sit in
-- more than one group (a Signature 12 Cups line is both), exactly as in the old sheet.
create view sales.v_history_product_monthly as
select date_trunc('month', i.invoice_date)::date as month, i.business_unit, g.grp, sum(l.amount) as amount
from sales.history_lines l
join sales.history_invoices i on i.id = l.invoice_id
cross join lateral (values
  ('happy_cloud', coalesce(l.flavour, '') like '%FD%'),
  ('signature',   coalesce(l.flavour, '') ilike 'signature%'),
  ('twelve',      coalesce(l.pack, '') ilike '12 cups')
) as g(grp, hit)
where g.hit and (i.billed_by ilike 'icestasy%' or i.billed_by ilike 'credit note%')
group by 1, 2, 3;

revoke all on sales.v_history_net_monthly, sales.v_history_net_daily, sales.v_history_product_monthly from anon, authenticated, public;
grant select on sales.v_history_net_monthly, sales.v_history_net_daily, sales.v_history_product_monthly to service_role;
