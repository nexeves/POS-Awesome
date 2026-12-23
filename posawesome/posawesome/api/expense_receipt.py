import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate, nowdate

ROOT_TYPES = {"Expense": "Expense", "Receipt": "Income", "Bank Deposit": "Asset"}

# System-driven accounts, and party accounts that need a customer/supplier
EXCLUDED_ACCOUNT_TYPES = [
    "Cost of Goods Sold",
    "Stock Adjustment",
    "Depreciation",
    "Round Off",
    "Tax",
    "Receivable",
    "Payable",
]


@frappe.whitelist()
def get_entry_options():
    shift, profile = get_shift_and_profile()
    return {
        "pos_opening_shift": shift,
        "pos_profile": profile.name,
        "company": profile.company,
        "cost_center": profile.cost_center,
        "currency": profile.currency,
        "today": nowdate(),
        "allow_change_posting_date": profile.posa_allow_change_posting_date,
        "default_mode_of_payment": profile.posa_cash_mode_of_payment,
        "modes_of_payment": [d.mode_of_payment for d in profile.payments],
        "accounts": {
            entry_type: get_accounts(entry_type, profile) for entry_type in ROOT_TYPES
        },
    }


@frappe.whitelist(methods=["POST"])
def create_entry(
    pos_opening_shift,
    entry_type,
    account,
    mode_of_payment,
    amount,
    posting_date=None,
    remarks=None,
):
    shift, profile = get_shift_and_profile(pos_opening_shift)

    if entry_type not in ROOT_TYPES:
        frappe.throw(_("Please select Expense, Receipt or Bank Deposit"))
    if not profile.cost_center:
        frappe.throw(_("Please set a Cost Center in POS Profile {0}").format(profile.name))
    if account not in [d.name for d in get_account_list(entry_type, profile.company)]:
        frappe.throw(_("Account {0} is not allowed for {1}").format(account, _(entry_type)))

    amount = flt(amount, 2)
    if amount <= 0:
        frappe.throw(_("Amount should be greater than zero"))

    posting_date = getdate(posting_date or nowdate())
    if posting_date > getdate(nowdate()):
        frappe.throw(_("Date cannot be in the future"))
    if posting_date != getdate(nowdate()) and not profile.posa_allow_change_posting_date:
        frappe.throw(_("Changing the date is not allowed in POS Profile {0}").format(profile.name))

    payment_account = get_payment_account(mode_of_payment, profile)
    remarks = (remarks or "").strip()
    # Expenses and deposits take money out of the mode of payment, receipts put it in
    is_outgoing = entry_type != "Receipt"

    je = frappe.new_doc("Journal Entry")
    je.update(
        {
            "voucher_type": "Journal Entry",
            "company": profile.company,
            "posting_date": posting_date,
            "mode_of_payment": mode_of_payment,
            "user_remark": remarks,
            "posa_entry_type": entry_type,
            "posa_pos_profile": profile.name,
            "posa_pos_opening_shift": shift,
        }
    )
    if je.meta.has_field("cost_center"):
        je.cost_center = profile.cost_center

    je.append(
        "accounts",
        {
            "account": account,
            "debit_in_account_currency": amount if is_outgoing else 0,
            "credit_in_account_currency": 0 if is_outgoing else amount,
            "cost_center": profile.cost_center,
        },
    )
    je.append(
        "accounts",
        {
            "account": payment_account,
            "debit_in_account_currency": 0 if is_outgoing else amount,
            "credit_in_account_currency": amount if is_outgoing else 0,
            "cost_center": profile.cost_center,
        },
    )
    je.flags.ignore_permissions = True
    je.insert()
    je.submit()
    return je.name


@frappe.whitelist()
def get_entries(from_date=None, to_date=None):
    profile = get_shift_and_profile()[1]
    # Matched on the shift's user, not the owner, so an entry amended by accounts stays listed
    return frappe.db.sql(
        """
        select
            je.name, je.posting_date, je.creation, je.posa_entry_type as entry_type,
            je.mode_of_payment, je.total_debit as amount, je.user_remark as remarks,
            je.docstatus, group_concat(distinct trim(acc.account_name) separator ', ') as account
        from `tabJournal Entry` je
        inner join `tabPOS Opening Shift` shift on shift.name = je.posa_pos_opening_shift
        inner join `tabJournal Entry Account` jea on jea.parent = je.name
            and if(je.posa_entry_type = 'Receipt', jea.credit, jea.debit) > 0
        inner join `tabAccount` acc on acc.name = jea.account
        where je.posa_pos_profile = %(pos_profile)s
            and shift.user = %(user)s
            and je.posting_date between %(from_date)s and %(to_date)s
        group by je.name
        order by je.posting_date desc, je.creation desc
        """,
        {
            "pos_profile": profile.name,
            "user": frappe.session.user,
            "from_date": getdate(from_date or nowdate()),
            "to_date": getdate(to_date or nowdate()),
        },
        as_dict=True,
    )


