-- Prompt-payment scheme. Discounts are settled only by credit note, never on the order or invoice.
-- Once a month, each outlet (one client record = one outlet) can earn one scheme credit note for
-- the previous month's billing. The rates and slabs live in sales.scheme_rules as DATA, not in code
-- (this repo is public); they are loaded straight into the database, not through this file.

-- A client on a special price cannot also earn scheme discounts.
alter table sales.clients add column if not exists special_price boolean not null default false;

-- The date the money reached the bank. The 10th / 15th deadlines run on this date. When it is
-- empty the date the payment was recorded is used.
alter table sales.payments add column if not exists bank_credit_date date;

-- Scheme credit notes cover a whole month of invoices, so they are not tied to one order.
alter table sales.credit_notes alter column order_id drop not null;
alter table sales.credit_notes add column if not exists cn_type text not null default 'correction';
alter table sales.credit_notes add column if not exists scheme_month date;      -- first day of the billing month
alter table sales.credit_notes add column if not exists scheme_basis text;      -- what earned it, for the document
alter table sales.credit_notes drop constraint if exists credit_notes_type_check;
alter table sales.credit_notes add constraint credit_notes_type_check check (
    (cn_type = 'correction' and order_id is not null and scheme_month is null)
 or (cn_type = 'scheme' and order_id is null and scheme_month is not null));
-- One scheme credit note per outlet per month (a cancelled one frees the slot).
create unique index if not exists credit_notes_one_scheme_per_outlet_month
    on sales.credit_notes (client_id, scheme_month) where cn_type = 'scheme' and status = 'issued';

-- The invoices a scheme credit note was calculated on.
create table if not exists sales.credit_note_orders (
    cn_id bigint not null references sales.credit_notes(id),
    order_id bigint not null references sales.orders(id),
    billing_amount numeric not null,
    primary key (cn_id, order_id)
);
create index if not exists idx_credit_note_orders_order on sales.credit_note_orders (order_id);

-- Scheme rates and slabs. kind: early_payment (flat % if paid by pay_by_day of next month),
-- volume (slab on the month's billing, min_billing = slab floor), advance (% on advance-paid orders).
create table if not exists sales.scheme_rules (
    id bigint generated always as identity primary key,
    kind text not null check (kind in ('early_payment', 'volume', 'advance')),
    min_billing numeric not null default 0 check (min_billing >= 0),
    pct numeric not null check (pct > 0 and pct <= 100),
    pay_by_day int check (pay_by_day between 1 and 28),
    effective_from date not null,
    effective_to date,
    active boolean not null default true,
    created_at timestamptz not null default now()
);
alter table sales.scheme_rules enable row level security;
alter table sales.credit_note_orders enable row level security;
revoke all on sales.scheme_rules, sales.credit_note_orders from anon, authenticated;

-- Issues the month's scheme credit note for one outlet. Numbered from the same series as the
-- correction credit notes, under a row lock on the counter. The unique index stops a second one.
create or replace function sales.issue_scheme_credit_note(
    p_client_id bigint, p_month date, p_basis text, p_base numeric, p_pct numeric,
    p_amount numeric, p_reason text, p_user bigint, p_fy text,
    p_order_ids bigint[], p_order_bases numeric[]
) returns sales.credit_notes
language plpgsql security definer set search_path = ''
as $$
declare n int; row sales.credit_notes; i int;
begin
  if p_amount is null or p_amount <= 0 then raise exception 'Credit note amount must be positive'; end if;
  if p_order_ids is null or coalesce(array_length(p_order_ids, 1), 0) = 0
     or array_length(p_order_ids, 1) <> coalesce(array_length(p_order_bases, 1), 0) then
    raise exception 'Scheme credit note needs the invoices it was calculated on';
  end if;
  if exists (select 1 from sales.credit_notes where client_id = p_client_id and scheme_month = p_month
             and cn_type = 'scheme' and status = 'issued') then
    raise exception 'A scheme credit note for this outlet and month already exists';
  end if;
  insert into sales.credit_note_counters(fy, last_no) values (p_fy, 1)
    on conflict (fy) do update set last_no = sales.credit_note_counters.last_no + 1
    returning last_no into n;
  insert into sales.credit_notes(cn_no, order_id, client_id, base_amount, discount_pct, amount, reason,
                                 created_by, cn_type, scheme_month, scheme_basis)
    values ('CN/' || p_fy || '/' || lpad(n::text, 4, '0'), null, p_client_id, p_base, p_pct, p_amount,
            btrim(p_reason), p_user, 'scheme', p_month, p_basis)
    returning * into row;
  for i in 1 .. array_length(p_order_ids, 1) loop
    insert into sales.credit_note_orders(cn_id, order_id, billing_amount) values (row.id, p_order_ids[i], p_order_bases[i]);
  end loop;
  return row;
end $$;
revoke all on function sales.issue_scheme_credit_note(bigint, date, text, numeric, numeric, numeric, text, bigint, text, bigint[], numeric[]) from public, anon, authenticated;
grant execute on function sales.issue_scheme_credit_note(bigint, date, text, numeric, numeric, numeric, text, bigint, text, bigint[], numeric[]) to service_role;
