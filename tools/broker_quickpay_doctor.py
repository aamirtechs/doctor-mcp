"""Broker payment and quick-pay audit CLI.

Reads a broker payment and quick-pay CSV export (one row per load:
load id, broker, invoice amount, invoice date, paid date, payment
method, quick-pay flag, quick-pay fee, standard terms days) and
audits it for the money a carrier quietly loses on broker payments:
quick-pay fees above a cap, loads where quick pay cost more than
factoring would have, invoices paid after standard terms with no
quick pay, duplicate payments for the same load, quick-pay fees
charged on factored invoices, and bad data, plus per-broker fee and
days-to-pay tables.

Quick pay is the broker's offer to pay in 1 or 2 days for a cut of
the load, typically 1.5 to 5 percent. TQL charges 5 percent for
1-day pay and J.B. Hunt 1.5 percent for 2-day pay. On a 2,000 dollar
invoice, quick pay at 2 percent costs 40 dollars while factoring
at 3 percent costs 60 dollars, so the cheaper choice flips load by
load. Picking quick pay on every load without checking the fee, or
paying the fee on an invoice that was already factored, is real
money across a month. Factoring portals and TMS tools show one
invoice at a time inside paid accounts, so this tool audits the
whole payment export offline, before the next settlement.

Each problem is a finding with a load id, a rule name, a severity
(error or warning), and a message. Errors are fees over the cap,
late payments with no quick pay, duplicate payments, fees on
factored invoices, and badly recorded data; warnings are patterns
worth investigating. --check exits 1 when any error is found, and
--strict also fails on warnings.

Money uses Decimal and is rounded to cents, so 0.1 plus 0.2 style
float errors never leak into a report. Fee percent is the fee over
the invoice amount. A fee exactly at the cap passes; only a fee
strictly above the cap is flagged. The quick-pay versus factoring
comparison uses the same rule: a fee exactly equal to the factoring
cost passes. A fee above the cap gets only the fee-above-cap error,
not also the quick-pay versus factoring warning, because the cap
finding already covers it; the warning fires when the fee is within
the cap but still costs more than factoring would have, which shows
up when --factor-rate is set below --fee-cap.

Dates are parsed defensively. A row with a bad date, a bad amount,
a bad fee, bad terms, or a missing load id or broker is reported as
an error finding and skipped, so one bad row never crashes the run.
A malformed row (wrong number of fields) is reported and skipped
the same way.

Zero dependencies, Python 3.10 or newer, standard library only.

Usage:
    python3 broker_quickpay_doctor.py examples/sample.csv
    python3 broker_quickpay_doctor.py payments.csv --json --check
    python3 broker_quickpay_doctor.py payments.csv --as-of 2026-11-18
    python3 broker_quickpay_doctor.py payments.csv --fee-cap 2 --factor-rate 2
"""

import argparse
import csv
import io
import json
import sys
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

__version__ = "1.0.0"

CENT = Decimal("0.01")
HUNDRED = Decimal("100")
DEFAULT_FEE_CAP = Decimal("3")
DEFAULT_FACTOR_RATE = Decimal("3")
DEFAULT_TERMS_DAYS = 30
FACTORING_METHODS = {"factoring", "factored", "factor"}
TRUE_FLAGS = {"yes", "y", "true", "1"}
FALSE_FLAGS = {"no", "n", "false", "0", ""}


class Finding:
    """One audit finding: load id, rule, severity, message."""

    def __init__(self, load_id, rule, severity, message):
        self.load_id = load_id
        self.rule = rule
        self.severity = severity
        self.message = message

    def __str__(self):
        return "%s [%s] %s: %s" % (
            self.load_id, self.severity, self.rule, self.message)

    def as_dict(self):
        return {"load": self.load_id, "rule": self.rule,
                "severity": self.severity, "message": self.message}


