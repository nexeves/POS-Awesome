# -*- coding: utf-8 -*-
# Copyright (c) 2020, Youssef Restom and contributors
# For license information, please see license.txt

from __future__ import unicode_literals
import json
import frappe
from frappe.utils import nowdate, flt, cstr, getdate
from frappe import _
from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_bank_cash_account
from erpnext.stock.get_item_details import get_item_details
from erpnext.accounts.doctype.pos_profile.pos_profile import get_item_groups
from frappe.utils.background_jobs import enqueue
from erpnext.accounts.party import get_party_bank_account
from erpnext.accounts.utils import get_balance_on, update_voucher_outstanding
from erpnext.accounts.doctype.payment_entry.payment_entry import (
    get_outstanding_on_journal_entry,
)
from erpnext.stock.doctype.batch.batch import (
    get_batch_no,
    get_batch_qty,
    set_batch_nos,
)
from erpnext.accounts.doctype.payment_request.payment_request import (
    get_dummy_message,
    get_existing_payment_request_amount,
)

from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
from espanshe_erp.espanshe_erp.overrides.loyalty import (
    get_loyalty_program_details_with_points_all_companies as get_loyalty_program_details_with_points,
)
from posawesome.posawesome.doctype.pos_coupon.pos_coupon import check_coupon_code
from posawesome.posawesome.doctype.delivery_charges.delivery_charges import (
    get_applicable_delivery_charges as _get_applicable_delivery_charges,
)
from frappe.utils.caching import redis_cache


@frappe.whitelist()
def get_opening_dialog_data():
    data = {}
    data["companies"] = frappe.get_list("Company", limit_page_length=0, order_by="name")
    data["pos_profiles_data"] = frappe.get_list(
        "POS Profile",
        filters={"disabled": 0},
        fields=["name", "company", "currency"],
        limit_page_length=0,
        order_by="name",
    )

    pos_profiles_list = []
    for i in data["pos_profiles_data"]:
        pos_profiles_list.append(i.name)

    payment_method_table = (
        "POS Payment Method" if get_version() == 13 else "Sales Invoice Payment"
    )
    data["payments_method"] = frappe.get_list(
        payment_method_table,
        filters={"parent": ["in", pos_profiles_list]},
        fields=["*"],
        limit_page_length=0,
        order_by="parent",
        ignore_permissions=True,
    )
    # set currency from pos profile
    for mode in data["payments_method"]:
        mode["currency"] = frappe.get_cached_value(
            "POS Profile", mode["parent"], "currency"
        )

    return data


@frappe.whitelist()
def create_opening_voucher(pos_profile, company, balance_details):
    balance_details = json.loads(balance_details)

    new_pos_opening = frappe.get_doc(
        {
            "doctype": "POS Opening Shift",
            "period_start_date": frappe.utils.get_datetime(),
            "posting_date": frappe.utils.getdate(),
            "user": frappe.session.user,
            "pos_profile": pos_profile,
            "company": company,
            "docstatus": 1,
        }
    )
    new_pos_opening.set("balance_details", balance_details)
    new_pos_opening.insert(ignore_permissions=True)

    data = {}
    data["pos_opening_shift"] = new_pos_opening.as_dict()
    update_opening_shift_data(data, new_pos_opening.pos_profile)
    return data


@frappe.whitelist()
def check_opening_shift(user):
    open_vouchers = frappe.db.get_all(
        "POS Opening Shift",
        filters={
            "user": user,
            "pos_closing_shift": ["in", ["", None]],
            "docstatus": 1,
            "status": "Open",
        },
        fields=["name", "pos_profile"],
        order_by="period_start_date desc",
    )
    data = ""
    if len(open_vouchers) > 0:
        data = {}
        data["pos_opening_shift"] = frappe.get_doc(
            "POS Opening Shift", open_vouchers[0]["name"]
        )
        update_opening_shift_data(data, open_vouchers[0]["pos_profile"])
    return data


def update_opening_shift_data(data, pos_profile):
    data["pos_profile"] = frappe.get_doc("POS Profile", pos_profile)
    data["company"] = frappe.get_doc("Company", data["pos_profile"].company)
    allow_negative_stock = frappe.get_value(
        "Stock Settings", None, "allow_negative_stock"
    )
    data["stock_settings"] = {}
    data["stock_settings"].update({"allow_negative_stock": allow_negative_stock})


@frappe.whitelist()
def get_items(
    pos_profile, price_list=None, item_group="", search_value="", customer=None
):
    _pos_profile = json.loads(pos_profile)
    ttl = _pos_profile.get("posa_server_cache_duration")
    if ttl:
        ttl = int(ttl) * 30

    @redis_cache(ttl=ttl or 1800)
    def __get_items(pos_profile, price_list, item_group, search_value, customer=None):
        return _get_items(pos_profile, price_list, item_group, search_value, customer)

    def _get_items(pos_profile, price_list, item_group, search_value, customer=None):
        pos_profile = json.loads(pos_profile)
        today = nowdate()
        data = dict()
        posa_display_items_in_stock = pos_profile.get("posa_display_items_in_stock")
        search_serial_no = pos_profile.get("posa_search_serial_no")
        search_batch_no = pos_profile.get("posa_search_batch_no")
        posa_show_template_items = pos_profile.get("posa_show_template_items")
        warehouse = pos_profile.get("warehouse")
        use_limit_search = pos_profile.get("pose_use_limit_search")
        search_limit = 0

        if not price_list:
            price_list = pos_profile.get("selling_price_list")

        limit = ""

        condition = ""
        condition += get_item_group_condition(pos_profile.get("name"))

        if use_limit_search:
            search_limit = pos_profile.get("posa_search_limit") or 500
            if search_value:
                data = search_serial_or_batch_or_barcode_number(
                    search_value, search_serial_no
                )

            item_code = data.get("item_code") if data.get("item_code") else search_value
            serial_no = data.get("serial_no") if data.get("serial_no") else ""
            batch_no = data.get("batch_no") if data.get("batch_no") else ""
            barcode = data.get("barcode") if data.get("barcode") else ""

            condition += get_seearch_items_conditions(
                item_code, serial_no, batch_no, barcode
            )
            if item_group:
                condition += " AND item_group like '%{item_group}%'".format(
                    item_group=item_group
                )
            limit = " LIMIT {search_limit}".format(search_limit=search_limit)

        if not posa_show_template_items:
            condition += " AND has_variants = 0"

        result = []

        items_data = frappe.db.sql(
            """
            SELECT
                name AS item_code,
                item_name,
                description,
                stock_uom,
                image,
                is_stock_item,
                has_variants,
                variant_of,
                item_group,
                idx as idx,
                has_batch_no,
                has_serial_no,
                max_discount,
                brand
            FROM
                `tabItem`
            WHERE
                disabled = 0
                    AND is_sales_item = 1
                    AND is_fixed_asset = 0
                    {condition}
            ORDER BY
                item_name asc
            {limit}
                """.format(
                condition=condition, limit=limit
            ),
            as_dict=1,
        )

        if items_data:
            items = [d.item_code for d in items_data]

            # --- Bulk query: Item Prices (already bulk) ---
            item_prices_data = frappe.get_all(
                "Item Price",
                fields=["item_code", "price_list_rate", "currency", "uom"],
                filters={
                    "price_list": price_list,
                    "item_code": ["in", items],
                    "currency": pos_profile.get("currency"),
                    "selling": 1,
                    "valid_from": ["<=", today],
                    "customer": ["in", ["", None, customer]],
                },
                or_filters=[
                    ["valid_upto", ">=", today],
                    ["valid_upto", "in", ["", None]],
                ],
                order_by="valid_from ASC, valid_upto DESC",
            )

            item_prices = {}
            for d in item_prices_data:
                item_prices.setdefault(d.item_code, {})
                item_prices[d.item_code][d.get("uom") or "None"] = d

            # --- Bulk query: Barcodes ---
            all_barcodes = frappe.get_all(
                "Item Barcode",
                filters={"parent": ["in", items]},
                fields=["parent", "barcode", "posa_uom"],
                limit_page_length=0,
            )
            barcodes_map = {}
            for b in all_barcodes:
                barcodes_map.setdefault(b.parent, []).append(
                    {"barcode": b.barcode, "posa_uom": b.posa_uom}
                )

            # --- Bulk query: Stock from Bin table ---
            stock_map = {}
            if posa_display_items_in_stock or use_limit_search:
                all_stock = frappe.get_all(
                    "Bin",
                    filters={"item_code": ["in", items], "warehouse": warehouse},
                    fields=["item_code", "actual_qty"],
                    limit_page_length=0,
                )
                stock_map = {s.item_code: flt(s.actual_qty) for s in all_stock}

            # --- Bulk query: Serial Numbers ---
            serial_map = {}
            if search_serial_no:
                all_serials = frappe.get_all(
                    "Serial No",
                    filters={
                        "item_code": ["in", items],
                        "status": "Active",
                        "warehouse": warehouse,
                    },
                    fields=["item_code", "name as serial_no"],
                    limit_page_length=0,
                )
                for s in all_serials:
                    serial_map.setdefault(s.item_code, []).append(
                        {"serial_no": s.serial_no}
                    )

            # --- Bulk query: Batch data ---
            batch_map = {}
            if search_batch_no:
                all_batch_qty = frappe.db.sql(
                    """
                    SELECT batch_no, item_code, SUM(actual_qty) as qty
                    FROM `tabStock Ledger Entry`
                    WHERE warehouse = %s AND item_code IN ({items})
                        AND is_cancelled = 0 AND batch_no IS NOT NULL AND batch_no != ''
                    GROUP BY batch_no, item_code
                    HAVING SUM(actual_qty) > 0
                    """.format(items=", ".join(["%s"] * len(items))),
                    [warehouse] + items,
                    as_dict=1,
                )
                batch_nos = [b.batch_no for b in all_batch_qty]
                batch_docs_map = {}
                if batch_nos:
                    batch_docs_data = frappe.get_all(
                        "Batch",
                        filters={"name": ["in", batch_nos], "disabled": 0},
                        fields=["name", "expiry_date", "posa_batch_price", "manufacturing_date"],
                        limit_page_length=0,
                    )
                    batch_docs_map = {b.name: b for b in batch_docs_data}

                for bq in all_batch_qty:
                    bdoc = batch_docs_map.get(bq.batch_no)
                    if not bdoc:
                        continue
                    if bdoc.expiry_date and str(bdoc.expiry_date) <= str(today):
                        continue
                    batch_map.setdefault(bq.item_code, []).append(
                        {
                            "batch_no": bq.batch_no,
                            "batch_qty": bq.qty,
                            "expiry_date": bdoc.expiry_date,
                            "batch_price": bdoc.posa_batch_price,
                            "manufacturing_date": bdoc.manufacturing_date,
                        }
                    )

            # --- Bulk query: Variant Attributes ---
            attributes_map = {}
            item_attributes_map = {}
            if posa_show_template_items:
                variant_parents = [i.item_code for i in items_data if i.has_variants]
                variant_children = [i.item_code for i in items_data if i.variant_of]

                if variant_parents:
                    attributes_map = _bulk_get_item_attributes(variant_parents)

                if variant_children:
                    all_variant_attrs = frappe.get_all(
                        "Item Variant Attribute",
                        fields=["parent", "attribute", "attribute_value"],
                        filters={
                            "parent": ["in", variant_children],
                            "parentfield": "attributes",
                        },
                        limit_page_length=0,
                    )
                    for va in all_variant_attrs:
                        item_attributes_map.setdefault(va.parent, []).append(
                            {"attribute": va.attribute, "attribute_value": va.attribute_value}
                        )

            # --- Build result using pre-fetched data ---
            for item in items_data:
                item_code = item.item_code
                item_price = {}
                if item_prices.get(item_code):
                    item_price = (
                        item_prices.get(item_code).get(item.stock_uom)
                        or item_prices.get(item_code).get("None")
                        or {}
                    )

                item_stock_qty = stock_map.get(item_code, 0)

                if posa_display_items_in_stock and (
                    not item_stock_qty or item_stock_qty < 0
                ) and item.is_stock_item:
                    pass
                else:
                    row = {}
                    row.update(item)
                    row.update(
                        {
                            "rate": item_price.get("price_list_rate") or 0,
                            "currency": item_price.get("currency")
                            or pos_profile.get("currency"),
                            "item_barcode": barcodes_map.get(item_code, []),
                            "actual_qty": item_stock_qty or 0,
                            "serial_no_data": serial_map.get(item_code, []),
                            "batch_no_data": batch_map.get(item_code, []),
                            "attributes": attributes_map.get(item_code, ""),
                            "item_attributes": item_attributes_map.get(item_code, ""),
                        }
                    )
                    result.append(row)
        return result

    if _pos_profile.get("posa_use_server_cache"):
        return __get_items(pos_profile, price_list, item_group, search_value, customer)
    else:
        return _get_items(pos_profile, price_list, item_group, search_value, customer)


