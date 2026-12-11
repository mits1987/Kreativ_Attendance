"""Maintenance helpers for the ZKTeco attendance sync.

Run with bench execute (all functions accept dry_run):

    bench --site <site> execute \
        kreativ_attendance.attendance.zkteco_maintenance.sync_roster_employees
    bench --site <site> execute \
        kreativ_attendance.attendance.zkteco_maintenance.backfill_device_punches \
        --kwargs "{'start_time': '2026-11-01 00:00:00', 'min_emp_code': 127}"
    bench --site <site> execute \
        kreativ_attendance.attendance.zkteco_maintenance.purge_phantom_checkins

Everything here is idempotent: running it twice must not change anything
the second time.
"""
from datetime import datetime, timedelta
import re

import frappe
from frappe.utils import get_datetime, now_datetime

from kreativ_attendance.attendance.zkteco_sync import (
    auto_create_employee_from_transaction,
    build_user_email,
    create_employee_checkin,
    fetch_zkteco_transactions,
    find_employee_by_code,
    get_device_roster,
    get_jwt_token,
    _same_person,
)

# device_id fragments that only ever appear on rows written by test scripts
TEST_DEVICE_MARKERS = ("Test Device", "TEST123", "ZKTeco-12345", "ZKTeco-99999")
# placeholder users written by the old auto-create (employee.<code>@...)
PLACEHOLDER_USER_RE = r"^employee\.[0-9]+@"
# device codes reserved for testing (999993 - 999999)
FAKE_DEVICE_CODE_PREFIX = "99999"

SHIFT_DOCTYPE = "KG Employee Attendance Shift"
# raw SQL needs the physical table name - the bare doctype name gets prefixed
SHIFT_TABLE = "tabKG Employee Attendance Shift"


def _device_codes():
    return {
        str(r[0]).strip(): r[1]
        for r in frappe.db.sql(
            "SELECT attendance_device_id, name FROM tabEmployee "
            "WHERE attendance_device_id IS NOT NULL AND attendance_device_id != ''"
        )
    }


def _sql_in(values):
    """Render a list of document names as a SQL IN (...) list.

    str(tuple([...])) leaves a trailing comma for single element lists, which
    is invalid SQL, so build the list by hand.
    """
    values = [v for v in (values or []) if v]
    if not values:
        return "NULL"
    return ", ".join("'" + str(v).replace("'", "''") + "'" for v in values)


def _delete_checkins(names):
    """Delete Employee Checkin rows (and any shift rows pointing at them)."""
    if not names:
        return 0
    frappe.db.sql(
        f"""UPDATE `{SHIFT_TABLE}` SET check_in_record = NULL, check_out_record = NULL
            WHERE check_in_record IN ({_sql_in(names)})
               OR check_out_record IN ({_sql_in(names)})"""
    )
    frappe.db.sql(f"DELETE FROM `tabEmployee Checkin` WHERE name IN ({_sql_in(names)})")
    return len(names)


def _delete_shifts_for(employees):
    if not employees:
        return 0
    frappe.db.sql(f"DELETE FROM `{SHIFT_TABLE}` WHERE employee IN ({_sql_in(employees)})")
    return len(employees)


