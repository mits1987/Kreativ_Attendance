"""ZKTeco biometric sync — fetches punches from EasyTime Pro and creates
Employee Checkin records in ERPNext.

Moved here from zkteco_checkins_sync so the logic lives in kreativ_attendance.
The ZKTeco Config doctype now lives in this app too.
"""
import base64
import json
import re
import time

import frappe
from frappe import _
from frappe.utils import today, now_datetime, get_datetime
from datetime import timedelta
import requests


JWT_CACHE_KEY = "zkteco_jwt_token"
ZKTECO_FAILURE_CACHE_KEY = "zkteco_failure_streak"
ROSTER_CACHE_KEY = "zkteco_roster"
ROSTER_CACHE_TTL = 3600  # roster names change rarely - cache for an hour
MAX_FAILURES = 15
CIRCUIT_RESET_SECONDS = 1800  # auto-reset after 30 minutes


def _check_circuit_breaker():
    """Check if ZKTeco sync circuit breaker is tripped.
    Auto-resets after CIRCUIT_RESET_SECONDS so transient outages don't block sync all day."""
    data = frappe.cache().get_value(ZKTECO_FAILURE_CACHE_KEY) or {}
    if isinstance(data, dict):
        streak = data.get("streak", 0)
        tripped_at = data.get("tripped_at")
    else:
        streak = data
        tripped_at = None
    if streak >= MAX_FAILURES and tripped_at:
        elapsed = time.time() - tripped_at
        if elapsed > CIRCUIT_RESET_SECONDS:
            frappe.logger().info(f"ZKTeco circuit breaker auto-reset after {int(elapsed)}s")
            _reset_failure_streak()
            return False
    return streak >= MAX_FAILURES


def _increment_failure_streak():
    """Increment failure streak in cache."""
    data = frappe.cache().get_value(ZKTECO_FAILURE_CACHE_KEY) or {}
    if isinstance(data, dict):
        streak = data.get("streak", 0)
    else:
        streak = data
    frappe.cache().set_value(ZKTECO_FAILURE_CACHE_KEY, {
        "streak": streak + 1,
        "tripped_at": time.time() if streak + 1 >= MAX_FAILURES else (data.get("tripped_at") if isinstance(data, dict) else None),
    }, expires_in_sec=86400)


def _reset_failure_streak():
    """Reset failure streak on successful sync."""
    frappe.cache().delete_value(ZKTECO_FAILURE_CACHE_KEY)


def _heartbeat(fieldname, value):
    """Write a machine-updated field on the ZKTeco Config Single.

    `update_modified=False` leaves the document's `modified` timestamp alone.

    WHY: the scheduler refreshes these fields every few minutes (`last_sync`
    on every sync, `token` on every re-auth). If they bumped `modified`,
    every open ZKTeco Config form would immediately be stale, and Frappe
    refuses to run any document method on it with

        "ZKTeco Config has been modified after you have opened it.
         Please refresh to get the latest document."

    which broke the "Test Connection" button for anyone who left the page
    open for more than a few minutes.

    A real edit by a human still bumps `modified` normally — only the
    machine heartbeat goes through here.
    """
    frappe.db.set_single_value(
        "ZKTeco Config", fieldname, value, update_modified=False
    )


def _disable_sync():
    """Disable ZKTeco sync in config after circuit breaker trips."""
    frappe.db.set_single_value("ZKTeco Config", "enable_sync", 0)
    frappe.db.commit()
    frappe.log_error(
        f"ZKTeco sync disabled after {MAX_FAILURES} consecutive failures. "
        f"Check connectivity to server {frappe.get_single('ZKTeco Config').server_ip}:{frappe.get_single('ZKTeco Config').server_port} "
        f"and re-enable manually in ZKTeco Config.",
        "ZKTeco Circuit Breaker"
    )

# punch_state -> ERPNext log_type. Direction is preserved even for Break /
# Overtime states so pairing still works after HR confirms the intent.
PUNCH_STATE_TO_LOG_TYPE = {
    "0": "IN",
    "1": "OUT",
    "2": "OUT",   # Break Out — flagged, HR must confirm
    "3": "IN",    # Break In  — flagged, HR must confirm
    "4": "IN",    # Overtime In  — flagged
    "5": "OUT",   # Overtime Out — flagged
}
NON_STANDARD_STATES = {"2", "3", "4", "5"}