def get_item_group_condition(pos_profile):
    cond = " and 1=1"
    item_groups = get_item_groups(pos_profile)
    if item_groups:
        cond = " and item_group in (%s)" % (", ".join(["%s"] * len(item_groups)))

    return cond % tuple(item_groups)


def get_root_of(doctype):
    """Get root element of a DocType with a tree structure"""
    result = frappe.db.sql(
        """select t1.name from `tab{0}` t1 where
		(select count(*) from `tab{1}` t2 where
			t2.lft < t1.lft and t2.rgt > t1.rgt) = 0
		and t1.rgt > t1.lft""".format(
            doctype, doctype
        )
    )
    return result[0][0] if result else None


@frappe.whitelist()
def get_items_groups():
    return frappe.db.sql(
        """
        select name 
        from `tabItem Group`
        where is_group = 0
        order by name
        LIMIT 0, 200 """,
        as_dict=1,
    )


def get_customer_groups(pos_profile):
    customer_groups = []
    if pos_profile.get("customer_groups"):
        # Get items based on the item groups defined in the POS profile
        for data in pos_profile.get("customer_groups"):
            customer_groups.extend(
                [
                    "%s" % frappe.db.escape(d.get("name"))
                    for d in get_child_nodes(
                        "Customer Group", data.get("customer_group")
                    )
                ]
            )

    return list(set(customer_groups))


def get_child_nodes(group_type, root):
    lft, rgt = frappe.db.get_value(group_type, root, ["lft", "rgt"])
    return frappe.db.sql(
        """ Select name, lft, rgt from `tab{tab}` where
			lft >= {lft} and rgt <= {rgt} order by lft""".format(
            tab=group_type, lft=lft, rgt=rgt
        ),
        as_dict=1,
    )


def get_customer_group_condition(pos_profile):
    cond = "disabled = 0"
    customer_groups = get_customer_groups(pos_profile)
    if customer_groups:
        cond = " customer_group in (%s)" % (", ".join(["%s"] * len(customer_groups)))

    return cond % tuple(customer_groups)


@frappe.whitelist()
def get_customer_names(pos_profile):
    _pos_profile = json.loads(pos_profile)
    ttl = _pos_profile.get("posa_server_cache_duration")
    if ttl:
        ttl = int(ttl) * 60

    @redis_cache(ttl=ttl or 1800)
    def __get_customer_names(pos_profile):
        return _get_customer_names(pos_profile)

    def _get_customer_names(pos_profile):
        pos_profile = json.loads(pos_profile)
        condition = ""
        condition += get_customer_group_condition(pos_profile)
        customers = frappe.db.sql(
            """
            SELECT name, mobile_no, email_id, tax_id, customer_name, primary_address
            FROM `tabCustomer`
            WHERE {0}
            ORDER by name
            """.format(
                condition
            ),
            as_dict=1,
        )
        return customers

    if _pos_profile.get("posa_use_server_cache"):
        return __get_customer_names(pos_profile)
    else:
        return _get_customer_names(pos_profile)


@frappe.whitelist()
def search_customers_pos(txt="", pos_profile=None):
    txt = (txt or "").strip()
    if not txt:
        return frappe.db.sql("""
            SELECT name, mobile_no, email_id, tax_id, customer_name, primary_address
            FROM `tabCustomer`
            WHERE disabled = 0
            ORDER BY modified DESC
            LIMIT 20
        """, as_dict=True)

    like = "%" + txt + "%"
    return frappe.db.sql("""
        SELECT name, mobile_no, email_id, tax_id, customer_name, primary_address
        FROM `tabCustomer`
        WHERE disabled = 0
          AND (
            `name`          LIKE %(like)s OR
            `customer_name` LIKE %(like)s OR
            `mobile_no`     LIKE %(like)s OR
            `email_id`      LIKE %(like)s OR
            `tax_id`        LIKE %(like)s
          )
        ORDER BY
            CASE
                WHEN `name`          = %(exact)s THEN 0
                WHEN `customer_name` = %(exact)s THEN 1
                WHEN `name`          LIKE %(like)s THEN 2
                WHEN `mobile_no`     LIKE %(like)s THEN 3
                ELSE 4
            END, modified DESC
        LIMIT 20
    """, {"like": like, "exact": txt}, as_dict=True)


@frappe.whitelist()
def get_sales_person_names(pos_profile=None):
    if not pos_profile:
        return []

    sales_persons = frappe.get_all(
        "Sales Person",
        filters={
            "enabled": 1,
        },
        fields=["name", "sales_person_name"],
        limit_page_length=100000,
    )

    return sales_persons



