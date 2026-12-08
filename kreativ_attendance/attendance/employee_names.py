"""Keep the denormalised employee_name columns in sync with Employee.

WHY THIS EXISTS
---------------
`Employee Checkin.employee_name` is a plain Data column that HRMS copies from
`Employee.employee_name` at insert time (hrms `make_checkin`). It is never
updated afterwards, so renaming an employee leaves the old name on every
check-in row and the desk list view shows the placeholder name.

`KG Employee Attendance Shift.employee_name` and
`KG Monthly Attendance Summary.employee_name` are `fetch_from` fields, so
Frappe fills them on save - but the value is also persisted, so a rename still
leaves a stale name in the stored column until the row is saved again.

This module propagates the current Employee name to all three tables. It is
called from the Employee `on_update` hook (so a name edit is fixed at once)
and from `after_rename` (so a document rename is covered too), and it can be
run repo-wide as a repair.

Employee names are display-only in every one of these tables - the payroll
numbers live in KG Monthly Attendance Summary (`pd`, `wd`, `wo`, `ph`,
`pay_days`) and are never read from a name column - so propagating a name
cannot change a salary figure.
"""
import frappe

# physical table names - raw SQL needs the prefixed table, the bare doctype
# name is not a table
CHECKIN_TABLE = "tabEmployee Checkin"
SHIFT_TABLE = "tabKG Employee Attendance Shift"
SUMMARY_TABLE = "tabKG Monthly Attendance Summary"

# (table, extra WHERE clause). The extra clauses keep payroll-final rows
# untouched: a locked shift and a Locked summary are the frozen record of what
# was paid, and their name column is part of that frozen artefact.
TARGETS = (
    (CHECKIN_TABLE, ""),
    (SHIFT_TABLE, " AND IFNULL(locked, 0) = 0"),
    (SUMMARY_TABLE, " AND IFNULL(status, 'Draft') != 'Locked'"),
)


def _update(table, extra, name, employee):
    """Run the propagation UPDATE and return the number of rows changed.

    frappe.db.sql() returns () for a statement with no result set, so the
    rowcount has to be read off the cursor.
    """
    frappe.db.sql(
        f"UPDATE `{table}` SET employee_name = %s, modified = NOW(6) "
        f"WHERE employee = %s{extra} AND IFNULL(employee_name, '') != %s",
        (name, employee, name),
    )
    return frappe.db._cursor.rowcount or 0


def propagate_employee_name(employee, dry_run=False):
    """Copy Employee.employee_name onto every denormalised column for one employee.

    Returns {employee, name, updated: {table: rows}}.
    """
    if not employee:
        return {"employee": employee, "name": None, "updated": {}}

    name = frappe.db.get_value("Employee", employee, "employee_name")
    if not name:
        return {"employee": employee, "name": None, "updated": {}}

    updated = {}
    for table, extra in TARGETS:
        where = f"employee = %s{extra}"
        if dry_run:
            count = frappe.db.sql(
                f"SELECT COUNT(*) FROM `{table}` WHERE {where} "
                "AND IFNULL(employee_name, '') != %s",
                (employee, name),
            )[0][0]
        else:
            count = _update(table, extra, name, employee)
        if count:
            updated[table] = count

    return {"employee": employee, "name": name, "updated": updated}


def sync_all_employee_names(dry_run=True):
    """Repo-wide repair: propagate every Employee's name to the denormalised columns.

    Returns {employees, mismatches_before, updated: {table: rows}, details}.
    """
    rows = frappe.db.sql(
        "SELECT c.name, c.employee, c.employee_name, e.employee_name "
        "FROM `tabEmployee Checkin` c JOIN tabEmployee e ON e.name = c.employee "
        "WHERE IFNULL(c.employee_name, '') != e.employee_name ORDER BY c.time"
    )

    details = []
    updated = {}
    for name, employee, stored, actual in rows:
        details.append(
            {"row": name, "employee": employee, "stored": stored, "actual": actual}
        )

    if not dry_run:
        for table, extra in TARGETS:
            frappe.db.sql(
                f"UPDATE `{table}` s JOIN tabEmployee e ON e.name = s.employee "
                f"SET s.employee_name = e.employee_name, s.modified = NOW(6) "
                f"WHERE IFNULL(s.employee_name, '') != e.employee_name{extra}"
            )
            count = frappe.db._cursor.rowcount or 0
            if count:
                updated[table] = count
        frappe.db.commit()

    return {
        "employees": len(set(d["employee"] for d in details)),
        "mismatches_before": len(details),
        "updated": updated,
        "details": details,
    }