def _get_jwt_payload(token: str) -> dict:
    """Decode JWT payload (middle segment) without cryptographic verification.
    Returns dict or empty dict on failure."""
    try:
        segments = token.split(".")
        if len(segments) < 2:
            return {}
        payload = segments[1]
        # Fix base64url padding
        padding = 4 - len(payload) % 4
        if padding != 4:
            payload += "=" * padding
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def _cache_jwt_token(token: str, token_type: str):
    """Store JWT in Frappe cache with TTL matching the token's exp claim.
    Falls back to 23 hours if exp can't be decoded."""
    ttl = 23 * 3600  # default fallback
    payload = _get_jwt_payload(token)
    exp = payload.get("exp")
    if exp:
        ttl = max(300, int(exp) - int(time.time()) - 120)  # 2 min safety buffer
    frappe.cache().set_value(JWT_CACHE_KEY, {"token": token, "type": token_type}, expires_in_sec=ttl)


def get_jwt_token():
    """Get a JWT access token, cached across sync cycles.

    Returns (token, token_type) tuple where token_type is 'JWT' or 'Token'.
    Checks Frappe cache first; only fetches from EasyTime Pro when the
    cached token has expired."""
    cached = frappe.cache().get_value(JWT_CACHE_KEY)
    if cached:
        return cached["token"], cached["type"]

    cfg = frappe.get_single("ZKTeco Config")
    server_ip = cfg.server_ip
    server_port = cfg.server_port
    username = cfg.username
    password = cfg.get_password("password")

    if not all([server_ip, server_port, username, password]):
        frappe.throw(_("Please configure server IP, port, username, and password in ZKTeco Config."))

    # Try JWT endpoint first (EasyTime Pro / ZKBio)
    try:
        resp = requests.post(
            f"http://{server_ip}:{server_port}/api/jwt-api-token-auth/",
            json={"username": username, "password": password},
            timeout=15,
        )
        if resp.ok:
            data = resp.json()
            access = data.get("access", "")
            if access:
                _cache_jwt_token(access, "JWT")
                return access, "JWT"
    except Exception:
        pass

    # Fallback to basic token endpoint
    try:
        resp = requests.post(
            f"http://{server_ip}:{server_port}/api-token-auth/",
            json={"username": username, "password": password},
            timeout=15,
        )
        resp.raise_for_status()
        token = resp.json().get("token", "")
        _cache_jwt_token(token, "Token")
        return token, "Token"
    except Exception as e:
        frappe.throw(_("Could not authenticate with ZKTeco server: {0}").format(str(e)))


