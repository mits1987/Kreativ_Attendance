"""Create the payroll GL accounts and map every Salary Component to one.

WHY
---
A Salary Slip is only a piece of paper until it is posted. The Payroll Entry
turns it into a journal entry, and it needs an ACCOUNT for every Salary
Component:

    Earning    DEBIT the component's account   (an expense account)
    Deduction  CREDIT the component's account  (a liability account)

Without the mapping HRMS refuses to post the Payroll Entry at all, and the
payroll sits as a draft while the month-end deadline passes.

THE ACCOUNTS
------------
    Salary - KG                 the expense every earning is charged to
    PF Payable - KG             employee provident fund, payable to EPFO
    ESI Payable - KG            employee ESI, payable to ESIC
    PT Payable - KG             Gujarat professional tax, payable to the state
    LWF Payable - KG            Labour Welfare Fund, payable to the board

The four statutory payables sit under the company's "Duties and Taxes" group
with the GST and TDS accounts they belong beside.

The EMPLOYER's PF and ESI contribution is a cost of the company, not a
deduction from the employee, so it is an expense account. The site already
has "EPFO PAYMENT - KG" and "ESIC PAYMENT - KG" for that; they are verified
here and only created if they are missing, so the day employer-contribution
components are switched on the accounts are already there.

Run by `bench --site <site> migrate`. Safe to run twice: every step checks
before it writes.
"""
import frappe

# The statutory payables: (account_name, account_type).
STATUTORY_PAYABLES = [
    ("PF Payable", "Tax"),
    ("ESI Payable", "Tax"),
    ("PT Payable", "Tax"),
    ("LWF Payable", "Tax"),
]

# Earning components -> the salary expense account.
EARNING_COMPONENTS = [
    "Basic",
    "HRA",
    "Conveyance Allowance",
    "Medical Allowance",
    "Other Allowance",
    "Overtime",
    "Production Bonus",
]

# Deduction components -> the liability they are credited to.
DEDUCTION_COMPONENTS = {
    "PF": "PF Payable",
    "ESI": "ESI Payable",
    "PT": "PT Payable",
    "LWF": "LWF Payable",
}

# The employer's statutory contribution is an expense. (wanted account_name,
# account_name used on this site if the wanted one is missing).
EMPLOYER_CONTRIBUTION_EXPENSE = [
    ("EPFO Employer Contribution", "EPFO PAYMENT"),
    ("ESIC Employer Contribution", "ESIC PAYMENT"),
]


def execute():
    company = (
        frappe.defaults.get_global_default("company")
        or frappe.db.get_value("Company", {}, "name")
    )
    if not company:
        print("SKIPPED: no Company found.")
        return

    created = []

    # --- The accounts ---------------------------------------------------
    salary_expense = _ensure_account(
        "Salary", company, "Expense", "Indirect Expense",
        _account_name("Indirect Expenses", company),
        created,
    )
    taxes_group = _account_name("Duties and Taxes", company)

    payables = {}
    for account_name, account_type in STATUTORY_PAYABLES:
        payables[account_name] = _ensure_account(
            account_name, company, "Liability", account_type,
            taxes_group, created,
        )

    for wanted, fallback in EMPLOYER_CONTRIBUTION_EXPENSE:
        existing = _account_name(fallback, company)
        if existing:
            continue
        _ensure_account(
            wanted, company, "Expense", "Indirect Expense",
            _account_name("Indirect Expenses", company), created,
        )

    # --- The mapping ----------------------------------------------------
    mapped = []
    for component in EARNING_COMPONENTS:
        if _map_component(component, company, salary_expense):
            mapped.append(component)
    for component, payable in DEDUCTION_COMPONENTS.items():
        account = payables.get(payable)
        if account and _map_component(component, company, account):
            mapped.append(component)

    frappe.db.commit()

    print(f"\nPayroll GL accounts ready for '{company}'.")
    if created:
        print(f"  Accounts created : {', '.join(created)}")
    else:
        print("  Accounts created : none - they were all already there")
    print(f"  Components mapped: {len(mapped)} ({', '.join(sorted(mapped))})")


def _account_name(account_name, company):
    """The doc name of an account, looked up by its plain name + company."""
    return frappe.db.get_value(
        "Account", {"account_name": account_name, "company": company}, "name"
    )


def _ensure_account(account_name, company, root_type, account_type, parent, created):
    """Return the account's doc name, creating it when it does not exist."""
    existing = _account_name(account_name, company)
    if existing:
        return existing

    if not parent:
        print(f"  SKIPPED '{account_name}' - its parent group does not exist.")
        return None

    doc = frappe.get_doc({
        "doctype": "Account",
        "account_name": account_name,
        "company": company,
        "root_type": root_type,
        "account_type": account_type,
        "parent_account": parent,
        "report_type": "Balance Sheet" if root_type in ("Asset", "Liability") else "Profit and Loss",
    })
    doc.insert(ignore_permissions=True)
    created.append(doc.name)
    print(f"  created account {doc.name}")
    return doc.name


def _map_component(component, company, account):
    """Point one Salary Component at an account. True when it changed."""
    if not account or not frappe.db.exists("Salary Component", component):
        return False

    doc = frappe.get_doc("Salary Component", component)
    rows = [r for r in (doc.accounts or []) if r.company == company]
    if len(rows) == 1 and rows[0].account == account:
        return False

    doc.set("accounts", [{"company": company, "account": account}])
    doc.save(ignore_permissions=True)
    print(f"  {component:24} -> {account}")
    return True
