"""woo-webhook-doctor: audit a WooCommerce webhook delivery log CSV export.

Reads a WooCommerce webhook delivery log CSV export and checks every
delivery for common problems, offline:

* webhooks disabled after repeated failures
* deliveries returning 5xx responses
* deliveries that timed out (no response, 408/504, or 30 seconds or more)
* deliveries logged as success on a 301 or 302 redirect that never
  reached the destination
* duplicate deliveries of the same order event
* orders with no delivery record (with --orders)
* webhooks with no delivery in N days (default 30)
* bad data: bad delivery URLs, negative durations or failure counts,
  unknown webhook statuses

Input format: a CSV file with a header row. Column names are matched
case-insensitively, and common WooCommerce export variants are
accepted. Required columns:

    webhook_id: "Webhook ID", "Webhook Id", or "ID"
    topic: "Topic", "Webhook Topic", or "Event"
    delivery_url: "Delivery URL", "Delivery Url", "URL", or "Endpoint"
    order_id: "Order ID", "Order Id", or "Order"
    delivery_date: "Delivery Date", "Date", "Delivery Time", or
        "Delivered At"
    response_code: "HTTP Response Code", "Response Code", "HTTP Code",
        or "Status Code"

Optional columns:

    duration_seconds: "Duration Seconds", "Duration", "Duration (s)",
        or "Response Time", seconds as a decimal, default blank
    failure_count: "Failure Count", "Failures", "Failure Streak", or
        "Consecutive Failures", default 0
    webhook_status: "Webhook Status", "Status", or "State", one of
        "active", "paused", or "disabled", default "active"

Dates are ISO "YYYY-MM-DD", optionally with a time part
("YYYY-MM-DD HH:MM:SS"). A delivery URL must start with http:// or
https://. An order id cell may be blank for topics that carry no
order, such as customer.created; those rows skip the duplicate and
missing-order checks.

Rules:

* A webhook whose status is "disabled" is an error, with its
  failure count in the message.
* A failure count above --fail-streak (default 5) is an error.
  Exactly at the threshold passes, one over fails.
* A response code of 500-599 is an error, except 504, which counts
  as a timeout instead.
* A timeout is an error: response code 0 (no response), 408, or
  504, or a duration of 30 seconds or more.
* A response code of 301 or 302 is an error: the payload was
  redirected and never reached the destination, but the delivery
  is logged as if it went out.
* A second or later delivery of the same order id for the same
  webhook and topic is an error on the later row.
* With --orders, an order id listed there with no delivery row in
  the log is an error. The orders file is one order id per line,
  or a CSV with an "Order ID" column.
* A webhook whose status is "active" and whose latest delivery is
  more than --idle-days (default 30) before the reference date is
  a warning. Exactly at the threshold passes, one day over fails.
  Paused and disabled webhooks are not checked for idleness.
* Bad data is an error finding: a blank or non-http(s) delivery
  URL, a negative duration or failure count, a response code
  outside 0-599, or a webhook status other than active, paused,
  or disabled.
* With --check, exit 1 when any error finding exists. With
  --strict, warnings fail the check too. Otherwise exit 0.
* Exit 2 means bad input: missing file, missing required columns,
  a row with a missing webhook id, a bad date, or an unparseable
  number. The error goes to stderr.

Usage:

    python3 woo_webhook_doctor.py examples/sample.csv
    python3 woo_webhook_doctor.py examples/sample.csv --as-of 2026-12-02
    python3 woo_webhook_doctor.py examples/sample.csv --orders examples/orders.txt
    python3 woo_webhook_doctor.py examples/sample.csv --json
    python3 woo_webhook_doctor.py examples/sample.csv --check
    python3 woo_webhook_doctor.py examples/sample.csv --fail-streak 3
    python3 woo_webhook_doctor.py examples/sample.csv --idle-days 14
    python3 woo_webhook_doctor.py examples/sample.csv --out report.txt
    cat examples/sample.csv | python3 woo_webhook_doctor.py -
"""

import argparse
import csv
import io
import json
import sys
from datetime import date, datetime
from pathlib import Path

__version__ = "1.0.0"

DEFAULT_FAIL_STREAK = 5
DEFAULT_IDLE_DAYS = 30
TIMEOUT_SECONDS = 30.0
TIMEOUT_CODES = {0, 408, 504}
REDIRECT_CODES = {301, 302}
KNOWN_STATUSES = {"active", "paused", "disabled"}

