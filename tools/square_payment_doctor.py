"""Square transactions CSV audit CLI.

Reads a Square transactions export (date, time, time
zone, category, item, quantity, gross sales, discounts,
net sales, tax, tip, total collected, source, card
brand, fees, net total, location, dining option,
payment id, and, in reconciliation variants,
transaction id, event type, deposit id, and deposit
date) and audits it for the contradictions sellers and
bookkeepers find when the bank deposit refuses to match
the sales report: net sales that do not follow from
gross sales plus discounts, a total collected that is
not net sales plus tax plus tip, a net total that is
not total collected plus fees, fees written positive on
a sale, an effective fee rate far from the rest of the
file, duplicate payment ids and exact duplicate rows
from overlapping exports, refunds that match no sale in
the file, negative gross on a row not marked as a
refund, zero or negative quantities, a deposit date
before the transaction date, missing locations, mixed
time zones shifting the day boundary, dates far outside
the export range, tip and tax oddities, and cash rows
carrying card fees next to card rows carrying none.

Square shows the transactions as recorded. This tool
audits the file itself, locally, with no account, no
API token, and no network, which matters when the file
carries every sale, tip, and location the business took
in a period.

Money math, as Square writes it: discounts and fees are
negative. Net Sales equals Gross Sales plus Discounts.
Total Collected equals Net Sales plus Tax plus Tip.
Net Total equals Total Collected plus Fees. A refund
row runs the same equations with negative amounts and
a positive fee credit. Money cells may arrive as text
with currency symbols and thousands separators inside
them, which is why spreadsheet sums over this file so
often return zero; those forms parse here.

Money is Decimal end to end, never float, so a one cent
difference is a real cent and not rounding noise. Each
problem is a finding with a subject (a payment id, a
location, or a row number), a check code, a severity
(error or warning), and a message. Errors are rows that
are wrong or money that does not add up; warnings are
patterns worth investigating, several of which have
innocent explanations in a neighbouring export period.
By default the run exits 1 when any error is found;
--strict also fails on warnings, and --fail-on never
makes the run report only.

A bad row is reported as a finding and the row is still
audited on the fields that did parse, so one bad row
never crashes the run.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 square_payment_doctor.py transactions.csv
    python3 square_payment_doctor.py transactions.csv --json --check
    python3 square_payment_doctor.py transactions.csv --as-of 2026-12-23 --tolerance 0.05
    cat transactions.csv | python3 square_payment_doctor.py -
"""

import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

__version__ = "1.0.0"
VERSION = __version__

DEFAULT_TOLERANCE = Decimal("0.01")
DEFAULT_FEE_RATE_TOLERANCE = Decimal("0.02")
DEFAULT_TIP_RATE_MAX = Decimal("0.50")
DEFAULT_OUTLIER_DAYS = 92
DEFAULT_MAX_EXAMPLES = 5

CENT = Decimal("0.01")
ZERO = Decimal("0")

TIMESTAMP_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M",
    "%m/%d/%Y %I:%M:%S %p",
    "%m/%d/%Y %I:%M %p",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%d %b %Y %H:%M",
    "%d %b %Y",
    "%b %d %Y %H:%M",
    "%b %d %Y",
    "%d %B %Y %H:%M",
    "%B %d %Y %H:%M",
    "%d-%b-%Y",
    "%Y/%m/%d",
)

TIME_FORMATS = (
    "%H:%M:%S", "%H:%M", "%I:%M:%S %p", "%I:%M %p",
    "%I:%M:%S%p", "%I:%M%p",
)

# Canonical field -> accepted header spellings. Headers
# are matched case-insensitively after underscores,
# hyphens, parentheses, and repeated spaces are folded,
# so "Gross Sales", "gross_sales", and "Gross sales"
# all match. Square column sets vary by country and
# product, and the reconciliation variant adds
# transaction id, event type, deposit id, and deposit
# date, so the alias lists cover both shapes.
FIELD_HEADERS = {
    "date": ("date", "transaction date", "payment date",
             "sale date"),
    "time": ("time", "transaction time", "payment time"),
    "time_zone": ("time zone", "timezone", "tz"),
    "category": ("category", "item category"),
    "item": ("item", "item name", "description",
             "product", "product name"),
    "qty": ("qty", "quantity", "item qty",
            "item quantity"),
    "gross_sales": ("gross sales", "gross", "gross amount",
                    "gross sale"),
    "discounts": ("discounts", "discount",
                  "discount amount"),
    "net_sales": ("net sales", "net sale"),
    "tax": ("tax", "taxes", "sales tax", "tax amount"),
    "tip": ("tip", "tips", "gratuity", "tip amount"),
    "total_collected": ("total collected", "total",
                        "amount collected", "collected"),
    "source": ("source", "payment source",
               "tender", "tender type", "payment method"),
    "card_brand": ("card brand", "card", "brand",
                   "card type"),
    "fees": ("fees", "fee", "processing fees",
             "processing fee", "square fees"),
    "net_total": ("net total", "net amount", "net",
                  "deposit amount"),
    "location": ("location", "location name", "store",
                 "store name"),
    "dining_option": ("dining option", "dining"),
    "payment_id": ("payment id", "paymentid"),
    "transaction_id": ("transaction id", "transactionid",
                       "txn id", "id"),
    "event_type": ("event type", "type",
                   "transaction type", "event"),
    "deposit_id": ("deposit id", "depositid",
                   "payout id", "batch id"),
    "deposit_date": ("deposit date", "payout date",
                     "settlement date"),
    "currency": ("currency", "currency code"),
}

# Columns a full audit wants. A missing one is a
# warning naming the aliases tried, and the checks that
# need it switch off instead of flagging every row.
REQUIRED_FIELDS = (
    "date", "gross_sales", "net_sales",
    "total_collected", "fees", "net_total",
)

MONEY_FIELDS = (
    "gross_sales", "discounts", "net_sales", "tax",
    "tip", "total_collected", "fees", "net_total",
)

MONEY_LABELS = {
    "gross_sales": "gross sales",
    "discounts": "discounts",
    "net_sales": "net sales",
    "tax": "tax",
    "tip": "tip",
    "total_collected": "total collected",
    "fees": "fees",
    "net_total": "net total",
}


