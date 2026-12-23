-- Append-only audit log. Written by DB triggers (this file) and by the two apps (service role).
create table public.audit_log (
  id            bigint generated always as identity primary key,
  at            timestamptz not null default now(),
  app           text not null,          -- 'ops' | 'order_desk' | 'db'
  action        text not null,          -- e.g. login, password_changed, insert, update, delete, api_request, access_denied
  actor_auth_id uuid,                   -- auth.users id when known
  actor_role    text,                   -- app role when known
  entity        text,                   -- table name or route
  entity_id     text,
  detail        jsonb not null default '{}'::jsonb,
  ip            text
);
create index audit_log_at_idx     on public.audit_log (at desc);
create index audit_log_actor_idx  on public.audit_log (actor_auth_id, at desc);
create index audit_log_entity_idx on public.audit_log (entity, entity_id);
alter table public.audit_log enable row level security;
revoke all on public.audit_log from anon, authenticated;

-- Nobody edits or deletes history through the app or the API.
create function public.audit_log_guard() returns trigger language plpgsql set search_path = '' as $$
begin raise exception 'audit_log is append-only'; end $$;
create trigger trg_audit_log_guard    before update or delete on public.audit_log for each row       execute function public.audit_log_guard();
create trigger trg_audit_log_truncate before truncate          on public.audit_log for each statement execute function public.audit_log_guard();

-- Row changes on sensitive tables. Args: 0 = id column, 1 = comma list of columns to record
-- (empty = all). An UPDATE that changes none of the listed columns is not logged.
create function public.audit_row() returns trigger language plpgsql security definer set search_path = '' as $$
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
  values ('db', lower(tg_op), auth.uid(), tg_table_schema||'.'||tg_table_name, v_id,
          jsonb_build_object('changes', v_detail, 'db_role', coalesce(nullif(current_setting('request.jwt.claim.role', true), ''), current_user)));
  return null;
exception when others then
  return null;   -- a logging problem must never block the real change
end $$;

-- Company settings hold bank details: record that a setting changed, never its value.
create function public.audit_settings() returns trigger language plpgsql security definer set search_path = '' as $$
begin
  insert into public.audit_log (app, action, actor_auth_id, entity, entity_id, detail)
  values ('db', lower(tg_op), auth.uid(), 'sales.company_settings', coalesce(new.key, old.key),
          jsonb_build_object('value_changed', tg_op <> 'UPDATE' or new.value is distinct from old.value));
  return null;
exception when others then return null;
end $$;

-- Logins, new users, password changes, bans and deletions, for both apps at once.
create function public.audit_auth_user() returns trigger language plpgsql security definer set search_path = '' as $$
declare v_action text; v_detail jsonb := '{}'::jsonb;
begin
  if tg_op = 'INSERT' then v_action := 'user_created'; v_detail := jsonb_build_object('email', new.email);
  elsif tg_op = 'DELETE' then v_action := 'user_deleted'; v_detail := jsonb_build_object('email', old.email);
  else
    if new.encrypted_password is distinct from old.encrypted_password then v_action := 'password_changed';
    elsif new.banned_until is distinct from old.banned_until then v_action := 'ban_changed'; v_detail := jsonb_build_object('banned_until', new.banned_until);
    elsif new.deleted_at is distinct from old.deleted_at then v_action := 'user_soft_deleted';
    elsif new.email is distinct from old.email then v_action := 'email_changed'; v_detail := jsonb_build_object('from', old.email, 'to', new.email);
    else return null; end if;
  end if;
  insert into public.audit_log (app, action, actor_auth_id, entity, entity_id, detail)
  values ('db', v_action, auth.uid(), 'auth.users', coalesce(new.id, old.id)::text, v_detail);
  return null;
exception when others then return null;
end $$;

create function public.audit_auth_session() returns trigger language plpgsql security definer set search_path = '' as $$
begin
  insert into public.audit_log (app, action, actor_auth_id, entity, entity_id, detail, ip)
  values ('db', 'login', new.user_id, 'auth.sessions', new.id::text,
          jsonb_build_object('user_agent', new.user_agent), host(new.ip));
  return null;
exception when others then return null;
end $$;

revoke execute on function public.audit_row(), public.audit_settings(), public.audit_auth_user(), public.audit_auth_session(), public.audit_log_guard() from public, anon, authenticated;

create trigger trg_audit after insert or update or delete on sales.users
  for each row execute function public.audit_row('id', 'full_name,role,is_active,region,must_change_password,auth_user_id');
create trigger trg_audit after insert or update or delete on production.user_profiles
  for each row execute function public.audit_row('user_id', 'role,full_name,must_change_password');
create trigger trg_audit after update or delete on sales.orders
  for each row execute function public.audit_row('id', 'order_no,status,client_id,payment_mode,subtotal_amount,discount_amount,total_amount');
create trigger trg_audit after insert or update or delete on sales.payments
  for each row execute function public.audit_row('id', '');
create trigger trg_audit after insert or update or delete on sales.credit_notes
  for each row execute function public.audit_row('id', 'cn_no,order_id,client_id,amount,status,cn_type,scheme_month,cancel_reason');
create trigger trg_audit after update or delete on sales.clients
  for each row execute function public.audit_row('id', 'business_name,gstin,credit_terms_days,default_payment_mode,status,special_price');
create trigger trg_audit after insert or update or delete on sales.scheme_rules
  for each row execute function public.audit_row('id', '');
create trigger trg_audit after insert or update or delete on sales.sku_prices
  for each row execute function public.audit_row('id', 'sku_id,price,region,effective_from,effective_to');
create trigger trg_audit after insert or update or delete on sales.company_settings
  for each row execute function public.audit_settings();
create trigger trg_audit_user after insert or update of encrypted_password, email, banned_until, deleted_at or delete on auth.users
  for each row execute function public.audit_auth_user();
create trigger trg_audit_login after insert on auth.sessions
  for each row execute function public.audit_auth_session();
