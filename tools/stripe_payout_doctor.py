#!/usr/bin/env python3
"""Offline auditor for a Stripe payout reconciliation CSV export.

Zero dependencies, Python 3.9 or newer, standard library only.
Reads a balance transaction or payout reconciliation export
(one transaction per row) and reports why the bank deposit does
not match revenue: net that is not amount minus fee, payout
totals that do not equal the sum of their rows, duplicate ids,
refunds larger than the original charge, disputes with no
matching charge, fee rate outliers, negative payouts, currency
mixing inside a payout, and refunds or disputes stuck in the
balance with no payout assignment. No API key, no network:
transaction data never leaves the file.

Sign convention: amounts are signed as Stripe writes them.
Charges are positive, refunds, disputes and payouts are
negative, and the fee column is signed as an amount deducted,
so net equals amount minus fee on every row. A returned refund
fee is therefore a negative fee.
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

VERSION = "1.0.0"

# canonical field -> accepted header spellings (lowercase).
# Covers the snake_case API-style export and the dashboard
# payout reconciliation report spellings.
FIELD_HEADERS = {
    "id": ["id", "transaction id", "balance transaction id",
           "txn id"],
    "type": ["type", "transaction type", "reporting category"],
    "created": ["created", "created (utc)", "created date",
                "date", "effective at", "automatic payout "
                "effective at"],
    "amount": ["amount", "gross", "gross amount"],
    "fee": ["fee", "fees", "stripe fee"],
    "net": ["net", "net amount"],
    "currency": ["currency"],
    "payout_id": ["payout_id", "payout id", "payout",
                  "automatic payout id", "payout reference"],
    "payout_currency": ["payout_currency", "payout currency"],
    "charge_id": ["charge_id", "charge id", "charge", "source",
                  "source id", "original charge"],
    "description": ["description"],
    "status": ["status"],
}
REQUIRED_FIELDS = ["id", "type", "amount", "fee", "net",
                   "currency"]

# Raw type spellings grouped into the buckets the checks use.
TYPE_GROUPS = {
    "charge": "charge", "payment": "charge",
    "refund": "refund", "payment_refund": "refund",
    "dispute": "dispute",
    "fee": "fee", "stripe_fee": "fee", "tax_fee": "fee",
    "payout": "payout",
    "adjustment": "adjustment",
}
# Known Stripe balance transaction types with no bucket checks.
OTHER_KNOWN_TYPES = {
    "application_fee", "application_fee_refund", "transfer",
    "payout_failure", "payout_cancel", "topup",
    "topup_reversal", "charge_failure",
    "payment_failure_refund", "reserve_transaction",
    "contribution", "anticipation_repayment",
}
KNOWN_STATUSES = {
    "available", "pending", "paid", "in_transit", "failed",
    "canceled", "cancelled", "succeeded", "complete",
    "completed", "requires_action", "processing",
}
# Currencies Stripe treats as zero-decimal: the minor unit is
# the whole unit, so a cents-mode value is already whole.
ZERO_DECIMAL_CURRENCIES = {
    "BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA",
    "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF",
}
CURRENCY_RE = re.compile(r"^[A-Za-z]{3}$")


class UsageError(Exception):
    pass


def parse_money(raw):
    """Return (Decimal or None, error code or None).

    The value is returned exactly as written, in whatever unit
    the file uses; unit conversion happens in audit().
    """
    text = (raw or "").strip()
    if text == "":
        return None, None
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1].strip()
    if re.search(r"[^0-9.,\-+ ]", text):
        return None, "currency_symbol"
    if "," in text and "." in text:
        return None, "thousands_separator"
    if "," in text:
        return None, "comma_decimal"
    try:
        return Decimal(text.replace(" ", "")), None
    except InvalidOperation:
        return None, "not_a_number"


def detect_amount_unit(rows, requested):
    """Return (unit, source) where unit is cents or dollars.

    Auto rule, documented and never silent: if any amount, fee
    or net value is written with a decimal point the file is in
    dollars (the dashboard export shape); if every value is a
    whole number the file is in cents (the API balance
    transaction shape). The chosen unit and how it was chosen
    are printed in every report, and --amount-unit overrides.
    """
    if requested in ("cents", "dollars"):
        return requested, "flag"
    for r in rows:
        for field in ("amount", "fee", "net"):
            if "." in (r.get(field) or ""):
                return "dollars", "auto: decimal points present"
    return "cents", "auto: all amounts are whole numbers"


def to_minor(value, unit, currency):
    """Convert a parsed value to minor units (cents)."""
    if value is None:
        return None
    if unit == "dollars" and currency not in ZERO_DECIMAL_CURRENCIES:
        return value * 100
    return value


def money_str(minor, currency="USD"):
    """Format minor units as a major-unit decimal string."""
    if minor is None:
        return ""
    minor = Decimal(minor)
    if currency in ZERO_DECIMAL_CURRENCIES:
        return format(minor.quantize(Decimal("1")), "f")
    return format((minor / 100).quantize(Decimal("0.01")), "f")


def parse_created(raw):
    """Return a datetime or None. Accepts ISO dates, common
    dashboard formats and epoch seconds."""
    text = (raw or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{10}(\.\d+)?", text):
        try:
            return datetime.fromtimestamp(
                float(text), tz=timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    cleaned = text.replace("T", " ").replace("Z", "").strip()
    cleaned = re.sub(r"\s+[+-]\d{2}:?\d{2}$", "", cleaned)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                "%Y-%m-%d", "%m/%d/%Y %H:%M", "%m/%d/%Y",
                "%d/%m/%Y", "%b %d, %Y", "%B %d, %Y",
                "%Y/%m/%d"):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    return None


def canonical_type(raw):
    text = (raw or "").strip().lower().replace(" ", "_")
    text = text.replace("-", "_")
    if text in TYPE_GROUPS:
        return TYPE_GROUPS[text]
    if text in OTHER_KNOWN_TYPES:
        return "other"
    return None


class Finding:
    def __init__(self, severity, code, row, txn, message, fix):
        self.severity = severity
        self.code = code
        self.row = row
        self.txn = txn
        self.message = message
        self.fix = fix

    def as_dict(self):
        return {"severity": self.severity, "code": self.code,
                "row": self.row, "transaction": self.txn,
                "message": self.message, "fix": self.fix}


def txn_label(row):
    txn_id = (row.get("id") or "").strip()
    if txn_id:
        return txn_id
    return "(row %d)" % row["_row"]


def prepare(rows, opts):
    """Parse money, type, currency and date once per row.

    Mutates each row dict with _amount, _fee, _net in minor
    units (or None), _type, _currency and _created_dt.
    Returns (unit, unit_source).
    """
    unit, source = detect_amount_unit(rows, opts["amount_unit"])
    for r in rows:
        currency = (r.get("currency") or "").strip().upper()
        r["_currency"] = currency
        r["_type"] = canonical_type(r.get("type"))
        for field in ("amount", "fee", "net"):
            value, err = parse_money(r.get(field))
            r["_" + field + "_err"] = err
            r["_" + field] = to_minor(value, unit, currency)
        r["_created_dt"] = parse_created(r.get("created"))
    return unit, source


def audit(rows, opts=None):
    """rows: list of dicts keyed by canonical field, with _row.

    Returns findings. Also prepares rows in place (see
    prepare) so summarize() can reuse the parsed values.
    """
    opts = dict(opts or {})
    opts.setdefault("min_fee_rate", Decimal("5"))
    opts.setdefault("tolerance_cents", Decimal("1"))
    opts.setdefault("currency", None)
    opts.setdefault("amount_unit", "auto")
    opts.setdefault("has_payout_column", True)
    opts.setdefault("has_created_column", True)
    opts.setdefault("has_status_column", True)
    opts.setdefault("has_charge_column", True)
    tol = opts["tolerance_cents"]
    findings = []

    def add(sev, code, row, txn, msg, fix):
        findings.append(Finding(sev, code, row, txn, msg, fix))

    unit, unit_source = prepare(rows, opts)
    for r in rows:
        r["_unit"] = unit
        r["_unit_source"] = unit_source

    expected_currency = (opts["currency"] or "").strip().upper() \
        or None

    # Payout rows keyed by payout id (their own id when the
    # payout_id column is blank on the payout row itself).
    payout_rows = {}
    for r in rows:
        if r["_type"] == "payout":
            key = (r.get("payout_id") or "").strip() \
                or (r.get("id") or "").strip()
            r["_payout_key"] = key
            payout_rows.setdefault(key, []).append(r)
    payout_currency = {}
    for key, group in payout_rows.items():
        first = group[0]
        declared = (first.get("payout_currency") or "") \
            .strip().upper()
        payout_currency[key] = declared or first["_currency"]

    seen_ids = {}
    charges = {}
    for r in rows:
        if r["_type"] == "charge":
            txn_id = (r.get("id") or "").strip()
            if txn_id and txn_id not in charges:
                charges[txn_id] = r

    for r in rows:
        row = r["_row"]
        label = txn_label(r)
        txn_id = (r.get("id") or "").strip()
        raw_type = (r.get("type") or "").strip()
        currency = r["_currency"]
        payout_id = (r.get("payout_id") or "").strip()
        charge_id = (r.get("charge_id") or "").strip()
        amount, fee, net = r["_amount"], r["_fee"], r["_net"]

        if r.get("_extra_cells"):
            add("error", "bad_row", row, label,
                "Row has %d more cell(s) than the header; an "
                "unquoted comma has shifted the columns"
                % r["_extra_cells"],
                "Quote fields that contain commas, for example "
                "the Description column, and re-export.")

        # Identity and type.
        if not txn_id:
            add("error", "missing_id", row, label,
                "Transaction has no id",
                "Without the id this row cannot be matched to "
                "Stripe or deduplicated; re-export with the id "
                "column.")
        elif txn_id in seen_ids:
            first = seen_ids[txn_id]
            add("error", "duplicate_id", row, label,
                "Transaction id %s already appears on row %d; "
                "counting both double counts the money"
                % (txn_id, first["_row"]),
                "Keep one copy. If two exports were merged, "
                "deduplicate on id before reconciling.")
            if (amount != first["_amount"]
                    or r["_type"] != first["_type"]
                    or currency != first["_currency"]):
                add("error", "duplicate_id_conflict", row, label,
                    "Duplicate id %s disagrees with row %d on "
                    "type, amount or currency (%s %s %s versus "
                    "%s %s %s), so one copy is stale or edited"
                    % (txn_id, first["_row"], raw_type,
                       money_str(amount, currency), currency,
                       (first.get("type") or "").strip(),
                       money_str(first["_amount"],
                                 first["_currency"]),
                       first["_currency"]),
                    "Trust neither copy until the row is checked "
                    "against Stripe; a changed amount on the "
                    "same id is how edits hide.")
        else:
            seen_ids[txn_id] = r

        if not raw_type:
            add("error", "missing_type", row, label,
                "Transaction has no type",
                "The type decides how the row is booked; "
                "re-export with the type column filled.")
        elif r["_type"] is None:
            add("warning", "unknown_type", row, label,
                "Type %r is not a Stripe balance transaction "
                "type this tool knows" % raw_type,
                "Check for a renamed or mistyped type. New "
                "Stripe types are safe to ignore once confirmed.")

        # Currency shape and expected currency.
        if not currency:
            add("error", "missing_currency", row, label,
                "Transaction has no currency",
                "Amounts without a currency cannot be booked; "
                "re-export with the currency column.")
        elif not CURRENCY_RE.match(currency):
            add("warning", "invalid_currency", row, label,
                "Currency %r is not a three letter code"
                % (r.get("currency") or "").strip(),
                "Use the ISO code Stripe writes, for example "
                "usd or eur.")
        if (expected_currency and currency
                and currency != expected_currency):
            add("error", "currency_mismatch", row, label,
                "Row currency %s differs from the expected "
                "payout currency %s"
                % (currency, expected_currency),
                "Either the row was converted before payout "
                "and the conversion is missing from the file, "
                "or it belongs to a different payout account.")

        # Money parsing.
        for field, code_missing in (("amount", "missing_amount"),
                                    ("net", "missing_net")):
            if r["_" + field + "_err"]:
                add("error", "invalid_" + field, row, label,
                    "%s %r is not a plain number (%s)"
                    % (field.capitalize(),
                       (r.get(field) or "").strip(),
                       r["_" + field + "_err"].replace("_", " ")),
                    "Export raw numbers with no currency symbol, "
                    "thousands separator or comma decimal.")
            elif r["_" + field] is None:
                add("error", code_missing, row, label,
                    "Transaction has no %s" % field,
                    "A row with no %s cannot be reconciled; "
                    "re-export the full balance transactions."
                    % field)
        if r["_fee_err"]:
            add("error", "invalid_fee", row, label,
                "Fee %r is not a plain number (%s)"
                % ((r.get("fee") or "").strip(),
                   r["_fee_err"].replace("_", " ")),
                "Export raw numbers with no currency symbol, "
                "thousands separator or comma decimal.")
        elif fee is None:
            add("warning", "missing_fee", row, label,
                "Fee is blank, so net cannot be checked against "
                "amount minus fee",
                "Write 0 for a genuinely free transaction; a "
                "blank fee hides whether a fee was charged.")

        # Net equals amount minus fee, within tolerance.
        if (amount is not None and fee is not None
                and net is not None):
            expected_net = amount - fee
            if abs(net - expected_net) > tol:
                add("error", "net_mismatch", row, label,
                    "Net %s does not equal amount %s minus fee "
                    "%s (expected %s, off by %s)"
                    % (money_str(net, currency),
                       money_str(amount, currency),
                       money_str(fee, currency),
                       money_str(expected_net, currency),
                       money_str(net - expected_net, currency)),
                    "One of the three numbers was edited or the "
                    "fee sign is flipped. A returned refund fee "
                    "is negative, so net is amount minus a "
                    "negative fee.")

        # Sign conventions per type.
        if amount is not None:
            if r["_type"] == "charge" and amount <= 0:
                add("warning", "charge_nonpositive", row, label,
                    "Charge amount %s is not positive"
                    % money_str(amount, currency),
                    "A charge should add money. A negative "
                    "charge row is usually a refund or dispute "
                    "with the wrong type.")
            if r["_type"] == "refund" and amount > 0:
                add("warning", "refund_positive", row, label,
                    "Refund amount %s is positive"
                    % money_str(amount, currency),
                    "Refunds leave the balance and are negative "
                    "in Stripe exports; check the sign before "
                    "booking it as income.")
            if r["_type"] == "dispute" and amount > 0:
                add("warning", "dispute_positive", row, label,
                    "Dispute amount %s is positive"
                    % money_str(amount, currency),
                    "A dispute withdrawal is negative. A won "
                    "dispute comes back as a positive adjustment, "
                    "so check the type.")
            if r["_type"] == "fee" and amount > 0:
                add("warning", "fee_row_positive", row, label,
                    "Fee row amount %s is positive"
                    % money_str(amount, currency),
                    "A standalone fee leaves the balance and "
                    "should be negative; check the sign.")

        # Effective fee rate on charges.
        if (r["_type"] == "charge" and amount is not None
                and fee is not None and amount > 0 and fee > 0):
            rate = (fee * 100) / amount
            if rate > opts["min_fee_rate"]:
                add("warning", "high_fee_rate", row, label,
                    "Fee %s on a %s charge is %s percent, above "
                    "the %s percent threshold"
                    % (money_str(fee, currency),
                       money_str(amount, currency),
                       format(rate.quantize(Decimal("0.01")), "f"),
                       format(opts["min_fee_rate"], "f")),
                    "International cards and currency conversion "
                    "push the rate up. Confirm the card country "
                    "and settlement currency before accepting it.")
            if fee > amount:
                add("warning", "fee_exceeds_amount", row, label,
                    "Fee %s is larger than the charge amount %s, "
                    "so the charge nets negative"
                    % (money_str(fee, currency),
                       money_str(amount, currency)),
                    "Micro charges can do this, but check the "
                    "amount was not typed in the wrong unit.")

        # Refunds and disputes stuck in the balance.
        if opts["has_payout_column"] and not payout_id:
            if r["_type"] == "refund":
                add("warning", "unassigned_refund", row, label,
                    "Refund has no payout assignment, so it is "
                    "still sitting in the balance",
                    "It will reduce a future payout. Book it "
                    "against the balance, not against a deposit "
                    "that already landed.")
            if r["_type"] == "dispute":
                add("warning", "unassigned_dispute", row, label,
                    "Dispute has no payout assignment, so it is "
                    "still sitting in the balance",
                    "It will reduce a future payout. Book it "
                    "against the balance, not against a deposit "
                    "that already landed.")

        # Currency mixing inside one payout.
        if (payout_id and payout_id in payout_currency
                and currency
                and currency != payout_currency[payout_id]
                and currency != expected_currency):
            # The expected-currency finding above already
            # covers the row when --currency matches the payout.
            if not (expected_currency
                    and payout_currency[payout_id]
                    == expected_currency):
                add("error", "currency_mismatch", row, label,
                    "Row currency %s differs from payout %s "
                    "currency %s"
                    % (currency, payout_id,
                       payout_currency[payout_id]),
                    "Stripe converts before payout, so a row "
                    "in another currency means the conversion "
                    "row is missing or the payout id is wrong.")

        # Standalone fee rows need a parent charge.
        if r["_type"] == "fee" and opts["has_charge_column"]:
            if not charge_id:
                add("warning", "fee_without_parent", row, label,
                    "Fee row has no parent charge reference",
                    "Link the fee to its charge so the cost can "
                    "be matched to the sale it belongs to.")
            elif charge_id not in charges:
                add("warning", "fee_without_parent", row, label,
                    "Fee row points at charge %s, which is not "
                    "in this file" % charge_id,
                    "The charge may sit in an earlier export. "
                    "Confirm it exists before booking the fee "
                    "on its own.")

        # Date and status shape.
        if opts["has_created_column"]:
            if not (r.get("created") or "").strip():
                add("warning", "missing_created", row, label,
                    "Transaction has no created date",
                    "Without a date the row drops out of the "
                    "per month summary a bookkeeper needs.")
            elif r["_created_dt"] is None:
                add("warning", "invalid_created", row, label,
                    "Created value %r is not a date this tool "
                    "can read" % (r.get("created") or "").strip(),
                    "Export ISO dates or epoch seconds so the "
                    "row lands in the right month.")
        if opts["has_status_column"]:
            status = (r.get("status") or "").strip().lower()
            if status and status not in KNOWN_STATUSES:
                add("warning", "unknown_status", row, label,
                    "Status %r is not a status this tool knows"
                    % (r.get("status") or "").strip(),
                    "Check for a renamed status. Failed or "
                    "canceled payouts need attention, pending "
                    "rows are not yet in the bank.")
            if (r["_type"] == "payout"
                    and status in ("failed", "canceled",
                                   "cancelled")):
                add("warning", "payout_not_paid", row, label,
                    "Payout status is %s, so this money did not "
                    "reach the bank" % status,
                    "Do not book it as a deposit. Find the "
                    "replacement payout Stripe created.")

    # Duplicate payout rows for one payout id.
    for key, group in payout_rows.items():
        for extra in group[1:]:
            add("error", "multiple_payout_rows", extra["_row"],
                txn_label(extra),
                "Payout %s has more than one payout row (first "
                "on row %d)" % (key, group[0]["_row"]),
                "One payout is one deposit. A second payout "
                "row double counts the deposit.")

    # Payout totals versus the sum of assigned rows, and
    # negative payouts.
    assigned = defaultdict(list)
    for r in rows:
        payout_id = (r.get("payout_id") or "").strip()
        if payout_id and r["_type"] != "payout":
            assigned[payout_id].append(r)
    for key, group in payout_rows.items():
        payout = group[0]
        if payout["_net"] is None:
            continue
        deposit = -payout["_net"]
        members = assigned.get(key, [])
        member_net = sum((m["_net"] or Decimal(0))
                         for m in members)
        if deposit < -tol:
            add("error", "negative_payout", payout["_row"],
                txn_label(payout),
                "Payout %s is negative: %s is pulled back from "
                "the bank instead of deposited"
                % (key, money_str(-deposit,
                                  payout["_currency"])),
                "Refunds and disputes exceeded sales in this "
                "payout. Book it as a bank debit and check the "
                "dispute and refund rows driving it.")
        if members and abs(member_net - deposit) > tol:
            add("error", "payout_total_mismatch",
                payout["_row"], txn_label(payout),
                "Payout %s deposits %s but its %d assigned "
                "row(s) net to %s (off by %s)"
                % (key, money_str(deposit, payout["_currency"]),
                   len(members),
                   money_str(member_net, payout["_currency"]),
                   money_str(member_net - deposit,
                             payout["_currency"])),
                "A row is missing from the export, assigned "
                "to the wrong payout, or duplicated. This is "
                "the gap that makes the deposit not match "
                "revenue.")
        if not members and opts["has_payout_column"]:
            add("warning", "payout_without_rows", payout["_row"],
                txn_label(payout),
                "Payout %s has no assigned transaction rows in "
                "this file" % key,
                "The export may start mid-payout. Without its "
                "rows the deposit cannot be split into gross, "
                "fees and refunds.")
    if opts["has_payout_column"]:
        for payout_id, members in assigned.items():
            if payout_id not in payout_rows:
                first = members[0]
                add("warning", "payout_row_missing",
                    first["_row"], txn_label(first),
                    "%d row(s) point at payout %s, which has no "
                    "payout row in this file"
                    % (len(members), payout_id),
                    "The payout may land after the export "
                    "window. Confirm the deposit before booking "
                    "these rows as received.")

    # Refunds against their original charge, summed so partial
    # refunds that together pass the charge are caught.
    refunds_by_charge = defaultdict(list)
    for r in rows:
        if r["_type"] == "refund":
            charge_id = (r.get("charge_id") or "").strip()
            if opts["has_charge_column"]:
                if not charge_id:
                    add("warning", "refund_without_charge",
                        r["_row"], txn_label(r),
                        "Refund has no charge reference, so it "
                        "cannot be checked against the original "
                        "sale",
                        "Link the refund to its charge; an "
                        "unlinked refund is where double refunds "
                        "hide.")
                elif charge_id not in charges:
                    add("warning", "refund_without_charge",
                        r["_row"], txn_label(r),
                        "Refund points at charge %s, which is "
                        "not in this file" % charge_id,
                        "The charge may sit in an earlier "
                        "export. Confirm the refund does not "
                        "exceed it.")
                else:
                    refunds_by_charge[charge_id].append(r)
    for charge_id, refunds in refunds_by_charge.items():
        charge = charges[charge_id]
        if charge["_amount"] is None:
            continue
        refunded = sum((abs(r["_amount"]) for r in refunds
                        if r["_amount"] is not None), Decimal(0))
        if refunded - charge["_amount"] > tol:
            last = refunds[-1]
            add("error", "refund_exceeds_charge", last["_row"],
                txn_label(last),
                "Refunds against charge %s total %s, more "
                "than the original charge %s"
                % (charge_id,
                   money_str(refunded, charge["_currency"]),
                   money_str(charge["_amount"],
                             charge["_currency"])),
                "Partial refunds were probably issued twice, "
                "or a refund belongs to a different charge. "
                "Stripe normally blocks this, so check for a "
                "manual adjustment or an edited export.")

    # Disputes against their charge.
    if opts["has_charge_column"]:
        for r in rows:
            if r["_type"] != "dispute":
                continue
            charge_id = (r.get("charge_id") or "").strip()
            if not charge_id:
                add("warning", "dispute_without_charge",
                    r["_row"], txn_label(r),
                    "Dispute has no charge reference",
                    "Link the dispute to its charge so the "
                    "withdrawal can be matched to the sale and "
                    "the evidence deadline tracked.")
            elif charge_id not in charges:
                add("warning", "dispute_without_charge",
                    r["_row"], txn_label(r),
                    "Dispute points at charge %s, which is not "
                    "in this file" % charge_id,
                    "The charge may sit in an earlier export. "
                    "Confirm it exists; an unmatched dispute "
                    "withdrawal is unexplained money out.")

    return findings


def _bucket_totals(members):
    """Gross, fees, refunds, disputes, adjustments and net
    for a set of non-payout rows, in minor units."""
    gross = sum((r["_amount"] or Decimal(0)) for r in members
                if r["_type"] == "charge")
    fees = sum((r["_fee"] or Decimal(0)) for r in members
               if r["_type"] in ("charge", "refund", "dispute"))
    fees += sum((abs(r["_net"] or Decimal(0))) for r in members
                if r["_type"] == "fee")
    refunds = sum((r["_amount"] or Decimal(0)) for r in members
                  if r["_type"] == "refund")
    disputes = sum((r["_amount"] or Decimal(0)) for r in members
                   if r["_type"] == "dispute")
    adjustments = sum((r["_net"] or Decimal(0)) for r in members
                      if r["_type"] == "adjustment")
    net = sum((r["_net"] or Decimal(0)) for r in members)
    return {"gross": gross, "fees": fees, "refunds": refunds,
            "disputes": disputes, "adjustments": adjustments,
            "net": net}


def summarize(rows, findings, opts=None):
    opts = dict(opts or {})
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    denom = max(len(rows), 1)
    health = max(0, 100 - (100 * len(errors)
                           + 20 * len(warnings)) // denom)
    unit = rows[0]["_unit"] if rows else opts.get(
        "amount_unit", "auto")
    unit_source = rows[0]["_unit_source"] if rows else "no rows"
    currencies = Counter(r["_currency"] or "(none)"
                         for r in rows)
    primary = (opts.get("currency") or "").strip().upper() \
        or (currencies.most_common(1)[0][0] if currencies
            else "USD")
    types = Counter(r["_type"] or "unknown" for r in rows)
    non_payout = [r for r in rows if r["_type"] != "payout"]
    primary_rows = [r for r in non_payout
                    if r["_currency"] == primary]
    totals = _bucket_totals(primary_rows)
    payout_rows = [r for r in rows if r["_type"] == "payout"]
    deposits = sum((-r["_net"] for r in payout_rows
                    if r["_net"] is not None
                    and r["_currency"] == primary), Decimal(0))
    unassigned = [r for r in non_payout
                  if not (r.get("payout_id") or "").strip()]
    fee_rate = None
    if totals["gross"] > 0:
        charge_fees = sum((r["_fee"] or Decimal(0))
                          for r in primary_rows
                          if r["_type"] == "charge")
        fee_rate = format(
            ((charge_fees * 100) / totals["gross"])
            .quantize(Decimal("0.01")), "f")

    # Per payout breakdown, ready to hand to a bookkeeper.
    assigned = defaultdict(list)
    for r in non_payout:
        payout_id = (r.get("payout_id") or "").strip()
        if payout_id:
            assigned[payout_id].append(r)
    payout_by_key = {}
    for r in payout_rows:
        key = (r.get("payout_id") or "").strip() \
            or (r.get("id") or "").strip()
        payout_by_key.setdefault(key, r)
    per_payout = []
    for key in sorted(set(assigned) | set(payout_by_key)):
        members = assigned.get(key, [])
        bucket = _bucket_totals(members)
        payout = payout_by_key.get(key)
        currency = (payout["_currency"] if payout else
                    (members[0]["_currency"] if members
                     else primary))
        deposit = -payout["_net"] if payout and \
            payout["_net"] is not None else None
        per_payout.append({
            "payout_id": key, "currency": currency,
            "rows": len(members),
            "gross": money_str(bucket["gross"], currency),
            "fees": money_str(bucket["fees"], currency),
            "refunds": money_str(bucket["refunds"], currency),
            "disputes": money_str(bucket["disputes"], currency),
            "adjustments": money_str(bucket["adjustments"],
                                     currency),
            "net": money_str(bucket["net"], currency),
            "payout_amount": money_str(deposit, currency)
            if deposit is not None else None,
            "difference": money_str(bucket["net"] - deposit,
                                    currency)
            if deposit is not None else None,
        })

    # Per month breakdown on the created date.
    by_month = defaultdict(list)
    for r in primary_rows:
        if r["_created_dt"] is not None:
            by_month[r["_created_dt"].strftime("%Y-%m")].append(r)
    per_month = []
    for month in sorted(by_month):
        bucket = _bucket_totals(by_month[month])
        per_month.append({
            "month": month, "rows": len(by_month[month]),
            "gross": money_str(bucket["gross"], primary),
            "fees": money_str(bucket["fees"], primary),
            "refunds": money_str(bucket["refunds"], primary),
            "disputes": money_str(bucket["disputes"], primary),
            "adjustments": money_str(bucket["adjustments"],
                                     primary),
            "net": money_str(bucket["net"], primary),
        })

    by_code = Counter(f.code for f in findings)
    return {
        "transactions": len(rows),
        "errors": len(errors), "warnings": len(warnings),
        "health_score": health,
        "amount_unit": unit, "amount_unit_source": unit_source,
        "primary_currency": primary,
        "currencies": dict(currencies.most_common()),
        "types": dict(types.most_common()),
        "payouts": len(payout_by_key),
        "gross": money_str(totals["gross"], primary),
        "fees": money_str(totals["fees"], primary),
        "refunds": money_str(totals["refunds"], primary),
        "disputes": money_str(totals["disputes"], primary),
        "adjustments": money_str(totals["adjustments"], primary),
        "net": money_str(totals["net"], primary),
        "payout_total": money_str(deposits, primary),
        "effective_fee_rate_percent": fee_rate,
        "unassigned_rows": len(unassigned),
        "unassigned_net": money_str(
            sum((r["_net"] or Decimal(0)) for r in unassigned
                if r["_currency"] == primary), primary),
        "per_payout": per_payout,
        "per_month": per_month,
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts):
    cur = summary["primary_currency"]
    lines = []
    lines.append("stripe-payout-doctor %s" % VERSION)
    lines.append("Transactions: %d" % summary["transactions"])
    lines.append("Health score: %d/100" % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append("Amount unit: %s (%s)"
                 % (summary["amount_unit"],
                    summary["amount_unit_source"]))
    lines.append("")
    lines.append("Primary currency: %s  Payouts: %d"
                 % (cur, summary["payouts"]))
    lines.append("Gross: %s  Fees: %s  Refunds: %s  "
                 "Disputes: %s  Adjustments: %s"
                 % (summary["gross"], summary["fees"],
                    summary["refunds"], summary["disputes"],
                    summary["adjustments"]))
    lines.append("Net of rows: %s  Payout total: %s  "
                 "Unassigned: %d row(s), net %s"
                 % (summary["net"], summary["payout_total"],
                    summary["unassigned_rows"],
                    summary["unassigned_net"]))
    if summary["effective_fee_rate_percent"] is not None:
        lines.append("Effective fee rate on charges: %s percent"
                     % summary["effective_fee_rate_percent"])
    if summary["per_payout"]:
        lines.append("")
        lines.append("Per payout (%s):" % cur)
        for p in summary["per_payout"]:
            lines.append(
                "  %s rows %d gross %s fees %s refunds %s "
                "disputes %s net %s payout %s diff %s"
                % (p["payout_id"], p["rows"], p["gross"],
                   p["fees"], p["refunds"], p["disputes"],
                   p["net"],
                   p["payout_amount"]
                   if p["payout_amount"] is not None else "(none)",
                   p["difference"]
                   if p["difference"] is not None else "(none)"))
    if summary["per_month"]:
        lines.append("")
        lines.append("Per month (%s):" % cur)
        for m in summary["per_month"]:
            lines.append(
                "  %s rows %d gross %s fees %s refunds %s "
                "disputes %s net %s"
                % (m["month"], m["rows"], m["gross"], m["fees"],
                   m["refunds"], m["disputes"], m["net"]))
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
            shown = group if opts["verbose"] \
                else group[:opts["max_examples"]]
            for f in shown:
                where = "row %d" % f.row if f.row else "file"
                lines.append("  %s %s: %s"
                             % (where, f.txn, f.message))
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
    writer.writerow(["severity", "code", "row", "transaction",
                     "message", "fix"])
    for f in findings:
        writer.writerow([f.severity, f.code, f.row, f.txn,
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
            "missing required column(s): %s. This does not look "
            "like a Stripe payout or balance transaction export."
            % ", ".join(missing))
    rows = []
    for idx, cells in enumerate(reader, start=2):
        if not any(c.strip() for c in cells):
            continue
        record = {"_row": idx,
                  "_extra_cells": max(0, len(cells) - len(header))}
        for field, col in col_for.items():
            record[field] = cells[col] if col < len(cells) else ""
        rows.append(record)
    return rows, header, col_for


def build_parser():
    p = argparse.ArgumentParser(
        prog="stripe-payout-doctor",
        description="Audit a Stripe payout reconciliation or "
                    "balance transaction CSV export offline: "
                    "net mismatches, payout totals, duplicate "
                    "ids, oversized refunds, unmatched "
                    "disputes, fee rate outliers and rows "
                    "stuck in the balance.")
    p.add_argument("csv_file",
                   help="Stripe payout CSV export path")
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
    p.add_argument("--min-fee-rate", "--max-fee-rate",
                   type=Decimal, default=Decimal("5"),
                   metavar="PERCENT",
                   help="flag charges whose fee rate is above "
                        "this percent (default 5)")
    p.add_argument("--tolerance-cents", type=Decimal,
                   default=Decimal("1"), metavar="CENTS",
                   help="allowed rounding gap in cents for "
                        "net and payout checks (default 1)")
    p.add_argument("--currency",
                   help="expected payout currency, for example "
                        "usd; rows in another currency are "
                        "errors")
    p.add_argument("--amount-unit",
                   choices=["auto", "cents", "dollars"],
                   default="auto",
                   help="unit of amount, fee and net. Auto: "
                        "decimal points mean dollars, whole "
                        "numbers mean cents")
    p.add_argument("--verbose", action="store_true",
                   help="show every finding, not just examples")
    p.add_argument("--max-examples", type=int, default=3)
    p.add_argument("--out", help="write the report to this file")
    p.add_argument("--version", action="version",
                   version="stripe-payout-doctor " + VERSION)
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
        "max_examples": max(args.max_examples, 0),
        "min_fee_rate": args.min_fee_rate,
        "tolerance_cents": args.tolerance_cents,
        "currency": args.currency,
        "amount_unit": args.amount_unit,
        "has_payout_column": "payout_id" in col_for,
        "has_created_column": "created" in col_for,
        "has_status_column": "status" in col_for,
        "has_charge_column": "charge_id" in col_for,
    }
    findings = audit(rows, opts)
    summary = summarize(rows, findings, opts)
    if fmt == "json":
        report = json.dumps(
            {"tool": "stripe-payout-doctor", "version": VERSION,
             "summary": summary,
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