COLUMN_ALIASES = {
    "webhook_id": {"webhook id", "webhook_id", "webhook", "id"},
    "topic": {"topic", "webhook topic", "event"},
    "delivery_url": {"delivery url", "delivery_url",
                     "url", "endpoint", "delivery endpoint"},
    "order_id": {"order id", "order_id", "order", "order number"},
    "delivery_date": {"delivery date", "delivery_date", "date",
                      "delivery time", "delivered at", "created"},
    "response_code": {"http response code", "response code",
                      "http code", "status code", "http status",
                      "response_code"},
    "duration_seconds": {"duration seconds", "duration_seconds",
                         "duration", "duration (s)", "response time",
                         "duration secs"},
    "failure_count": {"failure count", "failure_count", "failures",
                      "failure streak", "consecutive failures"},
    "webhook_status": {"webhook status", "webhook_status", "status",
                       "state"},
}

REQUIRED_COLUMNS = ("webhook_id", "topic", "delivery_url", "order_id",
                    "delivery_date", "response_code")


class InputError(Exception):
    """Bad input: exit 2 with this message on stderr."""


class Finding:
    """One audit finding."""

    def __init__(self, webhook_id, order_id, check, severity, message):
        self.webhook_id = webhook_id
        self.order_id = order_id
        self.check = check
        self.severity = severity
        self.message = message

    def as_dict(self):
        return {
            "webhook_id": self.webhook_id,
            "order_id": self.order_id,
            "check": self.check,
            "severity": self.severity,
            "message": self.message,
        }


class Delivery:
    """One parsed delivery log row."""

    def __init__(self, webhook_id, topic, delivery_url, order_id,
                 delivery_date, response_code, duration_seconds,
                 failure_count, webhook_status, row_number):
        self.webhook_id = webhook_id
        self.topic = topic
        self.delivery_url = delivery_url
        self.order_id = order_id
        self.delivery_date = delivery_date
        self.response_code = response_code
        self.duration_seconds = duration_seconds
        self.failure_count = failure_count
        self.webhook_status = webhook_status
        self.row_number = row_number


def parse_date(value, webhook_id, row_number, order_id=""):
    """Parse an ISO date, optionally with a time part."""
    text = value.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    where = f"webhook {webhook_id}"
    if order_id:
        where += f" order {order_id}"
    raise InputError(
        f"{where}: delivery_date is not a valid ISO date "
        f"YYYY-MM-DD: {value!r} (row {row_number})")


def parse_int(value, field, webhook_id, row_number):
    """Parse an integer cell, raising InputError on bad input."""
    text = value.strip()
    try:
        return int(text)
    except ValueError:
        raise InputError(
            f"webhook {webhook_id}: {field} is not a whole number: "
            f"{value!r} (row {row_number})")


def parse_float(value, field, webhook_id, row_number):
    """Parse a decimal cell, raising InputError on bad input."""
    text = value.strip()
    try:
        return float(text)
    except ValueError:
        raise InputError(
            f"webhook {webhook_id}: {field} is not a number: "
            f"{value!r} (row {row_number})")


def resolve_columns(fieldnames):
    """Map the CSV header row onto internal field names."""
    if fieldnames is None:
        raise InputError("CSV file has no header row")
    lookup = {}
    for raw in fieldnames:
        if raw is None:
            continue
        lookup[raw.strip().lower()] = raw
    resolved = {}
    for field, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in lookup:
                resolved[field] = lookup[alias]
                break
    missing = [f for f in REQUIRED_COLUMNS if f not in resolved]
    if missing:
        raise InputError(
            "missing required column(s): " + ", ".join(missing))
    return resolved


