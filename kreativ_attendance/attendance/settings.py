"""Single accessor for every Kreativ Attendance tunable.

Replaces the previous mix of `frappe.conf.get(...)` keys in site_config.json and
a custom field on HR Settings. Values now live on the KG Attendance Settings
Single, visible and editable by HR.

site_config.json keys are still honoured as an override so an emergency change
can be made without the desk (and so the migration patch has something to read),
but the settings doctype is authoritative.
"""
import frappe

_CONF_OVERRIDES = {
    "shadow_mode": "kreativ_shadow_mode",
    "default_standard_hours": "kreativ_default_standard_hours",
    "long_session_hours": "kreativ_long_session_hours",
    "block_on_long_sessions": "kreativ_block_on_long_sessions",
    "block_on_break_punches": "kreativ_block_on_break_punches",
    "open_shift_grace_hours": "kreativ_open_shift_grace_hours",
    "monthly_auto_close": "kreativ_monthly_auto_close",
    "auto_create_payroll": "kreativ_auto_create_payroll",
    "auto_submit_payroll": "kreativ_auto_submit_payroll",
    "notify_admin": "kreativ_close_notify_admin",
}

_DEFAULTS = {
    "shadow_mode": 1,
    "default_standard_hours": 8.0,
    "ot_rate_base": "Rate of Wages",
    "long_session_hours": 13.0,
    # A long session is a VISUAL FLAG for the operator, not a blocker. When
    # this was on, a single genuine 13.5h shift held up the whole month close
    # with no way to dismiss it from the UI.
    "block_on_long_sessions": 0,
    "block_on_break_punches": 0,
    # How long an open shift (IN punch, no OUT punch) is treated as "still at
    # work" before it becomes a blocking missing check-out. 36h covers the
    # 24-hour sessions this floor runs.
    "open_shift_grace_hours": 36.0,
    # The longest IN -> OUT gap that is still treated as one shift. A longer
    # gap means a punch is missing in between. See attendance/pairing.py.
    "max_shift_hours": 30.0,
    "absent_deduction_enabled": 0,
    "absent_days_per_deduction": 2,
    "lwf_applicable": 1,
    "lwf_amount": 6.0,
    "lwf_months": "6,12",
    # Statutory ceilings. See attendance/statutory.py for the full rule.
    "pf_wage_ceiling": 25000.0,
    "pf_wage_ceiling_previous": 15000.0,
    "esi_wage_ceiling": 21000.0,
    "esi_wage_ceiling_pwd": 25000.0,
    "monthly_auto_close": 1,
    "close_day": 2,
    "close_hour": 10,
    "auto_create_payroll": 0,
    "auto_submit_payroll": 0,
    "notify_admin": 1,
    "admin_whatsapp": "",
    # Device-ledger reconciliation — the self-healing half of the ZKTeco sync.
    # See attendance/zkteco_reconcile.py.
    "zkteco_reconcile_enabled": 1,
    "zkteco_reconcile_days": 30,
}


def get(key, default=None):
    """Return one setting. site_config override wins, then the Single, then the default."""
    conf_key = _CONF_OVERRIDES.get(key)
    if conf_key is not None:
        val = frappe.conf.get(conf_key)
        if val is not None:
            return val
    try:
        val = frappe.db.get_single_value("KG Attendance Settings", key)
    except Exception:
        val = None
    if val in (None, ""):
        return _DEFAULTS.get(key, default)
    return val


def is_shadow_mode() -> bool:
    """True while the old payroll system is still authoritative.

    In shadow mode the monthly close recalculates, runs the quality gate, builds
    the Monthly Attendance Summary and sends alerts, but writes NOTHING to
    Attendance, Additional Salary or Payroll Entry.
    """
    return bool(int(get("shadow_mode", 1) or 0))


def default_standard_hours() -> float:
    return float(get("default_standard_hours", 8.0) or 8.0)


def long_session_seconds() -> int:
    return int(float(get("long_session_hours", 13.0) or 13.0) * 3600)


def max_shift_seconds() -> int:
    """The longest IN -> OUT gap that is still one shift.

    A stored 0 means "not set": a zero-hour maximum would refuse every
    shift. Like the statutory ceilings, an unwritten value falls back to
    the policy default rather than being taken literally.
    """
    from kreativ_attendance.attendance.pairing import DEFAULT_MAX_SHIFT_SECONDS

    try:
        value = float(get("max_shift_hours", 0) or 0)
    except (TypeError, ValueError):
        return DEFAULT_MAX_SHIFT_SECONDS
    if value <= 0:
        return DEFAULT_MAX_SHIFT_SECONDS
    return int(value * 3600)