def add_taxes_from_tax_template(item, parent_doc):
    accounts_settings = frappe.get_cached_doc("Accounts Settings")
    add_taxes_from_item_tax_template = (
        accounts_settings.add_taxes_from_item_tax_template
    )
    if item.get("item_tax_template") and add_taxes_from_item_tax_template:
        item_tax_template = item.get("item_tax_template")
        taxes_template_details = frappe.get_all(
            "Item Tax Template Detail",
            filters={"parent": item_tax_template},
            fields=["tax_type"],
        )

        for tax_detail in taxes_template_details:
            tax_type = tax_detail.get("tax_type")

            found = any(tax.account_head == tax_type for tax in parent_doc.taxes)
            if not found:
                tax_row = parent_doc.append("taxes", {})
                tax_row.update(
                    {
                        "description": str(tax_type).split(" - ")[0],
                        "charge_type": "On Net Total",
                        "account_head": tax_type,
                    }
                )

                if parent_doc.doctype == "Purchase Order":
                    tax_row.update({"category": "Total", "add_deduct_tax": "Add"})
                tax_row.db_insert()


@frappe.whitelist()
def update_invoice_from_order(data):
    data = json.loads(data)
    invoice_doc = frappe.get_doc("Sales Invoice", data.get("name"))
    invoice_doc.update(data)
    invoice_doc.save()
    return invoice_doc
    
@frappe.whitelist()
def update_invoice(data):
    data = json.loads(data)
    if data.get("name"):
        invoice_doc = frappe.get_doc("Sales Invoice", data.get("name"))
        invoice_doc.update(data)
    else:
        invoice_doc = frappe.get_doc(data)

    invoice_doc.set_missing_values()
    invoice_doc.flags.ignore_permissions = True
    frappe.flags.ignore_account_permission = True

    if invoice_doc.is_return and invoice_doc.return_against:
        ref_doc = frappe.get_cached_doc(invoice_doc.doctype, invoice_doc.return_against)
        invoice_doc.update_outstanding_for_self=0
        if not ref_doc.update_stock:
            invoice_doc.update_stock = 0
        if len(invoice_doc.payments) == 0:
            invoice_doc.payments = ref_doc.payments
        invoice_doc.paid_amount = (
            invoice_doc.rounded_total or invoice_doc.grand_total or invoice_doc.total
        )
        for payment in invoice_doc.payments:
            if payment.default:
                payment.amount = invoice_doc.paid_amount
    allow_zero_rated_items = frappe.get_cached_value(
        "POS Profile", invoice_doc.pos_profile, "posa_allow_zero_rated_items"
    )
    for item in invoice_doc.items:
        if not item.rate or item.rate == 0:
            if allow_zero_rated_items:
                item.price_list_rate = 0.00
                item.is_free_item = 1
            else:
                frappe.throw(
                    _("Rate cannot be zero for item {0}").format(item.item_code)
                )
        else:
            item.is_free_item = 0
        add_taxes_from_tax_template(item, invoice_doc)

    if frappe.get_cached_value(
        "POS Profile", invoice_doc.pos_profile, "posa_tax_inclusive"
    ):
        if invoice_doc.get("taxes"):
            for tax in invoice_doc.taxes:
                tax.included_in_print_rate = 1

    today_date = getdate()
    if (
        invoice_doc.get("posting_date")
        and getdate(invoice_doc.posting_date) != today_date
    ):
        invoice_doc.set_posting_time = 1

    invoice_doc.save()
    return invoice_doc


@frappe.whitelist()
def submit_invoice(invoice, data):
    data = json.loads(data)
    invoice = json.loads(invoice)
    invoice_doc = frappe.get_doc("Sales Invoice", invoice.get("name"))
    invoice_doc.update(invoice)
    if invoice.get("posa_delivery_date"):
        invoice_doc.update_stock = 0
    mop_cash_list = [
        i.mode_of_payment
        for i in invoice_doc.payments
        if "cash" in i.mode_of_payment.lower() and i.type == "Cash"
    ]
    if len(mop_cash_list) > 0:
        cash_account = get_bank_cash_account(mop_cash_list[0], invoice_doc.company)
    else:
        cash_account = {
            "account": frappe.get_value(
                "Company", invoice_doc.company, "default_cash_account"
            )
        }

    # creating advance payment
    if data.get("credit_change"):
        advance_payment_entry = frappe.get_doc(
            {
                "doctype": "Payment Entry",
                "mode_of_payment": "Cash",
                "paid_to": cash_account["account"],
                "payment_type": "Receive",
                "party_type": "Customer",
                "party": invoice_doc.get("customer"),
                "paid_amount": invoice_doc.get("credit_change"),
                "received_amount": invoice_doc.get("credit_change"),
                "company": invoice_doc.get("company"),
            }
        )

        advance_payment_entry.flags.ignore_permissions = True
        frappe.flags.ignore_account_permission = True
        advance_payment_entry.save()
        advance_payment_entry.submit()

    # calculating cash
    total_cash = 0
    if data.get("redeemed_customer_credit"):
        total_cash = invoice_doc.total - float(data.get("redeemed_customer_credit"))

    is_payment_entry = 0
    if data.get("redeemed_customer_credit"):
        for row in data.get("customer_credit_dict") or []:
            if row["type"] == "Advance" and row.get("credit_to_redeem"):
                advance = frappe.get_doc("Payment Entry", row["credit_origin"])

                advance_payment = {
                    "reference_type": "Payment Entry",
                    "reference_name": advance.name,
                    "remarks": advance.remarks,
                    "advance_amount": advance.unallocated_amount,
                    "allocated_amount": row["credit_to_redeem"],
                }

                invoice_doc.append("advances", advance_payment)
                invoice_doc.is_pos = 0
                is_payment_entry = 1

        invoice_total = flt(invoice_doc.rounded_total or invoice_doc.grand_total)
        credit = flt(data.get("redeemed_customer_credit"))
        if credit and invoice_total - credit <= 0:
            invoice_doc.is_pos = 0
            for payment in invoice_doc.payments or []:
                payment.amount = 0
                payment.base_amount = 0
            invoice_doc.paid_amount = 0
            invoice_doc.base_paid_amount = 0
            invoice_doc.change_amount = 0
            invoice_doc.base_change_amount = 0

    payments = invoice_doc.payments

    if frappe.get_value("POS Profile", invoice_doc.pos_profile, "posa_auto_set_batch"):
        set_batch_nos(invoice_doc, "warehouse", throw=True)
    set_batch_nos_for_bundels(invoice_doc, "warehouse", throw=True)

    invoice_doc.flags.ignore_permissions = True
    frappe.flags.ignore_account_permission = True
    invoice_doc.posa_is_printed = 1
    invoice_doc.redeemed_customer_credit = flt(
           data.get("redeemed_customer_credit") or 0
        )       

    invoice_doc.save()

    if data.get("due_date"):
        frappe.db.set_value(
            "Sales Invoice",
            invoice_doc.name,
            "due_date",
            data.get("due_date"),
            update_modified=False,
        )

    if frappe.get_value(
        "POS Profile",
        invoice_doc.pos_profile,
        "posa_allow_submissions_in_background_job",
    ) and not data.get("redeemed_customer_credit"):
        enqueue(
            method=submit_in_background_job,
            queue="short",
            timeout=1000,
            is_async=True,
            kwargs={
                "invoice": invoice_doc.name,
                "data": data,
                "is_payment_entry": is_payment_entry,
                "total_cash": total_cash,
                "cash_account": cash_account,
                "payments": payments,
            },
        )
    else:

        total_paid_amount = sum(
            flt(p.amount) for p in (invoice_doc.payments or [])
        )

        is_credit_return = (
            invoice_doc.is_return
            and total_paid_amount == 0
        )

        if is_credit_return:
            invoice_doc.is_pos = 0
            invoice_doc.update_outstanding_for_self = 0
        # invoice_doc.redeemed_customer_credit = flt(
        #    data.get("redeemed_customer_credit") or 0
        # )       

        invoice_doc.submit()
        invoice_doc.reload()

        redeeming_customer_credit(
            invoice_doc, data, is_payment_entry, total_cash, cash_account, payments
        )

    return {"name": invoice_doc.name, "status": invoice_doc.docstatus}


def set_batch_nos_for_bundels(doc, warehouse_field, throw=False):
    """Automatically select `batch_no` for outgoing items in item table"""
    for d in doc.packed_items:
        qty = d.get("stock_qty") or d.get("transfer_qty") or d.get("qty") or 0
        has_batch_no = frappe.db.get_value("Item", d.item_code, "has_batch_no")
        warehouse = d.get(warehouse_field, None)
        if has_batch_no and warehouse and qty > 0:
            if not d.batch_no:
                d.batch_no = get_batch_no(
                    d.item_code, warehouse, qty, throw, d.serial_no
                )
            else:
                batch_qty = get_batch_qty(batch_no=d.batch_no, warehouse=warehouse)
                if flt(batch_qty, d.precision("qty")) < flt(qty, d.precision("qty")):
                    frappe.throw(
                        _(
                            "Row #{0}: The batch {1} has only {2} qty. Please select another batch which has {3} qty available or split the row into multiple rows, to deliver/issue from multiple batches"
                        ).format(d.idx, d.batch_no, batch_qty, qty)
                    )


