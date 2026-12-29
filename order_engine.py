import os
import re
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache, wraps
import threading
import time
from postgrest.exceptions import APIError
from order_status import (APPROVED, BILLABLE, CANCELLED, CANCELLED_LIKE, COMPLETION_BLOCKED,
                          DELIVERED, DISPATCHED, DRAFT, FINAL_FOR_APPROVAL, HOLD, PENDING, statuses_for)
from sku_data import MOCK_PRICES, ACTIVE_SKUS

SUPABASE_URL = os.environ.get("SUPABASE_URL")


_TEMP_PW_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"  # no 0/O/1/l/I


# ── Approval workflow paused ────────────────────────────────────────────────
# Every new order is created already approved, so nothing waits in a queue.
# The approve / reject code below is untouched. To bring approvals back, set
# this to "draft" (and un-hide the status badge and "Waiting for approval"
# card, marked APPROVAL PAUSED in templates/dashboard.html).
NEW_ORDER_STATUS = "approved"

def _generate_temp_password(length: int = 12) -> str:
    """Random one-time password for new or reset accounts. Shown once to the admin; the
    account must change it on first login (must_change_password)."""
    return "".join(secrets.choice(_TEMP_PW_ALPHABET) for _ in range(length))

_PAGE_SIZE = 1000  # PostgREST's default max rows per request — must page past it explicitly.


_PAGE_PARALLEL = 4  # pages fetched at once once the first page comes back full


def _fetch_all_pages(build_query) -> list:
    """build_query(start, end) must return a fresh, unexecuted query with .range(start, end)
    applied — PostgREST silently caps unbounded selects at _PAGE_SIZE rows, so anything that
    can plausibly exceed that (orders, order_lines) has to be paged through explicitly.

    The first page is fetched alone; if it is full, the following pages are fetched
    _PAGE_PARALLEL at a time rather than one after another (rows stay in page order)."""
    rows = list(build_query(0, _PAGE_SIZE - 1).execute().data)
    if len(rows) < _PAGE_SIZE:
        return rows

    def fetch(start):
        return build_query(start, start + _PAGE_SIZE - 1).execute().data

    start = _PAGE_SIZE
    with ThreadPoolExecutor(max_workers=_PAGE_PARALLEL) as pool:
        while True:
            starts = [start + i * _PAGE_SIZE for i in range(_PAGE_PARALLEL)]
            finished = False
            for batch in pool.map(fetch, starts):
                rows.extend(batch)
                if len(batch) < _PAGE_SIZE:
                    finished = True
                    break
            if finished:
                return rows
            start += _PAGE_PARALLEL * _PAGE_SIZE


# Business days are Indian days. The server (Vercel) runs in UTC, so a bare
# date.today() or created_at[:10] is the previous day for anything between
# 00:00 and 05:30 IST — wrong order-number month/year, invoice dates, etc.
_IST = timezone(timedelta(hours=5, minutes=30))
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _today_ist() -> date:
    return datetime.now(_IST).date()


def _ist_date_str(ts: str | None) -> str:
    """'YYYY-MM-DD' of a Postgres timestamptz string, in IST."""
    if not ts:
        return ""
    norm = ts.strip().replace(" ", "T", 1).replace("Z", "+00:00")
    norm = re.sub(r"([+-]\d{2})$", r"\1:00", norm)
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return ts[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_IST).date().isoformat()


def _ist_day_start(value: str | None) -> str | None:
    """Turn a bare 'YYYY-MM-DD' filter bound into IST midnight."""
    if value and _DATE_ONLY_RE.match(value.strip()):
        return value.strip() + "T00:00:00+05:30"
    return value


# Business unit on a client: "<city> - <type>". Same rule as the database check constraint.
BUSINESS_UNIT_CITIES = ["Mumbai", "Pune", "Bengaluru", "Delhi", "Hyderabad", "Rest of India"]
BUSINESS_UNIT_TYPES = ["B2B", "B2C", "Agent", "Key Agent"]
BUSINESS_UNIT_PATTERN = r"(Mumbai|Pune|Bengaluru|Delhi|Hyderabad|Rest of India) - (B2B|B2C|Agent|Key Agent)"

REGION_HEAD_ROLES = {
    "mumbai_head": "Mumbai",
    "pune_head": "Pune",
    "bangalore_head": "Bangalore",
    "hyderabad_head": "Hyderabad",
    "delhi_head": "Delhi",
    "roi_head": "Rest of India",
}
ROLE_LABELS = {
    "admin": "Admin",
    "salesperson": "Sales Team Member",
    "accounts": "Accountant",
    "manager": "Sales Admin",
    **{role: f"{label} Head" for role, label in REGION_HEAD_ROLES.items()},
}
PRICE_REGIONS = ["mumbai", "pune", "hyderabad", "bangalore", "delhi", "roi"]
PRICE_REGION_LABELS = {
    "mumbai": "Mumbai", "pune": "Pune", "hyderabad": "Hyderabad",
    "bangalore": "Bangalore", "delhi": "Delhi", "roi": "ROI",
}
_CITY_TO_PRICE_REGION = {
    "Mumbai": "mumbai", "Thane": "mumbai", "Navi Mumbai": "mumbai", "Vasai-Virar": "mumbai",
    "Pune": "pune", "Hyderabad": "hyderabad", "Bangalore": "bangalore", "Delhi": "delhi",
}
# Address "city" values are entered at locality/neighbourhood precision (e.g. "Bandra West"),
# not actual city precision — this rolls localities up to their real city for reporting.
_PLACE_TO_CITY = {
    **{p: "Mumbai" for p in [
        "mumbai", "bandra west", "bandra east", "bandra", "andheri west", "andheri east",
        "andheri", "juhu", "chembur", "malad west", "malad east", "malad", "lower parel",
        "dadar west", "dadar east", "dadar", "mulund west", "mulund east", "mulund",
        "goregaon east", "goregaon west", "goregaon east (oberoi)", "kandivali east",
        "kandivali west", "kandivali", "ghatkopar west", "ghatkopar east", "vile parle east",
        "vile parle west", "vile parle", "powai", "fort", "worli", "colaba", "parel",
        "vikhroli", "santacruz west", "santacruz east", "santacruz", "dahisar east",
        "dahisar west", "dahisar", "tardeo", "bkc", "khar", "khar west", "kurla",
        "kurla west", "churchgate", "marol", "matunga east", "matunga", "kalbadevi",
        "girgaon", "sewri", "mahim", "zaveri bazaar", "mumbai central", "saki naka",
        "sion", "charni road", "azad nagar", "marine lines", "borivali east",
        "borivali west", "borivali", "versova", "grant road", "nariman point",
        "babulnath", "prabhadevi", "mahalaxmi", "bhandup", "oshiwara", "marine drive",
        "jogeshwari west", "jogeshwari", "vidyavihar", "cuffe parade",
        "mohammad ali road", "pydhonie", "byculla",
    ]},
    **{p: "Thane" for p in [
        "thane", "thane west", "thane east", "thane west (viviana mall)",
        "thane west (hiranandani)", "dombivali east", "dombivali",
    ]},
    **{p: "Navi Mumbai" for p in [
        "navi mumbai", "vashi", "kharghar", "kopar khairane", "cbd belapur", "airoli",
        "seawoods", "ghansoli", "kamothe",
    ]},
    **{p: "Vasai-Virar" for p in [
        "vasai", "virar", "virar west", "nalasopara", "mira road", "bhayandar",
    ]},
    **{p: "Pune" for p in [
        "pune", "koregaon park", "kothrud", "baner", "hinjewadi", "hinjawadi", "viman nagar",
        "aundh", "camp", "camp area", "kharadi", "wakad", "pimpri", "chinchwad",
        "pimpri chinchwad", "hadapsar", "magarpatta", "shivaji nagar", "deccan",
        "deccan gymkhana", "swargate", "kalyani nagar", "wagholi", "akurdi", "balewadi",
        "bavdhan", "bhosari", "bhugaon", "bibvewadi", "bibwewadi", "chikhali",
        "dange chowk", "dehu road", "east street", "erandwane", "expressway",
        "fatima nagar", "fc road", "jm road", "karve nagar", "katraj",
        "khandve nagar", "kondhapuri", "kondhwa", "kopa mall", "law college road",
        "lonavala", "maharshi nagar", "model colony", "moshi", "mulshi", "mundhwa",
        "nakhra (aundh)", "nanded", "navipeth", "nibm road", "nigdi", "pashan",
        "pimple nilakh", "pimple saudagar", "punawale", "ravet", "sadashiv peth",
        "sangamwadi", "sarasbaug", "senapati bapat road", "shikrapur", "shirur",
        "sinhagad road", "sinhgad road", "sus", "talegaon", "tilak road",
        "undri", "wadgaon", "wanwadi", "warje",
    ]},
    **{p: "Hyderabad" for p in [
        "hyderabad", "banjara hills", "jubilee hills", "gachibowli", "hitech city",
        "madhapur", "kondapur", "secunderabad", "begumpet", "kukatpally", "ameerpet",
        "somajiguda", "miyapur", "himayatnagar", "dilsukhnagar",
        # Some Hyderabad clients were saved with the state typed into the city field.
        "telangana",
    ]},
    **{p: "Bangalore" for p in ["bangalore", "bengaluru"]},
    **{p: "Delhi" for p in ["delhi", "new delhi"]},
}

# For regional-head scoping: which region-head role owns each real city.
# Strictly the named city itself - Thane/Navi Mumbai/Vasai-Virar are NOT part of
# "Mumbai" here even though they're in the metro area; they fall through to ROI.
_CITY_TO_REGION_ROLE = {
    # The Mumbai head covers the whole MMR (README; pricing and reports roll
    # these up to Mumbai too) — without them Thane/Navi Mumbai/Vasai-Virar
    # orders were owned by, and numbered for, the ROI head.
    "Mumbai": "mumbai_head", "Thane": "mumbai_head", "Navi Mumbai": "mumbai_head",
    "Vasai-Virar": "mumbai_head",
    "Pune": "pune_head",
    "Bangalore": "bangalore_head",
    "Hyderabad": "hyderabad_head",
    "Delhi": "delhi_head",
}


# The location picker at the top of the dashboard: which client cities each choice covers.
BU_CITIES = {
    "mumbai": {"Mumbai", "Vasai-Virar", "Thane", "Navi Mumbai"},
    "pune": {"Pune"},
    "delhi": {"Delhi"},
    "bengaluru": {"Bengaluru", "Bangalore"},
    "hyderabad": {"Hyderabad"},
}
BU_REGION_NAME = {"mumbai": "Mumbai", "pune": "Pune", "delhi": "Delhi", "bengaluru": "Bengaluru",
                  "hyderabad": "Hyderabad", "roi": "Rest of India"}


def city_in_bu(city, bu) -> bool:
    """True when a client city belongs to the chosen location. No choice (or "all") keeps everything;
    "roi" is every city that is not one of the five own cities, including a blank one."""
    if not bu or bu == "all":
        return True
    c = (city or "").strip()
    if bu in BU_CITIES:
        return c in BU_CITIES[bu]
    if bu == "roi":
        return not any(c in v for v in BU_CITIES.values())
    return False


def city_for_place(place: str) -> str:
    p = (place or "").strip().lower()
    return _PLACE_TO_CITY.get(p, (place or "").strip() or "—")


def address_place(addr: dict) -> str | None:
    """The place to turn into a city for an address row. An address locality is only used when it is a place we know
    (e.g. "Bandra West" or "Kondapur"); a neighbourhood we do not know (e.g. "Connaught Place") would be read as a city
    of its own and send the order to Rest of India, so then the address's real city column is used."""
    loc = (addr.get("locality") or "").strip()
    if loc and loc.lower() in _PLACE_TO_CITY:
        return loc
    return (addr.get("city") or "").strip() or loc or None


def _region_role_for_city(place: str) -> str:
    return _CITY_TO_REGION_ROLE.get(city_for_place(place), "roi_head")


# Order number city code — reuses the same city scoping as regional-head
# visibility, so an order's code matches whichever region head sees it.
_REGION_ROLE_TO_ORDER_CODE = {
    "mumbai_head": "MUM", "pune_head": "PUN", "bangalore_head": "BAN",
    "hyderabad_head": "HYD", "delhi_head": "DEL", "roi_head": "ROI",
}


def _order_city_code(place: str) -> str:
    return _REGION_ROLE_TO_ORDER_CODE[_region_role_for_city(place)]


# Reverse of the order-number city code, for orders with no address on file
# (e.g. sheet-synced "PU10/26-27/3499") — the prefix is the only city signal.
_ORDER_CODE_TO_CITY = {
    "MUM": "Mumbai", "PUN": "Pune", "BAN": "Bangalore", "HYD": "Hyderabad", "DEL": "Delhi",
    "MU": "Mumbai", "PU": "Pune", "BA": "Bangalore", "HY": "Hyderabad", "DL": "Delhi",
}


def _city_from_order_no(order_no: str | None) -> str:
    prefix = re.match(r"[A-Za-z]+", order_no or "")
    return _ORDER_CODE_TO_CITY.get(prefix.group(0).upper(), "—") if prefix else "—"


def _prefix_from_order_no(order_no: str | None) -> str:
    prefix = re.match(r"[A-Za-z]+", order_no or "")
    return prefix.group(0).upper() if prefix else ""


def _financial_year(d: date) -> str:
    """Indian FY runs April-March, e.g. May 2026 and Jan 2027 are both FY 26-27."""
    start_year = d.year if d.month >= 4 else d.year - 1
    return f"{str(start_year)[-2:]}-{str(start_year + 1)[-2:]}"

INDIA_STATE_CODES = {
    "jammu and kashmir": "01", "himachal pradesh": "02", "punjab": "03",
    "chandigarh": "04", "uttarakhand": "05", "haryana": "06", "delhi": "07",
    "rajasthan": "08", "uttar pradesh": "09", "bihar": "10", "sikkim": "11",
    "arunachal pradesh": "12", "nagaland": "13", "manipur": "14", "mizoram": "15",
    "tripura": "16", "meghalaya": "17", "assam": "18", "west bengal": "19",
    "jharkhand": "20", "odisha": "21", "chhattisgarh": "22", "madhya pradesh": "23",
    "gujarat": "24", "daman and diu": "25", "dadra and nagar haveli": "26",
    "maharashtra": "27", "karnataka": "29", "goa": "30", "lakshadweep": "31",
    "kerala": "32", "tamil nadu": "33", "puducherry": "34",
    "andaman and nicobar islands": "35", "telangana": "36", "andhra pradesh": "37",
    "ladakh": "38",
}


def _state_code_for(state_name: str) -> str:
    return INDIA_STATE_CODES.get(state_name.strip().lower(), "00")


_HOME_STATE_SPELLINGS = {"maharashtra", "maharastra", "maharshtra", "mh"}


# Tax is booked as CGST + SGST on every invoice: the business keeps a separate Tally
# ledger per state, so IGST is not used. Set to True to bring state-based IGST back
# (invoice PDF, Excel/Tally export and order summary all read this one switch).
IGST_ENABLED = False


def is_interstate_supply(state: str | None) -> bool:
    """IGST vs CGST+SGST for a place of supply. The state is free text, so
    normalise it ("MH", "Maharashtra.", "maharastra") instead of comparing the
    raw string. A blank state is treated as intrastate everywhere — the
    invoice PDF, the Excel/Tally export and the Tally API must agree."""
    if not IGST_ENABLED:
        return False
    norm = re.sub(r"[^a-z]", "", (state or "").lower())
    if not norm:
        return False
    return norm not in _HOME_STATE_SPELLINGS and INDIA_STATE_CODES.get(norm) != "27"


ACTOR_HEADER = "X-Actor-Auth-Id"


def _current_actor() -> str | None:
    """The signed-in staff member's login id while a request is being handled, else None (cron, scripts, the Tally agent)."""
    try:
        from flask import has_request_context, session
        if not has_request_context():
            return None
        raw = session.get("auth_user_id")
        return str(uuid.UUID(str(raw))) if raw else None   # a real uuid only: nothing else can reach the header
    except Exception:
        return None


@lru_cache(maxsize=128)
def _sb_for(actor: str | None):
    """One database client per actor. It sends the actor's id on every call, and the database audit triggers
    record it (migrations/audit_actor_from_app.sql), so changes show who made them."""
    key = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_KEY")
    if not SUPABASE_URL or not key:
        raise RuntimeError("Supabase not configured — set SUPABASE_URL and SUPABASE_SERVICE_KEY")
    from supabase import create_client, ClientOptions
    options = ClientOptions(headers={ACTOR_HEADER: actor}) if actor else None
    return create_client(SUPABASE_URL, key, options=options)


def _sb():
    return _sb_for(_current_actor())


def get_staff_by_email(email: str) -> dict | None:
    sb = _sb()
    result = (
        sb.schema("sales").from_("users")
        .select("id, full_name, role, email, is_active, must_change_password, region")
        .eq("email", email.strip().lower()).limit(1).execute()
    )
    return result.data[0] if result.data else None


def _postgrest_term(value: str) -> str:
    """Strip characters that would break out of a PostgREST or_() filter value."""
    return re.sub(r"[,()*\\.%]", " ", value or "").strip()


def search_clients(query: str) -> list:
    q = _postgrest_term(query)
    if not q:
        return []
    sb = _sb()
    result = (
        sb.schema("sales").from_("clients")
        .select("id, business_name, client_type, default_payment_mode, primary_contact_name, primary_contact_phone, gstin")
        .or_(f"business_name.ilike.%{q}%,primary_contact_name.ilike.%{q}%,primary_contact_phone.ilike.%{q}%,gstin.ilike.%{q}%")
        .eq("status", "active").limit(8).execute()
    )
    return result.data