def ot_rate_base() -> str:
    return get("ot_rate_base", "Rate of Wages") or "Rate of Wages"


def absent_deduction_enabled() -> bool:
    return bool(int(get("absent_deduction_enabled", 0) or 0))


def absent_deduction_ratio() -> int:
    """For every N absent days, deduct 1 WO from pay_days. 0 = disabled."""
    return int(get("absent_days_per_deduction", 0) or 0)


def lwf_amount() -> float:
    """The LWF deduction per employee, in the LWF months."""
    return float(get("lwf_amount", 6) or 0)


def lwf_months() -> str:
    """Comma-separated month numbers in which LWF is deducted, e.g. "6,12"."""
    return str(get("lwf_months", "6,12") or "")


def full_pay_dates() -> set:
    """Dates on which a shift is paid as a FULL assigned shift.

    Comma-separated ISO dates, e.g. "2026-11-07, 2026-11-14". On these days
    the company pays the whole assigned shift to everyone who worked, so the
    day does not depend on how the device happened to upload its punches.

    See attendance/full_pay.py for the rule.
    """
    raw = str(get("full_pay_dates", "") or "")
    out = set()
    for part in raw.replace(";", ",").replace("\n", ",").split(","):
        part = part.strip()
        if part:
            out.add(part)
    return out


def missing_punch_credits() -> str:
    """The approved missing-punch credits, as the raw JSON string.

    A case says: this employee worked this shift and one of the two punches
    was never recorded, so the shift is credited with the assigned shift
    hours. See attendance/missing_punch.py for the format and the rule.
    """
    return str(get("missing_punch_credits", "") or "")


# ---------------------------------------------------------------------------
# Statutory ceilings
# ---------------------------------------------------------------------------

def _statutory_value(key, default):
    """A statutory ceiling.

    A stored 0 means "not set", not "zero": a zero wage ceiling is not a legal
    value and would silently take the whole deduction away. The value is
    cast to 0 by Frappe when the field has never been written to (a Currency
    field with no row in tabSingles reads back as 0), so an unset setting
    must fall back to the statutory default rather than be taken literally.
    """
    value = get(key, None)
    try:
        value = float(value)
    except (TypeError, ValueError):
        return float(default)
    return value if value > 0 else float(default)


def pf_wage_ceiling() -> float:
    """The current PF wage ceiling (Rs 25,000 from 17 Sep 2026)."""
    from kreativ_attendance.attendance.statutory import PF_WAGE_CEILING

    return _statutory_value("pf_wage_ceiling", PF_WAGE_CEILING)


def pf_wage_ceiling_previous() -> float:
    """The PF wage ceiling before 17 Sep 2026 (Rs 15,000)."""
    from kreativ_attendance.attendance.statutory import PF_WAGE_CEILING_PREVIOUS

    return _statutory_value("pf_wage_ceiling_previous", PF_WAGE_CEILING_PREVIOUS)


def esi_wage_ceiling() -> float:
    """The ESI coverage ceiling (Rs 21,000)."""
    from kreativ_attendance.attendance.statutory import ESI_WAGE_CEILING

    return _statutory_value("esi_wage_ceiling", ESI_WAGE_CEILING)


def esi_wage_ceiling_pwd() -> float:
    """The ESI coverage ceiling for a person with disability (Rs 25,000)."""
    from kreativ_attendance.attendance.statutory import ESI_WAGE_CEILING_PWD

    return _statutory_value("esi_wage_ceiling_pwd", ESI_WAGE_CEILING_PWD)


def statutory_settings() -> dict:
    """Every statutory value in one dict — used by the preview, the Salary
    Slip cross-check and the formula sync patch, so they cannot disagree."""
    return {
        "pf_wage_ceiling": pf_wage_ceiling(),
        "pf_wage_ceiling_previous": pf_wage_ceiling_previous(),
        "esi_wage_ceiling": esi_wage_ceiling(),
        "esi_wage_ceiling_pwd": esi_wage_ceiling_pwd(),
    }


def set_state(period: str, status: str):
    """Record the outcome of the last monthly close."""
    from frappe.utils import now_datetime
    try:
        doc = frappe.get_single("KG Attendance Settings")
        doc.last_closed_period = period
        doc.last_close_status = status
        doc.last_close_at = now_datetime()
        doc.flags.ignore_permissions = True
        doc.flags.ignore_validate = True
        doc.save(ignore_permissions=True)
    except Exception:
        frappe.log_error(title="KG Attendance: could not record close state",
                         message=frappe.get_traceback())


def already_closed(period: str) -> bool:
    return (get("last_closed_period") or "") == period and \
           (get("last_close_status") or "") == "ok"
