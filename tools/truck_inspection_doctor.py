"""Fleet DVIR and pre-trip inspection audit CLI.

Reads a fleet driver vehicle inspection report (DVIR) and
pre-trip inspection CSV export and audits every inspection
for the compliance problems that put a truck out of service:
units with a missed daily inspection, defects with no repair
certification, safety-critical defects with the truck still
dispatched, defects reported twice with no fix, inspections
with no driver signature, duplicate inspection ids, and bad
data such as malformed rows, invalid or future dates, and
missing fields.

49 CFR 396.11 and 396.13 require a daily driver vehicle
inspection report covering 11 named items, a repair
certification before the truck runs again, and 3-month
retention, and the FMCSA 2026 rule explicitly authorizes
electronic DVIRs. Electronic DVIRs live in paid fleet SaaS,
but nobody audits the exported inspections file offline to
say which units are out of compliance. This tool is that
audit: it flags every gap from the export alone, and never
touches your fleet system.

Each problem is a finding with an inspection id, a rule
name, a severity (error or warning), and a message. Errors
are compliance failures or data that cannot be trusted;
warnings are patterns worth investigating. --check exits 1
when any error is found, and --strict also fails on
warnings.

Dates are parsed defensively. A bad date is reported as a
finding and the row is still audited on the fields that did
parse, so one bad row never crashes the run.

Zero dependencies, Python 3.10 or newer, standard library only.

Usage:
    python3 truck_inspection_doctor.py examples/inspections.csv
    python3 truck_inspection_doctor.py inspections.csv --json --check
    python3 truck_inspection_doctor.py inspections.csv --as-of 2026-11-18
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timedelta, timezone

__version__ = "1.0.0"

KNOWN_SEVERITIES = {"none", "minor", "safety-critical"}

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

TRUE_VALUES = {"yes", "true", "1", "y", "t"}
FALSE_VALUES = {"no", "false", "0", "n", "f", ""}


class Finding:
    """One audit finding for one inspection, or for the fleet."""

    def __init__(self, inspection, rule, severity, message):
        self.inspection = inspection
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"inspection": self.inspection, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.inspection, self.message)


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


def parse_bool(text):
    """Parse a yes/no style field into True, False, or None.

    Returns None for an empty string or an unreadable value, so
    callers can report it instead of guessing.
    """
    if text is None:
        return None
    text = text.strip().lower()
    if text in TRUE_VALUES:
        return True
    if text in FALSE_VALUES:
        return False
    return None


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def parse_csv(path, as_of):
    """Parse a fleet inspection CSV export.

    Returns (inspections, findings). Each inspection is a dict
    with the id, unit, driver, inspection date, defect fields,
    repair certification, dispatch flag, signature flag, and
    odometer. Rows with the wrong number of fields are reported
    as malformed-row errors and skipped, never a crash. A UTF-8
    BOM header is handled. Extra columns are ignored.
    """
    findings = []
    inspections = []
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
        id_column = find_column(
            header, ("inspection_id", "id", "dvir_id"))
        if id_column is None:
            raise ValueError(
                "%s has no inspection_id or id column "
                "(header is: %s)" % (path, ", ".join(header)))
        unit_column = find_column(
            header, ("unit_id", "unit", "truck_id", "vehicle_id"))
        if unit_column is None:
            raise ValueError(
                "%s has no unit_id or unit column "
                "(header is: %s)" % (path, ", ".join(header)))
        date_column = find_column(
            header, ("inspection_date", "date", "dvir_date",
                     "inspected_at"))
        if date_column is None:
            raise ValueError(
                "%s has no inspection_date or date column "
                "(header is: %s)" % (path, ", ".join(header)))
        driver_column = find_column(header, ("driver", "driver_name"))
        defect_column = find_column(
            header, ("defect_found", "defect", "has_defect"))
        severity_column = find_column(
            header, ("defect_severity", "severity"))
        description_column = find_column(
            header, ("defect_description", "defect",
                     "description"))
        certified_column = find_column(
            header, ("repair_certified", "certified",
                     "repair_certification"))
        certified_at_column = find_column(
            header, ("repair_certified_at", "certified_at"))
        dispatched_column = find_column(
            header, ("dispatched", "dispatched_after_defect"))
        signed_column = find_column(
            header, ("driver_signed", "signed", "signature"))
        odometer_column = find_column(
            header, ("odometer", "odometer_reading", "miles"))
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
            inspection_id = cells[id_column]
            if not inspection_id:
                findings.append(Finding(
                    "row %d" % line_number, "missing-inspection-id",
                    "error",
                    "row has no inspection id, so the inspection "
                    "cannot be matched to a unit"))
                inspection_id = "row %d" % line_number
            if inspection_id in seen_ids:
                findings.append(Finding(
                    inspection_id, "duplicate-inspection-id", "error",
                    "inspection id appears more than once in the "
                    "export"))
            else:
                seen_ids.add(inspection_id)
            unit_id = cells[unit_column]
            if not unit_id:
                findings.append(Finding(
                    inspection_id, "missing-unit-id", "error",
                    "inspection has no unit id, so it cannot be "
                    "matched to a truck"))
            date_raw = cells[date_column]
            inspection_date = None
            if not date_raw:
                findings.append(Finding(
                    inspection_id, "missing-inspection-date", "error",
                    "inspection has no inspection date, so the "
                    "daily inspection chain cannot be checked"))
            else:
                inspection_date = parse_timestamp(date_raw)
                if inspection_date is None:
                    findings.append(Finding(
                        inspection_id, "invalid-timestamp", "error",
                        "inspection_date %r is not a readable date"
                        % date_raw))
                elif inspection_date > as_of:
                    findings.append(Finding(
                        inspection_id, "future-timestamp", "error",
                        "inspection_date %s is after the as-of "
                        "date %s"
                        % (inspection_date.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M"))))
            certified_at = None
            if certified_at_column:
                certified_raw = cells[certified_at_column]
                if certified_raw:
                    certified_at = parse_timestamp(certified_raw)
                    if certified_at is None:
                        findings.append(Finding(
                            inspection_id, "invalid-timestamp",
                            "error",
                            "repair_certified_at %r is not a "
                            "readable date" % certified_raw))
            inspections.append({
                "id": inspection_id,
                "unit": unit_id,
                "driver": (cells[driver_column]
                           if driver_column else ""),
                "date": inspection_date,
                "date_raw": date_raw,
                "defect_found": (parse_bool(cells[defect_column])
                                 if defect_column else False),
                "severity": (cells[severity_column].lower()
                             if severity_column else ""),
                "description": (cells[description_column]
                                if description_column else ""),
                "repair_certified": (parse_bool(cells[certified_column])
                                     if certified_column else False),
                "certified_at": certified_at,
                "dispatched": (parse_bool(cells[dispatched_column])
                               if dispatched_column else False),
                "driver_signed": (parse_bool(cells[signed_column])
                                  if signed_column else False),
                "odometer": (cells[odometer_column]
                             if odometer_column else ""),
                "line": line_number})
    return inspections, findings


def audit(inspections, as_of):
    """Audit a parsed inspection list and return findings."""
    findings = []
    by_unit = {}
    for inspection in inspections:
        if inspection["unit"]:
            by_unit.setdefault(inspection["unit"], []).append(
                inspection)
    defect_groups = {}
    for inspection in inspections:
        if inspection["defect_found"] and inspection["description"]:
            key = (inspection["unit"],
                   inspection["description"].strip().lower())
            defect_groups.setdefault(key, []).append(inspection)
    for group in defect_groups.values():
        group.sort(key=lambda item: item["date"] or datetime.min.replace(
            tzinfo=timezone.utc))
    for inspection in inspections:
        inspection_id = inspection["id"]
        unit = inspection["unit"]
        date = inspection["date"]
        defect_found = inspection["defect_found"]
        severity = inspection["severity"]
        description = inspection["description"]
        certified = inspection["repair_certified"]
        dispatched = inspection["dispatched"]
        signed = inspection["driver_signed"]

        if signed is False:
            findings.append(Finding(
                inspection_id, "missing-signature", "error",
                "inspection has no driver signature, so the DVIR "
                "is not a signed driver report"))
        if not inspection["odometer"]:
            findings.append(Finding(
                inspection_id, "missing-odometer", "warning",
                "inspection has no odometer reading, so mileage "
                "between inspections cannot be checked"))
        if defect_found:
            if not severity:
                findings.append(Finding(
                    inspection_id, "missing-severity", "error",
                    "a defect was found but no defect severity "
                    "is recorded"))
            elif severity not in KNOWN_SEVERITIES:
                findings.append(Finding(
                    inspection_id, "invalid-severity", "error",
                    "defect severity %r is not a known severity "
                    "(none, minor, safety-critical)" % severity))
            if not description:
                findings.append(Finding(
                    inspection_id, "defect-no-description", "warning",
                    "a defect was found but no defect description "
                    "is recorded, so the repair cannot be "
                    "matched to a fix"))
            if severity == "safety-critical":
                if not certified:
                    findings.append(Finding(
                        inspection_id, "defect-not-certified",
                        "error",
                        "a safety-critical defect has no repair "
                        "certification, so the truck must not run "
                        "until it is certified"))
                if dispatched:
                    findings.append(Finding(
                        inspection_id, "safety-critical-dispatched",
                        "error",
                        "a safety-critical defect was found and "
                        "the truck was still dispatched"))
            elif severity == "minor" and not certified:
                findings.append(Finding(
                    inspection_id, "minor-defect-uncertified",
                    "warning",
                    "a minor defect has no repair certification, "
                    "so it should be fixed before it becomes a "
                    "safety problem"))
            if description and unit:
                key = (unit, description.strip().lower())
                group = defect_groups.get(key, [])
                if len(group) >= 2:
                    position = group.index(inspection)
                    if position > 0 and not certified:
                        findings.append(Finding(
                            inspection_id, "duplicate-defect",
                            "error",
                            "defect %r on unit %s was already "
                            "reported and has no repair "
                            "certification, so it was reported "
                            "twice with no fix"
                            % (description, unit)))
                    if position > 0 and any(
                            item["repair_certified"]
                            for item in group[:position]):
                        findings.append(Finding(
                            inspection_id, "recurring-defect",
                            "warning",
                            "defect %r on unit %s was certified "
                            "before and came back, so the fix did "
                            "not hold" % (description, unit)))
    for unit, group in sorted(by_unit.items()):
        dated = [item for item in group
                 if item["date"] is not None and item["date"] <= as_of]
        if not dated:
            continue
        latest = max(dated, key=lambda item: item["date"])
        gap_days = (as_of.date() - latest["date"].date()).days
        if gap_days > 1:
            findings.append(Finding(
                latest["id"], "missed-inspection", "error",
                "unit %s has no inspection since %s, so the "
                "daily inspection for %s is missing"
                % (unit,
                   latest["date"].strftime("%Y-%m-%d"),
                   (as_of.date() - timedelta(days=1)).isoformat())))
    return findings


def summarize(inspections, findings, as_of):
    """Return the summary counts for an inspection list."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    units = {item["unit"] for item in inspections if item["unit"]}
    missed_units = set()
    for unit in units:
        dated = [item for item in inspections
                 if item["unit"] == unit
                 and item["date"] is not None
                 and item["date"] <= as_of]
        if not dated:
            continue
        latest = max(item["date"] for item in dated)
        if (as_of.date() - latest.date()).days > 1:
            missed_units.add(unit)
    safety = sum(1 for item in inspections
                 if item["severity"] == "safety-critical")
    uncertified = sum(1 for item in inspections
                      if item["defect_found"]
                      and not item["repair_certified"])
    per_unit = {}
    for inspection in inspections:
        unit = inspection["unit"] or "(no unit)"
        row = per_unit.setdefault(unit, {
            "unit": unit, "inspections": 0, "defects": 0,
            "safety_critical": 0, "uncertified": 0})
        row["inspections"] += 1
        if inspection["defect_found"]:
            row["defects"] += 1
            if inspection["severity"] == "safety-critical":
                row["safety_critical"] += 1
            if not inspection["repair_certified"]:
                row["uncertified"] += 1
    units_table = sorted(per_unit.values(),
                         key=lambda item: item["unit"])
    return {"inspections": len(inspections),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "units": len(units),
            "units_missed": len(missed_units),
            "safety_critical": safety,
            "uncertified_defects": uncertified,
            "per_unit": units_table}