# The New Order page asks for every active client each time it opens. The list changes rarely,
# so each warm server instance keeps it for a short time. Anything that changes a client
# clears it, and the short expiry covers changes made on another instance.
_CLIENTS_LITE_TTL = 30
_clients_lite_cache = {"at": 0.0, "data": None}
_clients_lite_lock = threading.Lock()


def invalidate_clients_cache() -> None:
    with _clients_lite_lock:
        _clients_lite_cache["data"] = None


def clears_clients_cache(fn):
    """Drop the cached client list once the wrapped change has finished (or failed part-way)."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        finally:
            invalidate_clients_cache()
    return wrapper


def list_clients_lite() -> list:
    """Every active client's id/name/contact plus city — lightweight for the
    'browse all clients' dropdown while supporting BU-level filtering."""
    with _clients_lite_lock:
        cached = _clients_lite_cache["data"]
        if cached is not None and time.monotonic() - _clients_lite_cache["at"] < _CLIENTS_LITE_TTL:
            return cached
    data = _load_clients_lite()
    with _clients_lite_lock:
        _clients_lite_cache["data"], _clients_lite_cache["at"] = data, time.monotonic()
    return data


def _load_clients_lite() -> list:
    sb = _sb()
    clients = _fetch_all_pages(lambda start, end: (
        sb.schema("sales").from_("clients")
        .select("id, business_name, client_type, primary_contact_name, primary_contact_phone, gstin, city")
        .eq("status", "active").order("business_name").order("id").range(start, end)
    ))
    for c in clients:
        c["city"] = (c.get("city") or "").strip() or "Unassigned"
        c["price_region"] = price_region_for_city(c["city"])
    return clients


def find_client_duplicate(sb, business_name: str, phone: str | None, gstin: str | None, fssai_no: str | None) -> str | None:
    """Why this client can't be added: an active client already has the same phone, GSTIN, FSSAI number or name.
    Returns the message, or None when it is new. Values must already be cleaned with _postgrest_term."""
    or_parts = []
    if phone:
        or_parts.append(f"primary_contact_phone.eq.{phone}")
    if gstin:
        or_parts.append(f"gstin.eq.{gstin}")
    if fssai_no:
        or_parts.append(f"fssai_no.eq.{fssai_no}")
    if or_parts:
        existing = (
            sb.schema("sales").from_("clients")
            .select("id, business_name, gstin, fssai_no, primary_contact_phone")
            .eq("status", "active")
            .or_(",".join(or_parts))
            .execute()
        )
        if existing.data:
            dupe = existing.data[0]
            if gstin and dupe.get("gstin") == gstin:
                reason = "GSTIN"
            elif fssai_no and dupe.get("fssai_no") == fssai_no:
                reason = "FSSAI No"
            else:
                reason = "phone number"
            return f"A client already exists with this {reason}: {dupe['business_name']}"
    name_check = (
        sb.schema("sales").from_("clients")
        .select("id, business_name")
        .eq("status", "active")
        .ilike("business_name", business_name)
        .execute()
    )
    if name_check.data:
        return f"A client already exists with this name: {name_check.data[0]['business_name']}"
    return None


@clears_clients_cache
def register_client(data: dict, registered_by: int) -> dict:
    sb = _sb()
    business_name = (data.get("business_name") or "").strip()
    phone = _postgrest_term(data.get("primary_contact_phone")) or None
    gstin = _postgrest_term(data.get("gstin")) or None
    fssai_no = _postgrest_term(data.get("fssai_no")) or None

    if not business_name:
        raise ValueError("Business name is required")
    if not phone:
        raise ValueError("Phone number is required")

    clash = find_client_duplicate(sb, business_name, phone, gstin, fssai_no)
    if clash:
        raise ValueError(clash)

    city = (data.get("city") or "").strip() or None
    row = {
        "business_name": business_name,
        "client_type": data.get("client_type") or "horeca",
        "is_roi_dealer": False,
        "gstin": gstin,
        "gst_status": "registered" if gstin else "unregistered",
        "fssai_no": fssai_no,
        "primary_contact_name": (data.get("primary_contact_name") or "").strip() or None,
        "primary_contact_phone": phone,
        "email": (data.get("email") or "").strip() or None,
        "credit_terms_days": 0,
        "default_payment_mode": data.get("default_payment_mode") or "advance",
        "status": "active",
        "registered_by": registered_by,
        "city": city,
    }
    res = sb.schema("sales").from_("clients").insert(row).execute()
    return res.data[0]


def get_client_addresses(client_id: int) -> list:
    sb = _sb()
    return sb.schema("sales").from_("addresses").select("*").eq("client_id", client_id).execute().data


def address_key(line1, line2, pincode) -> str:
    """Identity of a delivery address for one client: the same text ignoring case, spaces and punctuation-free spacing."""
    return re.sub(r"\s+", "", f"{line1 or ''}{line2 or ''}{pincode or ''}").lower()


def create_address(client_id: int, data: dict) -> dict:
    sb = _sb()
    line1 = (data.get("line1") or "").strip()
    locality = (data.get("city") or "").strip()
    state = (data.get("state") or "").strip()
    pincode = (data.get("pincode") or "").strip()
    city = city_for_place(locality) if locality else "Mumbai"

    if not line1:
        raise ValueError("Address line is required")
    if not locality:
        raise ValueError("City is required")
    if not state:
        raise ValueError("State is required")
    if not pincode:
        raise ValueError("Pincode is required")

    consignee_name = (data.get("consignee_name") or "").strip() or None

    # The same address twice splits one site into two entries in the order picker. Refuse it.
    wanted = address_key(line1, data.get("line2"), pincode)
    for existing in get_client_addresses(client_id):
        if address_key(existing.get("line1"), existing.get("line2"), existing.get("pincode")) == wanted:
            raise ValueError("This client already has that address. Edit it instead of adding it again.")

    row = {
        "client_id": client_id,
        "address_type": data.get("address_type") or "shipping",
        "consignee_name": consignee_name,
        "gstin": (data.get("gstin") or "").strip() or None,
        "line1": line1,
        "line2": (data.get("line2") or "").strip() or None,
        "city": city,
        "locality": locality,
        "state": state,
        "state_code": _state_code_for(state),
        "pincode": pincode,
        "is_default": bool(data.get("is_default", False)),
    }
    res = sb.schema("sales").from_("addresses").insert(row).execute()
    return res.data[0]


def addr_label(addr: dict) -> str:
    parts = []
    for k in ("label", "nickname", "address_type", "type"):
        if addr.get(k):
            parts.append(str(addr[k])); break
    for k in ("address_line1", "line1", "street", "line_1"):
        if addr.get(k):
            parts.append(str(addr[k])); break
    for k in ("locality", "city"):
        if addr.get(k):
            parts.append(str(addr[k])); break
    label = ", ".join(parts) if parts else f"Address #{addr.get('id','?')}"
    # Ship-to sites are told apart by their consignee (outlet) name.
    site = (addr.get("consignee_name") or "").strip()
    return f"{site} · {label}" if site else label


def price_region_for_city(city: str) -> str:
    # Addresses store locality-precision city values (e.g. "Dadar West"), but
    # _CITY_TO_PRICE_REGION is keyed by resolved macro city ("Mumbai") — must
    # roll up through city_for_place() first or every lookup misses and
    # silently falls back to "roi" pricing, regardless of the real city.
    return _CITY_TO_PRICE_REGION.get(city_for_place(city), "roi")


def get_sku_price(sku_id: int, pack_format_id: int, region: str = "default") -> float:
    try:
        prices = get_sku_prices([(sku_id, pack_format_id)], region=region)
        if sku_id in prices:
            return prices[sku_id]
    except Exception:
        pass
    return MOCK_PRICES.get(pack_format_id, 0.0)


def get_sku_prices(sku_refs: list, region: str = "default") -> dict:
    """Return currently effective prices for many SKUs in one database round-trip.

    `sku_refs` accepts either `(sku_id, pack_format_id)` tuples or dicts with
    `id`/`sku_id` and `pack_format_id`, and falls back to local mock prices.
    """
    normalized = []
    for ref in sku_refs:
        if isinstance(ref, dict):
            sku_id = ref.get("sku_id", ref.get("id"))
            pack_format_id = ref.get("pack_format_id", 0)
        else:
            sku_id, pack_format_id = ref
        if sku_id is not None:
            normalized.append((int(sku_id), int(pack_format_id or 0)))
    if not normalized:
        return {}

    fallback = {sku_id: float(MOCK_PRICES.get(pack_format_id, 0.0)) for sku_id, pack_format_id in normalized}
    try:
        sb = _sb()
        today = _today_ist().isoformat()
        sku_ids = list(fallback.keys())
        # Fallback chain when a region has no price of its own configured yet
        # (e.g. a newly-opened city like Bangalore before admin sets its
        # prices): try the region, then "default", then "roi" — all of which
        # are real per-SKU prices — before ever touching the flat,
        # flavour-blind MOCK_PRICES constant. MOCK_PRICES prices by pack
        # format only, so it quotes the same number for every flavour in
        # that format and must never be preferred over real configured data.
        region_priority = [region]
        if region != "default":
            region_priority.append("default")
        if region != "roi":
            region_priority.append("roi")
        rows = (
            sb.schema("sales").from_("sku_prices").select("sku_id,price,region,effective_from")
            .in_("sku_id", sku_ids)
            .in_("region", region_priority)
            .lte("effective_from", today)
            .or_(f"effective_to.is.null,effective_to.gte.{today}")
            .order("effective_from", desc=True)
            .execute().data
        )
        current_by_region = {}
        for row in rows:
            sku_id = row["sku_id"]
            row_region = row.get("region") or "default"
            key = (sku_id, row_region)
            if key in current_by_region:
                continue
            current_by_region[key] = float(row["price"])
        prices = fallback.copy()
        for sku_id in prices:
            for candidate_region in region_priority:
                if (sku_id, candidate_region) in current_by_region:
                    prices[sku_id] = current_by_region[(sku_id, candidate_region)]
                    break
        return prices
    except Exception:
        return fallback


def _next_order_no(sb, city_code: str) -> str:
    """{CITY}/{YY}/{MM}/{SEQ:04d}, e.g. MUM/26/10/0008 — sequence is scoped
    per city per calendar year, so it resets when a new year starts and each
    city counts independently.

    The sequence itself lives in sales.order_sequences and is incremented via
    the sales.next_order_seq() RPC, which does an atomic INSERT ... ON
    CONFLICT DO UPDATE.
    """
    today = _today_ist()
    yy = f"{today.year % 100:02d}"
    mm = f"{today.month:02d}"
    seq = sb.schema("sales").rpc("next_order_seq", {"p_city_code": city_code, "p_fy": yy}).execute().data
    return f"{city_code}/{yy}/{mm}/{seq:04d}"


def _next_sample_order_no(sb, city_code: str) -> str:
    today = _today_ist()
    yy = f"{today.year % 100:02d}"
    mm = f"{today.month:02d}"
    seq = sb.schema("sales").rpc("next_sample_order_seq", {"p_city_code": city_code, "p_fy": yy}).execute().data
    return f"S-{city_code}/{yy}/{mm}/{seq:04d}"


def _apply_catalog_prices(sb, lines: list, place: str | None) -> None:
    """Overwrite each line's unit_price with the catalog price for the order's
    delivery place. Prices sent by the browser are never trusted: otherwise a
    crafted request could book an order (and its tax invoice / Tally voucher)
    at any price. Uses the same region chain the order form shows."""
    region = price_region_for_city(place or "")
    sku_ids = []
    for l in lines:
        try:
            sku_ids.append(int(l["sku_id"]))
        except (TypeError, ValueError):
            raise ValueError("Each order line needs a valid sku_id")
    pack_formats = {}
    try:
        rows = (sb.schema("sales").from_("skus").select("id, pack_format_id")
                .in_("id", sorted(set(sku_ids))).execute().data)
        pack_formats = {r["id"]: r.get("pack_format_id") or 0 for r in rows}
    except Exception:
        pass
    prices = get_sku_prices([(sid, pack_formats.get(sid, 0)) for sid in sku_ids], region=region)
    for l, sid in zip(lines, sku_ids):
        l["sku_id"] = sid
        l["unit_price"] = float(prices.get(sid, 0.0))


def create_sample_order(client_id, payment_mode, lines, user_id, notes=None, discount_pct=0.0):
    sb = _sb()
    payment_mode = payment_mode or "advance"
    if not lines:
        raise ValueError("At least one order line is required")
    client_city = ""
    client_row = sb.schema("sales").from_("clients").select("city").eq("id", client_id).limit(1).execute()
    if client_row.data:
        client_city = (client_row.data[0].get("city") or "").strip()
    _apply_catalog_prices(sb, lines, client_city)
    for l in lines:
        if l.get("sku_id") is None:
            raise ValueError("Each order line needs a sku_id")
        if not l["quantity"] > 0:
            raise ValueError("Line quantity must be positive")
        if not l["unit_price"] >= 0 or not l.get("line_discount", 0.0) >= 0:
            raise ValueError("Line price and discount must not be negative")
        if l.get("line_discount", 0.0) > l["unit_price"]:
            raise ValueError("Line discount cannot exceed the unit price")
    if not 0 <= discount_pct <= 100:
        raise ValueError("Discount % must be between 0 and 100")
    subtotal = round(sum(l["quantity"] * l["unit_price"] for l in lines), 2)
    line_discount = sum(l.get("line_discount", 0.0) * l["quantity"] for l in lines)
    pct_discount = round(subtotal * (discount_pct / 100), 2) if discount_pct else 0.0
    discount = round(line_discount + pct_discount, 2)
    total = round(subtotal - discount, 2)
    if total < 0:
        raise ValueError("Discount cannot exceed the order subtotal")

    city_code = _order_city_code(client_city) if client_city else "ROI"

    order_no = _next_sample_order_no(sb, city_code)
    order_row = {
        "order_no": order_no, "client_id": client_id,
        "channel": "field_sales", "order_type": "sample",
        "payment_mode": payment_mode,
        "status": NEW_ORDER_STATUS, "salesperson_id": user_id, "created_by_user_id": user_id,
        "placed_by_client": False, "source": "field_sales",
        "is_urgent": False,
        "subtotal_amount": str(subtotal), "discount_amount": str(discount),
        "tax_amount": "0.00", "total_amount": str(total), "notes": notes,
    }
    line_totals = []
    line_discs = []
    for l in lines:
        qty = l["quantity"]; price = l["unit_price"]
        base_disc = l.get("line_discount", 0.0) * qty
        pct_share = round(qty * price * (discount_pct / 100), 2) if discount_pct else 0.0
        line_discs.append(round(base_disc + pct_share, 2))
        line_totals.append(round(qty * price - line_discs[-1], 2))
    residue = round(total - sum(line_totals), 2)
    if residue:
        line_totals[-1] = round(line_totals[-1] + residue, 2)
        line_discs[-1] = round(line_discs[-1] - residue, 2)

    order_res = sb.schema("sales").from_("sample_orders").insert(order_row).execute()
    order_id = order_res.data[0]["id"]
    try:
        line_rows = [{
            "order_id": order_id, "sku_id": l["sku_id"],
            "quantity": str(l["quantity"]), "unit_price": str(l["unit_price"]),
            "line_discount_amount": str(line_discs[i]),
            "line_total": str(line_totals[i]), "status": "active",
        } for i, l in enumerate(lines)]
        sb.schema("sales").from_("sample_order_lines").insert(line_rows).execute()
    except Exception:
        try:
            sb.schema("sales").from_("sample_order_lines").delete().eq("order_id", order_id).execute()
            sb.schema("sales").from_("sample_orders").delete().eq("id", order_id).execute()
        except Exception:
            pass
        raise

    return {**order_res.data[0], "subtotal": subtotal, "discount": discount, "total": total,
            "lines": [{"sku_code": l.get("sku_code"), "flavour_name": l.get("flavour_name"),
                       "format_name": l.get("format_name"), "quantity": l["quantity"],
                       "unit_price": l["unit_price"], "line_total": line_totals[i]}
                      for i, l in enumerate(lines)]}


def list_sample_orders(user_id: int, role: str) -> list:
    sb = _sb()
    rows = sb.rpc("get_sample_orders", {"p_user_id": user_id, "p_role": role}).execute().data
    if not rows:
        return []
    out = []
    for r in rows:
        city = r.get("place", "—")
        if city == "—":
            city = _city_from_order_no(r["order_no"].replace("S-", ""))
        else:
            city = city_for_place(city) if city != "—" else "—"
        out.append({
            "id": r["id"], "order_no": r["order_no"], "status": r["status"],
            "total_amount": float(r["total_amount"]), "created_at": r["created_at"],
            "client_name": r.get("client_name", "—"),
            "client_type": r.get("client_type", "horeca"),
            "place": r.get("place", "—"),
            "city": city,
            "salesperson_name": r.get("salesperson_name", "—"),
            "source": r.get("source", "field_sales"),
            "payment_status": r.get("payment_status", "not_recorded"),
            "payment_mode": r.get("payment_mode", "advance"),
            "has_lines": r.get("has_lines", False),
            "notes": r.get("notes", ""),
            "is_sample": True,
        })
    return out


def get_sample_order_lines(order_id: int) -> list:
    sb = _sb()
    rows = (sb.schema("sales").from_("sample_order_lines")
            .select("id, sku_id, quantity, unit_price, line_discount_amount, line_total, status")
            .eq("order_id", order_id).execute())
    if not rows.data:
        return []
    sku_ids = list({r["sku_id"] for r in rows.data})
    skus = (sb.schema("sales").from_("skus")
            .select("id, sku_code, flavour_id, pack_format_id")
            .in_("id", sku_ids).execute())
    sku_map = {s["id"]: s for s in (skus.data or [])}
    flavour_ids = list({s["flavour_id"] for s in sku_map.values() if s.get("flavour_id")})
    flavours = {}
    if flavour_ids:
        fl = sb.schema("sales").from_("flavours").select("id, name").in_("id", flavour_ids).execute()
        flavours = {f["id"]: f["name"] for f in (fl.data or [])}
    fmt_ids = list({s["pack_format_id"] for s in sku_map.values() if s.get("pack_format_id")})
    formats = {}
    if fmt_ids:
        fm = sb.schema("sales").from_("pack_formats").select("id, name").in_("id", fmt_ids).execute()
        formats = {f["id"]: f["name"] for f in (fm.data or [])}
    out = []
    for r in rows.data:
        sku = sku_map.get(r["sku_id"], {})
        out.append({
            **r,
            "sku_code": sku.get("sku_code", ""),
            "flavour_name": flavours.get(sku.get("flavour_id"), ""),
            "format_name": formats.get(sku.get("pack_format_id"), ""),
        })
    return out


def add_order_collateral(sb, order_id: int, collateral: list) -> list:
    rows = [{
        "order_id": order_id,
        "collateral_type": c["type"],
        "quantity": c["quantity"],
        "notes": (c.get("notes") or "").strip() or None,
    } for c in collateral]
    res = sb.schema("sales").from_("order_collateral").insert(rows).execute()
    return res.data


def _order_region_role(sb, order: dict) -> str:
    """Region-head role that owns an order, from its shipping address (falling
    back to the order-number prefix when there is no address on file)."""
    place = None
    if order.get("shipping_address_id"):
        addr = (sb.schema("sales").from_("addresses").select("city,locality")
                .eq("id", order["shipping_address_id"]).limit(1).execute().data)
        if addr:
            place = address_place(addr[0])
    return _region_role_for_city(place or _city_from_order_no(order.get("order_no")))


def _require_order_in_region(sb, order: dict, role: str | None, action: str) -> None:
    if role in REGION_HEAD_ROLES and _order_region_role(sb, order) != role:
        raise ValueError(f"Not authorized to {action} — order belongs to another region")


def check_pending_orders(client_id: int) -> list:
    sb = _sb()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    pending = (
        sb.schema("sales").from_("orders")
        .select("id, order_no, status, total_amount, created_at")
        .eq("client_id", client_id)
        .in_("status", sorted(PENDING))
        .gte("created_at", cutoff)
        .order("created_at", desc=True)
        .execute()
    )
    return pending.data


def _ist_day_bounds_utc(day: date | None = None) -> tuple[str, str]:
    """[start, end) of an Indian calendar day as UTC timestamps, for created_at filters."""
    day = day or _today_ist()
    start = datetime(day.year, day.month, day.day, tzinfo=_IST)
    return start.astimezone(timezone.utc).isoformat(), (start + timedelta(days=1)).astimezone(timezone.utc).isoformat()


def _same_day_editable(sb, order: dict) -> str | None:
    """Why `order` can't be edited by a colleague today (None when it can)."""
    if order.get("order_type") not in (None, "commercial"):
        return "Only commercial orders can be edited here"
    if _ist_date_str(order.get("created_at")) != _today_ist().isoformat():
        return "Only orders placed today can be edited. Place a new order instead."
    if order.get("status") not in statuses_for(DRAFT, HOLD, APPROVED):
        return f"This order is already {order.get('status')} and can't be edited"
    paid = (sb.schema("sales").from_("payments").select("id")
            .eq("order_id", order["id"]).eq("status", "received").limit(1).execute().data)
    if paid:
        return "This order has a payment recorded and can't be edited"
    return None


