"""Toll transactions audit CLI.

Reads a carrier's toll transactions CSV export (one row per
toll charge: transaction id, transponder or tag id, truck,
date, toll facility or plaza, state, amount, load id,
receipt reference) and audits it for the charges that cost
a fleet real money: duplicate toll charges (the same tag
charged twice at the same facility inside a short time
window), tolls on days with no load assigned, tolls above
a per-state expected cap, tolls with no receipt reference,
tolls charged to a truck that was out of service that day,
tolls in states the fleet never operated in, tolls dated
after the as-of date, and bad data such as malformed rows,
invalid dates, and invalid or missing amounts. It also
prints per-truck and per-state toll totals, so a fleet
manager can see where the toll money actually goes.

Toll tags and fleet fuel card portals list charges inside
paid accounts, but no free offline CLI audits a whole toll
export for duplicates, orphan charges, and missing
receipts before the statement is paid. This tool does
that audit offline, from the export alone.

Each problem is a finding with a transaction id, a rule
name, a severity (error or warning), and a message. Errors
are charges that are duplicated, over cap, orphaned, or
badly recorded; warnings are charges worth investigating.
--check exits 1 when any error is found, and --strict also
fails on warnings.

Money uses Decimal math, so toll totals add up exactly.
Dates are parsed defensively. A bad date is reported as a
finding and the row is still audited on the fields that
did parse, so one bad row never crashes the run.

The load, out-of-service, and operating-state checks need
small optional reference files (see README). Without them
those checks are skipped, except that a toll with no load
id at all is still flagged, because it cannot be tied to
any load. Per-state caps have built-in defaults and can be
overridden with --cap-file.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 truck_toll_doctor.py examples/sample.csv --as-of 2026-11-28 --loads-file examples/loads.csv --out-of-service-file examples/out-of-service.csv --states-file examples/operating-states.csv --cap-file examples/caps.csv
    python3 truck_toll_doctor.py tolls.csv --json --check
    python3 truck_toll_doctor.py tolls.csv --as-of 2026-11-28
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

__version__ = "1.0.0"

DEFAULT_CAP = Decimal("30.00")
DEFAULT_DUP_MINUTES = 30

DEFAULT_CAPS = {
    "TX": Decimal("25.00"),
    "FL": Decimal("20.00"),
    "NY": Decimal("45.00"),
    "NJ": Decimal("40.00"),
    "PA": Decimal("35.00"),
    "OH": Decimal("20.00"),
    "IL": Decimal("25.00"),
    "IN": Decimal("20.00"),
    "OK": Decimal("30.00"),
    "KS": Decimal("15.00"),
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
    """One audit finding for one toll transaction."""

    def __init__(self, transaction, rule, severity, message):
        self.transaction = transaction
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"transaction": self.transaction, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.transaction, self.message)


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


def load_caps(path):
    """Load a per-state cap file (CSV with state,cap columns).

    Returns a dict of state code to Decimal cap, starting
    from the built-in defaults and overridden by the file.
    """
    caps = dict(DEFAULT_CAPS)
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
        header = [name.strip() for name in header]
        state_column = find_column(header, ("state", "state_code"))
        cap_column = find_column(header, ("cap", "max_amount",
                                          "expected_cap"))
        if state_column is None or cap_column is None:
            raise ValueError(
                "%s needs state and cap columns (header is: %s)"
                % (path, ", ".join(header)))
        for line_number, row in enumerate(reader, start=2):
            if not row or all(not cell.strip() for cell in row):
                continue
            if len(row) != len(header):
                continue
            cells = dict(zip(header, (cell.strip() for cell in row)))
            state = cells[state_column].upper()
            cap, valid = parse_money(cells[cap_column])
            if not state or cap is None or not valid:
                raise ValueError(
                    "%s line %d has an invalid cap, so the file "
                    "was not used" % (path, line_number))
            caps[state] = cap
    return caps


def load_loads(path):
    """Load a loads file (CSV with load_id,truck,date columns).

    Returns (exact, by_truck_day): exact is a set of
    (load id, truck, date) triples, and by_truck_day is a
    set of (truck, date) pairs, all uppercased, for the
    no-load check.
    """
    exact = set()
    by_truck_day = set()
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
        header = [name.strip() for name in header]
        load_column = find_column(header, ("load_id", "load", "id"))
        truck_column = find_column(header, ("truck", "truck_id",
                                            "unit", "unit_id"))
        date_column = find_column(header, ("date", "load_date",
                                           "dispatch_date"))
        if load_column is None or truck_column is None \
                or date_column is None:
            raise ValueError(
                "%s needs load_id, truck, and date columns "
                "(header is: %s)" % (path, ", ".join(header)))
        for row in reader:
            if not row or all(not cell.strip() for cell in row):
                continue
            if len(row) != len(header):
                continue
            cells = dict(zip(header, (cell.strip() for cell in row)))
            parsed = parse_timestamp(cells[date_column])
            if not cells[load_column] or not cells[truck_column] \
                    or parsed is None:
                continue
            day = parsed.date()
            exact.add((cells[load_column].upper(),
                       cells[truck_column].upper(), day))
            by_truck_day.add((cells[truck_column].upper(), day))
    return exact, by_truck_day


def load_out_of_service(path):
    """Load an out-of-service file (CSV with truck,date columns).

    Returns a set of (truck, date) pairs, truck uppercased.
    """
    days = set()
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
        header = [name.strip() for name in header]
        truck_column = find_column(header, ("truck", "truck_id",
                                            "unit", "unit_id"))
        date_column = find_column(header, ("date", "out_date",
                                           "service_date"))
        if truck_column is None or date_column is None:
            raise ValueError(
                "%s needs truck and date columns (header is: %s)"
                % (path, ", ".join(header)))
        for row in reader:
            if not row or all(not cell.strip() for cell in row):
                continue
            if len(row) != len(header):
                continue
            cells = dict(zip(header, (cell.strip() for cell in row)))
            parsed = parse_timestamp(cells[date_column])
            if not cells[truck_column] or parsed is None:
                continue
            days.add((cells[truck_column].upper(), parsed.date()))
    return days


def load_states(path):
    """Load an operating-states file (CSV with a state column).

    Returns a set of uppercased state codes the fleet
    operates in.
    """
    states = set()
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
        header = [name.strip() for name in header]
        state_column = find_column(header, ("state", "state_code"))
        if state_column is None:
            raise ValueError(
                "%s needs a state column (header is: %s)"
                % (path, ", ".join(header)))
        for row in reader:
            if not row or all(not cell.strip() for cell in row):
                continue
            if len(row) != len(header):
                continue
            cells = dict(zip(header, (cell.strip() for cell in row)))
            if cells[state_column]:
                states.add(cells[state_column].upper())
    return states


def parse_csv(path, as_of):
    """Parse a toll transactions CSV export.

    Returns (transactions, findings). Each transaction is a
    dict with the id, transponder id, truck, date, facility,
    state, amount, load id, and receipt reference. Rows with
    the wrong number of fields are reported as malformed-row
    errors and skipped, never a crash. A UTF-8 BOM header is
    handled. Extra columns are ignored.
    """
    findings = []
    transactions = []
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
            header, ("transaction_id", "transaction", "id"))
        if id_column is None:
            raise ValueError(
                "%s has no transaction_id column (header is: %s)"
                % (path, ", ".join(header)))
        transponder_column = find_column(
            header, ("transponder_id", "transponder", "tag_id",
                     "tag", "tag_number"))
        truck_column = find_column(
            header, ("truck", "truck_id", "unit", "unit_id"))
        date_column = find_column(
            header, ("date", "transaction_date", "datetime",
                     "timestamp", "toll_date"))
        facility_column = find_column(
            header, ("facility", "toll_facility", "plaza",
                     "toll_plaza", "facility_name"))
        state_column = find_column(header, ("state", "state_code"))
        amount_column = find_column(
            header, ("amount", "toll_amount", "charge",
                     "toll_charge"))
        load_column = find_column(header, ("load_id", "load"))
        receipt_column = find_column(
            header, ("receipt_reference", "receipt_ref", "receipt",
                     "receipt_number", "receipt_id"))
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
            txn_id = cells[id_column] or "row %d" % line_number
            if txn_id in seen_ids:
                findings.append(Finding(
                    txn_id, "duplicate-transaction", "error",
                    "transaction id appears more than once in "
                    "the export, so the same charge is listed "
                    "twice"))
            else:
                seen_ids.add(txn_id)
            txn = {"id": txn_id,
                   "transponder": (cells[transponder_column]
                                   if transponder_column else ""),
                   "truck": (cells[truck_column]
                             if truck_column else ""),
                   "date": None,
                   "facility": (cells[facility_column]
                                if facility_column else ""),
                   "state": (cells[state_column]
                             if state_column else ""),
                   "amount": None,
                   "load_id": (cells[load_column]
                               if load_column else ""),
                   "receipt": (cells[receipt_column]
                               if receipt_column else ""),
                   "amount_invalid": False,
                   "line": line_number}
            if not txn["transponder"]:
                findings.append(Finding(
                    txn_id, "missing-transponder", "error",
                    "transponder id is empty, so the charge "
                    "cannot be tied to a tag"))
            if not txn["truck"]:
                findings.append(Finding(
                    txn_id, "missing-truck", "error",
                    "truck is empty, so the charge cannot be "
                    "tied to a unit"))
            if not txn["facility"]:
                findings.append(Finding(
                    txn_id, "missing-facility", "error",
                    "toll facility is empty, so the charge "
                    "cannot be tied to a plaza"))
            if not txn["state"]:
                findings.append(Finding(
                    txn_id, "missing-state", "error",
                    "state is empty, so the charge cannot be "
                    "checked against a cap or the operating "
                    "states"))
            if date_column is not None:
                raw = cells[date_column]
                if not raw:
                    findings.append(Finding(
                        txn_id, "invalid-date", "error",
                        "date is empty, so the charge cannot "
                        "be checked for duplicates, loads, or "
                        "out-of-service days"))
                else:
                    parsed = parse_timestamp(raw)
                    if parsed is None:
                        findings.append(Finding(
                            txn_id, "invalid-date", "error",
                            "date %r is not a readable date" % raw))
                    else:
                        txn["date"] = parsed
            if amount_column is not None:
                raw = cells[amount_column]
                if raw == "":
                    findings.append(Finding(
                        txn_id, "missing-amount", "error",
                        "amount is empty, so the charge was "
                        "left out of the toll totals"))
                else:
                    amount, valid = parse_money(raw)
                    if not valid:
                        txn["amount_invalid"] = True
                        findings.append(Finding(
                            txn_id, "invalid-amount", "error",
                            "amount %r is not a valid "
                            "non-negative amount, so it was left "
                            "out of the toll totals" % raw))
                    else:
                        txn["amount"] = amount
            transactions.append(txn)
    return transactions, findings


def exceeded_cap(txn, caps):
    """Return the applicable cap for an over-cap charge."""
    if txn["amount"] is not None and txn["state"]:
        cap = caps.get(txn["state"].upper(), DEFAULT_CAP)
        if txn["amount"] > cap:
            return cap
    return None


def audit(transactions, as_of, caps=None, loads=None,
          out_of_service=None, operating_states=None,
          dup_minutes=DEFAULT_DUP_MINUTES):
    """Audit a parsed transaction list and return findings.

    caps maps state codes to Decimal caps (defaults apply
    when None). loads is the (exact, by_truck_day) pair
    from load_loads, or None to check only for a missing
    load id. out_of_service is a set of (truck, date)
    pairs, or None to skip that check. operating_states is
    a set of state codes, or None to skip that check.
    """
    if caps is None:
        caps = dict(DEFAULT_CAPS)
    findings = []
    seen_charges = []
    for txn in transactions:
        txn_id = txn["id"]
        if not txn["receipt"]:
            findings.append(Finding(
                txn_id, "toll-no-receipt", "warning",
                "toll has no receipt reference, so the "
                "charge cannot be proved against the "
                "statement"))
        if txn["date"] is not None \
                and txn["date"].date() > as_of.date():
            findings.append(Finding(
                txn_id, "future-toll", "error",
                "date %s is after the as-of date %s, so "
                "the charge is dated in the future"
                % (fmt_date(txn["date"]), fmt_date(as_of))))
        cap = exceeded_cap(txn, caps)
        if cap is not None:
            findings.append(Finding(
                txn_id, "toll-over-cap", "error",
                "amount %s is above the expected cap of "
                "%s for %s, so the charge looks wrong"
                % (money(txn["amount"]), money(cap),
                   txn["state"].upper())))
        if txn["date"] is not None and txn["truck"]:
            day = txn["date"].date()
            if loads is None:
                if not txn["load_id"]:
                    findings.append(Finding(
                        txn_id, "toll-no-load", "error",
                        "toll has no load id, so it cannot be "
                        "tied to a load on %s" % fmt_date(txn["date"])))
            else:
                exact, by_truck_day = loads
                if txn["load_id"]:
                    key = (txn["load_id"].upper(),
                           txn["truck"].upper(), day)
                    if key not in exact:
                        findings.append(Finding(
                            txn_id, "toll-no-load", "error",
                            "load %s is not assigned to truck %s "
                            "on %s, so the toll has no load"
                            % (txn["load_id"], txn["truck"],
                               fmt_date(txn["date"]))))
                elif (txn["truck"].upper(), day) not in by_truck_day:
                    findings.append(Finding(
                        txn_id, "toll-no-load", "error",
                        "no load is assigned to truck %s on %s, "
                        "so the toll has no load"
                        % (txn["truck"], fmt_date(txn["date"]))))
            if out_of_service is not None \
                    and (txn["truck"].upper(), day) in out_of_service:
                findings.append(Finding(
                    txn_id, "toll-out-of-service", "error",
                    "truck %s was out of service on %s, so "
                    "it cannot have passed a toll plaza that "
                    "day" % (txn["truck"], fmt_date(txn["date"]))))
        if operating_states is not None and txn["state"] \
                and txn["state"].upper() not in operating_states:
            findings.append(Finding(
                txn_id, "toll-unknown-state", "error",
                "state %s is not one of the states the fleet "
                "operates in, so the charge does not belong "
                "to this fleet" % txn["state"].upper()))
        if txn["date"] is not None and txn["transponder"] \
                and txn["facility"]:
            match = None
            for seen in seen_charges:
                seen_id, seen_tag, seen_facility, seen_date = seen
                if seen_tag != txn["transponder"].lower():
                    continue
                if seen_facility != txn["facility"].lower():
                    continue
                minutes = (txn["date"] - seen_date).total_seconds() / 60
                if 0 <= minutes <= dup_minutes:
                    match = (seen_id, minutes)
                    break
            if match is not None:
                findings.append(Finding(
                    txn_id, "duplicate-toll", "error",
                    "same transponder %s at %s %.0f minutes "
                    "after transaction %s, so this looks like "
                    "the same toll charged twice"
                    % (txn["transponder"], txn["facility"],
                       match[1], match[0])))
            seen_charges.append(
                (txn_id, txn["transponder"].lower(),
                 txn["facility"].lower(), txn["date"]))
    return findings


def summarize(transactions, findings):
    """Return the summary counts and per-truck and per-state totals."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    total = sum(
        (txn["amount"] for txn in transactions
         if txn["amount"] is not None), Decimal("0"))
    per_truck = {}
    per_state = {}
    for txn in transactions:
        if txn["amount"] is None:
            continue
        truck = txn["truck"] or "(no truck)"
        state = txn["state"].upper() if txn["state"] else "(no state)"
        for table, key in ((per_truck, truck), (per_state, state)):
            row = table.setdefault(key, {"transactions": 0,
                                         "total": Decimal("0")})
            row["transactions"] += 1
            row["total"] += txn["amount"]

    def count(rule):
        return sum(1 for item in findings if item.rule == rule)

    return {"transactions": len(transactions),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "total_amount": total,
            "duplicate_tolls": count("duplicate-toll"),
            "no_load_tolls": count("toll-no-load"),
            "over_cap_tolls": count("toll-over-cap"),
            "no_receipt_tolls": count("toll-no-receipt"),
            "out_of_service_tolls": count("toll-out-of-service"),
            "unknown_state_tolls": count("toll-unknown-state"),
            "future_tolls": count("future-toll"),
            "per_truck": per_truck,
            "per_state": per_state}


