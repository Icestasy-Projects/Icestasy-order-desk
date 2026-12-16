-- Simplified order status model: draft, hold, approved, dispatched, delivered, cancelled.
-- Legacy values written by old code and external importers are mapped on write, unknown values
-- are rejected. Existing rows are NOT rewritten (the app treats legacy values as their
-- canonical equivalent when reading; see order_status.py). Keep the mapping in sync with it.
CREATE OR REPLACE FUNCTION sales.normalize_order_status() RETURNS trigger
LANGUAGE plpgsql
SET search_path = sales, pg_temp
AS $$
BEGIN
  NEW.status := CASE NEW.status
    WHEN 'pending_approval' THEN 'draft'
    WHEN 'confirmed'        THEN 'approved'
    WHEN 'in_production'    THEN 'approved'
    WHEN 'invoiced'         THEN 'approved'
    WHEN 'rejected'         THEN 'cancelled'
    WHEN 'unpaid'           THEN 'delivered'
    WHEN 'partially_paid'   THEN 'delivered'
    WHEN 'paid'             THEN 'delivered'
    ELSE NEW.status
  END;
  IF NEW.status IS NULL
     OR NEW.status NOT IN ('draft','hold','approved','dispatched','delivered','cancelled') THEN
    RAISE EXCEPTION 'Invalid order status: %', NEW.status USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_normalize_order_status ON sales.orders;
CREATE TRIGGER trg_normalize_order_status
  BEFORE INSERT OR UPDATE OF status ON sales.orders
  FOR EACH ROW EXECUTE FUNCTION sales.normalize_order_status();
