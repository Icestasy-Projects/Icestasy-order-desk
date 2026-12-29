-- Who made a database change, when the app made it.
-- The app talks to the database with its service key, so auth.uid() is empty and audit rows had no person.
-- The app now sends the signed-in staff member's login id in an `X-Actor-Auth-Id` header on every request it makes
-- while handling a signed-in user's request; PostgREST exposes request headers to triggers as `request.headers`.
-- The header is trusted only on requests made with the service role, so the public (anon / signed-in) keys cannot forge it.
create or replace function public.audit_actor() returns uuid
language plpgsql stable set search_path = '' as $$
declare v text;
begin
  if auth.uid() is not null then return auth.uid(); end if;
  if current_setting('role', true) = 'service_role' then
    v := nullif(current_setting('request.headers', true)::json ->> 'x-actor-auth-id', '');
    if v is not null then return v::uuid; end if;
  end if;
  return null;
exception when others then
  return null;
end $$;
revoke all on function public.audit_actor() from public, anon, authenticated;

create or replace function public.audit_row() returns trigger
language plpgsql security definer set search_path = '' as $$
declare
  v_old jsonb := case when tg_op in ('UPDATE','DELETE') then to_jsonb(old) end;
  v_new jsonb := case when tg_op in ('INSERT','UPDATE') then to_jsonb(new) end;
  v_cols text[] := case when coalesce(tg_argv[1],'') = '' then null else string_to_array(tg_argv[1], ',') end;
  v_detail jsonb;
  v_id text;
begin
  v_id := coalesce(v_new, v_old) ->> tg_argv[0];
  if tg_op = 'UPDATE' then
    select jsonb_object_agg(k, jsonb_build_object('from', v_old->k, 'to', v_new->k)) into v_detail
    from jsonb_object_keys(v_new) k
    where v_old->k is distinct from v_new->k and ((v_cols is null and k not in ('updated_at')) or k = any(v_cols));
    if v_detail is null then return null; end if;
  else
    select coalesce(jsonb_object_agg(e.key, e.value), '{}'::jsonb) into v_detail
    from jsonb_each(coalesce(v_new, v_old)) e where v_cols is null or e.key = any(v_cols);
  end if;
  insert into public.audit_log (app, action, actor_auth_id, entity, entity_id, detail)
  values ('db', lower(tg_op), public.audit_actor(), tg_table_schema||'.'||tg_table_name, v_id,
          jsonb_build_object('changes', v_detail, 'db_role', coalesce(nullif(current_setting('request.jwt.claim.role', true), ''), current_user)));
  return null;
exception when others then
  return null;
end $$;

create or replace function public.audit_settings() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  insert into public.audit_log (app, action, actor_auth_id, entity, entity_id, detail)
  values ('db', lower(tg_op), public.audit_actor(), 'sales.company_settings', coalesce(new.key, old.key),
          jsonb_build_object('value_changed', tg_op <> 'UPDATE' or new.value is distinct from old.value));
  return null;
exception when others then return null;
end $$;