class Finding:
    """One audit finding.

    subject is a payment id, a location, or a row label
    when nothing better is recorded; code is the check
    code, for example "net-total-mismatch". line is the
    source line number when the finding belongs to one
    row.
    """

    def __init__(self, subject, code, severity, message,
                 line=None):
        self.subject = subject
        self.code = code
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"subject": self.subject, "code": self.code,
                "severity": self.severity,
                "message": self.message, "line": self.line}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.code, self.subject,
                                   self.message)


def parse_timestamp(text):
    """Parse a timestamp string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a
    trailing Z is handled), Square's US form (month
    first slash dates), a trailing zone abbreviation
    such as CST, plus a few common export formats. A
    naive timestamp is read as UTC; the time zone column
    is not applied, because day level checks do not
    need it. Returns None for an empty string or a
    value that matches no known format, so callers can
    report it instead of crashing.
    """
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    candidate = text
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    candidate = re.sub(
        r"\s+(UTC|GMT|PST|PDT|EST|EDT|CST|CDT|MST|MDT)$",
        "", candidate, flags=re.IGNORECASE)
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in TIMESTAMP_FORMATS:
            try:
                parsed = datetime.strptime(candidate, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_date_time(date_text, time_text):
    """Combine the date and time columns.

    The date column may already carry a full timestamp.
    When it is a bare date and the time column parses,
    the two are combined; an unreadable time on a
    readable date keeps the date at midnight rather than
    losing the row. Returns (datetime or None, ok) where
    ok is False only when a non-empty date is unreadable.
    """
    date_text = (date_text or "").strip()
    time_text = (time_text or "").strip()
    if not date_text:
        return None, True
    parsed = parse_timestamp(date_text)
    if parsed is None and time_text:
        parsed = parse_timestamp(date_text + " " + time_text)
    if parsed is None:
        return None, False
    if time_text and parsed.hour == 0 and parsed.minute == 0 \
            and parsed.second == 0:
        for fmt in TIME_FORMATS:
            try:
                clock = datetime.strptime(time_text, fmt)
            except ValueError:
                continue
            parsed = parsed.replace(hour=clock.hour,
                                    minute=clock.minute,
                                    second=clock.second)
            break
    return parsed, True


def parse_money(text):
    """Parse a money field, returning (Decimal, is_valid).

    An empty field returns (None, True): no amount was
    recorded. Accepted forms: plain numbers, thousands
    commas, a leading or trailing currency symbol or
    code (the text form Square money cells so often
    arrive in), a trailing minus, accounting
    parentheses for negatives, and the European decimal
    comma form (1.234,56 or 12,34) that semicolon
    locale exports produce. NaN and Infinity are
    invalid. The value is a Decimal, so cents stay
    exact.
    """
    if text is None:
        return None, True
    cleaned = text.strip()
    if not cleaned:
        return None, True
    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        cleaned = cleaned[1:-1].strip()
    if cleaned.endswith("-"):
        negative = True
        cleaned = cleaned[:-1].strip()
    cleaned = re.sub(
        r"^([+-]?)(USD|EUR|GBP|CAD|AUD|JPY|CHF|[$£€¥])\s*",
        r"\1", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\s*(USD|EUR|GBP|CAD|AUD|JPY|CHF|[$£€¥])$",
        "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace(" ", "").replace("\u00a0", "")
    if re.fullmatch(r"[+-]?\d{1,3}(\.\d{3})+,\d+", cleaned):
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"[+-]?\d+,\d{1,2}", cleaned):
        cleaned = cleaned.replace(",", ".")
    else:
        cleaned = cleaned.replace(",", "")
    if cleaned in ("", "-", "+"):
        return None, False
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None, False
    if not value.is_finite():
        return None, False
    if negative:
        value = -abs(value)
    return value, True


def parse_qty(text):
    """Parse a quantity field, returning (Decimal, is_valid)."""
    if text is None or not text.strip():
        return None, True
    cleaned = text.strip().replace(",", "")
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None, False
    if not value.is_finite():
        return None, False
    return value, True


def normalize_header(name):
    """Normalize a header cell for alias matching."""
    cleaned = name.strip().lower().lstrip("\ufeff")
    cleaned = cleaned.replace("_", " ").replace("-", " ")
    cleaned = cleaned.replace("(", " ").replace(")", " ")
    return " ".join(cleaned.split())


def normalize_label(text):
    """Lowercase, fold separators to spaces, collapse runs."""
    if text is None:
        return ""
    cleaned = text.strip().lower()
    cleaned = cleaned.replace("_", " ").replace("-", " ")
    return " ".join(cleaned.split())


def money_text(value):
    """Format a Decimal as a fixed two place string."""
    if value is None:
        return "-"
    return format(value.quantize(CENT), "f")


def default_opts():
    """Return the default audit options."""
    return {
        "tolerance": DEFAULT_TOLERANCE,
        "fee_rate_tolerance": DEFAULT_FEE_RATE_TOLERANCE,
        "tip_rate_max": DEFAULT_TIP_RATE_MAX,
        "outlier_days": DEFAULT_OUTLIER_DAYS,
        "max_examples": DEFAULT_MAX_EXAMPLES,
        "verbose": False,
    }


def _label(row):
    """Event type plus category as one normalized label."""
    return normalize_label(
        (row.get("event_type") or "") + " "
        + (row.get("category") or ""))


def is_refund(row):
    """Return True for a refund row by event type or category."""
    return "refund" in _label(row)


def is_sale(row):
    """Return True for a positive gross row not marked refund."""
    gross = row.get("gross_sales")
    return gross is not None and gross > ZERO \
        and not is_refund(row)


def is_cash(row):
    """Return True when the source reads as cash."""
    return "cash" in normalize_label(row.get("source"))


def is_card(row):
    """Return True for a card row by source or card brand."""
    if is_cash(row):
        return False
    source = normalize_label(row.get("source"))
    brand = normalize_label(row.get("card_brand"))
    if "card" in source or "tap" in source \
            or "swipe" in source or "chip" in source:
        return True
    return bool(brand) and brand not in ("cash", "none")


def fee_cost(row):
    """Return the fee as a cost: positive means money kept.

    On a sale Square writes fees negative, so the cost
    is the absolute value. On a refund the signed fee is
    normally a credit back, so a positive fee is a
    negative cost.
    """
    fee = row.get("fees")
    if fee is None:
        return None
    if is_refund(row):
        return -fee
    return abs(fee)


def detect_delimiter(header_line):
    """Pick the delimiter a header line is using.

    Square delivers comma separated files, but sellers
    open them in a spreadsheet and save tab or semicolon
    copies, and some locales save semicolons. The
    delimiter that appears most in the header wins; ties
    go to comma, then tab.
    """
    counts = {delim: header_line.count(delim)
              for delim in (",", "\t", ";", "|")}
    best = max((",", "\t", ";", "|"),
               key=lambda delim: counts[delim])
    if counts[best] == 0:
        return ","
    return best


def parse_transactions_text(text, as_of):
    """Parse transactions text and return (rows, findings)."""
    stripped = text.lstrip("\ufeff")
    lines = stripped.splitlines()
    first_line = lines[0] if lines else ""
    reader = csv.reader(io.StringIO(stripped),
                        delimiter=detect_delimiter(first_line))
    return _parse_reader(reader, "<text>", as_of)


def parse_transactions(path, as_of):
    """Parse a Square transactions export file.

    Returns (rows, findings): one record per data row
    and parse findings. Rows with the wrong number of
    fields are reported and skipped, never a crash. A
    UTF-8 BOM header is handled, the delimiter is
    auto-detected, extra columns are ignored, and the
    path "-" reads stdin.
    """
    if path == "-":
        text = sys.stdin.read()
        lines = text.splitlines()
        reader = csv.reader(
            io.StringIO(text),
            delimiter=detect_delimiter(
                lines[0] if lines else ""))
        return _parse_reader(reader, "stdin", as_of)
    try:
        with open(path, newline="", encoding="utf-8-sig") as handle:
            text = handle.read()
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    lines = text.splitlines()
    first_line = lines[0] if lines else ""
    reader = csv.reader(io.StringIO(text),
                        delimiter=detect_delimiter(first_line))
    return _parse_reader(reader, path, as_of)


def _parse_reader(reader, source, as_of):
    """Parse rows from a csv reader into transaction rows."""
    findings = []
    rows = []
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("%s is empty, no header row found" % source)
    except csv.Error as exc:
        raise ValueError(
            "%s is not a readable transactions file: %s"
            % (source, exc))
    normalized = [normalize_header(name) for name in header]
    columns = {}
    for field, spellings in FIELD_HEADERS.items():
        for spelling in spellings:
            if spelling in normalized:
                columns[field] = normalized.index(spelling)
                break
    if "gross_sales" not in columns or not (
            "net_sales" in columns
            or "total_collected" in columns
            or "net_total" in columns
            or "payment_id" in columns
            or "date" in columns):
        raise ValueError(
            "%s has no gross sales column with a net "
            "sales, total collected, net total, payment "
            "id, or date column (header is: %s)"
            % (source, ", ".join(name.strip() for name in header)))
    for field in REQUIRED_FIELDS:
        if field not in columns:
            findings.append(Finding(
                "file", "missing-column", "warning",
                "no %s column found (aliases tried: %s), "
                "so the checks that need it are off"
                % (MONEY_LABELS.get(field, field),
                   ", ".join(FIELD_HEADERS[field]))))
    if "payment_id" not in columns \
            and "transaction_id" not in columns:
        findings.append(Finding(
            "file", "missing-column", "warning",
            "no payment id or transaction id column found "
            "(aliases tried: %s), so duplicate id checks "
            "are off"
            % ", ".join(FIELD_HEADERS["payment_id"]
                        + FIELD_HEADERS["transaction_id"])))

    def cell(row, field):
        index = columns.get(field)
        if index is None:
            return ""
        return row[index].strip()

    for line_number, row in enumerate(reader, start=2):
        if not row or all(not value.strip() for value in row):
            continue
        if len(row) != len(header):
            findings.append(Finding(
                "row %d" % line_number, "malformed-row",
                "error",
                "row has %d cells but the header has %d, so "
                "the columns have shifted and the row was "
                "skipped" % (len(row), len(header)),
                line=line_number))
            continue

        when, date_ok = parse_date_time(cell(row, "date"),
                                        cell(row, "time"))
        deposit_when, deposit_ok = parse_date_time(
            cell(row, "deposit_date"), "")
        record = {
            "line": line_number,
            "date_raw": cell(row, "date"),
            "time_raw": cell(row, "time"),
            "time_zone": cell(row, "time_zone"),
            "when": when,
            "date_ok": date_ok,
            "category": cell(row, "category"),
            "item": cell(row, "item"),
            "source": cell(row, "source"),
            "card_brand": cell(row, "card_brand"),
            "location": cell(row, "location"),
            "dining_option": cell(row, "dining_option"),
            "payment_id": cell(row, "payment_id"),
            "transaction_id": cell(row, "transaction_id"),
            "event_type": cell(row, "event_type"),
            "deposit_id": cell(row, "deposit_id"),
            "deposit_date_raw": cell(row, "deposit_date"),
            "deposit_when": deposit_when,
            "deposit_date_ok": deposit_ok,
            "currency": cell(row, "currency").upper(),
        }
        qty, qty_valid = parse_qty(cell(row, "qty"))
        record["qty"] = qty
        record["qty_valid"] = qty_valid
        record["qty_raw"] = cell(row, "qty")
        for field in MONEY_FIELDS:
            value, valid = parse_money(cell(row, field))
            record[field] = value
            record[field + "_valid"] = valid
            record[field + "_raw"] = cell(row, field)
        for field in FIELD_HEADERS:
            record["has_" + field + "_column"] = field in columns
        rows.append(record)
    return rows, findings


def _subject(row):
    """Return the finding subject for one row."""
    if row["payment_id"]:
        return row["payment_id"]
    if row["transaction_id"]:
        return row["transaction_id"]
    return "row %d" % row["line"]


def _amount_or_zero(row, field):
    """Blank discounts, tax, and tip read as zero in the math."""
    value = row[field]
    return value if value is not None else ZERO


def _median(values):
    """Return the median of a non-empty list of Decimals."""
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def audit(rows, as_of, opts):
    """Audit parsed rows and return findings.

    Parse findings (missing columns, malformed rows)
    come from the parser; this covers every check that
    needs the whole file or one row judged against the
    options.
    """
    findings = []
    tolerance = opts["tolerance"]

    def add(subject, code, severity, message, line=None):
        findings.append(Finding(subject, code, severity,
                                message, line=line))

    any_location = any(row["location"] for row in rows)
    any_deposit = any(row["deposit_id"] for row in rows)

    # Per-row data quality and money math checks.
    for row in rows:
        subject = _subject(row)
        line = row["line"]
        for field in MONEY_FIELDS:
            if not row[field + "_valid"]:
                add(subject, "invalid-amount", "error",
                    "%s %r is not a readable amount, so the "
                    "row is left out of that total"
                    % (MONEY_LABELS[field],
                       row[field + "_raw"]), line=line)
        if not row["qty_valid"]:
            add(subject, "invalid-qty", "error",
                "qty %r is not a readable quantity"
                % row["qty_raw"], line=line)
        for field in ("gross_sales", "net_sales",
                      "total_collected", "net_total"):
            if row["has_" + field + "_column"] \
                    and row[field + "_valid"] \
                    and row[field] is None:
                add(subject, "missing-amount", "error",
                    "row (%s) has no %s amount, so it "
                    "cannot be reconciled"
                    % (row["item"] or row["event_type"]
                       or "no item", MONEY_LABELS[field]),
                    line=line)
        if row["has_fees_column"] and row["fees_valid"] \
                and row["fees"] is None and is_card(row) \
                and is_sale(row):
            add(subject, "missing-fee", "warning",
                "card sale of %s has no fees recorded, so "
                "the net total cannot be checked"
                % money_text(row["total_collected"]),
                line=line)

        gross = row["gross_sales"]
        discounts = _amount_or_zero(row, "discounts")
        net_sales = row["net_sales"]
        tax = _amount_or_zero(row, "tax")
        tip = _amount_or_zero(row, "tip")
        total = row["total_collected"]
        fees = row["fees"]
        net_total = row["net_total"]

        # The three money equations, to the cent.
        if gross is not None and net_sales is not None \
                and row["discounts_valid"]:
            expected = gross + discounts
            if abs(net_sales - expected) > tolerance:
                add(subject, "net-sales-mismatch", "error",
                    "gross sales %s plus discounts %s "
                    "implies net sales %s but the row "
                    "says %s, a difference of %s"
                    % (money_text(gross),
                       money_text(discounts),
                       money_text(expected),
                       money_text(net_sales),
                       money_text(net_sales - expected)),
                    line=line)
        if net_sales is not None and total is not None \
                and row["tax_valid"] and row["tip_valid"]:
            expected = net_sales + tax + tip
            if abs(total - expected) > tolerance:
                add(subject, "total-collected-mismatch",
                    "error",
                    "net sales %s plus tax %s plus tip %s "
                    "implies total collected %s but the "
                    "row says %s, a difference of %s"
                    % (money_text(net_sales),
                       money_text(tax), money_text(tip),
                       money_text(expected),
                       money_text(total),
                       money_text(total - expected)),
                    line=line)
        if total is not None and fees is not None \
                and net_total is not None:
            expected = total + fees
            if abs(net_total - expected) > tolerance:
                add(subject, "net-total-mismatch", "error",
                    "total collected %s plus fees %s "
                    "implies net total %s but the row "
                    "says %s, a difference of %s; this is "
                    "the amount that should reach the bank"
                    % (money_text(total), money_text(fees),
                       money_text(expected),
                       money_text(net_total),
                       money_text(net_total - expected)),
                    line=line)

        # Sign conventions: discounts and sale fees are
        # negative, tax and tip positive on a sale.
        if is_sale(row) and fees is not None and fees > tolerance:
            add(subject, "positive-fee", "error",
                "fees are positive %s on a sale, where "
                "Square writes fees negative; a sign flip "
                "here inflates the net total by twice "
                "the fee" % money_text(fees), line=line)
        if is_sale(row) and discounts > tolerance:
            add(subject, "positive-discount", "warning",
                "discounts are positive %s on a sale, "
                "where Square writes discounts negative; "
                "check the sign before trusting net sales"
                % money_text(discounts), line=line)
        if is_sale(row) and tax < -tolerance:
            add(subject, "negative-tax", "warning",
                "tax is negative %s on a sale"
                % money_text(tax), line=line)
        if is_sale(row) and tip < -tolerance:
            add(subject, "negative-tip", "warning",
                "tip is negative %s on a sale"
                % money_text(tip), line=line)
        if is_sale(row) and net_sales is not None \
                and net_sales < -tolerance:
            add(subject, "negative-net-sales", "warning",
                "net sales are %s on a sale row, so "
                "discounts exceed the gross"
                % money_text(net_sales), line=line)

        if gross is not None and gross < -tolerance \
                and not is_refund(row):
            add(subject, "negative-gross-not-refund",
                "error",
                "gross sales are %s but the row is not "
                "marked as a refund (%s), so it reads as "
                "a sale that took money away"
                % (money_text(gross),
                   row["event_type"] or row["category"]
                   or "no event type"), line=line)
        if is_refund(row) and gross is not None \
                and gross > tolerance:
            add(subject, "refund-positive-gross", "warning",
                "refund row has positive gross sales %s, "
                "where a refund normally runs negative"
                % money_text(gross), line=line)

        if is_sale(row) and row["has_qty_column"]:
            if row["qty"] is not None and row["qty"] <= ZERO:
                add(subject, "invalid-qty", "error",
                    "qty is %s on a sale of %s, so the "
                    "item count cannot be trusted"
                    % (format(row["qty"].normalize(), "f")
                       if row["qty"] else "0",
                       money_text(gross)), line=line)
            elif row["qty"] is None and row["qty_valid"]:
                add(subject, "missing-qty", "warning",
                    "sale of %s has no qty recorded"
                    % money_text(gross), line=line)

        # Fee larger than the amount collected.
        cost = fee_cost(row)
        if is_sale(row) and cost is not None \
                and total is not None \
                and cost > total + tolerance:
            add(subject, "fee-exceeds-total", "error",
                "fees of %s are more than the total "
                "collected %s, so the sale deposits "
                "negative" % (money_text(cost),
                              money_text(total)), line=line)

        # Cash carrying card fees, card carrying none.
        if is_sale(row) and fees is not None:
            if is_cash(row) and abs(fees) > tolerance:
                add(subject, "cash-with-fees", "warning",
                    "cash sale of %s carries fees of %s; "
                    "cash has no processing fee, so the "
                    "source or the fee is misrecorded"
                    % (money_text(total), money_text(fees)),
                    line=line)
            elif is_card(row) and fees == ZERO:
                add(subject, "card-zero-fee", "warning",
                    "card sale of %s (%s) carries zero "
                    "fees; check the fee was not lost in "
                    "the export"
                    % (money_text(total),
                       row["card_brand"] or row["source"]),
                    line=line)

        # Tip and tax oddities.
        if is_sale(row) and net_sales is not None \
                and net_sales > ZERO and tip > ZERO:
            rate = tip / net_sales
            if rate > opts["tip_rate_max"]:
                add(subject, "tip-rate-outlier", "warning",
                    "tip of %s is %.0f%% of net sales %s, "
                    "over the %.0f%% limit; a mistyped "
                    "tip is a common cause"
                    % (money_text(tip), float(rate * 100),
                       money_text(net_sales),
                       float(opts["tip_rate_max"] * 100)),
                    line=line)
        if net_sales == ZERO and abs(tax) > tolerance:
            add(subject, "tax-on-zero-net", "warning",
                "tax of %s on zero net sales, so the tax "
                "has nothing to attach to"
                % money_text(tax), line=line)

        # Identity and date quality.
        if (row["has_payment_id_column"]
                or row["has_transaction_id_column"]) \
                and not row["payment_id"] \
                and not row["transaction_id"]:
            money_row = gross not in (None, ZERO)
            add(subject, "missing-payment-id",
                "error" if money_row else "warning",
                "row (%s, gross sales %s) has no payment "
                "id, so it cannot be matched to anything"
                % (row["item"] or "no item",
                   money_text(gross)), line=line)
        if row["has_date_column"]:
            if not row["date_raw"]:
                add(subject, "missing-date", "error",
                    "row (%s, gross sales %s) has no date, "
                    "so it cannot be placed in a period"
                    % (row["item"] or "no item",
                       money_text(gross)), line=line)
            elif not row["date_ok"]:
                add(subject, "invalid-date", "error",
                    "date %r is not a readable date"
                    % row["date_raw"], line=line)
        if row["when"] is not None \
                and row["when"].date() > as_of.date():
            add(subject, "future-date", "error",
                "date %s is after the audit date %s"
                % (row["when"].strftime("%Y-%m-%d"),
                   as_of.strftime("%Y-%m-%d")), line=line)
        if row["deposit_date_raw"] \
                and not row["deposit_date_ok"]:
            add(subject, "invalid-deposit-date", "warning",
                "deposit date %r is not a readable date"
                % row["deposit_date_raw"], line=line)
        if row["when"] is not None \
                and row["deposit_when"] is not None \
                and row["deposit_when"].date() \
                < row["when"].date():
            add(subject, "deposit-before-transaction",
                "error",
                "deposit date %s is before the "
                "transaction date %s, so the row sits "
                "in the wrong deposit batch"
                % (row["deposit_when"].strftime("%Y-%m-%d"),
                   row["when"].strftime("%Y-%m-%d")),
                line=line)

        if row["has_location_column"] and any_location \
                and not row["location"]:
            add(subject, "missing-location", "warning",
                "row (%s, gross sales %s) has no "
                "location while other rows do, which "
                "skews per-location totals"
                % (row["item"] or "no item",
                   money_text(gross)), line=line)
        if row["has_deposit_id_column"] and any_deposit \
                and not row["deposit_id"] \
                and gross not in (None, ZERO):
            add(subject, "missing-deposit-id", "warning",
                "row (%s, net total %s) has no deposit "
                "id while other rows do, so it cannot "
                "be matched to a bank line"
                % (row["item"] or "no item",
                   money_text(net_total)), line=line)
        if gross == ZERO and total == ZERO \
                and net_total in (None, ZERO):
            add(subject, "zero-amount-row", "warning",
                "row (%s) carries no money at all"
                % (row["item"] or "no item"), line=line)

    # Duplicate payment and transaction ids.
    for field, code, label in (
            ("payment_id", "duplicate-payment-id",
             "payment id"),
            ("transaction_id", "duplicate-transaction-id",
             "transaction id")):
        groups = defaultdict(list)
        for row in rows:
            if row[field]:
                groups[row[field]].append(row)
        for value in sorted(groups):
            group = groups[value]
            for extra in group[1:]:
                add(value, code, "error",
                    "%s already appears on row %d; the "
                    "same payment recorded twice double "
                    "counts its money"
                    % (label, group[0]["line"]),
                    line=extra["line"])

    # Exact duplicate rows under different ids, the
    # classic overlapping export.
    seen_rows = {}
    for row in rows:
        row_id = row["payment_id"] or row["transaction_id"]
        if not row_id or row["gross_sales"] is None:
            continue
        key = (
            row["date_raw"], row["time_raw"],
            normalize_label(row["item"]),
            normalize_label(row["category"]),
            row["qty"], row["gross_sales"],
            row["discounts"], row["net_sales"],
            row["tax"], row["tip"],
            row["total_collected"],
            normalize_label(row["source"]),
            normalize_label(row["location"]),
        )
        first = seen_rows.get(key)
        first_id = None
        if first is not None:
            first_id = first["payment_id"] \
                or first["transaction_id"]
        if first is not None and first_id != row_id:
            add(row_id, "duplicate-row", "error",
                "row is an exact copy of row %d (same "
                "date, time, item, quantity, amounts, "
                "source, and location) under a different "
                "id, the shape of an overlapping export"
                % first["line"], line=row["line"])
        elif first is None:
            seen_rows[key] = row

    # Refunds with no matching original sale amount.
    sale_gross = [row["gross_sales"] for row in rows
                  if is_sale(row)]
    sale_totals = [row["total_collected"] for row in rows
                   if is_sale(row)
                   and row["total_collected"] is not None]
    for row in rows:
        if not is_refund(row):
            continue
        amount = None
        if row["gross_sales"] is not None:
            amount = abs(row["gross_sales"])
        matched = amount is not None and any(
            abs(amount - gross) <= tolerance
            for gross in sale_gross)
        if not matched and row["total_collected"] is not None:
            refund_total = abs(row["total_collected"])
            matched = any(
                abs(refund_total - total) <= tolerance
                for total in sale_totals)
        if not matched:
            add(_subject(row), "refund-no-original",
                "warning",
                "refund of %s matches no sale amount in "
                "this file; the original sale may sit in "
                "an earlier export, but check the refund "
                "was not recorded twice"
                % money_text(row["gross_sales"]),
                line=row["line"])

    # Effective fee rate outliers against the file
    # median. Card sales only: cash has no fee and a
    # refund fee is a credit.
    rated = []
    for row in rows:
        if not is_sale(row) or not is_card(row):
            continue
        total = row["total_collected"]
        fees = row["fees"]
        if total is None or fees is None or total <= ZERO \
                or fees >= ZERO:
            continue
        rated.append((row, -fees / total))
    if len(rated) >= 5:
        median = _median([rate for _, rate in rated])
        limit = max(opts["fee_rate_tolerance"],
                    median * Decimal("0.75"))
        for row, rate in rated:
            if abs(rate - median) > limit:
                add(_subject(row), "fee-rate-outlier",
                    "warning",
                    "fees of %s on total collected %s are "
                    "an effective %.2f%%, far from the "
                    "file median %.2f%% across %d card "
                    "sales; check for a keyed-in or "
                    "cross-border surcharge, or a fee "
                    "belonging to another row"
                    % (money_text(row["fees"]),
                       money_text(row["total_collected"]),
                       float(rate * 100),
                       float(median * 100), len(rated)),
                    line=row["line"])

    # Mixed time zones shift the day boundary.
    zones = Counter(row["time_zone"] for row in rows
                    if row["time_zone"])
    if len(zones) > 1:
        add("file", "mixed-time-zone", "warning",
            "file mixes %d time zones (%s), which "
            "shifts day boundaries between rows; daily "
            "totals will not line up with the dashboard"
            % (len(zones), ", ".join(
                "%s x%d" % (zone, count)
                for zone, count in zones.most_common())))

    # Dates far outside the file's main range.
    dated = [row for row in rows if row["when"] is not None]
    if len(dated) >= 5:
        stamps = sorted(row["when"] for row in dated)
        median_when = stamps[len(stamps) // 2]
        for row in dated:
            days = abs((row["when"].date()
                        - median_when.date()).days)
            if days > opts["outlier_days"]:
                add(_subject(row), "date-outlier",
                    "warning",
                    "date %s is %d days from the file "
                    "median date %s, past the %d day "
                    "limit; usually a wrong export range"
                    % (row["when"].strftime("%Y-%m-%d"),
                       days,
                       median_when.strftime("%Y-%m-%d"),
                       opts["outlier_days"]),
                    line=row["line"])

    # Deposit batches that net negative.
    batches = defaultdict(list)
    for row in rows:
        if row["deposit_id"]:
            batches[row["deposit_id"]].append(row)
    for deposit_id in sorted(batches):
        group = batches[deposit_id]
        batch_net = sum(
            (row["net_total"] for row in group
             if row["net_total"] is not None), ZERO)
        if batch_net < -tolerance:
            add(deposit_id, "negative-deposit-batch",
                "warning",
                "deposit batch of %d rows nets %s, so "
                "refunds in the batch exceed its sales; "
                "expect a debit or a held deposit, not "
                "a bank credit"
                % (len(group), money_text(batch_net)),
                line=group[0]["line"])
    return findings


def risk_level(score):
    """Return the risk level for a per-location score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def _sum_field(rows, field):
    """Sum one money field over rows, skipping blanks."""
    return sum((row[field] for row in rows
                if row[field] is not None), ZERO)


def summarize(rows, findings):
    """Return the summary counts and money totals."""
    errors = [item for item in findings
              if item.severity == "error"]
    warnings = [item for item in findings
                if item.severity == "warning"]
    by_line = defaultdict(lambda: [0, 0])
    for item in findings:
        if item.line is None:
            continue
        if item.severity == "error":
            by_line[item.line][0] += 1
        else:
            by_line[item.line][1] += 1

    sales = [row for row in rows if is_sale(row)]
    refunds = [row for row in rows if is_refund(row)]
    gross = _sum_field(rows, "gross_sales")
    discounts = _sum_field(rows, "discounts")
    net_sales = _sum_field(rows, "net_sales")
    tax = _sum_field(rows, "tax")
    tips = _sum_field(rows, "tip")
    total_collected = _sum_field(rows, "total_collected")
    fees = _sum_field(rows, "fees")
    net_total = _sum_field(rows, "net_total")
    sales_total = _sum_field(sales, "total_collected")
    sales_fees = sum((fee_cost(row) for row in sales
                      if fee_cost(row) is not None), ZERO)
    refund_total = sum(
        (abs(row["gross_sales"]) for row in refunds
         if row["gross_sales"] is not None), ZERO)
    sales_gross = _sum_field(sales, "gross_sales")

    def group_table(key_field, key_name):
        groups = defaultdict(list)
        for row in rows:
            groups[row[key_field] or "(blank)"].append(row)
        table = []
        for name in sorted(groups,
                           key=lambda value: (
                               -len(groups[value]), value)):
            group = groups[name]
            entry_errors = sum(by_line[row["line"]][0]
                               for row in group)
            entry_warnings = sum(by_line[row["line"]][1]
                                 for row in group)
            score = 10 * entry_errors + 3 * entry_warnings
            table.append({
                key_name: name,
                "rows": len(group),
                "gross_sales": money_text(
                    _sum_field(group, "gross_sales")),
                "net_sales": money_text(
                    _sum_field(group, "net_sales")),
                "fees": money_text(
                    _sum_field(group, "fees")),
                "net_total": money_text(
                    _sum_field(group, "net_total")),
                "errors": entry_errors,
                "warnings": entry_warnings,
                "score": score,
                "risk": risk_level(score),
            })
        table.sort(key=lambda entry: (-entry["score"],
                                      entry[key_name]))
        return table

    monthly_groups = defaultdict(list)
    for row in rows:
        if row["when"] is not None:
            monthly_groups[
                row["when"].strftime("%Y-%m")].append(row)
    monthly = []
    for month in sorted(monthly_groups):
        group = monthly_groups[month]
        month_sales = [row for row in group if is_sale(row)]
        month_total = _sum_field(month_sales,
                                 "total_collected")
        month_fees = sum((fee_cost(row)
                          for row in month_sales
                          if fee_cost(row) is not None), ZERO)
        monthly.append({
            "month": month,
            "rows": len(group),
            "gross_sales": money_text(
                _sum_field(group, "gross_sales")),
            "net_sales": money_text(
                _sum_field(group, "net_sales")),
            "tax": money_text(_sum_field(group, "tax")),
            "tips": money_text(_sum_field(group, "tip")),
            "fees": money_text(_sum_field(group, "fees")),
            "net_total": money_text(
                _sum_field(group, "net_total")),
            "fee_share_percent": (
                round(float(month_fees / month_total * 100), 1)
                if month_total > ZERO else None),
        })

    batch_groups = defaultdict(list)
    for row in rows:
        if row["deposit_id"]:
            batch_groups[row["deposit_id"]].append(row)
    deposit_batches = []
    for deposit_id in sorted(batch_groups):
        group = batch_groups[deposit_id]
        deposit_dates = sorted({
            row["deposit_when"].strftime("%Y-%m-%d")
            for row in group
            if row["deposit_when"] is not None})
        deposit_batches.append({
            "deposit_id": deposit_id,
            "rows": len(group),
            "deposit_dates": deposit_dates,
            "gross_sales": money_text(
                _sum_field(group, "gross_sales")),
            "fees": money_text(_sum_field(group, "fees")),
            "net_total": money_text(
                _sum_field(group, "net_total")),
        })

    dated = [row["when"] for row in rows
             if row["when"] is not None]
    denom = max(len(rows), 1)
    health = max(0, 100 - (100 * len(errors)
                           + 20 * len(warnings)) // denom)
    by_code = Counter(item.code for item in findings)
    return {
        "rows": len(rows),
        "payments": len({
            row["payment_id"] or row["transaction_id"]
            for row in rows
            if row["payment_id"] or row["transaction_id"]}),
        "sales": len(sales),
        "refunds": len(refunds),
        "locations": len({row["location"] for row in rows
                          if row["location"]}),
        "deposits": len(batch_groups),
        "findings": len(findings),
        "errors": len(errors),
        "warnings": len(warnings),
        "health_score": health,
        "gross_sales": money_text(gross),
        "discounts": money_text(discounts),
        "net_sales": money_text(net_sales),
        "tax": money_text(tax),
        "tips": money_text(tips),
        "total_collected": money_text(total_collected),
        "fees": money_text(fees),
        "net_total": money_text(net_total),
        "refund_total": money_text(refund_total),
        "fee_share_percent": (
            round(float(sales_fees / sales_total * 100), 1)
            if sales_total > ZERO else None),
        "refund_rate_percent": (
            round(float(refund_total / sales_gross * 100), 1)
            if sales_gross > ZERO else None),
        "date_from": (min(dated).strftime("%Y-%m-%d")
                      if dated else None),
        "date_to": (max(dated).strftime("%Y-%m-%d")
                    if dated else None),
        "source_counts": dict(Counter(
            normalize_label(row["source"]) or "(blank)"
            for row in rows).most_common()),
        "location_counts": dict(Counter(
            row["location"] or "(blank)"
            for row in rows).most_common()),
        "card_brand_counts": dict(Counter(
            normalize_label(row["card_brand"]) or "(blank)"
            for row in rows).most_common()),
        "event_type_counts": dict(Counter(
            normalize_label(row["event_type"]) or "(blank)"
            for row in rows).most_common()),
        "time_zone_counts": dict(Counter(
            row["time_zone"] for row in rows
            if row["time_zone"]).most_common()),
        "per_location": group_table("location", "location"),
        "per_source": group_table("source", "source"),
        "monthly": monthly,
        "deposit_batches": deposit_batches,
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts, as_of):
    """Render the text report."""
    lines = []
    lines.append("square-payment-doctor %s" % VERSION)
    lines.append(
        "Rows: %d  Payments: %d  Sales: %d  Refunds: %d  "
        "Locations: %d  Deposits: %d"
        % (summary["rows"], summary["payments"],
           summary["sales"], summary["refunds"],
           summary["locations"], summary["deposits"]))
    lines.append(
        "Audit date: %s  Tolerance: %s"
        % (as_of.strftime("%Y-%m-%d %H:%M"),
           money_text(opts["tolerance"])))
    lines.append("Health score: %d/100"
                 % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append(
        "Gross sales: %s  Discounts: %s  Net sales: %s"
        % (summary["gross_sales"], summary["discounts"],
           summary["net_sales"]))
    lines.append(
        "Tax: %s  Tips: %s  Total collected: %s"
        % (summary["tax"], summary["tips"],
           summary["total_collected"]))
    lines.append(
        "Fees: %s  Net total: %s  Refunds: %s"
        % (summary["fees"], summary["net_total"],
           summary["refund_total"]))
    if summary["fee_share_percent"] is not None:
        lines.append(
            "Fee share: %.1f%% of total collected on "
            "sales  Refund rate: %.1f%% of gross sales"
            % (summary["fee_share_percent"],
               summary["refund_rate_percent"]))
    if summary["date_from"]:
        lines.append("Dates: %s to %s"
                     % (summary["date_from"],
                        summary["date_to"]))
    if summary["time_zone_counts"]:
        lines.append("Time zones: %s" % ", ".join(
            "%s x%d" % (zone, count)
            for zone, count
            in summary["time_zone_counts"].items()))
    lines.append("")
    lines.append("Sources:")
    for name, count in summary["source_counts"].items():
        lines.append("  %-24s %d" % (name[:24], count))
    lines.append("Locations:")
    for name, count in summary["location_counts"].items():
        lines.append("  %-24s %d" % (name[:24], count))
    if summary["deposit_batches"]:
        lines.append("")
        lines.append(
            "Deposit batches (net total per deposit, "
            "ready to match the bank line):")
        lines.append("%-16s %6s %-12s %12s %12s %12s"
                     % ("deposit", "rows", "deposit date",
                        "gross", "fees", "net total"))
        for entry in summary["deposit_batches"]:
            lines.append("%-16s %6d %-12s %12s %12s %12s"
                         % (entry["deposit_id"][:16],
                            entry["rows"],
                            ",".join(entry["deposit_dates"])
                            or "-",
                            entry["gross_sales"],
                            entry["fees"],
                            entry["net_total"]))
    if summary["monthly"]:
        lines.append("")
        lines.append("Monthly summary:")
        lines.append("%-8s %6s %12s %12s %12s %12s %12s %8s"
                     % ("month", "rows", "gross", "net sales",
                        "tax", "fees", "net total", "fee %"))
        for entry in summary["monthly"]:
            fee_share = ("%.1f" % entry["fee_share_percent"]
                         if entry["fee_share_percent"]
                         is not None else "-")
            lines.append("%-8s %6d %12s %12s %12s %12s %12s %8s"
                         % (entry["month"], entry["rows"],
                            entry["gross_sales"],
                            entry["net_sales"], entry["tax"],
                            entry["fees"],
                            entry["net_total"], fee_share))
    if summary["per_location"]:
        lines.append("")
        lines.append(
            "Per-location health table (riskiest first):")
        lines.append("%-24s %6s %12s %12s %6s %8s %5s %-6s"
                     % ("location", "rows", "gross",
                        "net total", "errors", "warnings",
                        "score", "risk"))
        for entry in summary["per_location"][:10]:
            lines.append("%-24s %6d %12s %12s %6d %8d %5d %-6s"
                         % (entry["location"][:24],
                            entry["rows"],
                            entry["gross_sales"],
                            entry["net_total"],
                            entry["errors"],
                            entry["warnings"],
                            entry["score"], entry["risk"]))
    if findings:
        lines.append("")
        lines.append("Findings by code:")
        for code, count in summary["findings_by_code"].items():
            lines.append("  %s x%d" % (code, count))
        lines.append("")
        lines.append("Findings:")
        grouped = defaultdict(list)
        for item in findings:
            grouped[(item.severity, item.code)].append(item)
        for (severity, code), group in sorted(
                grouped.items(),
                key=lambda kv: (0 if kv[0][0] == "error" else 1,
                                -len(kv[1]), kv[0][1])):
            lines.append("[%s] %s x%d"
                         % (severity.upper(), code, len(group)))
            shown = group if opts["verbose"] \
                else group[:opts["max_examples"]]
            for item in shown:
                lines.append("  %s: %s" % (item.subject,
                                           item.message))
            if len(group) > len(shown):
                lines.append("  ... and %d more (use --verbose)"
                             % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append(
            "No findings. This transactions file is clean.")
    return "\n".join(lines) + "\n"


def render_json(summary, findings, as_of):
    """Render the JSON report. Money stays exact strings."""
    report = {
        "tool": "square-payment-doctor",
        "version": VERSION,
        "as_of": as_of.strftime("%Y-%m-%dT%H:%M:%S"),
        "summary": summary,
        "findings": [item.as_dict() for item in findings],
    }
    return json.dumps(report, indent=2) + "\n"


def render_csv(findings):
    """Render findings as CSV, one finding per row."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["subject", "code", "severity",
                     "message", "line"])
    for item in findings:
        writer.writerow([item.subject, item.code,
                         item.severity, item.message,
                         item.line if item.line is not None else ""])
    return buffer.getvalue()