def todays_orders_for_client(client_id: int, role: str | None = None) -> list:
    """Orders already placed today (Indian day) for this client that a colleague may still
    edit instead of placing a second order. Region heads only see their own region's."""
    sb = _sb()
    start, end = _ist_day_bounds_utc()
    rows = (sb.schema("sales").from_("orders")
            .select("id, order_no, client_id, status, order_type, total_amount, created_at, "
                    "shipping_address_id, consignee_name, salesperson_id, created_by_user_id, updated_at")
            .eq("client_id", client_id).gte("created_at", start).lt("created_at", end)
            .order("created_at", desc=False).execute().data or [])
    out = []
    for o in rows:
        if _same_day_editable(sb, o):
            continue
        if role in REGION_HEAD_ROLES and _order_region_role(sb, o) != role:
            continue
        out.append(o)
    if not out:
        return []
    ids = [o["id"] for o in out]
    line_rows = (sb.schema("sales").from_("order_lines")
                 .select("order_id, quantity, skus(flavours(name), pack_formats(name))")
                 .in_("order_id", ids).eq("status", "active").execute().data or [])
    lines_by_order: dict = {}
    for l in line_rows:
        sku = l.get("skus") or {}
        lines_by_order.setdefault(l["order_id"], []).append({
            "flavour_name": (sku.get("flavours") or {}).get("name", "—"),
            "format_name": (sku.get("pack_formats") or {}).get("name", "—"),
            "quantity": float(l["quantity"]),
        })
    user_ids = sorted({o.get("created_by_user_id") or o.get("salesperson_id") for o in out} - {None})
    names = {}
    if user_ids:
        names = {u["id"]: u.get("full_name") for u in
                 (sb.schema("sales").from_("users").select("id, full_name").in_("id", user_ids).execute().data or [])}
    return [{
        "id": o["id"], "order_no": o["order_no"], "status": o["status"],
        "total_amount": float(o.get("total_amount") or 0), "created_at": o["created_at"],
        "updated_at": o.get("updated_at"),
        "placed_by": names.get(o.get("created_by_user_id") or o.get("salesperson_id")) or "a colleague",
        "lines": lines_by_order.get(o["id"], []),
    } for o in out]


def last_order_for_client(client_id: int, role: str | None = None) -> dict | None:
    """The client's most recent commercial order (not cancelled) that has lines, for "Repeat last order".
    Region heads only see their own region's. Prices are not returned: the form reprices from the live price list."""
    sb = _sb()
    rows = (sb.schema("sales").from_("orders")
            .select("id, order_no, client_id, status, order_type, created_at, shipping_address_id")
            .eq("client_id", client_id).in_("status", sorted(statuses_for(DRAFT, HOLD, APPROVED, DISPATCHED, DELIVERED)))
            .order("created_at", desc=True).limit(15).execute().data or [])
    for o in rows:
        if o.get("order_type") not in (None, "commercial"):
            continue
        if role in REGION_HEAD_ROLES and _order_region_role(sb, o) != role:
            continue
        lines = (sb.schema("sales").from_("order_lines")
                 .select("sku_id, quantity, skus(flavours(name), pack_formats(name))")
                 .eq("order_id", o["id"]).eq("status", "active").execute().data or [])
        if not lines:
            continue
        return {
            "id": o["id"], "order_no": o["order_no"], "created_at": o["created_at"],
            "lines": [{
                "sku_id": l["sku_id"], "quantity": float(l["quantity"]),
                "flavour_name": ((l.get("skus") or {}).get("flavours") or {}).get("name", "—"),
                "format_name": ((l.get("skus") or {}).get("pack_formats") or {}).get("name", "—"),
            } for l in lines],
        }
    return None


def get_todays_order_for_edit(order_id: int, role: str | None = None) -> dict:
    """One of today's orders with the lines needed to load it into the order form."""
    sb = _sb()
    order = (sb.schema("sales").from_("orders").select("*").eq("id", order_id).limit(1).execute().data)
    if not order:
        raise ValueError("Order not found")
    o = order[0]
    why = _same_day_editable(sb, o)
    if why:
        raise ValueError(why)
    _require_order_in_region(sb, o, role, "edit this order")
    detail = get_order_detail(order_id)
    return {"id": o["id"], "order_no": o["order_no"], "client_id": o["client_id"],
            "updated_at": o.get("updated_at"),
            "lines": [{"sku_id": l["sku_id"], "quantity": l["quantity"]} for l in detail["lines"]]}


def edit_todays_order(order_id: int, lines: list, user_id: int, user_name: str | None = None,
                      role: str | None = None, comment: str | None = None,
                      expected_updated_at: str | None = None) -> dict:
    """Replace the lines of an order placed earlier today, so a second person who orders for the
    same restaurant edits that order instead of creating another one. `expected_updated_at` is the
    value the editor loaded: if someone saved in between, nothing is overwritten."""
    sb = _sb()
    order = (sb.schema("sales").from_("orders").select("*").eq("id", order_id).limit(1).execute().data)
    if not order:
        raise ValueError("Order not found")
    o = order[0]
    why = _same_day_editable(sb, o)
    if why:
        raise ValueError(why)
    _require_order_in_region(sb, o, role, "edit this order")
    if expected_updated_at is not None and str(o.get("updated_at") or "") != str(expected_updated_at):
        raise ValueError("This order was changed by someone else while you were editing. "
                         "Open it again to see the latest version.")
    update_order(order_id, lines, user_id, discount_pct=0.0)
    stamp = datetime.now(_IST).strftime("%d %b %H:%M")
    entry = f"Edited by {user_name or 'a colleague'} on {stamp}" + (f": {comment.strip()}" if comment and comment.strip() else "")
    notes = ((o.get("notes") or "").rstrip() + "\n" + entry).strip()
    sb.schema("sales").from_("orders").update({"notes": notes}).eq("id", order_id).execute()
    fresh = (sb.schema("sales").from_("orders").select("*").eq("id", order_id).limit(1).execute().data)[0]
    result = _existing_order_result(sb, fresh)
    result.pop("duplicate", None)
    return result


def cancel_order(order_id: int, user_id: int | None = None, role: str | None = None) -> dict:
    sb = _sb()
    order = (sb.schema("sales").from_("orders").select("id, order_no, status, created_by_user_id, salesperson_id, shipping_address_id")
             .eq("id", order_id).limit(1).execute())
    if not order.data:
        raise ValueError("Order not found")
    _require_order_in_region(sb, order.data[0], role, "cancel this order")
    if role is not None and role != "admin" and role not in REGION_HEAD_ROLES:
        o = order.data[0]
        if o.get("created_by_user_id") != user_id and o.get("salesperson_id") != user_id:
            raise ValueError("Not authorized to cancel this order")
    if order.data[0]["status"] in FINAL_FOR_APPROVAL:
        raise ValueError(f"Cannot cancel — order is already {order.data[0]['status']}")
    res = (
        sb.schema("sales").from_("orders")
        .update({"status": "cancelled"})
        .eq("id", order_id)
        .execute()
    )
    return res.data[0]


def _client_has_unpaid_orders(sb, client_id: int) -> bool:
    """True if the client has any non-terminal order with no 'received' payment.

    Excludes historical_import orders — old backdated invoices shouldn't
    auto-hold a client based on today's date, especially for a client whose
    only orders on record are a historical backfill."""
    orders = (
        sb.schema("sales").from_("orders")
        .select("id")
        .eq("client_id", client_id)
        .not_.in_("status", sorted(CANCELLED_LIKE))
        .neq("source", "historical_import")
        .execute()
    )
    if not orders.data:
        return False
    order_ids = [o["id"] for o in orders.data]
    paid_ids = set()
    for p in (
        sb.schema("sales").from_("payments")
        .select("order_id")
        .eq("status", "received")
        .in_("order_id", order_ids)
        .execute().data
    ):
        paid_ids.add(p["order_id"])
    return any(oid not in paid_ids for oid in order_ids)


def should_auto_hold(client_id: int) -> dict:
    sb = _sb()
    today = _today_ist()
    if today.day < 15:
        return {"hold": False}
    if _client_has_unpaid_orders(sb, client_id):
        return {"hold": True, "reason": "Previous order unpaid past the 15th of the month"}
    return {"hold": False}


def put_on_hold(order_id: int) -> dict:
    sb = _sb()
    order = sb.schema("sales").from_("orders").select("id, status").eq("id", order_id).limit(1).execute()
    if not order.data:
        raise ValueError("Order not found")
    if order.data[0]["status"] in _TERMINAL_ORDER_STATUSES:
        raise ValueError(f"Order is already {order.data[0]['status']}")
    res = sb.schema("sales").from_("orders").update({"status": "hold"}).eq("id", order_id).execute()
    return res.data[0]


def release_hold(order_id: int) -> dict:
    sb = _sb()
    order = sb.schema("sales").from_("orders").select("id, status").eq("id", order_id).limit(1).execute()
    if not order.data:
        raise ValueError("Order not found")
    if order.data[0]["status"] != "hold":
        raise ValueError(f"Order is not on hold (status: {order.data[0]['status']})")
    res = sb.schema("sales").from_("orders").update({"status": NEW_ORDER_STATUS}).eq("id", order_id).execute()
    return res.data[0]


def _existing_order_result(sb, order_row: dict) -> dict:
    """Rebuild create_order's response for an order that already exists (a retry)."""
    lines = (sb.schema("sales").from_("order_lines")
             .select("quantity, unit_price, line_total, skus(sku_code, flavours(name), pack_formats(name))")
             .eq("order_id", order_row["id"]).eq("status", "active").execute().data or [])
    coll = (sb.schema("sales").from_("order_collateral")
            .select("collateral_type, quantity, notes").eq("order_id", order_row["id"]).execute().data or [])
    out_lines = []
    for l in lines:
        sku = l.get("skus") or {}
        out_lines.append({
            "sku_code": sku.get("sku_code"),
            "flavour_name": (sku.get("flavours") or {}).get("name"),
            "format_name": (sku.get("pack_formats") or {}).get("name"),
            "quantity": float(l["quantity"]), "unit_price": float(l["unit_price"]),
            "line_total": float(l["line_total"]),
        })
    total = float(order_row.get("total_amount") or 0)
    discount = float(order_row.get("discount_amount") or 0)
    return {**order_row, "subtotal": float(order_row.get("subtotal_amount") or 0),
            "discount": discount, "total": total, "discount_pct": 0.0,
            "lines": out_lines,
            "collateral": [{"type": c["collateral_type"], "quantity": c["quantity"], "notes": c.get("notes")}
                           for c in coll],
            "duplicate": True}


def _find_order_by_request_id(sb, client_request_id: str):
    res = (sb.schema("sales").from_("orders").select("*")
           .eq("client_request_id", client_request_id).limit(1).execute())
    return res.data[0] if res.data else None