def sync_roster_employees(dry_run=False):
    """Make sure every person on the device roster exists in ERPNext with the
    real name from the roster, and that their User is linked.

    Existing employees are updated in place so their attendance history stays
    attached. Placeholder employees (first_name == "Employee") also get their
    gender / date of birth / joining date / department from the roster.
    """
    cfg = frappe.get_single("ZKTeco Config")
    roster = get_device_roster(cfg, use_cache=False)
    report = {
        "roster_size": len(roster),
        "created": [],
        "updated": [],
        "unchanged": [],
        "users_created": [],
        "users_relinked": [],
        "users_deleted": [],
        "skipped": [],
    }

    for code in sorted(roster, key=lambda c: int(c) if c.isdigit() else 0):
        person = roster[code]
        first = (person.get("first_name") or "").strip()
        last = (person.get("last_name") or "").strip()
        if not first and not last:
            report["skipped"].append({"code": code, "reason": "no name on roster"})
            continue

        employee = find_employee_by_code(code, roster)
        if not employee:
            if dry_run:
                report["created"].append({"code": code, "name": f"{first} {last}".strip()})
                continue
            employee = auto_create_employee_from_transaction({"emp_code": code})
            if not employee:
                report["skipped"].append({"code": code, "reason": "auto-create failed"})
                continue
            report["created"].append({"code": code, "employee": employee, "name": f"{first} {last}".strip()})
            continue

        emp = frappe.get_doc("Employee", employee)
        was_placeholder = (
            not emp.first_name
            or emp.first_name == "Employee"
            or emp.employee_name.lower().startswith("employee ")
        )
        changes = []

        if was_placeholder:
            # auto-created placeholder - give it the real roster identity
            emp.first_name = first
            emp.last_name = last
            emp.employee_name = f"{first} {last}".strip()
            changes.append("name")
        elif not _same_person(f"{emp.first_name} {emp.last_name}", f"{first} {last}"):
            # hand-maintained employee whose name differs from the device
            # (spelling variants, nicknames) - report, never overwrite
            report.setdefault("name_mismatch", []).append(
                {
                    "employee": emp.name,
                    "code": code,
                    "erp_name": emp.employee_name,
                    "device_name": f"{first} {last}".strip(),
                }
            )

        if not emp.attendance_device_id:
            emp.attendance_device_id = code
            changes.append("attendance_device_id")

        # placeholder employees still carry the old hardcoded defaults
        if was_placeholder:
            if person.get("birthday"):
                emp.date_of_birth = person["birthday"]
                changes.append("date_of_birth")
            if person.get("hire_date"):
                emp.date_of_joining = person["hire_date"]
                changes.append("date_of_joining")
            gender = person.get("gender")
            if gender:
                mapped = {"M": "Male", "F": "Female"}.get(gender.upper())
                if mapped and frappe.db.exists("Gender", mapped):
                    emp.gender = mapped
                    changes.append("gender")
            department = person.get("department")
            if department:
                link = frappe.db.get_value("Department", {"department_name": department}, "name")
                if link:
                    emp.department = link
                    changes.append("department")

        old_user = emp.user_id
        user_email = build_user_email(first, last)
        if user_email and cfg.get("auto_create_user"):
            # An employee that already has a real user keeps it. Only an
            # auto-created placeholder (no user, or a placeholder user
            # employee.<code>@...) gets the properly named account - existing
            # staff without an account are reported, never provisioned here.
            if old_user and not _is_placeholder_user(old_user):
                pass
            elif was_placeholder:
                target_user = frappe.db.get_value("User", {"email": user_email}, "name")
                if not target_user:
                    if dry_run:
                        report["users_created"].append(user_email)
                    else:
                        target_user = _create_user(user_email, first, last)
                        report["users_created"].append(user_email)
                if target_user and target_user != old_user:
                    owner = frappe.db.get_value(
                        "Employee", {"user_id": target_user, "status": "Active"}, "name"
                    )
                    if owner and owner != emp.name:
                        report["skipped"].append(
                            {"code": code, "reason": f"user {user_email} already linked to {owner}"}
                        )
                    else:
                        emp.user_id = target_user
                        changes.append("user_id")
                        report["users_relinked"].append(
                            {"employee": emp.name, "from": old_user, "to": target_user}
                        )
            else:
                report.setdefault("no_user", []).append(
                    {"employee": emp.name, "code": code, "email": user_email}
                )

        if dry_run:
            if changes:
                report["updated"].append({"employee": emp.name, "changes": changes})
            else:
                report["unchanged"].append(emp.name)
            continue

        if changes:
            emp.save(ignore_permissions=True)
            report["updated"].append({"employee": emp.name, "changes": changes})
        else:
            report["unchanged"].append(emp.name)

        # drop the placeholder user once the employee points at the real one
        if old_user and old_user != emp.user_id and _is_placeholder_user(old_user):
            if not frappe.db.exists("Employee", {"user_id": old_user}):
                frappe.delete_doc("User", old_user, ignore_permissions=True, force=True)
                report["users_deleted"].append(old_user)

    if not dry_run:
        frappe.db.commit()
    return report


def _create_user(email, first, last):
    user = frappe.get_doc({
        "doctype": "User",
        "email": email,
        "first_name": first,
        "last_name": last,
        "enabled": 1,
        "user_type": "Website User",
        "roles": [{"role": "Employee"}],
    })
    user.insert(ignore_permissions=True)
    frappe.db.commit()
    return user.name


def _is_placeholder_user(user):
    email = frappe.db.get_value("User", user, "email")
    if not email:
        return False
    return bool(re.match(PLACEHOLDER_USER_RE, email))