def _sync_sales_invoice_outstanding(invoice_doc):
    update_voucher_outstanding(
        "Sales Invoice",
        invoice_doc.name,
        invoice_doc.debit_to,
        "Customer",
        invoice_doc.customer,
    )


def redeeming_customer_credit(
    invoice_doc, data, is_payment_entry, total_cash, cash_account, payments
):
    # redeeming customer credit with journal voucher
    if invoice_doc.get("is_return"):
        return
    today = nowdate()
    if invoice_doc.name:
        invoice_doc.reload()
    if data.get("redeemed_customer_credit"):
        cost_center = frappe.get_value(
            "POS Profile", invoice_doc.pos_profile, "cost_center"
        )
        if not cost_center:
            cost_center = frappe.get_value(
                "Company", invoice_doc.company, "cost_center"
            )
        if not cost_center:
            frappe.throw(
                _("Cost Center is not set in pos profile {}").format(
                    invoice_doc.pos_profile
                )
            )
        for row in data.get("customer_credit_dict"):
            if row["type"] == "Invoice" and row["credit_to_redeem"]:
                outstanding_invoice = frappe.get_doc(
                    "Sales Invoice", row["credit_origin"]
                )

                jv_doc = frappe.get_doc(
                    {
                        "doctype": "Journal Entry",
                        "voucher_type": "Journal Entry",
                        "posting_date": today,
                        "company": invoice_doc.company,
                        "cost_center": cost_center
                    }
                )

                jv_debit_entry = {
                    "account": outstanding_invoice.debit_to,
                    "party_type": "Customer",
                    "party": invoice_doc.customer,
                    "reference_type": "Sales Invoice",
                    "reference_name": outstanding_invoice.name,
                    "debit_in_account_currency": row["credit_to_redeem"],
                    "cost_center": cost_center,
                }

                jv_credit_entry = {
                    "account": invoice_doc.debit_to,
                    "party_type": "Customer",
                    "party": invoice_doc.customer,
                    "reference_type": "Sales Invoice",
                    "reference_name": invoice_doc.name,
                    "credit_in_account_currency": row["credit_to_redeem"],
                    "cost_center": cost_center,
                }

                jv_doc.append("accounts", jv_debit_entry)
                jv_doc.append("accounts", jv_credit_entry)

                jv_doc.flags.ignore_permissions = True
                frappe.flags.ignore_account_permission = True
                jv_doc.set_missing_values()
                jv_doc.save()
                jv_doc.submit()
                _sync_sales_invoice_outstanding(invoice_doc)
            elif row["type"] == "Journal Entry" and row["credit_to_redeem"]:
                already_allocated = frappe.db.sql(
                    """
                    SELECT a.parent
                    FROM `tabJournal Entry Account` a
                    INNER JOIN `tabJournal Entry Account` b ON a.parent = b.parent
                    WHERE a.docstatus = 1
                        AND a.reference_type = 'Journal Entry'
                        AND a.reference_name = %s
                        AND b.reference_type = 'Sales Invoice'
                        AND b.reference_name = %s
                    LIMIT 1
                    """,
                    (row["credit_origin"], invoice_doc.name),
                )
                if already_allocated:
                    continue

                outstanding = flt(
                    frappe.db.get_value(
                        "Sales Invoice", invoice_doc.name, "outstanding_amount"
                    )
                )
                amount = min(flt(row["credit_to_redeem"]), max(outstanding, 0))
                if amount <= 0:
                    continue

                je_account = (
                    frappe.db.get_value(
                        "Journal Entry Account",
                        {
                            "parent": row["credit_origin"],
                            "party_type": "Customer",
                            "party": invoice_doc.customer,
                            "docstatus": 1,
                        },
                        "account",
                    )
                    or invoice_doc.debit_to
                )

                jv_doc = frappe.get_doc(
                    {
                        "doctype": "Journal Entry",
                        "voucher_type": "Journal Entry",
                        "posting_date": today,
                        "company": invoice_doc.company,
                        "cost_center": cost_center,
                    }
                )
                jv_doc.append(
                    "accounts",
                    {
                        "account": je_account,
                        "party_type": "Customer",
                        "party": invoice_doc.customer,
                        "reference_type": "Journal Entry",
                        "reference_name": row["credit_origin"],
                        "debit_in_account_currency": amount,
                        "debit": amount,
                        "exchange_rate": 1,
                        "cost_center": cost_center,
                    },
                )
                jv_doc.append(
                    "accounts",
                    {
                        "account": invoice_doc.debit_to,
                        "party_type": "Customer",
                        "party": invoice_doc.customer,
                        "reference_type": "Sales Invoice",
                        "reference_name": invoice_doc.name,
                        "credit_in_account_currency": amount,
                        "credit": amount,
                        "exchange_rate": 1,
                        "cost_center": cost_center,
                    },
                )
                jv_doc.flags.ignore_permissions = True
                jv_doc.flags.ignore_validate = True
                frappe.flags.ignore_account_permission = True
                jv_doc.set_missing_values()
                jv_doc.set_amounts_in_company_currency()
                jv_doc.set_total_debit_credit()
                jv_doc.set_against_account()
                jv_doc.save()
                jv_doc.flags.ignore_validate = True
                jv_doc.submit()
                _sync_sales_invoice_outstanding(invoice_doc)

    if is_payment_entry and total_cash > 0:
        for payment in payments:
            if not payment.amount:
                continue
            payment_entry_doc = frappe.get_doc(
                {
                    "doctype": "Payment Entry",
                    "posting_date": today,
                    "payment_type": "Receive",
                    "party_type": "Customer",
                    "party": invoice_doc.customer,
                    "paid_amount": payment.amount,
                    "received_amount": payment.amount,
                    "paid_from": invoice_doc.debit_to,
                    "paid_to": payment.account,
                    "company": invoice_doc.company,
                    "mode_of_payment": payment.mode_of_payment,
                    "reference_no": invoice_doc.posa_pos_opening_shift,
                    "reference_date": today,
                }
            )

            payment_reference = {
                "allocated_amount": payment.amount,
                "due_date": data.get("due_date"),
                "reference_doctype": "Sales Invoice",
                "reference_name": invoice_doc.name,
            }

            payment_entry_doc.append("references", payment_reference)
            payment_entry_doc.flags.ignore_permissions = True
            frappe.flags.ignore_account_permission = True
            payment_entry_doc.save()
            payment_entry_doc.submit()


def submit_in_background_job(kwargs):
    if kwargs.get("kwargs") and not kwargs.get("invoice"):
        kwargs = kwargs.get("kwargs")
    invoice = kwargs.get("invoice")
    data = kwargs.get("data")
    is_payment_entry = kwargs.get("is_payment_entry")
    total_cash = kwargs.get("total_cash")
    cash_account = kwargs.get("cash_account")
    payments = kwargs.get("payments")

    invoice_doc = frappe.get_doc("Sales Invoice", invoice)
    if invoice_doc.docstatus == 0:
        invoice_doc.submit()
    invoice_doc.reload()
    redeeming_customer_credit(
        invoice_doc, data, is_payment_entry, total_cash, cash_account, payments
    )


@frappe.whitelist()
def get_available_credit(customer, company):
    total_credit = []

    outstanding_invoices = frappe.get_all(
        "Sales Invoice",
        {
            "outstanding_amount": ["<", 0],
            "docstatus": 1,
            # "is_return": 0,
            "customer": customer,
            "company": company,
        },
        ["name", "outstanding_amount"],
    )

    for row in outstanding_invoices:
        outstanding_amount = -(row.outstanding_amount)
        row = {
            "type": "Invoice",
            "credit_origin_doctype": "Sales Invoice",
            "credit_origin": row.name,
            "total_credit": outstanding_amount,
            "credit_to_redeem": 0,
        }

        total_credit.append(row)

    advances = frappe.get_all(
        "Payment Entry",
        {
            "unallocated_amount": [">", 0],
            "party_type": "Customer",
            "party": customer,
            "company": company,
            "docstatus": 1,
        },
        ["name", "unallocated_amount"],
    )

    for row in advances:
        row = {
            "type": "Advance",
            "credit_origin_doctype": "Payment Entry",
            "credit_origin": row.name,
            "total_credit": row.unallocated_amount,
            "credit_to_redeem": 0,
        }

        total_credit.append(row)

    journal_credits = frappe.db.sql(
        """
        SELECT
            je.name as credit_origin,
            SUM(jea.credit_in_account_currency) as total_credit
        FROM `tabJournal Entry` je
        INNER JOIN `tabJournal Entry Account` jea ON jea.parent = je.name
        WHERE je.docstatus = 1
            AND je.company = %s
            AND jea.party_type = 'Customer'
            AND jea.party = %s
            AND jea.credit_in_account_currency > 0
            AND IFNULL(jea.reference_type, '') IN ('', 'Sales Order')
        GROUP BY je.name
        HAVING SUM(jea.credit_in_account_currency) > 0
        """,
        (company, customer),
        as_dict=True,
    )

    for row in journal_credits:
        outstanding, _ = get_outstanding_on_journal_entry(
            row.credit_origin, "Customer", customer
        )
        available = min(flt(row.total_credit), max(-flt(outstanding), 0))
        if available <= 0:
            continue
        total_credit.append(
            {
                "type": "Journal Entry",
                "credit_origin_doctype": "Journal Entry",
                "credit_origin": row.credit_origin,
                "total_credit": available,
                "credit_to_redeem": 0,
            }
        )

    return total_credit