def render_totals_table(title, table):
    """Render one totals table, sorted by total descending."""
    lines = ["", title]
    lines.append("%-12s %12s %12s" % ("name", "transactions", "total"))
    rows = sorted(table.items(),
                  key=lambda item: (-item[1]["total"], item[0]))
    for name, row in rows:
        lines.append("%-12s %12d %12s"
                     % (name[:12], row["transactions"],
                        money(row["total"])))
    return lines


def render_facility_table(transactions, caps):
    totals = {}
    for txn in transactions:
        if txn["amount"] is None:
            continue
        facility = txn["facility"] or "(no facility)"
        row = totals.setdefault(facility, {"transactions": 0, "total": Decimal("0"),
                                           "over_cap": 0})
        row["transactions"] += 1
        row["total"] += txn["amount"]
        if exceeded_cap(txn, caps) is not None:
            row["over_cap"] += 1

    width = max([len("facility")] + [len(name) for name in totals])
    lines = ["", "Per-facility toll totals:",
             "%-*s %12s %12s %8s" % (width, "facility", "transactions", "total", "over-cap")]
    for name, row in sorted(totals.items(), key=lambda item: (-item[1]["total"], item[0])):
        lines.append("%-*s %12d %12s %8d" % (width, name, row["transactions"],
                                             money(row["total"]), row["over_cap"]))
    return lines