def create_order(client_id, payment_mode, lines, user_id, billing_address_id=None, shipping_address_id=None, notes=None, collateral=None, discount_pct=0.0, consignee_name=None, client_request_id=None):
    """Create an order. `client_request_id` (a UUID the browser makes per attempt) makes this
    idempotent: a retry after a dropped connection returns the original order instead of
    creating a second one that would be billed twice."""
    sb = _sb()
    payment_mode = payment_mode or "advance"
    if not lines:
        raise ValueError("At least one order line is required")

    if client_request_id:
        try:
            uuid.UUID(str(client_request_id))
        except ValueError:
            raise ValueError("client_request_id must be a UUID")
        existing = _find_order_by_request_id(sb, client_request_id)
        if existing:
            if existing.get("client_id") != client_id:
                raise ValueError("client_request_id was already used for a different order")
            return _existing_order_result(sb, existing)

    # The shipping address decides which region owns the order
    # (_order_region_role), so it must also decide the order-number code and
    # the price region. The client's own city is only a fallback when there is
    # no usable shipping address — not whenever the address resolves to ROI.
    place = None
    if shipping_address_id:
        addr = sb.schema("sales").from_("addresses").select("city,locality,consignee_name,client_id").eq("id", shipping_address_id).limit(1).execute()
        if addr.data:
            place = address_place(addr.data[0])
            # Ship-to model: the chosen site decides the consignee unless one was typed explicitly.
            # Only sites that belong to this billing client count.
            if not (consignee_name or "").strip() and addr.data[0].get("client_id") == client_id:
                consignee_name = (addr.data[0].get("consignee_name") or "").strip() or None
    if not place:
        client_row = sb.schema("sales").from_("clients").select("city").eq("id", client_id).limit(1).execute()
        if client_row.data:
            place = (client_row.data[0].get("city") or "").strip() or None
    _apply_catalog_prices(sb, lines, place)

    for l in lines:
        if l.get("sku_id") is None:
            raise ValueError("Each order line needs a sku_id")
        if not l["quantity"] > 0:
            raise ValueError("Line quantity must be positive")
        if not l["unit_price"] >= 0 or not l.get("line_discount", 0.0) >= 0:
            raise ValueError("Line price and discount must not be negative")
        if l.get("line_discount", 0.0) > l["unit_price"]:
            raise ValueError("Line discount cannot exceed the unit price")
    if not 0 <= discount_pct <= 100:
        raise ValueError("Discount % must be between 0 and 100")
    subtotal = round(sum(l["quantity"] * l["unit_price"] for l in lines), 2)
    line_discount = sum(l.get("line_discount", 0.0) * l["quantity"] for l in lines)
    pct_discount = round(subtotal * (discount_pct / 100), 2) if discount_pct else 0.0
    discount = round(line_discount + pct_discount, 2)
    total = round(subtotal - discount, 2)
    if total < 0:
        raise ValueError("Discount cannot exceed the order subtotal")

    city_code = _order_city_code(place) if place else "ROI"

    status = NEW_ORDER_STATUS

    order_no = _next_order_no(sb, city_code)
    order_row = {
        "order_no": order_no, "client_id": client_id,
        "channel": "whatsapp", "order_type": "commercial",
        "payment_mode": payment_mode,
        "billing_address_id": billing_address_id,
        "shipping_address_id": shipping_address_id,
        "status": status, "salesperson_id": user_id, "created_by_user_id": user_id,
        "placed_by_client": False, "source": "whatsapp_ai",
        "is_urgent": False,
        "subtotal_amount": str(subtotal), "discount_amount": str(discount),
        "tax_amount": "0.00", "total_amount": str(total), "notes": notes,
    }
    if consignee_name:
        order_row["consignee_name"] = consignee_name.strip()
    # Spread the order-level % discount across the lines so that the sum of
    # line_total (what invoices, Tally and reports read) equals total_amount.
    # Any rounding residue lands on the last line.
    line_totals = []
    line_discs = []
    for l in lines:
        qty = l["quantity"]; price = l["unit_price"]
        base_disc = l.get("line_discount", 0.0) * qty
        pct_share = round(qty * price * (discount_pct / 100), 2) if discount_pct else 0.0
        line_discs.append(round(base_disc + pct_share, 2))
        line_totals.append(round(qty * price - line_discs[-1], 2))
    residue = round(total - sum(line_totals), 2)
    if residue:
        line_totals[-1] = round(line_totals[-1] + residue, 2)
        line_discs[-1] = round(line_discs[-1] - residue, 2)

    if client_request_id:
        order_row["client_request_id"] = str(client_request_id)
    try:
        order_res = sb.schema("sales").from_("orders").insert(order_row).execute()
    except Exception as e:
        # Two simultaneous attempts with the same id: the unique index lets one win.
        if client_request_id and ("client_request_id" in str(e) or "23505" in str(e)):
            existing = _find_order_by_request_id(sb, client_request_id)
            if existing:
                return _existing_order_result(sb, existing)
        raise
    order_id = order_res.data[0]["id"]
    try:
        line_rows = [{
            "order_id": order_id, "sku_id": l["sku_id"],
            "quantity": str(l["quantity"]), "unit_price": str(l["unit_price"]),
            "line_discount_amount": str(line_discs[i]),
            "line_total": str(line_totals[i]), "status": "active",
        } for i, l in enumerate(lines)]
        sb.schema("sales").from_("order_lines").insert(line_rows).execute()

        collateral_out = []
        if collateral:
            saved = add_order_collateral(sb, order_id, collateral)
            collateral_out = [{"type": c["collateral_type"], "quantity": c["quantity"], "notes": c.get("notes")}
                               for c in saved]
    except Exception:
        # No multi-statement transaction over PostgREST: don't leave a header
        # with missing lines behind (a retry would otherwise create a duplicate).
        try:
            sb.schema("sales").from_("order_lines").delete().eq("order_id", order_id).execute()
            sb.schema("sales").from_("orders").delete().eq("id", order_id).execute()
        except Exception:
            pass
        raise

    result = {**order_res.data[0], "subtotal": subtotal, "discount": discount, "total": total,
            "discount_pct": discount_pct,
            "lines": [{"sku_code": l.get("sku_code"), "flavour_name": l.get("flavour_name"),
                       "format_name": l.get("format_name"), "quantity": l["quantity"],
                       "unit_price": l["unit_price"], "line_total": line_totals[i]}
                      for i, l in enumerate(lines)],
            "collateral": collateral_out}
    return result


def get_order_detail(order_id: int) -> dict:
    sb = _sb()
    order = (sb.schema("sales").from_("orders")
             .select("id, order_no, client_id, status, payment_mode, notes, "
                     "subtotal_amount, discount_amount, tax_amount, total_amount, "
                     "shipping_address_id, billing_address_id, consignee_name, created_at")
             .eq("id", order_id).limit(1).execute())
    if not order.data:
        raise ValueError("Order not found")
    o = order.data[0]
    lines = (sb.schema("sales").from_("order_lines")
             .select("id, sku_id, quantity, unit_price, line_discount_amount, line_total, status, "
                     "skus(sku_code, flavours(name), pack_formats(name))")
             .eq("order_id", order_id).execute().data)
    out_lines = []
    for l in lines:
        sku = l.get("skus") or {}
        out_lines.append({
            "id": l["id"],
            "sku_id": l["sku_id"],
            "sku_code": sku.get("sku_code", "—"),
            "flavour_name": (sku.get("flavours") or {}).get("name", "—"),
            "pack_format_name": (sku.get("pack_formats") or {}).get("name", "—"),
            "quantity": float(l["quantity"]),
            "unit_price": float(l["unit_price"]),
            "line_discount_amount": float(l.get("line_discount_amount", 0)),
            "line_total": float(l["line_total"]),
        })
    o["lines"] = out_lines
    subtotal = float(o.get("subtotal_amount", 0))
    discount = float(o.get("discount_amount", 0))
    line_disc_total = sum(l["line_discount_amount"] for l in out_lines)
    pct_disc = discount - line_disc_total
    o["discount_pct"] = round((pct_disc / subtotal) * 100, 2) if subtotal > 0 and pct_disc > 0 else 0
    return o


