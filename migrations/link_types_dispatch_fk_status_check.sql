-- Applied to the live database on 2026-12-23 as migration link_column_types_dispatch_fk_status_check.
-- Kept here as a record. Safe to read: no keys, figures or personal data.

-- 1. Link columns: integer -> bigint, so each matches the id column it points to.
alter table production.rm_purchase_order_lines alter column rm_item_id type bigint;
alter table production.rm_purchase_orders      alter column vendor_id type bigint;
alter table sales.order_collateral             alter column order_id type bigint;
alter table sales.order_lines                  alter column order_id type bigint, alter column sku_id type bigint;
alter table sales.order_links                  alter column order_id type bigint;
alter table sales.order_status_history         alter column order_id type bigint, alter column changed_by type bigint;
alter table sales.orders                       alter column client_id type bigint,
                                               alter column billing_address_id type bigint,
                                               alter column shipping_address_id type bigint,
                                               alter column salesperson_id type bigint,
                                               alter column created_by_user_id type bigint;
alter table sales.payments                     alter column order_id type bigint, alter column received_by type bigint;
alter table sales.sample_order_lines           alter column order_id type bigint;
alter table sales.sample_orders                alter column client_id type bigint;

-- 2. Dispatches point at real orders.
alter table production.fg_dispatches
  add constraint fg_dispatches_order_id_fkey foreign key (order_id) references sales.orders (id);

-- 3. Order status is a closed list in the table itself. Old importer values are mapped to the
--    same canonical status the sales.normalize_order_status() trigger already uses.
create table sales.order_status_backup_20261223 as
  select id, status as old_status from sales.orders
  where status not in ('draft','hold','approved','dispatched','delivered','cancelled');
alter table sales.order_status_backup_20261223 enable row level security;

update sales.orders set status = case status
    when 'pending_approval' then 'draft'
    when 'confirmed'        then 'approved'
    when 'in_production'    then 'approved'
    when 'invoiced'         then 'approved'
    when 'rejected'         then 'cancelled'
    when 'unpaid'           then 'delivered'
    when 'partially_paid'   then 'delivered'
    when 'paid'             then 'delivered'
  end
where status in ('pending_approval','confirmed','in_production','invoiced','rejected','unpaid','partially_paid','paid');

alter table sales.orders
  add constraint orders_status_check
  check (status in ('draft','hold','approved','dispatched','delivered','cancelled'));
alter table sales.sample_orders
  add constraint sample_orders_status_check
  check (status in ('draft','hold','approved','dispatched','delivered','cancelled'));