@frappe.whitelist()
def get_draft_invoices(pos_opening_shift):
    invoices_list = frappe.get_list(
        "Sales Invoice",
        filters={
            "posa_pos_opening_shift": pos_opening_shift,
            "docstatus": 0,
            "posa_is_printed": 0,
        },
        fields=["name"],
        limit_page_length=0,
        order_by="modified desc",
    )
    data = []
    for invoice in invoices_list:
        data.append(frappe.get_cached_doc("Sales Invoice", invoice["name"]))
    return data


@frappe.whitelist()
def delete_invoice(invoice):
    if frappe.get_value("Sales Invoice", invoice, "posa_is_printed"):
        frappe.throw(_("This invoice {0} cannot be deleted").format(invoice))
    frappe.delete_doc("Sales Invoice", invoice, force=1)
    return _("Invoice {0} Deleted").format(invoice)


@frappe.whitelist()
def get_items_details(pos_profile, items_data):
    """Refresh item details (stock, batches, serials, UOMs) for displayed items.
    Intentionally NOT cached — this is used to get fresh data."""
    pos_profile = json.loads(pos_profile)
    items_data = json.loads(items_data)
    today = nowdate()
    warehouse = pos_profile.get("warehouse")
    result = []

    if not items_data:
        return result

    item_codes = [item.get("item_code") for item in items_data]

    all_stock = frappe.get_all(
        "Bin",
        filters={"item_code": ["in", item_codes], "warehouse": warehouse},
        fields=["item_code", "actual_qty"],
        limit_page_length=0,
    )
    stock_map = {s.item_code: flt(s.actual_qty) for s in all_stock}

    item_flags = frappe.get_all(
        "Item",
        filters={"name": ["in", item_codes]},
        fields=["name", "has_batch_no", "has_serial_no"],
        limit_page_length=0,
    )
    flags_map = {i.name: i for i in item_flags}

    all_uoms = frappe.get_all(
        "UOM Conversion Detail",
        filters={"parent": ["in", item_codes]},
        fields=["parent", "uom", "conversion_factor"],
        limit_page_length=0,
    )
    uoms_map = {}
    for u in all_uoms:
        uoms_map.setdefault(u.parent, []).append(
            {"uom": u.uom, "conversion_factor": u.conversion_factor}
        )

    all_serials = frappe.get_all(
        "Serial No",
        filters={
            "item_code": ["in", item_codes],
            "status": "Active",
            "warehouse": warehouse,
        },
        fields=["item_code", "name as serial_no"],
        limit_page_length=0,
    )
    serial_map = {}
    for s in all_serials:
        serial_map.setdefault(s.item_code, []).append({"serial_no": s.serial_no})

    batch_map = {}
    all_batch_qty = frappe.db.sql(
        """
        SELECT batch_no, item_code, SUM(actual_qty) as qty
        FROM `tabStock Ledger Entry`
        WHERE warehouse = %s AND item_code IN ({items})
            AND is_cancelled = 0 AND batch_no IS NOT NULL AND batch_no != ''
        GROUP BY batch_no, item_code
        HAVING SUM(actual_qty) > 0
        """.format(items=", ".join(["%s"] * len(item_codes))),
        [warehouse] + item_codes,
        as_dict=1,
    )
    batch_nos = [b.batch_no for b in all_batch_qty]
    batch_docs_map = {}
    if batch_nos:
        batch_docs_data = frappe.get_all(
            "Batch",
            filters={"name": ["in", batch_nos], "disabled": 0},
            fields=["name", "expiry_date", "posa_batch_price", "manufacturing_date"],
            limit_page_length=0,
        )
        batch_docs_map = {b.name: b for b in batch_docs_data}
    for bq in all_batch_qty:
        bdoc = batch_docs_map.get(bq.batch_no)
        if not bdoc:
            continue
        if bdoc.expiry_date and str(bdoc.expiry_date) <= str(today):
            continue
        batch_map.setdefault(bq.item_code, []).append(
            {
                "batch_no": bq.batch_no,
                "batch_qty": bq.qty,
                "expiry_date": bdoc.expiry_date,
                "batch_price": bdoc.posa_batch_price,
                "manufacturing_date": bdoc.manufacturing_date,
            }
        )

    for item in items_data:
        item_code = item.get("item_code")
        flags = flags_map.get(item_code, {})
        row = {}
        row.update(item)
        row.update(
            {
                "item_uoms": uoms_map.get(item_code, []),
                "serial_no_data": serial_map.get(item_code, []),
                "batch_no_data": batch_map.get(item_code, []),
                "actual_qty": stock_map.get(item_code, 0),
                "has_batch_no": flags.get("has_batch_no"),
                "has_serial_no": flags.get("has_serial_no"),
            }
        )
        result.append(row)

    return result


@frappe.whitelist()
def get_item_detail(item, doc=None, warehouse=None, price_list=None):
    item = json.loads(item)
    today = nowdate()
    item_code = item.get("item_code")
    batch_no_data = []
    if warehouse:
        item["warehouse"] = warehouse
    if warehouse and item.get("has_batch_no"):
        batch_list = get_batch_qty(warehouse=warehouse, item_code=item_code)
        if batch_list:
            for batch in batch_list:
                if batch.qty > 0 and batch.batch_no:
                    batch_doc = frappe.get_cached_doc("Batch", batch.batch_no)
                    if (
                        str(batch_doc.expiry_date) > str(today)
                        or batch_doc.expiry_date in ["", None]
                    ) and batch_doc.disabled == 0:
                        batch_no_data.append(
                            {
                                "batch_no": batch.batch_no,
                                "batch_qty": batch.qty,
                                "expiry_date": batch_doc.expiry_date,
                                "batch_price": batch_doc.posa_batch_price,
                                "manufacturing_date": batch_doc.manufacturing_date,
                            }
                        )

    item["selling_price_list"] = price_list

    max_discount = frappe.get_value("Item", item_code, "max_discount")
    res = get_item_details(
        item,
        doc,
        overwrite_warehouse=False,
    )
    if item.get("is_stock_item") and warehouse:
        res["actual_qty"] = get_stock_availability(item_code, warehouse)
    res["max_discount"] = max_discount
    res["batch_no_data"] = batch_no_data
    return res


def get_stock_availability(item_code, warehouse):
    """Get current stock qty from the Bin table (summary table, always up-to-date)."""
    return flt(
        frappe.db.get_value(
            "Bin",
            {"item_code": item_code, "warehouse": warehouse},
            "actual_qty",
        )
    )


@frappe.whitelist()
def get_items_stock_qty(warehouse, items):
    """Lightweight endpoint to get current stock quantities only.
    Intentionally NOT cached — used for fast stock refresh."""
    items = json.loads(items)
    if not items or not warehouse:
        return {}
    all_stock = frappe.get_all(
        "Bin",
        filters={"item_code": ["in", items], "warehouse": warehouse},
        fields=["item_code", "actual_qty"],
        limit_page_length=0,
    )
    return {s.item_code: flt(s.actual_qty) for s in all_stock}
def mobile_number_already_edited(customer):
    versions = frappe.get_all(
        "Version",
        filters={
            "ref_doctype": "Customer",
            "docname": customer
        },
        fields=["data"]
    )

    for version in versions:
        data = json.loads(version.data or "{}")

        for change in data.get("changed", []):
            if change[0] == "mobile_no":
                return True

    return False

