"""Amazon settlement report audit CLI.

Reads an Amazon Seller Central settlement report
(flat file V2, tab separated as Amazon delivers it,
or a CSV copy of the same report: settlement id,
settlement start and end dates, deposit date, total
amount, currency, transaction type, order id, amount
type, amount description, amount, fulfillment id,
posted date, sku, and quantity purchased) and audits
it for the money leaks sellers find months later in a
spreadsheet: detail lines that do not sum to the
stated settlement total, duplicate transaction lines,
refunds larger than the original sale, refunds with
no sale in the file, SKUs whose fees eat an outsized
share of the item price, negative payouts and reserve
holds, principal lines with zero or missing quantity,
posted dates in the future or outside the settlement
period, mixed currencies inside one settlement,
repeated small adjustment lines that add up to a
systematic leak, chargebacks and order rows with no
order id, sign anomalies, and bad data such as
malformed rows and unreadable amounts or dates, plus
a fee totals table ranked by amount description, a
per-settlement table, a per-order health table,
findings by code, and a health score.

Seller Central shows the settlement as recorded, and
reconciliation services charge a subscription to
match it against orders. No free offline CLI audits
the settlement file itself for duplicates, over
refunds, fee rate outliers, and totals that do not
add up, so finding them takes a per-line audit of
the export. This tool does that audit locally, with
no account and no network, which matters when the
file carries every order id and amount the store
took in a period.

Money is Decimal end to end, never float, so a
one cent drift is a real cent and not rounding
noise. Each problem is a finding with a subject (an
order id, a SKU, a settlement id, or a row number),
a check code, a severity (error or warning), and a
message. Errors are lines that are wrong or money
that does not add up; warnings are patterns worth
investigating, several of which have innocent
explanations in a neighbouring settlement period.
By default the run exits 1 when any error is found;
--strict also fails on warnings, and --fail-on never
makes the run report only.

A bad row is reported as a finding and the row is
still audited on the fields that did parse, so one
bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 amazon_settlement_doctor.py settlement.txt
    python3 amazon_settlement_doctor.py settlement.csv --json --check
    python3 amazon_settlement_doctor.py settlement.txt --as-of 2026-12-19 --tolerance 0.05
    cat settlement.txt | python3 amazon_settlement_doctor.py -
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
DEFAULT_MAX_FEE_RATE = Decimal("0.50")
DEFAULT_LEAK_COUNT = 3
DEFAULT_LEAK_MAX_AMOUNT = Decimal("5.00")
DEFAULT_MAX_EXAMPLES = 5

CENT = Decimal("0.01")
ZERO = Decimal("0")

# Transaction types Amazon uses in the flat file.
# Matching is by keyword, so "other-transaction" and
# "Other Transaction" both read as known.
KNOWN_TRANSACTION_WORDS = (
    "order", "refund", "adjustment", "chargeback",
    "transfer", "service", "fee", "liquidation",
    "other", "subscription", "advertising", "reserve",
    "debt", "retrocharge", "guarantee", "shipping",
    "inventory", "removal", "storage", "coupon",
    "promotion", "tax", "withholding",
)

# Amount descriptions that are fees even when the
# amount type does not say so.
FEE_DESCRIPTIONS = (
    "commission", "fbaperunitfulfillmentfee",
    "fbaperorderfulfillmentfee", "fbaweightbasedfee",
    "shippingchargeback", "giftwrapchargeback",
    "refundcommission", "variableclosingfee",
    "fixedclosingfee", "peritemfee", "closingfee",
    "referralfee", "fulfillmentfee", "storagefee",
    "removalfee", "disposefee", "subscriptionfee",
)

TIMESTAMP_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%m/%d/%Y %H:%M",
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

# Canonical field -> accepted header spellings. Headers
# are matched case-insensitively after underscores,
# hyphens, parentheses, and repeated spaces are folded,
# so "settlement-id", "settlement_id", and
# "Settlement ID" all match.
FIELD_HEADERS = {
    "settlement_id": ("settlement id", "settlementid",
                      "settlement"),
    "settlement_start": ("settlement start date",
                         "settlement start",
                         "start date", "period start"),
    "settlement_end": ("settlement end date",
                       "settlement end", "end date",
                       "period end"),
    "deposit_date": ("deposit date",),
    "total_amount": ("total amount", "settlement total",
                     "total", "payout amount",
                     "deposit amount"),
    "currency": ("currency", "currency code"),
    "transaction_type": ("transaction type",
                         "transactiontype", "type"),
    "order_id": ("order id", "orderid",
                 "amazon order id", "order number"),
    "merchant_order_id": ("merchant order id",),
    "adjustment_id": ("adjustment id",),
    "shipment_id": ("shipment id",),
    "marketplace": ("marketplace name", "marketplace"),
    "amount_type": ("amount type", "amounttype"),
    "amount_description": ("amount description",
                           "amountdescription",
                           "description"),
    "amount": ("amount", "line amount", "value"),
    "fulfillment_id": ("fulfillment id",
                       "fulfilment id", "fulfillment",
                       "channel"),
    "posted_date": ("posted date", "posteddate",
                    "date", "transaction date"),
    "posted_datetime": ("posted date time",
                        "posted datetime",
                        "posted date and time"),
    "sku": ("sku", "seller sku", "merchant sku"),
    "quantity": ("quantity purchased", "quantity",
                 "qty", "quantitypurchased"),
    "promotion_id": ("promotion id",),
}


class Finding:
    """One audit finding.

    subject is an order id, a SKU, a settlement id, an
    amount description, or a row label when nothing
    better is recorded; code is the check code, for
    example "duplicate-line". line is the source line
    number when the finding belongs to one row.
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
    trailing Z is handled), Amazon's posted-date-time
    form with a trailing zone abbreviation such as
    "2026-12-01 10:00:00 UTC", plus a few common
    export formats. A naive timestamp is read as UTC.
    Returns None for an empty string or a value that
    matches no known format, so callers can report it
    instead of crashing.
    """
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    candidate = text
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    # Drop a trailing zone abbreviation; the wall time
    # is what period and future checks compare.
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


def parse_money(text):
    """Parse a money field, returning (Decimal, is_valid).

    An empty field returns (None, True): no amount was
    recorded. Accepted forms: plain numbers, thousands
    commas, a leading currency symbol or code, a
    trailing minus, and accounting parentheses for
    negatives. Anything else is invalid. The value is
    a Decimal, so cents stay exact.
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
    cleaned = re.sub(r"^(USD|EUR|GBP|CAD|AUD|JPY|[$£€¥])\s*",
                     "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace(",", "").replace(" ", "")
    if cleaned in ("", "-", "+"):
        return None, False
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None, False
    if negative:
        value = -abs(value)
    return value, True


def parse_quantity(text):
    """Parse a quantity field, returning (count, is_valid).

    An empty field means no quantity was recorded,
    which is normal on fee lines. A value that is not
    a whole number, or a negative number, is invalid.
    Thousands commas are allowed, and an integral
    decimal such as "2.0" counts.
    """
    if text is None:
        return None, True
    cleaned = text.strip().replace(",", "")
    if not cleaned:
        return None, True
    try:
        value = int(cleaned)
    except ValueError:
        value = None
    if value is not None:
        if value < 0:
            return None, False
        return value, True
    try:
        number = Decimal(cleaned)
    except InvalidOperation:
        return None, False
    if number < 0 or number != number.to_integral_value():
        return None, False
    return int(number), True


def normalize_header(name):
    """Normalize a header cell for alias matching."""
    cleaned = name.strip().lower().lstrip("\ufeff")
    cleaned = cleaned.replace("_", " ").replace("-", " ")
    cleaned = cleaned.replace("(", " ").replace(")", " ")
    return " ".join(cleaned.split())


def normalize_word(text):
    """Lowercase and drop every non-alphanumeric character."""
    if text is None:
        return ""
    return "".join(char for char in text.strip().lower()
                   if char.isalnum())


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
        "max_fee_rate": DEFAULT_MAX_FEE_RATE,
        "leak_count": DEFAULT_LEAK_COUNT,
        "leak_max_amount": DEFAULT_LEAK_MAX_AMOUNT,
        "max_examples": DEFAULT_MAX_EXAMPLES,
        "verbose": False,
    }


