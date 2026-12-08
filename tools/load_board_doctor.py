"""Load board audit CLI.

Reads a carrier's load board export CSV (one row per load:
load id, origin, destination, loaded miles, deadhead miles,
rate, equipment type, pickup date, broker, detention terms)
and audits it for the pricing traps that cost owner
operators real money: loads priced below the carrier's
cost per mile, loads where the deadhead miles push the
all-in rate below cost, duplicate postings of the same
load, loads whose pickup date already passed, loads with
no detention or layover terms, loads with a missing rate
or missing miles, and bad data such as malformed rows,
invalid dates, rates, and miles. It also prints a
per-load profit table at the supplied cost per mile, so
a dispatcher can see which loads actually pay before
booking one.

The average cost to operate a truck is about 2.34
dollars per mile (ATRI 2025), and deadhead runs about
17 percent of miles, yet drivers routinely accept loads
below their floor because they never computed it. DAT
and Truckstop show market rates live inside paid
subscriptions, but no free offline CLI audits a whole
board export for below-cost and stale postings before
booking. This tool does that audit offline, before the
truck rolls.

Each problem is a finding with a load id, a rule name,
a severity (error or warning), and a message. Errors are
loads that lose money, stale or duplicated postings, or
badly recorded data; warnings are patterns worth
investigating. --check exits 1 when any error is found,
and --strict also fails on warnings.

Money and miles use Decimal math, so rate per mile and
profit add up exactly. Dates are parsed defensively. A
bad date is reported as a finding and the row is still
audited on the fields that did parse, so one bad row
never crashes the run.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 load_board_doctor.py examples/sample.csv
    python3 load_board_doctor.py board.csv --json --check
    python3 load_board_doctor.py board.csv --as-of 2026-11-18
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

__version__ = "1.0.0"

DEFAULT_COST_PER_MILE = Decimal("2.34")
DEFAULT_MIN_MARGIN = Decimal("0")
CENT = Decimal("0.01")

KNOWN_EQUIPMENT = (
    "dry van", "reefer", "flatbed", "step deck", "power only",
    "hotshot", "box truck", "tanker", "container",
)

DATE_FORMATS = (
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
    """One audit finding for one load."""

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
    """Parse a date or timestamp string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a trailing Z is
    handled), plus a few common export formats. A naive value is
    read as UTC. Returns None for an empty string or a value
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
        for fmt in DATE_FORMATS:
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
    valid state for a rate. A value that is not a number, or
    a negative amount, is invalid.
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


def parse_miles(text):
    """Parse a miles field, returning (miles, is_valid).

    An empty field means no miles were recorded, which is a
    valid state for deadhead miles (no deadhead) but is
    reported by the caller for loaded miles. A value that
    is not a number, or a negative amount, is invalid.
    """
    if text is None:
        return None, True
    text = text.strip().replace(",", "")
    if not text:
        return None, True
    try:
        miles = Decimal(text)
    except InvalidOperation:
        return None, False
    if miles < 0:
        return None, False
    return miles, True


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def money(amount):
    """Format a Decimal amount as dollars and cents."""
    return "$%s" % format(amount, ",.2f")


def fmt_miles(miles):
    """Format a Decimal mile count without trailing zeros."""
    return format(miles.normalize(), "f")


def fmt_rpm(rate_per_mile):
    """Format a rate per mile to two decimals."""
    return "$%s" % format(
        rate_per_mile.quantize(CENT, rounding=ROUND_HALF_UP), ",.2f")


def fmt_date(moment):
    """Format a datetime as YYYY-MM-DD."""
    return moment.strftime("%Y-%m-%d")


