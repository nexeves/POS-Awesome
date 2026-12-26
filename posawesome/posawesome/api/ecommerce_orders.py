# -*- coding: utf-8 -*-
# Copyright (c) 2026, Al Rasam and contributors
# For license information, please see license.txt
"""POS-facing API for Ecommerce Sales Orders.

Orders placed from the Al Rasam storefront land as `Ecommerce Sales Order`
documents (the `alrasam` app). This module lets a cashier see the ones that
belong to their branch, tell at a glance which are already invoiced, and pull
one into the POS cart so payment is collected through the normal Payments
screen — producing a submitted Sales Invoice that is linked back to the order
and counted in the open shift.

The `alrasam` app is an optional peer: every entry point degrades to an empty
result when the Ecommerce Sales Order doctype is not installed, and the mapper
is imported lazily inside the one function that needs it.
"""

from __future__ import unicode_literals

import json

import frappe
from frappe import _
from frappe.utils import flt

ESO_DOCTYPE = "Ecommerce Sales Order"

# An order closed by staff is not work waiting for a cashier, whatever its
# billed percentage says.
CLOSED_BILLING_STATUS = "Closed"

LIST_FIELDS = [
    "name",
    "customer",
    "customer_name",
    "contact_phone",
    "transaction_date",
    "delivery_date",
    "grand_total",
    "currency",
    "ecommerce_status",
    "billing_status",
    "per_billed",
    "per_delivered",
    "set_warehouse",
    "company",
    "creation",
]

PAYMENT_DOCTYPE = "Ecommerce Payment"

# Statuses on an Ecommerce Payment that mean money was actually collected.
# A partially refunded order still had money taken, so the remaining balance
# is what the invoice should show as already settled.
PREPAID_STATUSES = ("Paid", "Partially Refunded")


def _ecommerce_installed():
    return bool(frappe.db.exists("DocType", ESO_DOCTYPE))


def _payments_installed():
    return bool(frappe.db.exists("DocType", PAYMENT_DOCTYPE))


def _prepayment_for(order_name):
    """What the customer already paid online for this order, if anything.

    Returns None for an order that was not paid by card. Cashiers must not be
    asked to collect money that has already been taken, so every path that
    puts an order in front of them consults this.
    """
    if not _payments_installed():
        return None

    payment_name = frappe.db.get_value(ESO_DOCTYPE, order_name, "custom_ecommerce_payment")
    if not payment_name:
        return None

    payment = frappe.db.get_value(
        PAYMENT_DOCTYPE,
        payment_name,
        ["name", "status", "amount", "refunded_amount", "currency", "card_name", "masked_card"],
        as_dict=True,
    )
    if not payment or payment.status not in PREPAID_STATUSES:
        return None

    payment["net_paid"] = flt(payment.amount) - flt(payment.refunded_amount)
    return payment if payment["net_paid"] > 0 else None


def _parse_profile(pos_profile):
    """POS Profile arrives as a JSON string of the whole doc — the convention
    already used by get_items / get_customer_names in api/posapp.py."""
    if isinstance(pos_profile, str):
        return json.loads(pos_profile)
    return pos_profile or {}


def _scope_filters(profile):
    """Restrict to submitted, non-cancelled orders for this terminal's branch.

    `set_warehouse` is stamped by the storefront's `place_order` from the store
    the customer picked, so it is the branch key. A profile without a warehouse
    sees every order for its company.
    """
    filters = {
        "docstatus": 1,
        "company": profile.get("company"),
        "ecommerce_status": ["!=", "Cancelled"],
    }
    if profile.get("warehouse"):
        filters["set_warehouse"] = profile.get("warehouse")
    return filters


def _apply_billing_filter(filters, billing_filter):
    """Split on `per_billed`, not on the stored `billing_status`.

    `billing_status` is only rewritten when an invoice is submitted or
    cancelled and is demonstrably stale on existing data (orders sitting at
    "Not Billed" with per_billed = 100 and a real invoice against them).
    `per_billed` is recomputed from the invoice lines, so it is the honest
    answer — and using it here keeps the list in step with the guard in
    create_sales_invoice_from_ecommerce_order, which would otherwise refuse an
    order the list had just advertised as pending.
    """
    if billing_filter == "Converted":
        filters["per_billed"] = [">=", 100]
    elif billing_filter == "All":
        pass
    else:
        filters["per_billed"] = ["<", 100]
        filters["billing_status"] = ["!=", CLOSED_BILLING_STATUS]
    return filters