@frappe.whitelist()
def create_customer(
    customer_id=None,
    custom_customer_id=None,  
    customer_name=None,
    company=None,
    pos_profile_doc=None,
    tax_id=None,
    mobile_no=None,
    email_id=None,
    referral_code=None,
    birthday=None,
    customer_group=None,
    territory=None,
    customer_type=None,
    gender=None,
    custom_location=None,

    
    method="create",
):
    pos_profile = json.loads(pos_profile_doc)

    if not customer_id:
        customer_id = custom_customer_id

    if not customer_id:
        frappe.throw(_("Customer ID is required"))

 
    if method == "create":

        is_exist = frappe.db.exists(
            "Customer",
            {"custom_customer_id": customer_id}
        )
        if is_exist:
            frappe.throw(_("Customer ID already exists"))

        customer = frappe.get_doc({
            "doctype": "Customer",
            "customer_name": customer_name,
            "custom_customer_id": customer_id, 
            # "posa_referral_company": company,
            "tax_id": tax_id,
            "mobile_no": mobile_no,
            "email_id": email_id,
            "posa_referral_code": referral_code,
            "posa_birthday": birthday,
            "customer_type": customer_type,
            "gender": gender,
            "custom_location": custom_location,
        })

        customer.customer_group = customer_group
        customer.territory = territory or "All Territories"

        customer.save(ignore_permissions=True)
        return customer

 
    elif method == "update":

        customer_doc = frappe.get_doc("Customer", customer_id)

        old_mobile_no = customer_doc.mobile_no or ""
        new_mobile_no = mobile_no or ""

        mobile_changed = old_mobile_no != new_mobile_no

        if mobile_changed and mobile_number_already_edited(customer_doc.name):
            frappe.throw(_("Mobile number can only be edited once"))

        customer_doc.customer_name = customer_name
        customer_doc.custom_customer_id = customer_id
        customer_doc.tax_id = tax_id
        customer_doc.posa_referral_code = referral_code
        customer_doc.posa_birthday = birthday
        customer_doc.customer_type = customer_type
        customer_doc.customer_group = customer_group
        customer_doc.territory = territory
        customer_doc.gender = gender
        customer_doc.custom_location = custom_location

        customer_doc.save(ignore_permissions=True)

        if mobile_changed:
            set_customer_info(customer_doc.name, "mobile_no", new_mobile_no)

            frappe.get_doc({
                "doctype": "Version",
                "ref_doctype": "Customer",
                "docname": customer_doc.name,
                "data": json.dumps({
                    "changed": [
                        ["mobile_no", old_mobile_no, new_mobile_no]
                    ]
                })
            }).insert(ignore_permissions=True)

        customer_doc.reload()

        return customer_doc

@frappe.whitelist()
def get_items_from_barcode(selling_price_list, currency, barcode):
    search_item = frappe.get_all(
        "Item Barcode",
        filters={"barcode": barcode},
        fields=["parent", "barcode", "posa_uom"],
    )
    if len(search_item) == 0:
        return ""
    item_code = search_item[0].parent
    item_list = frappe.get_all(
        "Item",
        filters={"name": item_code},
        fields=[
            "name",
            "item_name",
            "description",
            "stock_uom",
            "image",
            "is_stock_item",
            "has_variants",
            "variant_of",
            "item_group",
            "has_batch_no",
            "has_serial_no",
        ],
    )

    if item_list[0]:
        item = item_list[0]
        filters = {"price_list": selling_price_list, "item_code": item_code}
        prices_with_uom = frappe.db.count(
            "Item Price",
            filters={
                "price_list": selling_price_list,
                "item_code": item_code,
                "uom": item.stock_uom,
            },
        )

        if prices_with_uom > 0:
            filters["uom"] = item.stock_uom
        else:
            filters["uom"] = ["in", ["", None, item.stock_uom]]

        item_prices_data = frappe.get_all(
            "Item Price",
            fields=["item_code", "price_list_rate", "currency"],
            filters=filters,
        )

        item_price = 0
        if len(item_prices_data):
            item_price = item_prices_data[0].get("price_list_rate")
            currency = item_prices_data[0].get("currency")

        item.update(
            {
                "rate": item_price,
                "currency": currency,
                "item_code": item_code,
                "barcode": barcode,
                "actual_qty": 0,
                "item_barcode": search_item,
            }
        )
        return item


@frappe.whitelist()
def set_customer_info(customer, fieldname, value=""):
    if fieldname == "loyalty_program":
        frappe.db.set_value("Customer", customer, "loyalty_program", value)

    contact = (
        frappe.get_cached_value("Customer", customer, "customer_primary_contact") or ""
    )

    if contact:
        contact_doc = frappe.get_doc("Contact", contact)
        if fieldname == "email_id":
            contact_doc.set("email_ids", [{"email_id": value, "is_primary": 1}])
            frappe.db.set_value("Customer", customer, "email_id", value)
        elif fieldname == "mobile_no":
            contact_doc.set("phone_nos", [{"phone": value, "is_primary_mobile_no": 1}])
            frappe.db.set_value("Customer", customer, "mobile_no", value)
        contact_doc.save()

    else:
        contact_doc = frappe.new_doc("Contact")
        contact_doc.first_name = customer
        contact_doc.is_primary_contact = 1
        contact_doc.is_billing_contact = 1
        if fieldname == "mobile_no":
            contact_doc.add_phone(value, is_primary_mobile_no=1, is_primary_phone=1)

        if fieldname == "email_id":
            contact_doc.add_email(value, is_primary=1)

        contact_doc.append("links", {"link_doctype": "Customer", "link_name": customer})

        contact_doc.flags.ignore_mandatory = True
        contact_doc.save()
        frappe.set_value(
            "Customer", customer, "customer_primary_contact", contact_doc.name
        )
@frappe.whitelist()
def search_available_qty(item_code, company):
    data = []
    warehouse_list = frappe.db.get_list("Warehouse",{'is_group': 0}, 'name',ignore_permissions=True )
    for warehouse in warehouse_list:
        qty = get_stock_availability(item_code, warehouse.name)
        if qty > 0:
            data.append ({ 'warehouse': warehouse.name, 'qty': qty})
    return data
     
@frappe.whitelist()
def get_returned_qty_map(invoice_name):
    returned_items = frappe.db.sql("""
        SELECT 
            sii.item_code,
            ABS(SUM(sii.qty)) AS returned_qty
        FROM `tabSales Invoice` si
        INNER JOIN `tabSales Invoice Item` sii
            ON si.name = sii.parent
        WHERE
            si.is_return = 1
            AND si.docstatus = 1
            AND si.return_against = %s
        GROUP BY sii.item_code
    """, invoice_name, as_dict=True)

    return {d.item_code: d.returned_qty for d in returned_items}


@frappe.whitelist()
def get_returnable_items(invoice_name):
    original_items = frappe.db.sql("""
        SELECT
            name,
            item_code,
            item_name,
            qty,
            rate,
            amount,
            uom,
            stock_uom,
            warehouse,
            income_account,
            cost_center
        FROM `tabSales Invoice Item`
        WHERE parent = %s
    """, invoice_name, as_dict=True)

    returned_qty_map = get_returned_qty_map(invoice_name)

    items = []

    for item in original_items:
        returned_qty = returned_qty_map.get(item.item_code, 0)
        remaining_qty = item.qty - returned_qty

        if remaining_qty > 0:
            item.qty = remaining_qty      
            item.amount = remaining_qty * item.rate
            items.append(item)

    return items


     
@frappe.whitelist()
def search_invoices_for_return(invoice_name, company):

    query = (invoice_name or "").strip()
    if not query:
        return []

    customers = frappe.get_list(
        "Customer",
        or_filters=[
            ["name", "like", f"%{query}%"],
            ["customer_name", "like", f"%{query}%"],
            ["mobile_no", "like", f"%{query}%"],
        ],
        pluck="name"
    )

    invoices = frappe.get_list(
        "Sales Invoice",
        filters={
            "company": company,
            "docstatus": 1,
            "is_return": 0,
        },
        or_filters=[
            ["name", "like", f"%{query}%"],
            ["customer_name", "like", f"%{query}%"],
            ["customer", "in", customers] if customers else ["name", "=", None],
        ],
        pluck="name",
        limit_page_length=0
    )

    result = []

    for inv_name in invoices:
        returnable_items = get_returnable_items(inv_name)

        if not returnable_items:
            continue

        inv = frappe.get_doc("Sales Invoice", inv_name)

        inv.items = []
        for item in returnable_items:
            inv.append("items", item)

        result.append(inv)

    return result


@frappe.whitelist()
def search_orders(company, currency, order_name=None):
    filters = {
        "billing_status": ["in", ["Not Billed", "Partly Billed"]],
        "docstatus": 1,
        "company": company,
        "currency": currency,
    }
    if order_name:
        filters["name"] = ["like", f"%{order_name}%"]
    orders_list = frappe.get_list(
        "Sales Order",
        filters=filters,
        fields=["name"],
        limit_page_length=0,
        order_by="customer",
    )
    data = []
    for order in orders_list:
        data.append(frappe.get_doc("Sales Order", order["name"]))
    return data


def get_version():
    branch_name = get_app_branch("erpnext")
    if "12" in branch_name:
        return 12
    elif "13" in branch_name:
        return 13
    else:
        return 13


def get_app_branch(app):
    """Returns branch of an app"""
    import subprocess

    try:
        branch = subprocess.check_output(
            "cd ../apps/{0} && git rev-parse --abbrev-ref HEAD".format(app), shell=True
        )
        branch = branch.decode("utf-8")
        branch = branch.strip()
        return branch
    except Exception:
        return ""


