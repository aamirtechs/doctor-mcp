#!/usr/bin/env python3
"""Offline auditor for a QuickBooks Online invoices CSV export.

Zero dependencies, Python 3.9 or newer, standard library only.
Reads an invoices export (one row per invoice, or one row per
line item grouped by invoice number) and reports the rows that
make accounts receivable wrong: duplicate invoice numbers,
line items that do not sum to the invoice total, paid invoices
still carrying an open balance, open invoices with no balance,
overdue and stale invoices with aging buckets, due dates
before invoice dates, missing customers, due dates or terms,
zero or negative totals, voided invoices still carrying a
balance, future-dated invoices, unreadable dates and amounts,
and currency mixing. No account, no API key, no network:
invoice data never leaves the file.

Money is handled with Decimal throughout. Amounts may be
written the way QuickBooks writes them, with a currency
symbol, thousands separators and parentheses for negatives,
for example $1,234.56 or (150.00).
"""
import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

VERSION = "1.0.0"

# Canonical field -> accepted header spellings. Headers are
# normalized before matching (lowercase, punctuation and
# underscores become spaces), so "Invoice No.", "invoice_no"
# and "INVOICE NO" all match the "invoice no" spelling.
FIELD_HEADERS = {
    "invoice_no": ["invoice no", "invoice number", "invoice",
                   "doc number", "doc no", "document number",
                   "transaction no", "num", "number", "ref no",
                   "reference no"],
    "customer": ["customer", "customer name", "name", "client",
                 "customer company", "company"],
    "invoice_date": ["invoice date", "date", "transaction date",
                     "txn date", "created", "created date"],
    "due_date": ["due date", "due", "payment due date"],
    "terms": ["terms", "payment terms", "term"],
    "total": ["amount", "total", "invoice total", "total amount",
              "amount total", "invoice amount"],
    "open_balance": ["open balance", "balance", "balance due",
                     "amount due", "remaining balance",
                     "open amount", "amount open",
                     "balance remaining"],
    "status": ["status", "invoice status", "state",
               "payment status"],
    "item": ["item", "product", "product service", "item name",
             "service", "product or service"],
    "quantity": ["quantity", "qty", "units"],
    "rate": ["rate", "price", "unit price", "sales price"],
    "line_amount": ["line amount", "line total", "item amount",
                    "line item amount"],
    "currency": ["currency", "currency code", "curr"],
    "txn_type": ["transaction type", "type", "txn type"],
    "tax": ["tax", "sales tax", "tax amount", "total tax"],
    "discount": ["discount", "discount amount", "total discount"],
    "shipping": ["shipping", "shipping amount", "delivery"],
    "paid_amount": ["amount paid", "paid", "payments",
                    "payment amount", "total paid"],
}
# Fields whose presence turns a file into line-item shape.
LINE_FIELDS = ("item", "quantity", "rate", "line_amount")
# Invoice-level fields used to tell a repeated line-item row
# apart from a second invoice reusing the same number.
SIGNATURE_FIELDS = ("customer", "invoice_date", "due_date",
                    "terms", "total", "open_balance", "status",
                    "currency", "txn_type")
KNOWN_STATUSES = ("paid", "open", "overdue", "voided", "deleted",
                  "partially_paid")
# Transaction types that are not invoices. Rows typed this way
# are excluded from the audit and counted in the summary.
NON_INVOICE_TYPES = {
    "payment", "bill", "sales receipt", "estimate", "quote",
    "purchase order", "expense", "deposit", "journal entry",
    "transfer", "credit card payment",
}
CURRENCY_RE = re.compile(r"^[A-Za-z]{3}$")
TERMS_NET_RE = re.compile(r"net\s*(\d+)", re.IGNORECASE)


class UsageError(Exception):
    pass