def parse_iso_date(text):
    """Parse an ISO date YYYY-MM-DD, returning a date or None."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text:
        return None
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return None
    if parsed.isoformat() != text:
        return None
    return parsed


def parse_money(text):
    """Parse a money amount, returning a Decimal or None.

    A leading dollar sign and thousands commas are stripped, so
    exports like $2,000.00 parse. The result is rounded to cents.
    """
    if not isinstance(text, str):
        return None
    cleaned = text.strip().replace("$", "").replace(",", "")
    if not cleaned:
        return None
    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        return None
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def parse_terms(text):
    """Parse standard terms days, returning an int or None."""
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    if not cleaned:
        return None
    try:
        value = int(cleaned)
    except ValueError:
        return None
    return value


def parse_flag(text):
    """Parse a yes/no flag, returning True, False, or None."""
    if not isinstance(text, str):
        return None
    cleaned = text.strip().lower()
    if cleaned in TRUE_FLAGS:
        return True
    if cleaned in FALSE_FLAGS:
        return False
    return None


def find_column(header, names):
    """Find the first header name present, case-insensitive."""
    lowered = [name.strip().lower() for name in header]
    for wanted in names:
        if wanted in lowered:
            return header[lowered.index(wanted)]
    return None


def parse_csv_text(text, as_of):
    """Parse a broker payment CSV export from text.

    Returns (loads, findings). Each load is a dict with the id,
    broker, parsed invoice amount, invoice date, paid date,
    payment method, quick-pay flag, quick-pay fee, and standard
    terms days. Rows with the wrong number of fields, a missing
    load id or broker, an invalid amount, fee, date, or terms
    value are reported as error findings and skipped, never a
    crash. A UTF-8 BOM header is handled. Extra columns are
    ignored.
    """
    findings = []
    loads = []
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("input is empty, no header row found")
    except csv.Error as exc:
        raise ValueError("input is not a readable CSV file: %s" % exc)
    header = [name.strip() for name in header]
    id_column = find_column(header, ("load_id", "load", "id"))
    if id_column is None:
        raise ValueError(
            "input has no load_id column (header is: %s)"
            % ", ".join(header))
    broker_column = find_column(header, ("broker", "broker_name"))
    if broker_column is None:
        raise ValueError(
            "input has no broker column (header is: %s)"
            % ", ".join(header))
    amount_column = find_column(
        header, ("invoice_amount", "amount", "invoice_total"))
    if amount_column is None:
        raise ValueError(
            "input has no invoice_amount column (header is: %s)"
            % ", ".join(header))
    invoice_date_column = find_column(
        header, ("invoice_date", "invoiced", "date"))
    paid_date_column = find_column(
        header, ("paid_date", "payment_date", "date_paid"))
    method_column = find_column(
        header, ("payment_method", "method", "pay_method"))
    quickpay_column = find_column(
        header, ("quick_pay", "quickpay", "quick_pay_flag",
                 "is_quick_pay"))
    fee_column = find_column(
        header, ("quick_pay_fee", "quickpay_fee", "fee",
                 "quick_pay_amount"))
    terms_column = find_column(
        header, ("standard_terms_days", "terms_days", "terms",
                 "net_terms"))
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
        row_findings = []
        broker = cells[broker_column] if broker_column else ""
        if not broker:
            row_findings.append(Finding(
                load_id, "missing-broker", "error",
                "broker is missing, so the row was skipped"))
        amount = None
        if amount_column is not None:
            raw = cells[amount_column]
            if not raw:
                row_findings.append(Finding(
                    load_id, "invalid-amount", "error",
                    "invoice amount is missing, "
                    "so the row was skipped"))
            else:
                amount = parse_money(raw)
                if amount is None:
                    row_findings.append(Finding(
                        load_id, "invalid-amount", "error",
                        "invoice amount %r is not a readable "
                        "amount, so the row was skipped" % raw))
                elif amount <= 0:
                    row_findings.append(Finding(
                        load_id, "invalid-amount", "error",
                        "invoice amount %s must be positive, "
                        "so the row was skipped" % amount))
        invoice_date = None
        if invoice_date_column is not None:
            raw = cells[invoice_date_column]
            if raw:
                invoice_date = parse_iso_date(raw)
                if invoice_date is None:
                    row_findings.append(Finding(
                        load_id, "invalid-date", "error",
                        "invoice date %r is not a valid ISO date "
                        "YYYY-MM-DD, so the row was skipped" % raw))
        paid_date = None
        if paid_date_column is not None:
            raw = cells[paid_date_column]
            if raw:
                paid_date = parse_iso_date(raw)
                if paid_date is None:
                    row_findings.append(Finding(
                        load_id, "invalid-date", "error",
                        "paid date %r is not a valid ISO date "
                        "YYYY-MM-DD, so the row was skipped" % raw))
        fee = Decimal("0.00")
        if fee_column is not None:
            raw = cells[fee_column]
            if raw:
                parsed_fee = parse_money(raw)
                if parsed_fee is None:
                    row_findings.append(Finding(
                        load_id, "invalid-fee", "error",
                        "quick-pay fee %r is not a readable "
                        "amount, so the row was skipped" % raw))
                elif parsed_fee < 0:
                    row_findings.append(Finding(
                        load_id, "invalid-fee", "error",
                        "quick-pay fee %s must not be negative, "
                        "so the row was skipped" % parsed_fee))
                else:
                    fee = parsed_fee
        terms = DEFAULT_TERMS_DAYS
        if terms_column is not None:
            raw = cells[terms_column]
            if raw:
                parsed_terms = parse_terms(raw)
                if parsed_terms is None:
                    row_findings.append(Finding(
                        load_id, "invalid-terms", "error",
                        "standard terms days %r is not a whole "
                        "number, so the row was skipped" % raw))
                elif parsed_terms < 0:
                    row_findings.append(Finding(
                        load_id, "invalid-terms", "error",
                        "standard terms days %d must not be "
                        "negative, so the row was skipped"
                        % parsed_terms))
                else:
                    terms = parsed_terms
        if row_findings:
            findings.extend(row_findings)
            continue
        quick_pay = False
        if quickpay_column is not None:
            raw = cells[quickpay_column]
            parsed = parse_flag(raw)
            if parsed is None:
                findings.append(Finding(
                    load_id, "unknown-quickpay-flag", "warning",
                    "quick-pay flag %r is not a recognised yes "
                    "or no value, so the load was treated as "
                    "not quick pay" % raw))
            else:
                quick_pay = parsed
        loads.append({
            "id": load_id,
            "broker": broker,
            "amount": amount,
            "invoice_date": invoice_date,
            "paid_date": paid_date,
            "method": (cells[method_column].lower()
                       if method_column else ""),
            "quick_pay": quick_pay,
            "fee": fee,
            "terms": terms,
            "line": line_number,
        })
    return loads, findings


def parse_csv(path, as_of):
    """Parse a broker payment CSV export from a file path."""
    try:
        with open(path, newline="", encoding="utf-8-sig") as handle:
            text = handle.read()
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    return parse_csv_text(text, as_of)


def fee_percent(amount, fee):
    """Quick-pay fee as a percent of the invoice amount."""
    if amount == 0:
        return Decimal("0.00")
    return (fee / amount * HUNDRED).quantize(
        CENT, rounding=ROUND_HALF_UP)


def audit(loads, as_of, fee_cap, factor_rate):
    """Audit parsed loads, returning a list of findings."""
    findings = []
    paid_ids = set()
    for load in loads:
        load_id = load["id"]
        amount = load["amount"]
        fee = load["fee"]
        invoice_date = load["invoice_date"]
        paid_date = load["paid_date"]
        if paid_date is not None:
            if load_id in paid_ids:
                findings.append(Finding(
                    load_id, "duplicate-payment", "error",
                    "load %s was already paid once, so this "
                    "second payment looks like a duplicate"
                    % load_id))
            else:
                paid_ids.add(load_id)
        if invoice_date is not None and invoice_date > as_of:
            findings.append(Finding(
                load_id, "future-invoice-date", "warning",
                "invoice date %s is after the reference date %s"
                % (invoice_date.isoformat(), as_of.isoformat())))
        if paid_date is not None and paid_date > as_of:
            findings.append(Finding(
                load_id, "future-paid-date", "warning",
                "paid date %s is after the reference date %s"
                % (paid_date.isoformat(), as_of.isoformat())))
        if (invoice_date is not None and paid_date is not None
                and paid_date < invoice_date):
            findings.append(Finding(
                load_id, "paid-before-invoice", "error",
                "paid date %s is before invoice date %s"
                % (paid_date.isoformat(), invoice_date.isoformat())))
        if load["method"] in FACTORING_METHODS:
            if fee > 0:
                findings.append(Finding(
                    load_id, "quickpay-fee-on-factored", "error",
                    "quick-pay fee %s was charged on a factored "
                    "invoice, so the carrier paid twice for "
                    "fast money" % fee))
        elif fee > 0 and not load["quick_pay"]:
            findings.append(Finding(
                load_id, "fee-without-quickpay", "error",
                "quick-pay fee %s was charged but the load is "
                "not marked quick pay" % fee))
        if load["quick_pay"]:
            if fee <= 0:
                findings.append(Finding(
                    load_id, "quickpay-no-fee", "warning",
                    "load is marked quick pay but no quick-pay "
                    "fee is recorded"))
            elif fee > amount * fee_cap / HUNDRED:
                findings.append(Finding(
                    load_id, "fee-above-cap", "error",
                    "quick-pay fee %s is %s percent of the %s "
                    "invoice, above the %s percent cap"
                    % (fee, fee_percent(amount, fee), amount,
                       fee_cap)))
            elif fee > amount * factor_rate / HUNDRED:
                findings.append(Finding(
                    load_id, "quickpay-costs-more-than-factoring",
                    "warning",
                    "quick-pay fee %s is %s percent of the %s "
                    "invoice, more than factoring at %s percent "
                    "(%s) would have cost"
                    % (fee, fee_percent(amount, fee), amount,
                       factor_rate,
                       (amount * factor_rate / HUNDRED).quantize(
                           CENT, rounding=ROUND_HALF_UP))))
        if paid_date is not None and invoice_date is not None:
            days_to_pay = (paid_date - invoice_date).days
            if days_to_pay > load["terms"] and not load["quick_pay"]:
                findings.append(Finding(
                    load_id, "late-payment-no-quickpay", "error",
                    "invoice was paid %d days after invoicing, "
                    "past the %d day standard terms, with no "
                    "quick pay" % (days_to_pay, load["terms"])))
        elif (paid_date is None and invoice_date is not None
                and (as_of - invoice_date).days > load["terms"]):
            findings.append(Finding(
                load_id, "unpaid-past-terms", "warning",
                "invoice is still unpaid %d days after invoicing, "
                "past the %d day standard terms"
                % ((as_of - invoice_date).days, load["terms"])))
    return findings


def summarize(loads, findings, as_of):
    """Build the summary counts and per-broker tables."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings if item.severity == "warning")
    total_invoiced = sum((load["amount"] for load in loads),
                         Decimal("0.00"))
    total_fees = sum((load["fee"] for load in loads), Decimal("0.00"))
    rule_counts = {}
    for item in findings:
        rule_counts[item.rule] = rule_counts.get(item.rule, 0) + 1
    brokers = {}
    for load in loads:
        entry = brokers.setdefault(load["broker"], {
            "loads": 0, "invoiced": Decimal("0.00"),
            "fees": Decimal("0.00"), "above_cap": 0,
            "paid": 0, "days_total": 0, "late": 0})
        entry["loads"] += 1
        entry["invoiced"] += load["amount"]
        entry["fees"] += load["fee"]
        if load["paid_date"] is not None and load["invoice_date"] is not None:
            days = (load["paid_date"] - load["invoice_date"]).days
            entry["paid"] += 1
            entry["days_total"] += days
            if days > load["terms"] and not load["quick_pay"]:
                entry["late"] += 1
    fee_table = []
    days_table = []
    for broker in sorted(brokers):
        entry = brokers[broker]
        fee_table.append({
            "broker": broker,
            "loads": entry["loads"],
            "invoiced": entry["invoiced"],
            "fees": entry["fees"],
            "avg_fee_percent": fee_percent(entry["invoiced"],
                                           entry["fees"]),
            "above_cap": sum(
                1 for item in findings
                if item.rule == "fee-above-cap"
                and any(load["id"] == item.load_id
                        and load["broker"] == broker
                        for load in loads)),
        })
        days_table.append({
            "broker": broker,
            "paid": entry["paid"],
            "avg_days_to_pay": (
                round(entry["days_total"] / entry["paid"], 1)
                if entry["paid"] else None),
            "late": entry["late"],
        })
    return {
        "reference_date": as_of.isoformat(),
        "loads": len(loads),
        "findings": len(findings),
        "errors": errors,
        "warnings": warnings,
        "total_invoiced": total_invoiced,
        "total_fees": total_fees,
        "rule_counts": rule_counts,
        "fee_table": fee_table,
        "days_table": days_table,
    }