def is_principal(line):
    """Return True for an item price principal line."""
    return normalize_word(line["amount_description"]) == "principal"


def is_fee(line):
    """Return True for a fee line by type or description."""
    if "fee" in normalize_word(line["amount_type"]):
        return True
    description = normalize_word(line["amount_description"])
    if description in FEE_DESCRIPTIONS:
        return True
    return description.endswith("fee") or description == "commission"


def is_refund(line):
    """Return True for a refund transaction line."""
    return "refund" in normalize_label(line["transaction_type"])


def is_order(line):
    """Return True for an order transaction line."""
    label = normalize_label(line["transaction_type"])
    return label == "order" or label.startswith("order ")


def is_chargeback(line):
    """Return True for a chargeback line by type or description."""
    return ("chargeback" in normalize_word(line["transaction_type"])
            or "chargeback" in normalize_word(
                line["amount_description"]))


def is_reserve(line):
    """Return True for a reserve hold or release line."""
    return ("reserve" in normalize_word(line["transaction_type"])
            or "reserve" in normalize_word(
                line["amount_description"])
            or "reserve" in normalize_word(line["amount_type"]))


def is_adjustment(line):
    """Return True for an adjustment or reimbursement line."""
    words = (normalize_word(line["transaction_type"])
             + normalize_word(line["amount_description"])
             + normalize_word(line["amount_type"]))
    return "adjustment" in words or "reimbursement" in words


def detect_delimiter(header_line):
    """Pick the delimiter a header line is using.

    Amazon delivers the flat file tab separated, but
    sellers open it in a spreadsheet and save CSV, and
    some locales save semicolons. The delimiter that
    appears most in the header wins; ties go to tab,
    then comma.
    """
    counts = {delim: header_line.count(delim)
              for delim in ("\t", ",", ";", "|")}
    best = max(("\t", ",", ";", "|"),
               key=lambda delim: counts[delim])
    if counts[best] == 0:
        return ","
    return best