def get_shift_and_profile(pos_opening_shift=None):
    filters = {
        "user": frappe.session.user,
        "pos_closing_shift": ["in", ["", None]],
        "docstatus": 1,
        "status": "Open",
    }
    if pos_opening_shift:
        filters["name"] = pos_opening_shift

    shifts = frappe.get_all(
        "POS Opening Shift",
        filters=filters,
        fields=["name", "pos_profile"],
        order_by="period_start_date desc",
        limit=1,
    )
    if not shifts:
        frappe.throw(_("You do not have an open POS shift. Please open a shift and try again."))

    profile = frappe.get_doc("POS Profile", shifts[0].pos_profile)
    profile.check_permission("read")
    return shifts[0].name, profile


def get_account_list(entry_type, company):
    if entry_type == "Bank Deposit":
        return get_bank_accounts(company)

    filters = {
        "company": company,
        "root_type": ROOT_TYPES[entry_type],
        "is_group": 0,
        "disabled": 0,
        "account_type": ["not in", EXCLUDED_ACCOUNT_TYPES],
    }
    # Sales are booked through invoices only
    sales_account = frappe.get_cached_value("Company", company, "default_income_account")
    if sales_account:
        filters["name"] = ["!=", sales_account]

    return frappe.get_all(
        "Account", filters=filters, fields=["name", "account_name"], order_by="account_name"
    )


def get_bank_accounts(company):
    # By parent group, as several bank accounts have no account type. The UPI, card
    # and employee cash accounts are in the same group but are not deposit targets.
    return frappe.db.sql(
        """
        select acc.name, acc.account_name
        from `tabAccount` acc
        inner join `tabAccount` parent on parent.name = acc.parent_account
        where acc.company = %(company)s and acc.root_type = 'Asset'
            and acc.is_group = 0 and acc.disabled = 0
            and (acc.account_type = 'Bank' or parent.account_type = 'Bank')
            and acc.name not in (
                select mopa.default_account
                from `tabMode of Payment Account` mopa
                inner join `tabMode of Payment` mop on mop.name = mopa.parent
                left join `tabPOS Payment Method` method on method.mode_of_payment = mop.name
                where mopa.company = %(company)s and ifnull(mopa.default_account, '') != ''
                    and (method.name is not null or mop.type = 'Cash')
            )
        order by acc.account_name
        """,
        {"company": company},
        as_dict=True,
    )


def get_accounts(entry_type, profile):
    amount_field = "credit" if entry_type == "Receipt" else "debit"
    usage = dict(
        frappe.db.sql(
            f"""
            select jea.account, count(*)
            from `tabJournal Entry` je
            inner join `tabJournal Entry Account` jea on jea.parent = je.name
            where je.docstatus = 1 and je.company = %s and je.posting_date >= %s
                and jea.cost_center = %s and jea.{amount_field} > 0
            group by jea.account
            """,
            (profile.company, add_days(nowdate(), -90), profile.cost_center),
        )
    )
    accounts = get_account_list(entry_type, profile.company)
    for d in accounts:
        d.account_name = d.account_name.strip()
        d.usage = usage.get(d.name, 0)
    return sorted(accounts, key=lambda d: d.account_name.lower())


def get_payment_account(mode_of_payment, profile):
    if mode_of_payment not in [d.mode_of_payment for d in profile.payments]:
        frappe.throw(
            _("Mode of Payment {0} is not in POS Profile {1}").format(mode_of_payment, profile.name)
        )
    account = frappe.db.get_value(
        "Mode of Payment Account",
        {"parent": mode_of_payment, "company": profile.company},
        "default_account",
    )
    if not account:
        frappe.throw(
            _("Please set the default account of Mode of Payment {0} for {1}").format(
                mode_of_payment, profile.company
            )
        )
    return account