def render_largest_tolls(transactions):
    """Render up to five valid charges, largest first."""
    largest = sorted(
        (txn for txn in transactions if txn["amount"] is not None),
        key=lambda txn: (-txn["amount"], txn["id"]))[:5]
    if not largest:
        return []
    rows = [(txn["id"], txn["facility"] or "(no facility)",
             money(txn["amount"])) for txn in largest]
    rows.insert(0, ("transaction", "facility", "amount"))
    id_width = max(len(row[0]) for row in rows)
    facility_width = max(len(row[1]) for row in rows)
    return ["", "Largest toll charges:"] + [
        "%-*s  %-*s  %8s" % (id_width, txn_id, facility_width,
                              facility, amount)
        for txn_id, facility, amount in rows]


def render_text(transactions, findings, summary, caps=None):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Transactions: %(transactions)d, findings: "
                 "%(findings)d, errors: %(errors)d, warnings: "
                 "%(warnings)d" % summary)
    lines.append("Total tolls: %s" % money(summary["total_amount"]))
    named_states = [(state, totals)
                    for state, totals in summary["per_state"].items()
                    if state != "(no state)"]
    if named_states:
        state, totals = min(named_states,
                            key=lambda item: (-item[1]["total"], item[0]))
        count = totals["transactions"]
        lines.append("Highest toll state: %s (%d %s, %s)"
                     % (state, count,
                        "transaction" if count == 1 else "transactions",
                        money(totals["total"])))
    lines.append("Duplicate tolls: %d, tolls with no load: %d, "
                 "tolls over cap: %d, tolls with no receipt: %d, "
                 "out-of-service tolls: %d, tolls in unknown "
                 "states: %d, future tolls: %d"
                 % (summary["duplicate_tolls"],
                    summary["no_load_tolls"],
                    summary["over_cap_tolls"],
                    summary["no_receipt_tolls"],
                    summary["out_of_service_tolls"],
                    summary["unknown_state_tolls"],
                    summary["future_tolls"]))
    lines.extend(render_totals_table("Per-truck toll totals:",
                                     summary["per_truck"]))
    lines.extend(render_totals_table("Per-state toll totals:",
                                     summary["per_state"]))
    lines.extend(render_facility_table(transactions, DEFAULT_CAPS if caps is None else caps))
    lines.extend(render_largest_tolls(transactions))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All tolls clean.")
    return "\n".join(lines) + "\n"


