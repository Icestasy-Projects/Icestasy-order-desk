-- Receipts read back from Tally (Receipt vouchers), and the ones that need a person to look.
-- Applied to the live project as "add_tally_receipts". Kept here for the record.
alter table sales.receipts
  add column source text not null default 'manual' check (source in ('manual','tally')),
  add column tally_company text,
  add column tally_voucher_no text,
  add column tally_voucher_date date,
  add column tally_guid text,
  add column deposit_ledger text;
-- one stored receipt per Tally voucher, so reading the same voucher twice never adds it twice
create unique index receipts_tally_voucher_uidx on sales.receipts (tally_company, tally_voucher_no, tally_voucher_date)
  where tally_voucher_no is not null;

create table sales.tally_receipt_review (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  company text not null,
  voucher_no text not null,
  voucher_date date not null,
  party text,
  amount numeric(12,2),
  narration text,
  mode text,
  reference text,
  bank_date date,
  deposit_ledger text,
  guid text,
  reason text not null check (reason in ('party_not_found','party_ambiguous','possible_duplicate')),
  candidate_receipt_ids bigint[],
  status text not null default 'open' check (status in ('open','resolved','dismissed')),
  resolved_by bigint references sales.users(id),
  resolved_at timestamptz,
  unique (company, voucher_no, voucher_date)
);
alter table sales.tally_receipt_review enable row level security;
create policy service_role_all on sales.tally_receipt_review for all to service_role using (true) with check (true);
revoke all on sales.tally_receipt_review from anon, authenticated;
grant all on sales.tally_receipt_review to service_role;
create trigger trg_audit after insert or update or delete on sales.tally_receipt_review
  for each row execute function public.audit_row('id', 'company,voucher_no,voucher_date,amount,reason,status,resolved_by');
