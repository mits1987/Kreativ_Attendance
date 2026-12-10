"""Device-ledger reconciliation — the self-healing half of the ZKTeco sync.

WHY THIS EXISTS
---------------
The 5-minute sync is a fast path. It fetches from `last_sync - 6h` and then
advances `last_sync` to "now". A punch the device did not serve inside that
window - because of a transient fetch gap, a device outage, a late upload or
a skipped page - falls out of the window and is never seen again. The punch
is silently gone and the employee is paid as absent.

A 30-day device-vs-Frappe audit on 2026-12-10 found exactly this: 1444
device transactions, 3 punches that never reached Frappe. One of them cost
an employee a whole shift (they punched OUT at 5:13 AM and the OUT was
lost), which is a full day of pay.

HOW IT WORKS
------------
Identity is the DEVICE TRANSACTION ID, never the timestamp. The device
re-serves transactions with edited times - 48 such cases in the same audit,
in both directions and by up to 24 hours - and a timestamp comparison
mistook those for missing punches.

Three outcomes:

    in sync    id present, stored time == device time   -> nothing to do
    time edit  id present, stored time != device time   -> REPORTED ONLY
    missing    id absent from Frappe                    -> inserted

A time edit is NEVER applied automatically. It can shorten or lengthen a
shift and therefore change pay; that is a human decision.

A "shadow" is a device transaction whose id is absent from Frappe but whose
punch is already in Frappe under a mangled id (same employee, same
direction, inside the tolerance window). Those are not inserted - they
would duplicate a punch the employee already has.

`classify_punches` is pure, so it can be tested without a device or a site.
"""
import datetime as dt

import frappe
from frappe.utils import get_datetime, now_datetime

from kreativ_attendance.attendance.zkteco_sync import (
    PUNCH_STATE_TO_LOG_TYPE,
    create_employee_checkin,
    fetch_zkteco_transactions,
    find_employee_by_code,
    get_jwt_token,
)

# How far back the reconciler looks. 30 days covers a whole payroll month
# plus the close window, so anything the fast sync dropped during the month
# is healed before payslips are generated.
DEFAULT_WINDOW_DAYS = 30

# A device punch that lands this close to a punch we already hold, in the
# same direction, is treated as the same physical punch under a different id.
SHADOW_TOLERANCE_SECONDS = 90

# Extra room around the window for the shadow check, so a punch that sits
# exactly on the boundary still finds its neighbour.
SHADOW_MARGIN_HOURS = 24


def _tx_id(transaction):
    return str(transaction.get("id") or "").strip()


def _device_time(transaction):
    value = transaction.get("punch_time")
    if not value:
        return None
    if isinstance(value, dt.datetime):
        return value
    return get_datetime(str(value))


def _log_type(transaction):
    """IN/OUT for a device transaction - same mapping the sync uses."""
    state = str(transaction.get("punch_state") if transaction.get("punch_state") is not None else "")
    mapped = PUNCH_STATE_TO_LOG_TYPE.get(state)
    if mapped:
        return mapped
    return "OUT" if state == "1" else "IN"


def classify_punches(transactions, rows_by_tx, rows_by_emp, employee_by_code,
                     shadow_tolerance=SHADOW_TOLERANCE_SECONDS):
    """Classify device transactions against what Frappe holds. Pure.

    transactions:     list of device transaction dicts
    rows_by_tx:       {tx_id: [ {name, employee, time, log_type}, ... ]}
    rows_by_emp:      {employee: [ {name, time, log_type}, ... ]}
    employee_by_code: {emp_code: employee name}

    Returns a dict with the keys:
        in_sync, time_edits, shadows, missing, unknown_employee
    """
    result = {
        "in_sync": [],
        "time_edits": [],
        "shadows": [],
        "missing": [],
        "unknown_employee": [],
    }

    for tx in transactions:
        tx_id = _tx_id(tx)
        if not tx_id:
            continue
        device_time = _device_time(tx)
        if device_time is None:
            continue

        known = rows_by_tx.get(tx_id)
        if known:
            stored = [row["time"] for row in known]
            if any(abs((s - device_time).total_seconds()) < 1 for s in stored):
                result["in_sync"].append(tx_id)
            else:
                result["time_edits"].append({
                    "tx_id": tx_id,
                    "device_time": device_time,
                    "frappe_times": stored,
                    "frappe_names": [row["name"] for row in known],
                    "employee": known[0].get("employee"),
                })
            continue

        emp_code = str(tx.get("emp_code") or "").strip()
        employee = employee_by_code.get(emp_code)
        if not employee:
            result["unknown_employee"].append({
                "tx_id": tx_id,
                "device_time": device_time,
                "emp_code": emp_code,
            })
            continue

        log_type = _log_type(tx)
        shadow = None
        for row in rows_by_emp.get(employee, []):
            delta = (row["time"] - device_time).total_seconds()
            if abs(delta) <= shadow_tolerance and row.get("log_type") == log_type:
                shadow = (row, delta)
                break

        if shadow:
            row, delta = shadow
            result["shadows"].append({
                "tx_id": tx_id,
                "device_time": device_time,
                "employee": employee,
                "emp_code": emp_code,
                "log_type": log_type,
                "shadow_name": row["name"],
                "shadow_time": row["time"],
                "delta_seconds": delta,
            })
        else:
            result["missing"].append({
                "tx_id": tx_id,
                "device_time": device_time,
                "employee": employee,
                "emp_code": emp_code,
                "log_type": log_type,
                "transaction": tx,
            })

    return result


