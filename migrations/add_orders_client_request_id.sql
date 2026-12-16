-- Idempotent order placement: the browser sends one UUID per order attempt; a retry with the
-- same UUID returns the original order. Nullable so imports and older clients are unaffected.
ALTER TABLE sales.orders ADD COLUMN IF NOT EXISTS client_request_id uuid;
CREATE UNIQUE INDEX IF NOT EXISTS orders_client_request_id_key
  ON sales.orders (client_request_id) WHERE client_request_id IS NOT NULL;
