"""Carrier safety snapshot audit CLI.

Reads a carrier safety snapshot CSV export (one row per
carrier: carrier name, MC number, operation type, CSA
BASIC percentiles for Unsafe Driving, HOS Compliance,
Crash Indicator, Vehicle Maintenance, Driver Fitness,
Controlled Substances, and Hazmat Compliance, safety
rating, inspection count, out-of-service rate, and
reportable crashes in 24 months) and audits it against
the FMCSA intervention thresholds and the broker vetting
rules that decide whether a carrier gets the load.

Every broker and dispatcher vets a carrier before
tendering a load, because tendering to a flagged carrier
is the core of negligent-selection exposure. FMCSA flags
a general carrier for intervention at 65 percent in
Unsafe Driving, HOS Compliance, and Crash Indicator,
and at 80 percent in the other BASICs. Hazmat carriers
are flagged at 60 and 75, and passenger carriers at 50
and 65. A Conditional or Unsatisfactory safety rating, an
out-of-service rate above the national average, and a
carrier with too few inspections to score are all
reasons to hold the load. FMCSA SAFER and vetting SaaS
tools such as Carrier411, Highway, and MyCarrierPackets
check one carrier at a time inside paid tools; no free
offline CLI audits a whole carrier list CSV against the
threshold table.

Each problem is a finding with a carrier (the MC number),
a rule name, a severity (error or warning), and a
message. Errors are intervention-level problems and
badly recorded numbers; warnings are vetting signals
worth investigating. Every audited carrier gets a
verdict: HOLD when it has any error, CAUTION when it
has warnings only, and PASS when it is clean. --check
exits 1 when any error is found, and --strict also
fails on warnings.

Percentiles use Decimal math, so a percentile exactly on
a threshold is caught and a percentile a tenth below it
passes. A bad row is reported as a finding and the row
is still audited on the fields that did parse, so one
bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 carrier_safety_doctor.py examples/carrier-safety.csv
    python3 carrier_safety_doctor.py carrier-safety.csv --json --check
    python3 carrier_safety_doctor.py carrier-safety.csv --as-of 2026-11-18 --oos-limit 20
"""

import argparse
import csv
import json
import os
import sys
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

__version__ = "1.0.0"

DEFAULT_OOS_LIMIT = Decimal("20")
DEFAULT_MIN_INSPECTIONS = 5
DEFAULT_STALE_DAYS = 90

# FMCSA intervention thresholds per operation type. The
# high-priority BASICs (Unsafe Driving, HOS Compliance,
# Crash Indicator) use the lower threshold; the other
# BASICs use the higher one.
THRESHOLDS = {
    "general": {"high": Decimal("65"), "other": Decimal("80")},
    "hazmat": {"high": Decimal("60"), "other": Decimal("75")},
    "passenger": {"high": Decimal("50"), "other": Decimal("65")},
}

HIGH_PRIORITY_BASICS = ("unsafe_driving", "hos_compliance",
                        "crash_indicator")

# BASIC field name, column label, and display name.
BASICS = (
    ("unsafe_driving", "Unsafe Driving"),
    ("hos_compliance", "HOS Compliance"),
    ("crash_indicator", "Crash Indicator"),
    ("vehicle_maintenance", "Vehicle Maintenance"),
    ("driver_fitness", "Driver Fitness"),
    ("controlled_substances", "Controlled Substances"),
    ("hazmat_compliance", "Hazmat Compliance"),
)

BASIC_COLUMNS = {
    "unsafe_driving": ("unsafe_driving", "unsafe",
                       "unsafe_driving_percentile"),
    "hos_compliance": ("hos_compliance", "hos",
                       "hos_compliance_percentile"),
    "crash_indicator": ("crash_indicator", "crash",
                        "crash_indicator_percentile"),
    "vehicle_maintenance": ("vehicle_maintenance", "vehicle",
                            "vehicle_maintenance_percentile"),
    "driver_fitness": ("driver_fitness", "fitness",
                       "driver_fitness_percentile"),
    "controlled_substances": ("controlled_substances",
                              "controlled",
                              "controlled_substances_percentile"),
    "hazmat_compliance": ("hazmat_compliance", "hazmat",
                          "hazmat_compliance_percentile"),
}

