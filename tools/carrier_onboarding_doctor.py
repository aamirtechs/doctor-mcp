"""Carrier onboarding packet audit CLI.

Reads a carrier onboarding packet CSV export (from a
broker or dispatcher spreadsheet, a TMS export, or a
manual packet checklist) and audits every carrier for
the problems that quietly put a load at risk: a missing
W-9, expired or low-limit insurance, inactive FMCSA
operating authority, a missing certificate of
insurance, duplicate MC numbers, and new-entrant
carriers still inside their 18 month probationary
window. It also prints a readiness count (carriers
with no error findings) and a per-authority-status
table, so a dispatcher can see at a glance which
carriers are ready to book and which packets need
chasing.

Every broker and dispatcher vets carriers before the
first load, because the FMCSA liability floor is
$750,000 and $100,000 of cargo cover is the usual
requirement, and a carrier with lapsed insurance or
revoked authority leaves the broker holding the claim.
Carrier vetting lives in paid SaaS tools, but nobody
audits the packet spreadsheet itself first to say
which carriers are ready, which are one document away,
and which must not be booked. This tool is that audit:
it ranks the packets in the export alone, and never
touches a live FMCSA lookup.

Each problem is a finding with a carrier id, a rule
name, a severity (error or warning), and a message.
Errors are missing documents, expired or low-limit
insurance, inactive authority, duplicate MC numbers,
and data that cannot be trusted; warnings are
insurance expiring soon, new-entrant carriers, and a
missing DOT number. --check exits 1 when any error is
found, and --strict also fails on warnings.

Dates are parsed defensively. A bad date or amount is
reported as a finding and the row is still audited on
the fields that did parse, so one bad row never crashes
the run.

Zero dependencies, Python 3.10 or newer, standard library only.

Usage:
    python3 carrier_onboarding_doctor.py examples/packets.csv
    python3 carrier_onboarding_doctor.py packets.csv --json --check
    python3 carrier_onboarding_doctor.py packets.csv --as-of 2026-11-18
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

__version__ = "1.0.0"

DEFAULT_MIN_LIABILITY = 750000
DEFAULT_MIN_CARGO = 100000
DEFAULT_EXPIRY_DAYS = 30
DEFAULT_NEW_ENTRANT_DAYS = 548

KNOWN_AUTHORITY_STATUSES = {"active", "inactive", "revoked",
                            "pending"}

YES_VALUES = {"yes", "y", "true", "1", "received", "on file",
              "present", "filed"}
NO_VALUES = {"no", "n", "false", "0", "not received", "missing"}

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
    """One audit finding for one carrier."""

    def __init__(self, carrier, rule, severity, message):
        self.carrier = carrier
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"carrier": self.carrier, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.carrier, self.message)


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


def parse_amount(text):
    """Parse an amount string into a Decimal, or None.

    Accepts plain numbers with an optional currency symbol or
    thousands separators (for example "$1,000,000" and "750000").
    Returns None for an empty string, a value that is not a
    number, or a number that is zero or negative.
    """
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    cleaned = text.replace("$", "").replace(",", "").strip()
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    if value <= 0:
        return None
    return value


def parse_yes_no(text):
    """Parse a yes/no cell into True, False, or None.

    Returns None for an empty cell or a value that is neither
    a recognized yes nor a recognized no, so callers can fall
    back to a derived value instead of guessing.
    """
    if text is None:
        return None
    value = text.strip().lower()
    if not value:
        return None
    if value in YES_VALUES:
        return True
    if value in NO_VALUES:
        return False
    return None


def normalize_mc_number(text):
    """Normalize an MC number to its digits, or an empty string.

    Exports write the same MC number as "MC-1001", "1001", or
    "MC 1001"; comparing digits only catches the duplicate
    either way.
    """
    if text is None:
        return ""
    return "".join(char for char in text.strip() if char.isdigit())


def normalize_authority_status(text):
    """Normalize an authority status to a canonical status string.

    Returns "active", "inactive", "revoked", or "pending", or an
    empty string for an unknown value. A status of "new entrant"
    counts as active here, since new-entrant carriers do hold
    active authority; the new-entrant flag itself is tracked
    separately.
    """
    if text is None:
        return ""
    status = text.strip().lower()
    status = status.replace("-", " ").replace("_", " ")
    status = " ".join(status.split())
    if status in ("active", "authorized", "granted"):
        return "active"
    if status in ("inactive", "not active", "not authorized",
                  "unauthorized", "deactivated"):
        return "inactive"
    if status in ("revoked", "revocation", "terminated"):
        return "revoked"
    if status in ("pending", "pending authority",
                  "application pending", "awaiting authority"):
        return "pending"
    if status in ("new entrant", "new entrant active",
                  "entrant"):
        return "active"
    return ""


def is_new_entrant_status(text):
    """Return True when a status cell says the carrier is a new entrant."""
    if text is None:
        return False
    status = text.strip().lower()
    status = status.replace("-", " ").replace("_", " ")
    status = " ".join(status.split())
    return status in ("new entrant", "new entrant active", "entrant")


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def parse_csv(path, as_of):
    """Parse a carrier onboarding packet CSV export.

    Returns (carriers, findings). Each carrier is a dict with
    the id, name, MC number, DOT number, W-9 and COI flags,
    liability and cargo limits, insurance expiry, authority
    status, new-entrant flag, authority date, and packet date.
    Rows with the wrong number of fields are reported as
    malformed-row errors and skipped, never a crash. A UTF-8
    BOM header is handled. Extra columns are ignored.
    """
    findings = []
    carriers = []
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
        id_column = find_column(header, ("carrier_id", "id",
                                         "carrier"))
        if id_column is None:
            raise ValueError(
                "%s has no carrier_id or id column (header is: %s)"
                % (path, ", ".join(header)))
        mc_column = find_column(header, ("mc_number", "mc", "mc_no",
                                         "mc_num"))
        if mc_column is None:
            raise ValueError(
                "%s has no mc_number column "
                "(header is: %s)" % (path, ", ".join(header)))
        authority_column = find_column(
            header, ("authority_status", "fmcsa_status", "authority",
                     "operating_authority"))
        if authority_column is None:
            raise ValueError(
                "%s has no authority_status column "
                "(header is: %s)" % (path, ", ".join(header)))
        expiry_column = find_column(
            header, ("insurance_expiry", "insurance_expiration",
                     "policy_expiry", "insurance_expires"))
        if expiry_column is None:
            raise ValueError(
                "%s has no insurance_expiry column "
                "(header is: %s)" % (path, ", ".join(header)))
        name_column = find_column(header, ("carrier_name", "company",
                                           "company_name", "name"))
        dot_column = find_column(header, ("dot_number", "dot",
                                          "usdot", "usdot_number"))
        w9_column = find_column(header, ("w9", "w9_on_file",
                                         "w9_status", "w9_received"))
        liability_column = find_column(
            header, ("insurance_liability", "liability_limit",
                     "liability", "auto_liability"))
        cargo_column = find_column(header, ("insurance_cargo",
                                            "cargo_limit", "cargo"))
        coi_column = find_column(header, ("coi", "coi_on_file",
                                          "certificate_of_insurance",
                                          "coi_received"))
        entrant_column = find_column(header, ("new_entrant",
                                              "new_entrant_status",
                                              "entrant"))
        authority_date_column = find_column(
            header, ("authority_date", "authority_granted_date",
                     "authority_granted"))
        packet_date_column = find_column(
            header, ("packet_date", "onboarded_date",
                     "submitted_date", "date"))
        seen_ids = set()
        seen_mc = set()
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
            carrier_id = cells[id_column]
            if not carrier_id:
                findings.append(Finding(
                    "row %d" % line_number, "missing-carrier-id",
                    "error",
                    "row has no carrier id, so the carrier "
                    "cannot be matched to a packet"))
                carrier_id = "row %d" % line_number
            if carrier_id in seen_ids:
                findings.append(Finding(
                    carrier_id, "duplicate-carrier-id", "error",
                    "carrier id appears more than once in the export"))
            else:
                seen_ids.add(carrier_id)
            mc_raw = cells[mc_column]
            mc_number = normalize_mc_number(mc_raw)
            if not mc_raw:
                findings.append(Finding(
                    carrier_id, "missing-mc-number", "error",
                    "carrier has no MC number, so it cannot be "
                    "checked against FMCSA records"))
            elif not mc_number:
                findings.append(Finding(
                    carrier_id, "invalid-mc-number", "error",
                    "MC number %r has no digits in it"
                    % mc_raw))
            elif mc_number in seen_mc:
                findings.append(Finding(
                    carrier_id, "duplicate-mc-number", "error",
                    "MC number %s already appears in the export, "
                    "so two packets claim the same carrier"
                    % mc_raw))
            else:
                seen_mc.add(mc_number)
            authority_raw = cells[authority_column]
            authority_status = normalize_authority_status(
                authority_raw)
            if authority_raw and not authority_status:
                findings.append(Finding(
                    carrier_id, "invalid-status", "error",
                    "authority status %r is not a known FMCSA "
                    "authority status" % authority_raw))
            expiry_raw = cells[expiry_column]
            insurance_expiry = None
            if not expiry_raw:
                findings.append(Finding(
                    carrier_id, "missing-insurance-expiry", "error",
                    "carrier has no insurance expiry date, so "
                    "the policy cannot be checked"))
            else:
                insurance_expiry = parse_timestamp(expiry_raw)
                if insurance_expiry is None:
                    findings.append(Finding(
                        carrier_id, "invalid-date", "error",
                        "insurance expiry date %r is not a "
                        "readable date" % expiry_raw))
            liability_raw = (cells[liability_column]
                             if liability_column else "")
            liability = None
            if liability_column is not None:
                if not liability_raw:
                    findings.append(Finding(
                        carrier_id, "missing-liability-limit", "error",
                        "carrier has no liability limit recorded, "
                        "so the cover cannot be checked"))
                else:
                    liability = parse_amount(liability_raw)
                    if liability is None:
                        findings.append(Finding(
                            carrier_id, "invalid-amount", "error",
                            "liability limit %r is not a positive "
                            "number" % liability_raw))
            cargo_raw = (cells[cargo_column]
                         if cargo_column else "")
            cargo = None
            if cargo_column is not None:
                if not cargo_raw:
                    findings.append(Finding(
                        carrier_id, "missing-cargo-limit", "error",
                        "carrier has no cargo limit recorded, so "
                        "the cover cannot be checked"))
                else:
                    cargo = parse_amount(cargo_raw)
                    if cargo is None:
                        findings.append(Finding(
                            carrier_id, "invalid-amount", "error",
                            "cargo limit %r is not a positive "
                            "number" % cargo_raw))
            authority_date_raw = (cells[authority_date_column]
                                  if authority_date_column else "")
            authority_date = None
            if authority_date_raw:
                authority_date = parse_timestamp(authority_date_raw)
                if authority_date is None:
                    findings.append(Finding(
                        carrier_id, "invalid-date", "error",
                        "authority date %r is not a readable date"
                        % authority_date_raw))
            packet_date_raw = (cells[packet_date_column]
                               if packet_date_column else "")
            packet_date = None
            if packet_date_raw:
                packet_date = parse_timestamp(packet_date_raw)
                if packet_date is None:
                    findings.append(Finding(
                        carrier_id, "invalid-date", "error",
                        "packet date %r is not a readable date"
                        % packet_date_raw))
                elif packet_date > as_of:
                    findings.append(Finding(
                        carrier_id, "future-timestamp", "error",
                        "packet date %s is after the as-of date %s"
                        % (packet_date.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M"))))
            carriers.append({
                "id": carrier_id,
                "name": (cells[name_column]
                         if name_column else ""),
                "mc_number": mc_number,
                "mc_raw": mc_raw,
                "dot_number": (cells[dot_column]
                               if dot_column else ""),
                "has_dot_column": dot_column is not None,
                "w9": (parse_yes_no(cells[w9_column])
                       if w9_column else None),
                "has_w9_column": w9_column is not None,
                "liability": liability,
                "cargo": cargo,
                "insurance_expiry": insurance_expiry,
                "coi": (parse_yes_no(cells[coi_column])
                        if coi_column else None),
                "has_coi_column": coi_column is not None,
                "authority_status": authority_status,
                "authority_raw": authority_raw,
                "new_entrant": (parse_yes_no(cells[entrant_column])
                                if entrant_column else None),
                "entrant_from_status": is_new_entrant_status(
                    authority_raw),
                "authority_date": authority_date,
                "packet_date": packet_date,
                "line": line_number})
    return carriers, findings


def audit(carriers, as_of,
          min_liability=DEFAULT_MIN_LIABILITY,
          min_cargo=DEFAULT_MIN_CARGO,
          expiry_days=DEFAULT_EXPIRY_DAYS,
          new_entrant_days=DEFAULT_NEW_ENTRANT_DAYS):
    """Audit a parsed carrier list and return a list of findings."""
    findings = []
    for carrier in carriers:
        carrier_id = carrier["id"]
        if carrier["has_w9_column"] and carrier["w9"] is not True:
            findings.append(Finding(
                carrier_id, "missing-w9", "error",
                "carrier %s has no W-9 on file, so it cannot "
                "be paid" % (carrier["name"] or carrier_id)))
        expiry = carrier["insurance_expiry"]
        if expiry is not None:
            age_days = (as_of - expiry).total_seconds() / 86400.0
            if expiry < as_of:
                findings.append(Finding(
                    carrier_id, "insurance-expired", "error",
                    "insurance expired on %s, %.1f days ago"
                    % (expiry.strftime("%Y-%m-%d"), age_days)))
            elif age_days >= -expiry_days:
                findings.append(Finding(
                    carrier_id, "insurance-expiring-soon", "warning",
                    "insurance expires on %s, in %.1f days"
                    % (expiry.strftime("%Y-%m-%d"), -age_days)))
        liability = carrier["liability"]
        if liability is not None and liability < min_liability:
            findings.append(Finding(
                carrier_id, "low-liability-limit", "error",
                "liability limit is $%s, below the $%s minimum"
                % (liability, min_liability)))
        cargo = carrier["cargo"]
        if cargo is not None and cargo < min_cargo:
            findings.append(Finding(
                carrier_id, "low-cargo-limit", "error",
                "cargo limit is $%s, below the $%s minimum"
                % (cargo, min_cargo)))
        status = carrier["authority_status"]
        if status and status != "active":
            findings.append(Finding(
                carrier_id, "inactive-authority", "error",
                "FMCSA authority is %s, so the carrier cannot "
                "legally haul yet" % status))
        if carrier["has_coi_column"] and carrier["coi"] is not True:
            findings.append(Finding(
                carrier_id, "missing-coi", "error",
                "carrier has no certificate of insurance on "
                "file, so the cover cannot be verified"))
        entrant = carrier["new_entrant"]
        if entrant is None and not carrier["entrant_from_status"]:
            authority_date = carrier["authority_date"]
            if authority_date is not None:
                granted_days = (as_of - authority_date
                                ).total_seconds() / 86400.0
                if 0 <= granted_days < new_entrant_days:
                    entrant = True
        if entrant is True or carrier["entrant_from_status"]:
            findings.append(Finding(
                carrier_id, "new-entrant-carrier", "warning",
                "carrier is a new entrant, still inside the "
                "probationary window, so vet it closely"))
        if carrier["has_dot_column"] and not carrier["dot_number"]:
            findings.append(Finding(
                carrier_id, "missing-dot-number", "warning",
                "carrier has no DOT number recorded, so it "
                "cannot be matched to a safety record"))
    return findings


def summarize(carriers, findings, as_of,
              min_liability=DEFAULT_MIN_LIABILITY,
              min_cargo=DEFAULT_MIN_CARGO):
    """Return the summary counts for a carrier list and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    carrier_ids = set(item["id"] for item in carriers)
    carriers_with_errors = set()
    for item in findings:
        if item.severity == "error" and item.carrier in carrier_ids:
            carriers_with_errors.add(item.carrier)
    ready = sum(1 for item in carriers
                if item["id"] not in carriers_with_errors)

    def count_rule(rule):
        return sum(1 for item in findings if item.rule == rule)

    per_status = []
    statuses = {}
    for carrier in carriers:
        status = carrier["authority_status"] or "unknown"
        statuses.setdefault(status, []).append(carrier)
    for status in sorted(statuses):
        status_carriers = statuses[status]
        status_errors = sum(
            1 for item in findings
            if item.severity == "error"
            and item.carrier in
            set(other["id"] for other in status_carriers))
        per_status.append({
            "status": status,
            "carriers": len(status_carriers),
            "errors": status_errors})
    return {"carriers": len(carriers),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "ready_to_dispatch": ready,
            "blocked": len(carriers) - ready,
            "missing_w9": count_rule("missing-w9"),
            "expired_insurance": count_rule("insurance-expired"),
            "insurance_expiring_soon": count_rule(
                "insurance-expiring-soon"),
            "low_liability": count_rule("low-liability-limit"),
            "low_cargo": count_rule("low-cargo-limit"),
            "inactive_authority": count_rule("inactive-authority"),
            "missing_coi": count_rule("missing-coi"),
            "duplicate_mc_numbers": count_rule("duplicate-mc-number"),
            "new_entrants": count_rule("new-entrant-carrier"),
            "per_authority_status": per_status}


