"""Carrier insurance certificates audit CLI.

Reads a carrier insurance certificates CSV export (one row
per certificate: certificate id, carrier, MC number, policy
type liability or cargo, coverage limit, effective date,
expiry date, insurer, certificate status, operation type,
certificate file reference) and audits it against the
FMCSA minimums and the broker vetting standards: liability
below the 750,000 dollar federal minimum for for-hire
property carriers over 10,001 lbs, 1,000,000 dollars for
hazmat and 5,000,000 dollars for the highest hazmat tier,
cargo below the broker standard of 100,000 dollars per
load, policies already expired, policies expiring soon,
carriers with liability cover but no cargo certificate at
all, duplicate certificates for the same carrier and
coverage, cancelled or pending certificates, and bad data
such as malformed rows, invalid dates, and invalid or
missing coverage limits. It also prints a per-carrier
coverage table with a verdict per carrier, so a broker or
fleet manager can see at a glance which carriers are safe
to tender a load to and which ones need a new certificate
before the truck rolls.

Every broker checks insurance before tendering a load,
and tendering to an uninsured carrier is the core of
negligent-selection exposure. FMCSA SAFER shows one
carrier's filings at a time, and vetting services check
one carrier at a time inside paid tools, but no free
offline CLI audits a whole carrier insurance list CSV
against the minimums table. This tool does that audit
offline, from the export alone.

Each problem is a finding with a certificate id, a rule
name, a severity (error or warning), and a message. Errors
are certificates that are expired, below the floor, missing
cargo cover, duplicated, cancelled, or badly recorded;
warnings are certificates worth chasing before they become
errors. --check exits 1 when any error is found, and
--strict also fails on warnings.

Money uses Decimal math, so coverage limits compare
exactly. Dates are parsed defensively. A bad date is
reported as a finding and the row is still audited on the
fields that did parse, so one bad row never crashes the
run.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 carrier_insurance_doctor.py examples/sample.csv --as-of 2026-11-30
    python3 carrier_insurance_doctor.py certificates.csv --json --check
    python3 carrier_insurance_doctor.py certificates.csv --as-of 2026-11-30 --min-liability 1000000
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

__version__ = "1.0.0"

DEFAULT_EXPIRY_DAYS = 30
DEFAULT_MIN_LIABILITY = Decimal("750000")
DEFAULT_MIN_CARGO = Decimal("100000")

# FMCSA minimum liability by operation type, in dollars.
# General for-hire property carriers over 10,001 lbs: 750,000.
# Hazmat carriers: 1,000,000. Highest hazmat tier: 5,000,000.
LIABILITY_FLOORS = {
    "general": Decimal("750000"),
    "hazmat": Decimal("1000000"),
    "hazmat-high": Decimal("5000000"),
}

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
    """One audit finding for one certificate."""

    def __init__(self, certificate, rule, severity, message,
                 carrier=None):
        self.certificate = certificate
        self.rule = rule
        self.severity = severity
        self.message = message
        # Carrier key the finding belongs to, used only for
        # the per-carrier verdict table, never shown in output.
        self.carrier = carrier

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"certificate": self.certificate, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.certificate, self.message)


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

    An empty field means no amount was recorded. A value that
    is not a number, or a negative amount, is invalid.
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


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def money(amount):
    """Format a Decimal amount as dollars and cents."""
    return "$%s" % format(amount, ",.2f")


def fmt_date(moment):
    """Format a datetime as YYYY-MM-DD."""
    return moment.strftime("%Y-%m-%d")


def operation_type_of(cert):
    """Return the operation type for a parsed certificate.

    Returns (operation_type, is_valid). The operation_type
    column wins when present; otherwise the hazmat column is
    read (yes means hazmat, high means hazmat-high, anything
    else means general). An unrecognised value falls back to
    general and is reported as invalid, so the row is still
    audited at the general floor.
    """
    raw = cert.get("operation_raw", "")
    if raw:
        value = raw.strip().lower()
        if value in LIABILITY_FLOORS:
            return value, True
        if value in ("haz-mat", "hazmat", "haz"):
            return "hazmat", True
        if value in ("hazmat-high", "hazmat high", "high-hazmat"):
            return "hazmat-high", True
        return "general", False
    raw = cert.get("hazmat_raw", "")
    if raw:
        value = raw.strip().lower()
        if value in ("yes", "y", "true", "1", "hazmat"):
            return "hazmat", True
        if value in ("high", "hazmat-high", "hazmat high"):
            return "hazmat-high", True
        if value in ("no", "n", "false", "0", ""):
            return "general", True
        return "general", False
    return "general", True


def carrier_key(name):
    """Return the grouping key for a carrier name."""
    if name is None:
        return "(no carrier)"
    key = name.strip().lower()
    return key if key else "(no carrier)"


def parse_csv(path, as_of):
    """Parse a carrier insurance certificates CSV export.

    Returns (certificates, findings). Each certificate is a
    dict with the id, carrier, MC number, policy type,
    coverage limit, effective and expiry dates, insurer,
    status, operation type, and certificate file reference.
    Rows with the wrong number of fields are reported as
    malformed-row errors and skipped, never a crash. A UTF-8
    BOM header is handled. Extra columns are ignored.
    """
    findings = []
    certificates = []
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
            header, ("certificate_id", "certificate", "cert_id",
                     "id"))
        if id_column is None:
            raise ValueError(
                "%s has no certificate_id column (header is: %s)"
                % (path, ", ".join(header)))
        carrier_column = find_column(
            header, ("carrier", "carrier_name", "carrier_name"))
        mc_column = find_column(
            header, ("mc_number", "mc", "mc_no", "mc_num"))
        type_column = find_column(
            header, ("policy_type", "coverage_type", "type",
                     "policy"))
        limit_column = find_column(
            header, ("coverage_limit", "limit", "coverage",
                     "coverage_amount"))
        effective_column = find_column(
            header, ("effective_date", "start_date", "policy_start",
                     "effective", "effective_from"))
        expiry_column = find_column(
            header, ("expiry_date", "end_date", "policy_end",
                     "expiry", "expiration_date"))
        insurer_column = find_column(
            header, ("insurer", "insurance_company", "company",
                     "underwriter"))
        status_column = find_column(
            header, ("certificate_status", "status"))
        operation_column = find_column(
            header, ("operation_type", "operation", "op_type"))
        hazmat_column = find_column(header, ("hazmat",))
        file_column = find_column(
            header, ("certificate_file", "file",
                     "certificate_reference", "file_reference",
                     "certificate"))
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
            cert_id = cells[id_column] or "row %d" % line_number
            if cert_id in seen_ids:
                findings.append(Finding(
                    cert_id, "duplicate-certificate-id", "error",
                    "certificate id appears more than once in "
                    "the export, so the same certificate is "
                    "listed twice",
                    carrier_key(cells[carrier_column])
                    if carrier_column else "(no carrier)"))
            else:
                seen_ids.add(cert_id)
            cert = {"id": cert_id,
                    "carrier": (cells[carrier_column]
                                if carrier_column else ""),
                    "mc": (cells[mc_column] if mc_column else ""),
                    "policy_type": (cells[type_column].lower()
                                    if type_column else ""),
                    "coverage": None,
                    "effective": None,
                    "expiry": None,
                    "insurer": (cells[insurer_column]
                                if insurer_column else ""),
                    "status": (cells[status_column].lower()
                               if status_column else ""),
                    "operation_raw": (cells[operation_column]
                                      if operation_column else ""),
                    "hazmat_raw": (cells[hazmat_column]
                                   if hazmat_column else ""),
                    "file": (cells[file_column]
                             if file_column else ""),
                    "coverage_invalid": False,
                    "line": line_number}
            key = carrier_key(cert["carrier"])
            if not cert["carrier"]:
                findings.append(Finding(
                    cert_id, "missing-carrier", "error",
                    "carrier is empty, so the certificate "
                    "cannot be tied to a carrier", key))
            if not cert["mc"]:
                findings.append(Finding(
                    cert_id, "missing-mc", "error",
                    "MC number is empty, so the carrier "
                    "cannot be checked on FMCSA SAFER", key))
            if type_column is not None:
                raw = cells[type_column]
                if not raw:
                    findings.append(Finding(
                        cert_id, "missing-policy-type", "error",
                        "policy type is empty, so the "
                        "certificate cannot be checked against "
                        "a coverage floor", key))
                elif cert["policy_type"] not in ("liability", "cargo"):
                    findings.append(Finding(
                        cert_id, "unknown-policy-type", "error",
                        "policy type %r is not liability or "
                        "cargo, so the certificate cannot be "
                        "checked against a coverage floor" % raw,
                        key))
            if limit_column is not None:
                raw = cells[limit_column]
                if raw == "":
                    findings.append(Finding(
                        cert_id, "missing-coverage", "error",
                        "coverage limit is empty, so the "
                        "certificate cannot be checked against "
                        "a coverage floor", key))
                else:
                    amount, valid = parse_money(raw)
                    if not valid:
                        cert["coverage_invalid"] = True
                        findings.append(Finding(
                            cert_id, "invalid-coverage", "error",
                            "coverage limit %r is not a valid "
                            "non-negative amount, so it was left "
                            "out of the coverage checks" % raw,
                            key))
                    else:
                        cert["coverage"] = amount
            if effective_column is not None:
                raw = cells[effective_column]
                if not raw:
                    findings.append(Finding(
                        cert_id, "invalid-date", "error",
                        "effective date is empty, so the "
                        "certificate cannot be checked for "
                        "expiry or start", key))
                else:
                    parsed = parse_timestamp(raw)
                    if parsed is None:
                        findings.append(Finding(
                            cert_id, "invalid-date", "error",
                            "effective date %r is not a readable "
                            "date" % raw, key))
                    else:
                        cert["effective"] = parsed
            if expiry_column is not None:
                raw = cells[expiry_column]
                if not raw:
                    findings.append(Finding(
                        cert_id, "invalid-date", "error",
                        "expiry date is empty, so the "
                        "certificate cannot be checked for "
                        "expiry", key))
                else:
                    parsed = parse_timestamp(raw)
                    if parsed is None:
                        findings.append(Finding(
                            cert_id, "invalid-date", "error",
                            "expiry date %r is not a readable "
                            "date" % raw, key))
                    else:
                        cert["expiry"] = parsed
            if cert["effective"] is not None \
                    and cert["expiry"] is not None \
                    and cert["effective"] > cert["expiry"]:
                findings.append(Finding(
                    cert_id, "invalid-policy-dates", "error",
                    "effective date %s is after expiry date %s, "
                    "so the policy dates are impossible"
                    % (fmt_date(cert["effective"]),
                       fmt_date(cert["expiry"])), key))
            if not cert["insurer"]:
                findings.append(Finding(
                    cert_id, "missing-insurer", "error",
                    "insurer is empty, so the certificate "
                    "cannot be verified with the carrier", key))
            certificates.append(cert)
    return certificates, findings


def audit(certificates, as_of, expiry_days=DEFAULT_EXPIRY_DAYS,
          min_liability=DEFAULT_MIN_LIABILITY,
          min_cargo=DEFAULT_MIN_CARGO, hazmat=False):
    """Audit a parsed certificate list and return findings.

    expiry_days is how far ahead a policy may expire before
    it counts as expiring soon. min_liability and min_cargo
    are the floors the user requires; the FMCSA tier floor
    for the operation type always applies as well, so the
    effective liability floor is the higher of the two.
    hazmat applies the hazmat tier floor to every row.
    """
    findings = []
    for cert in certificates:
        cert_id = cert["id"]
        key = carrier_key(cert["carrier"])
        operation, operation_valid = operation_type_of(cert)
        if not operation_valid:
            findings.append(Finding(
                cert_id, "unknown-operation-type", "warning",
                "operation type %r is not general, hazmat, or "
                "hazmat-high, so the certificate was checked "
                "at the general floor"
                % (cert["operation_raw"] or cert["hazmat_raw"]),
                key))
        if hazmat and operation != "hazmat-high":
            operation = "hazmat"
        if not cert["file"]:
            findings.append(Finding(
                cert_id, "missing-certificate-file", "warning",
                "certificate file reference is empty, so the "
                "certificate cannot be pulled for a broker "
                "packet", key))
        if cert["status"] == "cancelled":
            findings.append(Finding(
                cert_id, "certificate-cancelled", "error",
                "certificate status is cancelled, so the "
                "carrier has no cover on this policy", key))
        elif cert["status"] == "pending":
            findings.append(Finding(
                cert_id, "certificate-pending", "warning",
                "certificate status is pending, so the cover "
                "is not confirmed yet", key))
        elif cert["status"] == "expired" \
                and (cert["expiry"] is None
                     or cert["expiry"].date() >= as_of.date()):
            findings.append(Finding(
                cert_id, "certificate-expired", "error",
                "certificate status is expired, so the "
                "carrier has no cover on this policy", key))
        elif cert["status"] not in ("", "active", "expired"):
            findings.append(Finding(
                cert_id, "unknown-certificate-status", "warning",
                "certificate status %r is not active, "
                "expired, cancelled, or pending"
                % cert["status"], key))
        if cert["expiry"] is not None:
            days_left = (cert["expiry"].date() - as_of.date()).days
            if days_left < 0:
                findings.append(Finding(
                    cert_id, "certificate-expired", "error",
                    "policy expired on %s, so the carrier has "
                    "no cover on this policy"
                    % fmt_date(cert["expiry"]), key))
            elif days_left <= expiry_days:
                findings.append(Finding(
                    cert_id, "expiring-soon", "warning",
                    "policy expires on %s, in %d days, so a "
                    "renewal certificate is needed before "
                    "tendering loads" % (fmt_date(cert["expiry"]),
                                         days_left), key))
        if cert["effective"] is not None \
                and cert["effective"].date() > as_of.date() \
                and not (cert["expiry"] is not None
                         and cert["effective"] > cert["expiry"]):
            findings.append(Finding(
                cert_id, "policy-not-effective", "warning",
                "policy does not start until %s, so it "
                "covers no load yet"
                % fmt_date(cert["effective"]), key))
        if cert["coverage"] is not None:
            if cert["policy_type"] == "liability":
                floor = max(LIABILITY_FLOORS[operation], min_liability)
                if cert["coverage"] < floor:
                    findings.append(Finding(
                        cert_id, "liability-below-minimum", "error",
                        "liability limit %s is below the %s "
                        "floor for a %s carrier, so the "
                        "carrier is underinsured"
                        % (money(cert["coverage"]),
                           money(floor), operation),
                        key))
            elif cert["policy_type"] == "cargo":
                if cert["coverage"] < min_cargo:
                    findings.append(Finding(
                        cert_id, "cargo-below-minimum", "error",
                        "cargo limit %s is below the broker "
                        "standard of %s per load, so a claim "
                        "above the limit is uncovered"
                        % (money(cert["coverage"]),
                           money(min_cargo)), key))
    # Duplicate certificates: same carrier, policy type,
    # insurer, and expiry date. The later row is flagged.
    seen = {}
    for cert in certificates:
        if not cert["carrier"] or not cert["policy_type"] \
                or not cert["insurer"] or cert["expiry"] is None:
            continue
        dup_key = (carrier_key(cert["carrier"]),
                   cert["policy_type"], cert["insurer"].lower(),
                   cert["expiry"].date())
        if dup_key in seen:
            findings.append(Finding(
                cert["id"], "duplicate-certificate", "error",
                "same carrier, policy type, insurer, and "
                "expiry date as certificate %s, so the same "
                "certificate is listed twice"
                % seen[dup_key], carrier_key(cert["carrier"])))
        else:
            seen[dup_key] = cert["id"]
    # Missing cargo cover: a carrier with at least one
    # liability certificate and no cargo certificate at all.
    by_carrier = {}
    for cert in certificates:
        by_carrier.setdefault(carrier_key(cert["carrier"]),
                              []).append(cert)
    for key, certs in by_carrier.items():
        has_liability = any(
            item["policy_type"] == "liability" for item in certs)
        has_cargo = any(
            item["policy_type"] == "cargo" for item in certs)
        if has_liability and not has_cargo:
            first = next(item for item in certs
                         if item["policy_type"] == "liability")
            name = first["carrier"] or "(no carrier)"
            findings.append(Finding(
                first["id"], "missing-cargo", "error",
                "carrier %s has liability cover but no cargo "
                "certificate, so loads are uninsured for "
                "cargo" % name, key))
    return findings


def summarize(certificates, findings):
    """Return the summary counts and the per-carrier table."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    per_carrier = {}
    for cert in certificates:
        key = carrier_key(cert["carrier"])
        row = per_carrier.setdefault(key, {
            "carrier": cert["carrier"] or "(no carrier)",
            "mc": "", "liability": None, "cargo": None,
            "earliest_expiry": None})
        if cert["mc"] and not row["mc"]:
            row["mc"] = cert["mc"]
        if cert["policy_type"] == "liability" \
                and cert["coverage"] is not None:
            if row["liability"] is None \
                    or cert["coverage"] > row["liability"]:
                row["liability"] = cert["coverage"]
        if cert["policy_type"] == "cargo" \
                and cert["coverage"] is not None:
            if row["cargo"] is None \
                    or cert["coverage"] > row["cargo"]:
                row["cargo"] = cert["coverage"]
        if cert["expiry"] is not None:
            if row["earliest_expiry"] is None \
                    or cert["expiry"] < row["earliest_expiry"]:
                row["earliest_expiry"] = cert["expiry"]
    for key, row in per_carrier.items():
        carrier_findings = [item for item in findings
                            if item.carrier == key]
        if any(item.severity == "error"
               for item in carrier_findings):
            row["verdict"] = "HOLD"
        elif carrier_findings:
            row["verdict"] = "CAUTION"
        else:
            row["verdict"] = "PASS"

    def count(rule):
        return sum(1 for item in findings if item.rule == rule)

    return {"certificates": len(certificates),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "expired": count("certificate-expired"),
            "expiring_soon": count("expiring-soon"),
            "below_minimum": (count("liability-below-minimum")
                              + count("cargo-below-minimum")),
            "missing_cargo": count("missing-cargo"),
            "duplicate_certificates": count("duplicate-certificate"),
            "cancelled": count("certificate-cancelled"),
            "per_carrier": per_carrier}