OPERATION_ALIASES = {
    "general": "general",
    "general freight": "general",
    "hazmat": "hazmat",
    "hm": "hazmat",
    "passenger": "passenger",
    "passenger carrier": "passenger",
}

VALID_RATINGS = ("satisfactory", "conditional",
                 "unsatisfactory", "none", "not rated", "unrated")

BAD_RATINGS = ("conditional", "unsatisfactory")


class Finding:
    """One audit finding for one carrier, or file level."""

    def __init__(self, carrier, rule, severity, message,
                 row_index=None):
        self.carrier = carrier
        self.rule = rule
        self.severity = severity
        self.message = message
        self.row_index = row_index

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"carrier": self.carrier, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.carrier, self.message)


def parse_number(text):
    """Parse a number field, returning (value, is_valid, was_empty).

    Accepts a plain number with an optional dollar sign and
    thousands commas. An empty field means no number was
    recorded. A value that is not a number, or a negative
    number, is invalid.
    """
    if text is None:
        return None, True, True
    raw = text.strip().replace("$", "").replace(",", "")
    if not raw:
        return None, True, True
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None, False, False
    if value < 0:
        return None, False, False
    return value, True, False


def parse_percentile(text):
    """Parse a BASIC percentile, returning (value, is_valid, was_empty).

    A percentile is a number from 0 to 100. An empty field
    means the BASIC was not scored for this carrier, which
    is normal when FMCSA has too little data. A value
    outside 0 to 100, or not a number, is invalid.
    """
    value, valid, empty = parse_number(text)
    if not valid or empty or value is None:
        return value, valid, empty
    if value > 100:
        return None, False, False
    return value, True, False


def parse_count(text):
    """Parse a whole-number count, returning (value, is_valid, was_empty).

    Counts such as inspections and crashes must be
    non-negative integers. A decimal count is invalid.
    """
    value, valid, empty = parse_number(text)
    if not valid or empty or value is None:
        return value, valid, empty
    if value != value.to_integral_value():
        return None, False, False
    return int(value), True, False


