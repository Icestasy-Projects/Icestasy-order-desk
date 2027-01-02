-- One saved Pending Bills snapshot per Tally company per calendar month (the last upload of the month), so a past
-- month's MIS report can show that month's outstandings. This view lists them. Read only; service role only.
-- Applied to the live project as "add_pending_snapshots".
create index if not exists pending_bills_company_as_on_idx on sales.pending_bills (company, as_on);

create view sales.v_pending_snapshots as
select company, as_on, count(*) as bills, sum(pending) as total
from sales.pending_bills
group by company, as_on;

revoke all on sales.v_pending_snapshots from anon, authenticated, public;
grant select on sales.v_pending_snapshots to service_role;
