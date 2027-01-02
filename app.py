import hmac
import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache, wraps
from flask import Flask, render_template, request, jsonify, session, redirect, url_for, send_file

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from parser import parse_order_text
from audit import log_audit, client_ip
import payments_ledger
from order_engine import (
    _today_ist, BUSINESS_UNIT_CITIES, BUSINESS_UNIT_TYPES,
    search_clients, get_client_addresses, addr_label, create_order, IGST_ENABLED,
    register_client, create_address, get_staff_by_email,
    list_dashboard_orders, mark_payment_received, list_team, create_team_member,
    update_team_member, delete_team_member, hard_delete_team_member, REGION_HEAD_ROLES, ROLE_LABELS,
    set_user_password, mark_password_changed, get_staff_scope, reset_team_member_password,
    approve_order, reject_order, list_clients, client_dues, client_due_detail,
    list_sku_stock, list_flavours_admin, create_flavour, update_flavour,
    set_sku_price, list_pack_formats, add_sku_to_flavour, set_sku_status, delete_flavours,
    update_client, update_address, delete_client, bulk_update_clients_city, bulk_delete_clients,
    get_order_lines, mark_order_completed, flavour_sales_summary,
    fetch_report_order_lines, fetch_report_order_shipping, fetch_payment_summaries, fetch_tally_party_details,
    get_sku_price, price_region_for_city,
    check_pending_orders, todays_orders_for_client, get_todays_order_for_edit, edit_todays_order, cancel_order, should_auto_hold, put_on_hold, release_hold,
    get_order_detail, update_order,
    check_stock_for_order, mis_daily_sales, mis_weekly_sales, mis_monthly_sales,
    STOCK_REQUEST_CITIES, create_stock_request, list_stock_requests,
    approve_stock_request, reject_stock_request, city_stock_summary,
    list_tally_sales,
    create_sample_order, list_sample_orders, get_sample_order_lines,
    fetch_sample_report_order_lines,
)
# invoicing/reports pull in reportlab, Pillow and openpyxl — heavy C-extension
# imports that only the invoice-download and Excel-export routes need. Kept as
# local imports inside those routes (below) instead of module-level so every
# other request (login, dashboard, orders...) isn't paying that import cost
# on cold serverless starts.

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY")
if not app.secret_key:
    raise RuntimeError("SECRET_KEY environment variable must be set to a persistent value")

app.config["SESSION_COOKIE_SECURE"] = True
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# Absolute login lifetime: one working day plus margin. The cookie expires after this long AND
# the server rejects sessions older than this even if the cookie is somehow still presented.
SESSION_MAX_HOURS = 18
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=SESSION_MAX_HOURS)

PUBLIC_ENDPOINTS = {"login", "static", "healthz"}
PASSWORD_CHANGE_ENDPOINTS = {"login", "static", "change_password", "logout"}
ADMIN_ROLE = "admin"  # unified role: full access, add clients, approve/reject orders for invoicing
# Admin sees everything; regional heads see their region's orders/team, not just their own.
# Sales Admin ("manager" in the database): sees every region like an admin, but changes nothing. The check in
# require_login below refuses every request that is not a read, so no route can be missed.
VIEW_ONLY_ROLES = {"manager"}
BROAD_VIEW_ROLES = {ADMIN_ROLE, *VIEW_ONLY_ROLES, *REGION_HEAD_ROLES}
VIEW_ONLY_MESSAGE = "Your Sales Admin account is view-only: you can look at everything but not change anything."
# Only these roles may add, edit, move or delete clients and their addresses (regional heads can view them).
# An accountant otherwise sees what a sales team member sees.
CLIENT_MANAGER_ROLES = {ADMIN_ROLE, "accounts"}
ROLE_LABELS_JSON = json.dumps(ROLE_LABELS)

# External machine-to-machine integrations (Tally sync) can't hold a browser
# session cookie, so they authenticate with a static key instead — checked by
# tally_api_key_required below, not by the session-cookie gate every other
# /api/ route goes through.
TALLY_API_KEY = os.environ.get("TALLY_API_KEY")
TALLY_ENDPOINTS = {"api_tally_sales", "api_tally_credit_notes", "api_tally_vouchers", "api_tally_receipts", "api_tally_heartbeat", "api_cron_tally_batch"}
CRON_SECRET = os.environ.get("CRON_SECRET")
# Who may use the Tally panel: admin and accountant work with it, the view-only Sales Admin can look.
TALLY_WRITE_ROLES = {ADMIN_ROLE, "accounts"}
TALLY_VIEW_ROLES = {*TALLY_WRITE_ROLES, *VIEW_ONLY_ROLES}
ACCOUNTANT_ROLE = "accounts"
# The Accountant works across every city: sees all orders, the Payments tab and credit notes, records receipts and issues
# credit notes. It never approves, edits or cancels orders, confirms a receipt, runs the scheme or touches prices and staff.
FINANCE_ROLES = {*BROAD_VIEW_ROLES, ACCOUNTANT_ROLE}      # payments ledger, dues, credit notes (read), invoice PDFs
ORDER_EDIT_ROLES = {ADMIN_ROLE, ACCOUNTANT_ROLE}            # open and edit an order (lines, payment mode, notes, discount)
CREDIT_NOTE_ROLES = {ADMIN_ROLE, ACCOUNTANT_ROLE}          # issue credit notes, list and export them all


@lru_cache(maxsize=1)
def _auth_client():
    from supabase import create_client
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_ANON_KEY") or os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise RuntimeError("Supabase auth not configured — set SUPABASE_URL and SUPABASE_ANON_KEY")
    return create_client(url, key)


# Role/region/active flag are cached in the cookie session, so re-read
# the staff row every few minutes: a deactivated or demoted user must lose
# access promptly, not when their cookie expires.
SESSION_REVALIDATE_SECONDS = 300


def _session_still_valid() -> bool:
    now = time.time()
    # Absolute expiry (not sliding): sessions without login_at (issued before this check
    # existed) count as expired, so everyone signs in once after deploy.
    if now - session.get("login_at", 0) > SESSION_MAX_HOURS * 3600:
        return False
    if now - session.get("revalidated_at", 0) < SESSION_REVALIDATE_SECONDS:
        return True
    try:
        staff = get_staff_by_email(session.get("user_email") or "")
    except Exception:
        # Transient DB/network error: don't log everyone out; retry next request.
        return True
    if not staff or not staff.get("is_active") or staff.get("id") != session.get("user_id"):
        return False
    session["role"] = staff["role"]
    session["region"] = staff.get("region") or ""
    session["full_name"] = staff["full_name"]
    session["revalidated_at"] = now
    return True


@app.before_request
def require_login():
    if request.endpoint in PUBLIC_ENDPOINTS or request.endpoint in TALLY_ENDPOINTS or request.path.startswith("/static/"):
        return
    if not session.get("user_id") or not _session_still_valid():
        session.clear()
        if request.path.startswith("/api/"):
            return jsonify({"error": "unauthorized"}), 401
        return redirect(url_for("login"))
    if session.get("must_change_password") and request.endpoint not in PASSWORD_CHANGE_ENDPOINTS:
        if request.path.startswith("/api/"):
            return jsonify({"error": "password_change_required"}), 403
        return redirect(url_for("change_password"))
    if (session.get("role") in VIEW_ONLY_ROLES and request.method not in ("GET", "HEAD", "OPTIONS")
            and request.endpoint not in PASSWORD_CHANGE_ENDPOINTS):
        return jsonify({"ok": False, "error": VIEW_ONLY_MESSAGE, "view_only": True}), 403


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("role") not in BROAD_VIEW_ROLES:
            return jsonify({"ok": False, "error": "Admin access required"}), 403
        return view(*args, **kwargs)
    return wrapped


def broad_view_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("role") not in BROAD_VIEW_ROLES:
            return jsonify({"error": "forbidden"}), 403
        return view(*args, **kwargs)
    return wrapped


def finance_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("role") not in FINANCE_ROLES:
            return jsonify({"error": "forbidden"}), 403
        return view(*args, **kwargs)
    return wrapped