def _attach_invoices(orders):
    """One extra query for the whole page, not one per row."""
    if not orders:
        return orders

    names = [o["name"] for o in orders]
    rows = frappe.get_all(
        "Sales Invoice",
        filters={
            "custom_ecommerce_sales_order": ["in", names],
            "docstatus": 1,
        },
        fields=["name", "custom_ecommerce_sales_order", "grand_total"],
        limit_page_length=0,
    )

    by_order = {}
    for row in rows:
        by_order.setdefault(row["custom_ecommerce_sales_order"], []).append(row["name"])

    for order in orders:
        order["invoices"] = by_order.get(order["name"], [])

    return _attach_prepayments(orders)


def _attach_prepayments(orders):
    """Flag the orders that were already paid by card in the app.

    Same one-query-per-page shape as `_attach_invoices`. The cashier needs to
    see this on the list, before they open anything — an order that is already
    paid is a hand-over, not a sale to ring up.
    """
    if not orders or not _payments_installed():
        for order in orders:
            order["online_paid"] = 0
            order["online_paid_amount"] = 0
        return orders

    by_payment = {
        o["name"]: frappe.db.get_value(ESO_DOCTYPE, o["name"], "custom_ecommerce_payment")
        for o in orders
    }
    payment_names = [p for p in by_payment.values() if p]

    paid = {}
    if payment_names:
        for row in frappe.get_all(
            PAYMENT_DOCTYPE,
            filters={"name": ["in", payment_names], "status": ["in", PREPAID_STATUSES]},
            fields=["name", "amount", "refunded_amount", "card_name"],
            limit_page_length=0,
        ):
            paid[row["name"]] = row

    for order in orders:
        row = paid.get(by_payment.get(order["name"]))
        net = flt(row["amount"]) - flt(row["refunded_amount"]) if row else 0
        order["online_paid"] = 1 if net > 0 else 0
        order["online_paid_amount"] = net
        order["online_card_name"] = row["card_name"] if row else None

    return orders


def get_ecommerce_print_format():
    """The print format for invoices made from an app order, or None.

    None whenever it cannot be used (alrasam not installed or older than the
    setting, format deleted or disabled), so the till falls back to the POS
    Profile's own format instead of failing to print.
    """
    if not frappe.db.exists("DocType", "Ecommerce Order Settings"):
        return None
    name = frappe.get_cached_doc("Ecommerce Order Settings").get("pos_print_format")
    if name and frappe.db.exists("Print Format", {"name": name, "disabled": 0}):
        return name
    return None


@frappe.whitelist()
def get_ecommerce_orders(pos_profile, billing_filter="Pending", search=None, limit=200):
    """List ecommerce orders for this terminal, newest first."""
    if not _ecommerce_installed():
        return []

    profile = _parse_profile(pos_profile)
    filters = _apply_billing_filter(_scope_filters(profile), billing_filter)

    or_filters = None
    if search:
        or_filters = {
            "name": ["like", "%{0}%".format(search)],
            "customer_name": ["like", "%{0}%".format(search)],
        }

    orders = frappe.get_all(
        ESO_DOCTYPE,
        filters=filters,
        or_filters=or_filters,
        fields=LIST_FIELDS,
        order_by="creation desc",
        limit_page_length=int(limit or 200),
    )

    return _attach_invoices(orders)


@frappe.whitelist()
def get_ecommerce_orders_count(pos_profile):
    """Authoritative badge number: orders for this terminal still to invoice."""
    if not _ecommerce_installed():
        return 0

    profile = _parse_profile(pos_profile)
    filters = _apply_billing_filter(_scope_filters(profile), "Pending")
    return frappe.db.count(ESO_DOCTYPE, filters)


