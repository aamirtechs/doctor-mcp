"""PayPal activity download audit CLI.

Reads a PayPal activity download CSV (date, time, time
zone, name, type or description, status, currency,
gross, fee, net, transaction id, reference transaction
id, invoice number, and balance or balance impact) and
audits it for the contradictions sellers and bookkeepers
find months later in a spreadsheet: gross and fee not
adding up to net, duplicate transaction ids and exact
duplicate rows, refunds that reference no original or
exceed it, fee rates far above the expected percentage
plus fixed fee, held, pending, and reversed rows that
never resolved, currency conversion rates that jump
away from the other conversions that day, a running
balance below zero or one that does not move by the
row net, sales missing an invoice number when most
sales carry one, repeat chargebacks from one
counterparty, status contradictions such as a denied
row carrying money or a completed row netting zero on
a nonzero fee, and large round withdrawals that read
like owner draws nobody labelled.

PayPal shows the activity as recorded. This tool audits
the file itself, locally, with no account, no API token,
and no network, which matters when the file carries
every buyer name, email address, and amount the store
took in a period.

Fee sign convention: PayPal writes the fee as a
negative amount on a sale (gross 100.00, fee -3.98, net
96.02, so gross plus fee equals net). Some spreadsheet
copies and older exports write the fee as a positive
amount (gross 100.00, fee 3.98, net 96.02, so gross
minus fee equals net). Both are accepted: on a row with
positive gross the expected net is gross minus the
absolute fee, and on a row with negative gross (a
refund or reversal) the fee is normally a credit, so
the expected net is gross plus the signed fee. A row
whose net matches neither reading within tolerance is
flagged.

Money is Decimal end to end, never float, so a one cent
difference is a real cent and not rounding noise. Each
problem is a finding with a subject (a transaction id, a
counterparty, or a row number), a check code, a severity
(error or warning), and a message. Errors are rows that
are wrong or money that does not add up; warnings are
patterns worth investigating, several of which have
innocent explanations in a neighbouring download
period. By default the run exits 1 when any error is
found; --strict also fails on warnings, and --fail-on
never makes the run report only.

A bad row is reported as a finding and the row is still
audited on the fields that did parse, so one bad row
never crashes the run.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 paypal_transaction_doctor.py activity.csv
    python3 paypal_transaction_doctor.py activity.csv --json --check
    python3 paypal_transaction_doctor.py activity.csv --as-of 2026-12-20 --fee-rate 0.0349 --fee-fixed 0.49
    cat activity.csv | python3 paypal_transaction_doctor.py -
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
DEFAULT_FEE_RATE = Decimal("0.0349")
DEFAULT_FEE_FIXED = Decimal("0.49")
DEFAULT_FX_TOLERANCE = Decimal("0.05")
DEFAULT_LARGE_TRANSFER = Decimal("1000")
DEFAULT_STALE_DAYS = 21
DEFAULT_MAX_EXAMPLES = 5

CENT = Decimal("0.01")
ZERO = Decimal("0")

KNOWN_STATUSES = (
    "completed", "pending", "denied", "failed",
    "refunded", "partially refunded", "reversed",
    "canceled", "cancelled", "expired", "on hold",
    "held", "processing", "uncleared", "under review",
    "removed", "voided", "created", "settled",
    "cleared", "confirmed", "disputed", "memo",
    "placed", "in progress", "returned", "charged back",
)

UNRESOLVED_STATUSES = (
    "pending", "on hold", "held", "uncleared",
    "processing", "under review", "placed",
    "in progress", "created",
)

DEAD_STATUSES = (
    "denied", "failed", "canceled", "cancelled",
    "expired", "voided", "removed",
)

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
# so "Transaction ID", "transaction_id", and
# "Transaction Id" all match. PayPal has shipped several
# activity layouts over the years (Name/Type/Status in
# the older download, Description in the newer one), so
# the alias lists cover both.
FIELD_HEADERS = {
    "date": ("date", "transaction date", "posted date",
             "activity date"),
    "time": ("time", "transaction time"),
    "time_zone": ("time zone", "timezone", "tz"),
    "name": ("name", "counterparty", "counterparty name",
             "buyer name", "sender name", "recipient name"),
    "type": ("type", "transaction type", "description",
             "transaction description", "activity type"),
    "description": ("description", "transaction description",
                    "note", "item title"),
    "status": ("status", "transaction status",
               "payment status"),
    "currency": ("currency", "currency code"),
    "gross": ("gross", "gross amount", "amount",
              "gross amount amount"),
    "fee": ("fee", "fee amount", "paypal fee",
            "transaction fee"),
    "net": ("net", "net amount"),
    "from_email": ("from email address", "from email",
                   "sender email", "buyer email"),
    "to_email": ("to email address", "to email",
                 "recipient email"),
    "transaction_id": ("transaction id", "txn id",
                       "transactionid", "id"),
    "reference_id": ("reference txn id",
                     "reference transaction id",
                     "reference id", "related transaction id",
                     "parent transaction id"),
    "invoice": ("invoice number", "invoice id",
                "invoice", "custom number"),
    "balance": ("balance", "running balance",
                "balance amount"),
    "balance_impact": ("balance impact",),
    "item_title": ("item title", "item name"),
}


class Finding:
    """One audit finding.

    subject is a transaction id, a counterparty name, or
    a row label when nothing better is recorded; code is
    the check code, for example "net-mismatch". line is
    the source line number when the finding belongs to
    one row.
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
    trailing Z is handled), PayPal's US activity form
    (month first slash dates, as PayPal US writes them),
    a trailing zone abbreviation such as PST, plus a few
    common export formats. A naive timestamp is read as
    UTC; the activity time zone column is not applied,
    because day level checks do not need it. Returns
    None for an empty string or a value that matches no
    known format, so callers can report it instead of
    crashing.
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
    """Combine the activity date and time columns.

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
    code, a trailing minus, accounting parentheses for
    negatives, and the European decimal comma form
    (1.234,56 or 12,34) that semicolon locale exports
    produce. NaN and Infinity are invalid. The value is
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
    cleaned = re.sub(
        r"^(USD|EUR|GBP|CAD|AUD|JPY|CHF|[$£€¥])\s*",
        "", cleaned, flags=re.IGNORECASE)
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
        "fee_rate": DEFAULT_FEE_RATE,
        "fee_fixed": DEFAULT_FEE_FIXED,
        "fx_tolerance": DEFAULT_FX_TOLERANCE,
        "large_transfer": DEFAULT_LARGE_TRANSFER,
        "stale_days": DEFAULT_STALE_DAYS,
        "max_examples": DEFAULT_MAX_EXAMPLES,
        "verbose": False,
    }


def _label(row):
    """Type plus description as one normalized label."""
    return normalize_label(
        (row.get("type") or "") + " "
        + (row.get("description") or ""))


def is_refund(row):
    """Return True for a refund row by type or description."""
    return "refund" in _label(row)


def is_chargeback(row):
    """Return True for a chargeback or dispute row."""
    label = _label(row)
    return "chargeback" in label or "dispute" in label \
        or "charged back" in normalize_label(row.get("status"))


def is_conversion(row):
    """Return True for a currency conversion row."""
    label = _label(row)
    return "currency conversion" in label \
        or "foreign exchange" in label \
        or "exchange rate" in label


def is_transfer(row):
    """Return True for a withdrawal or bank transfer row."""
    label = _label(row)
    return "withdrawal" in label or "bank transfer" in label \
        or "transfer to bank" in label \
        or "general transfer" in label


def is_sale(row):
    """Return True for a positive gross payment received row.

    A sale is money in that is not a refund, conversion,
    transfer, or chargeback, typed as a payment or left
    untyped. Payments sent (money out) never count.
    """
    if row.get("gross") is None or row["gross"] <= ZERO:
        return False
    if is_refund(row) or is_conversion(row) \
            or is_transfer(row) or is_chargeback(row):
        return False
    label = _label(row)
    if "payment sent" in label or "sent payment" in label:
        return False
    return True


def is_completed(row):
    """Return True when the status reads completed or blank.

    A blank status is treated as settled for money
    checks, because several PayPal layouts omit the
    column; the missing status warning covers the gap
    when the column exists but the cell is blank.
    """
    status = normalize_label(row.get("status"))
    return status in ("", "completed", "cleared",
                      "confirmed", "settled", "refunded",
                      "partially refunded")


def counterparty(row):
    """Return the counterparty name or email, or empty."""
    return (row.get("name") or row.get("from_email")
            or row.get("to_email") or "").strip()


def fee_cost(row):
    """Return the fee as a cost: positive means money kept.

    On a sale the fee is a cost whichever sign the export
    wrote it with. On a negative gross row the signed
    fee is normally a credit, so a positive fee is a
    negative cost and a negative fee (a chargeback fee,
    say) is a positive cost.
    """
    fee = row.get("fee")
    if fee is None:
        return None
    gross = row.get("gross")
    if gross is not None and gross < ZERO:
        return -fee
    return abs(fee)


def expected_net(row):
    """Return the net the gross and fee imply, or None.

    Positive gross: gross minus the absolute fee, which
    accepts both fee sign conventions. Negative gross:
    gross plus the signed fee, because the fee on a
    refund is a credit back. Zero gross: minus the
    absolute fee.
    """
    gross = row.get("gross")
    fee = row.get("fee")
    if gross is None or fee is None:
        return None
    if gross < ZERO:
        return gross + fee
    return gross - abs(fee)


def detect_delimiter(header_line):
    """Pick the delimiter a header line is using.

    PayPal delivers comma separated files, but sellers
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