def order_fixer_required(view):
    """Fixing an order (opening it and saving changes): admin and accountant."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("role") not in ORDER_EDIT_ROLES:
            return jsonify({"ok": False, "error": "Only an admin or an accountant can edit an order"}), 403
        return view(*args, **kwargs)
    return wrapped


def _data_role():
    """The role the order queries see. An accountant reads every city like the admin; their own role still decides what they may do."""
    role = session.get("role")
    return ADMIN_ROLE if role == ACCOUNTANT_ROLE else role


def client_manager_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("role") not in CLIENT_MANAGER_ROLES:
            return jsonify({"ok": False, "error": "Only an admin or an accountant can change clients"}), 403
        return view(*args, **kwargs)
    return wrapped


def strict_admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("role") != ADMIN_ROLE:
            return jsonify({"ok": False, "error": "Admin access required"}), 403
        return view(*args, **kwargs)
    return wrapped


def _forbid_team_change(target_id=None, body=None):
    """Regional heads share the team-management endpoints but may only manage
    salespeople in their own region. Without this a head could mint admins,
    reset another region head's password (the response returns the new
    temporary password) and log in as them, or promote anyone to a head role.
    A head may still edit their own account as long as role/region stay put.
    Mutates `body` to default a new member's region to the head's region."""
    role = session.get("role")
    if role == ADMIN_ROLE:
        return None
    own_region = REGION_HEAD_ROLES.get(role)
    if not own_region:
        return jsonify({"ok": False, "error": "Admin access required"}), 403
    body = body if body is not None else {}
    is_self = target_id is not None and target_id == session.get("user_id")
    allowed_role = role if is_self else "salesperson"
    if "role" in body and body.get("role") != allowed_role:
        return jsonify({"ok": False, "error": "Regional heads can only manage salesperson accounts"}), 403
    if target_id is None and not (body.get("region") or "").strip():
        body["region"] = own_region
    if "region" in body and (body.get("region") or "").strip() != own_region:
        return jsonify({"ok": False, "error": "Regional heads can only manage staff in their own region"}), 403
    if target_id is not None and not is_self:
        target = get_staff_scope(target_id)
        if not target:
            return jsonify({"ok": False, "error": "Staff member not found"}), 404
        if target.get("role") != "salesperson" or (target.get("region") or "") != own_region:
            return jsonify({"ok": False, "error": "Regional heads can only manage salespeople in their own region"}), 403
    return None


def tally_api_key_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        # Deny-by-default: an unset key must never be treated as "no key required".
        if not TALLY_API_KEY or not hmac.compare_digest(request.headers.get("X-API-Key", "").encode(), TALLY_API_KEY.encode()):
            return jsonify({"error": "unauthorized"}), 401
        return view(*args, **kwargs)
    return wrapped


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if session.get("user_id"):
            return redirect(url_for("change_password" if session.get("must_change_password") else "index"))
        return render_template("login.html", error=request.args.get("error"))

    email = request.form.get("email", "").strip()
    password = request.form.get("password", "")
    try:
        sb = _auth_client()
        result = sb.auth.sign_in_with_password({"email": email, "password": password})
        staff = get_staff_by_email(result.user.email)
        if not staff or not staff["is_active"]:
            return redirect(url_for("login", error="Your account is not registered as staff. Contact your Head of Sales."))
        session.permanent = True
        session["login_at"] = time.time()
        session["user_email"] = result.user.email
        session["user_id"] = staff["id"]
        session["role"] = staff["role"]
        session["full_name"] = staff["full_name"]
        session["auth_user_id"] = result.user.id
        session["must_change_password"] = staff["must_change_password"]
        session["region"] = staff.get("region") or ""
        session["revalidated_at"] = time.time()
    except Exception:
        # Record the attempt (never the password). The email shows who was targeted.
        log_audit("login_failed", entity="login", detail={"email": email.lower()[:120]},
                  ip=client_ip(request.headers, request.remote_addr))
        return redirect(url_for("login", error="Invalid email or password"))
    log_audit("login", actor_auth_id=session.get("auth_user_id"), actor_role=session.get("role"),
              entity="login", ip=client_ip(request.headers, request.remote_addr))
    return redirect(url_for("index"))


def _asset_version() -> str:
    """Short hash of the shared CSS/JS so browsers fetch new files after a deploy
    instead of using a day-old cached copy."""
    import hashlib
    h = hashlib.md5()
    for name in ("ui.css", "ui.js", "style.css", "searchable-select.js"):
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", name), "rb") as f:
                h.update(f.read())
        except OSError:
            pass
    return h.hexdigest()[:10]


ASSET_VERSION = _asset_version()


@app.context_processor
def _inject_asset_version():
    return {"asset_v": ASSET_VERSION}


@app.after_request
def add_no_cache_headers(response):
    # Prevent the browser's back/forward cache from showing a stale login or
    # authenticated page after a login/logout state change — always re-check
    # with the server instead of rendering a cached snapshot.
    if request.path.startswith("/static/"):
        # Files linked with ?v=<build> change URL on every deploy, so they can be kept a year.
        if request.args.get("v"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=86400"
    else:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


@app.after_request
def audit_state_changes(response):
    """Record who called every state-changing route: method, path, status. Never the body."""
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.endpoint not in ("login", "api_tally_heartbeat", "api_sales_history_chunk") \
            and not request.path.startswith("/static/"):
        log_audit(
            "api_request",
            actor_auth_id=session.get("auth_user_id"),
            actor_role=session.get("role"),
            entity=request.path,
            detail={"method": request.method, "status": response.status_code,
                    "staff_id": session.get("user_id")},
            ip=client_ip(request.headers, request.remote_addr),
        )
    return response


@app.errorhandler(404)
def page_not_found(e):
    return render_template("error.html", code=404, title="Page Not Found",
                           message="The page you're looking for doesn't exist."), 404


@app.errorhandler(500)
def internal_error(e):
    return render_template("error.html", code=500, title="Something Went Wrong",
                           message="An unexpected error occurred. Please try again or contact support."), 500


@app.route("/logout")
def logout():
    if session.get("auth_user_id"):
        log_audit("logout", actor_auth_id=session.get("auth_user_id"), actor_role=session.get("role"),
                  entity="login", ip=client_ip(request.headers, request.remote_addr))
    session.clear()
    return redirect(url_for("login"))


@app.route("/change-password", methods=["GET", "POST"])
def change_password():
    if request.method == "GET":
        return render_template("change_password.html", error=request.args.get("error"),
                                forced=session.get("must_change_password", False))

    new_password = request.form.get("password", "")
    confirm = request.form.get("confirm", "")
    if len(new_password) < 8:
        return redirect(url_for("change_password", error="Password must be at least 8 characters"))
    if new_password != confirm:
        return redirect(url_for("change_password", error="Passwords do not match"))

    try:
        set_user_password(session["auth_user_id"], new_password)
        mark_password_changed(session["user_id"])
        session["must_change_password"] = False
    except Exception:
        return redirect(url_for("change_password", error="Could not update password. Please try again."))
    return redirect(url_for("index"))


# Each dashboard tab gets its own bookmarkable/shareable URL, all rendering
# the same SPA-style template — dashboard.html reads initial_page to open
# the right tab and pushes further tab switches into the URL client-side.
DASHBOARD_TABS = ("orders", "clients", "team", "insights", "dues", "stock", "flavours", "mis", "credit-notes", "activity")


def _render_dashboard(initial_page):
    role = session.get("role")
    return render_template("dashboard.html", user_email=session.get("user_email"),
                            full_name=session.get("full_name"), role=role,
                            role_label=ROLE_LABELS.get(role, role),
                            is_admin=role in BROAD_VIEW_ROLES,
                            can_view_team=role in BROAD_VIEW_ROLES,
                            can_manage_clients=role in CLIENT_MANAGER_ROLES,
                            can_view_tally=role in TALLY_VIEW_ROLES,
                            can_upload_tally=role in TALLY_WRITE_ROLES,
                            is_accountant=role == ACCOUNTANT_ROLE,
                            can_view_payments=role in FINANCE_ROLES,
                            can_use_credit_notes=role in CREDIT_NOTE_ROLES,
                            can_edit_orders=role in ORDER_EDIT_ROLES,
                            view_only=role in VIEW_ONLY_ROLES,
                            role_labels_json=ROLE_LABELS_JSON,
                            region_options_json=json.dumps(list(REGION_HEAD_ROLES.values())),
                            region_head_roles_json=json.dumps(REGION_HEAD_ROLES),
                            business_units_json=json.dumps([f"{c} - {t}" for c in BUSINESS_UNIT_CITIES for t in BUSINESS_UNIT_TYPES]),
                            initial_page=initial_page)


@app.route("/")
def index():
    return _render_dashboard("home")


for _tab in DASHBOARD_TABS:
    app.add_url_rule(f"/{_tab}", endpoint=f"page_{_tab}",
                      view_func=lambda tab=_tab: _render_dashboard(tab))


@app.route("/healthz")
def healthz():
    """Does no database work: an uptime monitor can call this every few minutes to keep the
    server instance warm, so the first person of the day does not wait for it to start."""
    return jsonify({"ok": True})


@app.route("/new-order")
def new_order():
    role = session.get("role")
    if role in VIEW_ONLY_ROLES:
        return redirect(url_for("index"))
    return render_template("index.html", user_email=session.get("user_email"),
                            full_name=session.get("full_name"), role=role,
                            role_label=ROLE_LABELS.get(role, role),
                            igst_enabled=IGST_ENABLED,
                            is_admin=role in BROAD_VIEW_ROLES,
                            can_view_team=role in BROAD_VIEW_ROLES)


@app.route("/api/parse", methods=["POST"])
def api_parse():
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "invalid body"}), 400
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"error": "empty"}), 400
    result = parse_order_text(text)
    # Serialise — remove circular refs
    for item in result["items"]:
        for c in item["candidates"]:
            c.pop("_sa_instance_state", None)
    return jsonify(result)


@app.route("/api/parse/flavour-options")
def api_flavour_options():
    from parser import all_flavour_options
    region = request.args.get("region", "default")
    return jsonify({"options": all_flavour_options(region=region)})


@app.route("/api/reprice", methods=["POST"])
def api_reprice():
    body = request.get_json(force=True)
    city = (body.get("city") or "").strip()
    items = body.get("items") or []
    region = price_region_for_city(city) if city else "default"
    price_map = {}
    try:
        from order_engine import get_sku_prices
        price_map = get_sku_prices(
            [(item.get("sku_id"), item.get("pack_format_id", 0)) for item in items],
            region=region,
        )
    except Exception:
        price_map = {}
    out = []
    for item in items:
        sku_id = item.get("sku_id")
        pack_format_id = item.get("pack_format_id", 0)
        price = price_map.get(sku_id)
        if price is None:
            price = get_sku_price(sku_id, pack_format_id, region)
        out.append({"sku_id": sku_id, "price": price})
    return jsonify({"prices": out, "region": region})


@app.route("/api/clients/search")
def api_clients():
    q = request.args.get("q", "").strip()
    if len(q) < 2:
        return jsonify({"clients": []})
    try:
        clients = search_clients(q)
        return jsonify({"clients": clients})
    except RuntimeError as e:
        return jsonify({"clients": [], "error": str(e)}), 200
    except Exception as e:
        return jsonify({"clients": [], "error": str(e)}), 200


@app.route("/api/clients")
def api_clients_list():
    try:
        return jsonify({"clients": list_clients(role=session.get("role"), region=session.get("region", ""))})
    except Exception as e:
        return jsonify({"clients": [], "error": str(e)}), 200


@app.route("/api/clients/all-lite")
def api_clients_all_lite():
    try:
        from order_engine import list_clients_lite
        return jsonify({"clients": list_clients_lite()})
    except Exception as e:
        return jsonify({"clients": [], "error": str(e)}), 200


@app.route("/api/clients/export")
def api_clients_export():
    from reports import build_clients_workbook
    clients = list_clients(role=session.get("role"), region=session.get("region", ""))
    buf = build_clients_workbook(clients)
    filename = f"icestasy-clients-{date.today().isoformat()}.xlsx"
    return send_file(buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     as_attachment=True, download_name=filename)


@app.route("/api/clients/dues")
def api_client_dues():
    role = session.get("role")
    if role not in FINANCE_ROLES:
        return jsonify({"clients": [], "error": "forbidden"}), 403
    try:
        return jsonify({"clients": client_dues(role=role, region=session.get("region", ""))})
    except Exception as e:
        return jsonify({"clients": [], "error": str(e)}), 200


@app.route("/api/clients/<int:client_id>/due-detail")
@finance_required
def api_client_due_detail(client_id):
    try:
        return jsonify(client_due_detail(client_id, role=session.get("role")))
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Client payments: receipts kept per client, dues worked out oldest invoice first ──
@app.route("/api/payments/dues")
@finance_required
def api_payments_dues():
    try:
        return jsonify({"clients": payments_ledger.dues_summary(role=session.get("role"), region=session.get("region", ""))})
    except Exception as e:
        return jsonify({"clients": [], "error": str(e)}), 500


@app.route("/api/payments/client/<int:client_id>")
@finance_required
def api_payments_client(client_id):
    try:
        return jsonify(payments_ledger.client_ledger(client_id, role=session.get("role")))
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/payments/client/<int:client_id>/receipt", methods=["POST"])
@finance_required
def api_payments_record(client_id):
    try:
        row = payments_ledger.record_receipt(client_id, request.get_json(silent=True) or {},
                                             recorded_by=session["user_id"], role=session.get("role"))
        return jsonify({"ok": True, "receipt": row})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/payments/opening-balances", methods=["GET"])
@admin_required
def api_opening_balances_status():
    """The go-live day set so far, and how many clients carry an opening balance."""
    if session.get("role") != ADMIN_ROLE:
        return jsonify({"error": "Only an admin can see opening balances"}), 403
    try:
        rows = (payments_ledger._sb().schema("sales").from_("clients").select("opening_balance")
                .neq("opening_balance", 0).execute().data or [])
        as_on = payments_ledger.ledger_as_on()
        return jsonify({"as_on": as_on.isoformat() if as_on else None,
                        "clients_with_balance": len(rows),
                        "total": float(sum(payments_ledger.D(r["opening_balance"]) for r in rows))})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/payments/opening-balances", methods=["POST"])
@admin_required
def api_opening_balances_save():
    """Check or save Tally opening balances. Body: {as_on, rows:[{name|client_id, balance, side}], commit, zero_missing}.
    Without commit it only reports what would change."""
    if session.get("role") != ADMIN_ROLE:
        return jsonify({"ok": False, "error": "Only an admin can set opening balances"}), 403
    body = request.get_json(silent=True) or {}
    rows = body.get("rows")
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        return jsonify({"ok": False, "error": "Send the balances as a list of rows"}), 400
    try:
        res = payments_ledger.apply_opening_balances(rows, body.get("as_on"), commit=bool(body.get("commit")),
                                                     zero_missing=bool(body.get("zero_missing")))
        if res["committed"]:
            log_audit("opening_balances_set", actor_auth_id=session.get("auth_user_id"), actor_role=session.get("role"),
                      entity="sales.clients", detail={"as_on": res["as_on"], "changed": len(res["changes"]),
                                                      "failed": len(res["failed"])},
                      ip=client_ip(request.headers, request.remote_addr))
        return jsonify({"ok": True, **res})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/payments/receipts/<int:receipt_id>/confirm", methods=["POST"])
@admin_required
def api_payments_confirm(receipt_id):
    if session.get("role") != ADMIN_ROLE:
        return jsonify({"ok": False, "error": "Only an admin can confirm a receipt"}), 403
    try:
        body = request.get_json(silent=True) or {}
        row = payments_ledger.confirm_receipt(receipt_id, confirmed_by=session["user_id"],
                                              bank_credit_date=body.get("bank_credit_date"))
        return jsonify({"ok": True, "receipt": row})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/payments/receipts/<int:receipt_id>/bounce", methods=["POST"])
@admin_required
def api_payments_bounce(receipt_id):
    if session.get("role") != ADMIN_ROLE:
        return jsonify({"ok": False, "error": "Only an admin can mark a receipt as bounced"}), 403
    try:
        body = request.get_json(silent=True) or {}
        return jsonify({"ok": True, "receipt": payments_ledger.bounce_receipt(receipt_id, body.get("reason"))})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/clients", methods=["POST"])
@client_manager_required
def api_register_client():
    body = request.get_json(force=True)
    try:
        client = register_client(body, registered_by=session["user_id"])
        return jsonify({"ok": True, "client": client, "client_id": client["id"]})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── New-client requests: anyone who orders can ask, admin and accountant approve ─────────────
CLIENT_REQUEST_VIEW_ALL_ROLES = {ADMIN_ROLE, ACCOUNTANT_ROLE, *VIEW_ONLY_ROLES}


@app.route("/api/client-requests", methods=["POST"])
def api_create_client_request():
    import client_requests
    body = request.get_json(force=True, silent=True) or {}
    try:
        req = client_requests.create_request(body, user_id=session["user_id"])
        return jsonify({"ok": True, "request": req})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception:
        app.logger.exception("client request failed")
        return jsonify({"ok": False, "error": "Could not send the request. Try again."}), 500


@app.route("/api/client-requests")
def api_list_client_requests():
    import client_requests
    try:
        return jsonify({"ok": True, **client_requests.list_requests(
            session["user_id"], session.get("role") in CLIENT_REQUEST_VIEW_ALL_ROLES, request.args.get("status"))})
    except Exception:
        app.logger.exception("client request list failed")
        return jsonify({"ok": False, "requests": [], "pending_count": 0, "error": "Could not load requests"}), 500


@app.route("/api/client-requests/<int:request_id>/approve", methods=["POST"])
@client_manager_required
def api_approve_client_request(request_id):
    import client_requests
    try:
        return jsonify({"ok": True, **client_requests.approve(request_id, session["user_id"])})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception:
        app.logger.exception("client request approve failed")
        return jsonify({"ok": False, "error": "Could not add the client. Try again."}), 500


@app.route("/api/client-requests/<int:request_id>/reject", methods=["POST"])
@client_manager_required
def api_reject_client_request(request_id):
    import client_requests
    body = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify({"ok": True, "request": client_requests.reject(request_id, session["user_id"], body.get("reason"))})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception:
        app.logger.exception("client request reject failed")
        return jsonify({"ok": False, "error": "Could not reject. Try again."}), 500


@app.route("/api/clients/<int:client_id>/addresses")
def api_addresses(client_id):
    try:
        addrs = get_client_addresses(client_id)
        return jsonify({"addresses": [{"id": a["id"], "label": addr_label(a), "city": a.get("city") or "", "state": a.get("state") or "", "consignee_name": a.get("consignee_name") or ""} for a in addrs]})
    except Exception as e:
        return jsonify({"addresses": [], "error": str(e)}), 200


@app.route("/api/clients/<int:client_id>/addresses", methods=["POST"])
def api_create_address(client_id):
    body = request.get_json(force=True)
    try:
        addr = create_address(client_id, body)
        return jsonify({"ok": True, "address": {"id": addr["id"], "label": addr_label(addr), "city": addr.get("city") or "", "state": addr.get("state") or ""}})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/clients/<int:client_id>/pending-orders")
def api_pending_orders(client_id):
    try:
        pending = check_pending_orders(client_id)
        return jsonify({"orders": pending})
    except Exception as e:
        return jsonify({"orders": [], "error": str(e)}), 200


@app.route("/api/clients/<int:client_id>/todays-orders")
def api_todays_orders(client_id):
    """Orders already placed today for this client, so a second person edits one of them
    instead of placing a duplicate."""
    try:
        return jsonify({"ok": True, "orders": todays_orders_for_client(client_id, session.get("role"))})
    except Exception as e:
        return jsonify({"ok": False, "orders": [], "error": str(e)}), 500


@app.route("/api/clients/<int:client_id>/last-order")
def api_last_order(client_id):
    """The client's latest order, so a sales person can start a new one from it ("Repeat last order")."""
    from order_engine import last_order_for_client
    try:
        return jsonify({"ok": True, "order": last_order_for_client(client_id, session.get("role"))})
    except Exception:
        return jsonify({"ok": False, "order": None, "error": "Could not load the last order"}), 500


