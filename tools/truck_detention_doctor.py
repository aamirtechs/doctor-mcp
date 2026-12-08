"""Truck detention billing audit CLI.

Reads a carrier's detention billing CSV export (one row per
load: load id, broker, shipper or receiver, appointment
time, check-in and check-out times, free hours, detention
rate, billed amount, paid amount, claim filed date) and
audits it for the detention money that small carriers leave
on the table: detention billed below the contracted rate,
detention never billed at all (a wait past free time with
no claim filed), claims filed past the broker deadline,
detention paid below the billed amount, duplicate claims
for one load, and billed hours that do not match check-in
to check-out minus free time, plus bad data such as
malformed rows, invalid amounts and timestamps, and
missing dates.

Detention is the time a driver waits at a shipper or
receiver past the free time in the rate confirmation,
usually two hours. ATRI puts the average wait at about
3.5 hours, FMCSA estimates detention costs drivers 1.1 to
1.3 billion dollars a year in lost wages, and ATRI 2024
research puts the industry loss at 15.1 billion dollars a
year, with fewer than half of detention invoices actually
paid. The calculators that exist work out what one stop is
worth. This tool audits the carrier's own billing export,
offline, and totals what was billable, what was billed,
what was collected, and what was left on the table.

Each problem is a finding with a load id (or a broker name
for broker level findings), a rule name, a severity (error
or warning), and a message. Errors are unbilled,
underbilled, underpaid, or badly recorded money; warnings
are patterns worth investigating. --check exits 1 when any
error is found, and --strict also fails on warnings.

Money uses Decimal cents math, so totals add up exactly.
Billable hours are check-out minus check-in minus free
hours, floored at zero and rounded to two decimals. Dates
are parsed defensively. A bad date is reported as a
finding and the row is still audited on the fields that did
parse, so one bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 truck_detention_doctor.py examples/detention.csv
    python3 truck_detention_doctor.py detention.csv --json --check
    python3 truck_detention_doctor.py detention.csv --as-of 2026-11-18
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

__version__ = "1.0.0"

DEFAULT_FREE_HOURS = Decimal("2")
DEFAULT_MIN_RATE = Decimal("50")
DEFAULT_CLAIM_DAYS = 7
MISMATCH_TOLERANCE_HOURS = Decimal("0.25")
CENT = Decimal("0.01")
HOUR_STEP = Decimal("0.01")

TIMESTAMP_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%d/%m/%Y %H:%M",
    "%m/%d/%Y %H:%M",
    "%d/%m/%Y",
    "%m/%d/%Y",
)


class Finding:
    """One audit finding for one load, or for one broker."""

    def __init__(self, load, rule, severity, message):
        self.load = load
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"load": self.load, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.load, self.message)


def parse_timestamp(text):
    """Parse a timestamp string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a trailing Z is
    handled), plus a few common export formats. A naive timestamp
    is read as UTC. Returns None for an empty string or a value
    that matches no known format, so callers can report it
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
    """Parse a money field, returning (amount, is_valid).

    An empty field means no amount was recorded, which is a
    valid state for billed and paid amounts. A value that is
    not a number, or a negative amount, is invalid.
    """
    if text is None:
        return None, True
    text = text.strip().replace("$", "").replace(",", "")
    if not text:
        return None, True
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None, False
    if amount < 0:
        return None, False
    return amount, True


def parse_hours(text):
    """Parse a free hours field, returning (hours, is_valid).

    An empty field means no free hours were recorded, so the
    caller falls back to the default. A value that is not a
    number, or a negative number, is invalid.
    """
    if text is None:
        return None, True
    text = text.strip()
    if not text:
        return None, True
    try:
        hours = Decimal(text)
    except InvalidOperation:
        return None, False
    if hours < 0:
        return None, False
    return hours, True


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def money(amount):
    """Format a Decimal amount as dollars and cents."""
    return "$%s" % format(amount, ",.2f")


def fmt_hours(hours):
    """Format a Decimal hour count without trailing zeros."""
    return format(hours.normalize(), "f")


def hours_text(hours):
    """Format a billable hour count with the right singular."""
    if hours == 1:
        return "1 billable hour"
    return "%s billable hours" % fmt_hours(hours)