def money_str(amount):
    return f"{amount:.2f}"


def render_text(loads, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Loads: %(loads)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Total invoiced: %s, total quick-pay fees: %s"
                 % (money_str(summary["total_invoiced"]),
                    money_str(summary["total_fees"])))
    for rule in sorted(summary["rule_counts"]):
        lines.append("%s: %d" % (rule, summary["rule_counts"][rule]))
    lines.append("")
    lines.append("Per-broker fees:")
    lines.append("%-16s %5s %12s %12s %8s %9s"
                 % ("broker", "loads", "invoiced", "fees",
                    "avg fee %", "above cap"))
    for row in summary["fee_table"]:
        lines.append("%-16s %5d %12s %12s %8s %9d"
                     % (row["broker"][:16], row["loads"],
                        money_str(row["invoiced"]),
                        money_str(row["fees"]),
                        money_str(row["avg_fee_percent"]),
                        row["above_cap"]))
    lines.append("")
    lines.append("Per-broker days to pay:")
    lines.append("%-16s %5s %15s %5s"
                 % ("broker", "paid", "avg days to pay", "late"))
    for row in summary["days_table"]:
        lines.append("%-16s %5d %15s %5d"
                     % (row["broker"][:16], row["paid"],
                        ("%.1f" % row["avg_days_to_pay"]
                         if row["avg_days_to_pay"] is not None else "-"),
                        row["late"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All loads clean.")
    return "\n".join(lines) + "\n"


def render_json(loads, findings, summary):
    """Render the JSON report."""
    report = {
        "reference_date": summary["reference_date"],
        "loads": summary["loads"],
        "findings": summary["findings"],
        "errors": summary["errors"],
        "warnings": summary["warnings"],
        "total_invoiced": money_str(summary["total_invoiced"]),
        "total_fees": money_str(summary["total_fees"]),
        "rule_counts": summary["rule_counts"],
        "fee_table": [
            {"broker": row["broker"], "loads": row["loads"],
             "invoiced": money_str(row["invoiced"]),
             "fees": money_str(row["fees"]),
             "avg_fee_percent": money_str(row["avg_fee_percent"]),
             "above_cap": row["above_cap"]}
            for row in summary["fee_table"]],
        "days_table": [
            {"broker": row["broker"], "paid": row["paid"],
             "avg_days_to_pay": row["avg_days_to_pay"],
             "late": row["late"]}
            for row in summary["days_table"]],
        "findings_list": [item.as_dict() for item in findings],
    }
    return json.dumps(report, indent=2) + "\n"


def parse_percent_arg(text):
    """Parse a non-negative percent CLI argument."""
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(
            "%r is not a valid percent" % text)
    if value < 0:
        raise argparse.ArgumentTypeError("value must be at least 0")
    return value


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="broker-quickpay-doctor",
        description="Audit a broker payment and quick-pay CSV "
                    "export for quick-pay fees above a cap, loads "
                    "where quick pay cost more than factoring, "
                    "invoices paid after standard terms with no "
                    "quick pay, duplicate payments, quick-pay "
                    "fees on factored invoices, and bad data.")
    parser.add_argument("csv_file", nargs="?", default=None,
                        help="broker payment CSV to audit, or '-' "
                             "or omitted for stdin")
    parser.add_argument("--as-of", default=None,
                        help="date to compare invoice and paid "
                             "dates against, for example 2026-11-18 "
                             "(default: today)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on warnings")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--fee-cap", type=parse_percent_arg,
                        default=DEFAULT_FEE_CAP,
                        help="quick-pay fee percent above which a "
                             "load is flagged (default: 3)")
    parser.add_argument("--factor-rate", type=parse_percent_arg,
                        default=DEFAULT_FACTOR_RATE,
                        help="factoring rate percent used for the "
                             "quick-pay versus factoring comparison "
                             "(default: 3)")
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    if args.as_of is None:
        as_of = date.today()
    else:
        as_of = parse_iso_date(args.as_of)
        if as_of is None:
            print("error: --as-of %r is not a valid ISO date "
                  "YYYY-MM-DD" % args.as_of, file=sys.stderr)
            return 2
    try:
        if args.csv_file is None or args.csv_file == "-":
            loads, findings = parse_csv_text(sys.stdin.read(), as_of)
        else:
            loads, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(loads, as_of, args.fee_cap,
                          args.factor_rate))
    summary = summarize(loads, findings, as_of)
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
        failed = summary["errors"] > 0 or (
            args.strict and summary["warnings"] > 0)
        if failed:
            if not args.json:
                reasons = []
                if summary["errors"] > 0:
                    reasons.append("%d error(s) found"
                                   % summary["errors"])
                if args.strict and summary["warnings"] > 0:
                    reasons.append("%d warning(s) found"
                                   % summary["warnings"])
                print("CHECK FAILED: " + "; ".join(reasons))
            return 1
        if not args.json:
            print("CHECK PASSED: no errors found"
                  + ("" if not args.strict
                     else " and no warnings found"))
    return 0


def main_entry():
    """Console script entry point."""
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
