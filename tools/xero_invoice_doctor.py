#!/usr/bin/env python3
"""Offline auditor for a Xero invoices CSV export.

Zero dependencies, Python 3.9 or newer, standard library only.
Reads an invoices export (one row per invoice, or one row per
line item grouped by invoice number) and reports the rows that
make accounts receivable wrong in Xero terms: duplicate invoice
numbers, PAID invoices still carrying an AmountDue, AUTHORISED
invoices with nothing due that were never marked paid,
AmountPaid plus AmountDue not adding back to Total, overdue
AUTHORISED invoices with aging buckets, stale DRAFT and
SUBMITTED invoices nobody approved, payments recorded before
authorisation, voided invoices still carrying a balance, line
items that do not sum to the total, tax larger than the
invoice, missing contacts, due dates and references, and
currency mixing. No account, no API key, no network: invoice
data never leaves the file.

Money is handled with Decimal throughout. Amounts may be
written with a currency symbol, thousands separators and
parentheses for negatives, for example $1,234.56 or (150.00).
Dates accept the Xero spellings: ISO dates, the API form
/Date(1765497600000+0000)/, and day-first slash dates, which
is how Xero writes them in its home locales (NZ, AU, UK).
"""
import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

VERSION = "1.0.0"

# Canonical field -> accepted header spellings. Headers are
# normalized before matching (CamelCase is split, then
# lowercase, punctuation and underscores become spaces), so
# "InvoiceNumber", "invoice_number" and "INVOICE NUMBER" all
# match the "invoice number" spelling.
FIELD_HEADERS = {
    "invoice_no": ["invoice number", "invoice no", "invoice",
                   "number", "num", "doc number", "document number"],
    "contact": ["contact name", "contact", "customer name",
                "customer", "client", "name", "company"],
    "invoice_date": ["invoice date", "date", "created date",
                     "issue date"],
    "due_date": ["due date", "due", "payment due date"],
    "status": ["status", "invoice status", "state"],
    "total": ["total", "invoice total", "total amount",
              "gross total", "amount"],
    "amount_due": ["amount due", "balance due", "open balance",
                   "balance", "amount outstanding", "outstanding",
                   "amount owing"],
    "amount_paid": ["amount paid", "paid amount", "total paid",
                    "payments", "paid"],
    "currency": ["currency code", "currency", "curr"],
    "reference": ["reference", "ref", "customer reference"],
    "type": ["type", "invoice type", "transaction type"],
    "subtotal": ["sub total", "subtotal", "net total",
                 "amount excluding tax", "total excluding tax"],
    "total_tax": ["total tax", "tax total", "gst total",
                  "vat total", "total gst", "total vat"],
    "fully_paid_on": ["fully paid on date", "fully paid on",
                      "paid date", "payment date", "date paid"],
    "description": ["description", "line description", "details"],
    "item_code": ["item code", "item", "product code", "sku",
                  "product", "service"],
    "quantity": ["quantity", "qty", "units"],
    "unit_amount": ["unit amount", "unit price", "rate",
                    "price", "unit cost"],
    "line_amount": ["line amount", "line total", "item amount",
                    "line item amount"],
    "tax_amount": ["tax amount", "line tax", "gst amount",
                   "vat amount", "tax"],
    "account_code": ["account code", "account", "gl code",
                     "nominal code", "ledger code"],
    "tracking_name": ["tracking option 1", "tracking name 1",
                      "tracking option", "tracking name",
                      "tracking"],
    "discount_rate": ["discount rate", "discount percent",
                      "discount percentage", "discount"],
}
# Fields whose presence turns a file into line-item shape.
LINE_FIELDS = ("description", "item_code", "quantity",
               "unit_amount", "line_amount")
# Invoice-level fields used to tell a repeated line-item row
# apart from a second invoice reusing the same number.
SIGNATURE_FIELDS = ("contact", "invoice_date", "due_date",
                    "status", "total", "amount_due",
                    "amount_paid", "currency", "type",
                    "reference")
KNOWN_STATUSES = ("draft", "submitted", "authorised", "paid",
                  "voided", "deleted")
# Xero invoice types: ACCREC is a receivable (a sales invoice),
# ACCPAY is a bill owed to a supplier. Bills are excluded from
# a receivables audit and counted in the summary.
BILL_TYPES = {"accpay", "accounts payable", "bill", "purchase"}
CURRENCY_RE = re.compile(r"^[A-Za-z]{3}$")
XERO_API_DATE_RE = re.compile(
    r"^/Date\((-?\d+)([+-]\d{4})?\)/$")


class UsageError(Exception):
    pass