def parse_csv(path, as_of, free_hours_default=DEFAULT_FREE_HOURS):
    """Parse a detention billing CSV export.

    Returns (loads, findings). Each load is a dict with the
    id, broker, shipper, the parsed times, the free hours,
    the detention rate, the billed and paid amounts, the
    claim filed date, and the computed wait hours, billable
    hours, and billable amount (None when the times or the
    rate do not allow the math). Rows with the wrong number
    of fields are reported as malformed-row errors and
    skipped, never a crash. A UTF-8 BOM header is handled.
    Extra columns are ignored.
    """
    findings = []
    loads = []
    try:
        handle = open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    with handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            raise ValueError("%s is empty, no header row found" % path)
        except csv.Error as exc:
            raise ValueError("%s is not a readable CSV file: %s"
                             % (path, exc))
        header = [name.strip() for name in header]
        id_column = find_column(header, ("load_id", "load", "id"))
        if id_column is None:
            raise ValueError(
                "%s has no load_id column (header is: %s)"
                % (path, ", ".join(header)))
        broker_column = find_column(header, ("broker", "broker_name"))
        shipper_column = find_column(
            header, ("shipper", "shipper_receiver", "receiver",
                     "facility", "location"))
        appointment_column = find_column(
            header, ("appointment_at", "appointment",
                     "appointment_time"))
        check_in_column = find_column(
            header, ("check_in", "check_in_at", "checkin"))
        check_out_column = find_column(
            header, ("check_out", "check_out_at", "checkout"))
        free_hours_column = find_column(
            header, ("free_hours", "free_time_hours", "free_time"))
        rate_column = find_column(
            header, ("detention_rate", "rate", "rate_per_hour",
                     "hourly_rate"))
        billed_column = find_column(
            header, ("billed_amount", "billed", "billed_detention"))
        paid_column = find_column(
            header, ("paid_amount", "paid", "paid_detention"))
        claim_column = find_column(
            header, ("claim_filed_at", "claim_filed", "claim_date",
                     "claim_filed_date"))
        seen_ids = set()
        for line_number, row in enumerate(reader, start=2):
            if not row or all(not cell.strip() for cell in row):
                continue
            if len(row) != len(header):
                findings.append(Finding(
                    "row %d" % line_number, "malformed-row", "error",
                    "row has %d fields but the header has %d, "
                    "so the row was skipped" % (len(row), len(header))))
                continue
            cells = dict(zip(header, (cell.strip() for cell in row)))
            load_id = cells[id_column] or "row %d" % line_number
            if load_id in seen_ids:
                findings.append(Finding(
                    load_id, "duplicate-claim", "error",
                    "load id appears more than once in the export, "
                    "so the detention was claimed twice"))
            else:
                seen_ids.add(load_id)
            load = {"id": load_id,
                    "broker": (cells[broker_column]
                               if broker_column else ""),
                    "shipper": (cells[shipper_column]
                                if shipper_column else ""),
                    "appointment_at": None,
                    "check_in": None,
                    "check_out": None,
                    "free_hours": None,
                    "rate": None,
                    "billed": None,
                    "paid": None,
                    "claim_filed_at": None,
                    "wait_hours": None,
                    "billable_hours": None,
                    "billable_amount": None,
                    "line": line_number}
            for column, key, label in (
                    (appointment_column, "appointment_at",
                     "appointment_at"),
                    (check_in_column, "check_in", "check_in"),
                    (check_out_column, "check_out", "check_out"),
                    (claim_column, "claim_filed_at",
                     "claim_filed_at")):
                if column is None:
                    continue
                raw = cells[column]
                if not raw:
                    continue
                parsed = parse_timestamp(raw)
                if parsed is None:
                    findings.append(Finding(
                        load_id, "invalid-timestamp", "error",
                        "%s %r is not a readable date"
                        % (label, raw)))
                else:
                    load[key] = parsed
            for key, label in (
                    ("check_in", "check_in"),
                    ("check_out", "check_out"),
                    ("claim_filed_at", "claim_filed_at")):
                value = load[key]
                if value is not None and value > as_of:
                    findings.append(Finding(
                        load_id, "future-timestamp", "error",
                        "%s %s is after the as-of date %s"
                        % (label, value.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M"))))
            if check_in_column is not None \
                    and not cells[check_in_column]:
                findings.append(Finding(
                    load_id, "missing-times", "error",
                    "check_in is empty, so the wait time cannot "
                    "be computed"))
            if check_out_column is not None \
                    and not cells[check_out_column]:
                findings.append(Finding(
                    load_id, "missing-times", "error",
                    "check_out is empty, so the wait time cannot "
                    "be computed"))
            if free_hours_column is not None:
                hours, valid = parse_hours(cells[free_hours_column])
                if not valid:
                    findings.append(Finding(
                        load_id, "invalid-free-hours", "warning",
                        "free_hours %r is not a valid number of "
                        "hours, so the default of %s hours was "
                        "used" % (cells[free_hours_column],
                                  fmt_hours(free_hours_default))))
                    load["free_hours"] = free_hours_default
                elif hours is not None:
                    load["free_hours"] = hours
            if load["free_hours"] is None:
                load["free_hours"] = free_hours_default
            if rate_column is not None:
                rate, valid = parse_money(cells[rate_column])
                if not valid:
                    findings.append(Finding(
                        load_id, "invalid-amount", "error",
                        "detention_rate %r is not a valid "
                        "non-negative amount, so the billable "
                        "amount could not be computed"
                        % cells[rate_column]))
                else:
                    load["rate"] = rate
            for column, key, label in (
                    (billed_column, "billed", "billed_amount"),
                    (paid_column, "paid", "paid_amount")):
                if column is None:
                    continue
                amount, valid = parse_money(cells[column])
                if not valid:
                    findings.append(Finding(
                        load_id, "invalid-amount", "error",
                        "%s %r is not a valid non-negative "
                        "amount, so it was left out of the money "
                        "totals" % (label, cells[column])))
                else:
                    load[key] = amount
            compute_billable(load, as_of)
            loads.append(load)
    return loads, findings


def compute_billable(load, as_of):
    """Fill in wait, billable hours, and billable amount.

    The math is skipped when a time is missing or unreadable,
    when check-out is before check-in, or when either time is
    in the future, so a bad row cannot invent detention
    money. The billable amount is also skipped when the rate
    is missing or invalid.
    """
    check_in = load["check_in"]
    check_out = load["check_out"]
    if check_in is None or check_out is None:
        return
    if check_in > as_of or check_out > as_of:
        return
    if check_out < check_in:
        return
    seconds = Decimal(str((check_out - check_in).total_seconds()))
    wait = (seconds / Decimal("3600")).quantize(
        HOUR_STEP, rounding=ROUND_HALF_UP)
    load["wait_hours"] = wait
    billable = wait - load["free_hours"]
    if billable < 0:
        billable = Decimal("0")
    load["billable_hours"] = billable.quantize(
        HOUR_STEP, rounding=ROUND_HALF_UP)
    if load["rate"] is None:
        return
    load["billable_amount"] = (
        load["billable_hours"] * load["rate"]).quantize(
        CENT, rounding=ROUND_HALF_UP)


def audit(loads, as_of, min_rate=DEFAULT_MIN_RATE,
          claim_days=DEFAULT_CLAIM_DAYS):
    """Audit a parsed load list and return a list of findings."""
    findings = []
    for load in loads:
        load_id = load["id"]
        check_in = load["check_in"]
        check_out = load["check_out"]
        claim = load["claim_filed_at"]
        billable_hours = load["billable_hours"]
        billable_amount = load["billable_amount"]
        billed = load["billed"]
        paid = load["paid"]
        rate = load["rate"]

        if not load["broker"]:
            findings.append(Finding(
                load_id, "missing-broker", "warning",
                "load has no broker name, so it cannot be "
                "counted in the per-broker summary"))
        if check_in is not None and check_out is not None \
                and check_out < check_in:
            findings.append(Finding(
                load_id, "checkout-before-checkin", "error",
                "check_out %s is before check_in %s"
                % (check_out.strftime("%Y-%m-%d %H:%M"),
                   check_in.strftime("%Y-%m-%d %H:%M"))))
        if claim is not None and check_out is not None \
                and check_out <= as_of and claim < check_out:
            findings.append(Finding(
                load_id, "claim-before-checkout", "error",
                "claim_filed_at %s is before check_out %s, so "
                "the claim was filed before the wait ended"
                % (claim.strftime("%Y-%m-%d"),
                   check_out.strftime("%Y-%m-%d"))))

        if billable_hours is None:
            continue
        if billable_hours > 0 and rate is None:
            findings.append(Finding(
                load_id, "missing-rate", "warning",
                "load waited %s billable hours but no "
                "detention_rate was recorded, so the billable "
                "amount could not be computed"
                % fmt_hours(billable_hours)))
        if rate is not None and rate < min_rate:
            findings.append(Finding(
                load_id, "low-detention-rate", "warning",
                "detention_rate %s is below the minimum of %s "
                "per hour" % (money(rate), money(min_rate))))
        billed_amount = billed if billed is not None else Decimal("0")
        if billable_amount is None:
            if claim is None and billed_amount == 0:
                findings.append(Finding(
                    load_id, "unbilled-detention", "error",
                    "load waited %s but no claim "
                    "was filed and nothing was billed"
                    % hours_text(billable_hours)))
            continue
        if billable_hours == 0:
            if billed_amount > 0:
                findings.append(Finding(
                    load_id, "billed-no-detention", "warning",
                    "load waited inside the free time but %s "
                    "was billed anyway"
                    % money(billed_amount)))
            continue
        if claim is None and billed_amount == 0:
            findings.append(Finding(
                load_id, "unbilled-detention", "error",
                "load waited %s worth %s but no "
                "claim was filed and nothing was billed"
                % (hours_text(billable_hours),
                   money(billable_amount))))
        if billed is not None and billed < billable_amount - CENT:
            findings.append(Finding(
                load_id, "underbilled-rate", "error",
                "billed %s but the contracted rate gives %s "
                "for %s, %s short"
                % (money(billed), money(billable_amount),
                   hours_text(billable_hours),
                   money(billable_amount - billed))))
        if billed is not None and billed > billable_amount + CENT:
            findings.append(Finding(
                load_id, "overbilled-rate", "warning",
                "billed %s but the contracted rate gives %s "
                "for %s, %s over"
                % (money(billed), money(billable_amount),
                   hours_text(billable_hours),
                   money(billed - billable_amount))))
        if billed is not None and rate is not None and rate > 0 \
                and billed > 0:
            implied = (billed / rate).quantize(
                HOUR_STEP, rounding=ROUND_HALF_UP)
            if abs(implied - billable_hours) \
                    > MISMATCH_TOLERANCE_HOURS:
                findings.append(Finding(
                    load_id, "billed-hours-mismatch", "warning",
                    "billed %s at %s per hour implies %s billed "
                    "hours, but check-in to check-out minus free "
                    "time gives %s"
                    % (money(billed), money(rate),
                       fmt_hours(implied),
                       hours_text(billable_hours))))
        if claim is None and billed_amount > 0:
            findings.append(Finding(
                load_id, "billed-no-claim", "warning",
                "billed %s but no claim_filed_at was recorded, "
                "so the claim cannot be chased"
                % money(billed_amount)))
        if paid is not None and billed is not None \
                and paid < billed:
            findings.append(Finding(
                load_id, "underpaid-detention", "error",
                "paid %s against a billed %s, %s short"
                % (money(paid), money(billed),
                   money(billed - paid))))
        if claim is not None and check_out is not None \
                and check_out <= as_of:
            deadline = check_out + timedelta(days=claim_days)
            if claim > deadline:
                late_days = (claim - deadline).days
                findings.append(Finding(
                    load_id, "late-claim", "error",
                    "claim filed %s, %d days after the %d-day "
                    "deadline (%s)"
                    % (claim.strftime("%Y-%m-%d"), late_days,
                       claim_days,
                       deadline.strftime("%Y-%m-%d"))))
    return findings


def summarize_brokers(loads):
    """Return the per-broker summary rows for live loads."""
    per_broker = {}
    for load in loads:
        broker = load["broker"] or "(no broker)"
        row = per_broker.setdefault(broker, {
            "broker": broker, "loads": 0,
            "billable": Decimal("0"), "billed": Decimal("0"),
            "collected": Decimal("0")})
        row["loads"] += 1
        if load["billable_amount"] is not None:
            row["billable"] += load["billable_amount"]
        if load["billed"] is not None:
            row["billed"] += load["billed"]
        if load["paid"] is not None:
            row["collected"] += load["paid"]
    rows = []
    for row in sorted(per_broker.values(),
                      key=lambda item: item["broker"]):
        row["left"] = row["billable"] - row["collected"]
        rows.append(row)
    return rows


def summarize(loads, findings):
    """Return the summary counts for a load list and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    total_billable = sum(
        (load["billable_amount"] for load in loads
         if load["billable_amount"] is not None), Decimal("0"))
    total_billed = sum(
        (load["billed"] for load in loads
         if load["billed"] is not None), Decimal("0"))
    total_collected = sum(
        (load["paid"] for load in loads
         if load["paid"] is not None), Decimal("0"))
    detention_loads = sum(
        1 for load in loads
        if load["billable_hours"] is not None
        and load["billable_hours"] > 0)
    unbilled = sum(
        1 for item in findings if item.rule == "unbilled-detention")
    underpaid = sum(
        1 for item in findings if item.rule == "underpaid-detention")
    return {"loads": len(loads),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "detention_loads": detention_loads,
            "unbilled_loads": unbilled,
            "underpaid_loads": underpaid,
            "total_billable": total_billable,
            "total_billed": total_billed,
            "total_collected": total_collected,
            "left_on_table": total_billable - total_collected,
            "per_broker": summarize_brokers(loads)}


def render_text(loads, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Loads: %(loads)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Total billable: %s, total billed: %s, "
                 "total collected: %s, left on the table: %s"
                 % (money(summary["total_billable"]),
                    money(summary["total_billed"]),
                    money(summary["total_collected"]),
                    money(summary["left_on_table"])))
    lines.append("Loads with detention: %(detention_loads)d, "
                 "unbilled detention loads: %(unbilled_loads)d, "
                 "underpaid loads: %(underpaid_loads)d" % summary)
    lines.append("")
    lines.append("Per-broker summary:")
    lines.append("%-16s %6s %12s %12s %12s %12s"
                 % ("broker", "loads", "billable", "billed",
                    "collected", "left"))
    for row in summary["per_broker"]:
        lines.append("%-16s %6d %12s %12s %12s %12s"
                     % (row["broker"], row["loads"],
                        money(row["billable"]), money(row["billed"]),
                        money(row["collected"]), money(row["left"])))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All loads clean.")
    return "\n".join(lines) + "\n"


def render_json(loads, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["total_billable"] = str(summary["total_billable"])
    report["total_billed"] = str(summary["total_billed"])
    report["total_collected"] = str(summary["total_collected"])
    report["left_on_table"] = str(summary["left_on_table"])
    for row in report["per_broker"]:
        row["billable"] = str(row["billable"])
        row["billed"] = str(row["billed"])
        row["collected"] = str(row["collected"])
        row["left"] = str(row["left"])
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def parse_decimal_arg(text):
    """Parse a Decimal CLI argument, or raise a usage error."""
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(
            "%r is not a valid number" % text)
    if value < 0:
        raise argparse.ArgumentTypeError(
            "value must be at least 0")
    return value


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="truck-detention-doctor",
        description="Audit a detention billing CSV export for "
                    "unbilled, underbilled, and underpaid detention.")
    parser.add_argument("csv_file",
                        help="detention billing CSV to audit")
    parser.add_argument("--free-hours", type=parse_decimal_arg,
                        default=DEFAULT_FREE_HOURS,
                        help="free hours before detention starts "
                        "when a row leaves free_hours blank "
                        "(default: 2)")
    parser.add_argument("--min-rate", type=parse_decimal_arg,
                        default=DEFAULT_MIN_RATE,
                        help="a detention rate below this many "
                        "dollars per hour is flagged as low "
                        "(default: 50)")
    parser.add_argument("--claim-days", type=int,
                        default=DEFAULT_CLAIM_DAYS,
                        help="a claim filed more than this many "
                        "days after check-out is late "
                        "(default: %d)" % DEFAULT_CLAIM_DAYS)
    parser.add_argument("--as-of", default=None,
                        help="date to compare timestamps against, "
                        "for example 2026-11-18 (default: now)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on warnings")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    if args.claim_days < 0:
        print("error: --claim-days must be at least 0",
              file=sys.stderr)
        return 2
    if args.as_of is None:
        as_of = datetime.now(timezone.utc)
    else:
        as_of = parse_timestamp(args.as_of)
        if as_of is None:
            print("error: --as-of %r is not a readable date"
                  % args.as_of, file=sys.stderr)
            return 2
    try:
        loads, findings = parse_csv(args.csv_file, as_of,
                                    free_hours_default=args.free_hours)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(loads, as_of,
                          min_rate=args.min_rate,
                          claim_days=args.claim_days))
    summary = summarize(loads, findings)
    if args.json:
        report = render_json(loads, findings, summary)
    else:
        report = render_text(loads, findings, summary)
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
    if args.check:
        if summary["errors"] > 0:
            return 1
        if args.strict and summary["warnings"] > 0:
            return 1
    return 0


def main_entry():
    """Console script entry point."""
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
