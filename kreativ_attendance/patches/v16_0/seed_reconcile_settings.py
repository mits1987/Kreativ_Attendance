"""Give the device-ledger reconciliation settings a real value.

WHY A PATCH
-----------
`zkteco_reconcile_enabled` and `zkteco_reconcile_days` are new columns on the
KG Attendance Settings Single. When a column is added to a Single that
already exists, the column lands with the database default (0) - the
doctype default is NOT applied to the stored row.

That matters for both fields:
  * enabled = 0 would mean the self-healing sweep never runs, so a punch
    dropped by the fast sync stays lost and the employee is paid absent;
  * days = 0 would make the sweep read an empty window and silently heal
    nothing.

So this patch writes the intended values (enabled, 30 days) wherever the
stored value is still 0/unset. An HR who deliberately wants it off can set
it in the settings page - the patch only runs once.

The field's existence is a question for the doctype meta, not for the
database schema: these fields live on a SINGLE, so their values are stored
in `tabSingles` and `frappe.db.has_column` raises TableMissingError.
"""
import frappe

DEFAULT_ENABLED = 1
DEFAULT_DAYS = 30

FIELDS = (
    ("zkteco_reconcile_enabled", DEFAULT_ENABLED),
    ("zkteco_reconcile_days", DEFAULT_DAYS),
)


def execute():
    meta = frappe.get_meta("KG Attendance Settings")
    changed = []

    for fieldname, default in FIELDS:
        if not meta.has_field(fieldname):
            continue

        current = frappe.db.get_single_value("KG Attendance Settings", fieldname)
        try:
            current = float(current or 0)
        except (TypeError, ValueError):
            current = 0.0

        if current > 0:
            continue

        frappe.db.set_single_value("KG Attendance Settings", fieldname, default)
        changed.append(fieldname)

    if not changed:
        print("\nDevice ledger reconciliation already configured - left alone.")
        return

    frappe.db.commit()
    print("\nDevice ledger reconciliation configured: " + ", ".join(changed))
    print("  The daily sweep reads the device's transaction ledger back over")
    print("  the window and heals punches the 5-minute sync dropped, so a")
    print("  dropped punch can no longer silently cost an employee a day of pay.")
