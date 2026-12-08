"""Keep Employee document names aligned with the ZKTeco device id.

WHY THIS EXISTS
---------------
An Employee's document name is what people read in the desk, in WhatsApp
reports and in exports. When the attendance app auto-creates an employee
from a device punch, the name should say which device that person belongs
to: `HR-EMP-134` is the employee whose `attendance_device_id` is 134.

The Employee naming series (`HR-EMP-.#####`) hands out sequential numbers
that have nothing to do with the device roster, so an auto-created employee
used to get a number that belonged to a completely different person - the
employee for device 134 was called `HR-EMP-00126`.

This module realigns existing employees whose document number does not match
their device id.

IMPORTANT - WHY NOT A RAW SQL UPDATE
-----------------------------------
`tabEmployee.name` is the primary key and the target of every Link field
that points at an employee: Employee Checkin, KG Employee Attendance Shift,
KG Monthly Attendance Summary, Salary Structure Assignment, ... A bare

    UPDATE tabEmployee SET name = 'HR-EMP-134' WHERE name = 'HR-EMP-00126'

would orphan every one of those rows - the check-ins would still point at
'HR-EMP-00126', which no longer exists. Renaming therefore goes through
`frappe.rename_doc`, which rewrites every Link field, fires the Employee
`after_rename` hook (that is what refreshes the denormalised `employee_name`
columns) and rebuilds the search index - all inside one transaction.

The authoritative device -> employee mapping is `Employee.attendance_device_id`,
not the document name. Renaming a document never changes that mapping.

SCOPE
-----
`align_docnames_with_device_ids()` has a `min_device_id` guard (default 127).
Employees imported before device-aligned naming (device ids below 127) keep
their original document names - their imported names are already readable
and renaming them would churn payroll-linked history for no gain.
"""
import re

import frappe
from frappe.model.naming import NamingSeries
from frappe.model.rename_doc import rename_doc as frappe_rename_doc

PREFIX = "HR-EMP-"
NAMING_SERIES = f"{PREFIX}.#####"

# KG Monthly Attendance Summary names itself from the employee id
# (autoname: format:KG-MAS-{period_year}-{period_month}-{employee}), so
# renaming an Employee leaves the summary's name pointing at the old id.
# rename_doc() on the Employee does not touch linked documents' names.
SUMMARY_DOCTYPE = "KG Monthly Attendance Summary"
SUMMARY_NAME_FORMAT = "KG-MAS-{period_year}-{period_month}-{employee}"

# Only a plain "HR-EMP-<digits>" name is treated as a device-aligned name.
# Anything else (a temporary name, a legacy import name like KG042) has no
# device number.
DEVICE_NAME_RE = re.compile(rf"^{re.escape(PREFIX)}(\d+)$")

# Employees with a device id below this keep their original document names.
# Everything at or above it was created by the device sync and follows the
# HR-EMP-<device id> convention.
DEFAULT_MIN_DEVICE_ID = 127


def docname_for_device_code(code):
    """Canonical Employee document name for a device code.

    134 -> "HR-EMP-134". Returns None for a non-numeric code.
    """
    code = str(code or "").strip()
    if not code.isdigit():
        return None
    return f"{PREFIX}{int(code)}"


def docnum_from_docname(name):
    """Device number encoded in an Employee document name, or None.

    "HR-EMP-134" -> 134, "HR-EMP-00134" -> None (not the device-aligned
    form), "KG042" -> None.
    """
    match = DEVICE_NAME_RE.match(str(name or "").strip())
    return int(match.group(1)) if match else None


def device_code_of(employee):
    """The ZKTeco device code mapped to an Employee, or ""."""
    if not employee:
        return ""
    return str(frappe.db.get_value("Employee", employee, "attendance_device_id") or "").strip()


def bump_naming_series(minimum=0):
    """Ensure the HR-EMP- series counter is at least `minimum`.

    The series is what a manually created Employee gets its name from. It
    must stay ahead of every device-aligned name, otherwise the desk would
    hand out a document name that already belongs to a device employee.

    Returns {"before": int, "after": int, "bumped": bool}.
    """
    series = NamingSeries(NAMING_SERIES)
    current = series.get_current_value()
    if current < minimum:
        series.update_counter(minimum)
        return {"before": current, "after": minimum, "bumped": True}
    return {"before": current, "after": current, "bumped": False}


def highest_used_docnum():
    """Highest device number in use across all device-aligned Employee names."""
    numbers = [
        docnum_from_docname(r[0])
        for r in frappe.db.sql("SELECT name FROM tabEmployee")
    ]
    numbers = [n for n in numbers if n is not None]
    return max(numbers) if numbers else 0


def plan_docname_alignment(min_device_id=DEFAULT_MIN_DEVICE_ID):
    """Work out which Employees need a new document name.

    Returns a dict with:
      moves   - {current_name: wanted_name}
      blocked - [{employee, wanted, holder, reason}] for moves that cannot be
                made because the wanted name belongs to an employee that is
                not itself being moved
    """
    rows = frappe.db.sql(
        "SELECT name, IFNULL(attendance_device_id, '') FROM tabEmployee "
        "WHERE IFNULL(attendance_device_id, '') != ''"
    )

    candidates = {}
    for name, dev in rows:
        dev = str(dev).strip()
        if not dev.isdigit() or int(dev) < min_device_id:
            continue
        wanted = docname_for_device_code(dev)
        if wanted and wanted != name:
            candidates[name] = wanted

    moving = set(candidates)
    blocked = []
    for name, wanted in candidates.items():
        holder = frappe.db.get_value("Employee", wanted, "name")
        if holder and holder not in moving:
            blocked.append({
                "employee": name,
                "wanted": wanted,
                "holder": holder,
                "reason": f"{wanted} is already used by {holder}, which is not being renamed",
            })

    return {"moves": candidates, "blocked": blocked}


