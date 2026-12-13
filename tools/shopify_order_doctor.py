#!/usr/bin/env python3
"""Offline auditor for a Shopify orders CSV export.

Zero dependencies, Python 3.9 or newer, standard library only.
Reads the native Shopify order export (one order spread over one
row per line item, order-level fields on the first row only) and
reports money mismatches, stuck paid-but-unfulfilled orders,
status contradictions and bad data, before the file is used for
accounting, a 3PL handover or a support queue review.
"""
import argparse
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

VERSION = "1.0.0"

FINANCIAL_STATUSES = {
    "pending", "authorized", "partially_paid", "paid",
    "partially_refunded", "refunded", "voided",
}
FULFILLMENT_STATUSES = {"fulfilled", "partial", "unfulfilled", "restocked", ""}
LINE_FULFILLMENT = {"fulfilled", "partial", "unfulfilled", "restocked", ""}

# canonical field -> accepted header spellings (lowercase)
FIELD_HEADERS = {
    "name": ["name", "order", "order name", "order number"],
    "email": ["email"],
    "financial_status": ["financial status"],
    "paid_at": ["paid at"],
    "fulfillment_status": ["fulfillment status"],
    "fulfilled_at": ["fulfilled at"],
    "currency": ["currency"],
    "subtotal": ["subtotal"],
    "shipping": ["shipping"],
    "taxes": ["taxes"],
    "total": ["total"],
    "discount_code": ["discount code"],
    "discount_amount": ["discount amount"],
    "shipping_method": ["shipping method"],
    "created_at": ["created at"],
    "cancelled_at": ["cancelled at", "canceled at"],
    "payment_method": ["payment method"],
    "refunded_amount": ["refunded amount"],
    "vendor": ["vendor"],
    "tags": ["tags"],
    "phone": ["phone", "billing phone"],
    "shipping_name": ["shipping name"],
    "shipping_address1": ["shipping address1", "shipping street"],
    "shipping_city": ["shipping city"],
    "shipping_zip": ["shipping zip", "shipping postal code"],
    "shipping_country": ["shipping country"],
    "line_qty": ["lineitem quantity"],
    "line_name": ["lineitem name"],
    "line_price": ["lineitem price"],
    "line_sku": ["lineitem sku"],
    "line_requires_shipping": ["lineitem requires shipping"],
    "line_fulfillment": ["lineitem fulfillment status"],
}
REQUIRED_FIELDS = ["name", "financial_status", "fulfillment_status",
                   "total", "created_at"]
MONEY_FIELDS = ["subtotal", "shipping", "taxes", "total",
                "discount_amount", "refunded_amount"]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


class UsageError(Exception):
    pass


def parse_money(raw):
    """Return (Decimal or None, error code or None)."""
    text = (raw or "").strip()
    if text == "":
        return None, None
    if re.search(r"[^\d.,\-+ ]", text):
        return None, "currency_symbol"
    if "," in text and "." in text:
        return None, "thousands_separator"
    if "," in text:
        # A lone comma is a comma decimal in this export, never valid.
        return None, "comma_decimal"
    try:
        return Decimal(text), None
    except InvalidOperation:
        return None, "not_a_number"


def parse_datetime(raw):
    """Parse Shopify timestamps. Returns aware datetime or None."""
    text = (raw or "").strip()
    if not text:
        return None
    cleaned = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                    "%m/%d/%Y %H:%M", "%m/%d/%Y"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_date_arg(text):
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "expected a date like 2026-12-12, got %r" % text)


class Finding:
    def __init__(self, severity, code, row, order, message, fix):
        self.severity = severity
        self.code = code
        self.row = row
        self.order = order
        self.message = message
        self.fix = fix

    def as_dict(self):
        return {"severity": self.severity, "code": self.code,
                "row": self.row, "order": self.order,
                "message": self.message, "fix": self.fix}


def money_str(value):
    return format(value.quantize(Decimal("0.01")), "f")