def render_text(carriers, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Carriers: %(carriers)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Ready to dispatch: %(ready_to_dispatch)d of "
                 "%(carriers)d carriers" % summary)
    lines.append("Missing W-9: %(missing_w9)d, expired insurance: "
                 "%(expired_insurance)d, low liability: "
                 "%(low_liability)d, low cargo: %(low_cargo)d, "
                 "inactive authority: %(inactive_authority)d, "
                 "missing COI: %(missing_coi)d, duplicate MC "
                 "numbers: %(duplicate_mc_numbers)d, new entrants: "
                 "%(new_entrants)d, insurance expiring soon: "
                 "%(insurance_expiring_soon)d" % summary)
    lines.append("")
    lines.append("Per-authority-status summary:")
    for row in summary["per_authority_status"]:
        lines.append(
            "%s: %d carriers, %d errors"
            % (row["status"], row["carriers"], row["errors"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All carriers clean.")
    return "\n".join(lines) + "\n"


def render_json(carriers, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="carrier-onboarding-doctor",
        description="Audit a carrier onboarding packet CSV "
                    "export for missing documents, expired or "
                    "low-limit insurance, inactive FMCSA "
                    "authority, and duplicate MC numbers.")
    parser.add_argument("csv_file", help="carrier onboarding "
                        "packet CSV export to audit")
    parser.add_argument("--min-liability", type=int,
                        default=DEFAULT_MIN_LIABILITY,
                        help="a liability limit below this amount "
                        "in dollars is too low "
                        "(default: %d)" % DEFAULT_MIN_LIABILITY)
    parser.add_argument("--min-cargo", type=int,
                        default=DEFAULT_MIN_CARGO,
                        help="a cargo limit below this amount in "
                        "dollars is too low "
                        "(default: %d)" % DEFAULT_MIN_CARGO)
    parser.add_argument("--expiry-days", type=int,
                        default=DEFAULT_EXPIRY_DAYS,
                        help="insurance expiring within this many "
                        "days counts as expiring soon "
                        "(default: %d)" % DEFAULT_EXPIRY_DAYS)
    parser.add_argument("--new-entrant-days", type=int,
                        default=DEFAULT_NEW_ENTRANT_DAYS,
                        help="authority granted within this many "
                        "days counts as a new entrant "
                        "(default: %d)" % DEFAULT_NEW_ENTRANT_DAYS)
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
    if args.min_liability < 0:
        print("error: --min-liability must be at least 0",
              file=sys.stderr)
        return 2
    if args.min_cargo < 0:
        print("error: --min-cargo must be at least 0",
              file=sys.stderr)
        return 2
    if args.expiry_days < 0:
        print("error: --expiry-days must be at least 0",
              file=sys.stderr)
        return 2
    if args.new_entrant_days < 0:
        print("error: --new-entrant-days must be at least 0",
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
        carriers, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(carriers, as_of,
                          min_liability=args.min_liability,
                          min_cargo=args.min_cargo,
                          expiry_days=args.expiry_days,
                          new_entrant_days=args.new_entrant_days))
    summary = summarize(carriers, findings, as_of,
                        min_liability=args.min_liability,
                        min_cargo=args.min_cargo)
    if args.json:
        report = render_json(carriers, findings, summary)
    else:
        report = render_text(carriers, findings, summary)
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