def _load_frappe_state(start, end):
    """What Frappe currently holds.

    rows_by_tx  - every ZKTeco checkin, keyed by its device transaction id.
                  Loaded across the WHOLE table, not just the window: the
                  device may have edited a punch's time to outside the
                  window, and a window-scoped lookup would then report it as
                  missing and insert a duplicate.

    rows_by_emp - every checkin inside the window, any source. The shadow
                  check must also see WhatsApp/manual punches, because those
                  can be the punch a device transaction duplicates.
    """
    rows_by_tx = {}
    for row in frappe.db.sql(
        "SELECT name, employee, time, log_type, device_id FROM `tabEmployee Checkin` "
        "WHERE device_id LIKE '%(ZKTeco-%'",
        as_dict=True,
    ):
        tx_id = row["device_id"].split("ZKTeco-")[1].rstrip(")")
        rows_by_tx.setdefault(tx_id, []).append(row)

    margin = dt.timedelta(hours=SHADOW_MARGIN_HOURS)
    rows_by_emp = {}
    for row in frappe.db.sql(
        "SELECT name, employee, time, log_type FROM `tabEmployee Checkin` "
        "WHERE time >= %s AND time < %s",
        (start - margin, end + margin),
        as_dict=True,
    ):
        rows_by_emp.setdefault(row["employee"], []).append(row)

    return rows_by_tx, rows_by_emp


def _employee_by_code(codes):
    """Map the device codes in this window to Employees."""
    mapping = {}
    for code in codes:
        if code in mapping:
            continue
        try:
            employee = find_employee_by_code(code)
        except Exception:
            employee = None
        if employee:
            mapping[code] = employee
    return mapping


def _rebuild(employee, device_time):
    """Rebuild the shifts for the employee-month a healed punch belongs to.

    The Employee Checkin on_change hook already enqueues a rebuild, but a
    scheduled job must not depend on the queue: the month has to be correct
    before the next payroll step reads it.
    """
    from kreativ_attendance.attendance.service import recalculate_period

    try:
        result = recalculate_period(device_time.year, device_time.month, employee=employee)
        return {
            "employee": employee,
            "period": f"{device_time.year}-{device_time.month:02d}",
            "paired": result.get("paired"),
            "anomalies": result.get("anomalies"),
            "summary_updated": result.get("summary_updated"),
        }
    except Exception as e:
        # A payroll-locked employee-month refuses a rebuild. That is correct
        # behaviour - report it instead of forcing it.
        frappe.log_error(
            title="ZKTeco reconcile could not rebuild the month",
            message=f"{employee} {device_time:%Y-%m}: {e}",
        )
        return {
            "employee": employee,
            "period": f"{device_time.year}-{device_time.month:02d}",
            "error": str(e),
        }