@frappe.whitelist()
def get_offers(profile):
    pos_profile = frappe.get_doc("POS Profile", profile)
    company = pos_profile.company
    warehouse = pos_profile.warehouse
    date = nowdate()

    values = {
        "company": company,
        "pos_profile": profile,
        "warehouse": warehouse,
        "valid_from": date,
        "valid_upto": date,
    }
    
    # Get parent offer data
    offers_data = frappe.db.sql(
        """
        SELECT *
        FROM `tabPOS Offer`
        WHERE 
        disable = 0 AND
        company = %(company)s AND
        (pos_profile is NULL OR pos_profile  = '' OR  pos_profile = %(pos_profile)s) AND
        (warehouse is NULL OR warehouse  = '' OR  warehouse = %(warehouse)s) AND
        (valid_from is NULL OR valid_from  = '' OR  valid_from <= %(valid_from)s) AND
        (valid_upto is NULL OR valid_from  = '' OR  valid_upto >= %(valid_upto)s)
        """,
        values=values,
        as_dict=1,
    )
    
    # Load each offer as a full document to include child tables
    offers_with_children = []
    for offer_row in offers_data:
        offer_doc = frappe.get_doc("POS Offer", offer_row.name)
        offer_dict = offer_doc.as_dict()
        offers_with_children.append(offer_dict)
    
    return offers_with_children


@frappe.whitelist()
def get_customer_addresses(customer):
    return frappe.db.sql(
        """
        SELECT 
            address.name,
            address.address_line1,
            address.address_line2,
            address.address_title,
            address.city,
            address.state,
            address.country,
            address.address_type
        FROM `tabAddress` as address
        INNER JOIN `tabDynamic Link` AS link
				ON address.name = link.parent
        WHERE link.link_doctype = 'Customer'
            AND link.link_name = '{0}'
            AND address.disabled = 0
        ORDER BY address.name
        """.format(
            customer
        ),
        as_dict=1,
    )


@frappe.whitelist()
def make_address(args):
    args = json.loads(args)
    address = frappe.get_doc(
        {
            "doctype": "Address",
            "address_title": args.get("name"),
            "address_line1": args.get("address_line1"),
            "address_line2": args.get("address_line2"),
            "city": args.get("city"),
            "state": args.get("state"),
            "pincode": args.get("pincode"),
            "country": args.get("country"),
            "address_type": "Shipping",
            "links": [
                {"link_doctype": args.get("doctype"), "link_name": args.get("customer")}
            ],
        }
    ).insert()

    return address


def build_item_cache(item_code):
    parent_item_code = item_code

    attributes = [
        a.attribute
        for a in frappe.db.get_all(
            "Item Variant Attribute",
            {"parent": parent_item_code},
            ["attribute"],
            order_by="idx asc",
        )
    ]

    item_variants_data = frappe.db.get_all(
        "Item Variant Attribute",
        {"variant_of": parent_item_code},
        ["parent", "attribute", "attribute_value"],
        order_by="name",
        as_list=1,
    )

    disabled_items = set([i.name for i in frappe.db.get_all("Item", {"disabled": 1})])

    attribute_value_item_map = frappe._dict({})
    item_attribute_value_map = frappe._dict({})

    item_variants_data = [r for r in item_variants_data if r[0] not in disabled_items]
    for row in item_variants_data:
        item_code, attribute, attribute_value = row
        # (attr, value) => [item1, item2]
        attribute_value_item_map.setdefault((attribute, attribute_value), []).append(
            item_code
        )
        # item => {attr1: value1, attr2: value2}
        item_attribute_value_map.setdefault(item_code, {})[attribute] = attribute_value

    optional_attributes = set()
    for item_code, attr_dict in item_attribute_value_map.items():
        for attribute in attributes:
            if attribute not in attr_dict:
                optional_attributes.add(attribute)

    frappe.cache().hset(
        "attribute_value_item_map", parent_item_code, attribute_value_item_map
    )
    frappe.cache().hset(
        "item_attribute_value_map", parent_item_code, item_attribute_value_map
    )
    frappe.cache().hset("item_variants_data", parent_item_code, item_variants_data)
    frappe.cache().hset("optional_attributes", parent_item_code, optional_attributes)


def get_item_optional_attributes(item_code):
    val = frappe.cache().hget("optional_attributes", item_code)

    if not val:
        build_item_cache(item_code)

    return frappe.cache().hget("optional_attributes", item_code)


@frappe.whitelist()
def get_item_attributes(item_code):
    attributes = frappe.db.get_all(
        "Item Variant Attribute",
        fields=["attribute"],
        filters={"parenttype": "Item", "parent": item_code},
        order_by="idx asc",
    )

    optional_attributes = get_item_optional_attributes(item_code)

    for a in attributes:
        values = frappe.db.get_all(
            "Item Attribute Value",
            fields=["attribute_value", "abbr"],
            filters={"parenttype": "Item Attribute", "parent": a.attribute},
            order_by="idx asc",
        )
        a.values = values
        if a.attribute in optional_attributes:
            a.optional = True

    return attributes


def _bulk_get_item_attributes(item_codes):
    """Bulk version of get_item_attributes for multiple template items."""
    if not item_codes:
        return {}

    # Get all variant attributes for these template items
    all_attrs = frappe.db.get_all(
        "Item Variant Attribute",
        fields=["parent", "attribute", "idx"],
        filters={"parenttype": "Item", "parent": ["in", item_codes]},
        order_by="parent, idx asc",
        limit_page_length=0,
    )

    # Get unique attribute names
    attr_names = list(set(a.attribute for a in all_attrs))

    # Bulk fetch attribute values
    attr_values_map = {}
    if attr_names:
        all_values = frappe.db.get_all(
            "Item Attribute Value",
            fields=["parent", "attribute_value", "abbr", "idx"],
            filters={"parenttype": "Item Attribute", "parent": ["in", attr_names]},
            order_by="parent, idx asc",
            limit_page_length=0,
        )
        for v in all_values:
            attr_values_map.setdefault(v.parent, []).append(
                {"attribute_value": v.attribute_value, "abbr": v.abbr}
            )

    # Build result map
    result = {}
    for a in all_attrs:
        result.setdefault(a.parent, [])
        optional_attributes = get_item_optional_attributes(a.parent)
        attr_entry = {
            "attribute": a.attribute,
            "values": attr_values_map.get(a.attribute, []),
        }
        if a.attribute in (optional_attributes or []):
            attr_entry["optional"] = True
        result[a.parent].append(attr_entry)

    return result


@frappe.whitelist()
def create_payment_request(doc):
    doc = json.loads(doc)
    for pay in doc.get("payments"):
        if pay.get("type") == "Phone":
            if pay.get("amount") <= 0:
                frappe.throw(_("Payment amount cannot be less than or equal to 0"))

            if not doc.get("contact_mobile"):
                frappe.throw(_("Please enter the phone number first"))

            pay_req = get_existing_payment_request(doc, pay)
            if not pay_req:
                pay_req = get_new_payment_request(doc, pay)
                pay_req.submit()
            else:
                pay_req.request_phone_payment()

            return pay_req


def get_new_payment_request(doc, mop):
    payment_gateway_account = frappe.db.get_value(
        "Payment Gateway Account",
        {
            "payment_account": mop.get("account"),
        },
        ["name"],
    )

    args = {
        "dt": "Sales Invoice",
        "dn": doc.get("name"),
        "recipient_id": doc.get("contact_mobile"),
        "mode_of_payment": mop.get("mode_of_payment"),
        "payment_gateway_account": payment_gateway_account,
        "payment_request_type": "Inward",
        "party_type": "Customer",
        "party": doc.get("customer"),
        "return_doc": True,
    }
    return make_payment_request(**args)


def get_payment_gateway_account(args):
    return frappe.db.get_value(
        "Payment Gateway Account",
        args,
        ["name", "payment_gateway", "payment_account", "message"],
        as_dict=1,
    )


def get_existing_payment_request(doc, pay):
    payment_gateway_account = frappe.db.get_value(
        "Payment Gateway Account",
        {
            "payment_account": pay.get("account"),
        },
        ["name"],
    )

    args = {
        "doctype": "Payment Request",
        "reference_doctype": "Sales Invoice",
        "reference_name": doc.get("name"),
        "payment_gateway_account": payment_gateway_account,
        "email_to": doc.get("contact_mobile"),
    }
    pr = frappe.db.exists(args)
    if pr:
        return frappe.get_doc("Payment Request", pr)