def render_carrier_table(per_carrier):
    """Render the per-carrier coverage table."""
    lines = ["", "Per-carrier coverage:"]
    lines.append("%-24s %-10s %14s %14s %12s %-8s"
                 % ("carrier", "mc", "liability", "cargo",
                    "earliest exp", "verdict"))
    rows = sorted(per_carrier.values(),
                  key=lambda row: row["carrier"].lower())
    for row in rows:
        liability = money(row["liability"]) \
            if row["liability"] is not None else "-"
        cargo = money(row["cargo"]) \
            if row["cargo"] is not None else "-"
        expiry = fmt_date(row["earliest_expiry"]) \
            if row["earliest_expiry"] is not None else "-"
        lines.append("%-24s %-10s %14s %14s %12s %-8s"
                     % (row["carrier"][:24], row["mc"][:10],
                        liability, cargo, expiry, row["verdict"]))
    return lines


def render_text(certificates, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Certificates: %(certificates)d, findings: "
                 "%(findings)d, errors: %(errors)d, warnings: "
                 "%(warnings)d" % summary)
    lines.append("Expired: %(expired)d, expiring soon: "
                 "%(expiring_soon)d, below minimum: "
                 "%(below_minimum)d, missing cargo: "
                 "%(missing_cargo)d, duplicate certificates: "
                 "%(duplicate_certificates)d, cancelled: "
                 "%(cancelled)d" % summary)
    lines.extend(render_carrier_table(summary["per_carrier"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All certificates clean.")
    return "\n".join(lines) + "\n"


def render_json(certificates, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    table = {}
    for key, row in summary["per_carrier"].items():
        table[key] = {
            "carrier": row["carrier"],
            "mc": row["mc"],
            "liability": (str(row["liability"])
                          if row["liability"] is not None else None),
            "cargo": (str(row["cargo"])
                      if row["cargo"] is not None else None),
            "earliest_expiry": (
                fmt_date(row["earliest_expiry"])
                if row["earliest_expiry"] is not None else None),
            "verdict": row["verdict"]}
    report["per_carrier"] = table
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def parse_non_negative_decimal(text):
    """Parse a non-negative Decimal CLI argument."""
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(
            "%r is not a valid amount" % text)
    if value < 0:
        raise argparse.ArgumentTypeError(
            "value must be at least 0")
    return value


def parse_int_arg(text):
    """Parse a non-negative integer CLI argument."""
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
        prog="carrier-insurance-doctor",
        description="Audit a carrier insurance certificates CSV "
                    "export against the FMCSA minimums and broker "
                    "vetting standards: liability below the floor "
                    "for the operation type, cargo below the "
                    "broker standard, expired and soon-expiring "
                    "policies, missing cargo cover, duplicate "
                    "certificates, and bad data.")
    parser.add_argument("csv_file",
                        help="insurance certificates CSV to audit")
    parser.add_argument("--expiry-days", type=parse_int_arg,
                        default=DEFAULT_EXPIRY_DAYS,
                        help="how far ahead a policy may expire "
                        "before it counts as expiring soon "
                        "(default: 30)")
    parser.add_argument("--min-liability",
                        type=parse_non_negative_decimal,
                        default=DEFAULT_MIN_LIABILITY,
                        help="liability floor the user requires, "
                        "in dollars (default: 750000, the FMCSA "
                        "floor; the hazmat tiers of 1000000 and "
                        "5000000 always apply as well)")
    parser.add_argument("--min-cargo",
                        type=parse_non_negative_decimal,
                        default=DEFAULT_MIN_CARGO,
                        help="cargo floor the user requires, in "
                        "dollars (default: 100000, the broker "
                        "standard per load)")
    parser.add_argument("--hazmat", action="store_true",
                        help="apply the hazmat liability floor of "
                        "1000000 to every certificate (the "
                        "hazmat-high tier of 5000000 still "
                        "applies where the row says so)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare policy dates against, "
                        "for example 2026-11-30 (default: now)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on warnings")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    
    parser.add_argument("--carrier", default=None, help="Audit only certificates matching this carrier name (case-insensitive).")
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
        certificates, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    if args.carrier is not None:
        target_carrier = carrier_key(args.carrier)
        certificates = [cert for cert in certificates if carrier_key(cert["carrier"]) == target_carrier]
        findings = [f for f in findings if carrier_key(f.carrier) == target_carrier]
    findings.extend(audit(certificates, as_of,
                          expiry_days=args.expiry_days,
                          min_liability=args.min_liability,
                          min_cargo=args.min_cargo,
                          hazmat=args.hazmat))
    summary = summarize(certificates, findings)
    if args.json:
        report = render_json(certificates, findings, summary)
    else:
        report = render_text(certificates, findings, summary)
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