def parse_date(text):
    """Parse a date string into a date, or None.

    Accepts ISO dates (2026-11-01), day/month/year, and
    month/day/year. Returns None for an empty string or a
    value that matches no known form.
    """
    if text is None:
        return None
    raw = text.strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        pass
    for fmt in ("%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def normalize_mc(text):
    """Normalize an MC number for duplicate detection.

    Strips whitespace, uppercases, removes a leading MC
    prefix, and keeps digits only, so MC123456, mc-123456,
    and 123456 all compare equal.
    """
    raw = text.strip().upper()
    if raw.startswith("MC"):
        raw = raw[2:]
    return "".join(char for char in raw if char.isdigit())


def normalize_operation(text):
    """Normalize an operation type, or None when unknown."""
    if text is None:
        return None
    return OPERATION_ALIASES.get(text.strip().lower())


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def fmt_percent(value):
    """Format a Decimal percentile without trailing zeros, or n/a."""
    if value is None:
        return "n/a"
    return format(value.normalize(), "f")


def fmt_int(value):
    """Format an integer count with thousands commas, or n/a."""
    if value is None:
        return "n/a"
    return format(value, ",")


def parse_csv(path, as_of, stale_days=DEFAULT_STALE_DAYS):
    """Parse a carrier safety snapshot CSV export.

    Returns (rows, findings). Each row is a dict with the
    carrier name, MC number, operation type, the seven
    BASIC percentiles, safety rating, inspection count,
    out-of-service rate, reportable crashes in 24 months,
    and snapshot date. Rows with the wrong number of
    fields, or with no MC number, are reported as findings
    and skipped, never a crash. A UTF-8 BOM header is
    handled. Extra columns are ignored.
    """
    findings = []
    rows = []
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
        carrier_column = find_column(
            header, ("carrier", "carrier_name", "name", "company"))
        if carrier_column is None:
            raise ValueError(
                "%s has no carrier column (header is: %s)"
                % (path, ", ".join(header)))
        mc_column = find_column(
            header, ("mc_number", "mc", "mc_no", "mc_num"))
        if mc_column is None:
            raise ValueError(
                "%s has no MC number column (header is: %s)"
                % (path, ", ".join(header)))
        operation_column = find_column(
            header, ("operation_type", "operation", "carrier_type",
                     "type"))
        basic_columns = {}
        for field, names in BASIC_COLUMNS.items():
            basic_columns[field] = find_column(header, names)
        rating_column = find_column(header, ("safety_rating", "rating"))
        inspections_column = find_column(
            header, ("inspections", "inspection_count",
                     "total_inspections"))
        oos_column = find_column(
            header, ("oos_rate", "out_of_service_rate", "oos"))
        crashes_column = find_column(
            header, ("crashes", "reportable_crashes", "crashes_24mo",
                     "crashes_24_months"))
        snapshot_column = find_column(
            header, ("snapshot_date", "date", "as_of_date"))
        seen_mc = {}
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
            mc_raw = cells[mc_column]
            if not mc_raw:
                findings.append(Finding(
                    "row %d" % line_number, "empty-mc", "error",
                    "row has no MC number, so the row was skipped"))
                continue
            mc_key = normalize_mc(mc_raw)
            if not mc_key:
                findings.append(Finding(
                    "row %d" % line_number, "empty-mc", "error",
                    "MC number %r has no digits, so the row was "
                    "skipped" % mc_raw))
                continue
            row_index = len(rows)
            record = {"carrier": cells[carrier_column],
                      "mc": mc_raw,
                      "mc_key": mc_key,
                      "operation": None,
                      "operation_raw": "",
                      "basics": {},
                      "rating": None,
                      "rating_raw": "",
                      "inspections": None,
                      "inspections_empty": True,
                      "oos_rate": None,
                      "oos_rate_empty": True,
                      "crashes": None,
                      "crashes_empty": True,
                      "snapshot_date": None,
                      "snapshot_raw": "",
                      "line": line_number}
            if mc_key in seen_mc:
                findings.append(Finding(
                    mc_raw, "duplicate-mc", "error",
                    "MC number %s already appears for %s, so the "
                    "same carrier may be counted twice"
                    % (mc_raw, seen_mc[mc_key]),
                    row_index=row_index))
            else:
                seen_mc[mc_key] = cells[carrier_column] or mc_raw
            if operation_column is not None:
                raw = cells[operation_column]
                record["operation_raw"] = raw
                if raw:
                    normalized = normalize_operation(raw)
                    if normalized is None:
                        findings.append(Finding(
                            mc_raw, "invalid-operation-type", "error",
                            "operation type %r is not general, "
                            "hazmat, or passenger, so the general "
                            "thresholds are used" % raw,
                            row_index=row_index))
                        record["operation"] = "general"
                    else:
                        record["operation"] = normalized
                else:
                    record["operation"] = "general"
            else:
                record["operation"] = "general"
            for field, label in BASICS:
                column = basic_columns[field]
                if column is None:
                    record["basics"][field] = None
                    continue
                value, valid, empty = parse_percentile(cells[column])
                if not valid:
                    findings.append(Finding(
                        mc_raw, "invalid-percentile", "error",
                        "%s percentile %r is not a number from 0 "
                        "to 100" % (label, cells[column]),
                        row_index=row_index))
                else:
                    record["basics"][field] = value
            if rating_column is not None:
                raw = cells[rating_column]
                record["rating_raw"] = raw
                if raw:
                    normalized = raw.strip().lower()
                    if normalized not in VALID_RATINGS:
                        findings.append(Finding(
                            mc_raw, "invalid-rating", "error",
                            "safety rating %r is not Satisfactory, "
                            "Conditional, Unsatisfactory, None, or "
                            "Not Rated" % raw,
                            row_index=row_index))
                    else:
                        record["rating"] = normalized
            if inspections_column is not None:
                value, valid, empty = parse_count(
                    cells[inspections_column])
                record["inspections_empty"] = empty
                if not valid:
                    findings.append(Finding(
                        mc_raw, "invalid-number", "error",
                        "inspections %r is not a valid "
                        "non-negative whole number"
                        % cells[inspections_column],
                        row_index=row_index))
                else:
                    record["inspections"] = value
            if oos_column is not None:
                value, valid, empty = parse_percentile(
                    cells[oos_column])
                record["oos_rate_empty"] = empty
                if not valid:
                    findings.append(Finding(
                        mc_raw, "invalid-number", "error",
                        "out-of-service rate %r is not a number "
                        "from 0 to 100" % cells[oos_column],
                        row_index=row_index))
                else:
                    record["oos_rate"] = value
            if crashes_column is not None:
                value, valid, empty = parse_count(
                    cells[crashes_column])
                record["crashes_empty"] = empty
                if not valid:
                    findings.append(Finding(
                        mc_raw, "invalid-number", "error",
                        "crashes %r is not a valid non-negative "
                        "whole number" % cells[crashes_column],
                        row_index=row_index))
                else:
                    record["crashes"] = value
            if snapshot_column is not None:
                raw = cells[snapshot_column]
                record["snapshot_raw"] = raw
                if raw:
                    parsed = parse_date(raw)
                    if parsed is None:
                        findings.append(Finding(
                            mc_raw, "invalid-date", "error",
                            "snapshot date %r is not a readable "
                            "date (use 2026-11-01)" % raw,
                            row_index=row_index))
                    else:
                        record["snapshot_date"] = parsed
            rows.append(record)
    return rows, findings


def threshold_for(operation, basic):
    """Return the intervention threshold for a BASIC and operation type."""
    group = "high" if basic in HIGH_PRIORITY_BASICS else "other"
    return THRESHOLDS[operation][group]


def audit(rows, as_of, oos_limit=DEFAULT_OOS_LIMIT,
          min_inspections=DEFAULT_MIN_INSPECTIONS,
          stale_days=DEFAULT_STALE_DAYS, crashes_limit=None):
    """Audit parsed rows and return a list of findings.

    Each BASIC percentile at or above its intervention
    threshold for the carrier type is an error. A
    Conditional or Unsatisfactory safety rating is an
    error. An out-of-service rate above the limit is a
    warning. Fewer inspections than the minimum is a
    warning. Reportable crashes above an explicit crashes_limit
    are an error. A snapshot date in the future, or older
    than the stale window, is a warning.
    """
    findings = []
    as_of_date = as_of.date()
    for row_index, row in enumerate(rows):
        mc = row["mc"]
        name = row["carrier"] or mc
        operation = row["operation"] or "general"
        for field, label in BASICS:
            value = row["basics"].get(field)
            if value is None:
                continue
            threshold = threshold_for(operation, field)
            if value >= threshold:
                findings.append(Finding(
                    mc, "basic-threshold", "error",
                    "%s percentile %s is at or above the %s "
                    "intervention threshold for %s carriers "
                    "(%s)" % (label, fmt_percent(value),
                              fmt_percent(threshold), operation,
                              name),
                    row_index=row_index))
        if row["rating"] in BAD_RATINGS:
            findings.append(Finding(
                mc, "safety-rating", "error",
                "safety rating is %s, so the carrier is held "
                "for vetting (%s)"
                % (row["rating"].capitalize(), name),
                row_index=row_index))
        if row["oos_rate"] is not None \
                and row["oos_rate"] > oos_limit:
            findings.append(Finding(
                mc, "high-oos-rate", "warning",
                "out-of-service rate %s%% is above the %s%% "
                "limit (%s)"
                % (fmt_percent(row["oos_rate"]),
                   fmt_percent(oos_limit), name),
                row_index=row_index))
        if row["inspections"] is not None \
                and row["inspections"] < min_inspections:
            findings.append(Finding(
                mc, "too-few-inspections", "warning",
                "only %s inspections on record, below the %s "
                "needed to score the carrier reliably (%s)"
                % (fmt_int(row["inspections"]), min_inspections,
                   name),
                row_index=row_index))
        if crashes_limit is not None and row["crashes"] is not None \
                and row["crashes"] > crashes_limit:
            findings.append(Finding(
                mc, "high-crashes", "error",
                "%s reportable crashes in 24 months is above "
                "the %s limit (%s)"
                % (fmt_int(row["crashes"]), crashes_limit, name),
                row_index=row_index))
        snapshot = row["snapshot_date"]
        if snapshot is not None:
            if snapshot > as_of_date:
                findings.append(Finding(
                    mc, "future-snapshot", "warning",
                    "snapshot date %s is after the as-of date "
                    "%s, so the snapshot is from the future (%s)"
                    % (snapshot.isoformat(),
                       as_of_date.isoformat(), name),
                    row_index=row_index))
            elif (as_of_date - snapshot).days > stale_days:
                findings.append(Finding(
                    mc, "stale-snapshot", "warning",
                    "snapshot date %s is %s days old, past the "
                    "%s-day vetting window (%s)"
                    % (snapshot.isoformat(),
                       (as_of_date - snapshot).days, stale_days,
                       name),
                    row_index=row_index))
    return findings


def verdicts(rows, findings):
    """Return a per-carrier verdict entry for each row.

    HOLD when the carrier has any error, CAUTION when it
    has warnings only, PASS when it is clean.
    """
    entries = []
    for row_index, row in enumerate(rows):
        errors = sum(1 for item in findings
                     if item.row_index == row_index
                     and item.severity == "error")
        warnings = sum(1 for item in findings
                       if item.row_index == row_index
                       and item.severity == "warning")
        if errors > 0:
            verdict = "HOLD"
        elif warnings > 0:
            verdict = "CAUTION"
        else:
            verdict = "PASS"
        entries.append({"carrier": row["carrier"],
                        "mc": row["mc"],
                        "operation_type": row["operation"] or "general",
                        "verdict": verdict,
                        "errors": errors,
                        "warnings": warnings})
    return entries


def summarize(rows, findings, entries):
    """Return the summary counts for rows and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    total_inspections = sum((row["inspections"] for row in rows
                             if row["inspections"] is not None), 0)
    total_crashes = sum((row["crashes"] for row in rows
                         if row["crashes"] is not None), 0)
    return {"carriers": len(rows),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "hold": sum(1 for item in entries
                        if item["verdict"] == "HOLD"),
            "caution": sum(1 for item in entries
                           if item["verdict"] == "CAUTION"),
            "pass": sum(1 for item in entries
                        if item["verdict"] == "PASS"),
            "total_inspections": total_inspections,
            "total_crashes": total_crashes,
            "verdicts": entries}


def render_text(rows, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Carriers: %(carriers)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("HOLD: %(hold)d, CAUTION: %(caution)d, "
                 "PASS: %(pass)d" % summary)
    lines.append("Total inspections: %s, total reportable "
                 "crashes (24 months): %s"
                 % (fmt_int(summary["total_inspections"]),
                    fmt_int(summary["total_crashes"])))
    highest_oos = max((record for record in rows
                       if record["oos_rate"] is not None),
                      key=lambda record: record["oos_rate"], default=None)
    if highest_oos is not None:
        lines.append("Highest out-of-service rate: %s (%s): %s%%, "
                     "%s inspections"
                     % (highest_oos["carrier"] or highest_oos["mc"],
                        highest_oos["mc"], fmt_percent(highest_oos["oos_rate"]),
                        fmt_int(highest_oos["inspections"])))
    lines.append("")
    lines.append("Per-carrier verdicts:")
    lines.append("%-28s %-10s %-10s %-8s %6s %8s"
                 % ("carrier", "mc", "type", "verdict",
                    "errors", "warnings"))
    for entry in summary["verdicts"]:
        lines.append("%-28s %-10s %-10s %-8s %6d %8d"
                     % (entry["carrier"][:28], entry["mc"][:10],
                        entry["operation_type"][:10],
                        entry["verdict"], entry["errors"],
                        entry["warnings"]))
    worst = sorted((entry for entry in summary["verdicts"]
                    if entry["errors"] > 0),
                   key=lambda entry: (-entry["errors"], entry["carrier"],
                                      entry["mc"]))[:5]
    if worst:
        lines.append("")
        lines.append("Carriers with the most errors:")
        lines.append("%-28s %-10s %6s %8s"
                     % ("carrier", "mc", "errors", "warnings"))
        for entry in worst:
            lines.append("%-28s %-10s %6d %8d"
                         % (entry["carrier"][:28], entry["mc"][:10],
                            entry["errors"], entry["warnings"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All carriers clean.")
    return "\n".join(lines) + "\n"


def render_json(rows, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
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


def parse_oos_arg(text):
    """Parse an out-of-service limit CLI argument, or raise a usage error."""
    value = parse_decimal_arg(text)
    if value > 100:
        raise argparse.ArgumentTypeError(
            "value must be at most 100")
    return value


def parse_int_arg(text):
    """Parse a non-negative integer CLI argument, or raise a usage error."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not a valid whole number" % text)
    if value < 0:
        raise argparse.ArgumentTypeError(
            "value must be at least 0")
    return value


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="carrier-safety-doctor",
        description="Audit a carrier safety snapshot CSV "
                    "export against FMCSA intervention "
                    "thresholds and broker vetting rules.")
    parser.add_argument("csv_file",
                        help="carrier safety snapshot CSV to audit")
    parser.add_argument("--oos-limit", type=parse_oos_arg,
                        default=DEFAULT_OOS_LIMIT,
                        help="an out-of-service rate above this "
                        "percent is flagged (default: 20)")
    parser.add_argument("--min-inspections", type=parse_int_arg,
                        default=DEFAULT_MIN_INSPECTIONS,
                        help="a carrier with fewer inspections "
                        "than this is flagged as too thin to "
                        "score (default: 5)")
    parser.add_argument("--crashes-limit", type=parse_int_arg,
                        default=None,
                        help="flag more than this many reportable "
                        "crashes in 24 months (disabled by default)")
    parser.add_argument("--stale-days", type=parse_int_arg,
                        default=DEFAULT_STALE_DAYS,
                        help="a snapshot older than this many days "
                        "is flagged as stale (default: 90)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare snapshot dates "
                        "against, for example 2026-11-18 "
                        "(default: now)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on warnings")
    parser.add_argument("--verdicts-out", default=None,
                        help="write per-carrier verdicts to a CSV file")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    return parser


def parse_as_of(text):
    """Parse an --as-of date into an aware datetime, or None."""
    if text is None:
        return datetime.now(timezone.utc)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    if args.out is not None and args.verdicts_out is not None \
            and os.path.abspath(args.out) == os.path.abspath(args.verdicts_out):
        print("error: --out and --verdicts-out must use different files",
              file=sys.stderr)
        return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    try:
        rows, findings = parse_csv(args.csv_file, as_of,
                                   stale_days=args.stale_days)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(rows, as_of,
                          oos_limit=args.oos_limit,
                          min_inspections=args.min_inspections,
                          stale_days=args.stale_days,
                          crashes_limit=args.crashes_limit))
    entries = verdicts(rows, findings)
    summary = summarize(rows, findings, entries)
    if args.verdicts_out is not None:
        try:
            with open(args.verdicts_out, "w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=[
                    "carrier", "mc", "operation_type", "verdict", "errors", "warnings"])
                writer.writeheader()
                writer.writerows(entries)
        except OSError as exc:
            print("error: cannot write %s: %s" % (args.verdicts_out, exc),
                  file=sys.stderr)
            return 2
    if args.json:
        report = render_json(rows, findings, summary)
    else:
        report = render_text(rows, findings, summary)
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