def fetch_zkteco_transactions(cfg, start_time, end_time, token=None, token_type="Token",
                              raise_on_error=False):
    """Fetch transactions from EasyTime Pro API with pagination.

    The JWT can expire in the middle of a long pagination walk. A 401 there
    used to abort the whole fetch and return an empty list, which the sync
    then treated as "nothing to import" - the punches were silently skipped
    until the lookback window came round again. On a 401 the cached token is
    dropped, a new one is fetched and the same page is retried.

    `raise_on_error=True` re-raises instead of returning an empty list. An
    empty list and a failed fetch look identical to the caller, and "the
    device has no punches" and "the device is unreachable" must never be
    confused - the reconciler uses this to tell them apart.
    """
    server_ip = cfg.server_ip
    server_port = cfg.server_port
    if not token:
        token, token_type = get_jwt_token()

    base_url = f"http://{server_ip}:{server_port}/iclock/api/transactions/"

    def _headers(tok, ttype):
        return {
            "Content-Type": "application/json",
            "Authorization": f"{ttype} {tok}",
        }

    headers = _headers(token, token_type)

    params = {
        "start_time": start_time.strftime("%Y-%m-%d %H:%M:%S"),
        "end_time": end_time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    try:
        all_transactions = []
        page = 1
        page_size = 100

        while True:
            params["page"] = page
            params["page_size"] = page_size
            resp = requests.get(base_url, headers=headers, params=params, timeout=30)

            if resp.status_code == 401:
                # token expired mid-walk - get a fresh one and retry this page
                frappe.cache().delete_value(JWT_CACHE_KEY)
                token, token_type = get_jwt_token()
                headers = _headers(token, token_type)
                resp = requests.get(base_url, headers=headers, params=params, timeout=30)

            resp.raise_for_status()

            data = resp.json()

            if isinstance(data, dict) and "data" in data:
                records = data["data"]
                all_transactions.extend(records)
                # Stop on the server's own "no more pages" signal. Breaking on
                # `len(records) < page_size` instead would silently drop every
                # row past the first page whenever the server caps the page
                # size below what we asked for - which is exactly how punches
                # go missing without anybody noticing.
                if not data.get("next"):
                    break
                page += 1
            elif isinstance(data, dict) and "results" in data:
                records = data["results"]
                all_transactions.extend(records)
                if not data.get("next"):
                    break
                page += 1
            elif isinstance(data, list):
                return data
            else:
                break

        return all_transactions

    except Exception as e:
        frappe.log_error(f"Failed to fetch ZKTeco transactions: {str(e)}", "ZKTeco API Error")
        if raise_on_error:
            raise
        return []


def fetch_zkteco_roster(cfg, token=None, token_type="Token"):
    """Fetch the EasyTime Pro personnel roster.

    The transactions endpoint carries no names at all (first_name/last_name are
    always null there), so the personnel roster is the only place where the real
    name of a device employee lives.

    Returns {emp_code: {"first_name", "last_name", "department", "gender",
    "hire_date", "birthday"}}. Empty dict when the device is unreachable.
    """
    if not token:
        token, token_type = get_jwt_token()

    base_url = f"http://{cfg.server_ip}:{cfg.server_port}/personnel/api/employees/"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"{token_type} {token}",
    }

    roster = {}
    page, page_size = 1, 100
    try:
        while True:
            resp = requests.get(
                base_url,
                headers=headers,
                params={"page": page, "page_size": page_size},
                timeout=30,
            )
            resp.raise_for_status()
            payload = resp.json()

            records = payload.get("data") if isinstance(payload, dict) else payload
            if not records:
                break

            for rec in records:
                code = str(rec.get("emp_code") or "").strip()
                if not code:
                    continue
                dept = rec.get("department") or {}
                roster[code] = {
                    "first_name": (rec.get("first_name") or "").strip(),
                    "last_name": (rec.get("last_name") or "").strip(),
                    "department": dept.get("dept_name") if isinstance(dept, dict) else dept,
                    "gender": (rec.get("gender") or "").strip(),
                    "hire_date": (rec.get("hire_date") or "").strip(),
                    "birthday": (rec.get("birthday") or "").strip(),
                    "mobile": (rec.get("mobile") or "").strip(),
                }

            has_next = bool(payload.get("next")) if isinstance(payload, dict) else False
            if not has_next and len(records) < page_size:
                break
            page += 1
    except Exception as e:
        frappe.log_error(f"Failed to fetch ZKTeco roster: {str(e)}", "ZKTeco Roster API Error")
        return {}

    return roster


def get_device_roster(cfg=None, use_cache=True):
    """Roster with a short-lived cache so a sync run does not re-fetch it per punch."""
    if use_cache:
        cached = frappe.cache().get_value(ROSTER_CACHE_KEY)
        if cached:
            return cached

    cfg = cfg or frappe.get_single("ZKTeco Config")
    roster = fetch_zkteco_roster(cfg)
    if roster:
        frappe.cache().set_value(ROSTER_CACHE_KEY, roster, expires_in_sec=ROSTER_CACHE_TTL)
    return roster


def _name_part(value):
    """Lowercase, ascii-only fragment usable in an email local part."""
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def build_user_email(first_name, last_name):
    """Company convention: first_last@kreativ.com (alizz_shahi@kreativ.com)."""
    local = "_".join(x for x in (_name_part(first_name), _name_part(last_name)) if x)
    return f"{local}@kreativ.com" if local else None