def align_summary_docnames(dry_run=True):
    """Rename KG Monthly Attendance Summary rows whose name no longer matches
    the doctype's autoname format.

    The summary embeds the employee id in its name, so an Employee rename
    leaves the summary pointing at the old id. Nothing links to the summary,
    so renaming it is safe.

    Returns a report dict.
    """
    rows = frappe.db.sql(
        "SELECT name, employee, period_year, period_month "
        "FROM `tabKG Monthly Attendance Summary` ORDER BY name"
    )

    report = {"dry_run": dry_run, "planned": [], "renamed": [], "failed": []}
    for name, emp, year, month in rows:
        expected = SUMMARY_NAME_FORMAT.format(
            period_year=year, period_month=month, employee=emp
        )
        if name == expected:
            continue
        report["planned"].append({"from": name, "to": expected})
        if dry_run:
            continue
        if frappe.db.exists(SUMMARY_DOCTYPE, expected):
            report["failed"].append({
                "from": name, "to": expected, "error": "target name already exists"
            })
            continue
        try:
            frappe_rename_doc(
                SUMMARY_DOCTYPE, name, expected, force=True, ignore_permissions=True
            )
            report["renamed"].append({"from": name, "to": expected})
        except Exception as exc:
            report["failed"].append({"from": name, "to": expected, "error": str(exc)})

    if not dry_run:
        frappe.db.commit()

    return report


def align_docnames_with_device_ids(min_device_id=DEFAULT_MIN_DEVICE_ID, dry_run=True):
    """Rename Employees whose document number does not match their device id.

    Moves are applied greedily: any move whose target name is free is applied
    first, which resolves a name chain (A wants B's name, B wants C's name, C
    wants a free name) without any temporary names. A closed cycle (A wants
    B's name, B wants A's name) is broken by parking one employee on a
    temporary name first.

    A move is never made if the target name belongs to an employee that is
    not itself being renamed - that employee is out of scope and is reported
    as blocked instead.

    Returns a report dict.
    """
    plan = plan_docname_alignment(min_device_id=min_device_id)
    moves = dict(plan["moves"])

    report = {
        "dry_run": dry_run,
        "min_device_id": min_device_id,
        "planned": [{"employee": k, "wanted": v} for k, v in moves.items()],
        "blocked": list(plan["blocked"]),
        "renamed": [],
        "parked": [],
        "failed": [],
    }

    if dry_run:
        return report

    pending = dict(moves)

    def do_rename(old, new):
        frappe_rename_doc("Employee", old, new, force=True, ignore_permissions=True)

    while pending:
        # 1. any move whose target is free?
        progressed = False
        for name, wanted in list(pending.items()):
            if frappe.db.exists("Employee", wanted):
                continue
            try:
                do_rename(name, wanted)
            except Exception as exc:
                report["failed"].append({"employee": name, "wanted": wanted, "error": str(exc)})
                frappe.log_error(
                    f"Docname alignment failed for {name} -> {wanted}: {exc}",
                    "Employee Docname Alignment",
                )
                pending.pop(name, None)
                progressed = True
                break
            report["renamed"].append({"from": name, "to": wanted})
            pending.pop(name, None)
            progressed = True
            break

        if progressed:
            continue

        # 2. every remaining target is taken. Park one blocker on a temporary
        #    name - but only if that blocker is itself being renamed.
        name, wanted = next(iter(pending.items()))
        holder = frappe.db.get_value("Employee", wanted, "name")
        if not holder:
            pending.pop(name, None)
            continue
        if holder not in moves:
            report["blocked"].append({
                "employee": name,
                "wanted": wanted,
                "holder": holder,
                "reason": f"{wanted} is occupied by {holder} and no move can free it",
            })
            pending.pop(name, None)
            continue

        temp = f"HR-EMP-TMPEMP-{frappe.generate_hash(length=10)}"
        while frappe.db.exists("Employee", temp):
            temp = f"HR-EMP-TMPEMP-{frappe.generate_hash(length=10)}"
        try:
            do_rename(holder, temp)
        except Exception as exc:
            report["failed"].append({"employee": holder, "wanted": temp, "error": str(exc)})
            frappe.log_error(
                f"Docname alignment failed to park {holder} on {temp}: {exc}",
                "Employee Docname Alignment",
            )
            pending.pop(name, None)
            continue
        report["parked"].append({"employee": holder, "temporary": temp})
        # the parked employee still has to reach its own final name
        pending.pop(holder, None)
        pending[temp] = moves[holder]

    frappe.db.commit()

    # The summary rows name themselves from the employee id, so they have to
    # follow the Employee rename.
    report["summaries"] = align_summary_docnames(dry_run=dry_run)

    # The series must stay ahead of every document name in use, otherwise a
    # manually created employee would collide with a device-aligned name.
    report["naming_series"] = bump_naming_series(highest_used_docnum())

    return report