def load_deliveries(text):
    """Parse CSV text into a list of Delivery objects."""
    if text.startswith("\ufeff"):
        text = text[1:]
    reader = csv.DictReader(io.StringIO(text))
    columns = resolve_columns(reader.fieldnames)
    deliveries = []
    for row_number, row in enumerate(reader, start=2):
        if row is None:
            continue
        if all(v is None or str(v).strip() == ""
               for v in row.values()):
            continue

        def cell(field):
            name = columns.get(field)
            if name is None:
                return ""
            value = row.get(name)
            return "" if value is None else str(value).strip()

        webhook_id = cell("webhook_id")
        if not webhook_id:
            raise InputError(
                f"row {row_number}: webhook_id is missing")
        topic = cell("topic")
        delivery_url = cell("delivery_url")
        order_id = cell("order_id")
        delivery_date = parse_date(cell("delivery_date"), webhook_id,
                                   row_number, order_id)
        response_code = parse_int(cell("response_code"),
                                  "response_code", webhook_id, row_number)
        duration_text = cell("duration_seconds")
        duration = None
        if duration_text:
            duration = parse_float(duration_text, "duration_seconds",
                                   webhook_id, row_number)
        failure_text = cell("failure_count")
        failure_count = 0
        if failure_text:
            failure_count = parse_int(failure_text, "failure_count",
                                      webhook_id, row_number)
        webhook_status = cell("webhook_status").lower() or "active"
        deliveries.append(Delivery(
            webhook_id, topic, delivery_url, order_id, delivery_date,
            response_code, duration, failure_count, webhook_status,
            row_number))
    return deliveries


def load_orders_file(path):
    """Load expected order ids from a .txt or .csv orders file."""
    text = Path(path).read_text(encoding="utf-8-sig")
    if path.lower().endswith(".csv"):
        reader = csv.DictReader(io.StringIO(text))
        columns = resolve_columns_for_orders(reader.fieldnames)
        ids = []
        for row in reader:
            value = row.get(columns)
            if value is not None and str(value).strip():
                ids.append(str(value).strip())
        return ids
    return [line.strip() for line in text.splitlines()
            if line.strip()]


def resolve_columns_for_orders(fieldnames):
    """Find the order id column in an orders CSV file."""
    if fieldnames is None:
        raise InputError("orders CSV file has no header row")
    lookup = {raw.strip().lower(): raw for raw in fieldnames
              if raw is not None}
    for alias in ("order id", "order_id", "order", "order number", "id"):
        if alias in lookup:
            return lookup[alias]
    raise InputError("orders CSV file has no Order ID column")


def is_timeout(delivery):
    """True when the delivery timed out."""
    if delivery.response_code in TIMEOUT_CODES:
        return True
    return (delivery.duration_seconds is not None
            and delivery.duration_seconds >= TIMEOUT_SECONDS)


def audit_deliveries(deliveries, reference_date, fail_streak=5,
                     idle_days=30, expected_orders=None):
    """Run every check over parsed deliveries.

    Returns (findings, webhook_health) where webhook_health is a
    list of per-webhook dicts in first-seen order.
    """
    findings = []
    seen_events = set()
    health = {}
    order_ids_seen = set()

    for delivery in deliveries:
        wid = delivery.webhook_id
        if wid not in health:
            health[wid] = {
                "webhook_id": wid,
                "topic": delivery.topic,
                "deliveries": 0,
                "problem_deliveries": 0,
                "last_delivery": delivery.delivery_date,
                "max_failure_count": delivery.failure_count,
                "status": delivery.webhook_status,
            }
        entry = health[wid]
        entry["deliveries"] += 1
        if delivery.delivery_date > entry["last_delivery"]:
            entry["last_delivery"] = delivery.delivery_date
        entry["max_failure_count"] = max(entry["max_failure_count"],
                                         delivery.failure_count)
        if delivery.webhook_status == "disabled":
            entry["status"] = "disabled"
        if delivery.order_id:
            order_ids_seen.add(delivery.order_id)

        row_problems = 0

        def add(check, severity, message):
            nonlocal row_problems
            findings.append(Finding(wid, delivery.order_id, check,
                                    severity, message))
            row_problems += 1

        if delivery.webhook_status == "disabled":
            add("webhook disabled", "error",
                f"webhook is disabled after "
                f"{delivery.failure_count} failure(s); deliveries "
                f"will not be sent")
        if delivery.failure_count > fail_streak:
            add("failure streak", "error",
                f"failure count {delivery.failure_count} is over "
                f"the {fail_streak} streak limit")
        if is_timeout(delivery):
            if delivery.response_code in TIMEOUT_CODES:
                detail = (f"response code {delivery.response_code}")
            else:
                detail = (f"took {delivery.duration_seconds:g} seconds")
            add("delivery timeout", "error",
                f"delivery timed out ({detail})")
        elif 500 <= delivery.response_code <= 599:
            add("delivery 5xx", "error",
                f"delivery returned HTTP "
                f"{delivery.response_code}")
        if delivery.response_code in REDIRECT_CODES:
            add("redirect logged as success", "error",
                f"delivery returned HTTP "
                f"{delivery.response_code} but was logged as "
                f"delivered; the payload never reached the "
                f"destination")
        if delivery.order_id:
            key = (wid, delivery.topic, delivery.order_id)
            if key in seen_events:
                add("duplicate delivery", "error",
                    f"order {delivery.order_id} was already "
                    f"delivered for topic {delivery.topic}")
            else:
                seen_events.add(key)
        if (not delivery.delivery_url
                or not delivery.delivery_url.lower().startswith(
                    ("http://", "https://"))):
            add("bad data", "error",
                f"delivery url is not a valid http(s) url: "
                f"{delivery.delivery_url!r}")
        if (delivery.duration_seconds is not None
                and delivery.duration_seconds < 0):
            add("bad data", "error",
                f"duration is negative: "
                f"{delivery.duration_seconds:g} seconds")
        if delivery.failure_count < 0:
            add("bad data", "error",
                f"failure count is negative: "
                f"{delivery.failure_count}")
        if not 0 <= delivery.response_code <= 599:
            add("bad data", "error",
                f"response code {delivery.response_code} is outside "
                f"the 0-599 range")
        if delivery.webhook_status not in KNOWN_STATUSES:
            add("bad data", "error",
                f"unknown webhook status: "
                f"{delivery.webhook_status!r}")
        if row_problems:
            entry["problem_deliveries"] += 1

    for wid, entry in health.items():
        if entry["status"] == "active":
            age = (reference_date - entry["last_delivery"]).days
            if age > idle_days:
                findings.append(Finding(
                    wid, "", "idle webhook", "warning",
                    f"webhook has had no delivery in {age} days, "
                    f"over the {idle_days} day idle threshold "
                    f"(last delivery {entry['last_delivery']})"))

    if expected_orders:
        for order_id in expected_orders:
            if order_id not in order_ids_seen:
                findings.append(Finding(
                    "", order_id, "order with no delivery", "error",
                    f"order {order_id} has no delivery record in "
                    f"the log"))

    for entry in health.values():
        if entry["status"] == "disabled":
            entry["health"] = "disabled"
        elif entry["problem_deliveries"]:
            entry["health"] = "degraded"
        elif (reference_date - entry["last_delivery"]).days > idle_days:
            entry["health"] = "idle"
        else:
            entry["health"] = "healthy"
        entry["last_delivery"] = entry["last_delivery"].isoformat()

    return findings, list(health.values())