def parse_settlement_text(text, as_of):
    """Parse settlement text and return (lines, settlements, findings)."""
    stripped = text.lstrip("\ufeff")
    first_line = stripped.splitlines()[0] if stripped.splitlines() else ""
    reader = csv.reader(io.StringIO(stripped),
                        delimiter=detect_delimiter(first_line))
    return _parse_reader(reader, "<text>", as_of)


def parse_settlement(path, as_of):
    """Parse a settlement report file.

    Returns (lines, settlements, findings): detail
    lines, one record per settlement summary, and
    parse findings. Rows with the wrong number of
    fields are reported and skipped, never a crash.
    A UTF-8 BOM header is handled, the delimiter is
    auto-detected, extra columns are ignored, and
    the path "-" reads stdin.
    """
    if path == "-":
        text = sys.stdin.read()
        reader = csv.reader(
            io.StringIO(text),
            delimiter=detect_delimiter(
                text.splitlines()[0] if text.splitlines() else ""))
        return _parse_reader(reader, "stdin", as_of)
    try:
        with open(path, newline="", encoding="utf-8-sig") as handle:
            text = handle.read()
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    first_line = text.splitlines()[0] if text.splitlines() else ""
    reader = csv.reader(io.StringIO(text),
                        delimiter=detect_delimiter(first_line))
    return _parse_reader(reader, path, as_of)


def _parse_reader(reader, source, as_of):
    """Parse rows from a csv reader into lines and settlements."""
    findings = []
    lines = []
    settlements = {}
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("%s is empty, no header row found" % source)
    except csv.Error as exc:
        raise ValueError("%s is not a readable settlement file: %s"
                         % (source, exc))
    normalized = [normalize_header(name) for name in header]
    columns = {}
    for field, spellings in FIELD_HEADERS.items():
        for spelling in spellings:
            if spelling in normalized:
                columns[field] = normalized.index(spelling)
                break
    if "amount" not in columns or not (
            "transaction_type" in columns
            or "order_id" in columns
            or "amount_description" in columns):
        raise ValueError(
            "%s has no amount column with a transaction "
            "type, order id, or amount description column "
            "(header is: %s)"
            % (source, ", ".join(name.strip() for name in header)))

    def cell(row, field):
        index = columns.get(field)
        if index is None:
            return ""
        return row[index].strip()

    def settlement_record(settlement_id):
        record = settlements.setdefault(settlement_id, {
            "settlement_id": settlement_id,
            "start": None, "end": None, "deposit_date": None,
            "stated_totals": [], "currencies": Counter(),
            "summary_line": None,
        })
        return record

    # In the flat file the summary fields sit on the
    # first row of each settlement and the detail rows
    # below it leave them blank, so the current
    # settlement carries forward until a new summary
    # row appears.
    current_settlement = ""
    for line_number, row in enumerate(reader, start=2):
        if not row or all(not value.strip() for value in row):
            continue
        if len(row) != len(header):
            findings.append(Finding(
                "row %d" % line_number, "malformed-row", "error",
                "row has %d cells but the header has %d, so "
                "the columns have shifted and the row was "
                "skipped" % (len(row), len(header)),
                line=line_number))
            continue

        settlement_id = cell(row, "settlement_id")
        transaction_type = cell(row, "transaction_type")
        amount_text = cell(row, "amount")
        total_text = cell(row, "total_amount")
        total_value, total_valid = parse_money(total_text)
        is_summary = bool(total_text) and not transaction_type \
            and not amount_text
        if settlement_id:
            current_settlement = settlement_id
        effective_settlement = settlement_id or current_settlement
        record = settlement_record(effective_settlement)
        if total_text and not total_valid:
            findings.append(Finding(
                effective_settlement or "row %d" % line_number,
                "invalid-total-amount", "error",
                "stated total %r is not a readable amount"
                % total_text, line=line_number))
        elif total_value is not None:
            if total_value not in record["stated_totals"]:
                record["stated_totals"].append(total_value)
        for field, key in (("settlement_start", "start"),
                           ("settlement_end", "end"),
                           ("deposit_date", "deposit_date")):
            raw = cell(row, field)
            if raw and record[key] is None:
                parsed = parse_timestamp(raw)
                if parsed is None:
                    findings.append(Finding(
                        effective_settlement
                        or "row %d" % line_number,
                        "invalid-date", "error",
                        "%s %r is not a readable date"
                        % (field.replace("_", " "), raw),
                        line=line_number))
                else:
                    record[key] = parsed
        currency = cell(row, "currency").upper()
        if is_summary:
            record["summary_line"] = line_number
            continue

        amount, amount_valid = parse_money(amount_text)
        quantity, quantity_valid = parse_quantity(
            cell(row, "quantity"))
        posted_raw = cell(row, "posted_date") \
            or cell(row, "posted_datetime")
        posted = parse_timestamp(posted_raw) if posted_raw else None
        line = {
            "line": line_number,
            "settlement_id": effective_settlement,
            "transaction_type": transaction_type,
            "order_id": cell(row, "order_id"),
            "merchant_order_id": cell(row, "merchant_order_id"),
            "amount_type": cell(row, "amount_type"),
            "amount_description": cell(row, "amount_description"),
            "amount": amount,
            "amount_valid": amount_valid,
            "amount_raw": amount_text,
            "currency": currency,
            "fulfillment_id": cell(row, "fulfillment_id"),
            "marketplace": cell(row, "marketplace"),
            "posted_raw": posted_raw,
            "posted": posted,
            "sku": cell(row, "sku"),
            "quantity": quantity,
            "quantity_valid": quantity_valid,
            "quantity_raw": cell(row, "quantity"),
            "has_quantity_column": "quantity" in columns,
            "has_posted_column": ("posted_date" in columns
                                  or "posted_datetime" in columns),
            "has_sku_column": "sku" in columns,
            "has_currency_column": "currency" in columns,
        }
        if currency:
            record["currencies"][currency] += 1
        lines.append(line)
    return lines, settlements, findings


