-- One grouped count of orders per client, so the Clients page no longer downloads every order.
-- Applied to production on 2026-12-22. Returns a JSON object {"<client_id>": count}.
create or replace function sales.client_order_counts()
returns json
language sql
stable
security invoker
set search_path = sales, pg_temp
as $$
  select coalesce(json_object_agg(client_id::text, n), '{}'::json)
  from (select client_id, count(*) as n from sales.orders where client_id is not null group by client_id) t
$$;

revoke all on function sales.client_order_counts() from public, anon, authenticated;
grant execute on function sales.client_order_counts() to service_role;
