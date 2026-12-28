# Icestasy Order Desk: working notes for Claude

Flask app on Vercel (deploys from `main`), Jinja templates, Supabase Postgres (schema `sales`). Shares one Supabase project with the Ops app (schema `production`). This repo is public: never commit keys, bank details, personal data or business figures.

## Working rules
- Tell the owner before changing production data or this repo's behaviour.
- Merge a pull request only when told to.
- GST statements need CA confirmation.
- UI work: change look and function only, never business logic.
- The link between Order Desk and Ops is on hold by decision. The one database-level exception: `production.fg_dispatches.order_id` has a foreign key to `sales.orders(id)`, so a dispatch cannot point at an order that does not exist (and an order with dispatches cannot be deleted).
- Old order data is test data.
- Audit trail: `public.audit_log` is append-only (no update, delete or truncate; no access for anon or logged-in users, only the service key). Database triggers record changes to staff, roles, orders, payments, credit notes, clients, prices, scheme rates, company settings (key only, never the value), new users, password changes and logins. `audit.py` records every state-changing API call and failed logins from this app. Never log passwords, tokens, request bodies or setting values.
- Never put personal or project details into requests to external services.
- Commit messages and PR bodies carry no model identifiers.

## Domain rules
- `orders.total_amount` is the pre-GST taxable value. GST is computed in `invoicing.py`. CGST+SGST only (`IGST_ENABLED=False`); there is a ledger per state.
- Tally is the authority for invoices, ledgers and GST. Never generate invoice numbers that claim to be Tally's.
- Customer invoices are printed from Tally, not from this app (the Order Desk invoice PDF is switched off on purpose). Tally's voucher number is the invoice number. The Tally import sheet carries only the internal Order ID; reading Tally's voucher number back into Order Desk comes later with the Tally agent.
- Status model lives in `order_status.py` (draft, hold, approved, dispatched, delivered, cancelled). Completed orders are locked from editing. The database enforces the same six values with a check constraint on `sales.orders.status` and `sales.sample_orders.status`; the `normalize_order_status` trigger still maps old importer values (confirmed, paid, ...) to a canonical one before the check runs.
- Prices: `sales.sku_prices`, region-priced and effective-dated. Fallback is region, then default, then `roi`. All non-Mumbai regions currently use the `roi` list. The B2C 150ml and 500ml SKUs have one list for every city, stored under region `default`.
- Credit notes: commercial, no GST reversal, number format `CN/<FY>/<n>`. Scheme credit notes (early payment) must stay a separate type from correction credit notes.
- Discounts are settled only by credit note, never on an order or invoice. The prompt-payment scheme (`scheme.py`) issues one scheme credit note per outlet per month. One client record is one outlet. Rates, slabs and deadlines live in `sales.scheme_rules` (data, loaded straight into the database; never commit them here, the repo is public, and tests use invented rates). Deadlines run on `payments.bank_credit_date`. Clients with `special_price` and orders with a manual discount are left out. Billing date is the order's creation date until Tally's invoice date is read back. GST treatment of scheme credit notes needs CA confirmation.
- Client payments (`payments_ledger.py`, "Payments" tab): money received is a receipt per client (`sales.receipts`: amount, mode, UTR or cheque no., received date, bank date, status collected/confirmed/bounced), not tied to one invoice, matching Tally's running client ledger. What each invoice still owes is worked out oldest first: opening balance (`clients.opening_balance`, the Tally balance on go-live day) then invoices GST-inclusive (`sales.v_order_invoice_totals`, same rounding as `gst_calc.py`), less receipts, scheme credit notes, order credit notes and old per-order payments. Region heads may record a receipt for their region; only an admin confirms or bounces one. Bounced receipts stop counting. The old per-order `mark_payment_received` still works and still feeds the scheme; the scheme has not yet been moved onto receipts.
- Clients: a billing party can have several ship-to sites in `sales.addresses`; consignee is blank when same as billing.
- Same restaurant, same day: when a client already has an order placed today (Indian day) that is not yet dispatched, completed or paid, the order form offers to edit it instead of creating a second one (`todays_orders_for_client`, `edit_todays_order`). Any user who can order for the client may edit it; region heads only within their region. Prices come from the price list and discounts are never accepted on this route. A save is refused if someone else saved first. The order form checks again just before placing, so two people ordering for the same restaurant at once are warned. "Place a separate order" is always available.
- Business unit: `sales.clients.business_unit` is "<city> - <B2B|B2C|Agent|Key Agent>" (same rule in a database check constraint and `BUSINESS_UNIT_PATTERN`). `business_unit_source` says where it came from: sheet (exact name match in the old sales workbook), city_default (guessed from the city as B2B, needs a person to confirm), manual. The Sales MIS (`mis_sales.py`, `/api/dashboard/mis-sales`) groups by it; clients with none show as "Not assigned". Sales there are pre-GST on approved/dispatched/delivered orders by Indian day; projection is month-to-date per working day (Sundays excluded) times the month's working days. Region heads see only their own city.
- Orders Excel report: Tally keeps one company per state, so with "All Cities" the "All Orders" report has one sheet per company and month (Maharashtra = Mumbai + Pune, Bengaluru, Delhi, Hyderabad, Rest of India). Picking one city, or "Maharashtra", gives that company's sheets only. Same rule for the sample-orders report (`reports.filter_orders_by_city`).
- GST rounding (`gst_calc.py`, and the database view `sales.v_order_invoice_totals` that the Payments tab uses): tax is rounded per line (half-up, per head) and added up, because that is how Tally recalculates it; only the final total is rounded to the rupee, and the round-off is negative when rounded down. Rounding once per rate made Tally warn "Tax amount does not match" on most multi-line vouchers. The order form already rounds per line. The switched-off invoice PDF (`invoicing.py`) still uses a per-rate calculation; align it before ever switching it back on. The rounding method needs CA confirmation.
- Static assets are cache-busted with `?v={{ asset_v }}`.

## Tests
`python -m pytest tests -q` (all should pass before opening a PR).

## Roadmap and open items
Kept in the shared roadmap doc ("Icestasy operations roadmap"). Update this file as decisions change.