def _roster_gender(value):
    """Device gender (M/F) -> ERPNext Gender link."""
    mapping = {"M": "Male", "F": "Female"}
    gender = mapping.get((value or "").strip().upper())
    if gender and frappe.db.exists("Gender", gender):
        return gender
    return "Other" if frappe.db.exists("Gender", "Other") else None


def _roster_department(dept_name):
    """Map a device department name to an ERPNext Department link (if it exists)."""
    if not dept_name:
        return None
    return frappe.db.get_value("Department", {"department_name": dept_name}, "name")


def _default_company():
    companies = frappe.get_all("Company", filters={"is_group": 0}, pluck="name", limit=1)
    if not companies:
        companies = frappe.get_all("Company", pluck="name", limit=1)
    return companies[0] if companies else None


def auto_create_employee_from_transaction(transaction):
    """Auto-create Employee (and optionally User) from ZKTeco transaction.

    The real name comes from the device roster (/personnel/api/employees/),
    never from the transaction payload - transactions carry no names.
    Returns employee name if created/found, None if auto-creation is disabled or fails.
    """
    emp_code = str(transaction.get("emp_code") or "").strip()
    if not emp_code:
        return None

    cfg = frappe.get_single("ZKTeco Config")
    
    # Check if auto-creation is enabled
    if not cfg.get("auto_create_employee"):
        return None

    # Check ignore codes
    ignore_codes = [c.strip() for c in (cfg.get("auto_create_ignore_codes") or "").split(",") if c.strip()]
    if emp_code in ignore_codes:
        frappe.log_error(f"Auto-create skipped for ignored code: {emp_code}", "ZKTeco Auto-Creation")
        return None

    # Check lookback days - only create if punch is within lookback period
    lookback_days = int(cfg.get("auto_create_lookback_days") or 30)
    punch_time = transaction.get("punch_time")
    if punch_time:
        punch_dt = get_datetime(punch_time)
        if punch_dt < get_datetime(f"{today()} 00:00:00") - timedelta(days=lookback_days):
            frappe.log_error(
                f"Auto-create skipped for {emp_code}: punch time {punch_time} older than {lookback_days} days",
                "ZKTeco Auto-Creation"
            )
            return None

    # Check if employee already exists (double-check after config read)
    roster = get_device_roster(cfg)
    existing = find_employee_by_code(emp_code, roster)
    if existing:
        return existing

    person = (roster or {}).get(emp_code) or {}
    first_name = (person.get("first_name") or transaction.get("first_name") or "").strip()
    last_name = (person.get("last_name") or transaction.get("last_name") or "").strip()

    if not first_name and not last_name:
        # No name on the roster and none on the transaction: never create a
        # placeholder "Employee <code>" record - it pollutes HR and payroll.
        frappe.log_error(
            f"Auto-create skipped for {emp_code}: device roster has no name for this code",
            "ZKTeco Auto-Creation"
        )
        return None

    employee_name = f"{first_name} {last_name}".strip()

    try:
        # Create User first if auto_create_user is enabled
        user_name = None
        if cfg.get("auto_create_user"):
            user_email = build_user_email(first_name, last_name)
            if user_email:
                existing_user = frappe.db.get_value("User", {"email": user_email}, "name")
                if existing_user:
                    # link the existing user unless another active employee owns it
                    owner = frappe.db.get_value(
                        "Employee", {"user_id": existing_user, "status": "Active"}, "name"
                    )
                    if owner:
                        frappe.log_error(
                            f"User {user_email} is already linked to employee {owner} - "
                            f"not linking it to the auto-created employee for code {emp_code}",
                            "ZKTeco Auto-Creation"
                        )
                    else:
                        user_name = existing_user
                else:
                    user = frappe.get_doc({
                        "doctype": "User",
                        "email": user_email,
                        "first_name": first_name,
                        "last_name": last_name,
                        "enabled": 1,
                        "user_type": "Website User",
                        "roles": [{"role": "Employee"}],
                    })
                    user.insert(ignore_permissions=True)
                    frappe.db.commit()
                    user_name = user.name

        # Create Employee - don't set employee field (ERPNext auto-generates it from naming series)
        # Use attendance_device_id for matching with device emp_code
        emp = frappe.get_doc({
            "doctype": "Employee",
            "first_name": first_name,
            "last_name": last_name,
            "employee_name": employee_name,
            "user_id": user_name,  # Only set if User was created
            "attendance_device_id": emp_code,  # For future matching with device emp_code
            "status": "Active",
            "gender": _roster_gender(person.get("gender")) or "Other",
            "date_of_birth": person.get("birthday") or "1990-01-01",
            "date_of_joining": person.get("hire_date") or get_datetime(f"{today()} 00:00:00").date(),
            "company": _default_company(),
            "department": _roster_department(person.get("department")),
        })
        emp.insert(ignore_permissions=True)
        frappe.db.commit()

        frappe.log_error(
            f"Auto-created Employee {emp.name} ({employee_name}) for device code {emp_code}",
            "ZKTeco Auto-Creation"
        )

        # The face photo lives in the device's own photo table, not in the
        # roster, so it has to be fetched separately. `fresh=True` because a
        # person hired an hour ago is not in a photo index that was cached an
        # hour ago. A failure here must never undo the employee that was just
        # created.
        try:
            from kreativ_attendance.attendance.zkteco_photos import sync_employee_photo

            photo_status = sync_employee_photo(emp.name, emp_code, cfg, roster, fresh=True)
            if photo_status == "updated":
                frappe.log_error(
                    f"Attached the device profile photo to {emp.name} ({employee_name})",
                    "ZKTeco Auto-Creation",
                )
        except Exception as e:
            frappe.log_error(
                f"Could not attach the device profile photo for {emp.name}: {e}",
                "ZKTeco Auto-Creation",
            )

        return emp.name

    except Exception as e:
        frappe.log_error(f"Auto-creation failed for {emp_code}: {str(e)}", "ZKTeco Auto-Creation")
        return None


