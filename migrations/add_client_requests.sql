-- New-client requests: a salesperson asks for a client to be added, an admin or accountant approves (which creates
-- the client through the normal duplicate checks) or rejects with a reason.
-- Applied to the live project as "add_client_requests". Kept here for the record.
create table sales.client_requests (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  requested_by bigint not null references sales.users(id),
  business_name text not null,
  primary_contact_phone text not null,
  primary_contact_name text,
  client_type text not null default 'horeca',
  city text,
  gstin text,
  fssai_no text,
  email text,
  note text,
  status text not null default 'pending' check (status in ('pending','approved','rejected')),
  reviewed_by bigint references sales.users(id),
  reviewed_at timestamptz,
  reject_reason text,
  client_id bigint references sales.clients(id) on delete set null
);
create index client_requests_status_idx on sales.client_requests (status, created_at desc);
create index client_requests_requester_idx on sales.client_requests (requested_by, created_at desc);
alter table sales.client_requests enable row level security;
create policy service_role_all on sales.client_requests for all to service_role using (true) with check (true);
revoke all on sales.client_requests from anon, authenticated;
grant all on sales.client_requests to service_role;
create trigger trg_audit after insert or update or delete on sales.client_requests
  for each row execute function public.audit_row('id', 'business_name,status,requested_by,reviewed_by,client_id,reject_reason');