def _subject(line):
    """Return the finding subject for one detail line."""
    if line["order_id"]:
        return line["order_id"]
    if line["sku"]:
        return line["sku"]
    return "row %d" % line["line"]


def audit(lines, settlements, as_of, opts):
    """Audit parsed lines and return findings.

    Parse findings (malformed rows, unreadable stated
    totals and period dates) come from the parser;
    this covers every check that needs the whole file
    or one line judged against the audit options.
    """
    findings = []
    tolerance = opts["tolerance"]

    def add(subject, code, severity, message, line=None):
        findings.append(Finding(subject, code, severity,
                                message, line=line))

    # Per-line data quality and sign checks.
    for line in lines:
        subject = _subject(line)
        if not line["amount_valid"]:
            add(subject, "invalid-amount", "error",
                "amount %r is not a readable amount, so the "
                "line is left out of every total"
                % line["amount_raw"], line=line["line"])
        elif line["amount"] is None:
            add(subject, "missing-amount", "error",
                "detail line (%s / %s) has no amount, so it "
                "cannot be reconciled"
                % (line["amount_type"] or "no amount type",
                   line["amount_description"]
                   or "no description"),
                line=line["line"])
        elif line["amount"] == ZERO:
            add(subject, "zero-amount-line", "warning",
                "line (%s / %s) carries a zero amount"
                % (line["amount_type"] or "no amount type",
                   line["amount_description"]
                   or "no description"),
                line=line["line"])
        if not line["quantity_valid"]:
            add(subject, "invalid-quantity", "error",
                "quantity purchased %r is not a whole number"
                % line["quantity_raw"], line=line["line"])
        if line["posted_raw"] and line["posted"] is None:
            add(subject, "invalid-date", "error",
                "posted date %r is not a readable date"
                % line["posted_raw"], line=line["line"])
        elif line["has_posted_column"] and not line["posted_raw"]:
            add(subject, "missing-posted-date", "warning",
                "line (%s / %s) has no posted date, so it "
                "cannot be placed in the settlement period"
                % (line["amount_type"] or "no amount type",
                   line["amount_description"]
                   or "no description"),
                line=line["line"])

        label = normalize_label(line["transaction_type"])
        if label and not any(word in label
                             for word in KNOWN_TRANSACTION_WORDS):
            add(subject, "unknown-transaction-type", "warning",
                "transaction type %r is not one Amazon "
                "normally writes, so the line may be "
                "misclassified" % line["transaction_type"],
                line=line["line"])
        if (is_order(line) or is_refund(line)) \
                and not line["order_id"]:
            add(subject, "missing-order-id", "error",
                "%s line (%s / %s, amount %s) has no order "
                "id, so it cannot be matched to an order"
                % (line["transaction_type"],
                   line["amount_type"] or "no amount type",
                   line["amount_description"]
                   or "no description",
                   money_text(line["amount"])),
                line=line["line"])
        if is_chargeback(line) and not line["order_id"]:
            add(subject, "chargeback-no-order", "error",
                "chargeback of %s has no order id, so there "
                "is nothing to dispute it against"
                % money_text(line["amount"]),
                line=line["line"])
        if is_reserve(line) and line["amount"] is not None \
                and line["amount"] < ZERO:
            add(subject, "reserve-hold", "warning",
                "reserve hold of %s is being kept back from "
                "this payout" % money_text(-line["amount"]),
                line=line["line"])

        # Quantity only rides on the principal line in
        # the flat file; fee lines leave it blank, so
        # only principal lines are judged.
        if is_principal(line) and (is_order(line)
                                   or is_refund(line)):
            if line["has_sku_column"] and not line["sku"]:
                add(subject, "missing-sku", "warning",
                    "principal line for order %s has no SKU, "
                    "so its fees cannot be charged to a "
                    "product" % (line["order_id"] or "unknown"),
                    line=line["line"])
            if line["has_quantity_column"] \
                    and line["amount"] not in (None, ZERO) \
                    and (line["quantity"] is None
                         or line["quantity"] == 0):
                add(subject, "zero-quantity-amount", "warning",
                    "principal line for SKU %s carries amount "
                    "%s but quantity purchased is %s"
                    % (line["sku"] or "(no SKU)",
                       money_text(line["amount"]),
                       "missing" if line["quantity"] is None
                       else "0"),
                    line=line["line"])

        # Sign conventions: sales in, refunds and fees out.
        if line["amount"] is not None:
            if is_order(line) and is_principal(line) \
                    and line["amount"] < ZERO:
                add(subject, "sign-anomaly", "warning",
                    "order principal line is negative (%s), "
                    "which reads like a refund recorded as "
                    "an order" % money_text(line["amount"]),
                    line=line["line"])
            elif is_refund(line) and is_principal(line) \
                    and line["amount"] > ZERO:
                add(subject, "sign-anomaly", "warning",
                    "refund principal line is positive (%s), "
                    "which reads like a sale recorded as a "
                    "refund" % money_text(line["amount"]),
                    line=line["line"])
            elif is_order(line) and is_fee(line) \
                    and line["amount"] > ZERO:
                add(subject, "sign-anomaly", "warning",
                    "fee line %s on an order is positive (%s), "
                    "a fee credit outside a refund"
                    % (line["amount_description"],
                       money_text(line["amount"])),
                    line=line["line"])

        # Posted date against the audit date and the
        # settlement period. A future date is the error;
        # outside the period is the warning, and one
        # line never gets both.
        if line["posted"] is not None:
            if line["posted"].date() > as_of.date():
                add(subject, "future-posted-date", "error",
                    "posted date %s is after the audit date %s"
                    % (line["posted"].strftime("%Y-%m-%d"),
                       as_of.strftime("%Y-%m-%d")),
                    line=line["line"])
            else:
                record = settlements.get(line["settlement_id"], {})
                start = record.get("start")
                end = record.get("end")
                if start is not None and end is not None and (
                        line["posted"].date() < start.date()
                        or line["posted"].date() > end.date()):
                    add(subject, "outside-settlement-period",
                        "warning",
                        "posted date %s falls outside the "
                        "settlement period %s to %s"
                        % (line["posted"].strftime("%Y-%m-%d"),
                           start.strftime("%Y-%m-%d"),
                           end.strftime("%Y-%m-%d")),
                        line=line["line"])

    # Duplicate transaction lines: same order, amount
    # type, description, and amount. Lines with no
    # order id are left to the adjustment leak check,
    # because repeated account level lines are normal.
    seen = {}
    for line in lines:
        if not line["order_id"] or line["amount"] is None:
            continue
        key = (line["order_id"],
               normalize_word(line["amount_type"]),
               normalize_word(line["amount_description"]),
               line["amount"])
        if key in seen:
            add(line["order_id"], "duplicate-line", "error",
                "line duplicates row %d: same order, amount "
                "type %s, description %s, and amount %s"
                % (seen[key]["line"],
                   line["amount_type"] or "(blank)",
                   line["amount_description"] or "(blank)",
                   money_text(line["amount"])),
                line=line["line"])
        else:
            seen[key] = line

    # Refunds judged against the sale in the same file.
    sale_principal = defaultdict(lambda: ZERO)
    refund_principal = defaultdict(lambda: ZERO)
    first_refund_line = {}
    for line in lines:
        if not line["order_id"] or line["amount"] is None \
                or not is_principal(line):
            continue
        if is_order(line):
            sale_principal[line["order_id"]] += line["amount"]
        elif is_refund(line):
            refund_principal[line["order_id"]] += abs(line["amount"])
            first_refund_line.setdefault(line["order_id"], line)
    for order_id in sorted(refund_principal):
        refunded = refund_principal[order_id]
        sold = sale_principal.get(order_id)
        line = first_refund_line[order_id]
        if sold is None:
            add(order_id, "refund-no-sale", "warning",
                "refund principal of %s has no matching sale "
                "in this file; the sale may sit in an "
                "earlier settlement, but check it was not "
                "refunded twice" % money_text(refunded),
                line=line["line"])
        elif refunded > sold + tolerance:
            add(order_id, "refund-exceeds-sale", "error",
                "refunded principal %s is more than the "
                "original sale principal %s for this order"
                % (money_text(refunded), money_text(sold)),
                line=line["line"])

    # Fee rate per SKU: net fees as a share of item
    # price. Fee credits on refunds net against fees.
    sku_sales = defaultdict(lambda: ZERO)
    sku_fees = defaultdict(lambda: ZERO)
    first_fee_line = {}
    for line in lines:
        if not line["sku"] or line["amount"] is None:
            continue
        if is_order(line) and is_principal(line) \
                and line["amount"] > ZERO:
            sku_sales[line["sku"]] += line["amount"]
        elif is_fee(line):
            sku_fees[line["sku"]] -= line["amount"]
            first_fee_line.setdefault(line["sku"], line)
    for sku in sorted(sku_sales):
        sales = sku_sales[sku]
        fees = sku_fees.get(sku, ZERO)
        if sales <= ZERO or fees <= ZERO:
            continue
        rate = fees / sales
        if rate > opts["max_fee_rate"]:
            line = first_fee_line.get(sku)
            add(sku, "fee-rate-outlier", "warning",
                "fees of %s take %.1f%% of the %s item "
                "price for this SKU, over the %.1f%% limit"
                % (money_text(fees), float(rate * 100),
                   money_text(sales),
                   float(opts["max_fee_rate"] * 100)),
                line=line["line"] if line else None)

    # Repeated small adjustment lines: one is noise,
    # a run of them is a leak with a name.
    adjustment_groups = defaultdict(list)
    for line in lines:
        if is_adjustment(line) and line["amount"] is not None \
                and abs(line["amount"]) <= opts["leak_max_amount"]:
            key = normalize_word(line["amount_description"]) \
                or normalize_word(line["transaction_type"])
            adjustment_groups[key].append(line)
    for key in sorted(adjustment_groups):
        group = adjustment_groups[key]
        if len(group) >= opts["leak_count"] \
                and opts["leak_count"] > 0:
            total = sum((item["amount"] for item in group), ZERO)
            description = group[0]["amount_description"] \
                or group[0]["transaction_type"]
            add(description, "repeated-adjustment-leak",
                "warning",
                "%d small %s lines of %s or less add up to "
                "%s; a run of identical adjustments is "
                "usually a systematic leak, not noise"
                % (len(group), description,
                   money_text(opts["leak_max_amount"]),
                   money_text(total)),
                line=group[0]["line"])

    # Settlement level checks: stated total against the
    # sum of the detail lines, negative payout, and
    # mixed currencies inside one settlement.
    lines_by_settlement = defaultdict(list)
    for line in lines:
        lines_by_settlement[line["settlement_id"]].append(line)
    for settlement_id in sorted(settlements):
        record = settlements[settlement_id]
        group = lines_by_settlement.get(settlement_id, [])
        net = sum((item["amount"] for item in group
                   if item["amount"] is not None), ZERO)
        subject = settlement_id or "(no settlement id)"
        if len(record["stated_totals"]) > 1:
            add(subject, "conflicting-stated-total", "error",
                "settlement carries %d different stated "
                "totals (%s)"
                % (len(record["stated_totals"]),
                   ", ".join(money_text(value)
                             for value in record["stated_totals"])),
                line=record["summary_line"])
        elif record["stated_totals"]:
            stated = record["stated_totals"][0]
            difference = net - stated
            if abs(difference) > tolerance:
                add(subject, "settlement-total-mismatch",
                    "error",
                    "detail lines sum to %s but the stated "
                    "settlement total is %s, a difference "
                    "of %s"
                    % (money_text(net), money_text(stated),
                       money_text(difference)),
                    line=record["summary_line"])
            if stated < ZERO:
                add(subject, "negative-payout", "error",
                    "stated settlement total is %s, so this "
                    "period pays out nothing and the balance "
                    "is carried as debt" % money_text(stated),
                    line=record["summary_line"])
        elif group and net < ZERO:
            add(subject, "negative-payout", "error",
                "detail lines sum to %s with no stated "
                "total, so this period is under water"
                % money_text(net),
                line=group[0]["line"])
        if len(record["currencies"]) > 1:
            minority = min(record["currencies"].items(),
                           key=lambda item: item[1])[0]
            culprit = next(
                (item for item in group
                 if item["currency"] == minority), None)
            add(subject, "currency-mixing", "error",
                "settlement mixes currencies (%s), so its "
                "lines cannot be summed as one payout"
                % ", ".join(
                    "%s x%d" % (code, count)
                    for code, count in
                    record["currencies"].most_common()),
                line=culprit["line"] if culprit else
                record["summary_line"])
    return findings