def find_employee_by_code(emp_code, roster=None):
    """Resolve a device emp_code to an Employee.

    attendance_device_id is the authoritative mapping (it survives an employee
    rename), so it is checked first. The HR-EMP-<code> name convention is only
    used as a fallback and only when the device roster agrees that it is the
    same person - otherwise a code could silently steal another employee's
    attendance.
    """
    emp_code = str(emp_code or "").strip()
    if not emp_code:
        return None

    if frappe.db.has_column("Employee", "attendance_device_id"):
        employee = frappe.db.get_value("Employee", {"attendance_device_id": emp_code}, "name")
        if employee:
            return employee

    # Legacy: employee/user_id equal to the raw code
    employee = frappe.db.get_value("Employee", {"employee": emp_code}, "name")
    if employee:
        return employee

    employee = frappe.db.get_value("Employee", {"user_id": emp_code}, "name")
    if employee:
        return employee

    # Imported employees follow the HR-EMP-<code> convention
    employee = frappe.db.get_value("Employee", {"name": f"HR-EMP-{emp_code}"}, "name")
    if employee:
        if roster is None:
            roster = get_device_roster()
        person = (roster or {}).get(emp_code) or {}
        device_name = f"{person.get('first_name', '')} {person.get('last_name', '')}".strip()
        erp_name = (frappe.db.get_value("Employee", employee, "employee_name") or "").strip()
        if device_name and erp_name and _same_person(device_name, erp_name):
            return employee
        frappe.log_error(
            f"Device code {emp_code} would map to {employee} ({erp_name}) but the roster "
            f"says '{device_name}' - not auto-linking",
            "ZKTeco Employee Mapping"
        )

    return None


def _same_person(a, b):
    """Compare two names ignoring case, spaces and punctuation."""
    clean = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())
    return clean(a) == clean(b)