def summarize(findings):
    """Count findings by check and severity."""
    table = {}
    for finding in findings:
        row = table.setdefault(finding.check, {"error": 0,
                                               "warning": 0})
        row[finding.severity] += 1
    return table


def format_text(source, deliveries, findings, health, reference_date,
                fail_streak, idle_days):
    """Render the text report."""
    errors = sum(1 for f in findings if f.severity == "error")
    warnings = sum(1 for f in findings if f.severity == "warning")
    lines = []
    lines.append(f"WooCommerce webhook delivery audit: {source}")
    lines.append(f"Reference date: {reference_date} "
                 f"(fail streak: {fail_streak}, "
                 f"idle threshold: {idle_days} days)")
    lines.append("")
    lines.append(f"Deliveries: {len(deliveries)} total across "
                 f"{len(health)} webhook(s)")
    topics = sorted({d.topic for d in deliveries if d.topic})
    if topics:
        lines.append("Topics: " + ", ".join(topics))
    lines.append("")
    lines.append(f"Findings: {len(findings)} "
                 f"({errors} errors, {warnings} warnings)")
    lines.append("")
    if health:
        lines.append("Webhook health:")
        header = (f"{'Webhook':<12} {'Topic':<16} {'Deliveries':>10} "
                  f"{'Problems':>8} {'Last delivery':>13} "
                  f"{'Failures':>8} {'Status':<9} {'Health':<9}")
        lines.append(header)
        for entry in health:
            lines.append(
                f"{entry['webhook_id']:<12} {entry['topic']:<16} "
                f"{entry['deliveries']:>10} "
                f"{entry['problem_deliveries']:>8} "
                f"{entry['last_delivery']:>13} "
                f"{entry['max_failure_count']:>8} "
                f"{entry['status']:<9} {entry['health']:<9}")
        lines.append("")
    table = summarize(findings)
    if table:
        lines.append(f"{'Check':<28} {'Errors':>6} {'Warnings':>8}")
        for check in sorted(table):
            row = table[check]
            lines.append(f"{check:<28} {row['error']:>6} "
                         f"{row['warning']:>8}")
        lines.append("")
    if findings:
        lines.append("Findings:")
        for finding in findings:
            if finding.webhook_id:
                target = f"webhook {finding.webhook_id}"
                if finding.order_id:
                    target += f" order {finding.order_id}"
            elif finding.order_id:
                target = f"order {finding.order_id}"
            else:
                target = "audit"
            lines.append(f"[{finding.severity}] {target}: "
                         f"{finding.message}")
    return "\n".join(lines) + "\n"


