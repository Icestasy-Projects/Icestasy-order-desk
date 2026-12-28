-- Invoice value per order, GST included. Tax is rounded on each line (half up, per head) and added up, the way Tally
-- does it; only the final total is rounded to the rupee. Same rule as gst_calc.py.
-- Already applied to the live project as "invoice_totals_per_line_tax". Replaces the per-rate version in
-- add_receipts_and_invoice_totals.sql.
create or replace view sales.v_order_invoice_totals with (security_invoker = true) as
with lines as (
  select ol.order_id, ol.line_total, coalesce(s.gst_rate, 5) as gst_rate
  from sales.order_lines ol left join sales.skus s on s.id = ol.sku_id
  where ol.status in ('active','delivered')
), tax as (
  select order_id, sum(line_total) as taxable,
         sum(round(line_total * gst_rate / 200, 2)) * 2 as gst
  from lines group by order_id
)
select order_id, taxable, gst, round(taxable + gst, 0) as invoice_total
from tax;