def create_employee_checkin(transaction):
    """Create Employee Checkin record from a ZKTeco transaction.
    Returns 'new' if created, 'skip' if already exists, False on error."""
    try:
        emp_code = transaction.get("emp_code")
        punch_time = transaction.get("punch_time")
        punch_state = transaction.get("punch_state")
        device_id = transaction.get("terminal_alias") or transaction.get("terminal_sn")
        transaction_id = transaction.get("id")

        if not emp_code or not punch_time:
            frappe.log_error(
                f"Missing required fields in transaction: {transaction}",
                "ZKTeco Transaction Error",
            )
            return False

        employee = find_employee_by_code(emp_code)
        if not employee:
            # Try auto-creation if enabled in config
            employee = auto_create_employee_from_transaction(transaction)
            if not employee:
                frappe.log_error(
                    f"Employee not found for code: {emp_code}", "ZKTeco Employee Mapping"
                )
                return False

        if isinstance(punch_time, str):
            punch_datetime = get_datetime(punch_time)
        else:
            punch_datetime = punch_time

        # --- Punch state mapping (see module docstring) -------------------
        state = str(punch_state) if punch_state is not None else ""
        log_type = PUNCH_STATE_TO_LOG_TYPE.get(state)
        if log_type is None:
            # Unknown state: keep the record (never lose a punch), best-guess
            # OUT only for "1", otherwise IN — and flag loudly.
            log_type = "OUT" if state == "1" else "IN"
            frappe.log_error(
                f"Unknown punch_state '{state}' for {employee} at {punch_datetime}. "
                f"Stored as {log_type}; verify on the device/EasyTime Pro.",
                "ZKTeco Unknown Punch State",
            )

        # Check if checkin already exists (by employee + time + device)
        # Search for device_id both with and without transaction_id suffix
        existing_checkin = frappe.db.exists(
            "Employee Checkin",
            {"employee": employee, "time": punch_datetime, "device_id": device_id},
        )
        if not existing_checkin:
            # Also try with the transaction_id suffix format
            if transaction_id:
                existing_checkin = frappe.db.exists(
                    "Employee Checkin",
                    {"employee": employee, "time": punch_datetime, "device_id": f"{device_id} (ZKTeco-{transaction_id})"},
                )
        if existing_checkin:
            return "skip"

        # Also check by transaction ID proximity (±5 seconds)
        if transaction_id:
            existing_by_id = frappe.db.get_value(
                "Employee Checkin",
                {
                    "device_id": ["like", f"{device_id}%"],
                    "employee": employee,
                    "time": [
                        "between",
                        [punch_datetime - timedelta(seconds=5), punch_datetime + timedelta(seconds=5)],
                    ],
                },
                "name",
            )
            if existing_by_id:
                return "skip"

        checkin = frappe.get_doc(
            {
                "doctype": "Employee Checkin",
                "employee": employee,
                "time": punch_datetime,
                "log_type": log_type,
                "device_id": (
                    f"{device_id} (ZKTeco-{transaction_id})" if transaction_id else device_id or "ZKTeco Device"
                ),
                "skip_auto_attendance": 0,
                # Preserve raw device state before insert — single write
                "punch_state_raw": state if frappe.db.has_column("Employee Checkin", "punch_state_raw") else None,
            }
        )
        checkin.insert(ignore_permissions=True)
        frappe.db.commit()

        # Non-standard states (Break/Overtime) are payroll-relevant: log so
        # they show up in Error Log even before the quality gate runs.
        if state in NON_STANDARD_STATES:
            labels = {"2": "Break Out", "3": "Break In",
                      "4": "Overtime In", "5": "Overtime Out"}
            frappe.log_error(
                f"{labels.get(state, state)} punch from {employee} at "
                f"{punch_datetime} (stored as {log_type}, checkin {checkin.name}). "
                f"Employee likely pressed the wrong key — confirm before payroll. "
                f"The quality gate will block month close until reviewed.",
                "ZKTeco Break/OT Punch",
            )

        return "new"

    except Exception as e:
        frappe.log_error(f"Error creating Employee Checkin: {str(e)}", "ZKTeco Checkin Creation")
        return False