def update_order(order_id: int, lines: list, user_id: int,
                 payment_mode: str = None, notes: str = None,
                 discount_pct: float = None) -> dict:
    sb = _sb()
    if discount_pct is None:
        discount_pct = 0.0

    order = (sb.schema("sales").from_("orders")
             .select("id, order_no, client_id, status, shipping_address_id, billing_address_id")
             .eq("id", order_id).limit(1).execute())
    if not order.data:
        raise ValueError("Order not found")
    existing = order.data[0]
    if existing["status"] in ("cancelled", "rejected"):
        raise ValueError(f"Cannot edit — order is {existing['status']}")
    # Once an order is completed it has been delivered and invoiced: changing it would silently
    # change a tax invoice. A later discount is a credit note; a mistake means cancel and re-enter.
    if existing["status"] in COMPLETED_STATUSES:
        raise ValueError("Completed orders can't be edited. Issue a credit note for a discount, "
                         "or ask an admin to cancel and re-enter the order.")
    # A payment already received against the order also locks it, whatever its status: editing the
    # amount after money has been taken would break the paid figure and the ledger.
    received = (sb.schema("sales").from_("payments").select("id")
                .eq("order_id", order_id).eq("status", "received").limit(1).execute())
    if received.data:
        raise ValueError("This order has a payment recorded and can't be edited. Issue a credit note "
                         "for a discount, or ask an admin to cancel and re-enter the order.")

    if not lines:
        raise ValueError("At least one order line is required")

    place = None
    if existing.get("shipping_address_id"):
        addr = sb.schema("sales").from_("addresses").select("city,locality").eq("id", existing["shipping_address_id"]).limit(1).execute()
        if addr.data:
            place = address_place(addr.data[0])
    if not place:
        client_row = sb.schema("sales").from_("clients").select("city").eq("id", existing["client_id"]).limit(1).execute()
        if client_row.data:
            place = (client_row.data[0].get("city") or "").strip() or None
    _apply_catalog_prices(sb, lines, place)

    for l in lines:
        if l.get("sku_id") is None:
            raise ValueError("Each order line needs a sku_id")
        if not l["quantity"] > 0:
            raise ValueError("Line quantity must be positive")
        if not l["unit_price"] >= 0 or not l.get("line_discount", 0.0) >= 0:
            raise ValueError("Line price and discount must not be negative")
        if l.get("line_discount", 0.0) > l["unit_price"]:
            raise ValueError("Line discount cannot exceed the unit price")
    if not 0 <= discount_pct <= 100:
        raise ValueError("Discount % must be between 0 and 100")

    subtotal = round(sum(l["quantity"] * l["unit_price"] for l in lines), 2)
    line_discount = sum(l.get("line_discount", 0.0) * l["quantity"] for l in lines)
    pct_discount = round(subtotal * (discount_pct / 100), 2) if discount_pct else 0.0
    discount = round(line_discount + pct_discount, 2)
    total = round(subtotal - discount, 2)
    if total < 0:
        raise ValueError("Discount cannot exceed the order subtotal")

    line_totals = []
    line_discs = []
    for l in lines:
        qty = l["quantity"]; price = l["unit_price"]
        base_disc = l.get("line_discount", 0.0) * qty
        pct_share = round(qty * price * (discount_pct / 100), 2) if discount_pct else 0.0
        line_discs.append(round(base_disc + pct_share, 2))
        line_totals.append(round(qty * price - line_discs[-1], 2))
    residue = round(total - sum(line_totals), 2)
    if residue:
        line_totals[-1] = round(line_totals[-1] + residue, 2)
        line_discs[-1] = round(line_discs[-1] - residue, 2)

    # No multi-statement transaction over PostgREST: keep the old lines so a failed insert
    # puts them back instead of leaving the order empty.
    old_lines = (sb.schema("sales").from_("order_lines").select("*")
                 .eq("order_id", order_id).execute().data or [])
    sb.schema("sales").from_("order_lines").delete().eq("order_id", order_id).execute()

    line_rows = [{
        "order_id": order_id, "sku_id": l["sku_id"],
        "quantity": str(l["quantity"]), "unit_price": str(l["unit_price"]),
        "line_discount_amount": str(line_discs[i]),
        "line_total": str(line_totals[i]), "status": "active",
    } for i, l in enumerate(lines)]
    try:
        sb.schema("sales").from_("order_lines").insert(line_rows).execute()
    except Exception:
        if old_lines:
            try:
                sb.schema("sales").from_("order_lines").insert(old_lines).execute()
            except Exception:
                pass
        raise

    update_row = {
        "subtotal_amount": str(subtotal),
        "discount_amount": str(discount),
        "tax_amount": "0.00",
        "total_amount": str(total),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if payment_mode is not None:
        update_row["payment_mode"] = payment_mode
    if notes is not None:
        update_row["notes"] = notes

    res = sb.schema("sales").from_("orders").update(update_row).eq("id", order_id).execute()
    return res.data[0]


_REGION_LABEL_TO_HEAD_ROLE = {v: k for k, v in REGION_HEAD_ROLES.items()}


def list_dashboard_orders(user_id: int, role: str, region: str = "") -> list:
    sb = _sb()
    rows = sb.rpc("get_dashboard_orders", {"p_user_id": user_id, "p_role": role}).execute().data
    if not rows:
        return []
    out = []
    for r in rows:
        place = r.get("place", "—")
        city = city_for_place(place) if place != "—" else _city_from_order_no(r["order_no"])
        # An unknown neighbourhood in `place` is not a city: use the address's real city column instead.
        if city not in _CITY_TO_REGION_ROLE and r.get("addr_city"):
            city = city_for_place(r["addr_city"])
        out.append({
            "id": r["id"], "order_no": r["order_no"], "status": r["status"],
            "total_amount": float(r["total_amount"]), "created_at": r["created_at"],
            "client_name": r.get("client_name", "—"),
            "client_type": r.get("client_type", "horeca"),
            "place": place,
            "city": city,
            "salesperson_name": r.get("salesperson_name", "—"),
            "source": r.get("source", ""),
            "payment_status": r.get("payment_status", "not_recorded"),
            "payment_mode": r.get("payment_mode", "advance"),
            "has_lines": r.get("has_lines", False),
            "notes": r.get("notes", ""),
        })
    return out


def mark_payment_received(order_id: int, received_by: int, role: str | None = None,
                          bank_credit_date: str | None = None) -> dict:
    """Record a full payment. `bank_credit_date` is the day the money reached the bank: the scheme's
    10th / 15th deadlines run on it. Left empty, the day the payment is recorded is used."""
    credit_on = None
    if bank_credit_date:
        try:
            credit_on = date.fromisoformat(str(bank_credit_date).strip()[:10])
        except ValueError:
            raise ValueError("Bank credit date must be a valid date")
        if credit_on > _today_ist():
            raise ValueError("Bank credit date cannot be in the future")
    sb = _sb()
    order = (sb.schema("sales").from_("orders")
             .select("total_amount, status, order_no, shipping_address_id")
             .eq("id", order_id).limit(1).execute())
    if not order.data:
        raise ValueError("Order not found")
    _require_order_in_region(sb, order.data[0], role, "record payment for this order")
    if order.data[0]["status"] in ("rejected", "cancelled"):
        raise ValueError(f"Order is {order.data[0]['status']} — nothing to collect payment for")
    already = (sb.schema("sales").from_("payments").select("id")
               .eq("order_id", order_id).eq("status", "received").limit(1).execute())
    if already.data:
        raise ValueError("Payment already recorded for this order")
    # What the client actually owes is the invoice less any credit notes issued against it.
    due = round(float(order.data[0]["total_amount"]) - credit_totals_by_order([order_id]).get(order_id, 0.0), 2)
    if due <= 0:
        raise ValueError("Credit notes already cover this order — nothing left to collect")
    row = {
        "order_id": order_id, "payment_type": "full",
        "amount": due,
        "status": "received", "received_by": received_by,
        "received_at": datetime.now(timezone.utc).isoformat(),
    }
    if credit_on:
        row["bank_credit_date"] = credit_on.isoformat()
    res = sb.schema("sales").from_("payments").insert(row).execute()
    return res.data[0]


# Delivered, including the legacy values that mean delivered (unpaid / partially_paid / paid).
COMPLETED_STATUSES = statuses_for(DELIVERED)
_TERMINAL_ORDER_STATUSES = FINAL_FOR_APPROVAL
_COMPLETABLE_BLOCKED_STATUSES = COMPLETION_BLOCKED


def get_order_lines(order_id: int, user_id: int, role: str, region: str = "") -> list:
    sb = _sb()
    order = (
        sb.schema("sales").from_("orders")
        .select("id, order_no, created_by_user_id, salesperson_id, shipping_address_id")
        .eq("id", order_id).limit(1).execute()
    )
    if not order.data:
        raise ValueError("Order not found")
    o = order.data[0]
    _require_order_in_region(sb, o, role, "view this order")
    if role != "admin" and role not in REGION_HEAD_ROLES:
        if o.get("created_by_user_id") != user_id and o.get("salesperson_id") != user_id:
            raise ValueError("Not authorized to view this order")
    lines = (
        sb.schema("sales").from_("order_lines")
        .select("id, quantity, unit_price, line_total, status, "
                "skus(sku_code, flavours(name), pack_formats(name))")
        .eq("order_id", order_id).execute().data
    )
    out = []
    for l in lines:
        sku = l.get("skus") or {}
        out.append({
            "flavour_name": (sku.get("flavours") or {}).get("name", "—"),
            "pack_format_name": (sku.get("pack_formats") or {}).get("name", "—"),
            "sku_code": sku.get("sku_code", "—"),
            "quantity": float(l["quantity"]),
            "unit_price": float(l["unit_price"]),
            "line_total": float(l["line_total"]),
            "status": l["status"],
        })
    return out


def mark_order_completed(order_id: int, user_id: int, role: str) -> dict:
    sb = _sb()
    order = (
        sb.schema("sales").from_("orders")
        .select("status, order_no, created_by_user_id, salesperson_id, shipping_address_id")
        .eq("id", order_id).limit(1).execute()
    )
    if not order.data:
        raise ValueError("Order not found")
    o = order.data[0]
    _require_order_in_region(sb, o, role, "update this order")
    if role not in REGION_HEAD_ROLES and role != "admin":
        if o.get("created_by_user_id") != user_id and o.get("salesperson_id") != user_id:
            raise ValueError("Not authorized to update this order")
    # Completion (delivery) is independent of invoicing. Only these are truly final.
    if o["status"] in _COMPLETABLE_BLOCKED_STATUSES:
        raise ValueError(f"Order is already {o['status']}")
    res = sb.schema("sales").from_("orders").update({"status": "delivered"}).eq("id", order_id).execute()
    return res.data[0]


def flavour_sales_summary(user_id: int, role: str, region: str = "") -> dict:
    """Line-item sales data for the Insights view / flavour & SKU reports.

    Returns pre-tax product revenue (order_lines.line_total has no GST in it —
    tax is only ever applied at the order level, in orders.total_amount), plus
    a count/value of orders that have no recorded line items at all (common in
    the historical bulk-imported data) so callers can flag that gap instead of
    silently under-reporting against the order-level totals shown elsewhere.
    """
    sb = _sb()

    def build_orders_query(start, end):
        q = (
            sb.schema("sales").from_("orders")
            .select("id, order_no, client_id, created_at, total_amount, tax_amount, shipping_address_id, created_by_user_id, salesperson_id")
        )
        if role != "admin" and role not in REGION_HEAD_ROLES:
            q = q.or_(f"created_by_user_id.eq.{int(user_id)},salesperson_id.eq.{int(user_id)}")
        return q.order("id").range(start, end)

    orders = _fetch_all_pages(build_orders_query)
    if not orders:
        return {"lines": [], "order_totals": [], "orders_without_lines": 0, "value_without_lines": 0.0}

    addr_ids = list({o["shipping_address_id"] for o in orders if o.get("shipping_address_id")})
    addrs = {a["id"]: a for a in (
        sb.schema("sales").from_("addresses").select("id,city,locality").in_("id", addr_ids).execute().data
        if addr_ids else [])}
    orphan_cids = list({o["client_id"] for o in orders
                        if o.get("client_id") and not o.get("shipping_address_id")})
    _client_fallback = {}
    if orphan_cids:
        CHUNK_A = 600
        for i in range(0, len(orphan_cids), CHUNK_A):
            for a in (sb.schema("sales").from_("addresses")
                      .select("client_id,city,locality,is_default")
                      .in_("client_id", orphan_cids[i:i + CHUNK_A])
                      .order("is_default", desc=True).order("id")
                      .execute().data):
                _client_fallback.setdefault(a["client_id"], a)

    def _addr_place(o):
        addr = addrs.get(o.get("shipping_address_id")) or _client_fallback.get(o.get("client_id")) or {}
        return address_place(addr)

    if role in REGION_HEAD_ROLES:
        orders = [o for o in orders if _region_role_for_city(
            _addr_place(o) or _city_from_order_no(o.get("order_no"))) == role]
        if not orders:
            return {"lines": [], "order_totals": [], "orders_without_lines": 0, "value_without_lines": 0.0}

    orders_by_id = {o["id"]: o for o in orders}
    order_ids = list(orders_by_id.keys())

    lines = []
    # Chunked purely to keep the `.in_(order_id, ...)` filter's URL length sane — 600 ids
    # keeps most chunks under the 1000-row page size too (avg ~1.5 lines/order), so this
    # usually costs one Supabase round-trip per chunk instead of 200's three-times-as-many.
    CHUNK = 600
    for i in range(0, len(order_ids), CHUNK):
        chunk_ids = order_ids[i:i + CHUNK]

        def build_lines_query(start, end, chunk_ids=chunk_ids):
            return (
                sb.schema("sales").from_("order_lines")
                .select("order_id, quantity, line_total, skus(sku_code, gst_rate, flavours(name))")
                .in_("status", ["active", "delivered"]).in_("order_id", chunk_ids).order("id").range(start, end)
            )

        lines.extend(_fetch_all_pages(build_lines_query))

    out = []
    ids_with_lines = set()
    for l in lines:
        o = orders_by_id.get(l["order_id"])
        if not o:
            continue
        ids_with_lines.add(l["order_id"])
        place = _addr_place(o)
        sku = l.get("skus") or {}
        out.append({
            "flavour_name": (sku.get("flavours") or {}).get("name", "—"),
            "sku_code": sku.get("sku_code", "—"),
            "city": city_for_place(place) if place else _city_from_order_no(o.get("order_no")),
            "created_at": o["created_at"],
            "quantity": float(l["quantity"]),
            "revenue": float(l["line_total"]),
        })

    # Tax/total per order come straight from orders.tax_amount / total_amount (the
    # actual recorded figures — which don't always equal line revenue x a flat GST
    # rate, e.g. historical data with per-order rounding) rather than being
    # recomputed from SKU gst_rate, so group totals here exactly foot to Overview's
    # Total Value instead of drifting from it by a small reconciliation gap.
    order_totals = []
    for oid in ids_with_lines:
        o = orders_by_id[oid]
        place = _addr_place(o)
        order_totals.append({
            "city": city_for_place(place) if place else _city_from_order_no(o.get("order_no")),
            "created_at": o["created_at"],
            "tax": float(o.get("tax_amount") or 0),
            "total": float(o["total_amount"]),
        })

    missing = [o for o in orders if o["id"] not in ids_with_lines]
    return {
        "lines": out,
        "order_totals": order_totals,
        "orders_without_lines": len(missing),
        "value_without_lines": sum(float(o.get("total_amount") or 0) for o in missing),
    }


def _mis_sales_range(start_date: str, end_date: str, bu: str | None = None) -> dict:
    """Flavour-wise sales grouped by pack format for a date range (inclusive).

    Returns {start, end, bulks: {flavour: qty}, squares: {flavour: qty}}.
    """
    sb = _sb()
    ist_start = f"{start_date}T00:00:00+05:30"
    ist_end = f"{end_date}T23:59:59.999+05:30"
    orders = (
        sb.schema("sales").from_("orders")
        .select("id, clients(city)")
        .gte("created_at", ist_start)
        .lte("created_at", ist_end)
        .execute().data
    )
    orders = [o for o in orders if city_in_bu((o.get("clients") or {}).get("city"), bu)]
    if not orders:
        return {"start": start_date, "end": end_date, "bulks": {}, "squares": {}}

    order_ids = [o["id"] for o in orders]
    lines = []
    CHUNK = 600
    for i in range(0, len(order_ids), CHUNK):
        chunk = order_ids[i:i + CHUNK]
        batch = (
            sb.schema("sales").from_("order_lines")
            .select("quantity, skus(pack_format_id, flavours(name))")
            .in_("order_id", chunk)
            .in_("status", ["active", "delivered"])
            .execute().data
        )
        lines.extend(batch)

    bulks = {}
    squares = {}
    for l in lines:
        sku = l.get("skus") or {}
        pf = sku.get("pack_format_id")
        flavour = (sku.get("flavours") or {}).get("name", "Unknown")
        qty = float(l.get("quantity", 0))
        if pf == 1:
            bulks[flavour] = bulks.get(flavour, 0) + qty
        elif pf == 2:
            squares[flavour] = squares.get(flavour, 0) + qty

    return {"start": start_date, "end": end_date, "bulks": bulks, "squares": squares}


def mis_daily_sales(dt: str, bu: str | None = None) -> dict:
    """Flavour-wise daily sales grouped by pack format (4L Bulk / 12 Cups)."""
    data = _mis_sales_range(dt, dt, bu)
    data["date"] = dt
    return data


def mis_weekly_sales(dt: str, bu: str | None = None) -> dict:
    """Flavour-wise weekly sales (Mon–Sat) for the week containing *dt*."""
    d = date.fromisoformat(dt)
    # Monday = 0 … Saturday = 5; week runs Mon–Sat
    mon = d - timedelta(days=d.weekday())
    sat = mon + timedelta(days=5)
    data = _mis_sales_range(mon.isoformat(), sat.isoformat(), bu)
    data["label"] = f"{mon.strftime('%d %b')} – {sat.strftime('%d %b %Y')}"
    return data


def mis_monthly_sales(dt: str, bu: str | None = None) -> dict:
    """Flavour-wise monthly sales for the month containing *dt*."""
    d = date.fromisoformat(dt)
    first = d.replace(day=1)
    # last day of month
    if d.month == 12:
        last = d.replace(day=31)
    else:
        last = (first.replace(month=d.month + 1) - timedelta(days=1))
    data = _mis_sales_range(first.isoformat(), last.isoformat(), bu)
    data["label"] = d.strftime("%B %Y")
    return data


def fetch_sample_report_order_lines(order_ids: list) -> dict:
    if not order_ids:
        return {}
    sb = _sb()
    lines = []
    CHUNK = 600
    for i in range(0, len(order_ids), CHUNK):
        chunk_ids = order_ids[i:i + CHUNK]
        rows = (sb.schema("sales").from_("sample_order_lines")
                .select("order_id, sku_id, quantity, unit_price, line_total, line_discount_amount, status")
                .in_("order_id", chunk_ids).execute())
        lines.extend(rows.data or [])
    if not lines:
        return {}
    sku_ids = list({l["sku_id"] for l in lines})
    skus_raw = []
    for i in range(0, len(sku_ids), CHUNK):
        chunk = sku_ids[i:i + CHUNK]
        skus_raw.extend(
            (sb.schema("sales").from_("skus")
             .select("id, sku_code, gst_rate, flavours(name), pack_formats(name)")
             .in_("id", chunk).execute()).data or [])
    sku_map = {s["id"]: s for s in skus_raw}
    out = {}
    for l in lines:
        sku = sku_map.get(l["sku_id"], {})
        gst_rate = float(sku.get("gst_rate") or 5.0)
        line_total = float(l["line_total"])
        gst_amt = round(line_total * gst_rate / (100 + gst_rate), 2)
        row = {
            "flavour_name": (sku.get("flavours") or {}).get("name", "—"),
            "format_name": (sku.get("pack_formats") or {}).get("name", "—"),
            "sku_code": sku.get("sku_code", "—"),
            "quantity": float(l["quantity"]),
            "unit_price": float(l["unit_price"]),
            "line_total": line_total,
            "gst_rate": gst_rate,
            "gst_amount": gst_amt,
        }
        out.setdefault(l["order_id"], []).append(row)
    return out


def fetch_report_order_lines(order_ids: list) -> dict:
    """Bulk-fetch order lines with SKU details for report generation.
    Returns {order_id: [line_dicts]}."""
    if not order_ids:
        return {}
    sb = _sb()
    lines = []
    CHUNK = 600
    for i in range(0, len(order_ids), CHUNK):
        chunk_ids = order_ids[i:i + CHUNK]

        def build_lines_query(start, end, chunk_ids=chunk_ids):
            return (
                sb.schema("sales").from_("order_lines")
                .select("order_id, quantity, unit_price, line_total, line_discount_amount, status, "
                        "skus(sku_code, gst_rate, flavours(name), pack_formats(name))")
                .in_("status", ["active", "delivered"]).in_("order_id", chunk_ids).order("id").range(start, end)
            )

        lines.extend(_fetch_all_pages(build_lines_query))

    out = {}
    for l in lines:
        sku = l.get("skus") or {}
        gst_rate = float(sku.get("gst_rate") or 5.0)
        line_total = float(l["line_total"])
        gst_amt = round(line_total * gst_rate / (100 + gst_rate), 2)
        row = {
            "flavour_name": (sku.get("flavours") or {}).get("name", "—"),
            "format_name": (sku.get("pack_formats") or {}).get("name", "—"),
            "sku_code": sku.get("sku_code", "—"),
            "quantity": float(l["quantity"]),
            "unit_price": float(l["unit_price"]),
            "line_total": line_total,
            "gst_rate": gst_rate,
            "gst_amount": gst_amt,
        }
        out.setdefault(l["order_id"], []).append(row)
    return out


def fetch_report_order_shipping(order_ids: list) -> dict:
    """Return {order_id: {"state": str}} from each order's shipping address.
    Used by the Excel export to determine CGST/SGST vs IGST split."""
    if not order_ids:
        return {}
    sb = _sb()
    orders_with_addr = []
    CHUNK = 600
    for i in range(0, len(order_ids), CHUNK):
        chunk = order_ids[i:i + CHUNK]
        rows = (sb.schema("sales").from_("orders")
                .select("id, shipping_address_id, consignee_name")
                .in_("id", chunk).execute().data)
        orders_with_addr.extend(rows)

    addr_ids = list({o["shipping_address_id"] for o in orders_with_addr if o.get("shipping_address_id")})
    addrs = {}
    if addr_ids:
        for i in range(0, len(addr_ids), CHUNK):
            chunk = addr_ids[i:i + CHUNK]
            for a in (sb.schema("sales").from_("addresses")
                      .select("id, state, consignee_name")
                      .in_("id", chunk).execute().data):
                addrs[a["id"]] = a

    out = {}
    for o in orders_with_addr:
        addr = addrs.get(o.get("shipping_address_id"), {})
        out[o["id"]] = {
            "state": (addr.get("state") or "").strip(),
            # The consignee chosen on the order wins; the ship-to site's name is the fallback.
            "consignee_name": (o.get("consignee_name") or "").strip() or (addr.get("consignee_name") or "").strip(),
        }
    return out


def fetch_tally_party_details(order_ids: list) -> dict:
    """For the Tally XML export: {order_id: {...}} with the billing party, the bill-to address and the
    ship-to address with its consignee, for each order. Read-only."""
    if not order_ids:
        return {}
    sb = _sb()
    CHUNK = 600
    orders = []
    for i in range(0, len(order_ids), CHUNK):
        orders.extend(sb.schema("sales").from_("orders")
                      .select("id, order_no, client_id, billing_address_id, shipping_address_id, consignee_name")
                      .in_("id", order_ids[i:i + CHUNK]).execute().data or [])
    client_ids = sorted({o["client_id"] for o in orders if o.get("client_id")})
    clients = {}
    for i in range(0, len(client_ids), CHUNK):
        for c in (sb.schema("sales").from_("clients").select("id, business_name, gstin")
                  .in_("id", client_ids[i:i + CHUNK]).execute().data or []):
            clients[c["id"]] = c
    addr_ids = sorted({a for o in orders for a in (o.get("billing_address_id"), o.get("shipping_address_id")) if a})
    addrs = {}
    for i in range(0, len(addr_ids), CHUNK):
        for a in (sb.schema("sales").from_("addresses")
                  .select("id, line1, line2, locality, city, state, pincode, gstin, consignee_name")
                  .in_("id", addr_ids[i:i + CHUNK]).execute().data or []):
            addrs[a["id"]] = a
    out = {}
    for o in orders:
        client = clients.get(o.get("client_id"), {})
        ship = addrs.get(o.get("shipping_address_id")) or {}
        bill = addrs.get(o.get("billing_address_id")) or ship
        out[o["id"]] = {
            "order_no": o.get("order_no") or "",
            "party_name": (client.get("business_name") or "").strip(),
            "party_gstin": (client.get("gstin") or "").strip(),
            "bill": bill, "ship": ship,
            # The consignee typed on the order wins; the ship-to site's name is the fallback.
            "consignee_name": (o.get("consignee_name") or "").strip() or (ship.get("consignee_name") or "").strip(),
        }
    return out


def fetch_payment_summaries(order_ids: list) -> dict:
    """Bulk-fetch total paid amount per order.
    Returns {order_id: total_paid_float}."""
    if not order_ids:
        return {}
    sb = _sb()
    payments = {}
    CHUNK = 600
    for i in range(0, len(order_ids), CHUNK):
        chunk_ids = order_ids[i:i + CHUNK]
        for p in (
            sb.schema("sales").from_("payments").select("order_id, amount, status")
            .eq("status", "received").in_("order_id", chunk_ids).execute().data
        ):
            payments[p["order_id"]] = payments.get(p["order_id"], 0.0) + float(p["amount"])
    return payments


def approve_order(order_id: int, approved_by: int, role: str | None = None) -> dict:
    sb = _sb()
    order = (sb.schema("sales").from_("orders").select("status, order_no, shipping_address_id")
             .eq("id", order_id).limit(1).execute())
    if not order.data:
        raise ValueError("Order not found")
    _require_order_in_region(sb, order.data[0], role, "approve this order")
    if order.data[0]["status"] == "hold":
        raise ValueError("Order is on hold — release the hold before approving")
    if order.data[0]["status"] in _TERMINAL_ORDER_STATUSES:
        raise ValueError(f"Order is already {order.data[0]['status']}")
    res = sb.schema("sales").from_("orders").update({"status": APPROVED}).eq("id", order_id).execute()
    return res.data[0]


def reject_order(order_id: int, rejected_by: int, role: str | None = None) -> dict:
    sb = _sb()
    order = (sb.schema("sales").from_("orders").select("status, order_no, shipping_address_id")
             .eq("id", order_id).limit(1).execute())
    if not order.data:
        raise ValueError("Order not found")
    _require_order_in_region(sb, order.data[0], role, "reject this order")
    if order.data[0]["status"] in _TERMINAL_ORDER_STATUSES:
        raise ValueError(f"Order is already {order.data[0]['status']}")
    # A rejected order is simply a cancelled one in the simplified status model.
    res = sb.schema("sales").from_("orders").update({"status": CANCELLED}).eq("id", order_id).execute()
    return res.data[0]


def list_clients(role: str | None = None, region: str = "") -> list:
    sb = _sb()
    clients = _fetch_all_pages(lambda start, end: (
        sb.schema("sales").from_("clients")
        .select("id, business_name, client_type, primary_contact_name, primary_contact_phone, "
                "gstin, fssai_no, gst_status, city, special_price, business_unit, business_unit_source, addresses(id, address_type, line1, line2, city, locality, state, pincode, gstin, is_default)")
        .eq("status", "active").order("business_name").order("id").range(start, end)
    ))
    # One grouped count in the database instead of downloading every order just to tally them.
    order_counts = {int(k): v for k, v in (sb.schema("sales").rpc("client_order_counts", {}).execute().data or {}).items()}
    for c in clients:
        addrs = c.get("addresses") or []
        default_addr = next((a for a in addrs if a.get("is_default")), addrs[0] if addrs else None)
        addr = default_addr or {}
        c["place"] = addr.get("locality") or "—"
        direct_city = (c.get("city") or "").strip()
        addr_city = addr.get("city")
        c["city"] = direct_city or addr_city or (city_for_place(c["place"]) if c["place"] != "—" else "Unassigned")
        c["state"] = addr.get("state") or ""
        c["order_count"] = order_counts.get(c["id"], 0)
        c["gst_status"] = "registered" if c.get("gstin") else (c.get("gst_status") or "unknown")
    if role in REGION_HEAD_ROLES:
        clients = [c for c in clients if _region_role_for_city(c["city"]) == role]
    return clients


_DUES_ORDER_STATUSES = BILLABLE


def _client_region_role(c: dict) -> str:
    addrs = c.get("addresses") or []
    addr = next((a for a in addrs if a.get("is_default")), addrs[0] if addrs else None) or {}
    place = (c.get("city") or "").strip() or address_place(addr)
    return _region_role_for_city(place)


def client_dues(role: str | None = None, region: str = "") -> list:
    """Per-client outstanding balance: (invoiced + delivered order totals) minus
    payments received, for clients who still owe money."""
    sb = _sb()
    clients = _fetch_all_pages(lambda start, end: (
        sb.schema("sales").from_("clients")
        .select("id, business_name, primary_contact_name, primary_contact_phone, city, "
                "addresses(locality, city, is_default)")
        .eq("status", "active").order("id").range(start, end)
    ))
    orders = _fetch_all_pages(lambda start, end: (
        sb.schema("sales").from_("orders").select("id, client_id, status, total_amount").order("id").range(start, end)
    ))
    order_client = {}
    invoiced_by_client = {}
    for o in orders:
        if o["status"] not in _DUES_ORDER_STATUSES:
            # Payments against draft/hold/cancelled orders must not offset
            # dues, since those orders aren't counted as invoiced either.
            continue
        order_client[o["id"]] = o["client_id"]
        invoiced_by_client[o["client_id"]] = invoiced_by_client.get(o["client_id"], 0.0) + float(o["total_amount"])

    payments = _fetch_all_pages(lambda start, end: (
        sb.schema("sales").from_("payments").select("order_id, amount, received_at")
        .eq("status", "received").order("id").range(start, end)
    ))
    paid_by_client = {}
    last_payment_by_client = {}
    for p in payments:
        cid = order_client.get(p["order_id"])
        if cid is None:
            continue
        paid_by_client[cid] = paid_by_client.get(cid, 0.0) + float(p["amount"])
        received_at = p.get("received_at")
        if received_at and received_at > last_payment_by_client.get(cid, ""):
            last_payment_by_client[cid] = received_at

    credit_by_client = {}
    for oid, amt in credit_totals_by_order().items():
        cid = order_client.get(oid)
        if cid is not None:
            credit_by_client[cid] = credit_by_client.get(cid, 0.0) + amt

    scheme_by_client = scheme_credit_by_client()
    dues = []
    for c in clients:
        cid = c["id"]
        if role in REGION_HEAD_ROLES and _client_region_role(c) != role:
            continue
        balance = (invoiced_by_client.get(cid, 0.0) - paid_by_client.get(cid, 0.0)
                   - credit_by_client.get(cid, 0.0) - scheme_by_client.get(cid, 0.0))
        if balance <= 0.01:
            continue
        addrs = c.get("addresses") or []
        default_addr = next((a for a in addrs if a.get("is_default")), addrs[0] if addrs else None)
        addr = default_addr or {}
        place = addr.get("locality") or "—"
        direct_city = (c.get("city") or "").strip()
        city = direct_city or addr.get("city") or (city_for_place(place) if place != "—" else "Unassigned")
        dues.append({
            "id": cid,
            "business_name": c["business_name"],
            "primary_contact_name": c.get("primary_contact_name"),
            "primary_contact_phone": c.get("primary_contact_phone"),
            "place": place,
            "city": city,
            "balance": round(balance, 2),
            "last_payment_date": last_payment_by_client.get(cid),
        })
    dues.sort(key=lambda d: d["balance"], reverse=True)
    return dues


def client_due_detail(client_id: int, role: str | None = None) -> dict:
    """Per-order breakdown behind one client's dues total: every invoiced/delivered
    order with what's been paid against it and what's still outstanding."""
    sb = _sb()
    client_res = (
        sb.schema("sales").from_("clients")
        .select("id, business_name, primary_contact_phone, city, addresses(locality, city, is_default)")
        .eq("id", client_id).limit(1).execute()
    )
    if not client_res.data:
        raise ValueError("Client not found")
    client = client_res.data[0]
    if role in REGION_HEAD_ROLES and _client_region_role(client) != role:
        raise ValueError("Client not found")

    orders = (
        sb.schema("sales").from_("orders")
        .select("id, order_no, created_at, total_amount, status")
        .eq("client_id", client_id).in_("status", list(_DUES_ORDER_STATUSES))
        .order("created_at", desc=True).execute().data
    )
    order_ids = [o["id"] for o in orders]
    paid_by_order = {}
    if order_ids:
        for p in (
            sb.schema("sales").from_("payments").select("order_id, amount")
            .eq("status", "received").in_("order_id", order_ids).execute().data
        ):
            paid_by_order[p["order_id"]] = paid_by_order.get(p["order_id"], 0.0) + float(p["amount"])

    credit_by_order = credit_totals_by_order(order_ids) if order_ids else {}
    rows = []
    for o in orders:
        total = float(o["total_amount"])
        paid = round(paid_by_order.get(o["id"], 0.0), 2)
        credit = round(credit_by_order.get(o["id"], 0.0), 2)
        rows.append({
            "order_no": o["order_no"], "date": o["created_at"], "status": o["status"],
            "total": total, "paid": paid, "credit": credit, "balance": round(total - paid - credit, 2),
        })

    scheme_credit = round(scheme_credit_by_client([client_id]).get(client_id, 0.0), 2)
    return {
        "business_name": client["business_name"],
        "primary_contact_phone": client.get("primary_contact_phone"),
        "orders": rows,
        "scheme_credit": scheme_credit,
        "balance": round(sum(r["balance"] for r in rows) - scheme_credit, 2),
    }


def order_discount_factor(order_discount, line_nets: list, line_discounts: list) -> float:
    """Multiplier applying an order's header-level (percentage) discount to its lines.

    create_order() stores the % discount only on orders.discount_amount — each
    line's line_total carries just its own per-line discount — so invoices and
    the Tally feed must scale the lines down by the remainder or their totals
    won't match the order total. Returns 1.0 when there is no extra discount."""
    base = sum(line_nets)
    extra = float(order_discount or 0) - sum(line_discounts)
    if base <= 0 or extra <= 0.005:
        return 1.0
    return max(0.0, 1 - extra / base)


# Must match invoicing.COMPANY["state"] — kept separate to avoid a circular
# import (invoicing.py imports from this module).
_COMPANY_STATE = "Maharashtra"


def _tally_addr(addr: dict | None) -> str:
    if not addr:
        return ""
    parts = [addr.get("line1"), addr.get("line2"), addr.get("locality") or addr.get("city"),
             addr.get("state"), addr.get("pincode")]
    return ", ".join(p for p in parts if p)


def list_tally_sales(from_date: str | None = None, to_date: str | None = None) -> list:
    """Invoiced/delivered orders formatted for the Tally sales-sync integration
    (GSTIN, HSN-coded line items, CGST/SGST or IGST split) — mirrors the tax
    logic in invoicing.py's build_invoice_pdf so both stay consistent."""
    sb = _sb()

    def build_query(start, end):
        q = (
            sb.schema("sales").from_("orders")
            .select("id, order_no, created_at, client_id, billing_address_id, "
                    "shipping_address_id, status, discount_amount")
            .in_("status", list(_DUES_ORDER_STATUSES))
            .order("created_at").order("id")
        )
        if from_date:
            q = q.gte("created_at", _ist_day_start(from_date))
        if to_date:
            q = q.lt("created_at", _ist_day_start(to_date))
        return q.range(start, end)

    orders = _fetch_all_pages(build_query)
    if not orders:
        return []

    client_ids = list({o["client_id"] for o in orders if o.get("client_id")})
    addr_ids = list({o[k] for o in orders for k in ("billing_address_id", "shipping_address_id") if o.get(k)})
    order_ids = [o["id"] for o in orders]

    clients = {c["id"]: c for c in (
        sb.schema("sales").from_("clients").select("id, business_name, gstin, fssai_no")
        .in_("id", client_ids).execute().data if client_ids else [])}
    addrs = {a["id"]: a for a in (
        sb.schema("sales").from_("addresses").select("*").in_("id", addr_ids).execute().data
        if addr_ids else [])}

    lines_by_order = {}
    CHUNK = 600
    for i in range(0, len(order_ids), CHUNK):
        chunk_ids = order_ids[i:i + CHUNK]

        def build_lines_query(start, end, chunk_ids=chunk_ids):
            return (
                sb.schema("sales").from_("order_lines")
                .select("order_id, quantity, unit_price, line_total, "
                        "line_discount_amount, skus(hsn_code, gst_rate, flavours(name), pack_formats(name))")
                .in_("status", ["active", "delivered"]).in_("order_id", chunk_ids).order("id").range(start, end)
            )

        for l in _fetch_all_pages(build_lines_query):
            lines_by_order.setdefault(l["order_id"], []).append(l)

    out = []
    for o in orders:
        client = clients.get(o.get("client_id"), {})
        billing_addr = addrs.get(o.get("billing_address_id"))
        shipping_addr = addrs.get(o.get("shipping_address_id")) or billing_addr
        is_interstate = is_interstate_supply((shipping_addr or {}).get("state"))

        items = []
        tax_buckets = {}
        subtotal = 0.0
        order_lines = lines_by_order.get(o["id"], [])
        factor = order_discount_factor(
            o.get("discount_amount"),
            [float(l["line_total"]) for l in order_lines],
            [float(l.get("line_discount_amount") or 0) for l in order_lines])
        for l in order_lines:
            sku = l.get("skus") or {}
            flavour_name = (sku.get("flavours") or {}).get("name", "—")
            format_name = (sku.get("pack_formats") or {}).get("name", "")
            qty = float(l["quantity"])
            rate = float(l["unit_price"])
            net = float(l["line_total"]) * factor
            gst_rate = float(sku.get("gst_rate") or 5.0)
            tax_buckets[gst_rate] = tax_buckets.get(gst_rate, 0.0) + net
            subtotal += net
            items.append({
                "description": f"{flavour_name} - {format_name}",
                "hsnCode": sku.get("hsn_code") or "",
                "quantity": qty, "rate": rate, "amount": round(net, 2),
                "gstRate": gst_rate,
            })

        total_tax = 0.0
        cgst = sgst = igst = 0.0
        for rate, taxable in tax_buckets.items():
            if is_interstate:
                amt = round(taxable * rate / 100, 2)
                igst += amt
                total_tax += amt
            else:
                half = round(taxable * (rate / 2) / 100, 2)
                cgst += half
                sgst += half
                total_tax += half * 2

        raw_total = subtotal + total_tax
        grand_total = round(raw_total)
        round_off = round(grand_total - raw_total, 2)

        out.append({
            "invoiceNo": o["order_no"],
            "invoiceDate": _ist_date_str(o["created_at"]),
            "partyName": client.get("business_name", ""),
            "partyGstin": (billing_addr or {}).get("gstin") or client.get("gstin") or "",
            "fssaiNo": client.get("fssai_no") or "",
            "billingAddress": _tally_addr(billing_addr),
            "shippingAddress": _tally_addr(shipping_addr),
            "placeOfSupply": (shipping_addr or {}).get("state") or "",
            "items": items,
            "taxableValue": round(subtotal, 2),
            "cgstAmount": round(cgst, 2),
            "sgstAmount": round(sgst, 2),
            "igstAmount": round(igst, 2),
            "roundOff": round_off,
            "grandTotal": grand_total,
            "status": o["status"],
        })
    return out


@clears_clients_cache
def delete_client(client_id: int) -> dict:
    sb = _sb()
    orders = sb.schema("sales").from_("orders").select("id").eq("client_id", client_id).limit(1).execute()
    if orders.data:
        raise ValueError("Cannot delete client with existing orders. Remove or reassign their orders first.")
    sample = sb.schema("sales").from_("sample_orders").select("id").eq("client_id", client_id).limit(1).execute()
    if sample.data:
        raise ValueError("Cannot delete client with existing sample orders. Remove or reassign their orders first.")
    sb.schema("sales").from_("addresses").delete().eq("client_id", client_id).execute()
    res = sb.schema("sales").from_("clients").delete().eq("id", client_id).execute()
    if not res.data:
        raise ValueError("Client not found")
    return res.data[0]


@clears_clients_cache
def update_client(client_id: int, data: dict) -> dict:
    sb = _sb()
    updates = {}
    if "business_name" in data:
        name = (data.get("business_name") or "").strip()
        if not name:
            raise ValueError("Business name cannot be empty")
        dup = sb.schema("sales").from_("clients").select("id, business_name").eq("status", "active").ilike("business_name", name).neq("id", client_id).execute()
        if dup.data:
            raise ValueError(f"Another client already has this name: {dup.data[0]['business_name']}")
        updates["business_name"] = name
    if "gstin" in data:
        gstin = (data.get("gstin") or "").strip() or None
        updates["gstin"] = gstin
        updates["gst_status"] = "registered" if gstin else "unregistered"
    if "fssai_no" in data:
        updates["fssai_no"] = (data.get("fssai_no") or "").strip() or None
    if "city" in data:
        updates["city"] = (data.get("city") or "").strip() or None
    if "special_price" in data:
        updates["special_price"] = bool(data.get("special_price"))
    if "business_unit" in data:
        bu = (data.get("business_unit") or "").strip() or None
        if bu is not None and not re.fullmatch(BUSINESS_UNIT_PATTERN, bu):
            raise ValueError("Business unit must look like 'Mumbai - B2B' (city, then B2B, B2C, Agent or Key Agent)")
        updates["business_unit"] = bu
        updates["business_unit_source"] = "manual" if bu else None
    if not updates:
        raise ValueError("Nothing to update")
    res = sb.schema("sales").from_("clients").update(updates).eq("id", client_id).execute()
    if not res.data:
        raise ValueError("Client not found")
    return res.data[0]


BU_CHUNK = 200  # ids per database call: a long "in (...)" list would overrun the request address limit


def _id_chunks(ids: list):
    for i in range(0, len(ids), BU_CHUNK):
        yield ids[i:i + BU_CHUNK]


@clears_clients_cache
def bulk_update_clients_city(client_ids: list, city: str) -> int:
    sb = _sb()
    city = (city or "").strip() or None
    changed = 0
    for chunk in _id_chunks(client_ids):
        res = sb.schema("sales").from_("clients").update({"city": city}).in_("id", chunk).execute()
        changed += len(res.data) if res.data else 0
    return changed


@clears_clients_cache
def bulk_set_business_unit(client_ids: list, business_unit: str | None = None) -> int:
    """With a business unit: set it on every selected client and mark it as confirmed by a person ("manual").
    Without one: confirm what the selected clients already show, but only the ones whose unit was guessed from the
    city (`city_default`); units that came from the sales sheet or were set by hand are left alone.
    Returns how many clients were changed. Nothing else about a client is touched."""
    bu = (business_unit or "").strip() or None
    if bu is not None and not re.fullmatch(BUSINESS_UNIT_PATTERN, bu):
        raise ValueError("Business unit must look like 'Mumbai - B2B' (city, then B2B, B2C, Agent or Key Agent)")
    sb = _sb()
    changed = 0
    for i in range(0, len(client_ids), BU_CHUNK):
        chunk = client_ids[i:i + BU_CHUNK]
        q = sb.schema("sales").from_("clients")
        if bu:
            res = q.update({"business_unit": bu, "business_unit_source": "manual"}).in_("id", chunk).execute()
        else:
            res = (q.update({"business_unit_source": "manual"}).in_("id", chunk)
                   .eq("business_unit_source", "city_default").not_.is_("business_unit", "null").execute())
        changed += len(res.data) if res.data else 0
    return changed


@clears_clients_cache
def bulk_delete_clients(client_ids: list) -> dict:
    sb = _sb()
    # Check every client first, so nothing is deleted when any one of them still has orders.
    blocked_orders, blocked_samples = set(), set()
    for chunk in _id_chunks(client_ids):
        orders = sb.schema("sales").from_("orders").select("client_id").in_("client_id", chunk).execute()
        blocked_orders.update(r["client_id"] for r in (orders.data or []))
        sample = sb.schema("sales").from_("sample_orders").select("client_id").in_("client_id", chunk).execute()
        blocked_samples.update(r["client_id"] for r in (sample.data or []))
    if blocked_orders:
        raise ValueError(f"Cannot delete clients with existing orders (client IDs: {sorted(blocked_orders)})")
    if blocked_samples:
        raise ValueError(f"Cannot delete clients with existing sample orders (client IDs: {sorted(blocked_samples)})")
    deleted = 0
    for chunk in _id_chunks(client_ids):
        sb.schema("sales").from_("addresses").delete().in_("client_id", chunk).execute()
        res = sb.schema("sales").from_("clients").delete().in_("id", chunk).execute()
        deleted += len(res.data) if res.data else 0
    return {"deleted": deleted}


def update_address(address_id: int, data: dict) -> dict:
    sb = _sb()
    updates = {}
    for key in ("line1", "line2", "state", "pincode", "gstin", "address_type", "consignee_name"):
        if key in data:
            updates[key] = (data.get(key) or "").strip() or None
    # "city" here means locality precision (e.g. "Bandra West") — the real
    # `city` column stays a fixed "Mumbai", so route edits to `locality` instead.
    if "city" in data:
        updates["locality"] = (data.get("city") or "").strip() or None
    if updates.get("state"):
        updates["state_code"] = _state_code_for(updates["state"])
    if "is_default" in data:
        updates["is_default"] = bool(data["is_default"])
    if not updates:
        raise ValueError("Nothing to update")
    res = sb.schema("sales").from_("addresses").update(updates).eq("id", address_id).execute()
    if not res.data:
        raise ValueError("Address not found")
    return res.data[0]


VALID_STAFF_ROLES = {"salesperson", "accounts", "manager", "admin", *REGION_HEAD_ROLES}
VALID_REGIONS = set(REGION_HEAD_ROLES.values())


def _clean_region(value) -> str | None:
    region = (value or "").strip() or None
    if region and region not in VALID_REGIONS:
        raise ValueError(f"Invalid region: {region}")
    return region


def get_staff_role(staff_id: int) -> str | None:
    sb = _sb()
    row = sb.schema("sales").from_("users").select("role").eq("id", staff_id).limit(1).execute().data
    return row[0]["role"] if row else None


def get_staff_scope(staff_id: int) -> dict | None:
    sb = _sb()
    row = sb.schema("sales").from_("users").select("role, region").eq("id", staff_id).limit(1).execute().data
    return row[0] if row else None


def list_team(region: str | None = None) -> list:
    sb = _sb()
    q = (
        sb.schema("sales").from_("users")
        .select("id,full_name,role,email,phone,is_active,created_at,region")
        .order("full_name")
    )
    if region:
        q = q.eq("region", region)
    return q.execute().data


def create_team_member(data: dict) -> dict:
    sb = _sb()
    full_name = (data.get("full_name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    role = data.get("role") or "salesperson"
    region = _clean_region(data.get("region"))

    if not full_name:
        raise ValueError("Full name is required")
    if not email:
        raise ValueError("Email is required")
    if role not in VALID_STAFF_ROLES:
        raise ValueError("Invalid role")

    existing = sb.schema("sales").from_("users").select("id").eq("email", email).execute()
    if existing.data:
        raise ValueError(f"A staff member already exists with this email: {email}")

    row = {
        "full_name": full_name, "role": role, "email": email,
        "phone": (data.get("phone") or "").strip() or None,
        "region": region, "must_change_password": True,
    }
    res = sb.schema("sales").from_("users").insert(row).execute()
    staff = res.data[0]

    temp_password = _generate_temp_password()
    try:
        auth_res = sb.auth.admin.create_user({
            "email": email, "password": temp_password, "email_confirm": True,
            "user_metadata": {"full_name": full_name},
        })
        auth_user_id = auth_res.user.id
        sb.schema("sales").from_("users").update({"auth_user_id": auth_user_id}).eq("id", staff["id"]).execute()
        staff["temp_password"] = temp_password
    except Exception as e:
        # Don't leave a login-less staff row behind: it would block a retry
        # ("already exists") and can't have its password reset.
        try:
            sb.schema("sales").from_("users").delete().eq("id", staff["id"]).execute()
        except Exception:
            pass
        raise ValueError(f"Could not create login for {email}: {e}")
    return staff


def reset_team_member_password(staff_id: int) -> dict:
    """Admin-triggered password reset: generates a fresh one-time password,
    sets it on the linked Supabase Auth account, and forces a change on next
    login — same shape as the temp password issued at account creation."""
    sb = _sb()
    row = (
        sb.schema("sales").from_("users")
        .select("id, full_name, email, auth_user_id").eq("id", staff_id).limit(1).execute()
    )
    if not row.data:
        raise ValueError("Staff member not found")
    staff = row.data[0]
    if not staff.get("auth_user_id"):
        raise ValueError("This account has no linked login — ask them to sign up again")

    temp_password = _generate_temp_password()
    set_user_password(staff["auth_user_id"], temp_password)
    sb.schema("sales").from_("users").update({"must_change_password": True}).eq("id", staff_id).execute()
    return {"full_name": staff["full_name"], "email": staff["email"], "temp_password": temp_password}


def set_user_password(auth_user_id: str, new_password: str) -> None:
    sb = _sb()
    sb.auth.admin.update_user_by_id(auth_user_id, {"password": new_password})


def mark_password_changed(staff_id: int) -> None:
    sb = _sb()
    sb.schema("sales").from_("users").update({"must_change_password": False}).eq("id", staff_id).execute()


def update_team_member(staff_id: int, data: dict) -> dict:
    sb = _sb()
    updates = {}
    if "full_name" in data:
        full_name = (data.get("full_name") or "").strip()
        if not full_name:
            raise ValueError("Full name is required")
        updates["full_name"] = full_name
    if "phone" in data:
        updates["phone"] = (data.get("phone") or "").strip() or None
    if "role" in data:
        role = data["role"]
        if role not in VALID_STAFF_ROLES:
            raise ValueError("Invalid role")
        updates["role"] = role
    if "region" in data:
        updates["region"] = _clean_region(data.get("region"))
    if "is_active" in data:
        updates["is_active"] = bool(data["is_active"])
    if not updates:
        raise ValueError("Nothing to update")

    res = sb.schema("sales").from_("users").update(updates).eq("id", staff_id).execute()
    if not res.data:
        raise ValueError("Staff member not found")
    return res.data[0]


def delete_team_member(staff_id: int) -> dict:
    """Soft-delete a staff member by deactivating them.

    Historical orders and payment/audit records can reference sales.users, so
    physical deletes are intentionally avoided.
    """
    return update_team_member(staff_id, {"is_active": False})


def hard_delete_team_member(staff_id: int) -> dict:
    """Permanently remove a staff member who has no historical activity.

    orders/payments/clients/stock_requests/etc reference sales.users with
    ON DELETE NO ACTION, so Postgres refuses the delete for anyone with real
    history — that FK violation (23503) is caught here and turned into a
    clear error pointing back at deactivation instead.
    """
    sb = _sb()
    existing = sb.schema("sales").from_("users").select("id,full_name").eq("id", staff_id).execute().data
    if not existing:
        raise ValueError("Staff member not found")
    try:
        sb.schema("sales").from_("users").delete().eq("id", staff_id).execute()
    except APIError as e:
        if e.code == "23503":
            raise ValueError(
                "Can't permanently delete — this person has orders, payments, or other history on file. Deactivate them instead."
            )
        raise
    return existing[0]


# ── Admin: SKU stock (sourced from the production schema, no inventory
#    tracking lives in sales) ────────────────────────────────────────────────

def _stock_rows_by_sku() -> dict:
    sb = _sb()
    fg_rows = (
        sb.schema("production").from_("v_fg_stock")
        .select("product_name, unit, qty_on_hand, status")
        .execute().data
    )
    # No FK between schemas — production.v_fg_stock only has free-text
    # product_name/unit, so match against sales SKUs by (flavour, format) name.
    stock_by_key = {((r.get("product_name") or "").strip().lower(), (r.get("unit") or "").strip().lower()): r
                    for r in fg_rows}
    return {
        s["id"]: stock_by_key.get((s["flavour_name"].strip().lower(), s["pack_format_name"].strip().lower()))
        for s in ACTIVE_SKUS
    }


def list_sku_stock() -> list:
    stock_by_sku = _stock_rows_by_sku()
    out = []
    for s in ACTIVE_SKUS:
        fg = stock_by_sku.get(s["id"])
        out.append({
            "sku_id": s["id"],
            "sku_code": s["sku_code"], "flavour_name": s["flavour_name"],
            "pack_format_name": s["pack_format_name"],
            "qty_on_hand": float(fg["qty_on_hand"]) if fg else None,
            "stock_status": fg["status"] if fg else "not_tracked",
        })
    out.sort(key=lambda r: (r["flavour_name"], r["pack_format_name"]))
    return out


# ── City-wise stock (requisition + dispatch tracking) ───────────────────────
# production.v_fg_stock has no location dimension — it's one central number
# per SKU (the factory's total finished-goods stock, shown above). City-wise
# numbers are built here instead: an admin or regional head requests stock
# for their city, an admin approves it (editing quantities to match actual
# factory availability), and approved quantities are the "sent to city" side
# of the ledger. The "used" side comes from order_lines on orders that have
# reached invoiced/delivered status.
STOCK_REQUEST_CITIES = list(REGION_HEAD_ROLES.values())
_CITY_USED_ORDER_STATUSES = BILLABLE


def city_for_stock_request(place: str) -> str:
    city = city_for_place(place) if place else None
    return city if city in STOCK_REQUEST_CITIES else "Rest of India"


def create_stock_request(city: str, lines: list, requested_by: int, notes: str = None) -> dict:
    if city not in STOCK_REQUEST_CITIES:
        raise ValueError(f"Unknown city: {city}")
    try:
        clean_lines = [{"sku_id": int(l["sku_id"]), "quantity": float(l.get("quantity") or 0)}
                       for l in lines if float(l.get("quantity") or 0) > 0]
    except (KeyError, TypeError, ValueError):
        raise ValueError("Invalid stock request line")
    if not clean_lines:
        raise ValueError("At least one SKU line with a positive quantity is required")
    sb = _sb()
    req_res = (
        sb.schema("sales").from_("stock_requests")
        .insert({"city": city, "requested_by": requested_by, "notes": (notes or "").strip() or None})
        .execute()
    )
    request_id = req_res.data[0]["id"]
    line_rows = [{"request_id": request_id, "sku_id": l["sku_id"], "requested_qty": l["quantity"]}
                 for l in clean_lines]
    sb.schema("sales").from_("stock_request_lines").insert(line_rows).execute()
    return {"id": request_id, "city": city, "status": "pending"}


def list_stock_requests(city: str = None, status: str = None) -> list:
    sb = _sb()
    q = (
        sb.schema("sales").from_("stock_requests")
        .select("id, city, status, notes, created_at, approved_at, requested_by, approved_by")
        .order("created_at", desc=True)
    )
    if city:
        q = q.eq("city", city)
    if status:
        q = q.eq("status", status)
    requests = q.execute().data
    if not requests:
        return []

    request_ids = [r["id"] for r in requests]
    lines = (
        sb.schema("sales").from_("stock_request_lines")
        .select("id, request_id, sku_id, requested_qty, approved_qty")
        .in_("request_id", request_ids).execute().data
    )
    sku_by_id = {s["id"]: s for s in ACTIVE_SKUS}
    lines_by_request = {}
    for l in lines:
        sku = sku_by_id.get(l["sku_id"], {})
        lines_by_request.setdefault(l["request_id"], []).append({
            "id": l["id"], "sku_id": l["sku_id"],
            "flavour_name": sku.get("flavour_name", "—"),
            "pack_format_name": sku.get("pack_format_name", "—"),
            "sku_code": sku.get("sku_code", "—"),
            "requested_qty": float(l["requested_qty"]),
            "approved_qty": float(l["approved_qty"]) if l.get("approved_qty") is not None else None,
        })

    user_ids = {r["requested_by"] for r in requests if r.get("requested_by")}
    user_ids |= {r["approved_by"] for r in requests if r.get("approved_by")}
    users = {u["id"]: u["full_name"] for u in (
        sb.schema("sales").from_("users").select("id,full_name").in_("id", list(user_ids)).execute().data
        if user_ids else [])}

    out = []
    for r in requests:
        out.append({
            "id": r["id"], "city": r["city"], "status": r["status"], "notes": r.get("notes"),
            "created_at": r["created_at"], "approved_at": r.get("approved_at"),
            "requested_by_name": users.get(r.get("requested_by"), "—"),
            "approved_by_name": users.get(r["approved_by"]) if r.get("approved_by") else None,
            "lines": lines_by_request.get(r["id"], []),
        })
    return out


def approve_stock_request(request_id: int, line_approvals: dict, approved_by: int) -> dict:
    """line_approvals: {line_id: approved_qty} — any line not present defaults
    to its requested_qty (admin only needs to touch lines that actually
    differ from what was asked for)."""
    sb = _sb()
    req = sb.schema("sales").from_("stock_requests").select("id,status").eq("id", request_id).limit(1).execute()
    if not req.data:
        raise ValueError("Stock request not found")
    if req.data[0]["status"] != "pending":
        raise ValueError(f"Request is already {req.data[0]['status']}")

    lines = (
        sb.schema("sales").from_("stock_request_lines")
        .select("id, requested_qty").eq("request_id", request_id).execute().data
    )
    overrides = {int(k): float(v) for k, v in (line_approvals or {}).items()}
    if any(not v >= 0 for v in overrides.values()):
        raise ValueError("Approved quantity must not be negative")
    for l in lines:
        approved_qty = overrides.get(l["id"], float(l["requested_qty"]))
        sb.schema("sales").from_("stock_request_lines").update({"approved_qty": approved_qty}).eq("id", l["id"]).execute()

    res = (
        sb.schema("sales").from_("stock_requests")
        .update({"status": "approved", "approved_by": approved_by,
                  "approved_at": datetime.now(timezone.utc).isoformat()})
        .eq("id", request_id).execute()
    )
    return res.data[0]


def reject_stock_request(request_id: int, rejected_by: int) -> dict:
    sb = _sb()
    req = sb.schema("sales").from_("stock_requests").select("id,status").eq("id", request_id).limit(1).execute()
    if not req.data:
        raise ValueError("Stock request not found")
    if req.data[0]["status"] != "pending":
        raise ValueError(f"Request is already {req.data[0]['status']}")
    res = (
        sb.schema("sales").from_("stock_requests")
        .update({"status": "rejected", "approved_by": rejected_by,
                  "approved_at": datetime.now(timezone.utc).isoformat()})
        .eq("id", request_id).execute()
    )
    return res.data[0]


def city_stock_summary() -> list:
    """One row per (city, SKU) that has ever been dispatched or used, with
    dispatched (approved stock-request qty), used (invoiced/delivered order
    qty), and available (dispatched - used)."""
    sb = _sb()
    approved = (
        sb.schema("sales").from_("stock_requests")
        .select("city, stock_request_lines(sku_id, approved_qty)")
        .eq("status", "approved").execute().data
    )
    dispatched = {}
    for r in approved:
        city = r["city"]
        for l in (r.get("stock_request_lines") or []):
            if l.get("approved_qty") is None:
                continue
            key = (city, l["sku_id"])
            dispatched[key] = dispatched.get(key, 0.0) + float(l["approved_qty"])

    # Excludes historical_import orders even once approved/invoiced — they're
    # backdated records of stock already consumed in the past, not new demand
    # against today's physical stock, so they must never subtract from it here.
    orders = _fetch_all_pages(lambda start, end: (
        sb.schema("sales").from_("orders").select("id, client_id, shipping_address_id")
        .in_("status", list(_CITY_USED_ORDER_STATUSES))
        .neq("source", "historical_import").order("id").range(start, end)
    ))
    used = {}
    if orders:
        addr_ids = list({o["shipping_address_id"] for o in orders if o.get("shipping_address_id")})
        addrs = {a["id"]: a for a in (
            sb.schema("sales").from_("addresses").select("id,city,locality").in_("id", addr_ids).execute().data
            if addr_ids else [])}
        _stk_orphans = list({o["client_id"] for o in orders
                             if o.get("client_id") and not o.get("shipping_address_id")})
        _stk_fallback = {}
        if _stk_orphans:
            for a in (sb.schema("sales").from_("addresses")
                      .select("client_id,city,locality,is_default")
                      .in_("client_id", _stk_orphans)
                      .order("is_default", desc=True).order("id")
                      .execute().data):
                _stk_fallback.setdefault(a["client_id"], a)
        orders_by_id = {o["id"]: o for o in orders}
        order_ids = list(orders_by_id.keys())
        CHUNK = 600
        lines = []
        for i in range(0, len(order_ids), CHUNK):
            chunk_ids = order_ids[i:i + CHUNK]

            def build_lines_query(start, end, chunk_ids=chunk_ids):
                return (
                    sb.schema("sales").from_("order_lines").select("order_id, sku_id, quantity")
                    .in_("status", ["active", "delivered"]).in_("order_id", chunk_ids).order("id").range(start, end)
                )

            lines.extend(_fetch_all_pages(build_lines_query))
        for l in lines:
            o = orders_by_id.get(l["order_id"])
            if not o:
                continue
            addr = addrs.get(o.get("shipping_address_id")) or _stk_fallback.get(o.get("client_id")) or {}
            place = address_place(addr)
            city = city_for_stock_request(place)
            key = (city, l["sku_id"])
            used[key] = used.get(key, 0.0) + float(l["quantity"])

    sku_by_id = {s["id"]: s for s in ACTIVE_SKUS}
    out = []
    for city, sku_id in set(dispatched) | set(used):
        sku = sku_by_id.get(sku_id)
        if not sku:
            continue
        d = dispatched.get((city, sku_id), 0.0)
        u = used.get((city, sku_id), 0.0)
        out.append({
            "city": city, "sku_id": sku_id, "sku_code": sku["sku_code"],
            "flavour_name": sku["flavour_name"], "pack_format_name": sku["pack_format_name"],
            "dispatched": d, "used": u, "available": d - u,
        })
    out.sort(key=lambda r: (r["city"], r["flavour_name"], r["pack_format_name"]))
    return out


def check_stock_for_order(lines: list) -> dict:
    stock_by_sku = _stock_rows_by_sku()
    items = []
    merged = {}
    for line in lines:
        key = int(line["sku_id"])
        if key in merged:
            merged[key]["quantity"] = float(merged[key].get("quantity") or 0) + float(line.get("quantity") or 0)
        else:
            merged[key] = dict(line)
    for line in merged.values():
        sku_id = int(line["sku_id"])
        requested = float(line.get("quantity") or 0)
        stock = stock_by_sku.get(sku_id)
        qty_on_hand = float(stock["qty_on_hand"]) if stock and stock.get("qty_on_hand") is not None else None
        available = qty_on_hand is not None and qty_on_hand >= requested
        items.append({
            "sku_id": sku_id,
            "sku_code": line.get("sku_code"),
            "flavour_name": line.get("flavour_name"),
            "format_name": line.get("format_name"),
            "quantity": requested,
            "qty_on_hand": qty_on_hand,
            "stock_status": stock.get("status") if stock else "not_tracked",
            "available": available,
            "reason": "" if available else "Insufficient stock",
        })
    available_items = [i for i in items if i["available"]]
    unavailable_items = [i for i in items if not i["available"]]
    if not items or not unavailable_items:
        status = "available"
    elif not available_items:
        status = "unavailable"
    else:
        status = "partial"
    return {"status": status, "items": items, "available": available_items, "unavailable": unavailable_items}


# ── Admin: flavour + SKU pricing management ─────────────────────────────────

_SKU_CODE_FORMAT_TAGS = {1: "4L", 2: "12SQ", 3: "Samp", 4: "Extra", 5: "B2BAD", 6: "500ML", 9: "150ML"}


def list_pack_formats() -> list:
    sb = _sb()
    return (
        sb.schema("sales").from_("pack_formats").select("id,name")
        .eq("status", "active").order("id").execute().data
    )


def _current_prices_by_sku() -> dict:
    """One batched query for every SKU's currently-effective price per region.
    Returns {sku_id: {"default": 480, "mumbai": 500, ...}}."""
    sb = _sb()
    today = _today_ist().isoformat()
    rows = (
        sb.schema("sales").from_("sku_prices").select("sku_id,price,region,effective_from")
        .lte("effective_from", today)
        .or_(f"effective_to.is.null,effective_to.gte.{today}")
        .order("effective_from", desc=True)
        .execute().data
    )
    out: dict[int, dict] = {}
    for r in rows:
        sku_map = out.setdefault(r["sku_id"], {})
        region = r.get("region") or "default"
        sku_map.setdefault(region, float(r["price"]))
    return out


def list_flavours_admin() -> list:
    sb = _sb()
    flavours = sb.schema("sales").from_("flavours").select("id,name,status").order("name").execute().data
    skus = (
        sb.schema("sales").from_("skus")
        .select("id,sku_code,flavour_id,pack_format_id,status,hsn_code,gst_rate,pack_formats(name)")
        .execute().data
    )
    prices = _current_prices_by_sku()
    by_flavour = {}
    for s in skus:
        sku_prices = prices.get(s["id"], {})
        mock_price = MOCK_PRICES.get(s["pack_format_id"], 0.0)
        fallback_price = sku_prices.get("default", sku_prices.get("roi", mock_price))
        region_prices = {r: sku_prices.get(r, "") for r in PRICE_REGIONS}
        # What a customer in each region actually pays right now, following the
        # same region -> default -> roi -> flat-fallback chain get_sku_prices()
        # uses at order time. Lets the UI show "inherited" prices as real
        # numbers instead of implying every blank region shares one flat price.
        effective_prices = {r: sku_prices.get(r, fallback_price) for r in PRICE_REGIONS}
        by_flavour.setdefault(s["flavour_id"], []).append({
            "id": s["id"], "sku_code": s["sku_code"],
            "pack_format_id": s["pack_format_id"],
            "pack_format_name": s["pack_formats"]["name"] if s.get("pack_formats") else "",
            "status": s["status"],
            "price": fallback_price,
            "region_prices": region_prices,
            "effective_prices": effective_prices,
            "hsn_code": s.get("hsn_code") or "",
            "gst_rate": float(s["gst_rate"]) if s.get("gst_rate") is not None else 5.0,
        })
    return [{
        "id": f["id"], "name": f["name"], "status": f["status"],
        "skus": by_flavour.get(f["id"], []),
    } for f in flavours]


def create_flavour(name: str, pack_format_ids: list, created_by: int) -> dict:
    sb = _sb()
    name = (name or "").strip()
    if not name:
        raise ValueError("Flavour name is required")
    if not pack_format_ids:
        raise ValueError("Select at least one pack format")

    existing = sb.schema("sales").from_("flavours").select("id").ilike("name", name).execute()
    if existing.data:
        raise ValueError(f"A flavour already exists with this name: {name}")

    fres = sb.schema("sales").from_("flavours").insert({"name": name}).execute()
    flavour_id = fres.data[0]["id"]

    sku_rows = [_new_sku_row(flavour_id, name, pfid) for pfid in pack_format_ids]
    sb.schema("sales").from_("skus").insert(sku_rows).execute()

    return {"id": flavour_id, "name": name}


_DEFAULT_HSN_CODE = "21050000"  # Ice cream and other edible ice


def _new_sku_row(flavour_id: int, flavour_name: str, pack_format_id: int) -> dict:
    prefix = "".join(ch for ch in flavour_name.upper() if ch.isalpha())[:3] or "SKU"
    tag = _SKU_CODE_FORMAT_TAGS.get(pack_format_id, str(pack_format_id))
    return {
        "flavour_id": flavour_id, "pack_format_id": pack_format_id,
        "sku_code": f"{prefix}-{tag}-{flavour_id}", "hsn_code": _DEFAULT_HSN_CODE,
    }


def update_flavour(flavour_id: int, data: dict) -> dict:
    sb = _sb()
    updates = {}
    if "name" in data:
        name = (data["name"] or "").strip()
        if not name:
            raise ValueError("Flavour name is required")
        updates["name"] = name
    if "status" in data:
        if data["status"] not in ("active", "inactive", "discontinued"):
            raise ValueError("Invalid status")
        updates["status"] = data["status"]
    if not updates:
        raise ValueError("Nothing to update")

    res = sb.schema("sales").from_("flavours").update(updates).eq("id", flavour_id).execute()
    if not res.data:
        raise ValueError("Flavour not found")
    return res.data[0]


def set_sku_price(sku_id: int, price: float, set_by: int, region: str = "default") -> dict:
    if not price >= 0 or price == float("inf"):
        raise ValueError("Price must be a non-negative number")
    if region not in ("default", *PRICE_REGIONS):
        raise ValueError("Invalid pricing region")
    sb = _sb()
    today = _today_ist().isoformat()
    yesterday = (_today_ist() - timedelta(days=1)).isoformat()
    sb.schema("sales").from_("sku_prices").update({"effective_to": yesterday}) \
        .eq("sku_id", sku_id).eq("region", region).is_("effective_to", "null").execute()
    row = {
        "sku_id": sku_id, "price": price, "currency": "INR",
        "effective_from": today, "created_by": set_by, "region": region,
    }
    res = sb.schema("sales").from_("sku_prices").insert(row).execute()
    return res.data[0]


def add_sku_to_flavour(flavour_id: int, pack_format_id: int) -> dict:
    sb = _sb()
    flavour = sb.schema("sales").from_("flavours").select("id,name").eq("id", flavour_id).limit(1).execute()
    if not flavour.data:
        raise ValueError("Flavour not found")

    existing = (
        sb.schema("sales").from_("skus").select("id,status")
        .eq("flavour_id", flavour_id).eq("pack_format_id", pack_format_id).execute()
    )
    if existing.data:
        raise ValueError("This flavour already has a SKU for that pack format — reactivate it instead of adding a new one")

    row = _new_sku_row(flavour_id, flavour.data[0]["name"], pack_format_id)
    res = sb.schema("sales").from_("skus").insert(row).execute()
    return res.data[0]


def set_sku_status(sku_id: int, status: str) -> dict:
    if status not in ("active", "inactive", "discontinued"):
        raise ValueError("Invalid status")
    sb = _sb()
    res = sb.schema("sales").from_("skus").update({"status": status}).eq("id", sku_id).execute()
    if not res.data:
        raise ValueError("SKU not found")
    return res.data[0]


def delete_flavours(flavour_ids: list[int]) -> int:
    if not flavour_ids:
        raise ValueError("No flavour IDs provided")
    sb = _sb()
    sb.schema("sales").from_("skus").update({"status": "discontinued"}).in_("flavour_id", flavour_ids).execute()
    res = sb.schema("sales").from_("flavours").update({"status": "discontinued"}).in_("id", flavour_ids).execute()
    return len(res.data)




# ── Credit notes ────────────────────────────────────────────────────────────
# A post-invoice discount is settled with a credit note: a numbered document that
# references the original invoice and reduces what the client owes. It is a
# commercial (financial) credit note — it does NOT reverse GST, so the invoice's
# taxable value and tax stay as invoiced and the credit is the discount amount only.
CREDIT_NOTE_DEFAULT_PCT = 10.0
TALLY_DISCOUNT_LEDGER = "Discount Allowed"


def _rpc_message(e: Exception) -> str:
    return str(getattr(e, "message", None) or e)


def credit_totals_by_order(order_ids: list | None = None) -> dict:
    """{order_id: total of issued (not cancelled) credit notes}. None = every order."""
    sb = _sb()
    out: dict = {}
    chunks = [None] if order_ids is None else [order_ids[i:i + 600] for i in range(0, len(order_ids), 600)]
    for chunk in chunks:
        def build(start, end, chunk=chunk):
            q = sb.schema("sales").from_("credit_notes").select("order_id, amount").eq("status", "issued").order("id")
            if chunk is not None:
                q = q.in_("order_id", chunk)
            return q.range(start, end)
        for r in _fetch_all_pages(build):
            if r["order_id"] is None:      # scheme credit notes belong to an outlet, not an invoice
                continue
            out[r["order_id"]] = out.get(r["order_id"], 0.0) + float(r["amount"])
    return out


def scheme_credit_by_client(client_ids: list | None = None) -> dict:
    """{client_id: total of issued scheme credit notes}. These reduce what the outlet owes overall,
    netted against its next invoices (no cash is paid out)."""
    sb = _sb()
    out: dict = {}
    for r in _fetch_all_pages(lambda a, b: (sb.schema("sales").from_("credit_notes").select("client_id, amount")
                                            .eq("status", "issued").eq("cn_type", "scheme").order("id").range(a, b))):
        if client_ids is None or r["client_id"] in client_ids:
            out[r["client_id"]] = out.get(r["client_id"], 0.0) + float(r["amount"])
    return out


def list_credit_notes(order_id: int) -> list:
    rows = (_sb().schema("sales").from_("credit_notes")
            .select("id, cn_no, order_id, base_amount, discount_pct, amount, reason, status, created_at, cancelled_at, cancel_reason")
            .eq("order_id", order_id).order("id").execute().data)
    return [{**r, "amount": float(r["amount"]), "base_amount": float(r["base_amount"]),
             "discount_pct": float(r["discount_pct"]) if r.get("discount_pct") is not None else None} for r in rows]


def issue_credit_note(order_id: int, reason: str, user_id: int, role: str | None = None,
                      pct: float | None = None, amount: float | None = None) -> dict:
    """Issue a credit note against an invoiced order, by percentage (of the invoice's
    taxable value) or by a fixed amount. The database function re-checks the cap under a row
    lock, so two people cannot together credit more than the invoice."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("A reason is required for a credit note")
    if (pct is None) == (amount is None):
        raise ValueError("Give either a percentage or an amount, not both")
    sb = _sb()
    res = (sb.schema("sales").from_("orders").select("id, order_no, total_amount, status, shipping_address_id")
           .eq("id", order_id).limit(1).execute())
    if not res.data:
        raise ValueError("Order not found")
    order = res.data[0]
    _require_order_in_region(sb, order, role, "issue a credit note for this order")
    if order["status"] not in BILLABLE:
        raise ValueError("Credit notes can only be issued against an approved or completed order")
    base = Decimal(str(order["total_amount"]))
    cent = Decimal("0.01")
    if pct is not None:
        pct_d = Decimal(str(pct))
        if not (Decimal("0") < pct_d <= Decimal("100")):
            raise ValueError("Percentage must be above 0 and at most 100")
        amt = (base * pct_d / 100).quantize(cent, rounding=ROUND_HALF_UP)
    else:
        amt = Decimal(str(amount)).quantize(cent, rounding=ROUND_HALF_UP)
        pct_d = (amt / base * 100).quantize(Decimal("0.001")) if base > 0 else None
    if amt <= 0:
        raise ValueError("Credit note amount must be positive")
    try:
        row = sb.schema("sales").rpc("issue_credit_note", {
            "p_order_id": order_id, "p_amount": str(amt), "p_pct": str(pct_d) if pct_d is not None else None,
            "p_reason": reason, "p_user": user_id, "p_fy": _financial_year(_today_ist()),
        }).execute().data
    except Exception as e:
        raise ValueError(_rpc_message(e))
    row = row[0] if isinstance(row, list) else row
    return {**row, "amount": float(row["amount"]), "order_no": order["order_no"]}


def cancel_credit_note(cn_id: int, reason: str, user_id: int) -> dict:
    """Cancel (never delete) a credit note so the numbering series stays gapless."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("A reason is required to cancel a credit note")
    res = (_sb().schema("sales").from_("credit_notes")
           .update({"status": "cancelled", "cancelled_by": user_id,
                    "cancelled_at": datetime.now(timezone.utc).isoformat(), "cancel_reason": reason})
           .eq("id", cn_id).eq("status", "issued").execute())
    if not res.data:
        raise ValueError("Credit note not found or already cancelled")
    return res.data[0]


def list_tally_credit_notes(from_date: str | None = None, to_date: str | None = None) -> list:
    """Credit notes for the Tally sync (same pull model as list_tally_sales). Cancelled notes
    are included with status "cancelled" so the consumer can reverse a voucher it already
    imported. Each is a Credit Note voucher: party, original invoice, discount ledger, amount."""
    sb = _sb()

    def build(start, end):
        q = (sb.schema("sales").from_("credit_notes")
             .select("id, cn_no, cn_type, scheme_month, amount, discount_pct, reason, status, created_at, "
                     "orders:orders!credit_notes_order_id_fkey(order_no, created_at, billing_address_id), clients(business_name, gstin)")
             .order("created_at").order("id"))
        if from_date:
            q = q.gte("created_at", _ist_day_start(from_date))
        if to_date:
            q = q.lt("created_at", _ist_day_start(to_date))
        return q.range(start, end)

    rows = _fetch_all_pages(build)
    addr_ids = list({(r.get("orders") or {}).get("billing_address_id") for r in rows} - {None})
    addrs = {a["id"]: a for a in (sb.schema("sales").from_("addresses").select("id, gstin")
                                  .in_("id", addr_ids).execute().data if addr_ids else [])}
    out = []
    for r in rows:
        o = r.get("orders") or {}
        c = r.get("clients") or {}
        scheme = r.get("cn_type") == "scheme"
        row = {
            "creditNoteNo": r["cn_no"],
            "creditNoteDate": _ist_date_str(r["created_at"]),
            "partyName": c.get("business_name", ""),
            "partyGstin": (addrs.get(o.get("billing_address_id")) or {}).get("gstin") or c.get("gstin") or "",
            "originalInvoiceNo": o.get("order_no", ""),
            "originalInvoiceDate": _ist_date_str(o["created_at"]) if o.get("created_at") else "",
            "ledger": TALLY_DISCOUNT_LEDGER,
            "amount": float(r["amount"]),
            "discountPct": float(r["discount_pct"]) if r.get("discount_pct") is not None else None,
            "narration": (r["reason"] if scheme else f"Discount on invoice {o.get('order_no', '')} - {r['reason']}"),
            "gstAdjustment": False,
            "status": r["status"],
        }
        if scheme:      # a month's discount, not tied to one invoice: Tally adjusts it against the party's account
            row["creditNoteType"] = "scheme"
            row["schemeMonth"] = str(r["scheme_month"])[:7] if r.get("scheme_month") else ""
        out.append(row)
    return out


def credit_note_context(order_id: int) -> dict:
    """What the credit-note dialog needs: the invoice's taxable value, what is already credited,
    and the standard percentage."""
    res = (_sb().schema("sales").from_("orders").select("total_amount").eq("id", order_id).limit(1).execute().data)
    if not res:
        raise ValueError("Order not found")
    base = float(res[0]["total_amount"])
    credited = round(credit_totals_by_order([order_id]).get(order_id, 0.0), 2)
    return {"base_amount": base, "credited": credited, "remaining": round(base - credited, 2),
            "default_pct": CREDIT_NOTE_DEFAULT_PCT}


def list_credit_notes_all(from_date: str | None = None, to_date: str | None = None,
                          status: str | None = None, client_q: str | None = None, bu: str | None = None) -> dict:
    """Every credit note with its order, client and who issued it, newest first, plus totals.
    to_date is inclusive (the Tally feed's is exclusive)."""
    sb = _sb()
    end = None
    if to_date:
        end = (date.fromisoformat(to_date.strip()) + timedelta(days=1)).isoformat()

    def build(start, stop):
        q = (sb.schema("sales").from_("credit_notes")
             .select("id, cn_no, order_id, cn_type, scheme_month, discount_pct, amount, reason, status, created_at, cancelled_at, cancel_reason, "
                     "orders:orders!credit_notes_order_id_fkey(order_no, created_at), clients(business_name, city), "
                     "issuer:users!credit_notes_created_by_fkey(full_name)")
             .order("created_at", desc=True).order("id", desc=True))
        if from_date:
            q = q.gte("created_at", _ist_day_start(from_date))
        if end:
            q = q.lt("created_at", _ist_day_start(end))
        if status in ("issued", "cancelled"):
            q = q.eq("status", status)
        return q.range(start, stop)

    needle = (client_q or "").strip().lower()
    notes = []
    for r in _fetch_all_pages(build):
        o, c = r.get("orders") or {}, r.get("clients") or {}
        row = {
            "id": r["id"], "cn_no": r["cn_no"], "order_id": r["order_id"], "order_no": o.get("order_no", ""),
            "cn_type": r.get("cn_type") or "correction", "scheme_month": r.get("scheme_month"),
            "invoice_date": o.get("created_at"), "client_name": c.get("business_name", ""), "city": c.get("city") or "",
            "discount_pct": float(r["discount_pct"]) if r.get("discount_pct") is not None else None,
            "amount": float(r["amount"]), "reason": r["reason"], "status": r["status"],
            "created_at": r["created_at"], "cancel_reason": r.get("cancel_reason"),
            "issued_by": (r.get("issuer") or {}).get("full_name", ""),
        }
        if needle and needle not in f"{row['client_name']} {row['order_no']} {row['cn_no']} {row['reason']}".lower():
            continue
        if not city_in_bu(row["city"], bu):
            continue
        notes.append(row)
    issued = [n for n in notes if n["status"] == "issued"]
    return {"notes": notes, "totals": {
        "count": len(notes), "issued_count": len(issued), "cancelled_count": len(notes) - len(issued),
        "issued_amount": round(sum(n["amount"] for n in issued), 2)}}


def credit_note_summary() -> dict:
    """{order_id: {"count": n, "total": amount}} over issued credit notes, for the order-list marker."""
    sb = _sb()
    out: dict = {}
    for r in _fetch_all_pages(lambda a, b: (sb.schema("sales").from_("credit_notes").select("order_id, amount")
                                            .eq("status", "issued").order("id").range(a, b))):
        if r["order_id"] is None:
            continue
        e = out.setdefault(r["order_id"], {"count": 0, "total": 0.0})
        e["count"] += 1
        e["total"] = round(e["total"] + float(r["amount"]), 2)
    return out