def render_text(inspections, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Inspections: %(inspections)d, findings: "
                 "%(findings)d, errors: %(errors)d, warnings: "
                 "%(warnings)d" % summary)
    lines.append("Units: %(units)d, units with a missed daily "
                 "inspection: %(units_missed)d, safety-critical "
                 "defects: %(safety_critical)d, uncertified "
                 "defects: %(uncertified_defects)d" % summary)
    lines.append("")
    lines.append("Per-unit summary:")
    lines.append("%-10s %12s %8s %8s %12s"
                 % ("unit", "inspections", "defects", "safety",
                    "uncertified"))
    for row in summary["per_unit"]:
        lines.append("%-10s %12d %8d %8d %12d"
                     % (row["unit"], row["inspections"],
                        row["defects"], row["safety_critical"],
                        row["uncertified"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All inspections clean.")
    return "\n".join(lines) + "\n"


def render_json(inspections, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="truck-inspection-doctor",
        description="Audit a fleet DVIR and pre-trip inspection "
                    "CSV export for missed inspections, "
                    "uncertified defects, and inspection problems.")
    parser.add_argument("csv_file", help="inspection CSV export "
                        "to audit")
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
    if args.as_of is None:
        as_of = datetime.now(timezone.utc)
    else:
        as_of = parse_timestamp(args.as_of)
        if as_of is None:
            print("error: --as-of %r is not a readable date"
                  % args.as_of, file=sys.stderr)
            return 2
    try:
        inspections, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(inspections, as_of))
    summary = summarize(inspections, findings, as_of)
    if args.json:
        report = render_json(inspections, findings, summary)
    else:
        report = render_text(inspections, findings, summary)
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