def sync_zkteco_transactions():
    """Main sync — fetches punches from last_sync (with 6h overlap) and creates Employee Checkins."""
    # Circuit breaker check
    if _check_circuit_breaker():
        frappe.log_error(
            "ZKTeco sync skipped: circuit breaker open (too many consecutive failures)",
            "ZKTeco Circuit Breaker"
        )
        return

    cfg = frappe.get_single("ZKTeco Config")
    if not cfg.enable_sync:
        return

    try:
        current_time = now_datetime()

        # Use last_sync with 6-hour overlap instead of flat 7-day lookback
        last_sync = cfg.last_sync
        if last_sync:
            lookback_start = get_datetime(last_sync) - timedelta(hours=6)
        else:
            # First run: 7 days back
            lookback_start = get_datetime(f"{today()} 00:00:00") - timedelta(days=7)

        token_result = get_jwt_token()
        if not token_result or not token_result[0]:
            _increment_failure_streak()
            frappe.log_error("Could not obtain JWT token for ZKTeco sync", "ZKTeco Sync")
            return
        token, token_type = token_result

        # `raise_on_error=True` matters here. The fetch used to swallow a
        # device outage and return an empty list, and an empty list is
        # indistinguishable from "the device has no punches" - so a dead
        # device RESET the failure streak and the circuit breaker never
        # tripped. A failed read now counts as a failure.
        transactions = fetch_zkteco_transactions(
            cfg, lookback_start, current_time, token, token_type, raise_on_error=True
        )

        if transactions:
            new_count = 0
            skip_count = 0
            error_count = 0

            for transaction in transactions:
                try:
                    result = create_employee_checkin(transaction)
                    if result == "new":
                        new_count += 1
                    elif result == "skip":
                        skip_count += 1
                    else:
                        error_count += 1
                except Exception as e:
                    error_count += 1
                    frappe.log_error(
                        f"Error creating checkin for transaction {transaction}: {str(e)}",
                        "ZKTeco Sync Error",
                    )

            # Update last sync time and commit everything together.
            # See _heartbeat() for why `modified` is left alone.
            _heartbeat("last_sync", current_time)
            frappe.db.commit()

            frappe.logger().info(
                f"ZKTeco Sync completed: {new_count} new, {skip_count} skipped, {error_count} errors"
            )
            _reset_failure_streak()
        else:
            frappe.logger().info("ZKTeco Sync: No transactions found in lookback window")
            _reset_failure_streak()

    except Exception as e:
        _increment_failure_streak()
        data = frappe.cache().get_value(ZKTECO_FAILURE_CACHE_KEY) or {}
        streak = data.get("streak", 0) if isinstance(data, dict) else data
        frappe.log_error(
            f"ZKTeco sync failed (streak: {streak}): {str(e)}. "
            f"last_sync was NOT advanced, so the same window is read again "
            f"on the next run.",
            "ZKTeco Sync Fatal Error"
        )


def scheduled_sync():
    """Scheduled sync that respects the frequency setting in ZKTeco Config."""
    try:
        cfg = frappe.get_single("ZKTeco Config")
        if not cfg.enable_sync:
            return

        sync_seconds = int(cfg.seconds or 300)
        # Throttle unconditionally using cache-based timestamp
        last_run = frappe.cache().get_value("zkteco_last_sync_run")
        current_time = now_datetime()

        if last_run:
            time_diff = (current_time - get_datetime(last_run)).total_seconds()
            if time_diff < sync_seconds:
                return

        frappe.cache().set_value("zkteco_last_sync_run", current_time)

        sync_zkteco_transactions()

    except Exception as e:
        frappe.log_error(
            f"Scheduled ZKTeco sync failed: {str(e)}", "ZKTeco Scheduled Sync Error"
        )


# ---------------------------------------------------------------------------
# Test Connection override — replaces zkteco_checkins_sync's stale-token version
# ---------------------------------------------------------------------------

def _get_fresh_token():
    """Obtain a fresh auth token from the ZKTeco server (JWT or basic)."""
    cfg = frappe.get_single("ZKTeco Config")
    server_ip = cfg.server_ip
    server_port = cfg.server_port
    username = cfg.username
    password = cfg.get_password("password")

    if not all([server_ip, server_port, username, password]):
        return None, None, _("Missing server credentials in ZKTeco Config.")

    # Try JWT endpoint first
    try:
        resp = requests.post(
            f"http://{server_ip}:{server_port}/api/jwt-api-token-auth/",
            json={"username": username, "password": password},
            timeout=15,
        )
        if resp.ok:
            data = resp.json()
            access = data.get("access", "")
            if access:
                # Heartbeat write — see _heartbeat().
                _heartbeat("token", access)
                frappe.db.commit()
                return access, "JWT", None
    except Exception:
        pass

    # Fallback to basic token endpoint
    try:
        resp = requests.post(
            f"http://{server_ip}:{server_port}/api-token-auth/",
            json={"username": username, "password": password},
            timeout=15,
        )
        resp.raise_for_status()
        token = resp.json().get("token", "")
        if token:
            # Heartbeat write — see _heartbeat().
            _heartbeat("token", token)
            frappe.db.commit()
            return token, "Token", None
    except Exception as e:
        return None, None, str(e)

    return None, None, _("Could not authenticate with ZKTeco server.")