def backfill_device_punches(
    start_time,
    end_time=None,
    min_emp_code=None,
    max_emp_code=None,
    dry_run=False,
):
    """Import punches for a date window, optionally limited to a device-id range.

    min_emp_code / max_emp_code filter on the device emp_code, so a backfill
    can be restricted to the employees that still need their history imported
    without touching anybody else's attendance.
    """
    cfg = frappe.get_single("ZKTeco Config")
    start = get_datetime(start_time)
    end = get_datetime(end_time) if end_time else now_datetime()

    token, token_type = get_jwt_token()
    transactions = fetch_zkteco_transactions(cfg, start, end, token, token_type)

    selected = []
    for t in transactions:
        code = str(t.get("emp_code") or "").strip()
        if not code.isdigit():
            continue
        value = int(code)
        if min_emp_code is not None and value < int(min_emp_code):
            continue
        if max_emp_code is not None and value > int(max_emp_code):
            continue
        selected.append(t)

    report = {
        "window": [str(start), str(end)],
        "fetched": len(transactions),
        "selected": len(selected),
        "codes": sorted({int(str(t["emp_code"])) for t in selected if str(t.get("emp_code", "")).isdigit()}),
        "new": 0,
        "skipped": 0,
        "errors": [],
    }
    if dry_run:
        return report

    for t in selected:
        try:
            result = create_employee_checkin(t)
        except Exception as e:
            report["errors"].append(f"{t.get('emp_code')} {t.get('punch_time')}: {e}")
            continue
        if result == "new":
            report["new"] += 1
        elif result == "skip":
            report["skipped"] += 1
        else:
            report["errors"].append(f"{t.get('emp_code')} {t.get('punch_time')}: {result}")

    frappe.db.commit()
    return report


def purge_test_attendance_data(dry_run=True):
    """Remove test/demo attendance rows, placeholder employees and users.

    Removes:
      * check-ins written against a test terminal (Test Device, ZKTeco-TEST123,
        ZKTeco-12345, ZKTeco-99999)
      * check-ins pointing at an employee row that no longer exists
      * employees whose device code is in the reserved 99999x test range
      * placeholder users (employee.<code>@...) that are no longer linked
    """
    report = {
        "checkins_test_terminal": [],
        "checkins_orphaned": [],
        "employees_fake": [],
        "users_placeholder": [],
        "shifts_deleted": 0,
    }

    for row in frappe.db.sql(
        "SELECT name, employee, device_id FROM `tabEmployee Checkin` "
        "WHERE device_id LIKE '%Test Device%' OR device_id LIKE '%TEST123%' "
        "OR device_id LIKE '%ZKTeco-12345%' OR device_id LIKE '%ZKTeco-99999%'"
    ):
        report["checkins_test_terminal"].append({"name": row[0], "employee": row[1], "device_id": row[2]})

    employees = {r[0] for r in frappe.db.sql("SELECT name FROM tabEmployee")}
    for row in frappe.db.sql("SELECT name, employee FROM `tabEmployee Checkin`"):
        if row[1] not in employees:
            report["checkins_orphaned"].append({"name": row[0], "employee": row[1]})

    for row in frappe.db.sql(
        "SELECT name, employee_name, attendance_device_id FROM tabEmployee "
        f"WHERE attendance_device_id LIKE '{FAKE_DEVICE_CODE_PREFIX}%'"
    ):
        report["employees_fake"].append(
            {"name": row[0], "employee_name": row[1], "device_id": row[2]}
        )

    for row in frappe.db.sql("SELECT name, email FROM tabUser"):
        if re.match(PLACEHOLDER_USER_RE, row[1] or "") and not frappe.db.exists(
            "Employee", {"user_id": row[0]}
        ):
            report["users_placeholder"].append({"name": row[0], "email": row[1]})

    if dry_run:
        return report

    # employees first: their shifts and check-ins go with them
    fake_emps = [e["name"] for e in report["employees_fake"]]
    report["shifts_deleted"] += _delete_shifts_for(fake_emps)

    checkin_names = [c["name"] for c in report["checkins_test_terminal"]] + [
        c["name"] for c in report["checkins_orphaned"]
    ]
    if fake_emps:
        checkin_names += frappe.db.sql(
            f"SELECT name FROM `tabEmployee Checkin` WHERE employee IN ({_sql_in(fake_emps)})"
        )
    checkin_names = list(dict.fromkeys(checkin_names))

    # any shift row still pointing at a doomed check-in has to go as well
    if checkin_names:
        frappe.db.sql(
            f"DELETE FROM `{SHIFT_TABLE}` WHERE check_in_record IN ({_sql_in(checkin_names)}) "
            f"OR check_out_record IN ({_sql_in(checkin_names)})"
        )
    _delete_checkins(checkin_names)

    for emp in fake_emps:
        try:
            frappe.delete_doc("Employee", emp, ignore_permissions=True, force=True)
        except Exception as e:
            frappe.log_error(f"Could not delete test employee {emp}: {e}", "ZKTeco Test Data Purge")

    for user in report["users_placeholder"]:
        try:
            frappe.delete_doc("User", user["name"], ignore_permissions=True, force=True)
        except Exception as e:
            frappe.log_error(f"Could not delete placeholder user {user['name']}: {e}", "ZKTeco Test Data Purge")

    frappe.db.commit()
    report["deleted_checkins"] = len(checkin_names)
    return report


