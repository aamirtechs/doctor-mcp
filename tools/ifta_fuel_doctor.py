"""IFTA fuel tax records audit CLI.

Reads two CSV exports a small carrier already has, a
mileage export (date, unit, jurisdiction, miles,
odometer start and end) and a fuel purchase export
(date, unit, jurisdiction, gallons, fuel type, price,
vendor, vendor location, purchaser), and audits them
before the quarterly IFTA return is filed: fleet MPG
outside a sane band, per-unit MPG outliers against
the fleet median, odometer gaps and overlaps per
unit, miles with no fuel and fuel with no miles,
fuel rows missing mandatory receipt fields,
duplicate fuel and mileage rows, invalid or non-IFTA
jurisdiction codes, reefer or auxiliary fuel mixed
into tractor gallons, liters that look like gallons
on a Canadian fill, bulk fuel rows, a deadhead
heuristic when only loaded miles appear to be
present, and a per-jurisdiction miles and gallons
summary table for the quarterly return.

Fleet platforms and filing services want the
carrier's live ELD and fuel card data. No free
offline checker audits the two CSVs a small carrier
already has, so a missing receipt or an odometer gap
is usually found by an auditor, not by the carrier.
This tool does that check locally, with no account
and no network. It never computes tax owed and
carries no tax rates: it checks records, and the
return itself stays with the carrier or their
preparer.

Each problem is a finding with a subject (a unit, a
row, a jurisdiction, or the fleet), a check code, a
severity (error, warning, or note), and a message.
Errors are records that would not survive an audit
or numbers that cannot both be true; warnings are
patterns worth investigating before filing; notes
are legal situations worth seeing once, such as
fuel bought in a jurisdiction that was never driven
in, and never affect the exit code. By default the
run exits 1 when any error is found; --strict also
fails on warnings, and --fail-on never makes the
run report only.

A bad row is reported as a finding and the row is
still audited on the fields that did parse, so one
bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 ifta_fuel_doctor.py samples/mileage.csv samples/fuel.csv --quarter 2026Q4
    python3 ifta_fuel_doctor.py mileage.csv fuel.csv --json --check
    python3 ifta_fuel_doctor.py mileage.csv fuel.csv --min-mpg 5 --max-mpg 10
"""

import argparse
import csv
import io
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import date, datetime

__version__ = "1.0.0"
VERSION = __version__

DEFAULT_MIN_MPG = 4.0
DEFAULT_MAX_MPG = 12.0
DEFAULT_GAP_MILES = 10.0
DEFAULT_MPG_OUTLIER_PCT = 25.0
DEFAULT_MAX_FILL_GALLONS = 300.0
DEFAULT_MAX_EXAMPLES = 5

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona",
    "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut",
    "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii",
    "ID": "Idaho", "IL": "Illinois", "IN": "Indiana",
    "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky",
    "LA": "Louisiana", "ME": "Maine",
    "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri",
    "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota",
    "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming",
}
CA_PROVINCES = {
    "AB": "Alberta", "BC": "British Columbia",
    "MB": "Manitoba", "NB": "New Brunswick",
    "NL": "Newfoundland and Labrador",
    "NS": "Nova Scotia", "NT": "Northwest Territories",
    "NU": "Nunavut", "ON": "Ontario",
    "PE": "Prince Edward Island", "QC": "Quebec",
    "SK": "Saskatchewan", "YT": "Yukon",
}
JURISDICTIONS = dict(US_STATES)
JURISDICTIONS.update(CA_PROVINCES)
# Real codes that are not IFTA member jurisdictions.
# Miles or fuel there are reported separately on a
# return, so the tool warns instead of erroring.
NON_IFTA = ("AK", "HI", "DC", "NT", "NU", "YT")
NAME_TO_CODE = {}
for _code, _name in JURISDICTIONS.items():
    NAME_TO_CODE[_name.lower()] = _code
NAME_TO_CODE["newfoundland"] = "NL"
NAME_TO_CODE["pei"] = "PE"
NAME_TO_CODE["washington dc"] = "DC"

REEFER_MARKERS = ("reefer", "auxiliary", "aux fuel",
                  "apu", "generator", "non-tractor",
                  "nontractor", "trailer fuel")
KNOWN_FUEL_WORDS = ("diesel", "gasoline", "petrol",
                    "biodiesel", "propane", "cng",
                    "lng", "ethanol", "hydrogen",
                    "kerosene", "def") + REEFER_MARKERS

DATE_FORMATS = (
    "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M", "%Y-%m-%d",
    "%m/%d/%Y %H:%M", "%m/%d/%Y",
    "%d/%m/%Y", "%d %b %Y", "%b %d %Y",
)