@frappe.whitelist()
def get_ecommerce_order(ecommerce_sales_order):
    """Full order doc, for loading into the POS cart."""
    if not _ecommerce_installed():
        return None

    order = frappe.get_doc(ESO_DOCTYPE, ecommerce_sales_order).as_dict()

    prepaid = _prepayment_for(ecommerce_sales_order)
    order["online_paid"] = 1 if prepaid else 0
    order["online_paid_amount"] = prepaid["net_paid"] if prepaid else 0
    order["online_card_name"] = prepaid["card_name"] if prepaid else None
    order["online_masked_card"] = prepaid["masked_card"] if prepaid else None

    return order


@frappe.whitelist()
def mark_ecommerce_order_processing(ecommerce_sales_order):
    """Signal to the customer's app that a cashier has picked the order up.

    Only nudges "Order Placed" forward — `set_ecommerce_status` preserves a
    manually set "Processing" and computes everything past it from actual
    fulfillment, so this can never fight the controller.
    """
    if not _ecommerce_installed():
        return None

    doc = frappe.get_doc(ESO_DOCTYPE, ecommerce_sales_order)
    if doc.docstatus == 1 and doc.ecommerce_status == "Order Placed":
        doc.db_set("ecommerce_status", "Processing", update_modified=False)
    return doc.ecommerce_status


def _delivered_by_delivery_note(order):
    """Has any submitted Delivery Note already moved stock for this order?

    Checked against Delivery Notes specifically rather than the order's
    `per_delivered`, because that percentage now also counts stock-moving
    invoices — which must not make a later invoice stop updating stock.
    """
    return bool(
        frappe.db.exists(
            "Delivery Note",
            {"custom_ecommerce_sales_order": order.name, "docstatus": 1},
        )
    )


@frappe.whitelist()
def create_sales_invoice_from_ecommerce_order(
    ecommerce_sales_order, pos_profile, pos_opening_shift
):
    """Draft a POS Sales Invoice from an Ecommerce Sales Order.

    The ESO -> Sales Invoice mapping itself already lives in the alrasam app
    (it sets the custom_ecommerce_sales_order links, the ecommerce income
    account and cost center, and skips already-billed lines). What that mapper
    cannot know is the POS context, so this fills in the gaps the plain
    `create_sales_invoice_from_order` leaves open: is_pos, pos_profile,
    posa_pos_opening_shift, naming_series, payments and posa_row_id.

    Goods are handed to the customer at the counter, so the invoice moves the
    stock itself (`update_stock = 1`); the POS flow never creates a Delivery
    Note. If one already exists from the desk, stock is left alone instead.
    """
    if not _ecommerce_installed():
        frappe.throw(_("Ecommerce Sales Order is not installed on this site"))

    from alrasam.alrasam_erp.doctype.ecommerce_sales_order.ecommerce_sales_order import (
        make_sales_invoice,
    )

    profile = _parse_profile(pos_profile)
    order = frappe.get_doc(ESO_DOCTYPE, ecommerce_sales_order)

    if order.docstatus != 1:
        frappe.throw(_("Order {0} is not submitted").format(order.name))

    # `billing_status` is a stored field and can lag behind reality (it is only
    # rewritten when a Sales Invoice is submitted or cancelled). `per_billed`
    # is recomputed from the invoice lines themselves, so trust it as well —
    # otherwise a stale "Not Billed" lets a fully billed order through to an
    # empty mapping and a bare MandatoryError.
    if order.billing_status == "Fully Billed" or flt(order.per_billed) >= 100:
        frappe.throw(_("Order {0} is already fully invoiced").format(order.name))

    invoice = make_sales_invoice(order.name, ignore_permissions=True)

    # The mapper drops lines that are already billed. If that leaves nothing,
    # say so plainly instead of letting the mandatory-items check surface.
    if not invoice.get("items"):
        frappe.throw(
            _("Order {0} has no lines left to invoice").format(order.name)
        )

    invoice.is_pos = 1
    invoice.pos_profile = profile.get("name")
    invoice.posa_pos_opening_shift = pos_opening_shift
    invoice.naming_series = profile.get("naming_series") or invoice.naming_series
    invoice.campaign = invoice.campaign or profile.get("campaign")
    invoice.ignore_pricing_rule = 1

    # Goods are handed over at the counter, so the invoice moves the stock
    # itself. The one exception is an order a Delivery Note already shipped —
    # deducting again would take the same units out of stock twice. The POS
    # flow never creates a Delivery Note, so this only guards against an order
    # that went out through the desk before reaching the till.
    invoice.update_stock = 0 if _delivered_by_delivery_note(order) else 1

    # The terminal's warehouse wins over the one carried by the order. The
    # invoice moves the stock itself, and the goods physically leave the branch
    # the cashier is standing in — not necessarily the branch the order was
    # placed against (an order left on the guest fallback warehouse being the
    # obvious case). Falls back to the order's own warehouse for a profile that
    # has none configured.
    if profile.get("warehouse"):
        invoice.set_warehouse = profile.get("warehouse")
    for item in invoice.items:
        if profile.get("warehouse"):
            item.warehouse = profile.get("warehouse")
        else:
            item.warehouse = item.warehouse or invoice.set_warehouse
        # The POS offers engine keys off posa_row_id. The cart generates one for
        # every line it builds, so a server-built line has to generate its own.
        if not item.get("posa_row_id"):
            item.posa_row_id = frappe.generate_hash(length=20)

    invoice.payments = []
    for row in profile.get("payments") or []:
        invoice.append(
            "payments",
            {
                "mode_of_payment": row.get("mode_of_payment"),
                "default": row.get("default"),
                "amount": 0,
            },
        )

    # The prepaid amount is capped against what this invoice asks for, so its
    # totals have to be current before that is worked out. The mapper computed
    # them, but the warehouse and POS fields set above are change enough to be
    # worth recomputing rather than assuming.
    invoice.run_method("calculate_taxes_and_totals")
    _apply_online_prepayment(invoice, order.name)

    invoice.flags.ignore_permissions = True
    frappe.flags.ignore_account_permission = True
    invoice.save()

    return invoice