@app.route("/api/orders/<int:order_id>/same-day")
def api_same_day_order(order_id):
    try:
        return jsonify({"ok": True, "order": get_todays_order_for_edit(order_id, session.get("role"))})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/orders/<int:order_id>/same-day", methods=["PUT"])
def api_same_day_edit(order_id):
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("lines"), list):
        return jsonify({"ok": False, "error": "Invalid order: lines are required"}), 400
    try:
        # Only the SKU and quantity are taken from the caller; prices come from the price list
        # and discounts are never accepted on this route.
        lines = [{"sku_id": l["sku_id"], "quantity": l["quantity"], "unit_price": 0.0, "line_discount": 0.0}
                 for l in body["lines"]]
        order = edit_todays_order(
            order_id, lines, user_id=session["user_id"], user_name=session.get("full_name"),
            role=session.get("role"), comment=body.get("notes"),
            expected_updated_at=body.get("expected_updated_at"),
        )
        return jsonify({"ok": True, "order": order})
    except (ValueError, KeyError, TypeError) as e:
        return jsonify({"ok": False, "error": f"Could not save: {e}"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/orders/<int:order_id>/cancel", methods=["POST"])
def api_cancel_order(order_id):
    try:
        cancel_order(order_id, user_id=session["user_id"], role=session["role"])
        return jsonify({"ok": True})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/clients/<int:client_id>/hold-check")
def api_hold_check(client_id):
    try:
        return jsonify(should_auto_hold(client_id))
    except Exception as e:
        return jsonify({"hold": False, "error": str(e)}), 200


@app.route("/api/orders/<int:order_id>/put-on-hold", methods=["POST"])
def api_put_on_hold(order_id):
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Only admins can hold orders"}), 403
    try:
        put_on_hold(order_id)
        return jsonify({"ok": True})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/orders/<int:order_id>/release-hold", methods=["POST"])
def api_release_hold(order_id):
    if session.get("role") != "admin":
        return jsonify({"ok": False, "error": "Only admins can release held orders"}), 403
    try:
        release_hold(order_id)
        return jsonify({"ok": True})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def _order_discount_inputs(body):
    """Order-level % and per-line discounts from the request. The order form
    never offers discounts, so only admins/regional heads may send them —
    otherwise a crafted request from a salesperson could zero out an order."""
    lines = body["lines"]
    if not isinstance(lines, list):
        raise ValueError("lines must be a list")
    discount_pct = float(body.get("discount_pct") or 0)
    if session.get("role") not in BROAD_VIEW_ROLES:
        discount_pct = 0.0
        for l in lines:
            if isinstance(l, dict):
                l["line_discount"] = 0.0
    return lines, discount_pct


@app.route("/api/orders", methods=["POST"])
def api_orders():
    body = request.get_json(force=True)
    try:
        lines, discount_pct = _order_discount_inputs(body)
        order = create_order(
            client_id=body["client_id"],
            payment_mode=body["payment_mode"],
            lines=lines,
            user_id=session["user_id"],
            billing_address_id=body.get("billing_address_id"),
            shipping_address_id=body.get("shipping_address_id"),
            notes=body.get("notes"),
            collateral=body.get("collateral"),
            discount_pct=discount_pct,
            consignee_name=body.get("consignee_name"),
            client_request_id=body.get("client_request_id"),
        )
        return jsonify({"ok": True, "order": order})
    except (ValueError, KeyError, TypeError) as e:
        return jsonify({"ok": False, "error": f"Invalid order: {e}"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/sample-orders", methods=["POST"])
def api_sample_orders():
    body = request.get_json(force=True)
    try:
        lines, discount_pct = _order_discount_inputs(body)
        order = create_sample_order(
            client_id=body["client_id"],
            payment_mode=body.get("payment_mode", "advance"),
            lines=lines,
            user_id=session["user_id"],
            notes=body.get("notes"),
            discount_pct=discount_pct,
        )
        return jsonify({"ok": True, "order": order})
    except (ValueError, KeyError, TypeError) as e:
        return jsonify({"ok": False, "error": f"Invalid order: {e}"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/orders/stock-check", methods=["POST"])
def api_stock_check():
    body = request.get_json(force=True)
    try:
        return jsonify({"ok": True, **check_stock_for_order(body.get("lines") or [])})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/orders/<int:order_id>")
@order_fixer_required
def api_get_order_detail(order_id):
    try:
        order = get_order_detail(order_id)
        return jsonify({"ok": True, "order": order})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 404
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/orders/<int:order_id>", methods=["PUT"])
@order_fixer_required
def api_update_order(order_id):
    body = request.get_json(force=True)
    try:
        lines, discount_pct = _order_discount_inputs(body)
        order = update_order(
            order_id=order_id,
            lines=lines,
            user_id=session["user_id"],
            payment_mode=body.get("payment_mode"),
            notes=body.get("notes"),
            discount_pct=discount_pct,
        )
        return jsonify({"ok": True, "order": order})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/dashboard/orders")
def api_dashboard_orders():
    try:
        orders = list_dashboard_orders(user_id=session["user_id"], role=_data_role(),
                                       region=session.get("region", ""))
        try:
            sample = list_sample_orders(user_id=session["user_id"], role=_data_role())
            orders = orders + sample
        except Exception:
            pass
        return jsonify({"orders": orders})
    except Exception as e:
        return jsonify({"orders": [], "error": str(e)}), 200


@app.route("/api/dashboard/export")
def api_dashboard_export():
    from reports import build_orders_workbook, filter_orders_by_city
    role = session["role"]
    report_type = request.args.get("type", "all")
    date_from = request.args.get("from") or None
    date_to = request.args.get("to") or None
    city_filter = request.args.get("city") or None
    role_label = ROLE_LABELS.get(role, role)
    full_name = session.get("full_name") or ""
    orders = list_dashboard_orders(user_id=session["user_id"], role=_data_role(),
                                   region=session.get("region", ""))
    if date_from or date_to:
        from reports import _in_range
        orders = [o for o in orders if _in_range(o.get("created_at", ""), date_from, date_to)]
    orders = filter_orders_by_city(orders, city_filter)
    order_ids = [o["id"] for o in orders]
    lines_by_order = fetch_report_order_lines(order_ids)
    paid_by_order = fetch_payment_summaries(order_ids)
    shipping_by_order = fetch_report_order_shipping(order_ids)
    for o in orders:
        o["lines"] = lines_by_order.get(o["id"], [])
        o["amount_paid"] = paid_by_order.get(o["id"], 0.0)
        ship_info = shipping_by_order.get(o["id"], {})
        o["shipping_state"] = ship_info.get("state", "")
        o["consignee_name"] = ship_info.get("consignee_name", "")
    from gst_calc import UnsupportedGstRate
    try:
        buf = build_orders_workbook(orders, role_label=role_label, full_name=full_name,
                                     report_type=report_type, date_from=date_from, date_to=date_to,
                                     split_by_company=not city_filter)
    except UnsupportedGstRate as e:
        # Refuse rather than write a voucher the Tally layout cannot book correctly.
        return jsonify({"ok": False, "error": f"Export blocked: {e} Fix the SKU's GST rate or contact accounts."}), 422
    city_tag = f"-{city_filter}" if city_filter else ""
    filename = f"icestasy-orders-{report_type}{city_tag}-{date.today().isoformat()}.xlsx"
    return send_file(buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                      as_attachment=True, download_name=filename)


@app.route("/api/dashboard/export-tally-xml")
def api_dashboard_export_tally_xml():
    """Tally XML voucher file(s) for billable orders: one file per Tally company (a zip when several)."""
    if session.get("role") not in TALLY_WRITE_ROLES:
        return jsonify({"ok": False, "error": "Only an admin or an accountant can download the Tally import file"}), 403
    from reports import filter_orders_by_city, _in_range
    from tally_xml import build_tally_xml_files, tally_city
    from gst_calc import UnsupportedGstRate
    import io, zipfile
    date_from = request.args.get("from") or None
    date_to = request.args.get("to") or None
    city_filter = request.args.get("city") or None
    # An accountant works for the whole company: read every region's orders, like the admin.
    orders = list_dashboard_orders(user_id=session["user_id"], role=_data_role(),
                                   region=session.get("region", ""))
    if date_from or date_to:
        orders = [o for o in orders if _in_range(o.get("created_at", ""), date_from, date_to)]
    # The city decides the Tally company and voucher type, so settle it from the address before filtering by city:
    # an order's own city can be a neighbourhood name, which would put it in the wrong company or drop it.
    party_by_order = fetch_tally_party_details([o["id"] for o in orders])
    orders = filter_orders_by_city(
        [{**o, "city": tally_city(o, party_by_order.get(o["id"], {}))} for o in orders], city_filter)
    order_ids = [o["id"] for o in orders]
    lines_by_order = fetch_report_order_lines(order_ids)
    for o in orders:
        o["lines"] = lines_by_order.get(o["id"], [])
    stamp = date.today().isoformat()
    try:
        files = build_tally_xml_files(orders, party_by_order, split_by_company=not city_filter, stamp=stamp)
    except UnsupportedGstRate as e:
        return jsonify({"ok": False, "error": f"Export blocked: {e} Fix the SKU's GST rate or contact accounts."}), 422
    if not files:
        return jsonify({"ok": False, "error": "No approved, dispatched or delivered orders with items in that range."}), 404
    if len(files) == 1:
        name, data, _ = files[0]
        return send_file(io.BytesIO(data), mimetype="application/xml", as_attachment=True, download_name=name)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data, _ in files:
            z.writestr(name, data)
    buf.seek(0)
    return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=f"icestasy-tally-vouchers-{stamp}.zip")


@app.route("/api/dashboard/export-sample-orders")
def api_export_sample_orders():
    from reports import build_orders_workbook, filter_orders_by_city
    try:
        orders = list_sample_orders(user_id=session["user_id"], role=_data_role())
        date_from = request.args.get("from") or None
        date_to = request.args.get("to") or None
        city_filter = request.args.get("city") or None
        if date_from or date_to:
            from reports import _in_range
            orders = [o for o in orders if _in_range(o.get("created_at", ""), date_from, date_to)]
        orders = filter_orders_by_city(orders, city_filter)
        order_ids = [o["id"] for o in orders]
        lines_by_order = fetch_sample_report_order_lines(order_ids)
        for o in orders:
            o["lines"] = lines_by_order.get(o["id"], [])
            o["amount_paid"] = 0.0
            o["shipping_state"] = ""
            o["consignee_name"] = o.get("client_name", "")
        role_label = ROLE_LABELS.get(session["role"], session["role"])
        full_name = session.get("full_name") or ""
        buf = build_orders_workbook(orders, role_label=role_label, full_name=full_name,
                                     report_type="all", date_from=date_from, date_to=date_to,
                                     split_by_company=not city_filter)
        city_tag = f"-{city_filter}" if city_filter else ""
        filename = f"icestasy-sample-orders{city_tag}-{date.today().isoformat()}.xlsx"
        return send_file(buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                          as_attachment=True, download_name=filename)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/dashboard/orders/<int:order_id>/lines")
def api_order_lines(order_id):
    try:
        lines = get_order_lines(order_id, user_id=session["user_id"], role=_data_role(),
                                region=session.get("region", ""))
        return jsonify({"ok": True, "lines": lines})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 403
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/dashboard/sample-orders/<int:order_id>/lines")
def api_sample_order_lines(order_id):
    try:
        from order_engine import _sb
        sb = _sb()
        order = (sb.schema("sales").from_("sample_orders")
                 .select("id, salesperson_id, created_by_user_id")
                 .eq("id", order_id).limit(1).execute())
        if not order.data:
            return jsonify({"ok": False, "error": "Order not found"}), 404
        o = order.data[0]
        if session["role"] not in BROAD_VIEW_ROLES:
            if o.get("created_by_user_id") != session["user_id"] and o.get("salesperson_id") != session["user_id"]:
                return jsonify({"ok": False, "error": "Not authorized"}), 403
        lines = get_sample_order_lines(order_id)
        return jsonify({"ok": True, "lines": lines})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/dashboard/orders/<int:order_id>/complete", methods=["POST"])
def api_complete_order(order_id):
    try:
        order = mark_order_completed(order_id, user_id=session["user_id"], role=session["role"])
        return jsonify({"ok": True, "order": order})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/dashboard/mis")
@broad_view_required
def api_mis():
    """Flavour-wise sales for the MIS tab (daily / weekly / monthly)."""
    dt = request.args.get("date") or date.today().isoformat()
    mode = request.args.get("mode", "daily")
    bu = request.args.get("bu") or None          # the location picked at the top of the page
    try:
        if mode == "weekly":
            data = mis_weekly_sales(dt, bu)
        elif mode == "monthly":
            data = mis_monthly_sales(dt, bu)
        else:
            data = mis_daily_sales(dt, bu)
        return jsonify(data)
    except Exception as e:
        return jsonify({"bulks": {}, "squares": {}, "date": dt, "error": str(e)}), 200


@app.route("/api/dashboard/mis-sales")
@broad_view_required
def api_mis_sales():
    """Sales by business unit for the MIS tab. Region heads only get their own city's units."""
    try:
        day = date.fromisoformat(request.args["date"]) if request.args.get("date") else _today_ist()
    except ValueError:
        return jsonify({"ok": False, "error": "date must be YYYY-MM-DD"}), 400
    try:
        from mis_sales import sales_mis
        return jsonify({"ok": True, **sales_mis(day, session.get("role"), request.args.get("bu") or None)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def _insights_args():
    """Period, comparison, split and drill-down filters from the query string, for the Sales MIS analysis."""
    import insights
    a = request.args
    today = _today_ist()
    start = insights.parse_day(a["start"], "start") if a.get("start") else today.replace(day=1)
    end = insights.parse_day(a["end"], "end") if a.get("end") else today
    compare = a.get("compare") if a.get("compare") in ("prev", "yoy", "none") else "prev"
    filters = {dim: [v for v in a.getlist("f_" + dim) if v][:20] for dim in insights.DIMENSIONS if a.getlist("f_" + dim)}
    return {"start": start, "end": end, "compare": compare, "group": a.get("group") or "bu",
            "grain": a.get("grain") or "auto", "filters": filters,
            "role": session.get("role"), "picker": a.get("bu") or None}


@app.route("/api/insights")
@broad_view_required
def api_insights():
    """Sales analysis for the MIS page: any period, compared, split any way. Region heads see only their city."""
    try:
        import insights
        return jsonify({"ok": True, **insights.sales_analysis(**_insights_args())})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/insights/clients")
@broad_view_required
def api_insights_clients():
    """Top clients, new clients, clients gone quiet and sales concentration for the same period."""
    try:
        import insights
        a = _insights_args()
        return jsonify({"ok": True, **insights.clients_analysis(a["start"], a["end"], a["compare"], a["role"], a["picker"])})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/insights/export")
@broad_view_required
def api_insights_export():
    """The current analysis (and the client lists) as an Excel workbook."""
    try:
        import insights
        a = _insights_args()
        result = insights.sales_analysis(**a)
        clients = insights.clients_analysis(a["start"], a["end"], a["compare"], a["role"], a["picker"])
        buf = insights.build_workbook(result, clients)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    name = f"sales-analysis-{a['start'].isoformat()}-to-{a['end'].isoformat()}.xlsx"
    return send_file(buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     as_attachment=True, download_name=name)


@app.route("/api/mis-report")
def api_mis_report():
    """The MIS as the old Excel report looked (two pages, charts): admin and Sales Admin only. `month=YYYY-MM` picks the month."""
    if session.get("role") not in ("admin", "manager"):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    try:
        import mis_report
        m = request.args.get("month")
        month = date.fromisoformat(m + "-01") if m else None
        buf, as_of = mis_report.generate(month)
    except ValueError:
        return jsonify({"ok": False, "error": "Choose a month"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return send_file(buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     as_attachment=True, download_name=f"MIS-report-{as_of.isoformat()}.xlsx")


@app.route("/api/admin/mis-data/unmatched")
@strict_admin_required
def api_mis_data_unmatched():
    try:
        import mis_data
        return jsonify({"ok": True, **mis_data.unmatched_parties()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/mis-data/party-unit", methods=["POST"])
@strict_admin_required
def api_mis_data_party_unit():
    """Place a Tally ledger that is not an Order Desk client in a business unit (or 'Inter-company') for the MIS report."""
    import mis_data
    b = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **mis_data.set_party_unit(b.get("party"), b.get("business_unit"))})
    except mis_data.MisDataError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/sales-history/status")
@strict_admin_required
def api_sales_history_status():
    try:
        import sales_history
        return jsonify({"ok": True, **sales_history.status()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/sales-history/chunk", methods=["POST"])
@strict_admin_required
def api_sales_history_chunk():
    """One piece of the past-sales file. Not logged per piece (there are dozens); /done logs the import once."""
    try:
        import sales_history
        body = request.get_json(silent=True) or {}
        return jsonify({"ok": True, **sales_history.import_chunk(body.get("rows"), bool(body.get("reset")))})
    except sales_history.HistoryError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/mis-data/status")
@strict_admin_required
def api_mis_data_status():
    try:
        import mis_data
        return jsonify({"ok": True, **mis_data.status()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/mis-data/import", methods=["POST"])
@strict_admin_required
def api_mis_data_import():
    """The file made by scripts/convert_mis_workbooks.py: daily outstandings history, packaging by month, typed figures, lists."""
    import mis_data
    try:
        return jsonify({"ok": True, **mis_data.import_data(request.get_json(silent=True))})
    except mis_data.MisDataError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/tally-report", methods=["POST"])
@strict_admin_required
def api_tally_report():
    """Clean a raw Tally report. Sales Register / Credit Note Register: check first, then (commit=1) load as past sales,
    replacing the same invoice numbers in the report's own dates. Pending Bills: only checked against the clients."""
    import order_engine
    import sales_history
    import tally_reports as tr
    try:
        f = request.files.get("file")
        if f is None:
            return jsonify({"ok": False, "error": "Choose the Tally file first"}), 400
        report = tr.read_report(f.read(tr.MAX_BYTES + 1), f.filename or "")
        sb = order_engine._sb()
        clients = order_engine._fetch_all_pages(lambda a, b: (
            sb.schema("sales").from_("clients").select("id, business_name, business_unit").order("id").range(a, b)))
        if report["kind"] == "pending":
            res = tr.opening_rows(report, clients)
            # Tally may be asked for a period that ends after today (a report to the end of the year): the bills are as on today
            as_on = min(report["end"], datetime.now(timezone(timedelta(hours=5, minutes=30))).date())
            out = {"ok": True, "kind": "pending", "company": report["company"], "period": [report["start"].isoformat(), as_on.isoformat()],
                   "parties": len(report["parties"]), "matched": len(res["rows"]), "total": res["total"],
                   "unmatched": res["unmatched"], "as_on_suggested": res["as_on_suggested"], "committed": False,
                   "tie_out": report.get("tie_out")}
            if request.form.get("commit") == "1":
                import mis_data
                out["load"] = mis_data.save_pending(report["company"], report["bills"], as_on)
                out["committed"] = True
            return jsonify(out)
        names = sorted({v["party"] for v in report["vouchers"] if v["party"]})
        hist = []
        for k in range(0, len(names), 40):
            hist += order_engine._fetch_all_pages(lambda a, b, part=names[k:k + 40]: (
                sb.schema("sales").from_("history_invoices").select("billing_party, client_name, rep, invoice_date")
                .in_("billing_party", part).eq("is_credit", False).order("invoice_date", desc=True).range(a, b)))
        flavours = [f["name"] for f in order_engine._fetch_all_pages(lambda a, b: (
            sb.schema("sales").from_("flavours").select("name").order("id").range(a, b)))]
        res = tr.sales_history_rows(report, clients, tr.outlet_lookup(hist), sales_history.next_id(), flavours)
        out = {"ok": True, "committed": False, "unmatched": res["unmatched"], "several": res["several"],
               "odd_items": res["odd_items"], "problems": res["problems"], "summary": res["summary"]}
        if request.form.get("commit") == "1":
            tie = res["summary"]["tie_out"]
            if tie is not None and not tie["matches"]:
                return jsonify({"ok": False, "error": "The cleaned total does not match the report's own Grand Total. Nothing was loaded.", **out}), 409
            out["load"] = sales_history.replace_period(res["rows"], res["summary"]["start"], res["summary"]["end"])
            out["committed"] = True
        return jsonify(out)
    except tr.ReportError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except sales_history.HistoryError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/sales-history/done", methods=["POST"])
@strict_admin_required
def api_sales_history_done():
    """The page calls this once the whole file is sent: it is what the Activity page records."""
    return jsonify({"ok": True})


@app.route("/api/dashboard/flavour-sales")
@broad_view_required
def api_flavour_sales():
    try:
        summary = flavour_sales_summary(user_id=session["user_id"], role=session["role"],
                                        region=session.get("region", ""))
        return jsonify(summary)
    except Exception as e:
        return jsonify({"lines": [], "orders_without_lines": 0, "value_without_lines": 0, "error": str(e)}), 200


@app.route("/api/dashboard/orders/<int:order_id>/mark-paid", methods=["POST"])
@broad_view_required
def api_mark_paid(order_id):
    try:
        body = request.get_json(silent=True) or {}
        payment = mark_payment_received(order_id, received_by=session["user_id"], role=session["role"],
                                        bank_credit_date=body.get("bank_credit_date"))
        return jsonify({"ok": True, "payment": payment})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/dashboard/orders/<int:order_id>/approve", methods=["POST"])
@admin_required
def api_approve_order(order_id):
    try:
        order = approve_order(order_id, approved_by=session["user_id"], role=session.get("role"))
        return jsonify({"ok": True, "order": order})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/dashboard/orders/<int:order_id>/reject", methods=["POST"])
@admin_required
def api_reject_order(order_id):
    try:
        order = reject_order(order_id, rejected_by=session["user_id"], role=session.get("role"))
        return jsonify({"ok": True, "order": order})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/team")
@broad_view_required
def api_team():
    role = session.get("role")
    region = REGION_HEAD_ROLES.get(role) if role != ADMIN_ROLE else None
    try:
        team = list_team(region=region)
        return jsonify({"team": team})
    except Exception as e:
        return jsonify({"team": [], "error": str(e)}), 200


@app.route("/api/team", methods=["POST"])
@admin_required
def api_create_team_member():
    body = request.get_json(force=True)
    denied = _forbid_team_change(body=body)
    if denied:
        return denied
    try:
        member = create_team_member(body)
        return jsonify({"ok": True, "member": member})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/team/<int:staff_id>", methods=["PATCH"])
@admin_required
def api_update_team_member(staff_id):
    body = request.get_json(force=True)
    if staff_id == session.get("user_id") and (body.get("is_active") is False or
                                                ("role" in body and body["role"] != session.get("role"))):
        return jsonify({"ok": False, "error": "You can't deactivate or change the role of your own account"}), 409
    denied = _forbid_team_change(target_id=staff_id, body=body)
    if denied:
        return denied
    try:
        member = update_team_member(staff_id, body)
        return jsonify({"ok": True, "member": member})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/team/<int:staff_id>", methods=["DELETE"])
@admin_required
def api_delete_team_member(staff_id):
    if staff_id == session.get("user_id"):
        return jsonify({"ok": False, "error": "You can't deactivate your own account"}), 409
    denied = _forbid_team_change(target_id=staff_id)
    if denied:
        return denied
    try:
        member = delete_team_member(staff_id)
        return jsonify({"ok": True, "member": member})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/team/<int:staff_id>/permanent", methods=["DELETE"])
@admin_required
def api_hard_delete_team_member(staff_id):
    if staff_id == session.get("user_id"):
        return jsonify({"ok": False, "error": "You can't delete your own account"}), 409
    denied = _forbid_team_change(target_id=staff_id)
    if denied:
        return denied
    try:
        member = hard_delete_team_member(staff_id)
        return jsonify({"ok": True, "member": member})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/team/<int:staff_id>/reset-password", methods=["POST"])
@admin_required
def api_reset_team_member_password(staff_id):
    denied = _forbid_team_change(target_id=staff_id)
    if denied:
        return denied
    try:
        result = reset_team_member_password(staff_id)
        return jsonify({"ok": True, **result})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/skus")
def api_skus():
    if session.get("role") not in BROAD_VIEW_ROLES | ORDER_EDIT_ROLES:  # the order-edit screen picks SKUs from this list
        return jsonify({"error": "forbidden"}), 403
    from sku_data import ACTIVE_SKUS
    return jsonify({"skus": [{"id": s["id"], "sku_code": s["sku_code"], "flavour_name": s["flavour_name"],
                               "pack_format_name": s["pack_format_name"]} for s in ACTIVE_SKUS]})


@app.route("/api/admin/sku-stock")
@admin_required
def api_sku_stock():
    try:
        return jsonify({"stock": list_sku_stock()})
    except Exception as e:
        return jsonify({"stock": [], "error": str(e)}), 200


@app.route("/api/city-stock")
@broad_view_required
def api_city_stock():
    try:
        rows = city_stock_summary()
        role = session["role"]
        if role in REGION_HEAD_ROLES:
            rows = [r for r in rows if r["city"] == REGION_HEAD_ROLES[role]]
        return jsonify({"stock": rows, "cities": STOCK_REQUEST_CITIES})
    except Exception as e:
        return jsonify({"stock": [], "cities": STOCK_REQUEST_CITIES, "error": str(e)}), 200


@app.route("/api/stock-requests")
@broad_view_required
def api_list_stock_requests():
    try:
        role = session["role"]
        city = REGION_HEAD_ROLES.get(role)  # None for admin — sees every city
        status = request.args.get("status") or None
        return jsonify({"requests": list_stock_requests(city=city, status=status),
                         "cities": STOCK_REQUEST_CITIES})
    except Exception as e:
        return jsonify({"requests": [], "cities": STOCK_REQUEST_CITIES, "error": str(e)}), 200


@app.route("/api/stock-requests", methods=["POST"])
@broad_view_required
def api_create_stock_request():
    body = request.get_json(force=True)
    role = session["role"]
    city = body.get("city")
    own_city = REGION_HEAD_ROLES.get(role)
    if own_city and city != own_city:
        return jsonify({"ok": False, "error": f"You can only request stock for {own_city}"}), 403
    try:
        req = create_stock_request(city=city, lines=body.get("lines") or [],
                                    requested_by=session["user_id"], notes=body.get("notes"))
        return jsonify({"ok": True, "request": req})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/stock-requests/<int:request_id>/approve", methods=["POST"])
@admin_required
def api_approve_stock_request(request_id):
    body = request.get_json(force=True)
    try:
        req = approve_stock_request(request_id, line_approvals=body.get("lines") or {},
                                     approved_by=session["user_id"])
        return jsonify({"ok": True, "request": req})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/stock-requests/<int:request_id>/reject", methods=["POST"])
@admin_required
def api_reject_stock_request(request_id):
    try:
        req = reject_stock_request(request_id, rejected_by=session["user_id"])
        return jsonify({"ok": True, "request": req})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/flavours")
@admin_required
def api_flavours():
    try:
        from order_engine import PRICE_REGIONS, PRICE_REGION_LABELS
        return jsonify({"flavours": list_flavours_admin(), "pack_formats": list_pack_formats(),
                        "price_regions": PRICE_REGIONS, "price_region_labels": PRICE_REGION_LABELS})
    except Exception as e:
        return jsonify({"flavours": [], "pack_formats": [], "error": str(e)}), 200


@app.route("/api/admin/flavours", methods=["POST"])
@admin_required
def api_create_flavour():
    body = request.get_json(force=True)
    try:
        flavour = create_flavour(body.get("name"), body.get("pack_format_ids") or [], created_by=session["user_id"])
        return jsonify({"ok": True, "flavour": flavour})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/flavours/<int:flavour_id>", methods=["PATCH"])
@admin_required
def api_update_flavour(flavour_id):
    body = request.get_json(force=True)
    try:
        flavour = update_flavour(flavour_id, body)
        return jsonify({"ok": True, "flavour": flavour})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/flavours/bulk-delete", methods=["POST"])
@admin_required
def api_bulk_delete_flavours():
    body = request.get_json(force=True)
    ids = body.get("ids") or []
    if not ids:
        return jsonify({"ok": False, "error": "No flavour IDs provided"}), 400
    try:
        count = delete_flavours(ids)
        return jsonify({"ok": True, "deleted": count})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/skus/<int:sku_id>/price", methods=["POST"])
@admin_required
def api_set_sku_price(sku_id):
    body = request.get_json(force=True)
    try:
        price = float(body.get("price"))
        region = body.get("region", "default")
        row = set_sku_price(sku_id, price, set_by=session["user_id"], region=region)
        return jsonify({"ok": True, "price": row})
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "error": str(e) or "Invalid price"}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/flavours/<int:flavour_id>/skus", methods=["POST"])
@admin_required
def api_add_sku(flavour_id):
    body = request.get_json(force=True)
    try:
        pack_format_id = int(body.get("pack_format_id"))
        sku = add_sku_to_flavour(flavour_id, pack_format_id)
        return jsonify({"ok": True, "sku": sku})
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "error": str(e) or "Invalid pack format"}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/skus/<int:sku_id>/status", methods=["POST"])
@admin_required
def api_set_sku_status(sku_id):
    body = request.get_json(force=True)
    try:
        sku = set_sku_status(sku_id, body.get("status"))
        return jsonify({"ok": True, "sku": sku})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/clients/<int:client_id>", methods=["PATCH"])
@client_manager_required
def api_update_client(client_id):
    body = request.get_json(force=True)
    try:
        client = update_client(client_id, body)
        return jsonify({"ok": True, "client": client})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/addresses/<int:address_id>", methods=["PATCH"])
@client_manager_required
def api_update_address(address_id):
    body = request.get_json(force=True)
    try:
        addr = update_address(address_id, body)
        return jsonify({"ok": True, "address": addr})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/clients/<int:client_id>", methods=["DELETE"])
@client_manager_required
def api_delete_client(client_id):
    try:
        deleted = delete_client(client_id)
        return jsonify({"ok": True, "client": deleted})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/clients/bulk-move", methods=["POST"])
@client_manager_required
def api_bulk_move_clients():
    body = request.get_json(force=True)
    ids = body.get("client_ids", [])
    city = body.get("city", "")
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
        return jsonify({"ok": False, "error": "client_ids must be a list of integers"}), 400
    if not ids:
        return jsonify({"ok": False, "error": "No clients selected"}), 400
    try:
        count = bulk_update_clients_city(ids, city)
        return jsonify({"ok": True, "updated": count})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/clients/bulk-business-unit", methods=["POST"])
@client_manager_required
def api_bulk_business_unit():
    """Set the business unit of the selected clients, or (without `business_unit`) confirm the guessed ones as shown."""
    body = request.get_json(force=True, silent=True) or {}
    ids = body.get("client_ids", [])
    if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        return jsonify({"ok": False, "error": "client_ids must be a list of integers"}), 400
    if not ids:
        return jsonify({"ok": False, "error": "No clients selected"}), 400
    from order_engine import bulk_set_business_unit
    try:
        return jsonify({"ok": True, "updated": bulk_set_business_unit(ids, body.get("business_unit"))})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception:
        app.logger.exception("bulk business unit failed")
        return jsonify({"ok": False, "error": "Could not update the clients. Nothing is lost: try again."}), 500


@app.route("/api/admin/clients/import/template")
@client_manager_required
def api_client_import_template():
    from client_import import build_template_workbook
    return send_file(build_template_workbook(),
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     as_attachment=True, download_name="icestasy-client-import-template.xlsx")


@app.route("/api/admin/clients/import/preview", methods=["POST"])
@client_manager_required
def api_client_import_preview():
    """Validate an uploaded .xlsx/.csv and classify each row. Writes nothing."""
    from client_import import preview_import
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "Choose a file to upload"}), 400
    try:
        return jsonify({"ok": True, **preview_import(f.filename, f.read())})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception:
        app.logger.exception("client import preview failed")
        return jsonify({"ok": False, "error": "Could not read that file. Use the template and try again."}), 500


@app.route("/api/admin/clients/import/commit", methods=["POST"])
@client_manager_required
def api_client_import_commit():
    """Insert one batch (<= 100 rows) of rows that the preview classified as new."""
    from client_import import commit_batch
    body = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify({"ok": True, **commit_batch(body.get("rows"), registered_by=session["user_id"])})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception:
        app.logger.exception("client import commit failed")
        return jsonify({"ok": False, "error": "This batch failed. Nothing was lost: retry it, already-added rows are skipped."}), 500


@app.route("/api/admin/clients/bulk-delete", methods=["POST"])
@client_manager_required
def api_bulk_delete_clients():
    body = request.get_json(force=True)
    ids = body.get("client_ids", [])
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
        return jsonify({"ok": False, "error": "client_ids must be a list of integers"}), 400
    if not ids:
        return jsonify({"ok": False, "error": "No clients selected"}), 400
    try:
        result = bulk_delete_clients(ids)
        return jsonify({"ok": True, **result})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/dashboard/orders/<int:order_id>/invoice")
@finance_required
def api_order_invoice(order_id):
    from invoicing import build_invoice_pdf
    try:
        buf, filename = build_invoice_pdf(order_id, role=session.get("role"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 409
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=filename)


def _credit_note_roles(view):
    """Issuing a credit note, and listing or exporting them all: admin and accountant. Cancelling one and the scheme stay admin only."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("role") not in CREDIT_NOTE_ROLES:
            return jsonify({"ok": False, "error": "Only an admin or an accountant can issue credit notes"}), 403
        return view(*args, **kwargs)
    return wrapped


def _admin_only(view):
    """Credit notes move money: issuing or cancelling one is for admins only (region heads can view)."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("role") != "admin":
            return jsonify({"ok": False, "error": "Only an admin can issue or cancel credit notes"}), 403
        return view(*args, **kwargs)
    return wrapped


@app.route("/api/dashboard/orders/<int:order_id>/credit-notes")
@finance_required
def api_list_credit_notes(order_id):
    from order_engine import list_credit_notes, credit_note_context
    try:
        return jsonify({"ok": True, "credit_notes": list_credit_notes(order_id), **credit_note_context(order_id)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/dashboard/orders/<int:order_id>/credit-notes", methods=["POST"])
@_credit_note_roles
def api_issue_credit_note(order_id):
    from order_engine import issue_credit_note
    body = request.get_json(silent=True) or {}
    try:
        cn = issue_credit_note(order_id, body.get("reason"), session["user_id"], role=session.get("role"),
                               pct=body.get("pct"), amount=body.get("amount"))
        return jsonify({"ok": True, "credit_note": cn})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/credit-notes")
@_credit_note_roles
def api_credit_notes_all():
    from order_engine import list_credit_notes_all
    try:
        data = list_credit_notes_all(request.args.get("from_date"), request.args.get("to_date"),
                                     request.args.get("status"), request.args.get("q"), request.args.get("bu"))
        return jsonify({"ok": True, **data})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/credit-notes/summary")
@finance_required
def api_credit_notes_summary():
    from order_engine import credit_note_summary
    try:
        return jsonify({"ok": True, "by_order": {str(k): v for k, v in credit_note_summary().items()}})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/credit-notes/export")
@_credit_note_roles
def api_credit_notes_export():
    from order_engine import list_credit_notes_all
    from reports import build_credit_notes_workbook
    try:
        data = list_credit_notes_all(request.args.get("from_date"), request.args.get("to_date"),
                                     request.args.get("status"), request.args.get("q"), request.args.get("bu"))
        buf = build_credit_notes_workbook(data["notes"])
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return send_file(buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     as_attachment=True, download_name="credit-notes.xlsx")


@app.route("/api/scheme/preview")
@_admin_only
def api_scheme_preview():
    """The prompt-payment scheme run for a billing month (YYYY-MM), outlet by outlet. Issues nothing."""
    import scheme
    try:
        return jsonify({"ok": True, **scheme.preview_month(request.args.get("month", ""))})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/scheme/issue", methods=["POST"])
@_admin_only
def api_scheme_issue():
    """Issue the month's scheme credit notes (admin only, after the last payment deadline)."""
    import scheme
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **scheme.issue_month(body.get("month", ""), session["user_id"], body.get("client_ids"))})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/credit-notes/<int:cn_id>/cancel", methods=["POST"])
@_admin_only
def api_cancel_credit_note(cn_id):
    from order_engine import cancel_credit_note
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, "credit_note": cancel_credit_note(cn_id, body.get("reason"), session["user_id"])})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/credit-notes/<int:cn_id>/pdf")
@finance_required
def api_credit_note_pdf(cn_id):
    from credit_notes import build_credit_note_pdf
    try:
        buf, filename = build_credit_note_pdf(cn_id, role=session.get("role"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 409
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=filename)


@app.route("/api/tally/credit-notes")
@tally_api_key_required
def api_tally_credit_notes():
    from order_engine import list_tally_credit_notes
    try:
        notes = list_tally_credit_notes(from_date=request.args.get("from_date"), to_date=request.args.get("to_date"))
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"creditNotes": notes})


@app.route("/api/tally/sales")
@tally_api_key_required
def api_tally_sales():
    from_date = request.args.get("from_date")
    to_date = request.args.get("to_date")
    try:
        sales = list_tally_sales(from_date=from_date, to_date=to_date)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"commercialSale": sales})


TALLY_MAX_VOUCHERS = 2000
TALLY_MAX_RECEIPTS = 500
TALLY_MAX_UPLOAD = 8 * 1024 * 1024


@app.route("/api/tally/vouchers", methods=["POST"])
@tally_api_key_required
def api_tally_vouchers():
    """The Tally agent sends the sales vouchers it read from Tally; each is matched to its order by the narration."""
    from tally_sync import sync_vouchers
    data = request.get_json(silent=True) or {}
    rows = data.get("vouchers")
    company = str(data.get("company") or "").strip()
    if not company or not isinstance(rows, list) or len(rows) > TALLY_MAX_VOUCHERS:
        return jsonify({"ok": False, "error": f"Send a company and up to {TALLY_MAX_VOUCHERS} vouchers"}), 400
    try:
        return jsonify(sync_vouchers([r for r in rows if isinstance(r, dict)], company, commit=True))
    except Exception:
        return jsonify({"ok": False, "error": "Could not save the vouchers"}), 500


@app.route("/api/admin/tally/match-upload", methods=["POST"])
def api_tally_match_upload():
    """Admin: upload a Tally Day Book / voucher register XML export. Without commit=1 it only shows what would match."""
    if session.get("role") not in TALLY_WRITE_ROLES:
        return jsonify({"ok": False, "error": "Only an admin or an accountant can upload a Tally export"}), 403
    from tally_agent.tally_register import parse_register_xml
    from tally_sync import sync_vouchers
    f = request.files.get("file")
    company = (request.form.get("company") or "").strip()
    if not f or not company:
        return jsonify({"ok": False, "error": "Choose the Tally export file and type the company name as it is in Tally"}), 400
    raw = f.read(TALLY_MAX_UPLOAD + 1)
    if len(raw) > TALLY_MAX_UPLOAD:
        return jsonify({"ok": False, "error": "File too large"}), 413
    try:
        rows = [r for r in parse_register_xml(raw) if r["narration"].lower().startswith("order desk")]
    except Exception:
        return jsonify({"ok": False, "error": "That is not a Tally voucher export (XML)"}), 400
    if not rows:
        return jsonify({"ok": False, "error": "No vouchers made from Order Desk were found in that file"}), 400
    try:
        return jsonify(sync_vouchers([{**r, "amount": str(r["amount"]) if r["amount"] is not None else None} for r in rows],
                                     company, commit=request.form.get("commit") == "1"))
    except Exception:
        return jsonify({"ok": False, "error": "Could not match the vouchers"}), 500


@app.route("/api/tally/receipts", methods=["POST"])
@tally_api_key_required
def api_tally_receipts():
    """The Tally agent sends the Receipt vouchers it read: each becomes a client receipt (see tally_receipts.py)."""
    from tally_receipts import sync_receipts
    data = request.get_json(silent=True) or {}
    rows = data.get("receipts")
    company = str(data.get("company") or "").strip()
    if not company or not isinstance(rows, list) or len(rows) > TALLY_MAX_RECEIPTS:
        return jsonify({"ok": False, "error": f"Send a company and up to {TALLY_MAX_RECEIPTS} receipts"}), 400
    try:
        return jsonify(sync_receipts([r for r in rows if isinstance(r, dict)], company, commit=True))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception:
        app.logger.exception("tally receipts failed")
        return jsonify({"ok": False, "error": "Could not save the receipts"}), 500


@app.route("/api/tally/heartbeat", methods=["POST"])
@tally_api_key_required
def api_tally_heartbeat():
    """The Tally agent reports after every run: which companies it could read. Shown in the Tally panel."""
    from tally_agent_status import record_heartbeat
    try:
        return jsonify(record_heartbeat(request.get_json(silent=True) or {}))
    except Exception:
        app.logger.exception("tally heartbeat failed")
        return jsonify({"ok": False, "error": "Could not save the report"}), 500


@app.route("/api/admin/tally/receipts-upload", methods=["POST"])
def api_tally_receipts_upload():
    """Admin or accountant: upload a Tally Day Book XML; its Receipt vouchers become client receipts. Without commit=1 it only reports."""
    if session.get("role") not in TALLY_WRITE_ROLES:
        return jsonify({"ok": False, "error": "Only an admin or an accountant can upload a Tally export"}), 403
    from tally_agent.tally_register import parse_register_xml
    from tally_receipts import sync_receipts
    f = request.files.get("file")
    company = (request.form.get("company") or "").strip()
    if not f or not company:
        return jsonify({"ok": False, "error": "Choose the Tally export file and type the company name as it is in Tally"}), 400
    raw = f.read(TALLY_MAX_UPLOAD + 1)
    if len(raw) > TALLY_MAX_UPLOAD:
        return jsonify({"ok": False, "error": "File too large"}), 413
    try:
        rows = [r for r in parse_register_xml(raw) if (r.get("voucher_type") or "").lower().startswith("receipt")]
    except Exception:
        return jsonify({"ok": False, "error": "That is not a Tally voucher export (XML)"}), 400
    if not rows:
        return jsonify({"ok": False, "error": "No Receipt vouchers were found in that file"}), 400
    rows = [{**r, "amount": str(r["amount"]) if r["amount"] is not None else None} for r in rows]
    try:
        out = None
        for i in range(0, len(rows), TALLY_MAX_RECEIPTS):
            part = sync_receipts(rows[i:i + TALLY_MAX_RECEIPTS], company, commit=request.form.get("commit") == "1")
            if out is None:
                out = part
            else:
                for k, v in part["summary"].items():
                    out["summary"][k] += v
                out["review"] = (out["review"] + part["review"])[:100]
        return jsonify(out)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception:
        app.logger.exception("tally receipts upload failed")
        return jsonify({"ok": False, "error": "Could not read the receipts"}), 500


@app.route("/api/payments/tally-review")
def api_tally_receipt_review():
    """Receipt vouchers from Tally that need a person: an unknown client name, or a payment that may already be entered."""
    if session.get("role") not in TALLY_VIEW_ROLES:
        return jsonify({"ok": False, "error": "forbidden"}), 403
    from tally_receipts import list_review
    try:
        return jsonify({"ok": True, "items": list_review("open")})
    except Exception:
        return jsonify({"ok": False, "items": [], "error": "Could not load the list"}), 500


@app.route("/api/payments/tally-review/<int:review_id>/resolve", methods=["POST"])
def api_tally_receipt_review_resolve(review_id):
    if session.get("role") not in TALLY_WRITE_ROLES:
        return jsonify({"ok": False, "error": "Only an admin or an accountant can do this"}), 403
    from tally_receipts import resolve_review
    body = request.get_json(silent=True) or {}
    try:
        rid = body.get("receipt_id")
        return jsonify({"ok": True, **resolve_review(review_id, str(body.get("action") or ""), session["user_id"],
                                                     int(rid) if rid not in (None, "") else None)})
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception:
        app.logger.exception("tally receipt review failed")
        return jsonify({"ok": False, "error": "Could not save. Try again."}), 500


@app.route("/api/tally/match-report")
def api_tally_match_report():
    # Every company's vouchers and unbilled orders, so not for region heads or the sales team.
    if session.get("role") not in TALLY_VIEW_ROLES:
        return jsonify({"error": "forbidden"}), 403
    from tally_sync import match_report
    try:
        return jsonify(match_report(company=request.args.get("company") or None))
    except Exception:
        return jsonify({"ok": False, "error": "Could not load the Tally match report"}), 500


def _tally_roles_required(roles):
    def deco(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if session.get("role") not in roles:
                return jsonify({"ok": False, "error": "Not allowed"}), 403
            return view(*args, **kwargs)
        return wrapped
    return deco


@app.route("/api/tally/batches")
@_tally_roles_required(TALLY_VIEW_ROLES)
def api_tally_batches():
    from tally_batches import overview
    from mailer import mail_configured
    try:
        return jsonify({**overview(), "mail_configured": mail_configured(),
                        "can_change": session.get("role") in TALLY_WRITE_ROLES})
    except Exception:
        return jsonify({"ok": False, "error": "Could not load the Tally export"}), 500


@app.route("/api/tally/agent-status")
@_tally_roles_required(TALLY_VIEW_ROLES)
def api_tally_agent_status():
    from tally_agent_status import agent_status
    try:
        return jsonify({"ok": True, **agent_status()})
    except Exception:
        return jsonify({"ok": False, "error": "Could not load the agent status"}), 500


@app.route("/api/tally/batches", methods=["POST"])
@_tally_roles_required(TALLY_WRITE_ROLES)
def api_tally_batch_create():
    """Make the Tally file for every order waiting now."""
    from tally_batches import create_batch
    result = create_batch(session.get("user_id"), "manual")
    return jsonify(result), (200 if result.get("ok") else 422)


@app.route("/api/tally/export-since", methods=["POST"])
@_tally_roles_required(TALLY_WRITE_ROLES)
def api_tally_export_since():
    """Orders created before this day are never put in a Tally batch (they are already in Tally)."""
    from tally_batches import set_export_since
    try:
        d = date.fromisoformat(str((request.get_json(silent=True) or {}).get("since") or "")[:10])
    except ValueError:
        return jsonify({"ok": False, "error": "Choose a date"}), 400
    set_export_since(d)
    return jsonify({"ok": True, "since": d.isoformat()})


@app.route("/api/tally/batches/<int:batch_id>/download")
@_tally_roles_required(TALLY_VIEW_ROLES)
def api_tally_batch_download(batch_id):
    from tally_batches import batch_download
    import io
    found = batch_download(batch_id)
    if not found:
        return jsonify({"ok": False, "error": "No file in that batch"}), 404
    name, data, mimetype = found
    return send_file(io.BytesIO(data), mimetype=mimetype, as_attachment=True, download_name=name)


@app.route("/api/admin/audit-log")
@strict_admin_required
def api_audit_log():
    """The Activity page: who changed what, newest first. Admin only."""
    from audit_viewer import list_audit
    try:
        return jsonify(list_audit(kind=request.args.get("kind", "activity"), from_date=request.args.get("from"),
                                  to_date=request.args.get("to"), q=request.args.get("q"), page=request.args.get("page", 1)))
    except ValueError:
        return jsonify({"ok": False, "error": "Check the dates"}), 400
    except Exception:
        return jsonify({"ok": False, "error": "Could not load the activity log"}), 500


@app.route("/api/admin/backup")
@strict_admin_required
def api_admin_backup():
    """A zip of every Order Desk table as JSON, for the admin to keep. Read only. `?part=` (orders, money, setup)
    gives a smaller file when everything together is too big for one response."""
    import io
    import backup
    part = request.args.get("part", "all")
    try:
        from order_engine import _sb
        data, manifest = backup.build_backup(_sb(), part)
    except ValueError:
        return jsonify({"ok": False, "error": "Unknown part"}), 400
    except backup.BackupTooBig:
        return jsonify({"ok": False, "too_big": True, "parts": list(backup.PARTS),
                        "error": "Too big for one file. Download it in parts."}), 413
    except Exception:
        return jsonify({"ok": False, "error": "The backup could not be made. Nothing was saved or changed. Try again."}), 500
    log_audit("backup_downloaded", actor_auth_id=session.get("auth_user_id"), actor_role=session.get("role"),
              entity="backup", detail={"part": manifest["part"], "tables": len(manifest["tables"]),
                                       "rows": manifest["total_rows"], "bytes": manifest["bytes"]},
              ip=client_ip(request.headers, request.remote_addr))
    return send_file(io.BytesIO(data), mimetype="application/zip", as_attachment=True,
                     download_name=backup.file_name(manifest["part"]))


@app.route("/api/admin/backup/status")
@strict_admin_required
def api_admin_backup_status():
    """When the last backup was downloaded, so the Activity page can say if it is overdue."""
    import backup
    try:
        return jsonify({"ok": True, "last": backup.last_backup()})
    except Exception:
        return jsonify({"ok": False, "error": "Could not read the backup history"}), 500


@app.route("/api/cron/tally-batch")
def api_cron_tally_batch():
    """Called once a day by the Vercel scheduler (vercel.json). Makes the day's batch and sends the notice."""
    sent = request.headers.get("Authorization", "")
    if not CRON_SECRET or not hmac.compare_digest(sent.encode(), f"Bearer {CRON_SECRET}".encode()):
        return jsonify({"error": "unauthorized"}), 401
    from tally_batches import create_batch, changed_after_export, notice_text
    from mailer import send_mail
    result = create_batch(None, "auto")
    try:
        changed = changed_after_export()
    except Exception:
        changed = []
    subject, body = notice_text(result, os.environ.get("APP_BASE_URL", ""), changed)
    status = send_mail(subject, body)
    if result.get("batch_id"):
        try:
            from order_engine import _sb
            _sb().schema("sales").from_("tally_export_batches").update({"mail_status": status}).eq("id", result["batch_id"]).execute()
        except Exception:
            pass
    return jsonify({"ok": result.get("ok", False), "orders": result.get("order_count", 0), "mail": status})


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", port=5001, threaded=True)