# Canonical field -> accepted header spellings. Headers
# are matched case-insensitively after underscores,
# hyphens, and repeated spaces are collapsed, so
# "Odometer Start", "odometer_start", and
# "ODOMETER-START" all match.
MILEAGE_HEADERS = {
    "date": ("date", "trip date", "day"),
    "unit": ("unit", "unit number", "truck",
             "truck number", "vehicle", "tractor"),
    "jurisdiction": ("jurisdiction", "state",
                     "province", "state province",
                     "jurisdiction code"),
    "miles": ("miles", "total miles", "distance",
              "miles driven", "jurisdiction miles"),
    "odometer_start": ("odometer start", "odo start",
                       "start odometer",
                       "beginning odometer",
                       "odometer begin"),
    "odometer_end": ("odometer end", "odo end",
                     "end odometer",
                     "ending odometer"),
    "loaded_miles": ("loaded miles", "loaded"),
    "deadhead_miles": ("deadhead miles", "deadhead",
                       "empty miles"),
    "miles_type": ("miles type", "mile type",
                   "load type"),
    "note": ("note", "notes", "comment", "comments"),
}
FUEL_HEADERS = {
    "date": ("date", "purchase date", "transaction date",
             "fuel date"),
    "unit": ("unit", "unit number", "truck",
             "truck number", "vehicle", "tractor"),
    "jurisdiction": ("jurisdiction", "state",
                     "province", "state province",
                     "jurisdiction code"),
    "gallons": ("gallons", "gallon", "qty", "quantity",
                "fuel gallons", "gallons purchased"),
    "fuel_type": ("fuel type", "fuel", "product",
                  "fuel product"),
    "price_per_gallon": ("price per gallon", "price",
                         "unit price", "ppg",
                         "price gallon"),
    "total": ("total", "total cost", "amount",
              "total amount", "cost"),
    "vendor": ("vendor", "seller", "seller name",
               "station", "merchant", "vendor name"),
    "vendor_location": ("vendor location",
                        "seller address", "address",
                        "location", "station address",
                        "vendor address"),
    "purchaser": ("purchaser", "purchaser name",
                  "driver", "buyer", "card holder",
                  "cardholder"),
    "note": ("note", "notes", "comment", "comments"),
}


class Finding:
    """One audit finding.

    subject is a unit, a row label, a jurisdiction,
    or "fleet"; code is the check code, for example
    "odometer-gap"; source is "mileage", "fuel", or
    "fleet".
    """

    def __init__(self, subject, code, severity, message,
                 source="fleet", unit=None):
        self.subject = subject
        self.code = code
        self.severity = severity
        self.message = message
        self.source = source
        self.unit = unit

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"subject": self.subject, "code": self.code,
                "severity": self.severity,
                "source": self.source,
                "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.code,
                                   self.subject,
                                   self.message)


def parse_date(text):
    """Parse a date string into a date, or None.

    Accepts ISO 8601 with or without a time, plus a
    few common export formats. Returns None for an
    empty string or a value that matches no known
    format, so callers can report it instead of
    crashing.
    """
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    candidate = text
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1]
    try:
        return datetime.fromisoformat(candidate).date()
    except ValueError:
        pass
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(candidate, fmt).date()
        except ValueError:
            continue
    return None