def parse_csv(path, as_of):
    """Parse a load board CSV export.

    Returns (loads, findings). Each load is a dict with the
    id, origin, destination, loaded and deadhead miles,
    rate, equipment type, pickup date, broker, and detention
    terms. Rows with the wrong number of fields are reported
    as malformed-row errors and skipped, never a crash. A
    UTF-8 BOM header is handled. Extra columns are ignored.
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
        origin_column = find_column(header, ("origin", "pickup_city",
                                             "from"))
        destination_column = find_column(
            header, ("destination", "delivery_city", "to"))
        loaded_column = find_column(
            header, ("loaded_miles", "loaded", "loaded_mi",
                     "paid_miles"))
        deadhead_column = find_column(
            header, ("deadhead_miles", "deadhead", "deadhead_mi",
                     "empty_miles"))
        rate_column = find_column(header, ("rate", "load_rate",
                                           "rate_amount"))
        equipment_column = find_column(
            header, ("equipment_type", "equipment", "trailer_type"))
        pickup_column = find_column(
            header, ("pickup_date", "pickup", "pickup_at",
                     "pickup_time", "pickup_day"))
        broker_column = find_column(header, ("broker", "broker_name"))
        detention_column = find_column(
            header, ("detention_terms", "detention", "detention_policy",
                     "layover_terms"))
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
                    load_id, "duplicate-load", "error",
                    "load id appears more than once in the export, "
                    "so the same load is listed twice"))
            else:
                seen_ids.add(load_id)
            load = {"id": load_id,
                    "origin": (cells[origin_column]
                               if origin_column else ""),
                    "destination": (cells[destination_column]
                                    if destination_column else ""),
                    "loaded_miles": None,
                    "deadhead_miles": Decimal("0"),
                    "rate": None,
                    "equipment": (cells[equipment_column]
                                  if equipment_column else ""),
                    "pickup_date": None,
                    "broker": (cells[broker_column]
                               if broker_column else ""),
                    "detention_terms": (cells[detention_column]
                                        if detention_column else ""),
                    "rate_invalid": False,
                    "miles_invalid": False,
                    "line": line_number}
            if loaded_column is not None:
                raw = cells[loaded_column]
                miles, valid = parse_miles(raw)
                if not valid:
                    load["miles_invalid"] = True
                    findings.append(Finding(
                        load_id, "invalid-miles", "error",
                        "loaded_miles %r is not a valid "
                        "non-negative number, so the load could "
                        "not be priced" % raw))
                elif miles is not None and miles == 0:
                    load["miles_invalid"] = True
                    findings.append(Finding(
                        load_id, "invalid-miles", "error",
                        "loaded_miles is 0, so the rate per mile "
                        "cannot be computed"))
                else:
                    load["loaded_miles"] = miles
                if raw == "":
                    findings.append(Finding(
                        load_id, "missing-loaded-miles", "error",
                        "loaded_miles is empty, so the load "
                        "cannot be priced"))
            if deadhead_column is not None:
                raw = cells[deadhead_column]
                miles, valid = parse_miles(raw)
                if not valid:
                    load["miles_invalid"] = True
                    findings.append(Finding(
                        load_id, "invalid-miles", "error",
                        "deadhead_miles %r is not a valid "
                        "non-negative number, so the all-in rate "
                        "could not be computed" % raw))
                elif miles is not None:
                    load["deadhead_miles"] = miles
            if pickup_column is not None:
                raw = cells[pickup_column]
                if not raw:
                    findings.append(Finding(
                        load_id, "missing-pickup-date", "warning",
                        "pickup_date is empty, so the load "
                        "cannot be checked for staleness"))
                else:
                    parsed = parse_timestamp(raw)
                    if parsed is None:
                        findings.append(Finding(
                            load_id, "invalid-date", "error",
                            "pickup_date %r is not a readable date"
                            % raw))
                    else:
                        load["pickup_date"] = parsed
            if rate_column is not None:
                rate, valid = parse_money(cells[rate_column])
                if not valid:
                    load["rate_invalid"] = True
                    findings.append(Finding(
                        load_id, "invalid-rate", "error",
                        "rate %r is not a valid non-negative "
                        "amount, so it was left out of the rate "
                        "totals" % cells[rate_column]))
                else:
                    load["rate"] = rate
            loads.append(load)
    return loads, findings


def audit(loads, as_of, cost_per_mile=DEFAULT_COST_PER_MILE,
          min_margin=DEFAULT_MIN_MARGIN):
    """Audit a parsed load list and return a list of findings.

    At most one pricing finding is reported per load: a load
    priced below cost on its loaded miles, else a load whose
    all-in rate (loaded plus deadhead miles) falls below
    cost, else a load whose all-in rate clears cost but not
    cost plus --min-margin. A rate per mile exactly at cost
    passes.
    """
    findings = []
    seen_postings = {}
    for load in loads:
        load_id = load["id"]
        if not load["broker"]:
            findings.append(Finding(
                load_id, "missing-broker", "warning",
                "load has no broker name, so it cannot be "
                "counted in the per-broker summary"))
        if not load["equipment"]:
            findings.append(Finding(
                load_id, "missing-equipment", "warning",
                "load has no equipment type recorded, so it "
                "cannot be matched to a trailer"))
        elif load["equipment"].lower() not in KNOWN_EQUIPMENT:
            findings.append(Finding(
                load_id, "unknown-equipment", "warning",
                "equipment type %r is not a known type "
                "(dry van, reefer, flatbed, step deck, power "
                "only, hotshot, box truck, tanker, container), "
                "so it may be a typo" % load["equipment"]))
        if not load["detention_terms"]:
            findings.append(Finding(
                load_id, "missing-detention-terms", "warning",
                "load has no detention or layover terms, so "
                "waiting time at the shipper is unpaid"))
        if load["rate"] is None and not load["rate_invalid"]:
            findings.append(Finding(
                load_id, "missing-rate", "warning",
                "load has no rate recorded, so it was left "
                "out of the rate totals"))
        pickup = load["pickup_date"]
        if pickup is not None and pickup < as_of:
            findings.append(Finding(
                load_id, "past-pickup", "error",
                "pickup_date %s is already past the as-of "
                "date %s, so the posting is stale and should "
                "have been pulled"
                % (fmt_date(pickup), fmt_date(as_of))))
        if load["origin"] and load["destination"] \
                and pickup is not None \
                and load["rate"] is not None:
            key = (load["origin"].lower(),
                   load["destination"].lower(),
                   fmt_date(pickup),
                   str(load["rate"]),
                   load["broker"].lower())
            if key in seen_postings:
                findings.append(Finding(
                    load_id, "duplicate-posting", "error",
                    "same origin, destination, pickup date, "
                    "rate, and broker as load %s, so this "
                    "looks like the same load posted twice"
                    % seen_postings[key]))
            else:
                seen_postings[key] = load_id
        if load["rate"] is not None \
                and load["loaded_miles"] is not None \
                and not load["miles_invalid"]:
            loaded_rpm = load["rate"] / load["loaded_miles"]
            total_miles = load["loaded_miles"] \
                + load["deadhead_miles"]
            all_in_rpm = load["rate"] / total_miles
            if loaded_rpm < cost_per_mile:
                findings.append(Finding(
                    load_id, "below-cost", "error",
                    "rate %s over %s loaded miles is %s per "
                    "loaded mile, below the cost per mile of %s"
                    % (money(load["rate"]),
                       fmt_miles(load["loaded_miles"]),
                       fmt_rpm(loaded_rpm),
                       fmt_rpm(cost_per_mile))))
            elif all_in_rpm < cost_per_mile:
                findings.append(Finding(
                    load_id, "below-cost-all-in", "error",
                    "rate %s over %s loaded miles is %s per "
                    "loaded mile, but %s deadhead miles push "
                    "the all-in rate to %s per mile, below "
                    "the cost per mile of %s"
                    % (money(load["rate"]),
                       fmt_miles(load["loaded_miles"]),
                       fmt_rpm(loaded_rpm),
                       fmt_miles(load["deadhead_miles"]),
                       fmt_rpm(all_in_rpm),
                       fmt_rpm(cost_per_mile))))
            elif min_margin > 0 \
                    and all_in_rpm < cost_per_mile + min_margin:
                findings.append(Finding(
                    load_id, "below-min-margin", "error",
                    "all-in rate %s per mile clears the cost "
                    "per mile of %s but not cost plus the "
                    "minimum margin of %s"
                    % (fmt_rpm(all_in_rpm),
                       fmt_rpm(cost_per_mile),
                       fmt_rpm(min_margin))))
    return findings


def price_load(load, cost_per_mile):
    """Return the profit row for one load, or None values.

    Profit is rate minus cost per mile over every mile the
    truck drives, loaded plus deadhead. A load with no rate
    or no loaded miles cannot be priced.
    """
    if load["rate"] is None or load["loaded_miles"] is None \
            or load["miles_invalid"]:
        return {"id": load["id"],
                "origin": load["origin"],
                "destination": load["destination"],
                "loaded_miles": load["loaded_miles"],
                "deadhead_miles": load["deadhead_miles"],
                "total_miles": None,
                "rate": load["rate"],
                "loaded_rpm": None,
                "all_in_rpm": None,
                "profit": None,
                "verdict": "-"}
    total_miles = load["loaded_miles"] + load["deadhead_miles"]
    loaded_rpm = load["rate"] / load["loaded_miles"]
    all_in_rpm = load["rate"] / total_miles
    profit = load["rate"] - cost_per_mile * total_miles
    verdict = "PROFIT" if profit >= 0 else "LOSS"
    return {"id": load["id"],
            "origin": load["origin"],
            "destination": load["destination"],
            "loaded_miles": load["loaded_miles"],
            "deadhead_miles": load["deadhead_miles"],
            "total_miles": total_miles,
            "rate": load["rate"],
            "loaded_rpm": loaded_rpm,
            "all_in_rpm": all_in_rpm,
            "profit": profit,
            "verdict": verdict}


def summarize(loads, findings, cost_per_mile):
    """Return the summary counts and profit rows."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    total_rate = sum(
        (load["rate"] for load in loads
         if load["rate"] is not None), Decimal("0"))
    total_loaded = sum(
        (load["loaded_miles"] for load in loads
         if load["loaded_miles"] is not None), Decimal("0"))
    total_deadhead = sum(
        (load["deadhead_miles"] for load in loads), Decimal("0"))
    rows = [price_load(load, cost_per_mile) for load in loads]
    total_profit = sum(
        (row["profit"] for row in rows
         if row["profit"] is not None), Decimal("0"))
    below_cost = sum(
        1 for item in findings
        if item.rule in ("below-cost", "below-cost-all-in",
                         "below-min-margin"))
    duplicates = sum(
        1 for item in findings if item.rule == "duplicate-posting")
    past_pickups = sum(
        1 for item in findings if item.rule == "past-pickup")
    return {"loads": len(loads),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "below_cost_loads": below_cost,
            "duplicate_postings": duplicates,
            "past_pickups": past_pickups,
            "total_rate": total_rate,
            "total_loaded_miles": total_loaded,
            "total_deadhead_miles": total_deadhead,
            "total_profit": total_profit,
            "per_load": rows}


