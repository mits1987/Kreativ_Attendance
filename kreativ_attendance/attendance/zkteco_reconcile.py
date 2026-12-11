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

ONE ID IS NOT ONE PUNCH
-----------------------
The id-per-punch assumption above was checked against the real ledger and it
is FALSE on this device. Measured 2026-12-11:

  * 59 transaction ids carry more than one Frappe row.
  * 125 rows carry an id whose device time disagrees with ours, and the
    pattern is consistent: the device re-points ONE id at the IN and then at
    the OUT of the same employee-day.
  * The device's transaction view for a given day is INCOMPLETE. On
    2026-11-14 it stopped listing the OUT punch for four employees while
    still listing their IN under the same id.

So an id match does not mean the punch matches, and a disagreement does not
mean the device corrected us. Two consequences, both implemented:

  * `classify_punches` now also reports `extra_rows` - a punch we hold under
    an id that the device's current time does not describe. Before this
    existed that case was silently called "in sync", which is exactly how a
    lost OUT punch hides.
  * `classify_days` compares the two sides one EMPLOYEE-DAY at a time and
    returns a verdict per day:

        agree           same punches on both sides
        different_times same punches, different clock times (pay-relevant)
        ours_extra      we hold a punch the device's view lacks - the
                        device's view is incomplete, and following it would
                        DELETE a real punch. Never auto-apply.
        device_extra    the device holds a punch we lack - the insert case

`classify_punches` and `classify_days` are pure, so they can be tested
without a device or a site.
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

# A punch reported through WhatsApp/ESS carries the time the MESSAGE was
# received, not the time the employee actually punched. The floor's real lag
# between the terminal punch and the message is 25 seconds to 3m20s, so a
# device punch that lands within this window of a MANUAL punch of the same
# direction is the same physical event, reported twice.
#
# Measured on the November 2026 ledger: 8 of the 9 device punches we did not
# hold had a WhatsApp twin 25s - 3m20s away. Before this rule they were
# classified "missing" and INSERTED, which pairs the same shift twice and
# doubles the hours.
MANUAL_SHADOW_TOLERANCE_SECONDS = 15 * 60

# A manual report can be much later than the punch it reports - on 2026-11-01
# HR-EMP-3 punched out at the device at 18:17:28 and the bare "Out" message
# arrived at 23:21:57, five hours later, and the shift was credited as 14
# hours instead of 8.96.
#
# A device transaction that lands this far from a MANUAL punch of the same
# direction, with NO punch of any kind in between, is almost certainly that
# same event. It is reported as a "manual_duplicate" and NEVER inserted:
# inserting it would pair the shift twice. The trade-off is deliberate - a
# suppressed punch leaves a visible anomaly for a human to resolve, while an
# inserted duplicate silently doubles the hours.
MANUAL_DUPLICATE_MAX_GAP_SECONDS = 8 * 3600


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


def _is_manual_row(row):
    """True when the punch did NOT come from the device terminal.

    Device rows carry their transaction id in the device_id; everything else
    (WhatsApp, ESS, the attendance app's own rows) is a human report.
    """
    return "ZKTeco-" not in str(row.get("device_id") or "")


def _nothing_in_between(rows, device_time, row_time):
    """True when no punch at all sits between the device punch and the row.

    Two punches with nothing between them are the same physical event
    reported twice. A punch in between means they are two different events -
    an employee who works a morning and an evening shift has an OUT between
    the two INs, and that OUT is what tells the two apart.
    """
    lo, hi = (device_time, row_time) if device_time <= row_time else (row_time, device_time)
    for r in rows:
        if r["time"] == lo or r["time"] == hi:
            continue
        if lo < r["time"] < hi:
            return False
    return True