@frappe.whitelist()
def test_connection():
    """Fresh-auth test connection — replaces zkteco_checkins_sync's stale-token version."""
    cfg = frappe.get_single("ZKTeco Config")
    server_ip = cfg.server_ip
    server_port = cfg.server_port

    token, token_type, auth_error = _get_fresh_token()
    if not token:
        return {"ok": False, "error": auth_error}

    base_url = f"http://{server_ip}:{server_port}/iclock/api/transactions/"
    day = today()
    start_time = f"{day} 00:00:00"
    end_time = f"{day} 23:59:59"

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"{token_type} {token}",
    }
    params = {
        "start_time": start_time,
        "end_time": end_time,
    }

    try:
        resp = requests.get(base_url, headers=headers, params=params, timeout=15)

        if resp.ok:
            try:
                data = resp.json()

                formatted_transactions = []
                transaction_count = 0

                if isinstance(data, dict) and "data" in data:
                    transactions = data["data"]
                    transaction_count = data.get("count", len(transactions))
                elif isinstance(data, dict) and "results" in data:
                    transactions = data["results"]
                    transaction_count = len(transactions)
                elif isinstance(data, list):
                    transactions = data
                    transaction_count = len(transactions)
                else:
                    transactions = []

                for transaction in transactions[:5]:
                    try:
                        emp_code = transaction.get("emp_code")
                        punch_time = transaction.get("punch_time")
                        punch_state = transaction.get("punch_state")
                        device_id = transaction.get("terminal_alias") or transaction.get("terminal_sn")
                        first_name = transaction.get("first_name", "")
                        last_name = transaction.get("last_name", "") or ""
                        zkteco_name = f"{first_name} {last_name}".strip()

                        employee_name = zkteco_name
                        erpnext_employee = None
                        if emp_code:
                            employee = frappe.db.get_value(
                                "Employee", {"employee": emp_code}, ["name", "employee_name"]
                            )
                            if not employee:
                                employee = frappe.db.get_value(
                                    "Employee", {"user_id": emp_code}, ["name", "employee_name"]
                                )
                            if employee:
                                erpnext_employee = employee[0] if isinstance(employee, tuple) else employee
                                employee_name = (
                                    f"{employee[1]} (ERPNext)" if isinstance(employee, tuple) else f"{employee} (ERPNext)"
                                )

                        log_type = "OUT" if punch_state == "1" else "IN"

                        formatted_transactions.append({
                            "id": transaction.get("id"),
                            "employee_code": emp_code,
                            "employee_name": employee_name,
                            "erpnext_employee": erpnext_employee,
                            "punch_time": punch_time,
                            "log_type": log_type,
                            "device_id": device_id,
                            "zkteco_name": zkteco_name,
                        })
                    except Exception:
                        continue

                return {
                    "ok": True,
                    "status_code": resp.status_code,
                    "url": resp.url,
                    "total_transactions": transaction_count,
                    "transactions_preview": formatted_transactions,
                    "raw_sample": transactions[:2] if transactions else [],
                    "message": f"Found {transaction_count} transactions for {day}",
                }

            except json.JSONDecodeError as e:
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "error": f"Invalid JSON response: {str(e)}",
                    "raw_response": resp.text[:500],
                }
        else:
            return {
                "ok": False,
                "status_code": resp.status_code,
                "url": resp.url,
                "error": f"HTTP {resp.status_code}: {resp.text[:200]}",
            }

    except requests.RequestException as e:
        return {
            "ok": False,
            "error": f"Connection error: {str(e)}",
        }