def render_text(loads, findings, summary, cost_per_mile):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Loads: %(loads)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Total rate: %s, total loaded miles: %s, "
                 "total deadhead miles: %s, total profit at %s "
                 "per mile: %s"
                 % (money(summary["total_rate"]),
                    fmt_miles(summary["total_loaded_miles"]),
                    fmt_miles(summary["total_deadhead_miles"]),
                    fmt_rpm(cost_per_mile),
                    money(summary["total_profit"])))
    lines.append("Below-cost loads: %d, duplicate postings: %d, "
                 "past pickups: %d"
                 % (summary["below_cost_loads"],
                    summary["duplicate_postings"],
                    summary["past_pickups"]))
    lines.append("")
    lines.append("Per-load profit table:")
    lines.append("%-6s %-14s %-14s %7s %8s %6s %9s %8s %8s %10s %-6s"
                 % ("load", "origin", "destination", "loaded",
                    "deadhead", "total", "rate", "loaded $/mi",
                    "all-in $/mi", "profit", "verdict"))
    for row in summary["per_load"]:
        loaded = fmt_miles(row["loaded_miles"]) \
            if row["loaded_miles"] is not None else "-"
        total = fmt_miles(row["total_miles"]) \
            if row["total_miles"] is not None else "-"
        rate = money(row["rate"]) \
            if row["rate"] is not None else "-"
        loaded_rpm = fmt_rpm(row["loaded_rpm"]) \
            if row["loaded_rpm"] is not None else "-"
        all_in_rpm = fmt_rpm(row["all_in_rpm"]) \
            if row["all_in_rpm"] is not None else "-"
        profit = money(row["profit"]) \
            if row["profit"] is not None else "-"
        lines.append("%-6s %-14s %-14s %7s %8s %6s %9s %8s %8s %10s %-6s"
                     % (row["id"], row["origin"][:14],
                        row["destination"][:14], loaded,
                        fmt_miles(row["deadhead_miles"]), total,
                        rate, loaded_rpm, all_in_rpm, profit,
                        row["verdict"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All loads clean.")
    return "\n".join(lines) + "\n"


def render_json(loads, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["total_rate"] = str(summary["total_rate"])
    report["total_loaded_miles"] = str(summary["total_loaded_miles"])
    report["total_deadhead_miles"] = str(
        summary["total_deadhead_miles"])
    report["total_profit"] = str(summary["total_profit"])
    per_load = []
    for row in summary["per_load"]:
        item = dict(row)
        item["loaded_miles"] = str(row["loaded_miles"]) \
            if row["loaded_miles"] is not None else None
        item["deadhead_miles"] = str(row["deadhead_miles"])
        item["total_miles"] = str(row["total_miles"]) \
            if row["total_miles"] is not None else None
        item["rate"] = str(row["rate"]) \
            if row["rate"] is not None else None
        item["loaded_rpm"] = str(row["loaded_rpm"]) \
            if row["loaded_rpm"] is not None else None
        item["all_in_rpm"] = str(row["all_in_rpm"]) \
            if row["all_in_rpm"] is not None else None
        item["profit"] = str(row["profit"]) \
            if row["profit"] is not None else None
        per_load.append(item)
    report["per_load"] = per_load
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
        prog="load-board-doctor",
        description="Audit a load board CSV export for loads "
                    "priced below cost per mile, deadhead that "
                    "pushes the all-in rate below cost, duplicate "
                    "postings, and stale pickups.")
    parser.add_argument("csv_file",
                        help="load board CSV to audit")
    parser.add_argument("--cost-per-mile", type=parse_decimal_arg,
                        default=DEFAULT_COST_PER_MILE,
                        help="the carrier's cost per mile, in "
                        "dollars, used to price every load "
                        "(default: 2.34)")
    parser.add_argument("--min-margin", type=parse_decimal_arg,
                        default=DEFAULT_MIN_MARGIN,
                        help="minimum profit per mile above cost "
                        "required on the all-in rate; loads that "
                        "clear cost but not cost plus this margin "
                        "are flagged (default: 0)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare pickup dates "
                        "against, for example 2026-11-18 "
                        "(default: now)")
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
    if args.as_of is None:
        as_of = datetime.now(timezone.utc)
    else:
        as_of = parse_timestamp(args.as_of)
        if as_of is None:
            print("error: --as-of %r is not a readable date"
                  % args.as_of, file=sys.stderr)
            return 2
    try:
        loads, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(loads, as_of,
                          cost_per_mile=args.cost_per_mile,
                          min_margin=args.min_margin))
    summary = summarize(loads, findings, args.cost_per_mile)
    if args.json:
        report = render_json(loads, findings, summary)
    else:
        report = render_text(loads, findings, summary,
                             args.cost_per_mile)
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