def classify_punches(transactions, rows_by_tx, rows_by_emp, employee_by_code,
                     shadow_tolerance=SHADOW_TOLERANCE_SECONDS,
                     manual_shadow_tolerance=MANUAL_SHADOW_TOLERANCE_SECONDS,
                     manual_duplicate_max_gap=MANUAL_DUPLICATE_MAX_GAP_SECONDS):
    """Classify device transactions against what Frappe holds. Pure.

    transactions:     list of device transaction dicts
    rows_by_tx:       {tx_id: [ {name, employee, time, log_type}, ... ]}
    rows_by_emp:      {employee: [ {name, time, log_type, device_id}, ... ]}
    employee_by_code: {emp_code: employee name}

    Returns a dict with the keys:
        in_sync, time_edits, shadows, manual_duplicates, missing,
        unknown_employee, extra_rows

    ONE DEVICE ID IS NOT ONE PHYSICAL PUNCH
    ----------------------------------------
    Measured on the real ledger on 2026-12-11: 59 transaction ids carry more
    than one Frappe row, and across the whole punch history 125 rows carry an
    id whose device time disagrees with ours. The pattern is consistent: the
    device re-points ONE id at the IN and then at the OUT of the same
    employee-day, so the same id serves different punches on different
    fetches.

    Consequence for the classifier: "the id is present" says nothing about
    which punch it names. Two cases follow, and both must be visible:

      time_edit   the id is present and NO row we hold matches the device
                  time - the two views disagree about this punch.
      extra_rows  the id is present and SOME row matches, but we ALSO hold a
                  punch under that id the device's current time does not
                  describe. Before this case existed it was silently called
                  "in sync", which is exactly how a lost OUT punch hides:
                  on 2026-11-14 the device's ledger stopped listing the OUT
                  for four employees while still listing their IN under the
                  same id.
    """
    result = {
        "in_sync": [],
        "time_edits": [],
        "shadows": [],
        "manual_duplicates": [],
        "missing": [],
        "unknown_employee": [],
        "extra_rows": [],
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
            matched = []
            unmatched = []
            for row in known:
                delta = abs((row["time"] - device_time).total_seconds())
                (matched if delta < 1 else unmatched).append(row)

            if matched:
                result["in_sync"].append(tx_id)
                for row in unmatched:
                    result["extra_rows"].append({
                        "tx_id": tx_id,
                        "name": row["name"],
                        "employee": row.get("employee"),
                        "time": row["time"],
                        "log_type": row.get("log_type"),
                        "device_time": device_time,
                        "device_state": tx.get("punch_state"),
                    })
            else:
                result["time_edits"].append({
                    "tx_id": tx_id,
                    "device_time": device_time,
                    "device_state": tx.get("punch_state"),
                    "frappe_times": [row["time"] for row in known],
                    "frappe_names": [row["name"] for row in known],
                    "frappe_log_types": [row.get("log_type") for row in known],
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
        emp_rows = sorted(
            rows_by_emp.get(employee, []), key=lambda r: r["time"]
        )
        shadow = None
        manual_duplicate = None
        for row in emp_rows:
            delta = (row["time"] - device_time).total_seconds()
            if row.get("log_type") != log_type:
                continue
            if abs(delta) <= shadow_tolerance:
                shadow = (row, delta)
                break
            if not _is_manual_row(row):
                continue
            if abs(delta) <= manual_shadow_tolerance:
                # The employee reported the same event by message and the
                # device recorded it a couple of minutes later.
                shadow = (row, delta)
                break
            if abs(delta) <= manual_duplicate_max_gap and _nothing_in_between(
                emp_rows, device_time, row["time"]
            ):
                # A late report of the same event. Reported, never inserted.
                manual_duplicate = (row, delta)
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
        elif manual_duplicate:
            row, delta = manual_duplicate
            result["manual_duplicates"].append({
                "tx_id": tx_id,
                "device_time": device_time,
                "employee": employee,
                "emp_code": emp_code,
                "log_type": log_type,
                "manual_name": row["name"],
                "manual_time": row["time"],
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


def classify_directions(transactions, rows_by_tx):
    """Find punches whose stored DIRECTION contradicts the device. Pure.

    The reconciler compares TIMES by transaction id. It never looked at
    DIRECTION, so a hand-edit that flipped a punch from OUT to IN - or the
    other way round - was invisible to it.

    Measured 2026-12-11: 54 of the 7009 device-sourced rows carry a stored
    `log_type` that contradicts the device's `punch_state`, and every one of
    them was edited by hand afterwards (tabVersion shows the flip and the
    editor). Two of them are the reason a November shift is wrong today:
    HR-EMP-123's 2026-11-03 IN was turned into an OUT, which manufactured a
    2-minute "shift" out of a 10-hour working day.

    WHY THIS IS REPORTED AND NEVER APPLIED
    --------------------------------------
    The device's `punch_state` is gap-based, not semantic. Measured across the
    whole ledger it agrees with the time of day for 93-100% of day workers
    but only 44-60% of night workers, because a night shift sits exactly in
    the 11-13 hour gap band where the device cannot tell IN from OUT. The
    company also hand-corrects the device. So a disagreement here is a lead
    for a human, not a fact.

    Only rows whose TIME also matches a device transaction under the same id
    are compared - otherwise the device transaction describes a different
    physical punch and the comparison would be meaningless.
    """
    by_tx = {}
    for tx in transactions:
        tx_id = _tx_id(tx)
        when = _device_time(tx)
        if not tx_id or when is None:
            continue
        by_tx.setdefault(tx_id, []).append((when, tx))

    mismatches = []
    for tx_id, rows in (rows_by_tx or {}).items():
        device_rows = by_tx.get(tx_id)
        if not device_rows:
            continue
        for row in rows:
            row_time = row["time"]
            match = None
            for when, tx in device_rows:
                if abs((when - row_time).total_seconds()) < 1:
                    match = tx
                    break
            if match is None:
                # The device transaction describes a different physical punch.
                continue
            device_log_type = _log_type(match)
            frappe_log_type = row.get("log_type")
            if device_log_type and frappe_log_type and device_log_type != frappe_log_type:
                mismatches.append({
                    "tx_id": tx_id,
                    "name": row["name"],
                    "employee": row.get("employee"),
                    "time": row_time,
                    "frappe_log_type": frappe_log_type,
                    "device_log_type": device_log_type,
                    "device_state": match.get("punch_state"),
                    "device_time": _device_time(match),
                })
    return mismatches


def _load_frappe_state(start, end):
    """What Frappe currently holds.

    rows_by_tx      - every ZKTeco checkin, keyed by its device transaction id.
                      Loaded across the WHOLE table, not just the window: the
                      device may have edited a punch's time to outside the
                      window, and a window-scoped lookup would then report it
                      as missing and insert a duplicate.

    rows_by_emp     - every checkin inside the window, any source. The shadow
                      check must also see WhatsApp/manual punches, because those
                      can be the punch a device transaction duplicates.

    rows_by_device  - only the DEVICE-sourced punches inside the window. The
                      day-by-day comparison must use these: a manual punch was
                      never claimed by the device, so counting it as "ours"
                      would make every such day look like a dispute.
    """
    rows_by_tx = {}
    rows_by_device = {}
    for row in frappe.db.sql(
        "SELECT name, employee, time, log_type, device_id FROM `tabEmployee Checkin` "
        "WHERE device_id LIKE '%(ZKTeco-%'",
        as_dict=True,
    ):
        tx_id = row["device_id"].split("ZKTeco-")[1].rstrip(")")
        rows_by_tx.setdefault(tx_id, []).append(row)
        if start <= row["time"] < end:
            rows_by_device.setdefault(row["employee"], []).append(row)

    margin = dt.timedelta(hours=SHADOW_MARGIN_HOURS)
    rows_by_emp = {}
    for row in frappe.db.sql(
        "SELECT name, employee, time, log_type, device_id FROM `tabEmployee Checkin` "
        "WHERE time >= %s AND time < %s",
        (start - margin, end + margin),
        as_dict=True,
    ):
        rows_by_emp.setdefault(row["employee"], []).append(row)

    return rows_by_tx, rows_by_emp, rows_by_device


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


def _disputed_days(verdicts):
    """The employee-days where the device ledger and our records disagree.

    A "time edit" is a punch-shaped event, but what a human has to look at is
    a DAY: "HR-EMP-21 on 2026-11-14 - the device says his OUT never happened,
    we say 18:10:51". One day can produce several rows, and one row can touch
    only one day, so the day count is what the report leads with.

    `agree` and `device_silent` are not disputes:
      agree          - the two views say the same thing.
      device_silent - the device said nothing about that day at all, which
                       happens because its per-day ledger view is incomplete.
                       Treating that as a dispute would bury the real ones.
    """
    return [v for v in (verdicts or []) if v.get("verdict") not in ("agree", "device_silent")]


def classify_days(transactions, rows_by_emp, employee_by_code):
    """Compare the device's punches with ours, one employee-day at a time.

    The transaction id is not a punch identity on this device, so the only
    sound unit of comparison is the employee-day. Each day gets one verdict:

    agree           both sides hold the same punch times.
    different_times both sides hold the same NUMBER of punches, but one or
                    more times differ. The punches exist on both sides; only
                    the clock disagrees. Human decision - this changes pay.
    ours_extra      we hold a punch the device's view of that day does not
                    have. The device's view is INCOMPLETE, so following it
                    would DELETE a punch and cost the employee a shift. Never
                    apply automatically.
    device_extra    the device holds a punch we do not have. That is the
                    `missing` case and it is inserted by the caller.
    device_silent   the device said NOTHING about a day we hold punches for.
                    This is not a disagreement - the device's ledger for a
                    given day is known to be incomplete - but it is reported
                    separately so it cannot hide inside `ours_extra`.

    `rows_by_emp` must hold the DEVICE-SOURCED punches for the window, not
    every punch. Manual and WhatsApp punches are a different universe: the
    device never claimed them, so counting them here would make every such
    day look like a dispute.
    """
    device = {}
    for tx in transactions:
        tx_id = _tx_id(tx)
        when = _device_time(tx)
        if not tx_id or when is None:
            continue
        employee = employee_by_code.get(str(tx.get("emp_code") or "").strip())
        if not employee:
            continue
        device.setdefault((employee, when.date()), {})[when] = tx_id

    ours = {}
    for employee, rows in (rows_by_emp or {}).items():
        for row in rows:
            when = row["time"]
            ours.setdefault((employee, when.date()), {})[when] = row

    verdicts = []
    for key in sorted(set(device) | set(ours)):
        employee, day = key
        d = device.get(key, {})
        o = ours.get(key, {})
        device_only = sorted(set(d) - set(o))
        ours_only = sorted(set(o) - set(d))

        if not d:
            verdict = "device_silent"
        elif not device_only and not ours_only:
            verdict = "agree"
        elif device_only and ours_only:
            verdict = "different_times"
        elif ours_only:
            verdict = "ours_extra"
        else:
            verdict = "device_extra"

        verdicts.append({
            "employee": employee,
            "date": str(day),
            "verdict": verdict,
            "device_times": sorted(str(t) for t in d),
            "our_times": sorted(str(t) for t in o),
            "device_only": [str(t) for t in device_only],
            "our_only": [str(t) for t in ours_only],
            "tx_ids": sorted(set(d.values())),
            "our_names": sorted(r["name"] for r in o.values()),
        })
    return verdicts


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
        "manual_duplicates": [],
        "time_edits": [],
        "extra_rows": [],
        "disputed_days": [],
        "day_verdicts": [],
        "direction_mismatches": [],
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

    rows_by_tx, rows_by_emp, rows_by_device = _load_frappe_state(start, end)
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
    report["manual_duplicates"] = classified["manual_duplicates"]
    report["time_edits"] = classified["time_edits"]
    report["extra_rows"] = classified["extra_rows"]
    report["unknown_employee"] = classified["unknown_employee"]
    report["day_verdicts"] = classify_days(transactions, rows_by_device, employee_by_code)
    report["disputed_days"] = _disputed_days(report["day_verdicts"])
    report["direction_mismatches"] = classify_directions(transactions, rows_by_tx)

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
                "extra_rows": len(report.get("extra_rows") or []),
                "disputed_days": len(report.get("disputed_days") or []),
                "direction_mismatches": len(report.get("direction_mismatches") or []),
                "device_silent_days": sum(
                    1 for v in (report.get("day_verdicts") or [])
                    if v.get("verdict") == "device_silent"
                ),
                "shadows": len(report.get("shadows") or []),
                "manual_duplicates": len(report.get("manual_duplicates") or []),
                "errors": report.get("errors") or [],
            },
            expires_in_sec=86400 * 7,
        )

        if report.get("inserted"):
            frappe.logger().info(
                f"ZKTeco reconcile healed {len(report['inserted'])} missing punch(es)"
            )
        if report.get("disputed_days"):
            # Never applied automatically - it can change pay. And it is NOT
            # "the device corrected us": this device re-points one transaction
            # id at the IN and the OUT of the same employee-day, and its
            # per-day ledger view is incomplete, so a disagreement is two
            # views of the same day, not a proven error in ours. Surface both
            # sides and let a human decide.
            lines = []
            for day in report["disputed_days"]:
                lines.append(
                    f"  {day['employee']} {day['date']}  [{day['verdict']}]\n"
                    f"      device: {day['device_times']}\n"
                    f"      ours   : {day['our_times']}"
                )
            frappe.log_error(
                title="ZKTeco reconcile: device ledger and our records disagree",
                message=(
                    f"{len(report['disputed_days'])} employee-day(s) where the device "
                    "ledger and our punch records disagree. NOTHING was changed "
                    "automatically - a disagreement can shorten or lengthen a shift, "
                    "so it is a human decision. Note that this device re-points one "
                    "transaction id at the IN and then the OUT of the same "
                    "employee-day, and its per-day ledger view is incomplete, so an "
                    "id match alone does not mean the punch matches and a missing "
                    "row is not proof that our row is wrong.\n"
                    + "\n".join(lines)
                ),
            )
        if report.get("direction_mismatches"):
            # REPORTED ONLY. The device's punch_state is gap-based and only
            # agrees with the time of day for 44-60% of night workers, so a
            # disagreement is a lead for a human, not a fact. But it is a
            # lead worth seeing: every one of the 54 mismatches found on
            # 2026-12-11 was a hand-edit, and one of them turned a 10-hour
            # working day into a 2-minute shift.
            lines = []
            for item in report["direction_mismatches"]:
                lines.append(
                    f"  {item['employee']} {item['time']:%Y-%m-%d %H:%M:%S}  "
                    f"ours={item['frappe_log_type']} device={item['device_log_type']} "
                    f"(state {item['device_state']})  {item['name']}"
                )
            frappe.log_error(
                title="ZKTeco reconcile: punch direction differs from the device",
                message=(
                    f"{len(report['direction_mismatches'])} punch(es) whose stored IN/OUT "
                    "contradicts the device's punch_state. NOTHING was changed "
                    "automatically: the device's state is gap-based and is only "
                    "reliable for about half of the night workers, so this is a "
                    "lead for a human, not a proven error. Every mismatch found on "
                    "2026-12-11 was a hand-edit, and flipping one changes the "
                    "length of a shift and therefore pay.\n"
                    + "\n".join(lines)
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