def make_payment_request(**args):
    """Make payment request"""

    args = frappe._dict(args)

    ref_doc = frappe.get_doc(args.dt, args.dn)
    gateway_account = get_payment_gateway_account(args.get("payment_gateway_account"))
    if not gateway_account:
        frappe.throw(_("Payment Gateway Account not found"))

    grand_total = get_amount(ref_doc, gateway_account.get("payment_account"))
    if args.loyalty_points and args.dt == "Sales Order":
        from espanshe_erp.espanshe_erp.overrides.loyalty import (
            validate_loyalty_points,
        )

        loyalty_amount = validate_loyalty_points(ref_doc, int(args.loyalty_points))
        frappe.db.set_value(
            "Sales Order",
            args.dn,
            "loyalty_points",
            int(args.loyalty_points),
            update_modified=False,
        )
        frappe.db.set_value(
            "Sales Order",
            args.dn,
            "loyalty_amount",
            loyalty_amount,
            update_modified=False,
        )
        grand_total = grand_total - loyalty_amount

    bank_account = (
        get_party_bank_account(args.get("party_type"), args.get("party"))
        if args.get("party_type")
        else ""
    )

    existing_payment_request = None
    if args.order_type == "Shopping Cart":
        existing_payment_request = frappe.db.get_value(
            "Payment Request",
            {
                "reference_doctype": args.dt,
                "reference_name": args.dn,
                "docstatus": ("!=", 2),
            },
        )

    if existing_payment_request:
        frappe.db.set_value(
            "Payment Request",
            existing_payment_request,
            "grand_total",
            grand_total,
            update_modified=False,
        )
        pr = frappe.get_doc("Payment Request", existing_payment_request)
    else:
        if args.order_type != "Shopping Cart":
            existing_payment_request_amount = get_existing_payment_request_amount(
                args.dt, args.dn
            )

            if existing_payment_request_amount:
                grand_total -= existing_payment_request_amount

        pr = frappe.new_doc("Payment Request")
        pr.update(
            {
                "payment_gateway_account": gateway_account.get("name"),
                "payment_gateway": gateway_account.get("payment_gateway"),
                "payment_account": gateway_account.get("payment_account"),
                "payment_channel": gateway_account.get("payment_channel"),
                "payment_request_type": args.get("payment_request_type"),
                "currency": ref_doc.currency,
                "grand_total": grand_total,
                "mode_of_payment": args.mode_of_payment,
                "email_to": args.recipient_id or ref_doc.owner,
                "subject": _("Payment Request for {0}").format(args.dn),
                "message": gateway_account.get("message") or get_dummy_message(ref_doc),
                "reference_doctype": args.dt,
                "reference_name": args.dn,
                "party_type": args.get("party_type") or "Customer",
                "party": args.get("party") or ref_doc.get("customer"),
                "bank_account": bank_account,
            }
        )

        if args.order_type == "Shopping Cart" or args.mute_email:
            pr.flags.mute_email = True

        pr.insert(ignore_permissions=True)
        if args.submit_doc:
            pr.submit()

    if args.order_type == "Shopping Cart":
        frappe.db.commit()
        frappe.local.response["type"] = "redirect"
        frappe.local.response["location"] = pr.get_payment_url()

    if args.return_doc:
        return pr

    return pr.as_dict()


def get_amount(ref_doc, payment_account=None):
    """get amount based on doctype"""
    grand_total = 0
    for pay in ref_doc.payments:
        if pay.type == "Phone" and pay.account == payment_account:
            grand_total = pay.amount
            break

    if grand_total > 0:
        return grand_total

    else:
        frappe.throw(
            _("Payment Entry is already created or payment account is not matched")
        )


@frappe.whitelist()
def get_pos_coupon(coupon, customer, company):
    res = check_coupon_code(coupon, customer, company)
    return res


@frappe.whitelist()
def get_active_gift_coupons(customer, company):
    coupons = []
    coupons_data = frappe.get_all(
        "POS Coupon",
        filters={
            "company": company,
            "coupon_type": "Gift Card",
            "customer": customer,
            "used": 0,
        },
        fields=["coupon_code"],
    )
    if len(coupons_data):
        coupons = [i.coupon_code for i in coupons_data]
    return coupons


@frappe.whitelist()
def get_customer_info(customer):
    customer = frappe.get_doc("Customer", customer)

    res = {"loyalty_points": None, "conversion_factor": None}

    res["email_id"] = customer.email_id
    res["mobile_no"] = customer.mobile_no
    res["mobile_edit_allowed"] = not mobile_number_already_edited(customer.name)
    res["image"] = customer.image
    res["loyalty_program"] = customer.loyalty_program
    res["customer_price_list"] = customer.default_price_list
    res["customer_group"] = customer.customer_group
    res["customer_type"] = customer.customer_type
    res["territory"] = customer.territory
    res["birthday"] = customer.posa_birthday
    res["gender"] = customer.gender
    res["tax_id"] = customer.tax_id
    res["posa_discount"] = customer.posa_discount
    res["name"] = customer.name
    res["customer_name"] = customer.customer_name
    res["custom_location"]=customer.custom_location
    res["customer_group_price_list"] = frappe.get_value(
        "Customer Group", customer.customer_group, "default_price_list"
    )
    res["party_balance"] = get_balance_on(
    party_type="Customer",
    party=customer.name
    )



    if customer.loyalty_program:
        lp_details = get_loyalty_program_details_with_points(
            customer.name,
            customer.loyalty_program,
            silent=True,
            include_expired_entry=False,
        )
        res["loyalty_points"] = lp_details.get("loyalty_points")
        res["conversion_factor"] = lp_details.get("conversion_factor")

    return res


def get_company_domain(company):
    return frappe.get_cached_value("Company", cstr(company), "domain")


@frappe.whitelist()
def get_applicable_delivery_charges(
    company, pos_profile, customer, shipping_address_name=None
):
    return _get_applicable_delivery_charges(
        company, pos_profile, customer, shipping_address_name
    )


def auto_create_items():
    # create 20000 items
    for i in range(20000):
        item_code = "AUTO-ITEM-{}".format(i)
        item = frappe.get_doc(
            {
                "doctype": "Item",
                "item_code": item_code,
                "item_name": item_code,
                "description": item_code,
                "item_group": "Auto Items",
                "is_stock_item": 0,
                "stock_uom": "Nos",
                "is_sales_item": 1,
                "is_purchase_item": 0,
                "is_fixed_asset": 0,
                "is_sub_contracted_item": 0,
                "is_pro_applicable": 0,
                "is_manufactured_item": 0,
                "is_service_item": 0,
                "is_non_stock_item": 0,
                "is_batch_item": 0,
                "is_table_item": 0,
                "is_variant_item": 0,
                "is_stock_item": 1,
                "opening_stock": 1000,
                "valuation_rate": 50 + i,
                "standard_rate": 100 + i,
            }
        )
        print("Creating Item: {}".format(item_code))
        item.insert(ignore_permissions=True)
        frappe.db.commit()


@frappe.whitelist()
def search_serial_or_batch_or_barcode_number(search_value, search_serial_no):
    # search barcode no
    barcode_data = frappe.db.get_value(
        "Item Barcode",
        {"barcode": search_value},
        ["barcode", "parent as item_code"],
        as_dict=True,
    )
    if barcode_data:
        return barcode_data
    # search serial no
    if search_serial_no:
        serial_no_data = frappe.db.get_value(
            "Serial No", search_value, ["name as serial_no", "item_code"], as_dict=True
        )
        if serial_no_data:
            return serial_no_data
    # search batch no
    batch_no_data = frappe.db.get_value(
        "Batch", search_value, ["name as batch_no", "item as item_code"], as_dict=True
    )
    if batch_no_data:
        return batch_no_data
    return {}


def get_seearch_items_conditions(item_code, serial_no, batch_no, barcode):
    if serial_no or batch_no or barcode:
        return " and name = {0}".format(frappe.db.escape(item_code))
    return """ and (name like {item_code} or item_name like {item_code})""".format(
        item_code=frappe.db.escape("%" + item_code + "%")
    )


@frappe.whitelist()
def create_sales_invoice_from_order(sales_order):
    sales_invoice = make_sales_invoice(sales_order, ignore_permissions=True)
    sales_invoice.save()
    return sales_invoice


@frappe.whitelist()
def delete_sales_invoice(sales_invoice):
    frappe.delete_doc("Sales Invoice", sales_invoice)


@frappe.whitelist()
def get_sales_invoice_child_table(sales_invoice, sales_invoice_item):
    parent_doc = frappe.get_doc("Sales Invoice", sales_invoice)
    child_doc = frappe.get_doc(
        "Sales Invoice Item", {"parent": parent_doc.name, "name": sales_invoice_item}
    )
    return child_doc

@frappe.whitelist()
def get_last_invoice():
    invoice = frappe.db.sql(
        """
        SELECT name
        FROM `tabSales Invoice`
        WHERE owner=%s
          AND docstatus=1
          AND is_pos=1
        ORDER BY creation DESC
        LIMIT 1
        """,
        frappe.session.user,
        as_dict=True,
    )

    return invoice[0].name if invoice else None