def _prepaid_mode_of_payment():
    """Mode of Payment the already-collected card money is recorded against.

    Deliberately has no default: which ledger online card receipts land in is
    an accounting decision, not one to guess. Callers treat a missing value as
    a hard error rather than quietly presenting an unpaid invoice.
    """
    return frappe.db.get_single_value("SmartPay Settings", "mode_of_payment")


def _check_prepaid_mode_account(mode, company, order_name):
    """The online Mode of Payment needs a default account for this company.

    ERPNext resolves that account while saving the invoice and throws there if
    it is missing — halfway through the POS flow, in a message that says
    nothing about online orders. A site can genuinely arrive here unconfigured:
    `alrasam.create_smartpay_fields` creates the Mode of Payment but leaves its
    account blank on purpose, because which ledger online card receipts land in
    is an accounting decision rather than something to guess.

    Saying so up front, before anything is saved, is the difference between a
    cashier who can act on it and one who files a bug.
    """
    if frappe.db.get_value(
        "Mode of Payment Account", {"parent": mode, "company": company}, "default_account"
    ):
        return

    frappe.throw(
        _(
            "Order {0} was already paid online, but Mode of Payment {1} has no default "
            "account for {2}. Set one in Mode of Payment before billing online orders."
        ).format(order_name, mode, company)
    )


def _payable_total(invoice):
    """What this invoice actually asks for.

    `rounded_total` is only meaningful when rounding is on for this document;
    reading it unconditionally would leave a few baisa outstanding on a site
    that has rounding disabled, and the cashier would ask a customer who has
    already paid in full for the difference.
    """
    if invoice.get("disable_rounded_total"):
        return flt(invoice.grand_total)
    return flt(invoice.rounded_total or invoice.grand_total)