def classify_divergent_rows(rows_by_tx, ledger, code_to_emp):
    """Classify our rows against the device ledger. Pure - no database.

    rows_by_tx:  {tx_id: [ {"name", "employee", "time"}, ... ]}
    ledger:      {tx_id: (device_code, device_punch_time)}
    code_to_emp: {device_code: employee}

    Returns (fabricated, restored, unresolved):
      fabricated - an invented copy of a transaction whose device version we
                   already hold. Safe to delete.
      restored   - a genuine device punch whose time was edited later, and
                   whose device version we do NOT hold. Must be put back to
                   the device's time, never deleted.
      unresolved - the device attributes the transaction to somebody else and
                   we do not hold their row. Not safe to delete or rewrite.
    """
    fabricated = []
    restored = []
    unresolved = []

    for txid, tx_rows in rows_by_tx.items():
        entry = ledger.get(txid)
        if not entry:
            continue
        code, punch_time = entry
        true_employee = code_to_emp.get(code)

        # Does the device's own version of this transaction exist here?
        truth_held = any(
            r["time"] == punch_time and (r["employee"] == true_employee or true_employee is None)
            for r in tx_rows
        )

        for r in tx_rows:
            if r["time"] == punch_time and r["employee"] == true_employee:
                continue  # exactly the device's row
            record = {
                "name": r["name"],
                "employee": r["employee"],
                "time": r["time"],
                "txid": txid,
                "device_code": code,
                "device_time": punch_time,
                "device_employee": true_employee,
            }
            if truth_held:
                fabricated.append(record)
            elif true_employee and r["employee"] == true_employee:
                restored.append(record)
            else:
                unresolved.append(record)

    return fabricated, restored, unresolved


def purge_fabricated_checkins(start_date, end_date=None, dry_run=True):
    """Reconcile device-styled check-ins against the device ledger.

    A row that carries a real device transaction id but disagrees with the
    device can mean two very different things, and the difference decides
    whether the row may be deleted:

      * FABRICATED DUPLICATE - an invented row copied a genuine transaction id
        and shifted its time. The genuine row is still in the table, so the
        invented one adds nothing and is safe to delete.

      * OVERWRITTEN GENUINE ROW - a real device punch whose time was edited
        later. The genuine row is GONE, so deleting it would destroy a real
        punch that is not held anywhere else.

    The old code deleted both. That is how 117 genuine punches were lost:
    a repair script had shifted a time, the purge "corrected" it by deleting
    the row, and the real punch was never restored.

    So the rule is now: a divergent row is only deleted when the device's own
    version of that transaction is ALREADY in the table. Otherwise the row is
    restored to the device's time and employee - never deleted.

    Returns a report with "fabricated" (deleted), "restored" and "unresolved".
    """
    cfg = frappe.get_single("ZKTeco Config")
    start = get_datetime(start_date)
    end = get_datetime(end_date) if end_date else now_datetime()

    token, token_type = get_jwt_token()
    transactions = fetch_zkteco_transactions(cfg, start, end, token, token_type)
    ledger = {str(t.get("id")): (str(t.get("emp_code")), str(t.get("punch_time"))) for t in transactions}

    code_to_emp = {}
    for code, employee in _device_codes().items():
        code_to_emp[code] = employee

    rows = frappe.db.sql(
        "SELECT name, employee, time, device_id FROM `tabEmployee Checkin` "
        "WHERE time BETWEEN %s AND %s AND device_id LIKE %s",
        (start, end, "%(ZKTeco-%"),
    )

    # Group our rows by transaction id.
    by_tx = {}
    for name, employee, when, device_id in rows:
        txid = device_id.split("(ZKTeco-")[-1].rstrip(")")
        by_tx.setdefault(txid, []).append({
            "name": name,
            "employee": employee,
            "time": str(when),
        })

    fabricated, restored, unresolved = classify_divergent_rows(by_tx, ledger, code_to_emp)

    report = {
        "window": [str(start), str(end)],
        "ledger_rows": len(ledger),
        "fabricated": fabricated,
        "restored": restored,
        "unresolved": unresolved,
    }
    if dry_run:
        return report

    # Restore the genuine rows that were overwritten.
    for record in restored:
        frappe.db.sql(
            "UPDATE `tabEmployee Checkin` SET time=%s WHERE name=%s",
            (record["device_time"], record["name"]),
        )
    if restored:
        frappe.db.commit()

    names = [f["name"] for f in fabricated]
    if names:
        frappe.db.sql(
            f"DELETE FROM `{SHIFT_TABLE}` WHERE check_in_record IN ({_sql_in(names)}) "
            f"OR check_out_record IN ({_sql_in(names)})"
        )
    report["deleted"] = _delete_checkins(names)
    frappe.db.commit()
    return report