def parse_number(text):
    """Parse a number with $, commas, or spaces, or None."""
    if text is None:
        return None
    cleaned = text.strip().replace(",", "").replace("$", "")
    cleaned = cleaned.replace(" ", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def normalize_header(name):
    """Normalize a CSV header for alias matching."""
    text = (name or "").strip().lower()
    text = text.replace("_", " ").replace("-", " ")
    return re.sub(r"\s+", " ", text).strip()


def normalize_jurisdiction(text):
    """Return the two-letter code for a jurisdiction.

    Accepts a code in any case or a full state or
    province name. Returns the uppercased input when
    it matches neither, so the caller can flag it,
    and "" for a blank value.
    """
    value = (text or "").strip()
    if not value:
        return ""
    if value.upper() in JURISDICTIONS:
        return value.upper()
    return NAME_TO_CODE.get(value.lower(),
                            value.upper())


def parse_quarter(text):
    """Parse 2026Q4 or 2026-Q4 into (year, quarter).

    Returns None for anything else. Quarter bounds
    are inclusive calendar dates.
    """
    if text is None:
        return None
    match = re.match(r"^(\d{4})-?[Qq]([1-4])$",
                     text.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def quarter_bounds(quarter):
    """Return (first day, last day) for a quarter tuple."""
    year, number = quarter
    first_month = 3 * (number - 1) + 1
    last_month = first_month + 2
    if last_month == 12:
        last = date(year, 12, 31)
    else:
        last = date(year, last_month + 1, 1)
        last = date.fromordinal(last.toordinal() - 1)
    return date(year, first_month, 1), last


def quarter_label(quarter):
    """Return a label such as 2026Q4."""
    return "%dQ%d" % quarter


def default_opts():
    """Return the default audit options."""
    return {
        "quarter": None,
        "min_mpg": DEFAULT_MIN_MPG,
        "max_mpg": DEFAULT_MAX_MPG,
        "gap_miles": DEFAULT_GAP_MILES,
        "mpg_outlier_pct": DEFAULT_MPG_OUTLIER_PCT,
        "max_fill_gallons": DEFAULT_MAX_FILL_GALLONS,
        "max_examples": DEFAULT_MAX_EXAMPLES,
        "verbose": False,
    }


def _parse_reader(text, header_map, essential, label):
    """Parse one CSV text into row dicts.

    Returns (rows, findings, columns) where columns is
    the set of canonical fields present in the header.
    Raises ValueError when the file is empty or an
    essential column is missing, because then the
    file cannot be audited at all.
    """
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    raw_rows = [row for row in reader
                if any(cell.strip() for cell in row)]
    if not raw_rows:
        raise ValueError("%s CSV is empty" % label)
    header = raw_rows[0]
    alias = {}
    for field, spellings in header_map.items():
        for spelling in spellings:
            alias[spelling] = field
    column_of = {}
    for index, name in enumerate(header):
        field = alias.get(normalize_header(name))
        if field and field not in column_of:
            column_of[field] = index
    missing = [field for field in essential
               if field not in column_of]
    if missing:
        raise ValueError(
            "%s CSV is missing required column(s): %s"
            % (label, ", ".join(missing)))
    rows = []
    findings = []
    for offset, raw in enumerate(raw_rows[1:]):
        line = offset + 2
        if len(raw) != len(header):
            findings.append(Finding(
                "%s row %d" % (label, line),
                "malformed-row", "error",
                "row has %d fields, header has %d; "
                "row skipped" % (len(raw), len(header)),
                source=label))
            continue
        row = {"line": line}
        for field in header_map:
            index = column_of.get(field)
            row[field] = (raw[index].strip()
                          if index is not None else "")
        row["date_value"] = parse_date(row["date"])
        row["unit_value"] = row["unit"].strip()
        row["jurisdiction_value"] = normalize_jurisdiction(
            row["jurisdiction"])
        row["included"] = True
        rows.append(row)
    return rows, findings, set(column_of)


def parse_mileage_text(text):
    """Parse mileage CSV text. See _parse_reader."""
    rows, findings, columns = _parse_reader(
        text, MILEAGE_HEADERS,
        ("date", "unit", "jurisdiction", "miles"),
        "mileage")
    for row in rows:
        row["miles_value"] = parse_number(row["miles"])
        row["odo_start"] = parse_number(
            row["odometer_start"])
        row["odo_end"] = parse_number(row["odometer_end"])
        row["loaded_value"] = parse_number(
            row["loaded_miles"])
        row["deadhead_value"] = parse_number(
            row["deadhead_miles"])
    return rows, findings, columns


def parse_fuel_text(text):
    """Parse fuel CSV text. See _parse_reader."""
    rows, findings, columns = _parse_reader(
        text, FUEL_HEADERS,
        ("date", "unit", "jurisdiction", "gallons"),
        "fuel")
    for row in rows:
        row["gallons_value"] = parse_number(row["gallons"])
        row["price_value"] = parse_number(
            row["price_per_gallon"])
        row["total_value"] = parse_number(row["total"])
        marker_text = " ".join(
            [row["fuel_type"], row["note"]]).lower()
        row["reefer"] = any(marker in marker_text
                            for marker in REEFER_MARKERS)
        row["bulk"] = "bulk" in " ".join(
            [row["fuel_type"], row["note"],
             row["vendor"]]).lower()
    return rows, findings, columns


def _read_input(path):
    """Read a CSV path, or stdin for "-"."""
    if path == "-":
        return sys.stdin.read()
    try:
        with open(path, "r", encoding="utf-8-sig",
                  newline="") as handle:
            return handle.read()
    except OSError as exc:
        raise ValueError("cannot read %s: %s"
                         % (path, exc))


def _fmt(value, places=1):
    """Format a number without trailing noise."""
    if value is None:
        return "-"
    text = "%.*f" % (places, value)
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def audit(mileage, fuel, opts, mileage_columns,
          fuel_columns):
    """Run every check and return findings.

    Row inclusion for totals is decided here and
    stored back on each row as row["included"]:
    rows outside the chosen quarter, later duplicates,
    and rows with unreadable or negative miles or
    gallons are excluded from totals; reefer fuel is
    excluded from tractor gallons. Everything else,
    including rows with an invalid jurisdiction,
    still counts toward fleet totals.
    """
    findings = []

    def add(subject, code, severity, message,
            source="fleet", unit=None):
        findings.append(Finding(subject, code, severity,
                                message, source, unit))

    quarter = opts["quarter"]
    bounds = quarter_bounds(quarter) if quarter else None

    def check_common(row, source):
        """Date, unit, jurisdiction, quarter checks."""
        subject = "%s row %d" % (source, row["line"])
        unit = row["unit_value"] or None
        if not row["date"]:
            add(subject, "missing-date", "error",
                "no date on the row", source, unit)
            row["included"] = False
        elif row["date_value"] is None:
            add(subject, "invalid-date", "error",
                "date %r is not a readable date"
                % row["date"], source, unit)
            row["included"] = False
        elif bounds and not (bounds[0] <= row["date_value"]
                             <= bounds[1]):
            add(subject, "outside-quarter", "error",
                "date %s is outside %s (%s to %s); row "
                "excluded from totals"
                % (row["date_value"].isoformat(),
                   quarter_label(quarter),
                   bounds[0].isoformat(),
                   bounds[1].isoformat()),
                source, unit)
            row["included"] = False
        if not row["unit_value"]:
            add(subject, "missing-unit", "error",
                "no unit number on the row", source, unit)
        code = row["jurisdiction_value"]
        if not code:
            add(subject, "missing-jurisdiction", "error",
                "no jurisdiction on the row; the miles "
                "or gallons cannot be assigned to a "
                "jurisdiction", source, unit)
        elif code not in JURISDICTIONS:
            add(subject, "invalid-jurisdiction", "error",
                "jurisdiction %r is not a US state or "
                "Canadian province code"
                % row["jurisdiction"], source, unit)
        elif code in NON_IFTA:
            add(subject, "non-ifta-jurisdiction",
                "warning",
                "%s (%s) is not an IFTA member "
                "jurisdiction; report it separately, "
                "not on the IFTA return"
                % (code, JURISDICTIONS[code]),
                source, unit)
        return subject, unit

    # Missing optional columns: one warning each, so a
    # whole absent column does not flood the report
    # with one finding per row.
    if "odometer_start" not in mileage_columns or \
            "odometer_end" not in mileage_columns:
        add("mileage file", "missing-column", "warning",
            "no odometer start/end columns; odometer "
            "continuity cannot be checked", "mileage")
    receipt_columns = (
        ("vendor", "seller name"),
        ("vendor_location", "seller address"),
        ("fuel_type", "fuel type"),
        ("purchaser", "purchaser name"))
    for field, label in receipt_columns:
        if field not in fuel_columns:
            add("fuel file", "missing-column", "warning",
                "no %s column; that mandatory receipt "
                "field cannot be checked" % label, "fuel")
    if "price_per_gallon" not in fuel_columns and \
            "total" not in fuel_columns:
        add("fuel file", "missing-column", "warning",
            "no price column; that mandatory receipt "
            "field cannot be checked", "fuel")

    if not mileage:
        add("mileage file", "empty-file", "warning",
            "mileage CSV has a header but no rows",
            "mileage")
    if not fuel:
        add("fuel file", "empty-file", "warning",
            "fuel CSV has a header but no rows", "fuel")

    # ---- mileage rows ----
    seen_mileage = {}
    for row in mileage:
        subject, unit = check_common(row, "mileage")
        miles = row["miles_value"]
        if not row["miles"]:
            add(subject, "missing-miles", "error",
                "no miles on the row", "mileage", unit)
            row["included"] = False
        elif miles is None:
            add(subject, "invalid-miles", "error",
                "miles %r is not a number" % row["miles"],
                "mileage", unit)
            row["included"] = False
        elif miles < 0:
            add(subject, "negative-miles", "error",
                "miles is %s; miles cannot be negative"
                % _fmt(miles), "mileage", unit)
            row["included"] = False
        elif miles == 0:
            add(subject, "zero-miles", "warning",
                "zero miles on the row; keep it only if "
                "the unit really did not move in %s"
                % (row["jurisdiction_value"] or "this "
                   "jurisdiction"), "mileage", unit)
        for field, label in (("odometer_start", "start"),
                             ("odometer_end", "end")):
            if row[field] and parse_number(row[field]) \
                    is None:
                add(subject, "invalid-odometer", "error",
                    "odometer %s %r is not a number"
                    % (label, row[field]), "mileage", unit)
        start, end = row["odo_start"], row["odo_end"]
        if (start is None) != (end is None) and \
                "odometer_start" in mileage_columns and \
                "odometer_end" in mileage_columns:
            add(subject, "incomplete-odometer", "warning",
                "only one odometer reading on the row; "
                "continuity cannot be checked for it",
                "mileage", unit)
        if start is not None and end is not None:
            if end < start:
                if start >= 900000 and end <= 100000:
                    add(subject, "odometer-rollover",
                        "warning",
                        "odometer goes %s to %s, read as "
                        "a rollover past 1,000,000; "
                        "confirm the unit really rolled"
                        % (_fmt(start, 0), _fmt(end, 0)),
                        "mileage", unit)
                    span = (1000000 - start) + end
                else:
                    add(subject,
                        "odometer-end-before-start",
                        "error",
                        "odometer end %s is before start "
                        "%s" % (_fmt(end, 0),
                                _fmt(start, 0)),
                        "mileage", unit)
                    span = None
            else:
                span = end - start
            if span is not None and miles is not None \
                    and miles >= 0:
                tolerance = max(2.0, 0.02 * span)
                if abs(span - miles) > tolerance:
                    add(subject,
                        "miles-odometer-mismatch",
                        "warning",
                        "miles says %s but the odometer "
                        "span is %s"
                        % (_fmt(miles), _fmt(span)),
                        "mileage", unit)
        key = (row["unit_value"], row["date"],
               row["jurisdiction_value"], row["miles"],
               row["odometer_start"], row["odometer_end"])
        if row["unit_value"] and row["date"]:
            if key in seen_mileage:
                add(subject, "duplicate-mileage-row",
                    "error",
                    "same unit, date, jurisdiction, "
                    "miles, and odometer readings as "
                    "mileage row %d; later row excluded "
                    "from totals" % seen_mileage[key],
                    "mileage", unit)
                row["included"] = False
            else:
                seen_mileage[key] = row["line"]

    # Odometer continuity per unit, in date order.
    by_unit = defaultdict(list)
    for row in mileage:
        if row["included"] and row["unit_value"] \
                and row["date_value"] \
                and row["odo_start"] is not None \
                and row["odo_end"] is not None:
            by_unit[row["unit_value"]].append(row)
    for unit in sorted(by_unit):
        rows = sorted(by_unit[unit],
                      key=lambda r: (r["date_value"],
                                     r["line"]))
        for prev, nxt in zip(rows, rows[1:]):
            gap = nxt["odo_start"] - prev["odo_end"]
            if gap < -500000:
                gap += 1000000
            subject = "unit %s" % unit
            if gap < 0:
                add(subject, "odometer-overlap", "error",
                    "odometer overlaps by %s miles "
                    "between mileage rows %d and %d "
                    "(end %s, next start %s); miles "
                    "may be double counted"
                    % (_fmt(-gap), prev["line"],
                       nxt["line"],
                       _fmt(prev["odo_end"], 0),
                       _fmt(nxt["odo_start"], 0)),
                    "mileage", unit)
            elif gap > opts["gap_miles"]:
                add(subject, "odometer-gap", "warning",
                    "odometer gap of %s miles between "
                    "mileage rows %d and %d (end %s, "
                    "next start %s); unsupported miles "
                    "are a common audit finding"
                    % (_fmt(gap), prev["line"],
                       nxt["line"],
                       _fmt(prev["odo_end"], 0),
                       _fmt(nxt["odo_start"], 0)),
                    "mileage", unit)

    # ---- fuel rows ----
    seen_fuel = {}
    for row in fuel:
        subject, unit = check_common(row, "fuel")
        gallons = row["gallons_value"]
        if not row["gallons"]:
            add(subject, "missing-gallons", "error",
                "no gallons on the row", "fuel", unit)
            row["included"] = False
        elif gallons is None:
            add(subject, "invalid-gallons", "error",
                "gallons %r is not a number"
                % row["gallons"], "fuel", unit)
            row["included"] = False
        elif gallons < 0:
            add(subject, "negative-gallons", "error",
                "gallons is %s; gallons cannot be "
                "negative" % _fmt(gallons), "fuel", unit)
            row["included"] = False
        elif gallons == 0:
            add(subject, "zero-gallons", "warning",
                "zero gallons on the row; a receipt "
                "with no fuel supports nothing",
                "fuel", unit)
        # Mandatory receipt fields not already covered
        # by their own codes (date, unit, gallons).
        missing_fields = []
        for field, label in receipt_columns:
            if field in fuel_columns and not row[field]:
                missing_fields.append(label)
        if ("price_per_gallon" in fuel_columns or
                "total" in fuel_columns) and \
                not row["price_per_gallon"] and \
                not row["total"]:
            missing_fields.append("price")
        if missing_fields:
            add(subject, "missing-receipt-field", "error",
                "receipt is missing mandatory field(s): "
                "%s" % ", ".join(missing_fields),
                "fuel", unit)
        for field, label in (
                ("price_per_gallon", "price per gallon"),
                ("total", "total")):
            value = parse_number(row[field])
            if row[field] and value is None:
                add(subject, "invalid-price", "error",
                    "%s %r is not a number"
                    % (label, row[field]), "fuel", unit)
            elif value is not None and value < 0:
                add(subject, "negative-price", "error",
                    "%s is %s; a price cannot be "
                    "negative" % (label, _fmt(value, 2)),
                    "fuel", unit)
        if row["price_value"] is not None and \
                row["total_value"] is not None and \
                gallons is not None and gallons > 0:
            expected = row["price_value"] * gallons
            if abs(expected - row["total_value"]) > 1.0:
                add(subject, "price-total-mismatch",
                    "warning",
                    "price %s x %s gallons is %s but "
                    "the total says %s"
                    % (_fmt(row["price_value"], 2),
                       _fmt(gallons),
                       _fmt(expected, 2),
                       _fmt(row["total_value"], 2)),
                    "fuel", unit)
        if row["fuel_type"] and not any(
                word in row["fuel_type"].lower()
                for word in KNOWN_FUEL_WORDS):
            add(subject, "unknown-fuel-type", "warning",
                "fuel type %r is not a recognized fuel; "
                "check the receipt" % row["fuel_type"],
                "fuel", unit)
        if row["reefer"]:
            add(subject, "reefer-fuel", "warning",
                "marked as reefer or auxiliary fuel; "
                "excluded from tractor gallons and MPG, "
                "keep it out of the tractor return",
                "fuel", unit)
        if row["bulk"]:
            add(subject, "bulk-fuel", "warning",
                "marked as bulk fuel; bulk and retail "
                "fuel need separate records, do not mix "
                "them in one export", "fuel", unit)
        if gallons is not None and \
                gallons > opts["max_fill_gallons"]:
            if row["jurisdiction_value"] in CA_PROVINCES:
                add(subject, "liters-suspected",
                    "warning",
                    "%s gallons in %s is past the %s "
                    "gallon single-fill limit; this "
                    "looks like liters recorded as "
                    "gallons (about %s gallons if so)"
                    % (_fmt(gallons),
                       row["jurisdiction_value"],
                       _fmt(opts["max_fill_gallons"], 0),
                       _fmt(gallons / 3.78541)),
                    "fuel", unit)
            else:
                add(subject, "large-fill", "warning",
                    "%s gallons in one fill is past the "
                    "%s gallon single-fill limit; check "
                    "for a keying error or a bulk fill"
                    % (_fmt(gallons),
                       _fmt(opts["max_fill_gallons"], 0)),
                    "fuel", unit)
        key = (row["unit_value"].lower(), row["date"],
               _fmt(gallons, 3) if gallons is not None
               else row["gallons"],
               row["vendor"].lower())
        if row["unit_value"] and row["date"] and \
                row["vendor"]:
            if key in seen_fuel:
                first = seen_fuel[key]
                note = ""
                if row["price_per_gallon"] != \
                        first["price_per_gallon"]:
                    note = ("; the price differs from "
                            "the first copy, so check "
                            "which receipt is real")
                add(subject, "duplicate-fuel-row", "error",
                    "same unit, date, gallons, and "
                    "vendor as fuel row %d%s; later row "
                    "excluded from totals"
                    % (first["line"], note),
                    "fuel", unit)
                row["included"] = False
            else:
                seen_fuel[key] = row

    # ---- cross checks on included totals ----
    def included_miles(rows):
        return sum(r["miles_value"] or 0 for r in rows
                   if r["included"])

    def included_gallons(rows, tractor_only=True):
        return sum(r["gallons_value"] or 0 for r in rows
                   if r["included"]
                   and not (tractor_only and r["reefer"]))

    total_miles = included_miles(mileage)
    total_gallons = included_gallons(fuel)
    fleet_mpg = (total_miles / total_gallons
                 if total_gallons > 0 else None)
    if fleet_mpg is not None and (
            fleet_mpg < opts["min_mpg"] or
            fleet_mpg > opts["max_mpg"]):
        add("fleet", "fleet-mpg-out-of-band", "error",
            "fleet MPG is %s (%s miles / %s gallons), "
            "outside the %s to %s band; an auditor "
            "will ask why"
            % (_fmt(fleet_mpg, 2), _fmt(total_miles, 0),
               _fmt(total_gallons),
               _fmt(opts["min_mpg"], 2),
               _fmt(opts["max_mpg"], 2)))

    units = sorted({r["unit_value"] for r in mileage + fuel
                    if r["unit_value"]})
    unit_mpg = {}
    for unit in units:
        miles = included_miles(
            [r for r in mileage
             if r["unit_value"] == unit])
        gallons = included_gallons(
            [r for r in fuel if r["unit_value"] == unit])
        if miles > 0 and gallons == 0:
            add("unit %s" % unit, "miles-no-fuel", "error",
                "unit drove %s miles with no tractor "
                "fuel in the period; bobtail, leased-on, "
                "and missing receipts all look like "
                "this" % _fmt(miles, 0), "fleet", unit)
        if gallons > 0 and miles == 0:
            add("unit %s" % unit, "fuel-no-miles", "error",
                "unit bought %s tractor gallons with no "
                "miles in the period"
                % _fmt(gallons), "fleet", unit)
        if miles > 0 and gallons > 0:
            unit_mpg[unit] = miles / gallons
    for unit in sorted(unit_mpg):
        mpg = unit_mpg[unit]
        if mpg < opts["min_mpg"] or mpg > opts["max_mpg"]:
            add("unit %s" % unit, "unit-mpg-out-of-band",
                "warning",
                "unit MPG is %s, outside the %s to %s "
                "band" % (_fmt(mpg, 2),
                          _fmt(opts["min_mpg"], 2),
                          _fmt(opts["max_mpg"], 2)),
                "fleet", unit)
    if len(unit_mpg) >= 3:
        median = statistics.median(unit_mpg.values())
        if median > 0:
            for unit in sorted(unit_mpg):
                deviation = abs(unit_mpg[unit] - median) \
                    / median * 100
                if deviation > opts["mpg_outlier_pct"]:
                    add("unit %s" % unit,
                        "unit-mpg-outlier", "warning",
                        "unit MPG %s is %s%% away from "
                        "the fleet median %s; check for "
                        "missing receipts or miles booked "
                        "to the wrong unit"
                        % (_fmt(unit_mpg[unit], 2),
                           _fmt(deviation, 0),
                           _fmt(median, 2)),
                        "fleet", unit)

    driven = {r["jurisdiction_value"] for r in mileage
              if r["included"]
              and r["jurisdiction_value"] in JURISDICTIONS
              and (r["miles_value"] or 0) > 0}
    bought = {}
    for row in fuel:
        code = row["jurisdiction_value"]
        if row["included"] and not row["reefer"] and \
                code in JURISDICTIONS:
            bought[code] = bought.get(code, 0) + \
                (row["gallons_value"] or 0)
    for code in sorted(bought):
        if bought[code] > 0 and code not in driven:
            add("jurisdiction %s" % code,
                "fuel-jurisdiction-not-driven", "note",
                "%s gallons bought in %s (%s) with no "
                "miles driven there; that is legal, "
                "fuel is credited where it is bought, "
                "just confirm the receipts are real"
                % (_fmt(bought[code]), code,
                   JURISDICTIONS[code]))

    if quarter is None:
        quarters = {(r["date_value"].year,
                     (r["date_value"].month - 1) // 3 + 1)
                    for r in mileage + fuel
                    if r["date_value"]}
        if len(quarters) > 1:
            add("fleet", "multiple-quarters", "warning",
                "rows span %d quarters (%s) and no "
                "--quarter was given; IFTA returns are "
                "quarterly, so split the files or pass "
                "--quarter"
                % (len(quarters), ", ".join(
                    quarter_label(q)
                    for q in sorted(quarters))))

    # Deadhead heuristic, clearly a warning: it can
    # only fire when the export itself carries loaded
    # miles or a miles type, and even then it is a
    # prompt to check, not proof.
    loaded = sum(r["loaded_value"] or 0
                 for r in mileage if r["included"])
    deadhead = sum(r["deadhead_value"] or 0
                   for r in mileage if r["included"])
    if loaded > 0 and deadhead == 0 and \
            total_miles - loaded <= 0.5:
        add("fleet", "deadhead-possibly-omitted",
            "warning",
            "total miles equal loaded miles and no "
            "deadhead miles appear; IFTA miles "
            "include empty miles, so check whether "
            "deadhead was left out (heuristic, "
            "not proof)")
    elif "miles_type" in mileage_columns:
        types = {r["miles_type"].lower() for r in mileage
                 if r["included"] and r["miles_type"]}
        if types and types <= {"loaded"}:
            add("fleet", "deadhead-possibly-omitted",
                "warning",
                "every mileage row is marked loaded and "
                "none deadhead or empty; IFTA miles "
                "include empty miles, so check whether "
                "deadhead was left out (heuristic, "
                "not proof)")

    return findings


def summarize(mileage, fuel, findings, opts):
    """Return summary counts and tables."""
    errors = [f for f in findings
              if f.severity == "error"]
    warnings = [f for f in findings
                if f.severity == "warning"]
    notes = [f for f in findings if f.severity == "note"]
    total_miles = sum(r["miles_value"] or 0
                      for r in mileage if r["included"])
    tractor_gallons = sum(r["gallons_value"] or 0
                          for r in fuel
                          if r["included"]
                          and not r["reefer"])
    reefer_gallons = sum(r["gallons_value"] or 0
                         for r in fuel
                         if r["included"] and r["reefer"])
    fleet_mpg = (round(total_miles / tractor_gallons, 2)
                 if tractor_gallons > 0 else None)

    per_jurisdiction = {}
    for row in mileage:
        code = row["jurisdiction_value"]
        if row["included"] and code in JURISDICTIONS:
            entry = per_jurisdiction.setdefault(
                code, {"jurisdiction": code,
                       "name": JURISDICTIONS[code],
                       "ifta": code not in NON_IFTA,
                       "miles": 0.0, "gallons": 0.0})
            entry["miles"] += row["miles_value"] or 0
    for row in fuel:
        code = row["jurisdiction_value"]
        if row["included"] and not row["reefer"] and \
                code in JURISDICTIONS:
            entry = per_jurisdiction.setdefault(
                code, {"jurisdiction": code,
                       "name": JURISDICTIONS[code],
                       "ifta": code not in NON_IFTA,
                       "miles": 0.0, "gallons": 0.0})
            entry["gallons"] += row["gallons_value"] or 0
    jurisdiction_table = []
    for code in sorted(per_jurisdiction):
        entry = per_jurisdiction[code]
        jurisdiction_table.append({
            "jurisdiction": code,
            "name": entry["name"],
            "ifta": entry["ifta"],
            "miles": round(entry["miles"], 1),
            "gallons": round(entry["gallons"], 1),
            "miles_share_pct": (
                round(entry["miles"] / total_miles * 100, 1)
                if total_miles > 0 else 0.0),
        })

    by_unit_counts = defaultdict(lambda: [0, 0, 0])
    for finding in findings:
        if finding.unit:
            index = {"error": 0, "warning": 1,
                     "note": 2}[finding.severity]
            by_unit_counts[finding.unit][index] += 1
    units = sorted({r["unit_value"]
                    for r in mileage + fuel
                    if r["unit_value"]})
    per_unit = []
    for unit in units:
        miles = sum(r["miles_value"] or 0 for r in mileage
                    if r["included"]
                    and r["unit_value"] == unit)
        gallons = sum(r["gallons_value"] or 0 for r in fuel
                      if r["included"] and not r["reefer"]
                      and r["unit_value"] == unit)
        unit_errors, unit_warnings, _ = \
            by_unit_counts[unit]
        score = 10 * unit_errors + 3 * unit_warnings
        per_unit.append({
            "unit": unit,
            "miles": round(miles, 1),
            "gallons": round(gallons, 1),
            "mpg": (round(miles / gallons, 2)
                    if gallons > 0 and miles > 0
                    else None),
            "errors": unit_errors,
            "warnings": unit_warnings,
            "score": score,
            "risk": risk_level(score),
        })
    per_unit.sort(key=lambda e: (-e["score"], e["unit"]))
    unit_mpgs = [e["mpg"] for e in per_unit
                 if e["mpg"] is not None]
    denom = max(len(mileage) + len(fuel), 1)
    health = max(0, 100 - (100 * len(errors)
                           + 20 * len(warnings)) // denom)
    return {
        "quarter": (quarter_label(opts["quarter"])
                    if opts["quarter"] else None),
        "mileage_rows": len(mileage),
        "fuel_rows": len(fuel),
        "units": len(units),
        "jurisdictions": len(jurisdiction_table),
        "total_miles": round(total_miles, 1),
        "tractor_gallons": round(tractor_gallons, 1),
        "reefer_gallons": round(reefer_gallons, 1),
        "fleet_mpg": fleet_mpg,
        "median_unit_mpg": (
            round(statistics.median(unit_mpgs), 2)
            if unit_mpgs else None),
        "findings": len(findings),
        "errors": len(errors),
        "warnings": len(warnings),
        "notes": len(notes),
        "health_score": health,
        "findings_by_code": dict(
            Counter(f.code for f in findings)
            .most_common()),
        "per_jurisdiction": jurisdiction_table,
        "per_unit": per_unit,
    }


def risk_level(score):
    """Return the risk level for a per-unit risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def audit_texts(mileage_text, fuel_text, opts=None):
    """Audit two CSV texts; return (summary, findings)."""
    opts = opts or default_opts()
    mileage, m_findings, m_columns = parse_mileage_text(
        mileage_text)
    fuel, f_findings, f_columns = parse_fuel_text(
        fuel_text)
    findings = m_findings + f_findings + audit(
        mileage, fuel, opts, m_columns, f_columns)
    return summarize(mileage, fuel, findings, opts), \
        findings


def render_text(summary, findings, opts):
    """Render the text report."""
    lines = []
    lines.append("ifta-fuel-doctor %s" % VERSION)
    lines.append(
        "Mileage rows: %d  Fuel rows: %d  Units: %d  "
        "Jurisdictions: %d"
        % (summary["mileage_rows"], summary["fuel_rows"],
           summary["units"], summary["jurisdictions"]))
    lines.append(
        "Quarter: %s  MPG band: %s to %s  "
        "Odometer gap limit: %s miles"
        % (summary["quarter"] or "not specified",
           _fmt(opts["min_mpg"], 2),
           _fmt(opts["max_mpg"], 2),
           _fmt(opts["gap_miles"])))
    lines.append(
        "Total miles: %s  Tractor gallons: %s  "
        "Reefer gallons excluded: %s"
        % (_fmt(summary["total_miles"], 0),
           _fmt(summary["tractor_gallons"]),
           _fmt(summary["reefer_gallons"])))
    lines.append(
        "Fleet MPG: %s  Median unit MPG: %s"
        % (_fmt(summary["fleet_mpg"], 2),
           _fmt(summary["median_unit_mpg"], 2)))
    lines.append("Health score: %d/100"
                 % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d  Notes: %d"
                 % (summary["errors"],
                    summary["warnings"],
                    summary["notes"]))
    if summary["per_unit"] and \
            summary["per_unit"][0]["score"] > 0:
        worst = summary["per_unit"][0]
        lines.append("Riskiest unit: %s (score %d, %s)"
                     % (worst["unit"], worst["score"],
                        worst["risk"]))
    lines.append("")
    lines.append("Per-jurisdiction summary "
                 "(for the quarterly return):")
    lines.append("%-6s %-24s %10s %10s %8s"
                 % ("code", "jurisdiction", "miles",
                    "gallons", "mile %"))
    for entry in summary["per_jurisdiction"]:
        name = entry["name"]
        if not entry["ifta"]:
            name += " (non-IFTA)"
        lines.append("%-6s %-24s %10s %10s %8s"
                     % (entry["jurisdiction"], name[:24],
                        _fmt(entry["miles"], 0),
                        _fmt(entry["gallons"]),
                        _fmt(entry["miles_share_pct"])))
    lines.append("")
    lines.append("Per-unit health table "
                 "(riskiest first):")
    lines.append("%-10s %10s %10s %7s %6s %8s %5s %-6s"
                 % ("unit", "miles", "gallons", "mpg",
                    "errors", "warnings", "score",
                    "risk"))
    for entry in summary["per_unit"]:
        lines.append("%-10s %10s %10s %7s %6d %8d %5d %-6s"
                     % (entry["unit"][:10],
                        _fmt(entry["miles"], 0),
                        _fmt(entry["gallons"]),
                        _fmt(entry["mpg"], 2),
                        entry["errors"],
                        entry["warnings"],
                        entry["score"], entry["risk"]))
    if findings:
        lines.append("")
        lines.append("Findings by code:")
        for code, count in \
                summary["findings_by_code"].items():
            lines.append("  %s x%d" % (code, count))
        lines.append("")
        lines.append("Findings:")
        grouped = defaultdict(list)
        for item in findings:
            grouped[(item.severity, item.code)].append(item)
        order = {"error": 0, "warning": 1, "note": 2}
        for (severity, code), group in sorted(
                grouped.items(),
                key=lambda kv: (order[kv[0][0]],
                                -len(kv[1]), kv[0][1])):
            lines.append("[%s] %s x%d"
                         % (severity.upper(), code,
                            len(group)))
            shown = group if opts["verbose"] else \
                group[:opts["max_examples"]]
            for item in shown:
                lines.append("  %s: %s"
                             % (item.subject,
                                item.message))
            if len(group) > len(shown):
                lines.append(
                    "  ... and %d more (use --verbose)"
                    % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. These records are "
                     "clean.")
    return "\n".join(lines) + "\n"


def render_json(summary, findings):
    """Render the JSON report."""
    report = {
        "tool": "ifta-fuel-doctor",
        "version": VERSION,
        "summary": summary,
        "findings": [item.as_dict() for item in findings],
    }
    return json.dumps(report, indent=2) + "\n"


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="ifta-fuel-doctor",
        description="Audit IFTA mileage and fuel CSV "
                    "exports before the quarterly "
                    "return: MPG band and outliers, "
                    "odometer gaps, missing receipt "
                    "fields, duplicates, reefer fuel, "
                    "and a per-jurisdiction summary.")
    parser.add_argument("mileage_csv",
                        help="mileage CSV to audit, or "
                             "- to read from stdin")
    parser.add_argument("fuel_csv",
                        help="fuel purchase CSV to audit")
    parser.add_argument(
        "--quarter", default=None,
        help="quarter to audit, for example 2026Q4; "
             "rows outside it are errors and are "
             "excluded from totals")
    parser.add_argument(
        "--min-mpg", type=float,
        default=DEFAULT_MIN_MPG,
        help="flag fleet MPG under this (default: 4.0)")
    parser.add_argument(
        "--max-mpg", type=float,
        default=DEFAULT_MAX_MPG,
        help="flag fleet MPG over this (default: 12.0)")
    parser.add_argument(
        "--gap-miles", type=float,
        default=DEFAULT_GAP_MILES,
        help="flag an odometer gap over this many "
             "miles (default: 10)")
    parser.add_argument(
        "--mpg-outlier-pct", type=float,
        default=DEFAULT_MPG_OUTLIER_PCT,
        help="flag a unit whose MPG is more than this "
             "percent from the fleet median "
             "(default: 25)")
    parser.add_argument(
        "--max-fill-gallons", type=float,
        default=DEFAULT_MAX_FILL_GALLONS,
        help="flag a single fill over this many "
             "gallons (default: 300)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is "
                             "found")
    parser.add_argument(
        "--strict", action="store_true",
        help="also exit 1 on warnings (notes never "
             "fail the run)")
    parser.add_argument(
        "--fail-on", choices=["error", "warning",
                              "never"],
        default="error",
        help="severity that makes the run exit 1 "
             "(default: error; never is report only)")
    parser.add_argument(
        "--verbose", action="store_true",
        help="show every finding, not just examples")
    parser.add_argument(
        "--max-examples", type=int,
        default=DEFAULT_MAX_EXAMPLES,
        help="findings shown per code in the text "
             "report (default: 5)")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--version", action="version",
                        version="ifta-fuel-doctor "
                                + VERSION)
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    for name, value in (
            ("--min-mpg", args.min_mpg),
            ("--max-mpg", args.max_mpg),
            ("--gap-miles", args.gap_miles),
            ("--mpg-outlier-pct", args.mpg_outlier_pct),
            ("--max-fill-gallons",
             args.max_fill_gallons),
            ("--max-examples", args.max_examples)):
        if value < 0:
            print("error: %s must be at least 0" % name,
                  file=sys.stderr)
            return 2
    if args.min_mpg >= args.max_mpg:
        print("error: --min-mpg must be under --max-mpg",
              file=sys.stderr)
        return 2
    quarter = None
    if args.quarter is not None:
        quarter = parse_quarter(args.quarter)
        if quarter is None:
            print("error: --quarter %r is not a quarter "
                  "such as 2026Q4" % args.quarter,
                  file=sys.stderr)
            return 2
    if args.mileage_csv == "-" and args.fuel_csv == "-":
        print("error: only one CSV can come from stdin",
              file=sys.stderr)
        return 2
    opts = default_opts()
    opts.update({
        "quarter": quarter,
        "min_mpg": args.min_mpg,
        "max_mpg": args.max_mpg,
        "gap_miles": args.gap_miles,
        "mpg_outlier_pct": args.mpg_outlier_pct,
        "max_fill_gallons": args.max_fill_gallons,
        "max_examples": args.max_examples,
        "verbose": args.verbose,
    })
    try:
        mileage_text = _read_input(args.mileage_csv)
        fuel_text = _read_input(args.fuel_csv)
        summary, findings = audit_texts(
            mileage_text, fuel_text, opts)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    if args.json:
        report = render_json(summary, findings)
    else:
        report = render_text(summary, findings, opts)
    if args.out is not None:
        try:
            with open(args.out, "w",
                      encoding="utf-8") as handle:
                handle.write(report)
        except OSError as exc:
            print("error: cannot write %s: %s"
                  % (args.out, exc), file=sys.stderr)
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