def format_json(source, deliveries, findings, health, reference_date,
                fail_streak, idle_days):
    """Render the JSON report."""
    errors = sum(1 for f in findings if f.severity == "error")
    warnings = sum(1 for f in findings if f.severity == "warning")
    return json.dumps({
        "source": source,
        "reference_date": reference_date.isoformat(),
        "fail_streak": fail_streak,
        "idle_days": idle_days,
        "total_deliveries": len(deliveries),
        "webhook_count": len(health),
        "error_count": errors,
        "warning_count": warnings,
        "webhooks": health,
        "findings": [f.as_dict() for f in findings],
    }, indent=2) + "\n"


def read_input(path):
    """Read the CSV input from a file, stdin, or a missing path."""
    if path is None or path == "-":
        return sys.stdin.read(), "stdin"
    try:
        return Path(path).read_text(encoding="utf-8-sig"), path
    except FileNotFoundError:
        raise InputError(f"file not found: {path}")
    except OSError as exc:
        raise InputError(f"cannot read {path}: {exc}")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="woo-webhook-doctor",
        description="Audit a WooCommerce webhook delivery log CSV "
                    "export for failed, redirected, duplicated, and "
                    "missing deliveries.")
    parser.add_argument("input", nargs="?", default=None,
                        help="CSV file path, or - / omitted for stdin")
    parser.add_argument("--as-of", default=None,
                        help="reference date YYYY-MM-DD (default: today)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error finding exists")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on warnings")
    parser.add_argument("--out", default=None,
                        help="write the report to this file")
    parser.add_argument("--orders", default=None,
                        help="file of expected order ids (.txt one per "
                             "line, or .csv with an Order ID column)")
    parser.add_argument("--fail-streak", type=int,
                        default=DEFAULT_FAIL_STREAK,
                        help="failure count above this is an error "
                             "(default: 5)")
    parser.add_argument("--idle-days", type=int,
                        default=DEFAULT_IDLE_DAYS,
                        help="days with no delivery before a webhook "
                             "counts as idle (default: 30)")
    return parser


def parse_reference_date(value):
    if value is None:
        return date.today()
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise InputError(
            f"--as-of is not a valid date YYYY-MM-DD: {value!r}")


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        reference_date = parse_reference_date(args.as_of)
        if args.fail_streak < 0:
            raise InputError("--fail-streak must be 0 or more")
        if args.idle_days < 0:
            raise InputError("--idle-days must be 0 or more")
        text, source = read_input(args.input)
        deliveries = load_deliveries(text)
        expected_orders = None
        if args.orders:
            try:
                expected_orders = load_orders_file(args.orders)
            except FileNotFoundError:
                raise InputError(
                    f"orders file not found: {args.orders}")
            except OSError as exc:
                raise InputError(
                    f"cannot read {args.orders}: {exc}")
        findings, health = audit_deliveries(
            deliveries, reference_date,
            fail_streak=args.fail_streak,
            idle_days=args.idle_days,
            expected_orders=expected_orders)
    except InputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        report = format_json(source, deliveries, findings, health,
                             reference_date, args.fail_streak,
                             args.idle_days)
    else:
        report = format_text(source, deliveries, findings, health,
                             reference_date, args.fail_streak,
                             args.idle_days)
    if args.out:
        try:
            Path(args.out).write_text(report, encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot write {args.out}: {exc}",
                  file=sys.stderr)
            return 2
        print(f"Wrote report to {args.out}")
        return 0

    sys.stdout.write(report)
    if args.check:
        errors = sum(1 for f in findings if f.severity == "error")
        warnings = sum(1 for f in findings if f.severity == "warning")
        if errors or (args.strict and warnings):
            print(f"CHECK FAILED: {errors} error(s), "
                  f"{warnings} warning(s)")
            return 1
        if args.strict:
            print("CHECK PASSED: no error or warning findings")
        else:
            print("CHECK PASSED: no error findings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