def parse_activity_text(text, as_of):
    """Parse activity text and return (rows, findings)."""
    stripped = text.lstrip("\ufeff")
    first_line = stripped.splitlines()[0] if stripped.splitlines() else ""
    reader = csv.reader(io.StringIO(stripped),
                        delimiter=detect_delimiter(first_line))
    return _parse_reader(reader, "<text>", as_of)


def parse_activity(path, as_of):
    """Parse a PayPal activity download file.

    Returns (rows, findings): one record per data row
    and parse findings. Rows with the wrong number of
    fields are reported and skipped, never a crash. A
    UTF-8 BOM header is handled, the delimiter is
    auto-detected, extra columns are ignored, and the
    path "-" reads stdin.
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
    """Parse rows from a csv reader into activity rows."""
    findings = []
    rows = []
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("%s is empty, no header row found" % source)
    except csv.Error as exc:
        raise ValueError(
            "%s is not a readable activity file: %s"
            % (source, exc))
    normalized = [normalize_header(name) for name in header]
    columns = {}
    for field, spellings in FIELD_HEADERS.items():
        for spelling in spellings:
            if spelling in normalized:
                columns[field] = normalized.index(spelling)
                break
    if "gross" not in columns or not (
            "net" in columns or "transaction_id" in columns
            or "date" in columns or "type" in columns):
        raise ValueError(
            "%s has no gross column with a net, "
            "transaction id, date, or type column "
            "(header is: %s)"
            % (source, ", ".join(name.strip() for name in header)))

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
        gross, gross_valid = parse_money(cell(row, "gross"))
        fee, fee_valid = parse_money(cell(row, "fee"))
        net, net_valid = parse_money(cell(row, "net"))
        balance, balance_valid = parse_money(
            cell(row, "balance"))
        impact_raw = cell(row, "balance_impact")
        impact_kind = ""
        impact_amount = None
        impact_valid = True
        if impact_raw:
            lowered = impact_raw.strip().lower()
            if lowered in ("credit", "debit", "memo"):
                impact_kind = lowered
            else:
                impact_amount, impact_valid = parse_money(
                    impact_raw)
        record = {
            "line": line_number,
            "date_raw": cell(row, "date"),
            "time_raw": cell(row, "time"),
            "time_zone": cell(row, "time_zone"),
            "when": when,
            "date_ok": date_ok,
            "name": cell(row, "name"),
            "type": cell(row, "type"),
            "description": cell(row, "description"),
            "status": cell(row, "status"),
            "currency": cell(row, "currency").upper(),
            "gross": gross,
            "gross_valid": gross_valid,
            "gross_raw": cell(row, "gross"),
            "fee": fee,
            "fee_valid": fee_valid,
            "fee_raw": cell(row, "fee"),
            "net": net,
            "net_valid": net_valid,
            "net_raw": cell(row, "net"),
            "from_email": cell(row, "from_email"),
            "to_email": cell(row, "to_email"),
            "transaction_id": cell(row, "transaction_id"),
            "reference_id": cell(row, "reference_id"),
            "invoice": cell(row, "invoice"),
            "balance": balance,
            "balance_valid": balance_valid,
            "balance_raw": cell(row, "balance"),
            "balance_impact_raw": impact_raw,
            "balance_impact_kind": impact_kind,
            "balance_impact_amount": impact_amount,
            "balance_impact_valid": impact_valid,
            "has_date_column": "date" in columns,
            "has_status_column": "status" in columns,
            "has_type_column": "type" in columns,
            "has_currency_column": "currency" in columns,
            "has_fee_column": "fee" in columns,
            "has_net_column": "net" in columns,
            "has_id_column": "transaction_id" in columns,
            "has_invoice_column": "invoice" in columns,
            "has_balance_column": "balance" in columns,
            "has_impact_column": "balance_impact" in columns,
            "has_counterparty_column": (
                "name" in columns or "from_email" in columns
                or "to_email" in columns),
        }
        rows.append(record)
    return rows, findings


def _subject(row):
    """Return the finding subject for one row."""
    if row["transaction_id"]:
        return row["transaction_id"]
    if counterparty(row):
        return counterparty(row)
    return "row %d" % row["line"]


def audit(rows, as_of, opts):
    """Audit parsed rows and return findings.

    Parse findings (malformed rows) come from the
    parser; this covers every check that needs the
    whole file or one row judged against the options.
    """
    findings = []
    tolerance = opts["tolerance"]

    def add(subject, code, severity, message, line=None):
        findings.append(Finding(subject, code, severity,
                                message, line=line))

    by_id = {}
    for row in rows:
        if row["transaction_id"]:
            by_id.setdefault(row["transaction_id"], row)

    # Per-row data quality, money, and status checks.
    for row in rows:
        subject = _subject(row)
        line = row["line"]
        for field in ("gross", "fee", "net", "balance"):
            if not row[field + "_valid"]:
                add(subject, "invalid-amount", "error",
                    "%s %r is not a readable amount, so the "
                    "row is left out of that total"
                    % (field, row[field + "_raw"]), line=line)
        if not row["balance_impact_valid"]:
            add(subject, "invalid-amount", "error",
                "balance impact %r is not a readable amount "
                "or Credit, Debit, or Memo"
                % row["balance_impact_raw"], line=line)
        if row["gross_valid"] and row["gross"] is None:
            add(subject, "missing-amount", "error",
                "row (%s) has no gross amount, so it cannot "
                "be reconciled"
                % (row["type"] or "no type"), line=line)
        if row["has_net_column"] and row["net_valid"] \
                and row["net"] is None:
            add(subject, "missing-amount", "error",
                "row (%s, gross %s) has no net amount"
                % (row["type"] or "no type",
                   money_text(row["gross"])), line=line)
        if row["has_fee_column"] and row["fee_valid"] \
                and row["fee"] is None and is_sale(row):
            add(subject, "missing-fee", "warning",
                "sale of %s has no fee recorded, so the net "
                "cannot be checked against the gross"
                % money_text(row["gross"]), line=line)

        # Gross and fee against net, both fee sign
        # conventions accepted (see the module docstring).
        expected = expected_net(row)
        if expected is not None and row["net"] is not None:
            difference = row["net"] - expected
            if abs(difference) > tolerance:
                add(subject, "net-mismatch", "error",
                    "gross %s with fee %s implies net %s but "
                    "the row says net %s, a difference of %s"
                    % (money_text(row["gross"]),
                       money_text(row["fee"]),
                       money_text(expected),
                       money_text(row["net"]),
                       money_text(difference)), line=line)

        if row["has_id_column"] and not row["transaction_id"]:
            money_row = row["gross"] not in (None, ZERO)
            add(subject, "missing-transaction-id",
                "error" if money_row else "warning",
                "row (%s, gross %s) has no transaction id, "
                "so it cannot be matched to anything"
                % (row["type"] or "no type",
                   money_text(row["gross"])), line=line)
        if row["reference_id"] and row["transaction_id"] \
                and row["reference_id"] == row["transaction_id"]:
            add(subject, "self-reference", "error",
                "reference transaction id equals its own "
                "transaction id", line=line)

        if row["has_date_column"]:
            if not row["date_raw"]:
                add(subject, "missing-date", "error",
                    "row (%s, gross %s) has no date, so it "
                    "cannot be placed in a period"
                    % (row["type"] or "no type",
                       money_text(row["gross"])), line=line)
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

        if row["has_currency_column"]:
            if not row["currency"]:
                add(subject, "missing-currency", "warning",
                    "row (%s, gross %s) has no currency"
                    % (row["type"] or "no type",
                       money_text(row["gross"])), line=line)
            elif not re.fullmatch(r"[A-Z]{3}", row["currency"]):
                add(subject, "invalid-currency", "warning",
                    "currency %r is not a three letter code"
                    % row["currency"], line=line)
        if row["has_status_column"] and not row["status"] \
                and row["gross"] not in (None, ZERO):
            add(subject, "missing-status", "warning",
                "row (%s, gross %s) has no status"
                % (row["type"] or "no type",
                   money_text(row["gross"])), line=line)
        if row["has_type_column"] and not row["type"] \
                and row["gross"] not in (None, ZERO):
            add(subject, "missing-type", "warning",
                "row with gross %s has no type"
                % money_text(row["gross"]), line=line)

        status = normalize_label(row["status"])
        if status and status not in KNOWN_STATUSES:
            add(subject, "unknown-status", "warning",
                "status %r is not one PayPal normally "
                "writes, so the row may be misclassified"
                % row["status"], line=line)
        if status in UNRESOLVED_STATUSES:
            age = ""
            if row["when"] is not None:
                days = (as_of.date() - row["when"].date()).days
                if days > opts["stale_days"]:
                    age = (", %d days old at the audit date, "
                           "past the %d day stale limit"
                           % (days, opts["stale_days"]))
                elif days >= 0:
                    age = ", %d days old at the audit date" % days
            add(subject, "unresolved-status", "warning",
                "status is %s on gross %s%s; held or "
                "pending money that never resolves is "
                "easy to lose track of"
                % (row["status"], money_text(row["gross"]),
                   age), line=line)
        if status == "reversed":
            add(subject, "reversed-transaction", "warning",
                "transaction was reversed (gross %s, net "
                "%s); check the original sale was not "
                "also refunded"
                % (money_text(row["gross"]),
                   money_text(row["net"])), line=line)
        if status in DEAD_STATUSES and row["net"] is not None \
                and abs(row["net"]) > tolerance:
            add(subject, "status-contradiction", "error",
                "status is %s but the row carries net %s, "
                "so money moved on a dead transaction"
                % (row["status"], money_text(row["net"])),
                line=line)
        if status == "completed" and row["gross"] == ZERO \
                and row["fee"] not in (None, ZERO):
            add(subject, "status-contradiction", "error",
                "completed row has zero gross but a fee of "
                "%s, so the fee has nothing to attach to"
                % money_text(row["fee"]), line=line)
        elif status == "completed" and row["net"] == ZERO \
                and row["gross"] not in (None, ZERO) \
                and row["fee"] not in (None, ZERO):
            add(subject, "zero-net-completed", "warning",
                "completed row grosses %s and nets zero "
                "after a fee of %s; check the fee really "
                "ate the whole payment"
                % (money_text(row["gross"]),
                   money_text(row["fee"])), line=line)
        if row["gross"] == ZERO and row["net"] == ZERO \
                and row["fee"] in (None, ZERO) \
                and row["balance_impact_kind"] != "memo":
            add(subject, "zero-amount-row", "warning",
                "row (%s) carries no money at all"
                % (row["type"] or "no type"), line=line)

        if (is_sale(row) or is_refund(row)
                or is_chargeback(row)) \
                and row["has_counterparty_column"] \
                and not counterparty(row):
            add(subject, "missing-counterparty", "warning",
                "%s row of %s names no counterparty"
                % (row["type"] or "payment",
                   money_text(row["gross"])), line=line)

        # Fee larger than the sale itself.
        cost = fee_cost(row)
        if is_sale(row) and cost is not None \
                and cost > row["gross"] + tolerance:
            add(subject, "fee-exceeds-gross", "error",
                "fee of %s is more than the gross %s, so "
                "the sale nets negative"
                % (money_text(cost),
                   money_text(row["gross"])), line=line)

        # Balance impact against the net sign and amount.
        kind = row["balance_impact_kind"]
        if kind == "credit" and row["net"] is not None \
                and row["net"] < -tolerance:
            add(subject, "balance-impact-mismatch",
                "warning",
                "balance impact says Credit but net is %s"
                % money_text(row["net"]), line=line)
        elif kind == "debit" and row["net"] is not None \
                and row["net"] > tolerance:
            add(subject, "balance-impact-mismatch",
                "warning",
                "balance impact says Debit but net is %s"
                % money_text(row["net"]), line=line)
        elif kind == "memo" and status == "completed" \
                and row["net"] not in (None, ZERO):
            add(subject, "balance-impact-mismatch",
                "warning",
                "balance impact says Memo but the row is "
                "completed with net %s, so the balance "
                "should have moved"
                % money_text(row["net"]), line=line)
        impact_amount = row["balance_impact_amount"]
        if impact_amount is not None and row["net"] is not None \
                and abs(impact_amount - row["net"]) > tolerance:
            add(subject, "balance-impact-mismatch", "error",
                "balance impact amount %s does not equal "
                "net %s"
                % (money_text(impact_amount),
                   money_text(row["net"])), line=line)

        if row["balance"] is not None and row["balance"] < ZERO:
            add(subject, "negative-balance", "error",
                "running balance is %s after this row, so "
                "the account is under water"
                % money_text(row["balance"]), line=line)

        # Large round withdrawals: the owner draw smell.
        if is_transfer(row) and row["gross"] is not None:
            amount = abs(row["gross"])
            if amount >= opts["large_transfer"] \
                    and amount % Decimal("100") == ZERO \
                    and amount > ZERO:
                add(subject, "large-round-transfer",
                    "warning",
                    "%s of %s is large and exactly round, "
                    "the shape of an unlabelled owner draw; "
                    "label it before the bookkeeper asks"
                    % (row["type"] or "transfer",
                       money_text(row["gross"])), line=line)

    # Duplicate transaction ids. Conversion legs that
    # share one id across two currencies are one
    # conversion recorded twice, not a duplicate.
    id_groups = defaultdict(list)
    for row in rows:
        if row["transaction_id"]:
            id_groups[row["transaction_id"]].append(row)
    for txn_id in sorted(id_groups):
        group = id_groups[txn_id]
        if len(group) < 2:
            continue
        if all(is_conversion(item) for item in group) \
                and len({item["currency"]
                         for item in group}) == len(group):
            continue
        for extra in group[1:]:
            add(txn_id, "duplicate-transaction-id", "error",
                "transaction id already appears on row %d; "
                "the same transaction recorded twice "
                "double counts its money"
                % group[0]["line"], line=extra["line"])

    # Exact duplicate rows under different ids.
    seen_rows = {}
    for row in rows:
        if not row["transaction_id"]:
            continue
        key = (
            row["date_raw"], row["time_raw"],
            normalize_label(counterparty(row)),
            normalize_label(row["type"]),
            normalize_label(row["status"]),
            row["currency"], row["gross"], row["fee"],
            row["net"], row["invoice"], row["reference_id"],
        )
        if row["gross"] is None:
            continue
        first = seen_rows.get(key)
        if first is not None \
                and first["transaction_id"] != row["transaction_id"]:
            add(row["transaction_id"], "duplicate-row",
                "error",
                "row is an exact copy of row %d (same date, "
                "counterparty, type, amounts, and invoice) "
                "under a different transaction id"
                % first["line"], line=row["line"])
        elif first is None:
            seen_rows[key] = row

    # Refunds, reversals, and chargebacks against the
    # original they reference.
    refund_groups = defaultdict(list)
    for row in rows:
        if is_refund(row):
            if not row["reference_id"]:
                add(_subject(row), "refund-missing-reference",
                    "warning",
                    "refund of %s carries no reference "
                    "transaction id, so it cannot be tied "
                    "to the original sale"
                    % money_text(row["gross"]),
                    line=row["line"])
            elif row["reference_id"] not in by_id:
                add(_subject(row), "refund-no-original",
                    "warning",
                    "refund of %s references %s, which is "
                    "not in this file; the sale may sit in "
                    "an earlier download, but check it was "
                    "not refunded twice"
                    % (money_text(row["gross"]),
                       row["reference_id"]), line=row["line"])
            else:
                refund_groups[row["reference_id"]].append(row)
        elif (normalize_label(row["status"]) == "reversed"
              or is_chargeback(row)) and row["reference_id"] \
                and row["reference_id"] not in by_id:
            code = ("chargeback-no-original"
                    if is_chargeback(row)
                    else "reversal-no-original")
            add(_subject(row), code, "warning",
                "%s of %s references %s, which is not in "
                "this file"
                % (row["type"] or row["status"],
                   money_text(row["gross"]),
                   row["reference_id"]), line=row["line"])
    for reference_id in sorted(refund_groups):
        original = by_id[reference_id]
        if original["gross"] is None:
            continue
        refunded = sum(
            (abs(item["gross"]) for item in refund_groups[reference_id]
             if item["gross"] is not None), ZERO)
        if refunded > abs(original["gross"]) + tolerance:
            first = refund_groups[reference_id][0]
            add(reference_id, "refund-exceeds-original",
                "error",
                "refunds against this sale total %s, more "
                "than the original gross %s"
                % (money_text(refunded),
                   money_text(original["gross"])),
                line=first["line"])

    # Fee rate outliers against the expected percentage
    # plus fixed fee. Only the high side is flagged: a
    # low or zero fee is usually a personal payment or a
    # promotion, a high fee is money kept quietly.
    for row in rows:
        if not is_sale(row) or not is_completed(row):
            continue
        cost = fee_cost(row)
        if cost is None or cost <= ZERO:
            continue
        if cost > row["gross"] + tolerance:
            continue
        expected_fee = row["gross"] * opts["fee_rate"] \
            + opts["fee_fixed"]
        allowance = max(Decimal("1.00"), expected_fee / 2)
        if cost > expected_fee + allowance \
                and cost > expected_fee + tolerance:
            add(_subject(row), "fee-rate-outlier", "warning",
                "fee of %s on gross %s is well over the "
                "expected %s (%.2f%% plus %s); check for "
                "a cross border or currency conversion "
                "surcharge, or the wrong fee schedule"
                % (money_text(cost),
                   money_text(row["gross"]),
                   money_text(expected_fee),
                   float(opts["fee_rate"] * 100),
                   money_text(opts["fee_fixed"])),
                line=row["line"])

    # Currency conversion implied rates, same day and
    # currency pair, against the median rate that day.
    # Legs are paired by a shared reference id, or by a
    # shared transaction id across two currencies.
    leg_groups = defaultdict(list)
    for row in rows:
        if not is_conversion(row) or row["gross"] is None \
                or not row["currency"]:
            continue
        key = row["reference_id"] or row["transaction_id"]
        if key:
            leg_groups[key].append(row)
    conversions = []
    for key in sorted(leg_groups):
        legs = leg_groups[key]
        currencies = sorted({leg["currency"] for leg in legs})
        if len(legs) != 2 or len(currencies) != 2:
            continue
        by_currency = {leg["currency"]: leg for leg in legs}
        base = by_currency[currencies[0]]
        quote = by_currency[currencies[1]]
        if base["gross"] == ZERO:
            continue
        when = base["when"] or quote["when"]
        if when is None:
            continue
        rate = abs(quote["gross"]) / abs(base["gross"])
        conversions.append({
            "key": key, "pair": tuple(currencies),
            "date": when.date(), "rate": rate,
            "row": quote,
        })
    rate_groups = defaultdict(list)
    for conversion in conversions:
        rate_groups[(conversion["date"],
                     conversion["pair"])].append(conversion)
    for group_key in sorted(rate_groups):
        group = rate_groups[group_key]
        if len(group) < 3:
            continue
        rates = sorted(item["rate"] for item in group)
        middle = len(rates) // 2
        if len(rates) % 2:
            median = rates[middle]
        else:
            median = (rates[middle - 1] + rates[middle]) / 2
        if median <= ZERO:
            continue
        for item in group:
            deviation = abs(item["rate"] - median) / median
            if deviation > opts["fx_tolerance"]:
                add(_subject(item["row"]), "fx-rate-outlier",
                    "warning",
                    "conversion %s implies a %s/%s rate of "
                    "%s on %s, %.1f%% away from the day "
                    "median %s across %d conversions; "
                    "check which leg was mistyped"
                    % (item["key"], item["pair"][1],
                       item["pair"][0],
                       format(item["rate"].quantize(
                           Decimal("0.0001")), "f"),
                       item["date"].isoformat(),
                       float(deviation * 100),
                       format(median.quantize(
                           Decimal("0.0001")), "f"),
                       len(group)),
                    line=item["row"]["line"])

    # Running balance continuity in the dominant
    # currency. PayPal downloads arrive newest first in
    # some layouts and oldest first in others, so the
    # direction is read from the first and last dated
    # rows. Only settled rows in the dominant currency
    # are expected to move that balance by their net.
    currency_counts = Counter(
        row["currency"] for row in rows if row["currency"])
    if currency_counts:
        dominant = currency_counts.most_common(1)[0][0]
        dated = [row for row in rows if row["when"] is not None]
        ordered = list(rows)
        if len(dated) >= 2 \
                and dated[0]["when"] > dated[-1]["when"]:
            ordered = list(reversed(rows))
        previous = None
        for row in ordered:
            if row["currency"] != dominant \
                    or row["balance"] is None \
                    or row["net"] is None \
                    or not is_completed(row) \
                    or row["balance_impact_kind"] == "memo":
                continue
            if previous is not None:
                moved = row["balance"] - previous["balance"]
                if abs(moved - row["net"]) > tolerance:
                    add(_subject(row), "balance-mismatch",
                        "error",
                        "balance moved from %s to %s, a "
                        "change of %s, but this row nets "
                        "%s; a row is missing, duplicated, "
                        "or out of order"
                        % (money_text(previous["balance"]),
                           money_text(row["balance"]),
                           money_text(moved),
                           money_text(row["net"])),
                        line=row["line"])
            previous = row

    # Missing invoice numbers where most sales carry one.
    sales = [row for row in rows
             if is_sale(row) and is_completed(row)
             and row["has_invoice_column"]]
    if len(sales) >= 3:
        with_invoice = [row for row in sales if row["invoice"]]
        if len(with_invoice) >= 2 \
                and len(with_invoice) * 2 >= len(sales):
            for row in sales:
                if not row["invoice"]:
                    add(_subject(row), "missing-invoice-number",
                        "warning",
                        "sale of %s to %s has no invoice "
                        "number, while %d of %d sales in "
                        "this file carry one"
                        % (money_text(row["gross"]),
                           counterparty(row) or "an unnamed buyer",
                           len(with_invoice), len(sales)),
                        line=row["line"])
    invoice_groups = defaultdict(list)
    for row in sales:
        if row["invoice"]:
            invoice_groups[row["invoice"]].append(row)
    for invoice in sorted(invoice_groups):
        group = invoice_groups[invoice]
        ids = {item["transaction_id"] for item in group
               if item["transaction_id"]}
        if len(group) > 1 and len(ids) > 1:
            add(invoice, "duplicate-invoice-number", "warning",
                "invoice number appears on %d sales (%s); "
                "check the buyer was not charged twice"
                % (len(group),
                   ", ".join(sorted(ids))),
                line=group[1]["line"])

    # Repeat chargebacks grouped by counterparty.
    chargeback_groups = defaultdict(list)
    for row in rows:
        if is_chargeback(row) and counterparty(row):
            chargeback_groups[
                normalize_label(counterparty(row))].append(row)
    for key in sorted(chargeback_groups):
        group = chargeback_groups[key]
        if len(group) >= 2:
            total = sum((abs(item["gross"]) for item in group
                         if item["gross"] is not None), ZERO)
            add(counterparty(group[0]),
                "repeat-chargeback-counterparty", "warning",
                "%d chargebacks or disputes from this "
                "counterparty totalling %s; one is bad "
                "luck, a run is a pattern worth blocking "
                "or evidencing"
                % (len(group), money_text(total)),
                line=group[0]["line"])
    return findings


def risk_level(score):
    """Return the risk level for a per-counterparty score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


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

    gross_in = ZERO
    gross_total = ZERO
    fees = ZERO
    refunds = ZERO
    chargebacks = ZERO
    net_total = ZERO
    for row in rows:
        if row["gross"] is not None:
            gross_total += row["gross"]
            if row["gross"] > ZERO and is_sale(row):
                gross_in += row["gross"]
        cost = fee_cost(row)
        if cost is not None:
            fees += cost
        if is_refund(row) and row["gross"] is not None:
            refunds += abs(row["gross"])
        if is_chargeback(row) and row["gross"] is not None:
            chargebacks += abs(row["gross"])
        if row["net"] is not None:
            net_total += row["net"]

    per_currency = []
    currency_rows = defaultdict(list)
    for row in rows:
        if row["currency"]:
            currency_rows[row["currency"]].append(row)
    for currency in sorted(currency_rows,
                           key=lambda code: (
                               -len(currency_rows[code]), code)):
        group = currency_rows[currency]
        per_currency.append({
            "currency": currency,
            "rows": len(group),
            "gross": money_text(sum(
                (item["gross"] for item in group
                 if item["gross"] is not None), ZERO)),
            "fees": money_text(sum(
                (fee_cost(item) for item in group
                 if fee_cost(item) is not None), ZERO)),
            "net": money_text(sum(
                (item["net"] for item in group
                 if item["net"] is not None), ZERO)),
        })

    monthly_groups = defaultdict(list)
    for row in rows:
        if row["when"] is not None:
            monthly_groups[(
                row["when"].strftime("%Y-%m"),
                row["currency"] or "(none)")].append(row)
    monthly = []
    for month, currency in sorted(monthly_groups):
        group = monthly_groups[(month, currency)]
        month_gross = sum(
            (item["gross"] for item in group
             if item["gross"] is not None
             and item["gross"] > ZERO
             and is_sale(item)), ZERO)
        month_fees = sum(
            (fee_cost(item) for item in group
             if fee_cost(item) is not None), ZERO)
        month_refunds = sum(
            (abs(item["gross"]) for item in group
             if is_refund(item) and item["gross"] is not None),
            ZERO)
        month_net = sum(
            (item["net"] for item in group
             if item["net"] is not None), ZERO)
        monthly.append({
            "month": month,
            "currency": currency,
            "rows": len(group),
            "gross": money_text(month_gross),
            "fees": money_text(month_fees),
            "refunds": money_text(month_refunds),
            "net": money_text(month_net),
            "fee_share_percent": (
                round(float(month_fees / month_gross * 100), 1)
                if month_gross > ZERO else None),
        })

    parties = {}
    for row in rows:
        name = counterparty(row) or "(no counterparty)"
        entry = parties.setdefault(name, {
            "counterparty": name, "rows": 0, "gross": ZERO,
            "net": ZERO, "errors": 0, "warnings": 0})
        entry["rows"] += 1
        if row["gross"] is not None:
            entry["gross"] += row["gross"]
        if row["net"] is not None:
            entry["net"] += row["net"]
        entry["errors"] += by_line[row["line"]][0]
        entry["warnings"] += by_line[row["line"]][1]
    per_counterparty = []
    for entry in parties.values():
        score = 10 * entry["errors"] + 3 * entry["warnings"]
        per_counterparty.append({
            "counterparty": entry["counterparty"],
            "rows": entry["rows"],
            "gross": money_text(entry["gross"]),
            "net": money_text(entry["net"]),
            "errors": entry["errors"],
            "warnings": entry["warnings"],
            "score": score,
            "risk": risk_level(score),
        })
    per_counterparty.sort(
        key=lambda entry: (-entry["score"],
                           entry["counterparty"]))

    dated = [row["when"] for row in rows
             if row["when"] is not None]
    denom = max(len(rows), 1)
    health = max(0, 100 - (100 * len(errors)
                           + 20 * len(warnings)) // denom)
    by_code = Counter(item.code for item in findings)
    return {
        "rows": len(rows),
        "transactions": len({
            row["transaction_id"] for row in rows
            if row["transaction_id"]}),
        "counterparties": len({
            counterparty(row) for row in rows
            if counterparty(row)}),
        "currencies": len(currency_rows),
        "findings": len(findings),
        "errors": len(errors),
        "warnings": len(warnings),
        "health_score": health,
        "gross_in": money_text(gross_in),
        "gross_total": money_text(gross_total),
        "fees": money_text(fees),
        "refunds": money_text(refunds),
        "chargebacks": money_text(chargebacks),
        "net_total": money_text(net_total),
        "fee_share_percent": (
            round(float(fees / gross_in * 100), 1)
            if gross_in > ZERO else None),
        "refund_rate_percent": (
            round(float(refunds / gross_in * 100), 1)
            if gross_in > ZERO else None),
        "date_from": (min(dated).strftime("%Y-%m-%d")
                      if dated else None),
        "date_to": (max(dated).strftime("%Y-%m-%d")
                    if dated else None),
        "status_counts": dict(Counter(
            normalize_label(row["status"]) or "(blank)"
            for row in rows).most_common()),
        "type_counts": dict(Counter(
            normalize_label(row["type"]) or "(blank)"
            for row in rows).most_common()),
        "currency_counts": dict(Counter(
            row["currency"] for row in rows
            if row["currency"]).most_common()),
        "per_currency": per_currency,
        "monthly": monthly,
        "per_counterparty": per_counterparty,
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts, as_of):
    """Render the text report."""
    lines = []
    lines.append("paypal-transaction-doctor %s" % VERSION)
    lines.append(
        "Rows: %d  Transactions: %d  Counterparties: %d  "
        "Currencies: %d"
        % (summary["rows"], summary["transactions"],
           summary["counterparties"], summary["currencies"]))
    lines.append(
        "Audit date: %s  Tolerance: %s  Expected fee: "
        "%.2f%% plus %s"
        % (as_of.strftime("%Y-%m-%d %H:%M"),
           money_text(opts["tolerance"]),
           float(opts["fee_rate"] * 100),
           money_text(opts["fee_fixed"])))
    lines.append("Health score: %d/100"
                 % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append(
        "Gross in: %s  Fees: %s  Refunds: %s  Net: %s"
        % (summary["gross_in"], summary["fees"],
           summary["refunds"], summary["net_total"]))
    if summary["fee_share_percent"] is not None:
        lines.append(
            "Fee share: %.1f%% of gross in  Refund rate: "
            "%.1f%% of gross in"
            % (summary["fee_share_percent"],
               summary["refund_rate_percent"]))
    if summary["date_from"]:
        lines.append("Dates: %s to %s"
                     % (summary["date_from"],
                        summary["date_to"]))
    if summary["currency_counts"]:
        lines.append("Currencies: %s" % ", ".join(
            "%s x%d" % (code, count)
            for code, count in summary["currency_counts"].items()))
    if len(summary["currency_counts"]) > 1:
        lines.append(
            "Note: headline totals add currencies as "
            "recorded; the per-currency table is the "
            "authoritative split.")
    lines.append("")
    lines.append("Statuses:")
    for name, count in summary["status_counts"].items():
        lines.append("  %-24s %d" % (name[:24], count))
    lines.append("Types:")
    for name, count in summary["type_counts"].items():
        lines.append("  %-24s %d" % (name[:24], count))
    if summary["per_currency"]:
        lines.append("")
        lines.append("Per-currency totals:")
        lines.append("%-10s %6s %12s %12s %12s"
                     % ("currency", "rows", "gross", "fees",
                        "net"))
        for entry in summary["per_currency"]:
            lines.append("%-10s %6d %12s %12s %12s"
                         % (entry["currency"], entry["rows"],
                            entry["gross"], entry["fees"],
                            entry["net"]))
    if summary["monthly"]:
        lines.append("")
        lines.append("Monthly summary:")
        lines.append("%-8s %-10s %6s %12s %12s %12s %12s %8s"
                     % ("month", "currency", "rows", "gross",
                        "fees", "refunds", "net", "fee %"))
        for entry in summary["monthly"]:
            fee_share = ("%.1f" % entry["fee_share_percent"]
                         if entry["fee_share_percent"]
                         is not None else "-")
            lines.append("%-8s %-10s %6d %12s %12s %12s %12s %8s"
                         % (entry["month"], entry["currency"],
                            entry["rows"], entry["gross"],
                            entry["fees"], entry["refunds"],
                            entry["net"], fee_share))
    if summary["per_counterparty"]:
        lines.append("")
        lines.append(
            "Per-counterparty health table (riskiest first):")
        lines.append("%-24s %6s %12s %12s %6s %8s %5s %-6s"
                     % ("counterparty", "rows", "gross", "net",
                        "errors", "warnings", "score", "risk"))
        for entry in summary["per_counterparty"][:10]:
            lines.append("%-24s %6d %12s %12s %6d %8d %5d %-6s"
                         % (entry["counterparty"][:24],
                            entry["rows"], entry["gross"],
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
        lines.append("No findings. This activity file is clean.")
    return "\n".join(lines) + "\n"


def render_json(summary, findings, as_of):
    """Render the JSON report. Money stays exact strings."""
    report = {
        "tool": "paypal-transaction-doctor",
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
        prog="paypal-transaction-doctor",
        description="Audit a PayPal activity download "
                    "CSV for gross and fee not adding up "
                    "to net, duplicate transaction ids, "
                    "refunds with no original, fee rate "
                    "outliers, unresolved holds, "
                    "conversion rate jumps, and repeat "
                    "chargebacks.")
    parser.add_argument("activity_file",
                        help="activity download to audit, "
                        "or - to read from stdin")
    parser.add_argument(
        "--format", choices=["text", "json", "csv"],
        default="text",
        help="report format; csv is one finding per row "
        "(default: text)")
    parser.add_argument(
        "--tolerance", type=_decimal_arg,
        default=DEFAULT_TOLERANCE,
        help="money difference allowed before a net or "
        "refund mismatch is flagged (default: 0.01)")
    parser.add_argument(
        "--fee-rate", type=_decimal_arg,
        default=DEFAULT_FEE_RATE,
        help="expected fee percentage as a fraction, "
        "for the fee outlier check (default: 0.0349)")
    parser.add_argument(
        "--fee-fixed", type=_decimal_arg,
        default=DEFAULT_FEE_FIXED,
        help="expected fixed fee per sale, for the fee "
        "outlier check (default: 0.49)")
    parser.add_argument(
        "--fx-tolerance", type=_decimal_arg,
        default=DEFAULT_FX_TOLERANCE,
        help="relative deviation from the day median "
        "conversion rate before a conversion is flagged, "
        "as a fraction (default: 0.05)")
    parser.add_argument(
        "--large-transfer", type=_decimal_arg,
        default=DEFAULT_LARGE_TRANSFER,
        help="withdrawal size at or above which an "
        "exactly round amount is flagged as an owner "
        "draw smell (default: 1000)")
    parser.add_argument(
        "--stale-days", type=int, default=DEFAULT_STALE_DAYS,
        help="age in days after which a pending or held "
        "row is called stale in its finding "
        "(default: 21)")
    parser.add_argument(
        "--as-of", default=None,
        help="date to compare transaction dates against, "
        "for example 2026-12-20 (default: now)")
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
                        version="paypal-transaction-doctor "
                        + VERSION)
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    for name, value in (("--tolerance", args.tolerance),
                        ("--fee-fixed", args.fee_fixed),
                        ("--fx-tolerance", args.fx_tolerance),
                        ("--large-transfer",
                         args.large_transfer)):
        if value < ZERO:
            print("error: %s must be at least 0" % name,
                  file=sys.stderr)
            return 2
    if args.fee_rate < ZERO or args.fee_rate > Decimal("1"):
        print("error: --fee-rate must be between 0 and 1",
              file=sys.stderr)
        return 2
    for name, value in (("--stale-days", args.stale_days),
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
        "fee_rate": args.fee_rate,
        "fee_fixed": args.fee_fixed,
        "fx_tolerance": args.fx_tolerance,
        "large_transfer": args.large_transfer,
        "stale_days": args.stale_days,
        "max_examples": args.max_examples,
        "verbose": args.verbose,
    })
    try:
        rows, findings = parse_activity(
            args.activity_file, as_of)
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