def normalize_header(raw):
    text = (raw or "").strip()
    # Split CamelCase API headers: InvoiceNumber, AmountDue,
    # TrackingName1, InvoiceID.
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    text = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    text = re.sub(r"(?<=[A-Za-z])(?=[0-9])", " ", text)
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_money(raw):
    """Return (Decimal or None, error code or None).

    Accepts an optional currency symbol, thousands separators
    in groups of three, parentheses or a leading minus for
    negatives. A comma decimal such as 1234,56 is rejected as
    ambiguous rather than guessed.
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
    """Return a date or None. Accepts ISO dates, the Xero API
    form /Date(milliseconds+offset)/, and common export
    spellings. Slash dates are read day first, matching how
    Xero writes them in NZ, AU and UK organisations; a value
    that cannot be day first (for example 12/25/2026) falls
    back to month first."""
    text = (raw or "").strip()
    if not text:
        return None
    match = XERO_API_DATE_RE.match(text)
    if match:
        millis = int(match.group(1))
        try:
            moment = datetime.fromtimestamp(
                millis / 1000, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
        return moment.date()
    cleaned = text.replace("T", " ").strip()
    cleaned = re.sub(
        r"\s+\d{1,2}:\d{2}(:\d{2})?(\.\d+)?\s*"
        r"([AaPp][Mm])?\s*([+-]\d{2}:?\d{2}|Z)?$",
        "", cleaned)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y",
                "%Y/%m/%d", "%d %b %Y", "%d %B %Y",
                "%d-%b-%Y", "%d-%B-%Y", "%b %d, %Y",
                "%B %d, %Y", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def canonical_status(raw):
    """Map a status spelling to a canonical Xero bucket.

    Xero statuses are DRAFT, SUBMITTED (awaiting approval),
    AUTHORISED (awaiting payment), PAID, VOIDED and DELETED.
    The UI labels and the US spelling AUTHORIZED map onto the
    same buckets. A part-paid invoice stays AUTHORISED in
    Xero, so Partially Paid maps there too, and Overdue is a
    filter on AUTHORISED invoices rather than a status.
    Returns None for a blank or unrecognised status."""
    text = (raw or "").strip().lower()
    if not text:
        return None
    if "void" in text:
        return "voided"
    if "delet" in text:
        return "deleted"
    if "draft" in text:
        return "draft"
    if "submit" in text or "awaiting approval" in text \
            or "pending approval" in text:
        return "submitted"
    if "partial" in text:
        return "authorised"
    if "paid" in text or text in ("closed", "complete",
                                  "completed", "settled"):
        return "paid"
    if "authoris" in text or "authoriz" in text \
            or "awaiting payment" in text \
            or text in ("approved", "open", "unpaid", "due",
                        "outstanding", "overdue", "sent"):
        return "authorised"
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
    if field in ("total", "amount_due", "amount_paid"):
        value, err = parse_money(row.get(field))
        if value is not None:
            return money_str(value)
    if field in ("invoice_date", "due_date"):
        parsed = parse_date(row.get(field))
        if parsed is not None:
            return parsed.isoformat()
    if field == "status":
        return canonical_status(row.get(field)) or raw
    return raw


def build_invoices(rows, has_line_columns):
    """Group rows into invoice instances.

    Returns (invoices, excluded_rows). Each invoice is a dict
    with number, rows (its line rows), first_row and a values
    dict of first non-blank invoice-level fields.

    ACCPAY rows are bills, not receivables, and are excluded.
    With line-item columns, rows sharing an invoice number are
    one invoice while their invoice-level fields agree or are
    blank on some rows (exports often fill the total only on
    the first line). A row whose invoice-level fields conflict
    starts a second instance with the same number, which the
    audit flags as a duplicate, because Xero invoice numbers
    are unique per organisation. Without line-item columns
    every row is its own invoice instance.
    """
    excluded = []
    usable = []
    for r in rows:
        inv_type = (r.get("type") or "").strip().lower()
        if inv_type in BILL_TYPES:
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


def audit(rows, opts=None):
    """rows: list of dicts keyed by canonical field, with _row.

    Returns findings. Also stores the grouped invoices and the
    excluded bill rows on opts under _invoices and _excluded
    so summarize() can reuse them.
    """
    if opts is None:
        opts = {}
    opts.setdefault("as_of", date.today())
    opts.setdefault("tolerance", Decimal("0.01"))
    opts.setdefault("stale_days", 30)
    opts.setdefault("concentration_threshold", Decimal("50"))
    opts.setdefault("reference_threshold", Decimal("50"))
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
    # the same number. Xero numbers are unique per
    # organisation, so a repeat means a merged export, a
    # re-import, or a number reused by hand.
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
                "Renumber or delete one copy in Xero. If two "
                "exports were merged, deduplicate on invoice "
                "number before booking.")
            differing = []
            for field in ("contact", "invoice_date", "total",
                          "amount_due", "status"):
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
                    "Xero; a reused number with different "
                    "amounts is how receivables get overstated.")

    for inv in invoices:
        values = inv["values"]
        row = inv["first_row"]
        label = invoice_label(inv["number"], row)
        inv_type = (values.get("type") or "").strip()
        status_raw = values.get("status", "")
        status = canonical_status(status_raw) \
            if opts["has_status_column"] else None
        contact = values.get("contact", "")
        currency = (values.get("currency") or "").strip().upper()
        dead = status in ("voided", "deleted")

        for r in inv["rows"]:
            if r.get("_extra_cells"):
                add("error", "bad_row", r["_row"], label,
                    "Row has %d more cell(s) than the header; an "
                    "unquoted comma has shifted the columns"
                    % r["_extra_cells"],
                    "Quote fields that contain commas, for "
                    "example the contact name, and re-export.")

        if not inv["number"]:
            if status == "draft":
                add("warning", "missing_invoice_number", row,
                    label,
                    "Draft invoice has no invoice number yet",
                    "Some organisations only assign the number "
                    "on authorisation, which is fine, but a "
                    "numberless draft cannot be deduplicated "
                    "or matched later. Authorise it or delete "
                    "it.")
            else:
                add("error", "missing_invoice_number", row,
                    label,
                    "Invoice has no invoice number",
                    "Without the number this invoice cannot be "
                    "matched to a payment or deduplicated; "
                    "re-export with the number column filled.")
        if inv_type and inv_type.lower() not in (
                "accrec", "accounts receivable", "invoice",
                "sales invoice", "receivable"):
            add("warning", "unknown_invoice_type", row, label,
                "Type %r is not ACCREC, so this row was audited "
                "as a sales invoice" % inv_type,
                "Check the export filter. ACCPAY bills are "
                "excluded automatically; anything else may "
                "not belong in a receivables export.")
        if opts["has_contact_column"] and not contact:
            add("error", "missing_contact", row, label,
                "Invoice has no contact",
                "An invoice with no contact cannot be chased "
                "or aged by contact; assign the contact in "
                "Xero before booking the receivable.")

        # Dates.
        invoice_date = None
        if values.get("invoice_date"):
            invoice_date = parse_date(values["invoice_date"])
            if invoice_date is None:
                add("error", "invalid_invoice_date", row, label,
                    "Invoice date %r is not a date this tool can "
                    "read" % values["invoice_date"],
                    "Export ISO dates (2026-12-01) so the "
                    "invoice lands in the right period.")
        elif opts["has_invoice_date_column"]:
            add("warning", "missing_invoice_date", row, label,
                "Invoice has no invoice date",
                "Without a date the invoice drops out of aging "
                "and period summaries; fill the date in Xero.")
        due_date = None
        if values.get("due_date"):
            due_date = parse_date(values["due_date"])
            if due_date is None:
                add("error", "invalid_due_date", row, label,
                    "Due date %r is not a date this tool can read"
                    % values["due_date"],
                    "Export ISO dates (2026-12-31); an "
                    "unreadable due date hides an overdue "
                    "invoice.")
        elif opts["has_due_date_column"] \
                and status in ("authorised", "submitted"):
            add("error" if status == "authorised" else "warning",
                "missing_due_date", row, label,
                "%s invoice has no due date"
                % (status_raw or status),
                "Set the due date so the invoice ages and "
                "reminders fire on time. An authorised "
                "invoice with no due date never shows as "
                "overdue.")
        if due_date is not None and invoice_date is not None \
                and due_date < invoice_date:
            add("error", "due_before_invoice_date", row, label,
                "Due date %s is before the invoice date %s"
                % (due_date.isoformat(),
                   invoice_date.isoformat()),
                "One of the two dates is wrong. A due date "
                "before the invoice date makes the invoice "
                "look overdue the day it is issued.")
        if invoice_date is not None and invoice_date > as_of \
                and not dead:
            add("warning", "future_dated_invoice", row, label,
                "Invoice date %s is after the as-of date %s"
                % (invoice_date.isoformat(), as_of.isoformat()),
                "A future-dated invoice inflates this period. "
                "Confirm it was not dated ahead by mistake, or "
                "leave it in draft until its period.")

        # Fully paid date agreement.
        fully_paid_on = None
        if opts["has_fully_paid_on_column"] \
                and values.get("fully_paid_on"):
            fully_paid_on = parse_date(values["fully_paid_on"])
            if fully_paid_on is None:
                add("error", "invalid_paid_date", row, label,
                    "Fully paid date %r is not a date this tool "
                    "can read" % values["fully_paid_on"],
                    "Export ISO dates (2026-12-31).")
            elif status is not None and status != "paid":
                add("warning", "paid_date_but_not_paid", row,
                    label,
                    "Fully paid date is %s but the status is %s"
                    % (fully_paid_on.isoformat(), status_raw),
                    "Xero sets the fully paid date when the "
                    "last payment lands. One of the two is "
                    "stale; check the payments on the invoice.")
        elif opts["has_fully_paid_on_column"] \
                and status == "paid":
            add("warning", "paid_without_paid_date", row, label,
                "Status is PAID but there is no fully paid date",
                "A paid invoice with no payment date breaks "
                "cashflow reporting by period. Check the "
                "payment was recorded, not just the status "
                "flipped.")

        # Status shape.
        if opts["has_status_column"]:
            if not status_raw:
                add("warning", "missing_status", row, label,
                    "Invoice has no status",
                    "Status decides whether the balance is "
                    "chased. Re-export with the status column "
                    "filled.")
            elif status is None:
                add("warning", "unknown_status", row, label,
                    "Status %r is not a Xero invoice status "
                    "this tool knows" % status_raw,
                    "Check for a renamed or custom status. "
                    "DRAFT, SUBMITTED, AUTHORISED, PAID, "
                    "VOIDED and DELETED are understood.")

        # Money: total, amount due, amount paid.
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
        amount_due, due_err = parse_money(values.get("amount_due"))
        if due_err:
            add("error", "invalid_amount_due", row, label,
                "AmountDue %r is not a plain number (%s)"
                % (values.get("amount_due", ""),
                   due_err.replace("_", " ")),
                "Export raw numbers. A currency symbol and "
                "thousands separators are fine; letters and "
                "comma decimals are not.")
        elif amount_due is None \
                and opts["has_amount_due_column"] and not dead:
            add("warning", "missing_amount_due", row, label,
                "Invoice has no AmountDue",
                "Write 0.00 for a settled invoice. A blank "
                "AmountDue hides whether money is still owed.")
        amount_paid, paid_err = parse_money(
            values.get("amount_paid"))
        if paid_err:
            add("error", "invalid_amount_paid", row, label,
                "AmountPaid %r is not a plain number (%s)"
                % (values.get("amount_paid", ""),
                   paid_err.replace("_", " ")),
                "Export raw numbers with no letters or comma "
                "decimals.")
        subtotal, subtotal_err = parse_money(
            values.get("subtotal"))
        if subtotal_err:
            add("error", "invalid_subtotal", row, label,
                "SubTotal %r is not a plain number (%s)"
                % (values.get("subtotal", ""),
                   subtotal_err.replace("_", " ")),
                "Export raw numbers with no letters or comma "
                "decimals.")
        total_tax, total_tax_err = parse_money(
            values.get("total_tax"))
        if total_tax_err:
            add("error", "invalid_total_tax", row, label,
                "TotalTax %r is not a plain number (%s)"
                % (values.get("total_tax", ""),
                   total_tax_err.replace("_", " ")),
                "Export raw numbers with no letters or comma "
                "decimals.")
        inv["_total"] = total
        inv["_due"] = amount_due
        inv["_paid"] = amount_paid
        inv["_status"] = status
        inv["_contact"] = contact
        inv["_currency"] = currency
        inv["_invoice_date"] = invoice_date
        inv["_due_date"] = due_date
        inv["_reference"] = values.get("reference", "")

        if total is not None and not dead:
            if total < -tol:
                add("error", "negative_total", row, label,
                    "Invoice total is negative: %s. That is a "
                    "credit note wearing an invoice number"
                    % money_str(total),
                    "Book it as a credit note in Xero so sales "
                    "and receivables are not understated, or "
                    "fix the sign if it was typed backwards.")
            elif abs(total) <= tol:
                add("warning", "zero_total", row, label,
                    "Invoice total is zero",
                    "A zero invoice is usually a placeholder, a "
                    "fully discounted sale or a void that was "
                    "never voided. Confirm it should exist.")
        if amount_due is not None and not dead:
            if amount_due < -tol:
                add("error", "negative_amount_due", row, label,
                    "AmountDue is negative: %s, so the contact "
                    "has overpaid or a credit is unapplied"
                    % money_str(amount_due),
                    "Apply the credit or refund the "
                    "overpayment; a negative receivable "
                    "understates what is owed.")
            if total is not None and total > tol \
                    and amount_due - total > tol:
                add("error", "amount_due_exceeds_total", row,
                    label,
                    "AmountDue %s is more than the invoice "
                    "total %s"
                    % (money_str(amount_due), money_str(total)),
                    "More is owed than was invoiced. Check for "
                    "a payment applied to the wrong invoice or "
                    "an edited total.")
        if amount_paid is not None and not dead:
            if amount_paid < -tol:
                add("error", "negative_amount_paid", row, label,
                    "AmountPaid is negative: %s"
                    % money_str(amount_paid),
                    "A negative payment is a refund or a "
                    "reversal. Record it as one so the invoice "
                    "history stays readable.")
            if total is not None and total > tol \
                    and amount_paid - total > tol:
                add("error", "amount_paid_exceeds_total", row,
                    label,
                    "AmountPaid %s is more than the invoice "
                    "total %s"
                    % (money_str(amount_paid),
                       money_str(total)),
                    "Xero keeps an overpayment as its own "
                    "transaction. AmountPaid past the total "
                    "means a payment landed on the wrong "
                    "invoice.")

        # Status against AmountDue and AmountPaid. This is the
        # Xero lifecycle: DRAFT and SUBMITTED are not yet
        # receivables, AUTHORISED is awaiting payment, PAID
        # must owe nothing.
        if amount_due is not None:
            if status == "paid" and amount_due > tol:
                add("error", "paid_with_amount_due", row, label,
                    "Status is PAID but AmountDue is %s"
                    % money_str(amount_due),
                    "Either the payment is short or the status "
                    "was flipped by hand. Chase the balance or "
                    "correct the status before closing the "
                    "period.")
            if status == "authorised" \
                    and abs(amount_due) <= tol:
                add("error", "authorised_zero_amount_due", row,
                    label,
                    "Status is AUTHORISED but AmountDue is "
                    "zero",
                    "The invoice looks settled but still "
                    "counts as awaiting payment. Xero marks "
                    "it PAID when the last payment lands, so "
                    "check the payment was recorded.")
            if status == "submitted" \
                    and abs(amount_due) <= tol:
                add("error", "submitted_zero_amount_due", row,
                    label,
                    "Status is SUBMITTED but AmountDue is zero",
                    "An invoice awaiting approval with "
                    "nothing due is either settled already or "
                    "a zero placeholder. Approve, void or "
                    "delete it so the approval queue stays "
                    "real.")
            if dead and amount_due > tol:
                add("error", status + "_with_amount_due", row,
                    label,
                    "Status is %s but AmountDue is %s"
                    % (status_raw, money_str(amount_due)),
                    "A %s invoice should carry no AmountDue. "
                    "The receivable is overstated until the "
                    "balance is cleared." % status)
        if amount_paid is not None and amount_paid > tol:
            if status in ("draft", "submitted"):
                add("warning", "payment_before_authorised", row,
                    label,
                    "Status is %s but AmountPaid is %s"
                    % (status_raw, money_str(amount_paid)),
                    "Xero only takes payments on AUTHORISED "
                    "invoices. Authorise the invoice so the "
                    "payment has something real to sit "
                    "against, or move the payment.")
            if dead:
                add("warning", status + "_with_amount_paid",
                    row, label,
                    "Status is %s but AmountPaid is %s"
                    % (status_raw, money_str(amount_paid)),
                    "A payment against a %s invoice needs "
                    "refunding or reapplying to a live "
                    "invoice." % status)

        # AmountPaid plus AmountDue must add back to Total.
        if total is not None and amount_due is not None \
                and amount_paid is not None \
                and status not in ("draft", "voided", "deleted") \
                and abs(amount_paid + amount_due - total) > tol:
            add("error", "paid_due_mismatch", row, label,
                "AmountPaid %s plus AmountDue %s is %s, but "
                "the total is %s"
                % (money_str(amount_paid),
                   money_str(amount_due),
                   money_str(amount_paid + amount_due),
                   money_str(total)),
                "A payment, credit or discount is applied "
                "somewhere it does not show. Reconcile the "
                "invoice in Xero before trusting the "
                "balance.")

        # Tax shape: subtotal plus tax is the total, and tax
        # alone can never be larger than the whole invoice.
        if subtotal is not None and total_tax is not None \
                and total is not None and not dead \
                and abs(subtotal + total_tax - total) > tol:
            add("error", "subtotal_tax_mismatch", row, label,
                "SubTotal %s plus TotalTax %s is %s, but the "
                "total is %s"
                % (money_str(subtotal), money_str(total_tax),
                   money_str(subtotal + total_tax),
                   money_str(total)),
                "The tax was edited after the lines were "
                "priced, or the export mixed tax-inclusive "
                "and tax-exclusive figures. Fix the lines "
                "in Xero, not just the total.")
        line_tax_total = None
        if opts["has_tax_amount_column"]:
            seen_tax = []
            tax_bad_row = None
            for r in inv["rows"]:
                value, err = parse_money(r.get("tax_amount"))
                if err:
                    tax_bad_row = r
                    break
                if value is not None:
                    seen_tax.append(value)
            if tax_bad_row is not None:
                add("error", "invalid_tax_amount",
                    tax_bad_row["_row"], label,
                    "TaxAmount %r is not a plain number"
                    % (tax_bad_row.get("tax_amount") or "")
                    .strip(),
                    "Export raw numbers with no letters or "
                    "comma decimals.")
            elif seen_tax:
                line_tax_total = sum(seen_tax, Decimal(0))
        inv["_line_tax"] = line_tax_total
        inv["_total_tax"] = total_tax
        inv["_subtotal"] = subtotal
        tax_figure = total_tax if total_tax is not None \
            else line_tax_total
        if tax_figure is not None and total is not None \
                and total >= 0 and not dead \
                and tax_figure - total > tol:
            add("error", "tax_exceeds_total", row, label,
                "Tax %s is more than the invoice total %s"
                % (money_str(tax_figure), money_str(total)),
                "Tax is part of the total, never larger than "
                "it. The tax rate or the line amounts are "
                "wrong; check the tax type on each line.")

        # Currency.
        if opts["has_currency_column"] and not dead:
            if not currency:
                add("warning", "missing_currency", row, label,
                    "Invoice has no currency code",
                    "Amounts without a currency cannot be "
                    "added to the receivable total safely.")
            elif not CURRENCY_RE.match(currency):
                add("warning", "invalid_currency", row, label,
                    "CurrencyCode %r is not a three letter code"
                    % values.get("currency", ""),
                    "Use the ISO code Xero writes, for example "
                    "NZD, AUD or USD.")
            elif expected_currency \
                    and currency != expected_currency:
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
                    "receivable. Report this invoice in its "
                    "own currency or convert it at a stated "
                    "rate.")

        # Overdue: only AUTHORISED invoices are awaiting
        # payment, so only they can be overdue. Draft and
        # submitted invoices are a pipeline problem instead.
        owing = status == "authorised" \
            and amount_due is not None and amount_due > tol
        if owing and due_date is not None and due_date < as_of:
            days = (as_of - due_date).days
            add("warning", "overdue_invoice", row, label,
                "AmountDue %s was due %s, %d day(s) before %s "
                "(aging bucket %s)"
                % (money_str(amount_due),
                   due_date.isoformat(), days,
                   as_of.isoformat(), aging_bucket(days)),
                "Chase it now while the work is fresh; older "
                "buckets collect worse. Confirm the contact "
                "received the invoice first.")
        if status in ("draft", "submitted") \
                and invoice_date is not None:
            age = (as_of - invoice_date).days
            if age > opts["stale_days"]:
                add("warning", "stale_" + status, row, label,
                    "%s invoice dated %s is still unapproved "
                    "%d day(s) later, past the %d day stale "
                    "threshold"
                    % (status_raw or status.upper(),
                       invoice_date.isoformat(), age,
                       opts["stale_days"]),
                    "A stale draft is revenue nobody has "
                    "billed and a stale submission is an "
                    "approval nobody gave. Authorise, send "
                    "or delete it.")

        # Line items.
        if has_line_columns and not dead:
            _audit_lines(inv, opts, add)

    # Contact concentration of the open (AUTHORISED) balance.
    open_by_contact = defaultdict(Decimal)
    first_row_by_contact = {}
    total_open_all = Decimal(0)
    for inv in invoices:
        if inv.get("_status") != "authorised":
            continue
        if primary and inv.get("_currency") \
                and inv["_currency"] != primary:
            continue
        balance = inv.get("_due")
        contact = inv.get("_contact") or ""
        if balance is None or balance <= tol:
            continue
        total_open_all += balance
        if not contact:
            continue
        open_by_contact[contact] += balance
        first_row_by_contact.setdefault(contact,
                                        inv["first_row"])
    opts["_open_by_contact"] = dict(open_by_contact)
    if len(open_by_contact) >= 3 and total_open_all > tol:
        top_contact, top_amount = max(
            open_by_contact.items(), key=lambda kv: kv[1])
        share = (top_amount * 100) / total_open_all
        if share > opts["concentration_threshold"]:
            add("warning", "contact_concentration",
                first_row_by_contact[top_contact], top_contact,
                "Contact %s owes %s of the %s open balance, "
                "%s percent, above the %s percent threshold"
                % (top_contact, money_str(top_amount),
                   money_str(total_open_all),
                   format(share.quantize(Decimal("0.1")), "f"),
                   format(opts["concentration_threshold"],
                          "f")),
                "One contact carrying the receivable is a "
                "cash-flow risk. Tighten their terms or "
                "collect a deposit before the next invoice.")

    # Missing references across the file. The reference is
    # what the contact quotes when paying, so a file where
    # most invoices lack one reconciles slowly.
    if opts["has_reference_column"]:
        eligible = [inv for inv in invoices
                    if inv.get("_status") not in (
                        "voided", "deleted")]
        missing_ref = [inv for inv in eligible
                       if not inv.get("_reference")]
        opts["_reference_eligible"] = len(eligible)
        opts["_reference_missing"] = len(missing_ref)
        if len(eligible) >= 4 and missing_ref:
            share = (Decimal(len(missing_ref)) * 100) \
                / Decimal(len(eligible))
            if share > opts["reference_threshold"]:
                add("warning", "missing_reference_share",
                    missing_ref[0]["first_row"],
                    invoice_label(missing_ref[0]["number"],
                                  missing_ref[0]["first_row"]),
                    "%d of %d invoices (%s percent) have no "
                    "reference, above the %s percent threshold"
                    % (len(missing_ref), len(eligible),
                       format(share.quantize(Decimal("0.1")),
                              "f"),
                       format(opts["reference_threshold"],
                              "f")),
                    "The reference is what contacts quote "
                    "when paying, usually their purchase "
                    "order. Fill it in Xero so payments "
                    "match first time.")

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
        description = (r.get("description") or "").strip()
        item_code = (r.get("item_code") or "").strip()
        name = description or item_code
        qty, qty_err = parse_quantity(r.get("quantity"))
        unit, unit_err = parse_money(r.get("unit_amount"))
        amount, amount_err = parse_money(r.get("line_amount"))
        discount, discount_err = parse_quantity(
            r.get("discount_rate"))
        if qty_err:
            add("error", "invalid_quantity", row, label,
                "Quantity %r is not a plain number (%s)"
                % ((r.get("quantity") or "").strip(),
                   qty_err.replace("_", " ")),
                "Export raw numbers with no units or comma "
                "decimals in the quantity column.")
        if unit_err:
            add("error", "invalid_unit_amount", row, label,
                "UnitAmount %r is not a plain number (%s)"
                % ((r.get("unit_amount") or "").strip(),
                   unit_err.replace("_", " ")),
                "Export raw numbers. A currency symbol and "
                "thousands separators are fine.")
        if amount_err:
            add("error", "invalid_line_amount", row, label,
                "LineAmount %r is not a plain number (%s)"
                % ((r.get("line_amount") or "").strip(),
                   amount_err.replace("_", " ")),
                "Export raw numbers. A currency symbol and "
                "thousands separators are fine.")
        if discount_err:
            add("error", "invalid_discount_rate", row, label,
                "DiscountRate %r is not a plain number (%s)"
                % ((r.get("discount_rate") or "").strip(),
                   discount_err.replace("_", " ")),
                "Export the discount as a plain percent, "
                "for example 10 for ten percent.")
        if discount is not None and (discount < 0
                                     or discount > 100):
            add("warning", "discount_out_of_range", row, label,
                "DiscountRate is %s percent"
                % format(discount.normalize(), "f"),
                "A discount outside 0 to 100 percent is a "
                "typing error or a credit in disguise. Fix "
                "the line in Xero.")
        if qty is not None and qty < 0:
            add("warning", "negative_quantity", row, label,
                "Line quantity is negative: %s"
                % format(qty.normalize(), "f"),
                "A negative quantity is a return or a credit "
                "line. Confirm it is not a typed sign error.")
        if qty is not None and qty == 0 and name:
            add("warning", "zero_quantity", row, label,
                "Line for %r has zero quantity" % name,
                "A zero quantity line bills nothing. Remove "
                "it or fix the quantity before sending.")
        if unit is not None and unit < 0:
            add("warning", "negative_unit_amount", row, label,
                "Line UnitAmount is negative: %s"
                % money_str(unit),
                "Discounts belong in DiscountRate, not a "
                "negative unit amount, so sales by account "
                "stays readable.")
        if amount is not None and not name \
                and (opts["has_description_column"]
                     or opts["has_item_code_column"]):
            add("warning", "missing_description", row, label,
                "Line amount %s has no description or item "
                "code" % money_str(amount),
                "Unnamed lines confuse contacts and cannot "
                "be reported. Describe what was sold.")
        if opts["has_account_code_column"] \
                and inv.get("_status") in ("authorised", "paid") \
                and not (r.get("account_code") or "").strip() \
                and (amount is not None or name):
            add("warning", "missing_account_code", row, label,
                "Line %r has no account code"
                % (name or "(unnamed)"),
                "Xero posts each line to an account code. A "
                "blank code lands the sale in the wrong "
                "account or blocks the import back.")
        expected_line = None
        if qty is not None and unit is not None:
            expected_line = qty * unit
            if discount is not None:
                expected_line = expected_line \
                    * (Decimal(100) - discount) / Decimal(100)
        if expected_line is not None and amount is not None \
                and abs(amount - expected_line) > tol:
            add("error", "line_amount_mismatch", row, label,
                "LineAmount %s does not equal quantity %s "
                "times UnitAmount %s%s (expected %s)"
                % (money_str(amount),
                   format(qty.normalize(), "f"),
                   money_str(unit),
                   " less %s percent discount"
                   % format(discount.normalize(), "f")
                   if discount else "",
                   money_str(expected_line)),
                "One of the numbers was edited after the "
                "line was priced. Fix the line in Xero, not "
                "just the total.")
        line_value = amount if amount is not None \
            else expected_line
        if line_value is not None:
            line_total += line_value
            computable += 1
        elif name or qty is not None or unit is not None:
            incomplete += 1
            add("warning", "incomplete_line", row, label,
                "Line %r has no LineAmount and cannot be "
                "priced from quantity and UnitAmount"
                % (name or "(unnamed)"),
                "Fill the LineAmount, or both quantity and "
                "UnitAmount, so the line can be checked "
                "against the invoice total.")
        key = (name.lower(),
               format(qty.normalize(), "f") if qty is not None
               else "",
               money_str(unit) if unit is not None else "",
               money_str(amount) if amount is not None else "")
        if name and key in seen_lines:
            add("warning", "duplicate_line_item", row, label,
                "Line %r repeats the line on row %d exactly "
                "(same quantity, UnitAmount and LineAmount)"
                % (name, seen_lines[key]),
                "Identical lines can be legitimate, but this "
                "is also how a line gets billed twice. "
                "Confirm both lines were delivered.")
        elif name:
            seen_lines[key] = row

    total = inv.get("_total")
    if total is None or computable == 0 or incomplete:
        return
    # Xero LineAmount is tax-exclusive: lines sum to SubTotal,
    # and SubTotal plus tax is Total. Prefer the invoice-level
    # TotalTax when the export carries it, else the sum of the
    # per-line TaxAmount values.
    tax = inv.get("_total_tax")
    if tax is None:
        tax = inv.get("_line_tax")
    if tax is None:
        tax = Decimal(0)
    expected = line_total + tax
    if abs(total - expected) > tol:
        parts = "line items sum to %s" % money_str(line_total)
        if tax:
            parts += " plus tax %s" % money_str(tax)
        add("error", "line_total_mismatch", inv["first_row"],
            label,
            "Invoice total %s does not match its lines: %s, "
            "expected %s (off by %s)"
            % (money_str(total), parts, money_str(expected),
               money_str(total - expected)),
            "A line was added, removed or repriced after the "
            "total was set, or tax is missing from the "
            "export. The contact was billed the total, so "
            "fix the lines to match reality.")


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

    # Only AUTHORISED and PAID invoices are booked sales in
    # Xero. Draft and submitted totals are pipeline, reported
    # separately, and only AUTHORISED AmountDue is receivable.
    total_invoiced = sum(
        (inv["_total"] for inv in invoices
         if inv.get("_total") is not None and in_primary(inv)
         and inv.get("_status") in ("authorised", "paid")),
        Decimal(0))
    draft_total = sum(
        (inv["_total"] for inv in invoices
         if inv.get("_total") is not None and in_primary(inv)
         and inv.get("_status") == "draft"),
        Decimal(0))
    submitted_total = sum(
        (inv["_total"] for inv in invoices
         if inv.get("_total") is not None and in_primary(inv)
         and inv.get("_status") == "submitted"),
        Decimal(0))
    open_invoices = [inv for inv in invoices
                     if inv.get("_status") == "authorised"
                     and inv.get("_due") is not None
                     and inv["_due"] > tol and in_primary(inv)]
    total_open = sum((inv["_due"] for inv in open_invoices),
                     Decimal(0))
    overdue = [inv for inv in open_invoices
               if inv.get("_due_date") is not None
               and inv["_due_date"] < as_of]
    overdue_total = sum((inv["_due"] for inv in overdue),
                        Decimal(0))
    overdue_share = (overdue_total * 100 / total_open) \
        if total_open > tol else Decimal(0)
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
        buckets[name]["amount"] += inv["_due"]
    aging = {name: {"invoices": data["invoices"],
                    "amount": money_str(data["amount"])}
             for name, data in buckets.items()}

    open_by_contact = opts.get("_open_by_contact", {})
    top_contacts = []
    for contact, amount in sorted(
            open_by_contact.items(),
            key=lambda kv: (-kv[1], kv[0]))[:5]:
        share = (amount * 100 / total_open) if total_open > tol \
            else Decimal(0)
        top_contacts.append({
            "contact": contact,
            "open_balance": money_str(amount),
            "share_percent": format(
                share.quantize(Decimal("0.1")), "f"),
        })

    by_month = defaultdict(list)
    for inv in invoices:
        if inv.get("_invoice_date") is not None \
                and in_primary(inv) \
                and inv.get("_status") in ("authorised",
                                           "paid"):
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
                (m["_due"] for m in members
                 if m.get("_due") is not None
                 and m["_due"] > tol
                 and m.get("_status") == "authorised"),
                Decimal(0))),
        })

    reference_eligible = opts.get("_reference_eligible", 0)
    reference_missing = opts.get("_reference_missing", 0)
    reference_share = (Decimal(reference_missing) * 100
                       / Decimal(reference_eligible)) \
        if reference_eligible else Decimal(0)

    by_code = Counter(f.code for f in findings)
    return {
        "rows": len(rows),
        "invoices": len(invoices),
        "excluded_bill_rows": len(excluded),
        "errors": len(errors), "warnings": len(warnings),
        "health_score": health,
        "as_of": as_of.isoformat(),
        "primary_currency": primary,
        "currencies": dict(currencies.most_common()),
        "statuses": dict(statuses.most_common()),
        "total_invoiced": money_str(total_invoiced),
        "draft_total": money_str(draft_total),
        "submitted_total": money_str(submitted_total),
        "total_open_balance": money_str(total_open),
        "overdue_invoices": len(overdue),
        "overdue_total": money_str(overdue_total),
        "overdue_share_percent": format(
            overdue_share.quantize(Decimal("0.1")), "f"),
        "aging": aging,
        "top_contacts_open": top_contacts,
        "per_month": per_month,
        "reference_eligible": reference_eligible,
        "reference_missing": reference_missing,
        "reference_missing_share_percent": format(
            reference_share.quantize(Decimal("0.1")), "f"),
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts):
    lines = []
    lines.append("xero-invoice-doctor %s" % VERSION)
    lines.append("Rows: %d  Invoices: %d"
                 % (summary["rows"], summary["invoices"]))
    if summary["excluded_bill_rows"]:
        lines.append("Excluded ACCPAY bill rows: %d"
                     % summary["excluded_bill_rows"])
    lines.append("Health score: %d/100" % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append("As of: %s" % summary["as_of"])
    if summary["statuses"]:
        lines.append("By status: %s" % ", ".join(
            "%s %d" % (name, count)
            for name, count in summary["statuses"].items()))
    lines.append("")
    cur = summary["primary_currency"] or "(none)"
    lines.append("Primary currency: %s" % cur)
    lines.append("Total invoiced (authorised and paid): %s  "
                 "Open balance: %s  Overdue: %d invoice(s), "
                 "%s (%s percent of open)"
                 % (summary["total_invoiced"],
                    summary["total_open_balance"],
                    summary["overdue_invoices"],
                    summary["overdue_total"],
                    summary["overdue_share_percent"]))
    if summary["draft_total"] != "0.00" \
            or summary["submitted_total"] != "0.00":
        lines.append("Pipeline not yet receivable: draft %s, "
                     "submitted %s"
                     % (summary["draft_total"],
                        summary["submitted_total"]))
    lines.append("Aging of open balance (%s):" % cur)
    for name in ("current", "1-30", "31-60", "61-90", "90+",
                 "no due date"):
        data = summary["aging"][name]
        lines.append("  %-12s %d invoice(s)  %s"
                     % (name, data["invoices"], data["amount"]))
    if summary["top_contacts_open"]:
        lines.append("Top contacts by open balance:")
        for entry in summary["top_contacts_open"]:
            lines.append("  %s  %s  (%s percent)"
                         % (entry["contact"],
                            entry["open_balance"],
                            entry["share_percent"]))
    if summary["reference_eligible"]:
        lines.append("Missing reference: %d of %d invoices "
                     "(%s percent)"
                     % (summary["reference_missing"],
                        summary["reference_eligible"],
                        summary[
                            "reference_missing_share_percent"]))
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
    missing = []
    if "invoice_no" not in col_for:
        missing.append("invoice number")
    if "total" not in col_for and "line_amount" not in col_for:
        missing.append("total")
    if missing:
        raise UsageError(
            "missing required column(s): %s. This does not look "
            "like a Xero invoices export."
            % ", ".join(missing))
    rows = []
    for idx, cells in enumerate(reader, start=2):
        if not any(c.strip() for c in cells):
            continue
        # Report exports can append a totals row.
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
        prog="xero-invoice-doctor",
        description="Audit a Xero invoices CSV export "
                    "offline: duplicate numbers, PAID "
                    "invoices with an AmountDue, AUTHORISED "
                    "invoices with nothing due, AmountPaid "
                    "plus AmountDue not matching Total, "
                    "overdue aging, stale drafts, voided "
                    "balances and currency mixing.")
    p.add_argument("csv_file",
                   help="Xero invoices CSV export path")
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
                   default=30, metavar="DAYS",
                   help="flag DRAFT and SUBMITTED invoices "
                        "older than this many days (default 30)")
    p.add_argument("--concentration-threshold",
                   type=_percent_arg, default=Decimal("50"),
                   metavar="PERCENT",
                   help="flag one contact owing more than this "
                        "percent of the open balance (default "
                        "50)")
    p.add_argument("--reference-threshold",
                   type=_percent_arg, default=Decimal("50"),
                   metavar="PERCENT",
                   help="flag the file when more than this "
                        "percent of invoices have no reference "
                        "(default 50)")
    p.add_argument("--currency",
                   help="expected currency, for example NZD; "
                        "invoices in another currency are "
                        "errors")
    p.add_argument("--verbose", action="store_true",
                   help="show every finding, not just examples")
    p.add_argument("--max-examples", type=_non_negative_int,
                   default=3)
    p.add_argument("--out", help="write the report to this file")
    p.add_argument("--version", action="version",
                   version="xero-invoice-doctor " + VERSION)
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
        "reference_threshold": args.reference_threshold,
        "currency": args.currency,
    }
    for field in FIELD_HEADERS:
        opts["has_" + field + "_column"] = field in col_for
    findings = audit(rows, opts)
    summary = summarize(rows, findings, opts)
    if fmt == "json":
        report = json.dumps(
            {"tool": "xero-invoice-doctor",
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
