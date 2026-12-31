-- Read-only views that the Sales MIS analysis reads (and that a BI tool can read later).
-- Applied to the live project as "add_sales_fact_views". Kept here for the record.
-- Billable orders only (approved, dispatched, delivered), dated by the Indian day the order was created.
create view sales.v_order_facts as
select o.id as order_id, o.order_no, o.created_at,
       (o.created_at at time zone 'Asia/Kolkata')::date as order_date,
       o.status, o.source, o.client_id,
       c.business_name as client_name, c.city as client_city,
       c.business_unit, c.business_unit_source,
       o.salesperson_id, u.full_name as salesperson_name,
       o.total_amount, o.discount_amount, o.payment_mode
from sales.orders o
left join sales.clients c on c.id = o.client_id
left join sales.users u on u.id = o.salesperson_id
where o.status in ('approved', 'dispatched', 'delivered');

create view sales.v_line_facts as
select l.id as line_id, l.order_id, f.order_date,
       fl.name as flavour, pf.name as pack,
       pf.units_per_pack, pf.unit_volume_ml, pf.is_sample,
       l.quantity, l.line_total
from sales.order_lines l
join sales.v_order_facts f on f.order_id = l.order_id
left join sales.skus s on s.id = l.sku_id
left join sales.flavours fl on fl.id = s.flavour_id
left join sales.pack_formats pf on pf.id = s.pack_format_id
where l.status in ('active', 'delivered');

revoke all on sales.v_order_facts, sales.v_line_facts from anon, authenticated;
grant select on sales.v_order_facts, sales.v_line_facts to service_role;