def purge_phantom_checkins(tolerance_minutes=5, dry_run=True):
    """Delete check-ins that no device punch can account for.

    A check-in is a phantom when it carries a test marker (the row name or the
    device_id says TEST) but the device never recorded a punch for that
    employee within `tolerance_minutes` of it.

    The tolerance matters: rows like device_id="Test" that were typed in by
    hand for a real punch on the device are kept - the device punch is within
    a minute of them. Only rows with no matching device punch at all go.

    Returns the affected employee/months so the caller can rebuild the
    shifts that referenced the deleted rows.
    """
    cfg = frappe.get_single("ZKTeco Config")
    emp_to_code = {v: k for k, v in _device_codes().items()}

    candidates = frappe.db.sql(
        "SELECT name, employee, time, device_id FROM `tabEmployee Checkin` "
        "WHERE name LIKE '%TEST%' OR device_id LIKE '%TEST%' "
        "OR device_id IS NULL OR device_id = ''"
    )
    if not candidates:
        return {"candidates": 0, "phantoms": [], "kept": [], "deleted": 0,
                "affected_periods": []}

    times = [r[2] for r in candidates]
    months = sorted({str(r[2])[:7] for r in candidates})

    # Fetch the device ledger one month at a time. A single multi-month
    # window is one huge pagination walk and any hiccup in it makes
    # fetch_zkteco_transactions return an empty list, which would make every
    # candidate look like a phantom.
    token, token_type = get_jwt_token()
    punches = []
    for month in months:
        first = get_datetime(f"{month}-01 00:00:00")
        last_day = (get_datetime(f"{month}-01 00:00:00") + timedelta(days=32)).replace(day=1)
        window_start = first - timedelta(days=1)
        window_end = last_day + timedelta(days=1)
        for t in fetch_zkteco_transactions(cfg, window_start, window_end, token, token_type):
            punches.append((str(t.get("emp_code") or "").strip(), get_datetime(t.get("punch_time"))))

    phantoms = []
    kept = []
    for name, employee, time, device_id in candidates:
        code = emp_to_code.get(employee)
        punch_time = get_datetime(time)
        near = [
            p for p in punches
            if code and p[0] == code
            and abs((p[1] - punch_time).total_seconds()) <= tolerance_minutes * 60
        ]
        record = {
            "name": name,
            "employee": employee,
            "time": str(time),
            "device_id": device_id,
            "device_code": code,
            "nearby_device_punches": [str(p[1]) for p in near],
        }
        if near:
            kept.append(record)
        else:
            phantoms.append(record)

    affected = sorted({(p["employee"], p["time"][:7]) for p in phantoms})
    report = {
        "candidates": len(candidates),
        "phantoms": phantoms,
        "kept": kept,
        "deleted": 0,
        "affected_periods": [{"employee": e, "month": m} for e, m in affected],
    }
    if dry_run:
        return report

    report["deleted"] = _delete_checkins(names)
    frappe.db.commit()
    return report


def sync_checkin_employee_names(dry_run=True):
    """Refresh the denormalised employee_name on Employee Checkin rows.

    Employee Checkin copies Employee.employee_name at insert time and never
    updates it, so a renamed employee leaves its old name on every check-in
    row - the list view then shows "Employee 131" even though the Employee
    record says ALIZZ SHAHI.
    """
    rows = frappe.db.sql(
        "SELECT c.name, c.employee, c.employee_name, e.employee_name "
        "FROM `tabEmployee Checkin` c JOIN tabEmployee e ON e.name = c.employee "
        "WHERE IFNULL(c.employee_name, '') != e.employee_name ORDER BY c.time"
    )
    report = {"mismatched": len(rows), "updated": 0, "rows": []}
    for name, employee, stored, actual in rows:
        report["rows"].append(
            {"name": name, "employee": employee, "stored": stored, "actual": actual}
        )
    if dry_run:
        return report

    for row in report["rows"]:
        frappe.db.sql(
            "UPDATE `tabEmployee Checkin` SET employee_name = %s, modified = NOW(6) "
            "WHERE name = %s",
            (row["actual"], row["name"]),
        )
    frappe.db.commit()
    report["updated"] = len(report["rows"])
    return report
