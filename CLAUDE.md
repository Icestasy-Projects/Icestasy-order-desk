# Icestasy Order Desk: working notes for Claude

Flask app on Vercel (deploys from `main`), Jinja templates, Supabase Postgres (schema `sales`). Shares one Supabase project with the Ops app (schema `production`). This repo is public: never commit keys, bank details, personal data or business figures.

## Working rules
- Tell the owner before changing production data or this repo's behaviour.
- Merge a pull request only when told to.
- GST statements need CA confirmation.
- UI work: change look and function only, never business logic.
- The link between Order Desk and Ops is on hold by decision.
- Old order data is test data.
- Never put personal or project details into requests to external services.
- Commit messages and PR bodies carry no model identifiers.

## Domain rules
- `orders.total_amount` is the pre-GST taxable value. GST is computed in `invoicing.py`. CGST+SGST only (`IGST_ENABLED=False`); there is a ledger per state.
- Tally is the authority for invoices, ledgers and GST. Never generate invoice numbers that claim to be Tally's.
- Customer invoices are printed from Tally, not from this app (the Order Desk invoice PDF is switched off on purpose). Tally's voucher number is the invoice number. The Tally import sheet carries only the internal Order ID; reading Tally's voucher number back into Order Desk comes later with the Tally agent.
- Status model lives in `order_status.py` (draft, hold, approved, dispatched, delivered, cancelled). Completed orders are locked from editing.
- Prices: `sales.sku_prices`, region-priced and effective-dated. Fallback is region, then default, then `roi`. All non-Mumbai regions currently use the `roi` list. The B2C 150ml and 500ml SKUs have one list for every city, stored under region `default`.
- Credit notes: commercial, no GST reversal, number format `CN/<FY>/<n>`. Scheme credit notes (early payment) must stay a separate type from correction credit notes.
- Clients: a billing party can have several ship-to sites in `sales.addresses`; consignee is blank when same as billing.
- Static assets are cache-busted with `?v={{ asset_v }}`.

## Tests
`python -m pytest tests -q` (all should pass before opening a PR).

## Roadmap and open items
Kept in the shared roadmap doc ("Icestasy operations roadmap"). Update this file as decisions change.