def reconcile_device_ledger(days=DEFAULT_WINDOW_DAYS, dry_run=False):
    """Compare the device ledger with Frappe and heal what is missing.

    Returns a report dict:
        ok, window, device_transactions, in_sync, missing (list),
        inserted (list), shadows (list), time_edits (list),
        unknown_employee (list), rebuilt (list), errors (list)

    With `dry_run=True` nothing is written: the report says exactly what
    would happen.
    """
    report = {
        "ok": False,
        "dry_run": bool(dry_run),
        "window_days": int(days),
        "device_transactions": 0,
        "in_sync": 0,
        "missing": [],
        "inserted": [],
        "shadows": [],
        "time_edits": [],
        "unknown_employee": [],
        "rebuilt": [],
        "errors": [],
    }

    cfg = frappe.get_single("ZKTeco Config")
    if not cfg.enable_sync:
        report["errors"].append("ZKTeco sync is disabled in ZKTeco Config")
        return report

    end = now_datetime()
    start = end - dt.timedelta(days=int(days))
    report["window"] = {"start": start, "end": end}

    try:
        token, token_type = get_jwt_token()
        transactions = fetch_zkteco_transactions(
            cfg, start, end, token, token_type, raise_on_error=True
        )
    except Exception as e:
        report["errors"].append(f"Could not read the device ledger: {e}")
        return report

    report["device_transactions"] = len(transactions)
    if not transactions:
        report["errors"].append("The device returned no transactions for the window")
        return report

    rows_by_tx, rows_by_emp = _load_frappe_state(start, end)
    codes = {str(tx.get("emp_code") or "").strip() for tx in transactions}
    employee_by_code = _employee_by_code(codes)

    classified = classify_punches(
        transactions, rows_by_tx, rows_by_emp, employee_by_code
    )
    report["in_sync"] = len(classified["in_sync"])
    report["missing"] = [
        {k: v for k, v in item.items() if k != "transaction"}
        for item in classified["missing"]
    ]
    report["shadows"] = classified["shadows"]
    report["time_edits"] = classified["time_edits"]
    report["unknown_employee"] = classified["unknown_employee"]

    if dry_run:
        report["ok"] = True
        return report

    for item in classified["missing"]:
        try:
            outcome = create_employee_checkin(item["transaction"])
        except Exception as e:
            report["errors"].append(f"{item['tx_id']}: {e}")
            continue
        if outcome == "new":
            report["inserted"].append(
                {k: v for k, v in item.items() if k != "transaction"}
            )
        elif outcome == "skip":
            # The fast sync got there first between our read and the insert.
            report["shadows"].append({
                "tx_id": item["tx_id"],
                "device_time": item["device_time"],
                "employee": item["employee"],
                "log_type": item["log_type"],
                "shadow_name": None,
                "shadow_time": None,
                "delta_seconds": 0,
                "note": "already present when the insert ran",
            })
        else:
            report["errors"].append(f"{item['tx_id']}: could not be created")

    # Rebuild the months the healed punches belong to.
    touched = {}
    for item in report["inserted"]:
        key = (item["employee"], item["device_time"].year, item["device_time"].month)
        touched[key] = item["device_time"]
    for (employee, _year, _month), device_time in sorted(touched.items()):
        report["rebuilt"].append(_rebuild(employee, device_time))

    report["ok"] = not report["errors"]
    return report


def scheduled_reconcile():
    """Scheduler entry: heal the ledger once a day.

    A daily sweep over a 30-day window costs about 15 device pages - cheap
    next to the 288 pages the 5-minute sync already makes - and it runs
    early enough (07:00) to heal a dropped punch before the month close at
    10:00 on the 2nd.
    """
    try:
        from kreativ_attendance.attendance import settings as kg_settings

        if not int(kg_settings.get("zkteco_reconcile_enabled", 1) or 0):
            return

        days = int(kg_settings.get("zkteco_reconcile_days", DEFAULT_WINDOW_DAYS) or DEFAULT_WINDOW_DAYS)
        report = reconcile_device_ledger(days=days, dry_run=False)

        frappe.cache().set_value(
            "zkteco_reconcile_last_report",
            {
                "at": now_datetime(),
                "ok": report.get("ok"),
                "inserted": len(report.get("inserted") or []),
                "time_edits": len(report.get("time_edits") or []),
                "shadows": len(report.get("shadows") or []),
                "errors": report.get("errors") or [],
            },
            expires_in_sec=86400 * 7,
        )

        if report.get("inserted"):
            frappe.logger().info(
                f"ZKTeco reconcile healed {len(report['inserted'])} missing punch(es)"
            )
        if report.get("time_edits"):
            # Never applied automatically - it can change pay. Surface it.
            frappe.log_error(
                title="ZKTeco reconcile: device edited a punch time",
                message="The device reports a different time for a punch we already "
                        "hold. This can change pay, so it was NOT applied "
                        "automatically. Review:\n"
                        + "\n".join(
                            f"  tx={e['tx_id']} {e['employee']} device={e['device_time']} "
                            f"frappe={e['frappe_times']}"
                            for e in report["time_edits"]
                        ),
            )
        if report.get("errors"):
            frappe.log_error(
                title="ZKTeco reconcile failed",
                message="\n".join(report["errors"]),
            )
    except Exception:
        frappe.log_error(
            title="ZKTeco reconcile crashed",
            message=frappe.get_traceback(),
        )