def parse_as_of(text):
    """Parse an --as-of date into an aware datetime, or None."""
    if text is None:
        return datetime.now(timezone.utc)
    return parse_timestamp(text)


def _decimal_arg(text):
    """Argparse type for a Decimal flag value."""
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(
            "%r is not a number" % text)
    if not value.is_finite():
        raise argparse.ArgumentTypeError(
            "%r is not a number" % text)
    return value


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="square-payment-doctor",
        description="Audit a Square transactions CSV "
                    "for net sales, total collected, and "
                    "net total that do not follow from "
                    "gross, discounts, tax, tip, and "
                    "fees, duplicate payment ids, "
                    "refunds matching no sale, fee rate "
                    "outliers, and deposit batches that "
                    "will not match the bank line.")
    parser.add_argument("transactions_file",
                        help="transactions export to audit, "
                        "or - to read from stdin")
    parser.add_argument(
        "--format", choices=["text", "json", "csv"],
        default="text",
        help="report format; csv is one finding per row "
        "(default: text)")
    parser.add_argument(
        "--tolerance", type=_decimal_arg,
        default=DEFAULT_TOLERANCE,
        help="money difference allowed before a money "
        "equation mismatch is flagged (default: 0.01)")
    parser.add_argument(
        "--fee-rate-tolerance", type=_decimal_arg,
        default=DEFAULT_FEE_RATE_TOLERANCE,
        help="effective fee rate distance from the file "
        "median, as a fraction, before a card sale is "
        "flagged (default: 0.02)")
    parser.add_argument(
        "--tip-rate-max", type=_decimal_arg,
        default=DEFAULT_TIP_RATE_MAX,
        help="tip as a share of net sales, as a "
        "fraction, above which a sale is flagged "
        "(default: 0.50)")
    parser.add_argument(
        "--outlier-days", type=int,
        default=DEFAULT_OUTLIER_DAYS,
        help="days from the file median date after "
        "which a row date is flagged as outside the "
        "export range (default: 92)")
    parser.add_argument(
        "--as-of", default=None,
        help="date to compare transaction dates against, "
        "for example 2026-12-23 (default: now)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="also exit 1 on warnings")
    parser.add_argument(
        "--fail-on", choices=["error", "warning", "never"],
        default="error",
        help="severity that makes the run exit 1 "
        "(default: error; never is report only)")
    parser.add_argument("--verbose", action="store_true",
                        help="show every finding, not just examples")
    parser.add_argument(
        "--max-examples", type=int,
        default=DEFAULT_MAX_EXAMPLES,
        help="findings shown per code in the text report "
        "(default: 5)")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--version", action="version",
                        version="square-payment-doctor "
                        + VERSION)
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    for name, value in (
            ("--tolerance", args.tolerance),
            ("--fee-rate-tolerance",
             args.fee_rate_tolerance),
            ("--tip-rate-max", args.tip_rate_max)):
        if value < ZERO:
            print("error: %s must be at least 0" % name,
                  file=sys.stderr)
            return 2
    for name, value in (("--outlier-days", args.outlier_days),
                        ("--max-examples", args.max_examples)):
        if value < 0:
            print("error: %s must be at least 0" % name,
                  file=sys.stderr)
            return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    opts = default_opts()
    opts.update({
        "tolerance": args.tolerance,
        "fee_rate_tolerance": args.fee_rate_tolerance,
        "tip_rate_max": args.tip_rate_max,
        "outlier_days": args.outlier_days,
        "max_examples": args.max_examples,
        "verbose": args.verbose,
    })
    try:
        rows, findings = parse_transactions(
            args.transactions_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(rows, as_of, opts))
    summary = summarize(rows, findings)
    report_format = "json" if args.json else args.format
    if report_format == "json":
        report = render_json(summary, findings, as_of)
    elif report_format == "csv":
        report = render_csv(findings)
    else:
        report = render_text(summary, findings, opts, as_of)
    if args.out is not None:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(report)
        except OSError as exc:
            print("error: cannot write %s: %s" % (args.out, exc),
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
    """Console script entry point."""
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