def risk_level(score):
    """Return the risk level for a per-order risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def summarize(lines, settlements, findings):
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

    gross_sales = ZERO
    refunds = ZERO
    fees = ZERO
    net = ZERO
    for line in lines:
        if line["amount"] is None:
            continue
        net += line["amount"]
        if is_order(line) and is_principal(line) \
                and line["amount"] > ZERO:
            gross_sales += line["amount"]
        if is_refund(line) and is_principal(line):
            refunds += abs(line["amount"])
        if is_fee(line):
            fees -= line["amount"]
    stated_total = None
    stated_values = []
    for record in settlements.values():
        stated_values.extend(record["stated_totals"])
    if stated_values:
        stated_total = sum(stated_values, ZERO)

    fee_by_description = {}
    for line in lines:
        if is_fee(line) and line["amount"] is not None:
            description = line["amount_description"] \
                or "(no description)"
            entry = fee_by_description.setdefault(
                description,
                {"description": description, "total": ZERO,
                 "lines": 0})
            entry["total"] += line["amount"]
            entry["lines"] += 1
    fee_totals = sorted(
        fee_by_description.values(),
        key=lambda entry: (entry["total"], entry["description"]))
    for entry in fee_totals:
        entry["total"] = money_text(entry["total"])

    sku_sales = defaultdict(lambda: ZERO)
    for line in lines:
        if line["sku"] and line["amount"] is not None \
                and is_order(line) and is_principal(line) \
                and line["amount"] > ZERO:
            sku_sales[line["sku"]] += line["amount"]
    top_skus = [
        {"sku": sku, "sales": money_text(total)}
        for sku, total in sorted(
            sku_sales.items(),
            key=lambda item: (-item[1], item[0]))[:5]]

    per_settlement = []
    lines_by_settlement = defaultdict(list)
    for line in lines:
        lines_by_settlement[line["settlement_id"]].append(line)
    for settlement_id in sorted(settlements):
        record = settlements[settlement_id]
        group = lines_by_settlement.get(settlement_id, [])
        group_net = sum((item["amount"] for item in group
                         if item["amount"] is not None), ZERO)
        group_errors = sum(by_line[item["line"]][0]
                           for item in group)
        group_warnings = sum(by_line[item["line"]][1]
                             for item in group)
        if record["summary_line"] is not None:
            extra = by_line[record["summary_line"]]
            group_errors += extra[0]
            group_warnings += extra[1]
        per_settlement.append({
            "settlement_id": settlement_id or "(none)",
            "lines": len(group),
            "net": money_text(group_net),
            "stated_total": (
                money_text(record["stated_totals"][0])
                if len(record["stated_totals"]) == 1 else None),
            "currencies": dict(record["currencies"].most_common()),
            "errors": group_errors,
            "warnings": group_warnings,
        })

    orders = {}
    for line in lines:
        if not line["order_id"]:
            continue
        entry = orders.setdefault(line["order_id"], {
            "order_id": line["order_id"], "skus": set(),
            "lines": 0, "net": ZERO, "errors": 0,
            "warnings": 0})
        entry["lines"] += 1
        if line["sku"]:
            entry["skus"].add(line["sku"])
        if line["amount"] is not None:
            entry["net"] += line["amount"]
        entry["errors"] += by_line[line["line"]][0]
        entry["warnings"] += by_line[line["line"]][1]
    per_order = []
    for entry in orders.values():
        score = 10 * entry["errors"] + 3 * entry["warnings"]
        per_order.append({
            "order_id": entry["order_id"],
            "skus": sorted(entry["skus"]),
            "lines": entry["lines"],
            "net": money_text(entry["net"]),
            "errors": entry["errors"],
            "warnings": entry["warnings"],
            "score": score,
            "risk": risk_level(score),
        })
    per_order.sort(key=lambda entry: (-entry["score"],
                                      entry["order_id"]))

    transaction_counts = Counter(
        normalize_label(line["transaction_type"]) or "(blank)"
        for line in lines)
    amount_type_counts = Counter(
        line["amount_type"] or "(blank)" for line in lines)
    currency_counts = Counter(
        line["currency"] for line in lines if line["currency"])
    fulfillment_counts = Counter(
        line["fulfillment_id"] for line in lines
        if line["fulfillment_id"])

    denom = max(len(lines), 1)
    health = max(0, 100 - (100 * len(errors)
                           + 20 * len(warnings)) // denom)
    by_code = Counter(item.code for item in findings)
    refund_rate = None
    if gross_sales > ZERO:
        refund_rate = round(float(refunds / gross_sales * 100), 1)
    fee_rate = None
    if gross_sales > ZERO:
        fee_rate = round(float(fees / gross_sales * 100), 1)
    return {
        "lines": len(lines),
        "settlements": len(settlements),
        "orders": len(orders),
        "skus": len({line["sku"] for line in lines if line["sku"]}),
        "findings": len(findings),
        "errors": len(errors),
        "warnings": len(warnings),
        "health_score": health,
        "gross_sales": money_text(gross_sales),
        "refunds": money_text(refunds),
        "fees": money_text(fees),
        "net_total": money_text(net),
        "stated_total": (money_text(stated_total)
                         if stated_total is not None else None),
        "refund_rate_percent": refund_rate,
        "fee_rate_percent": fee_rate,
        "transaction_counts": dict(transaction_counts.most_common()),
        "amount_type_counts": dict(amount_type_counts.most_common()),
        "currency_counts": dict(currency_counts.most_common()),
        "fulfillment_counts": dict(
            fulfillment_counts.most_common()),
        "fee_totals_by_description": fee_totals,
        "top_skus_by_sales": top_skus,
        "per_settlement": per_settlement,
        "per_order": per_order,
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts, as_of):
    """Render the text report."""
    lines = []
    lines.append("amazon-settlement-doctor %s" % VERSION)
    lines.append(
        "Lines: %d  Settlements: %d  Orders: %d  SKUs: %d"
        % (summary["lines"], summary["settlements"],
           summary["orders"], summary["skus"]))
    lines.append(
        "Audit date: %s  Tolerance: %s  Max fee rate: %.1f%%"
        % (as_of.strftime("%Y-%m-%d %H:%M"),
           money_text(opts["tolerance"]),
           float(opts["max_fee_rate"] * 100)))
    lines.append("Health score: %d/100" % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append(
        "Gross sales: %s  Refunds: %s  Fees: %s  Net: %s"
        % (summary["gross_sales"], summary["refunds"],
           summary["fees"], summary["net_total"]))
    if summary["stated_total"] is not None:
        lines.append("Stated total: %s" % summary["stated_total"])
    if summary["refund_rate_percent"] is not None:
        lines.append(
            "Refund rate: %.1f%% of gross sales  "
            "Fee rate: %.1f%% of gross sales"
            % (summary["refund_rate_percent"],
               summary["fee_rate_percent"]))
    if summary["currency_counts"]:
        lines.append("Currencies: %s" % ", ".join(
            "%s x%d" % (code, count)
            for code, count in summary["currency_counts"].items()))
    lines.append("")
    lines.append("Transaction types:")
    for name, count in summary["transaction_counts"].items():
        lines.append("  %-24s %d" % (name[:24], count))
    lines.append("Amount types:")
    for name, count in summary["amount_type_counts"].items():
        lines.append("  %-24s %d" % (name[:24], count))
    if summary["fulfillment_counts"]:
        lines.append("Fulfillment:")
        for name, count in summary["fulfillment_counts"].items():
            lines.append("  %-24s %d" % (name[:24], count))
    if summary["fee_totals_by_description"]:
        lines.append("")
        lines.append("Fee totals by description (largest first):")
        lines.append("%-32s %10s %6s"
                     % ("description", "total", "lines"))
        for entry in summary["fee_totals_by_description"]:
            lines.append("%-32s %10s %6d"
                         % (entry["description"][:32],
                            entry["total"], entry["lines"]))
    if summary["top_skus_by_sales"]:
        lines.append("")
        lines.append("Top SKUs by sales:")
        for entry in summary["top_skus_by_sales"]:
            lines.append("  %s: %s" % (entry["sku"], entry["sales"]))
    lines.append("")
    lines.append("Per-settlement table:")
    lines.append("%-20s %6s %10s %10s %6s %8s"
                 % ("settlement", "lines", "net", "stated",
                    "errors", "warnings"))
    for entry in summary["per_settlement"]:
        lines.append("%-20s %6d %10s %10s %6d %8d"
                     % (entry["settlement_id"][:20],
                        entry["lines"], entry["net"],
                        entry["stated_total"] or "-",
                        entry["errors"], entry["warnings"]))
    if summary["per_order"]:
        lines.append("")
        lines.append("Per-order health table (riskiest first):")
        lines.append("%-20s %-16s %6s %10s %6s %8s %5s %-6s"
                     % ("order", "sku", "lines", "net",
                        "errors", "warnings", "score", "risk"))
        for entry in summary["per_order"]:
            sku_text = ",".join(entry["skus"]) or "-"
            lines.append("%-20s %-16s %6d %10s %6d %8d %5d %-6s"
                         % (entry["order_id"][:20],
                            sku_text[:16], entry["lines"],
                            entry["net"], entry["errors"],
                            entry["warnings"], entry["score"],
                            entry["risk"]))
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
        lines.append("No findings. This settlement is clean.")
    return "\n".join(lines) + "\n"


def render_json(summary, findings, as_of):
    """Render the JSON report. Money stays exact strings."""
    report = {
        "tool": "amazon-settlement-doctor",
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
        return Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(
            "%r is not a number" % text)


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="amazon-settlement-doctor",
        description="Audit an Amazon Seller Central "
                    "settlement report (flat file V2, "
                    "TSV or CSV) for totals that do not "
                    "add up, duplicate lines, over "
                    "refunds, fee rate outliers, reserve "
                    "holds, and repeated small "
                    "adjustment leaks.")
    parser.add_argument("settlement_file",
                        help="settlement report to audit, "
                        "or - to read from stdin")
    parser.add_argument(
        "--format", choices=["text", "json", "csv"],
        default="text",
        help="report format; csv is one finding per row "
        "(default: text)")
    parser.add_argument(
        "--tolerance", type=_decimal_arg,
        default=DEFAULT_TOLERANCE,
        help="money difference allowed before a total "
        "or refund mismatch is flagged (default: 0.01)")
    parser.add_argument(
        "--max-fee-rate", type=_decimal_arg,
        default=DEFAULT_MAX_FEE_RATE,
        help="fees as a share of item price above which "
        "a SKU is flagged, as a fraction (default: 0.50)")
    parser.add_argument(
        "--leak-count", type=int, default=DEFAULT_LEAK_COUNT,
        help="repeated small adjustment lines of one "
        "description before a leak is flagged; 0 "
        "switches the check off (default: 3)")
    parser.add_argument(
        "--leak-max-amount", type=_decimal_arg,
        default=DEFAULT_LEAK_MAX_AMOUNT,
        help="largest absolute amount that still counts "
        "as a small adjustment line (default: 5.00)")
    parser.add_argument(
        "--as-of", default=None,
        help="date to compare posted dates against, for "
        "example 2026-12-19 (default: now)")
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
                        version="amazon-settlement-doctor "
                        + VERSION)
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    for name, value in (("--tolerance", args.tolerance),
                        ("--max-fee-rate", args.max_fee_rate),
                        ("--leak-max-amount",
                         args.leak_max_amount)):
        if value < ZERO:
            print("error: %s must be at least 0" % name,
                  file=sys.stderr)
            return 2
    for name, value in (("--leak-count", args.leak_count),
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
        "max_fee_rate": args.max_fee_rate,
        "leak_count": args.leak_count,
        "leak_max_amount": args.leak_max_amount,
        "max_examples": args.max_examples,
        "verbose": args.verbose,
    })
    try:
        lines, settlements, findings = parse_settlement(
            args.settlement_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(lines, settlements, as_of, opts))
    summary = summarize(lines, settlements, findings)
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