def render_json(transactions, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["total_amount"] = str(summary["total_amount"])
    for table_name in ("per_truck", "per_state"):
        table = {}
        for key, row in summary[table_name].items():
            table[key] = {"transactions": row["transactions"],
                          "total": str(row["total"])}
        report[table_name] = table
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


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
        prog="truck-toll-doctor",
        description="Audit a toll transactions CSV export for "
                    "duplicate charges, tolls with no load, tolls "
                    "above a per-state cap, tolls with no receipt, "
                    "tolls on out-of-service days, and tolls in "
                    "states the fleet never operated in.")
    parser.add_argument("csv_file",
                        help="toll transactions CSV to audit")
    parser.add_argument("--cap-file", default=None,
                        help="CSV with state,cap columns that "
                        "overrides the built-in per-state caps")
    parser.add_argument("--loads-file", default=None,
                        help="CSV with load_id,truck,date columns "
                        "used to check tolls against assigned loads")
    parser.add_argument("--out-of-service-file", default=None,
                        help="CSV with truck,date columns listing "
                        "days each truck was out of service")
    parser.add_argument("--states-file", default=None,
                        help="CSV with a state column listing the "
                        "states the fleet operates in")
    parser.add_argument("--dup-minutes", type=parse_int_arg,
                        default=DEFAULT_DUP_MINUTES,
                        help="time window in minutes inside which "
                        "the same tag at the same facility counts "
                        "as a duplicate charge (default: 30)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare toll dates against, "
                        "for example 2026-11-28 (default: now)")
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
        caps = load_caps(args.cap_file) \
            if args.cap_file is not None else None
        loads = load_loads(args.loads_file) \
            if args.loads_file is not None else None
        out_of_service = load_out_of_service(
            args.out_of_service_file) \
            if args.out_of_service_file is not None else None
        operating_states = load_states(args.states_file) \
            if args.states_file is not None else None
        transactions, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(transactions, as_of, caps=caps, loads=loads,
                          out_of_service=out_of_service,
                          operating_states=operating_states,
                          dup_minutes=args.dup_minutes))
    summary = summarize(transactions, findings)
    if args.json:
        report = render_json(transactions, findings, summary)
    else:
        report = render_text(transactions, findings, summary, caps=caps)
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