def audit(rows, headers, opts):
    """rows: list of dicts keyed by canonical field, with _row number."""
    findings = []

    def add(sev, code, row, order, msg, fix):
        findings.append(Finding(sev, code, row, order, msg, fix))

    # Group rows into orders. A new order starts when Name is set and
    # differs from the previous order, or repeats a name already seen
    # with its own Created at (a duplicate order row).
    orders = []
    current = None
    seen_names = {}
    for r in rows:
        name = (r.get("name") or "").strip()
        if name and (current is None or name != current["name"]
                     or (r.get("created_at") or "").strip()):
            if name in seen_names and (r.get("created_at") or "").strip():
                add("error", "duplicate_order", r["_row"], name,
                    "Order %s appears again with its own Created at "
                    "(first seen on row %d); the export has two order "
                    "records with one name" % (name, seen_names[name]),
                    "Check for a duplicated export or a re-imported "
                    "order, then remove one record.")
            seen_names.setdefault(name, r["_row"])
            current = {"name": name, "first": r, "lines": []}
            orders.append(current)
        if current is None:
            add("error", "line_before_order", r["_row"], "",
                "Line item row appears before any order row",
                "Sort the export by order so each order row comes "
                "before its line items.")
            continue
        if (r.get("line_name") or "").strip() or \
                (r.get("line_qty") or "").strip():
            current["lines"].append(r)

    as_of = opts["as_of"]
    tolerance = Decimal(str(opts["tolerance"]))
    suspect_keys = defaultdict(list)

    for order in orders:
        r = order["first"]
        name = order["name"]
        row = r["_row"]
        fin = (r.get("financial_status") or "").strip().lower()
        ful = (r.get("fulfillment_status") or "").strip().lower()
        created = parse_datetime(r.get("created_at"))
        paid_at = parse_datetime(r.get("paid_at"))
        fulfilled_at = parse_datetime(r.get("fulfilled_at"))
        cancelled_at = parse_datetime(r.get("cancelled_at"))

        if fin not in FINANCIAL_STATUSES:
            add("error", "invalid_financial_status", row, name,
                "Financial Status %r is not a Shopify value"
                % (r.get("financial_status") or ""),
                "Use one of: %s." % ", ".join(sorted(FINANCIAL_STATUSES)))
        if ful not in FULFILLMENT_STATUSES:
            add("error", "invalid_fulfillment_status", row, name,
                "Fulfillment Status %r is not a Shopify value"
                % (r.get("fulfillment_status") or ""),
                "Use fulfilled, partial, unfulfilled or blank.")
        for field, raw in (("Created at", r.get("created_at")),
                           ("Paid at", r.get("paid_at")),
                           ("Fulfilled at", r.get("fulfilled_at")),
                           ("Cancelled at", r.get("cancelled_at"))):
            if (raw or "").strip() and parse_datetime(raw) is None:
                add("error", "invalid_date", row, name,
                    "%s value %r cannot be parsed" % (field, raw.strip()),
                    "Export dates as ISO timestamps, for example "
                    "2026-12-01 10:30:00 +0000.")
        if created is None and not (r.get("created_at") or "").strip():
            add("error", "missing_created_at", row, name,
                "Order has no Created at date",
                "Re-export the order; age checks need the date.")

        money = {}
        for field in MONEY_FIELDS:
            value, err = parse_money(r.get(field))
            money[field] = value
            if err:
                add("error", "invalid_money", row, name,
                    "%s value %r is not a plain number (%s)"
                    % (field.replace("_", " ").title(),
                       (r.get(field) or "").strip(), err.replace("_", " ")),
                    "Write amounts as plain decimals like 49.99, no "
                    "currency symbol, thousands comma or comma decimal.")
            elif value is not None and value < 0:
                add("error", "negative_money", row, name,
                    "%s is negative (%s)"
                    % (field.replace("_", " ").title(), money_str(value)),
                    "Negative amounts break accounting imports; check "
                    "for a refund recorded in the wrong column.")

        total = money["total"]
        if total is None and not (r.get("total") or "").strip():
            add("error", "missing_total", row, name,
                "Order has no Total", "Re-export or fill the Total.")
        # Total arithmetic: subtotal + shipping + taxes - discount.
        parts = [money["subtotal"], money["shipping"], money["taxes"]]
        if total is not None and all(p is not None for p in parts):
            discount = money["discount_amount"] or Decimal("0")
            expected = parts[0] + parts[1] + parts[2] - discount
            if abs(expected - total) > tolerance:
                add("error", "total_mismatch", row, name,
                    "Subtotal + Shipping + Taxes - Discount = %s but "
                    "Total is %s (difference %s)"
                    % (money_str(expected), money_str(total),
                       money_str(abs(expected - total))),
                    "Find the edited or missing component before this "
                    "file reaches accounting.")
        if money["discount_amount"] is not None and \
                money["subtotal"] is not None and \
                money["discount_amount"] > money["subtotal"]:
            add("warning", "discount_over_subtotal", row, name,
                "Discount Amount %s is larger than Subtotal %s"
                % (money_str(money["discount_amount"]),
                   money_str(money["subtotal"])),
                "Check the discount was not applied twice.")
        if (r.get("discount_code") or "").strip() and \
                not money["discount_amount"]:
            add("warning", "discount_code_no_amount", row, name,
                "Discount Code %r is set but Discount Amount is empty "
                "or zero" % r["discount_code"].strip(),
                "Confirm the code actually discounted this order.")
        if money["refunded_amount"] is not None and total is not None \
                and money["refunded_amount"] > total + tolerance:
            add("error", "refund_over_total", row, name,
                "Refunded Amount %s is larger than Total %s"
                % (money_str(money["refunded_amount"]), money_str(total)),
                "A refund cannot exceed what was charged; check for "
                "a duplicated refund row.")
        if fin == "refunded" and not money["refunded_amount"]:
            add("warning", "refunded_no_amount", row, name,
                "Financial Status is refunded but Refunded Amount is "
                "empty or zero",
                "Record the refunded amount for accounting.")
        if fin in ("paid", "partially_paid") and total == 0:
            add("warning", "zero_total_paid", row, name,
                "Order is marked %s with a Total of 0.00" % fin,
                "Confirm this was a genuine free order, not a price "
                "that failed to import.")

        currency = (r.get("currency") or "").strip()
        if currency and not CURRENCY_RE.match(currency):
            add("error", "invalid_currency", row, name,
                "Currency %r is not a three letter code" % currency,
                "Use an ISO code like USD, EUR or GBP.")
        if not currency:
            add("warning", "missing_currency", row, name,
                "Order has no Currency",
                "Set the currency so totals are never summed across "
                "currencies by mistake.")

        email = (r.get("email") or "").strip()
        if fin in ("paid", "partially_paid", "authorized") and not email:
            add("warning", "paid_no_email", row, name,
                "Order is %s but has no customer Email" % fin,
                "Without an email there is no order confirmation or "
                "shipping notice.")
        elif email and not EMAIL_RE.match(email):
            add("error", "invalid_email", row, name,
                "Email %r does not look like an email address" % email,
                "Fix the address or the customer gets no updates.")

        # Date order contradictions.
        if created and paid_at and paid_at < created:
            add("error", "paid_before_created", row, name,
                "Paid at is before Created at",
                "Check for a timezone or import error in the dates.")
        if created and fulfilled_at and fulfilled_at < created:
            add("error", "fulfilled_before_created", row, name,
                "Fulfilled at is before Created at",
                "Check for a timezone or import error in the dates.")
        if created and cancelled_at and cancelled_at < created:
            add("error", "cancelled_before_created", row, name,
                "Cancelled at is before Created at",
                "Check for a timezone or import error in the dates.")
        if cancelled_at and ful == "fulfilled":
            add("error", "cancelled_but_fulfilled", row, name,
                "Order has a Cancelled at date but Fulfillment "
                "Status is fulfilled",
                "Decide which is true; a cancelled order should not "
                "ship, a shipped order should not be cancelled.")
        if cancelled_at and fin == "paid" and not money["refunded_amount"]:
            add("warning", "cancelled_paid_no_refund", row, name,
                "Order was cancelled while paid, with no Refunded "
                "Amount recorded",
                "Confirm the customer was refunded.")
        if fin == "paid" and not paid_at and \
                not (r.get("paid_at") or "").strip():
            add("warning", "paid_no_paid_at", row, name,
                "Financial Status is paid but Paid at is empty",
                "Fill Paid at so payout reconciliation can match it.")
        if ful == "fulfilled" and not fulfilled_at and \
                not (r.get("fulfilled_at") or "").strip():
            add("warning", "fulfilled_no_fulfilled_at", row, name,
                "Fulfillment Status is fulfilled but Fulfilled at "
                "is empty",
                "Fill Fulfilled at so delivery promises can be "
                "measured.")

        # Age checks against the audit date.
        if created and not cancelled_at:
            age_days = (as_of - created.date()).days
            if fin in ("paid", "partially_paid") and \
                    ful in ("unfulfilled", "") and \
                    age_days > opts["stale_days"]:
                add("error", "paid_unfulfilled_stale", row, name,
                    "Paid order is still unfulfilled %d days after "
                    "creation (limit %d); this is the pile that "
                    "triggers payout reviews and chargebacks"
                    % (age_days, opts["stale_days"]),
                    "Ship it, add tracking if it already shipped, or "
                    "message the customer with a date.")
            if ful == "partial" and age_days > opts["stale_days"]:
                add("warning", "partial_fulfillment_stale", row, name,
                    "Order is partially fulfilled %d days after "
                    "creation (limit %d)" % (age_days, opts["stale_days"]),
                    "Ship the remaining items or tell the customer "
                    "when they will go.")
            if fin == "pending" and age_days > opts["pending_days"]:
                add("warning", "pending_payment_stale", row, name,
                    "Payment has been pending %d days (limit %d)"
                    % (age_days, opts["pending_days"]),
                    "Chase the payment or cancel the order so stock "
                    "is released.")
            if fin == "authorized" and age_days > opts["pending_days"]:
                add("warning", "authorized_not_captured", row, name,
                    "Payment was authorized %d days ago and never "
                    "captured (limit %d); authorizations expire"
                    % (age_days, opts["pending_days"]),
                    "Capture the payment or void the authorization.")
            if created.date() > as_of:
                add("warning", "created_in_future", row, name,
                    "Created at is after the audit date %s"
                    % as_of.isoformat(),
                    "Check the audit date and the order timezone.")

        # Shipping address completeness for orders that must ship.
        needs_shipping = any(
            (ln.get("line_requires_shipping") or "").strip().lower()
            in ("true", "yes", "1") for ln in order["lines"])
        if needs_shipping and ful != "fulfilled" and not cancelled_at:
            missing = [label for field, label in (
                ("shipping_name", "Shipping Name"),
                ("shipping_address1", "Shipping Address1"),
                ("shipping_city", "Shipping City"),
                ("shipping_zip", "Shipping Zip"),
                ("shipping_country", "Shipping Country"))
                if not (r.get(field) or "").strip()]
            if missing:
                add("warning", "incomplete_shipping_address", row, name,
                    "Order needs shipping but is missing: %s"
                    % ", ".join(missing),
                    "Complete the address before buying a label.")
        if needs_shipping and not (r.get("shipping_method") or "").strip() \
                and ful in ("unfulfilled", "") and not cancelled_at:
            add("warning", "no_shipping_method", row, name,
                "Order needs shipping but Shipping Method is empty",
                "Check the checkout shipping rates covered this "
                "address.")

        if "test" in (r.get("tags") or "").lower().split(","):
            add("warning", "test_order", row, name,
                "Order is tagged test; exclude it from revenue "
                "reporting",
                "Filter test orders out before sharing totals.")

        # Line items.
        line_sum = Decimal("0")
        line_sum_known = True
        if not order["lines"]:
            add("error", "no_line_items", row, name,
                "Order has no line item rows",
                "Re-export with line items; an order with nothing "
                "in it cannot be picked or accounted.")
            line_sum_known = False
        for ln in order["lines"]:
            lrow = ln["_row"]
            lname = (ln.get("line_name") or "").strip()
            if not lname:
                add("error", "missing_line_name", lrow, name,
                    "Line item row has no Lineitem name",
                    "Name the item so the warehouse can pick it.")
            qty_raw = (ln.get("line_qty") or "").strip()
            qty = None
            if not qty_raw:
                add("error", "missing_line_qty", lrow, name,
                    "Line item %r has no quantity" % lname,
                    "Set Lineitem quantity.")
            elif not re.fullmatch(r"-?\d+", qty_raw):
                add("error", "invalid_line_qty", lrow, name,
                    "Lineitem quantity %r is not a whole number"
                    % qty_raw,
                    "Quantities are whole units; check for a "
                    "spreadsheet decimal like 2.00.")
            else:
                qty = int(qty_raw)
                if qty <= 0:
                    add("error", "nonpositive_line_qty", lrow, name,
                        "Lineitem quantity is %d for %r" % (qty, lname),
                        "Remove the line or fix the quantity.")
            price, perr = parse_money(ln.get("line_price"))
            if perr:
                add("error", "invalid_line_price", lrow, name,
                    "Lineitem price %r is not a plain number (%s)"
                    % ((ln.get("line_price") or "").strip(),
                       perr.replace("_", " ")),
                    "Write prices as plain decimals like 19.99.")
                line_sum_known = False
            elif price is None:
                add("warning", "missing_line_price", lrow, name,
                    "Line item %r has no price" % lname,
                    "Set Lineitem price so the subtotal can be "
                    "checked.")
                line_sum_known = False
            elif price < 0:
                add("error", "negative_line_price", lrow, name,
                    "Lineitem price is negative (%s) for %r"
                    % (money_str(price), lname),
                    "Record discounts in Discount Amount, not as a "
                    "negative line price.")
            if qty is not None and qty > 0 and price is not None \
                    and price >= 0:
                line_sum += qty * price
            else:
                line_sum_known = False
            if not (ln.get("line_sku") or "").strip():
                add("warning", "missing_line_sku", lrow, name,
                    "Line item %r has no SKU" % lname,
                    "SKUs are how a 3PL matches the pick to stock.")
            lful = (ln.get("line_fulfillment") or "").strip().lower()
            if lful not in LINE_FULFILLMENT:
                add("error", "invalid_line_fulfillment", lrow, name,
                    "Lineitem fulfillment status %r is not a "
                    "Shopify value" % ln["line_fulfillment"].strip(),
                    "Use fulfilled, partial, unfulfilled or blank.")
            elif ful == "fulfilled" and lful in ("unfulfilled", "partial"):
                add("warning", "line_fulfillment_mismatch", lrow, name,
                    "Order is fulfilled but line %r is %s"
                    % (lname, lful),
                    "Align the line status with the order status.")
            elif ful in ("unfulfilled", "") and lful == "fulfilled" \
                    and not cancelled_at:
                add("warning", "line_fulfillment_mismatch", lrow, name,
                    "Line %r is fulfilled but the order is not "
                    "marked fulfilled" % lname,
                    "Mark the order fulfilled or partial so the "
                    "queue count is honest.")

        if line_sum_known and money["subtotal"] is not None:
            if abs(line_sum - money["subtotal"]) > tolerance:
                add("error", "line_sum_mismatch", row, name,
                    "Line items sum to %s but Subtotal is %s "
                    "(difference %s)"
                    % (money_str(line_sum), money_str(money["subtotal"]),
                       money_str(abs(line_sum - money["subtotal"]))),
                    "Find the missing line or the edited price "
                    "before this file is trusted.")

        if email and total is not None and created:
            suspect_keys[(email.lower(), money_str(total),
                          created.date().isoformat())].append(name)

    for key, names in suspect_keys.items():
        distinct = sorted(set(names))
        if len(distinct) > 1:
            add("warning", "suspect_duplicate_orders", 0, distinct[0],
                "Orders %s share email %s, total %s and creation "
                "date %s; possible double checkout"
                % (", ".join(distinct), key[0], key[1], key[2]),
                "Ask the customer before shipping both.")

    return orders, findings