def normalize_header(raw):
    text = (raw or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_money(raw):
    """Return (Decimal or None, error code or None).

    Accepts QuickBooks spellings: an optional currency symbol,
    thousands separators in groups of three, parentheses or a
    leading minus for negatives. A comma decimal such as
    1234,56 is rejected as ambiguous rather than guessed.
    """
    text = (raw or "").strip()
    if text == "":
        return None, None
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    text = text.replace("$", "").replace("\u20ac", "") \
        .replace("\u00a3", "").replace("\u00a5", "") \
        .replace(" ", "")
    if text.endswith("-"):
        negative = True
        text = text[:-1]
    if re.search(r"[^0-9.,\-+]", text):
        return None, "not_a_number"
    if "," in text:
        if not re.fullmatch(r"[+-]?\d{1,3}(,\d{3})+(\.\d+)?",
                            text):
            return None, "bad_separator"
        text = text.replace(",", "")
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None, "not_a_number"
    return (-value if negative else value), None


def parse_quantity(raw):
    text = (raw or "").strip().replace(" ", "")
    if text == "":
        return None, None
    if "," in text:
        if not re.fullmatch(r"[+-]?\d{1,3}(,\d{3})+(\.\d+)?",
                            text):
            return None, "bad_separator"
        text = text.replace(",", "")
    try:
        return Decimal(text), None
    except InvalidOperation:
        return None, "not_a_number"


def money_str(value):
    if value is None:
        return ""
    return format(Decimal(value).quantize(Decimal("0.01")), "f")


def parse_date(raw):
    """Return a date or None. Accepts ISO dates and the common
    QuickBooks spellings. Slash dates are read month first,
    matching the US QuickBooks export; a value that cannot be
    month first (for example 25/12/2026) falls back to day
    first."""
    text = (raw or "").strip()
    if not text:
        return None
    cleaned = text.replace("T", " ").strip()
    cleaned = re.sub(r"\s+\d{1,2}:\d{2}(:\d{2})?\s*([AaPp][Mm])?$",
                     "", cleaned)
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d",
                "%b %d, %Y", "%B %d, %Y", "%d %b %Y",
                "%d %B %Y", "%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def canonical_status(raw):
    """Map a status spelling to a canonical bucket, or None."""
    text = (raw or "").strip().lower()
    if not text:
        return None
    if "void" in text:
        return "voided"
    if "delet" in text:
        return "deleted"
    if "partial" in text:
        return "partially_paid"
    if "overdue" in text:
        return "overdue"
    if "paid" in text or text in ("closed", "complete",
                                  "completed"):
        return "paid"
    if text in ("open", "unpaid", "sent", "due", "outstanding",
                "not paid", "pending payment"):
        return "open"
    return None


def terms_days(raw):
    """Days from invoice date to due date implied by terms.

    Returns an int for Net 15/30/45/60 style terms and for due
    on receipt, or None when the terms text carries no day
    count this tool can read."""
    text = (raw or "").strip().lower()
    if not text:
        return None
    if "receipt" in text or text in ("cod", "due now",
                                     "immediate"):
        return 0
    match = TERMS_NET_RE.search(text)
    if match:
        return int(match.group(1))
    return None


class Finding:
    def __init__(self, severity, code, row, invoice, message,
                 fix):
        self.severity = severity
        self.code = code
        self.row = row
        self.invoice = invoice
        self.message = message
        self.fix = fix

    def as_dict(self):
        return {"severity": self.severity, "code": self.code,
                "row": self.row, "invoice": self.invoice,
                "message": self.message, "fix": self.fix}


def invoice_label(number, row):
    number = (number or "").strip()
    if number:
        return number
    return "(row %d)" % row


def _signature_value(row, field):
    raw = (row.get(field) or "").strip().lower()
    if field in ("total", "open_balance"):
        value, err = parse_money(row.get(field))
        if value is not None:
            return money_str(value)
    if field in ("invoice_date", "due_date"):
        parsed = parse_date(row.get(field))
        if parsed is not None:
            return parsed.isoformat()
    return raw


def build_invoices(rows, has_line_columns):
    """Group rows into invoice instances.

    Returns (invoices, excluded_rows). Each invoice is a dict
    with number, rows (its line rows), first_row and a values
    dict of first non-blank invoice-level fields.

    With line-item columns, rows sharing an invoice number are
    one invoice while their invoice-level fields agree or are
    blank on some rows (QuickBooks often fills the total only
    on the first line). A row whose invoice-level fields
    conflict starts a second instance with the same number,
    which the audit flags as a duplicate. Without line-item
    columns every row is its own invoice instance.
    """
    excluded = []
    usable = []
    for r in rows:
        txn_type = (r.get("txn_type") or "").strip().lower()
        if txn_type in NON_INVOICE_TYPES:
            excluded.append(r)
        else:
            usable.append(r)

    invoices = []
    by_number = defaultdict(list)
    for r in usable:
        number = (r.get("invoice_no") or "").strip()
        if not number or not has_line_columns:
            invoices.append(_make_invoice(number, [r]))
            if number:
                by_number[number.lower()].append(invoices[-1])
            continue
        placed = None
        for candidate in by_number[number.lower()]:
            if _compatible(candidate, r):
                placed = candidate
                break
        if placed is None:
            placed = _make_invoice(number, [r])
            invoices.append(placed)
            by_number[number.lower()].append(placed)
        else:
            placed["rows"].append(r)
            _fill_values(placed, r)
    invoices.sort(key=lambda inv: inv["first_row"])
    return invoices, excluded


def _make_invoice(number, rows):
    inv = {"number": number, "rows": list(rows),
           "first_row": rows[0]["_row"], "values": {}}
    for r in rows:
        _fill_values(inv, r)
    return inv


def _fill_values(inv, row):
    for field in FIELD_HEADERS:
        if field in LINE_FIELDS:
            continue
        if not inv["values"].get(field):
            raw = (row.get(field) or "").strip()
            if raw:
                inv["values"][field] = raw


def _compatible(inv, row):
    for field in SIGNATURE_FIELDS:
        existing = inv["values"].get(field, "")
        incoming = (row.get(field) or "").strip()
        if not existing or not incoming:
            continue
        probe = dict(row)
        probe[field] = existing
        if _signature_value(probe, field) != \
                _signature_value(row, field):
            return False
    return True


def _extra_amount(rows, field):
    """Tax, discount or shipping for one invoice.

    The same value repeated on every line is an invoice-level
    figure and counts once. Different values per line are
    per-line figures and are summed. Returns (Decimal, error
    row or None)."""
    seen = []
    for r in rows:
        value, err = parse_money(r.get(field))
        if err:
            return None, r
        if value is not None:
            seen.append(value)
    if not seen:
        return Decimal(0), None
    if len(set(seen)) == 1:
        return seen[0], None
    return sum(seen, Decimal(0)), None


def audit(rows, opts=None):
    """rows: list of dicts keyed by canonical field, with _row.

    Returns findings. Also stores the grouped invoices and the
    excluded non-invoice rows on opts under _invoices and
    _excluded so summarize() can reuse them.
    """
    if opts is None:
        opts = {}
    opts.setdefault("as_of", date.today())
    opts.setdefault("tolerance", Decimal("0.01"))
    opts.setdefault("stale_days", 90)
    opts.setdefault("concentration_threshold", Decimal("50"))
    opts.setdefault("currency", None)
    for field in FIELD_HEADERS:
        opts.setdefault("has_" + field + "_column", True)
    tol = opts["tolerance"]
    as_of = opts["as_of"]
    findings = []

    def add(sev, code, row, label, msg, fix):
        findings.append(Finding(sev, code, row, label, msg, fix))

    has_line_columns = any(opts["has_" + f + "_column"]
                           for f in LINE_FIELDS)
    invoices, excluded = build_invoices(rows, has_line_columns)
    opts["_invoices"] = invoices
    opts["_excluded"] = excluded
    opts["_has_line_columns"] = has_line_columns

    # Primary currency: the most common invoice currency, or
    # the expected currency when --currency is given.
    currencies = Counter()
    for inv in invoices:
        cur = (inv["values"].get("currency") or "").strip().upper()
        if cur:
            currencies[cur] += 1
    expected_currency = (opts["currency"] or "").strip().upper() \
        or None
    primary = expected_currency or (
        currencies.most_common(1)[0][0] if currencies else None)
    opts["_primary_currency"] = primary

    # Duplicate invoice numbers: more than one instance with
    # the same number.
    by_number = defaultdict(list)
    for inv in invoices:
        if inv["number"]:
            by_number[inv["number"].lower()].append(inv)
    for group in by_number.values():
        if len(group) < 2:
            continue
        first = group[0]
        for extra in group[1:]:
            label = invoice_label(extra["number"],
                                  extra["first_row"])
            add("error", "duplicate_invoice_number",
                extra["first_row"], label,
                "Invoice number %s already appears starting on "
                "row %d; counting both double counts the sale "
                "and the receivable"
                % (extra["number"], first["first_row"]),
                "Renumber or delete one copy in QuickBooks. If "
                "two exports were merged, deduplicate on "
                "invoice number before booking.")
            differing = []
            for field in ("customer", "invoice_date", "total",
                          "open_balance", "status"):
                a = first["values"].get(field, "")
                b = extra["values"].get(field, "")
                probe_a = {field: a}
                probe_b = {field: b}
                if a and b and _signature_value(probe_a, field) \
                        != _signature_value(probe_b, field):
                    differing.append(field.replace("_", " "))
            if differing:
                add("error", "duplicate_invoice_conflict",
                    extra["first_row"], label,
                    "Duplicate invoice %s disagrees with row %d "
                    "on %s, so the two copies are not the same "
                    "invoice"
                    % (extra["number"], first["first_row"],
                       ", ".join(differing)),
                    "Trust neither copy until it is checked in "
                    "QuickBooks; a reused number with different "
                    "amounts is how receivables get overstated.")

    for inv in invoices:
        values = inv["values"]
        row = inv["first_row"]
        label = invoice_label(inv["number"], row)
        txn_type = (values.get("txn_type") or "").strip()
        is_credit = "credit" in txn_type.lower()
        status_raw = values.get("status", "")
        status = canonical_status(status_raw) \
            if opts["has_status_column"] else None
        customer = values.get("customer", "")
        currency = (values.get("currency") or "").strip().upper()

        for r in inv["rows"]:
            if r.get("_extra_cells"):
                add("error", "bad_row", r["_row"], label,
                    "Row has %d more cell(s) than the header; an "
                    "unquoted comma has shifted the columns"
                    % r["_extra_cells"],
                    "Quote fields that contain commas, for "
                    "example the customer name, and re-export.")

        if not inv["number"]:
            add("error", "missing_invoice_number", row, label,
                "Invoice has no invoice number",
                "Without the number this invoice cannot be "
                "matched to a payment or deduplicated; "
                "re-export with the number column filled.")
        if txn_type and not is_credit \
                and txn_type.lower() not in (
                    "invoice", "invoices", "sales invoice"):
            add("warning", "unknown_transaction_type", row, label,
                "Transaction type %r is not Invoice or Credit "
                "Memo, so this row was audited as an invoice"
                % txn_type,
                "Check the export filter. Payment, bill and "
                "sales receipt rows are excluded automatically; "
                "anything else may not belong in an invoices "
                "export.")
        if opts["has_customer_column"] and not customer:
            add("error", "missing_customer", row, label,
                "Invoice has no customer",
                "An invoice with no customer cannot be chased "
                "or aged by customer; assign the customer in "
                "QuickBooks before booking the receivable.")

        # Dates.
        invoice_date = None
        if values.get("invoice_date"):
            invoice_date = parse_date(values["invoice_date"])
            if invoice_date is None:
                add("error", "invalid_invoice_date", row, label,
                    "Invoice date %r is not a date this tool can "
                    "read" % values["invoice_date"],
                    "Export ISO dates (2026-12-01) or the "
                    "standard QuickBooks date spelling so the "
                    "invoice lands in the right period.")
        elif opts["has_invoice_date_column"]:
            add("warning", "missing_invoice_date", row, label,
                "Invoice has no invoice date",
                "Without a date the invoice drops out of aging "
                "and period summaries; fill the date in "
                "QuickBooks.")
        due_date = None
        if values.get("due_date"):
            due_date = parse_date(values["due_date"])
            if due_date is None:
                add("error", "invalid_due_date", row, label,
                    "Due date %r is not a date this tool can read"
                    % values["due_date"],
                    "Export ISO dates (2026-12-31) or the "
                    "standard QuickBooks date spelling; an "
                    "unreadable due date hides an overdue "
                    "invoice.")
        terms_raw = values.get("terms", "")
        implied_days = terms_days(terms_raw)
        implied_due = None
        if invoice_date is not None and implied_days is not None:
            implied_due = invoice_date + timedelta(
                days=implied_days)
        effective_due = due_date or implied_due

        unpaid = status not in ("paid", "voided", "deleted") \
            and not is_credit
        if opts["has_due_date_column"] and unpaid \
                and not values.get("due_date"):
            note = (" Terms imply %s." % implied_due.isoformat()
                    if implied_due else "")
            add("warning", "missing_due_date", row, label,
                "Unpaid invoice has no due date.%s" % note,
                "Set the due date (or terms that imply one) so "
                "the invoice ages and reminders fire on time.")
        if opts["has_terms_column"] and unpaid and not terms_raw:
            add("warning", "missing_terms", row, label,
                "Unpaid invoice has no payment terms",
                "Terms drive the due date and the customer "
                "conversation; set Net 30 or the agreed terms "
                "on the invoice.")
        if due_date is not None and invoice_date is not None:
            if due_date < invoice_date:
                add("error", "due_before_invoice_date", row, label,
                    "Due date %s is before the invoice date %s"
                    % (due_date.isoformat(),
                       invoice_date.isoformat()),
                    "One of the two dates is wrong. A due date "
                    "before the invoice date makes the invoice "
                    "look overdue the day it is issued.")
            elif implied_due is not None and due_date != implied_due:
                add("warning", "terms_due_mismatch", row, label,
                    "Terms %r imply a due date of %s but the due "
                    "date is %s"
                    % (terms_raw, implied_due.isoformat(),
                       due_date.isoformat()),
                    "QuickBooks sets the due date from terms "
                    "unless it was overridden. Confirm the "
                    "override was agreed with the customer.")
        if invoice_date is not None and invoice_date > as_of:
            add("warning", "future_dated_invoice", row, label,
                "Invoice date %s is after the as-of date %s"
                % (invoice_date.isoformat(), as_of.isoformat()),
                "A future-dated invoice inflates this period. "
                "Confirm it was not dated ahead by mistake, or "
                "move it to the period it belongs to.")

        # Status shape.
        if opts["has_status_column"] and not is_credit:
            if not status_raw:
                add("warning", "missing_status", row, label,
                    "Invoice has no status",
                    "Status decides whether the balance is "
                    "chased. Re-export with the status column "
                    "filled.")
            elif status is None:
                add("warning", "unknown_status", row, label,
                    "Status %r is not a QuickBooks invoice status "
                    "this tool knows" % status_raw,
                    "Check for a renamed or custom status. Paid, "
                    "Open, Overdue, Partially Paid, Voided and "
                    "Deleted are understood.")

        # Money: total and open balance.
        total, total_err = parse_money(values.get("total"))
        if total_err:
            add("error", "invalid_total", row, label,
                "Total %r is not a plain number (%s)"
                % (values.get("total", ""),
                   total_err.replace("_", " ")),
                "Export raw numbers. A currency symbol and "
                "thousands separators are fine; letters and "
                "comma decimals are not.")
        elif total is None:
            add("error", "missing_total", row, label,
                "Invoice has no total",
                "An invoice with no total cannot be booked or "
                "matched to a payment; re-export the full "
                "invoice list.")
        open_balance, open_err = parse_money(
            values.get("open_balance"))
        if open_err:
            add("error", "invalid_open_balance", row, label,
                "Open balance %r is not a plain number (%s)"
                % (values.get("open_balance", ""),
                   open_err.replace("_", " ")),
                "Export raw numbers. A currency symbol and "
                "thousands separators are fine; letters and "
                "comma decimals are not.")
        elif open_balance is None \
                and opts["has_open_balance_column"] \
                and not is_credit:
            add("warning", "missing_open_balance", row, label,
                "Invoice has no open balance",
                "Write 0.00 for a settled invoice. A blank "
                "balance hides whether money is still owed.")
        inv["_total"] = total
        inv["_open"] = open_balance
        inv["_status"] = status
        inv["_customer"] = customer
        inv["_currency"] = currency
        inv["_invoice_date"] = invoice_date
        inv["_due_date"] = effective_due
        inv["_is_credit"] = is_credit

        if total is not None and not is_credit:
            if total < -tol:
                add("error", "negative_total", row, label,
                    "Invoice total is negative: %s. That is a "
                    "credit memo wearing an invoice number"
                    % money_str(total),
                    "Book it as a credit memo so sales and "
                    "receivables are not understated, or fix "
                    "the sign if it was typed backwards.")
            elif abs(total) <= tol and status not in (
                    "voided", "deleted"):
                add("warning", "zero_total", row, label,
                    "Invoice total is zero",
                    "A zero invoice is usually a placeholder, a "
                    "fully discounted sale or a void that was "
                    "never voided. Confirm it should exist.")
        if open_balance is not None and not is_credit:
            if open_balance < -tol:
                add("error", "negative_open_balance", row, label,
                    "Open balance is negative: %s, so the "
                    "customer has overpaid or a credit is "
                    "unapplied" % money_str(open_balance),
                    "Apply the credit or refund the overpayment; "
                    "a negative receivable understates what is "
                    "owed.")
            if total is not None and total > tol \
                    and open_balance - total > tol:
                add("error", "open_balance_exceeds_total", row,
                    label,
                    "Open balance %s is more than the invoice "
                    "total %s"
                    % (money_str(open_balance),
                       money_str(total)),
                    "More is owed than was invoiced. Check for "
                    "a payment applied to the wrong invoice or "
                    "an edited total.")

        # Status against balance.
        if open_balance is not None and not is_credit:
            if status == "paid" and open_balance > tol:
                add("error", "paid_with_open_balance", row, label,
                    "Status is Paid but the open balance is %s"
                    % money_str(open_balance),
                    "Either the payment is short or the status "
                    "was flipped by hand. Chase the balance or "
                    "correct the status before closing the "
                    "period.")
            if status in ("open", "overdue", "partially_paid") \
                    and abs(open_balance) <= tol:
                add("error", "open_with_zero_balance", row, label,
                    "Status is %s but the open balance is zero"
                    % status_raw,
                    "The invoice looks settled but still counts "
                    "as open. Mark it Paid so aging and "
                    "reminders stop chasing it.")
            if status == "partially_paid" and total is not None \
                    and total > tol \
                    and abs(open_balance - total) <= tol:
                add("warning", "partial_but_nothing_paid", row,
                    label,
                    "Status is Partially Paid but the full total "
                    "%s is still open" % money_str(total),
                    "No payment has landed against this invoice. "
                    "Check the payment was applied to this "
                    "invoice and not a namesake.")
            if status in ("voided", "deleted") \
                    and open_balance > tol:
                add("error", status + "_with_balance", row, label,
                    "Status is %s but the open balance is %s"
                    % (status_raw, money_str(open_balance)),
                    "A %s invoice should carry no balance. The "
                    "receivable is overstated until the balance "
                    "is cleared." % status)
            if status in ("voided", "deleted") \
                    and total is not None and total > tol:
                add("warning", status + "_with_total", row, label,
                    "Status is %s but the total is still %s"
                    % (status_raw, money_str(total)),
                    "QuickBooks zeroes a voided invoice total. "
                    "A surviving total usually means the export "
                    "was edited or the void did not complete.")

        # Amount paid against total and open balance.
        if opts["has_paid_amount_column"]:
            paid, paid_err = parse_money(values.get("paid_amount"))
            if paid_err:
                add("error", "invalid_paid_amount", row, label,
                    "Amount paid %r is not a plain number (%s)"
                    % (values.get("paid_amount", ""),
                       paid_err.replace("_", " ")),
                    "Export raw numbers with no letters or "
                    "comma decimals.")
            elif paid is not None and total is not None \
                    and open_balance is not None \
                    and status not in ("voided", "deleted") \
                    and abs((total - paid) - open_balance) > tol:
                add("error", "paid_balance_mismatch", row, label,
                    "Total %s minus amount paid %s leaves %s, "
                    "but the open balance is %s"
                    % (money_str(total), money_str(paid),
                       money_str(total - paid),
                       money_str(open_balance)),
                    "A payment, credit or discount is applied "
                    "somewhere it does not show. Reconcile the "
                    "invoice before trusting the balance.")

        # Currency.
        if opts["has_currency_column"] and not is_credit:
            if not currency:
                add("warning", "missing_currency", row, label,
                    "Invoice has no currency",
                    "Amounts without a currency cannot be added "
                    "to the receivable total safely.")
            elif not CURRENCY_RE.match(currency):
                add("warning", "invalid_currency", row, label,
                    "Currency %r is not a three letter code"
                    % values.get("currency", ""),
                    "Use the ISO code QuickBooks writes, for "
                    "example USD or EUR.")
            elif expected_currency and currency != expected_currency:
                add("error", "currency_mismatch", row, label,
                    "Invoice currency %s differs from the "
                    "expected currency %s"
                    % (currency, expected_currency),
                    "Either this invoice belongs to another "
                    "currency ledger or the currency was set "
                    "wrong. It is excluded from the summary "
                    "totals.")
            elif primary and currency != primary:
                add("warning", "currency_mixing", row, label,
                    "Invoice currency %s differs from the file "
                    "currency %s, so its amounts are excluded "
                    "from the summary totals"
                    % (currency, primary),
                    "Adding currencies together overstates the "
                    "receivable. Report this invoice in its own "
                    "currency or convert it at a stated rate.")

        # Overdue, stale and status agreement.
        owing = unpaid and open_balance is not None \
            and open_balance > tol
        if owing and effective_due is not None:
            if effective_due < as_of:
                days = (as_of - effective_due).days
                add("warning", "overdue_invoice", row, label,
                    "Open balance %s was due %s, %d day(s) "
                    "before %s (aging bucket %s)%s"
                    % (money_str(open_balance),
                       effective_due.isoformat(), days,
                       as_of.isoformat(), aging_bucket(days),
                       " but the status still says %s"
                       % status_raw if status == "open" else ""),
                    "Chase it now while the work is fresh; "
                    "older buckets collect worse. Confirm the "
                    "customer received the invoice first.")
            elif status == "overdue":
                add("warning", "overdue_status_not_due", row,
                    label,
                    "Status is Overdue but the due date %s has "
                    "not passed as of %s"
                    % (effective_due.isoformat(),
                       as_of.isoformat()),
                    "The status is stale or the due date was "
                    "extended. Fix one so reminders and aging "
                    "agree.")
        if owing and invoice_date is not None:
            age = (as_of - invoice_date).days
            if age > opts["stale_days"]:
                add("warning", "stale_open_invoice", row, label,
                    "Invoice dated %s is still open %d day(s) "
                    "later, past the %d day stale threshold, "
                    "with %s owing"
                    % (invoice_date.isoformat(), age,
                       opts["stale_days"],
                       money_str(open_balance)),
                    "Very old open invoices are often paid, "
                    "disputed or uncollectible in disguise. "
                    "Resolve it or write it off deliberately.")

        # Line items.
        if has_line_columns and not is_credit:
            _audit_lines(inv, opts, add)

    # Customer concentration of the open balance.
    open_by_customer = defaultdict(Decimal)
    first_row_by_customer = {}
    total_open_all = Decimal(0)
    for inv in invoices:
        if inv.get("_is_credit"):
            continue
        if inv.get("_status") in ("paid", "voided", "deleted"):
            continue
        if primary and inv.get("_currency") \
                and inv["_currency"] != primary:
            continue
        balance = inv.get("_open")
        customer = inv.get("_customer") or ""
        if balance is None or balance <= tol:
            continue
        total_open_all += balance
        if not customer:
            continue
        open_by_customer[customer] += balance
        first_row_by_customer.setdefault(customer,
                                         inv["first_row"])
    total_open = total_open_all
    opts["_open_by_customer"] = dict(open_by_customer)
    if len(open_by_customer) >= 3 and total_open > tol:
        top_customer, top_amount = max(
            open_by_customer.items(), key=lambda kv: kv[1])
        share = (top_amount * 100) / total_open
        if share > opts["concentration_threshold"]:
            add("warning", "customer_concentration",
                first_row_by_customer[top_customer],
                top_customer,
                "Customer %s owes %s of the %s open balance, "
                "%s percent, above the %s percent threshold"
                % (top_customer, money_str(top_amount),
                   money_str(total_open),
                   format(share.quantize(Decimal("0.1")), "f"),
                   format(opts["concentration_threshold"], "f")),
                "One customer carrying the receivable is a "
                "cash-flow risk. Tighten their terms or "
                "collect a deposit before the next invoice.")

    findings.sort(key=lambda f: (f.row, f.severity, f.code))
    return findings


def aging_bucket(days_overdue):
    if days_overdue <= 30:
        return "1-30"
    if days_overdue <= 60:
        return "31-60"
    if days_overdue <= 90:
        return "61-90"
    return "90+"


def _audit_lines(inv, opts, add):
    tol = opts["tolerance"]
    label = invoice_label(inv["number"], inv["first_row"])
    line_total = Decimal(0)
    computable = 0
    incomplete = 0
    seen_lines = {}
    for r in inv["rows"]:
        row = r["_row"]
        item = (r.get("item") or "").strip()
        qty, qty_err = parse_quantity(r.get("quantity"))
        rate, rate_err = parse_money(r.get("rate"))
        amount, amount_err = parse_money(r.get("line_amount"))
        if qty_err:
            add("error", "invalid_quantity", row, label,
                "Quantity %r is not a plain number (%s)"
                % ((r.get("quantity") or "").strip(),
                   qty_err.replace("_", " ")),
                "Export raw numbers with no units or comma "
                "decimals in the quantity column.")
        if rate_err:
            add("error", "invalid_rate", row, label,
                "Rate %r is not a plain number (%s)"
                % ((r.get("rate") or "").strip(),
                   rate_err.replace("_", " ")),
                "Export raw numbers. A currency symbol and "
                "thousands separators are fine.")
        if amount_err:
            add("error", "invalid_line_amount", row, label,
                "Line amount %r is not a plain number (%s)"
                % ((r.get("line_amount") or "").strip(),
                   amount_err.replace("_", " ")),
                "Export raw numbers. A currency symbol and "
                "thousands separators are fine.")
        if qty is not None and qty < 0:
            add("warning", "negative_quantity", row, label,
                "Line quantity is negative: %s"
                % format(qty.normalize(), "f"),
                "A negative quantity is a return or a credit "
                "line. Confirm it is not a typed sign error.")
        if qty is not None and qty == 0 and item:
            add("warning", "zero_quantity", row, label,
                "Line for %r has zero quantity" % item,
                "A zero quantity line bills nothing. Remove "
                "it or fix the quantity before sending.")
        if rate is not None and rate < 0:
            add("warning", "negative_rate", row, label,
                "Line rate is negative: %s" % money_str(rate),
                "Discounts belong in the discount field, not "
                "a negative rate, so sales by item stays "
                "readable.")
        if amount is not None and not item \
                and opts["has_item_column"]:
            add("warning", "missing_item", row, label,
                "Line amount %s has no product or service"
                % money_str(amount),
                "Unnamed lines cannot be reported by item and "
                "confuse customers. Name the product or "
                "service.")
        if qty is not None and rate is not None \
                and amount is not None:
            expected = qty * rate
            if abs(amount - expected) > tol:
                add("error", "line_amount_mismatch", row, label,
                    "Line amount %s does not equal quantity %s "
                    "times rate %s (expected %s)"
                    % (money_str(amount),
                       format(qty.normalize(), "f"),
                       money_str(rate), money_str(expected)),
                    "One of the three numbers was edited after "
                    "the line was priced. Fix the line in "
                    "QuickBooks, not just the total.")
        line_value = amount
        if line_value is None and qty is not None \
                and rate is not None:
            line_value = qty * rate
        if line_value is not None:
            line_total += line_value
            computable += 1
        elif item or qty is not None or rate is not None:
            incomplete += 1
            add("warning", "incomplete_line", row, label,
                "Line %r has no amount and cannot be priced "
                "from quantity and rate" % (item or "(unnamed)"),
                "Fill the line amount, or both quantity and "
                "rate, so the line can be checked against "
                "the invoice total.")
        key = (item.lower(),
               format(qty.normalize(), "f") if qty is not None
               else "",
               money_str(rate) if rate is not None else "",
               money_str(amount) if amount is not None else "")
        if item and key in seen_lines:
            add("warning", "duplicate_line_item", row, label,
                "Line %r repeats the line on row %d exactly "
                "(same quantity, rate and amount)"
                % (item, seen_lines[key]),
                "Identical lines can be legitimate, but this "
                "is also how a line gets billed twice. "
                "Confirm both lines were delivered.")
        elif item:
            seen_lines[key] = row

    total = inv.get("_total")
    if total is None or computable == 0 or incomplete:
        return
    tax, tax_err_row = _extra_amount(inv["rows"], "tax") \
        if opts["has_tax_column"] else (Decimal(0), None)
    discount, discount_err_row = _extra_amount(
        inv["rows"], "discount") \
        if opts["has_discount_column"] else (Decimal(0), None)
    shipping, shipping_err_row = _extra_amount(
        inv["rows"], "shipping") \
        if opts["has_shipping_column"] else (Decimal(0), None)
    for field, err_row in (("tax", tax_err_row),
                           ("discount", discount_err_row),
                           ("shipping", shipping_err_row)):
        if err_row is not None:
            add("error", "invalid_" + field, err_row["_row"],
                label,
                "%s %r is not a plain number"
                % (field.capitalize(),
                   (err_row.get(field) or "").strip()),
                "Export raw numbers with no letters or comma "
                "decimals.")
            return
    expected = line_total + tax + shipping - discount
    if abs(total - expected) > tol:
        parts = "line items sum to %s" % money_str(line_total)
        if tax:
            parts += " plus tax %s" % money_str(tax)
        if shipping:
            parts += " plus shipping %s" % money_str(shipping)
        if discount:
            parts += " minus discount %s" % money_str(discount)
        add("error", "line_total_mismatch", inv["first_row"],
            label,
            "Invoice total %s does not match its lines: %s, "
            "expected %s (off by %s)"
            % (money_str(total), parts, money_str(expected),
               money_str(total - expected)),
            "A line was added, removed or repriced after the "
            "total was set, or tax and discount are missing "
            "from the export. The customer was billed the "
            "total, so fix the lines to match reality.")


def summarize(rows, findings, opts=None):
    opts = dict(opts or {})
    invoices = opts.get("_invoices", [])
    excluded = opts.get("_excluded", [])
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    denom = max(len(invoices), 1)
    health = max(0, 100 - (100 * len(errors)
                           + 20 * len(warnings)) // denom)
    as_of = opts.get("as_of", date.today())
    tol = opts.get("tolerance", Decimal("0.01"))
    primary = opts.get("_primary_currency")
    currencies = Counter(inv.get("_currency") or "(none)"
                         for inv in invoices)
    statuses = Counter(inv.get("_status") or "unknown"
                       for inv in invoices)

    def in_primary(inv):
        return not primary or not inv.get("_currency") \
            or inv["_currency"] == primary

    total_invoiced = sum(
        (inv["_total"] for inv in invoices
         if inv.get("_total") is not None and in_primary(inv)
         and inv.get("_status") not in ("voided", "deleted")),
        Decimal(0))
    open_invoices = [inv for inv in invoices
                     if not inv.get("_is_credit")
                     and inv.get("_status") not in (
                         "paid", "voided", "deleted")
                     and inv.get("_open") is not None
                     and inv["_open"] > tol and in_primary(inv)]
    total_open = sum((inv["_open"] for inv in open_invoices),
                     Decimal(0))
    overdue = [inv for inv in open_invoices
               if inv.get("_due_date") is not None
               and inv["_due_date"] < as_of]
    overdue_total = sum((inv["_open"] for inv in overdue),
                        Decimal(0))
    buckets = {}
    for name in ("current", "1-30", "31-60", "61-90", "90+",
                 "no due date"):
        buckets[name] = {"invoices": 0, "amount": Decimal(0)}
    for inv in open_invoices:
        due = inv.get("_due_date")
        if due is None:
            name = "no due date"
        elif due >= as_of:
            name = "current"
        else:
            name = aging_bucket((as_of - due).days)
        buckets[name]["invoices"] += 1
        buckets[name]["amount"] += inv["_open"]
    aging = {name: {"invoices": data["invoices"],
                    "amount": money_str(data["amount"])}
             for name, data in buckets.items()}

    open_by_customer = opts.get("_open_by_customer", {})
    top_customers = []
    for customer, amount in sorted(
            open_by_customer.items(),
            key=lambda kv: (-kv[1], kv[0]))[:5]:
        share = (amount * 100 / total_open) if total_open > tol \
            else Decimal(0)
        top_customers.append({
            "customer": customer,
            "open_balance": money_str(amount),
            "share_percent": format(
                share.quantize(Decimal("0.1")), "f"),
        })

    by_month = defaultdict(list)
    for inv in invoices:
        if inv.get("_invoice_date") is not None and in_primary(inv) \
                and inv.get("_status") not in ("voided",
                                               "deleted"):
            by_month[inv["_invoice_date"].strftime(
                "%Y-%m")].append(inv)
    per_month = []
    for month in sorted(by_month):
        members = by_month[month]
        per_month.append({
            "month": month, "invoices": len(members),
            "invoiced": money_str(sum(
                (m["_total"] for m in members
                 if m.get("_total") is not None), Decimal(0))),
            "open_balance": money_str(sum(
                (m["_open"] for m in members
                 if m.get("_open") is not None
                 and m["_open"] > tol
                 and m.get("_status") not in (
                     "paid", "voided", "deleted")), Decimal(0))),
        })

    by_code = Counter(f.code for f in findings)
    return {
        "rows": len(rows),
        "invoices": len(invoices),
        "excluded_non_invoice_rows": len(excluded),
        "errors": len(errors), "warnings": len(warnings),
        "health_score": health,
        "as_of": as_of.isoformat(),
        "primary_currency": primary,
        "currencies": dict(currencies.most_common()),
        "statuses": dict(statuses.most_common()),
        "total_invoiced": money_str(total_invoiced),
        "total_open_balance": money_str(total_open),
        "overdue_invoices": len(overdue),
        "overdue_total": money_str(overdue_total),
        "aging": aging,
        "top_customers_open": top_customers,
        "per_month": per_month,
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts):
    lines = []
    lines.append("quickbooks-invoice-doctor %s" % VERSION)
    lines.append("Rows: %d  Invoices: %d"
                 % (summary["rows"], summary["invoices"]))
    if summary["excluded_non_invoice_rows"]:
        lines.append("Excluded non-invoice rows: %d"
                     % summary["excluded_non_invoice_rows"])
    lines.append("Health score: %d/100" % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append("As of: %s" % summary["as_of"])
    lines.append("")
    cur = summary["primary_currency"] or "(none)"
    lines.append("Primary currency: %s" % cur)
    lines.append("Total invoiced: %s  Open balance: %s  "
                 "Overdue: %d invoice(s), %s"
                 % (summary["total_invoiced"],
                    summary["total_open_balance"],
                    summary["overdue_invoices"],
                    summary["overdue_total"]))
    lines.append("Aging of open balance (%s):" % cur)
    for name in ("current", "1-30", "31-60", "61-90", "90+",
                 "no due date"):
        data = summary["aging"][name]
        lines.append("  %-12s %d invoice(s)  %s"
                     % (name, data["invoices"], data["amount"]))
    if summary["top_customers_open"]:
        lines.append("Top customers by open balance:")
        for entry in summary["top_customers_open"]:
            lines.append("  %s  %s  (%s percent)"
                         % (entry["customer"],
                            entry["open_balance"],
                            entry["share_percent"]))
    if summary["per_month"]:
        lines.append("")
        lines.append("Per month (%s):" % cur)
        for month in summary["per_month"]:
            lines.append(
                "  %s invoices %d invoiced %s open %s"
                % (month["month"], month["invoices"],
                   month["invoiced"], month["open_balance"]))
    if findings:
        lines.append("")
        lines.append("Top fixes:")
        for code, count in list(
                summary["findings_by_code"].items())[:5]:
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
            lines.append("[%s] %s x%d" % (sev.upper(), code,
                                           len(group)))
            shown = group if opts.get("verbose") \
                else group[:opts.get("max_examples", 3)]
            for f in shown:
                where = "row %d" % f.row if f.row else "file"
                lines.append("  %s invoice %s: %s"
                             % (where, f.invoice, f.message))
                lines.append("    fix: %s" % f.fix)
            if len(group) > len(shown):
                lines.append("  ... and %d more (use --verbose)"
                             % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. This export reconciles.")
    return "\n".join(lines) + "\n"


def render_csv(findings):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["severity", "code", "row", "invoice",
                     "message", "fix"])
    for f in findings:
        writer.writerow([f.severity, f.code, f.row, f.invoice,
                         f.message, f.fix])
    return buf.getvalue()


def load_rows(path):
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            raw_text = fh.read()
    except OSError as exc:
        raise UsageError("cannot read %s: %s"
                         % (path, exc.strerror or exc))
    reader = csv.reader(io.StringIO(raw_text))
    try:
        header = next(reader)
    except StopIteration:
        raise UsageError("file is empty")
    header = [h.strip() for h in header]
    normalized = [normalize_header(h) for h in header]
    col_for = {}
    for field, spellings in FIELD_HEADERS.items():
        for spelling in spellings:
            if spelling in normalized:
                col_for[field] = normalized.index(spelling)
                break
    # A bare "Amount" column is the invoice total when there
    # is a separate line amount column, and the line amount
    # when line columns exist without any other total. The
    # alias order above already claims it as total; only move
    # it when a clearer total column also exists.
    missing = []
    if "invoice_no" not in col_for:
        missing.append("invoice number")
    if "total" not in col_for and "line_amount" not in col_for:
        missing.append("amount or total")
    if missing:
        raise UsageError(
            "missing required column(s): %s. This does not look "
            "like a QuickBooks invoices export."
            % ", ".join(missing))
    rows = []
    for idx, cells in enumerate(reader, start=2):
        if not any(c.strip() for c in cells):
            continue
        # QuickBooks report exports append a totals row.
        first = cells[0].strip().lower() if cells else ""
        if first in ("total", "grand total", "totals"):
            continue
        record = {"_row": idx,
                  "_extra_cells": max(0, len(cells) - len(header))}
        for field, col in col_for.items():
            record[field] = cells[col] if col < len(cells) else ""
        rows.append(record)
    return rows, header, col_for


def _decimal_arg(text):
    try:
        return Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(
            "not a number: %r" % text)


def _non_negative_decimal(text):
    value = _decimal_arg(text)
    if value < 0:
        raise argparse.ArgumentTypeError(
            "must not be negative: %r" % text)
    return value


def _percent_arg(text):
    value = _decimal_arg(text)
    if value < 0 or value > 100:
        raise argparse.ArgumentTypeError(
            "must be between 0 and 100: %r" % text)
    return value


def _non_negative_int(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "not a whole number: %r" % text)
    if value < 0:
        raise argparse.ArgumentTypeError(
            "must not be negative: %r" % text)
    return value


def _date_arg(text):
    parsed = parse_date(text)
    if parsed is None:
        raise argparse.ArgumentTypeError(
            "not a date: %r (use YYYY-MM-DD)" % text)
    return parsed


def build_parser():
    p = argparse.ArgumentParser(
        prog="quickbooks-invoice-doctor",
        description="Audit a QuickBooks Online invoices CSV "
                    "export offline: duplicate numbers, line "
                    "items that do not sum to the total, paid "
                    "invoices with an open balance, overdue "
                    "aging, missing customers, due dates and "
                    "terms, voided balances and currency "
                    "mixing.")
    p.add_argument("csv_file",
                   help="QuickBooks invoices CSV export path")
    p.add_argument("--format", choices=["text", "json", "csv"],
                   default="text")
    p.add_argument("--json", action="store_true",
                   help="shortcut for --format json")
    p.add_argument("--check", action="store_true",
                   help="CI gate: exit 1 when any error is found")
    p.add_argument("--strict", action="store_true",
                   help="exit 1 on warnings as well as errors")
    p.add_argument("--fail-on", choices=["error", "warning",
                                         "never"],
                   default="error")
    p.add_argument("--as-of", type=_date_arg, default=None,
                   metavar="YYYY-MM-DD",
                   help="date overdue, stale and future checks "
                        "are measured against (default today)")
    p.add_argument("--tolerance", type=_non_negative_decimal,
                   default=Decimal("0.01"), metavar="AMOUNT",
                   help="allowed rounding gap for money checks "
                        "(default 0.01)")
    p.add_argument("--stale-days", type=_non_negative_int,
                   default=90, metavar="DAYS",
                   help="flag unpaid invoices older than this "
                        "many days (default 90)")
    p.add_argument("--concentration-threshold",
                   type=_percent_arg, default=Decimal("50"),
                   metavar="PERCENT",
                   help="flag one customer owing more than this "
                        "percent of the open balance (default "
                        "50)")
    p.add_argument("--currency",
                   help="expected currency, for example USD; "
                        "invoices in another currency are "
                        "errors")
    p.add_argument("--verbose", action="store_true",
                   help="show every finding, not just examples")
    p.add_argument("--max-examples", type=_non_negative_int,
                   default=3)
    p.add_argument("--out", help="write the report to this file")
    p.add_argument("--version", action="version",
                   version="quickbooks-invoice-doctor " + VERSION)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    fmt = "json" if args.json else args.format
    try:
        rows, header, col_for = load_rows(args.csv_file)
    except UsageError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    opts = {
        "verbose": args.verbose,
        "max_examples": args.max_examples,
        "as_of": args.as_of or date.today(),
        "tolerance": args.tolerance,
        "stale_days": args.stale_days,
        "concentration_threshold": args.concentration_threshold,
        "currency": args.currency,
    }
    for field in FIELD_HEADERS:
        opts["has_" + field + "_column"] = field in col_for
    findings = audit(rows, opts)
    summary = summarize(rows, findings, opts)
    if fmt == "json":
        report = json.dumps(
            {"tool": "quickbooks-invoice-doctor",
             "version": VERSION, "summary": summary,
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
                  % (args.out, exc.strerror or exc),
                  file=sys.stderr)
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