def _apply_online_prepayment(invoice, order_name):
    """Settle the invoice with money the customer already paid in the app.

    Without this the cashier is shown an unpaid invoice for an order that was
    paid by card at checkout, and collecting again would charge the customer
    twice. The prepaid amount is recorded against its own Mode of Payment so
    it lands in the right ledger and is not mistaken for cash in the till at
    shift close.

    Safe to run repeatedly on the same invoice: it rewrites the online row
    rather than appending another one. That is what makes it usable as the
    guard at submit as well as at draft time — the cashier can edit the cart
    in between, and the cap has to be recomputed against whatever the invoice
    asks for now.

    Returns the amount settled; 0 for an order that was not paid online.
    """
    prepaid = _prepayment_for(order_name)
    if not prepaid:
        return 0

    mode = _prepaid_mode_of_payment()
    if not mode:
        # Refuse rather than silently present an unpaid invoice: being told
        # to configure something is recoverable, charging a customer twice
        # is not.
        frappe.throw(
            _(
                "Order {0} was already paid online, but no Mode of Payment is configured "
                "in SmartPay Settings to record it against. Set one before billing online orders."
            ).format(order_name)
        )

    _check_prepaid_mode_account(mode, invoice.company, order_name)

    # Only ever what this invoice is actually for. A partially invoiced order,
    # or one partially refunded, must not settle more than its own total.
    applied = min(flt(prepaid["net_paid"]), _payable_total(invoice))

    for row in invoice.payments:
        if row.mode_of_payment == mode:
            row.amount = applied
            break
    else:
        invoice.append("payments", {"mode_of_payment": mode, "amount": applied, "default": 0})

    invoice.custom_ecommerce_payment = prepaid["name"]

    # Read by Payments.vue, which locks that row and works the rest of the
    # screen out from what is left to collect. `__onload` rides along with
    # `as_dict`, so it reaches the browser with the doc — but it does not
    # survive a reload from the database, which is why every entry point that
    # hands the invoice back comes through here rather than setting it once.
    invoice.set_onload("posa_online_prepaid_amount", applied)
    invoice.set_onload("posa_online_mode_of_payment", mode)
    invoice.set_onload("posa_online_card_name", prepaid.get("card_name"))
    invoice.set_onload("posa_online_masked_card", prepaid.get("masked_card"))
    # A customer who paid for more than the invoice now asks for is owed the
    # difference back through the gateway. The cashier must not hand that over
    # as cash from the till, so the screen has to be able to say so.
    invoice.set_onload("posa_online_overpaid_amount", flt(prepaid["net_paid"]) - applied)

    return applied


@frappe.whitelist()
def update_invoice_from_ecommerce_order(data):
    """Save the cashier's edits to an online order's draft invoice.

    The generic `update_invoice_from_order` cannot be used for these. The cart
    rebuilds `payments` from the POS profile on every trip to the server, which
    drops the online row entirely, and the cap on what was prepaid has to be
    recomputed against whatever the cart now totals — a cashier may have
    changed a line since the invoice was drafted.
    """
    if isinstance(data, str):
        data = json.loads(data)

    invoice_doc = frappe.get_doc("Sales Invoice", data.get("name"))
    invoice_doc.update(data)
    invoice_doc.flags.ignore_permissions = True
    frappe.flags.ignore_account_permission = True

    # Totals are otherwise only recomputed inside validate, i.e. after the
    # point where the cap has to be applied. Computing them here keeps this to
    # a single save.
    invoice_doc.run_method("calculate_taxes_and_totals")
    _apply_online_prepayment(invoice_doc, invoice_doc.get("custom_ecommerce_sales_order"))

    invoice_doc.save()
    return invoice_doc


def enforce_online_prepayment(invoice_doc):
    """Last word on what the online row is worth, applied on the way to submit.

    The payment screen exists to let a cashier move amounts between payment
    rows, so the browser cannot be the thing that guarantees the card money is
    recorded exactly once. Zeroing the online row and taking cash instead, or
    inflating it past what the gateway actually took, both end here.

    A no-op for every invoice that did not come from a prepaid online order,
    which is the overwhelming majority of what goes through the till.
    """
    if not invoice_doc.get("custom_ecommerce_sales_order"):
        return
    if not _ecommerce_installed():
        return
    # A credit note is a refund, not a collection, and its total is negative —
    # settling it against the card row would record the gateway paying the
    # customer a second time. The link field is no_copy so a return should
    # never carry it, but that is one fixture edit away from not being true.
    if invoice_doc.get("is_return"):
        return

    _apply_online_prepayment(invoice_doc, invoice_doc.get("custom_ecommerce_sales_order"))