def summarize(orders, findings, rows):
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    fin_counts = Counter(
        (o["first"].get("financial_status") or "").strip().lower()
        or "(blank)" for o in orders)
    ful_counts = Counter(
        (o["first"].get("fulfillment_status") or "").strip().lower()
        or "(blank)" for o in orders)
    currency_totals = defaultdict(lambda: Decimal("0"))
    currency_orders = Counter()
    for o in orders:
        cur = (o["first"].get("currency") or "").strip() or "(none)"
        value, err = parse_money(o["first"].get("total"))
        if value is not None and not err:
            currency_totals[cur] += value
            currency_orders[cur] += 1
    denom = max(len(orders), 1)
    health = max(0, 100 - (100 * len(errors) + 20 * len(warnings)) // denom)
    by_code = Counter(f.code for f in findings)
    return {
        "rows": len(rows), "orders": len(orders),
        "line_items": sum(len(o["lines"]) for o in orders),
        "errors": len(errors), "warnings": len(warnings),
        "health_score": health,
        "financial_status": dict(sorted(fin_counts.items())),
        "fulfillment_status": dict(sorted(ful_counts.items())),
        "currency_totals": {k: money_str(v) for k, v in
                            sorted(currency_totals.items())},
        "currency_orders": dict(sorted(currency_orders.items())),
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts):
    lines = []
    lines.append("shopify-order-doctor %s" % VERSION)
    lines.append("Rows: %d  Orders: %d  Line items: %d"
                 % (summary["rows"], summary["orders"],
                    summary["line_items"]))
    lines.append("Audit date: %s  Stale limit: %d days  "
                 "Pending limit: %d days"
                 % (opts["as_of"].isoformat(), opts["stale_days"],
                    opts["pending_days"]))
    lines.append("Health score: %d/100" % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append("")
    lines.append("Financial status:")
    for k, v in summary["financial_status"].items():
        lines.append("  %-20s %d" % (k, v))
    lines.append("Fulfillment status:")
    for k, v in summary["fulfillment_status"].items():
        lines.append("  %-20s %d" % (k, v))
    if summary["currency_totals"]:
        lines.append("Order totals by currency (never summed across):")
        for cur, total in summary["currency_totals"].items():
            lines.append("  %-8s %12s  (%d orders)"
                         % (cur, total, summary["currency_orders"][cur]))
    if findings:
        lines.append("")
        lines.append("Top fixes:")
        for code, count in list(summary["findings_by_code"].items())[:5]:
            lines.append("  %s x%d" % (code, count))
        lines.append("")
        lines.append("Findings:")
        grouped = defaultdict(list)
        for f in findings:
            grouped[(f.severity, f.code)].append(f)
        for (sev, code), group in sorted(
                grouped.items(),
                key=lambda kv: (0 if kv[0][0] == "error" else 1,
                                -len(kv[1]), kv[0][1])):
            lines.append("[%s] %s x%d" % (sev.upper(), code, len(group)))
            shown = group if opts["verbose"] else group[:opts["max_examples"]]
            for f in shown:
                where = "row %d" % f.row if f.row else "file"
                lines.append("  %s %s: %s" % (where, f.order, f.message))
                lines.append("    fix: %s" % f.fix)
            if len(group) > len(shown):
                lines.append("  ... and %d more (use --verbose)"
                             % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. This export is clean.")
    return "\n".join(lines) + "\n"


def render_csv(findings):
    import io
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["severity", "code", "row", "order", "message", "fix"])
    for f in findings:
        writer.writerow([f.severity, f.code, f.row, f.order,
                         f.message, f.fix])
    return buf.getvalue()


def load_rows(path):
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            raw_text = fh.read()
    except OSError as exc:
        raise UsageError("cannot read %s: %s" % (path, exc.strerror or exc))
    if "\ufeff" in raw_text[:1]:
        pass  # utf-8-sig already stripped it
    import io
    reader = csv.reader(io.StringIO(raw_text))
    try:
        header = next(reader)
    except StopIteration:
        raise UsageError("file is empty")
    header = [h.strip() for h in header]
    lower = [h.lower() for h in header]
    col_for = {}
    for field, spellings in FIELD_HEADERS.items():
        for spelling in spellings:
            if spelling in lower:
                col_for[field] = lower.index(spelling)
                break
    missing = [f for f in REQUIRED_FIELDS if f not in col_for]
    if missing:
        raise UsageError(
            "missing required column(s): %s. This does not look like "
            "a Shopify orders export." % ", ".join(missing))
    rows = []
    for idx, cells in enumerate(reader, start=2):
        if not any(c.strip() for c in cells):
            continue
        record = {"_row": idx}
        for field, col in col_for.items():
            record[field] = cells[col] if col < len(cells) else ""
        rows.append(record)
    return rows, header


def build_parser():
    p = argparse.ArgumentParser(
        prog="shopify-order-doctor",
        description="Audit a Shopify orders CSV export offline: "
                    "money mismatches, stuck paid orders, status "
                    "contradictions and bad data.")
    p.add_argument("csv_file", help="Shopify orders CSV path")
    p.add_argument("--format", choices=["text", "json", "csv"],
                   default="text")
    p.add_argument("--json", action="store_true",
                   help="shortcut for --format json")
    p.add_argument("--check", action="store_true",
                   help="CI gate: exit 1 when any error is found")
    p.add_argument("--strict", action="store_true",
                   help="exit 1 on warnings as well as errors")
    p.add_argument("--fail-on", choices=["error", "warning", "never"],
                   default="error")
    p.add_argument("--as-of", type=parse_date_arg, default=date.today(),
                   help="audit date for age checks (default today)")
    p.add_argument("--stale-days", type=int, default=3,
                   help="paid unfulfilled age limit in days (default 3)")
    p.add_argument("--pending-days", type=int, default=7,
                   help="pending or authorized age limit (default 7)")
    p.add_argument("--tolerance", type=float, default=0.02,
                   help="money comparison tolerance (default 0.02)")
    p.add_argument("--verbose", action="store_true",
                   help="show every finding, not just examples")
    p.add_argument("--max-examples", type=int, default=3)
    p.add_argument("--out", help="write the report to this file")
    p.add_argument("--version", action="version",
                   version="shopify-order-doctor " + VERSION)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.stale_days < 0 or args.pending_days < 0:
        parser.error("--stale-days and --pending-days must be >= 0")
    fmt = "json" if args.json else args.format
    try:
        rows, header = load_rows(args.csv_file)
    except UsageError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    opts = {"as_of": args.as_of, "stale_days": args.stale_days,
            "pending_days": args.pending_days,
            "tolerance": args.tolerance, "verbose": args.verbose,
            "max_examples": max(args.max_examples, 0)}
    orders, findings = audit(rows, header, opts)
    summary = summarize(orders, findings, rows)
    if fmt == "json":
        report = json.dumps(
            {"tool": "shopify-order-doctor", "version": VERSION,
             "as_of": args.as_of.isoformat(), "summary": summary,
             "findings": [f.as_dict() for f in findings]},
            indent=2) + "\n"
    elif fmt == "csv":
        report = render_csv(findings)
    else:
        report = render_text(summary, findings, opts)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(report)
        except OSError as exc:
            print("error: cannot write %s: %s"
                  % (args.out, exc.strerror or exc), file=sys.stderr)
            return 2
    else:
        sys.stdout.write(report)
    fail_on = args.fail_on
    if args.strict:
        fail_on = "warning"
    elif args.check:
        fail_on = "error"
    if fail_on == "never":
        return 0
    if summary["errors"]:
        return 1
    if fail_on == "warning" and summary["warnings"]:
        return 1
    return 0


def main_entry():
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
