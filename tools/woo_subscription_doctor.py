"""WooCommerce Subscriptions audit CLI.

Reads a WooCommerce Subscriptions CSV export and audits every
subscription for the mistakes that quietly stop recurring
revenue: active subscriptions with a renewal date already past,
active subscriptions with no next payment date at all, active
subscriptions with no saved payment method, subscriptions stuck
on hold for weeks, trials that ended without a payment, cancelled
subscriptions that still carry a future payment date, duplicate
subscriptions for one customer, and malformed rows.

A failed renewal happens in the background, on a schedule, with
nobody watching: the subscription goes on hold and the revenue
quietly stops. WooCommerce Subscriptions relies on scheduled
actions to create renewal orders, so a renewal that never ran
looks exactly like a customer who never paid. This tool is the
offline audit: it reads the exported CSV, flags every problem
with a rule name and a severity, and never touches your store.

Each problem is a finding with a code, a rule name, a severity
(error or warning), and a message. Errors are the ones that
break renewals or the data; warnings are patterns worth
investigating. --check exits 1 when any error is found, and
--strict also fails on warnings.

Totals are handled with Decimal throughout, so the active MRR
estimate is exact and never float-rounded.

Zero dependencies, Python 3.10 or newer, standard library only.

Usage:
    python3 woo_subscription_doctor.py examples/subscriptions.csv
    python3 woo_subscription_doctor.py subscriptions.csv --json --check
"""

import argparse
import csv
import json
import re
import sys
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

__version__ = "1.0.0"

DEFAULT_GRACE_DAYS = 1
DEFAULT_HOLD_DAYS = 14
DEFAULT_RENEWAL_WINDOW = 7
DEFAULT_TRIAL_WINDOW = 7

VALID_STATUSES = ("active", "on-hold", "pending-cancel",
                  "cancelled", "expired", "pending")
VALID_PERIODS = ("day", "week", "month", "year")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Header names, normalised by lowercasing and stripping every
# character that is not a letter or digit, mapped to the field
# this tool uses. WooCommerce exports "Subscription ID",
# "Customer Email", "Next Payment Date" and "Billing Period";
# a hand-built CSV may use the snake_case names instead. Both
# work.
HEADER_ALIASES = {
    "subscriptionid": "subscription_id",
    "subscription": "subscription_id",
    "id": "subscription_id",
    "customeremail": "customer_email",
    "email": "customer_email",
    "billingemail": "customer_email",
    "product": "product",
    "productname": "product",
    "status": "status",
    "subscriptionstatus": "status",
    "nextpaymentdate": "next_payment_date",
    "nextpayment": "next_payment_date",
    "lastpaymentdate": "last_payment_date",
    "lastpayment": "last_payment_date",
    "trialenddate": "trial_end_date",
    "trialend": "trial_end_date",
    "total": "total",
    "recurringtotal": "total",
    "amount": "total",
    "billingperiod": "billing_period",
    "period": "billing_period",
    "billinginterval": "billing_interval",
    "interval": "billing_interval",
    "paymentmethod": "payment_method",
    "paymentgateway": "payment_method",
    "gateway": "payment_method",
    "createddate": "created_date",
    "created": "created_date",
    "startdate": "created_date",
}


class Finding:
    """One audit finding for one subscription or pattern."""

    def __init__(self, code, rule, severity, message):
        self.code = code
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"code": self.code, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.code, self.message)


def normalise_header(name):
    """Lowercase a header and strip every non-alphanumeric char."""
    return "".join(ch for ch in str(name).strip().lower()
                   if ch.isalnum())


def parse_decimal(value, code, field):
    """Parse a money total as Decimal, or return None when blank.

    Strips currency symbols, spaces, and thousands separators.
    Raises ValueError on anything else.
    """
    if value is None:
        return None
    text = str(value).strip().replace("$", "").replace(",", "") \
        .replace("£", "").replace("€", "")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        raise ValueError("%s is not a number: %r" % (field, value))


def parse_int(value, code, field):
    """Parse an integer, or return None when blank.

    Raises ValueError on anything else.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        raise ValueError("%s is not a whole number: %r"
                         % (field, value))


def parse_date(value, code, field):
    """Parse a YYYY-MM-DD date, or return None when blank.

    Raises ValueError on anything else.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("%s is not a YYYY-MM-DD date: %r"
                         % (field, value))


def monthly_amount(total, period, interval):
    """Convert a recurring total to a monthly amount."""
    if period == "month":
        return total / interval
    if period == "year":
        return total / (Decimal(12) * interval)
    if period == "week":
        return total * Decimal("4.333333") / interval
    if period == "day":
        return total * Decimal(30) / interval
    return None


def audit_row(row, seen_ids, seen_active, options):
    """Audit one subscription row and return its findings."""
    findings = []
    code = row.get("subscription_id", "").strip()
    label = code or "(no id)"

    def add(rule, severity, message):
        findings.append(Finding(label, rule, severity, message))

    if not code:
        add("missing-subscription-id", "error",
            "row has no subscription id, so the subscription "
            "cannot be identified")
        return findings, None, "", None

    if code in seen_ids:
        add("duplicate-subscription-id", "error",
            "subscription id %s is listed more than once" % code)
    else:
        seen_ids.add(code)

    status = row.get("status", "").strip().lower()
    if not status:
        add("missing-status", "error",
            "subscription has no status")
    elif status not in VALID_STATUSES:
        add("invalid-status", "error",
            "status %r is not one of %s"
            % (row.get("status", "").strip(),
               ", ".join(VALID_STATUSES)))

    email = row.get("customer_email", "").strip()
    if not email:
        add("missing-customer-email", "error",
            "subscription has no customer email, so nobody can "
            "be contacted about a failed payment")
    elif not EMAIL_RE.match(email):
        add("invalid-email", "error",
            "customer email %r is not a valid email address"
            % email)

    product = row.get("product", "").strip()
    if not product:
        add("missing-product", "warning",
            "subscription has no product, so nobody can tell "
            "what the customer is paying for")

    if status == "active" and email and product:
        key = (email.lower(), product.lower())
        if key in seen_active:
            add("duplicate-active-subscription", "warning",
                "customer %s already has an active subscription "
                "for %s" % (email, product))
        else:
            seen_active.add(key)

    total = None
    try:
        total = parse_decimal(row.get("total"), code, "total")
    except ValueError as exc:
        add("invalid-total", "error", str(exc))
    if total is not None:
        if total < 0:
            add("negative-total", "error",
                "recurring total %s is below zero" % total)
        elif total == 0 and status == "active":
            add("zero-total-active", "warning",
                "active subscription charges $0.00, so it earns "
                "nothing each cycle")

    period = row.get("billing_period", "").strip().lower()
    if period and period not in VALID_PERIODS:
        add("invalid-billing-period", "error",
            "billing period %r is not day, week, month, or year"
            % row.get("billing_period", "").strip())

    interval = None
    try:
        interval = parse_int(row.get("billing_interval"), code,
                             "billing interval")
    except ValueError as exc:
        add("invalid-billing-interval", "error", str(exc))
    if interval is not None and interval < 1:
        add("invalid-billing-interval", "error",
            "billing interval %d is below 1" % interval)

    as_of = options["as_of"]

    next_payment = None
    try:
        next_payment = parse_date(row.get("next_payment_date"),
                                  code, "next payment date")
    except ValueError as exc:
        add("invalid-date", "error", str(exc))
    last_payment = None
    try:
        last_payment = parse_date(row.get("last_payment_date"),
                                  code, "last payment date")
    except ValueError as exc:
        add("invalid-date", "error", str(exc))
    trial_end = None
    try:
        trial_end = parse_date(row.get("trial_end_date"), code,
                               "trial end date")
    except ValueError as exc:
        add("invalid-date", "error", str(exc))
    created = None
    try:
        created = parse_date(row.get("created_date"), code,
                             "created date")
    except ValueError as exc:
        add("invalid-date", "error", str(exc))
    if created is not None and created > as_of:
        add("future-date", "error",
            "created date %s is in the future"
            % created.isoformat())

    if status == "active":
        if next_payment is None:
            add("missing-next-payment", "error",
                "active subscription has no next payment date, "
                "so it will never renew")
        else:
            days_overdue = (as_of - next_payment).days
            if days_overdue > options["grace_days"]:
                add("past-next-payment", "error",
                    "active subscription renewal was due %s, "
                    "%d days ago" % (next_payment.isoformat(),
                                     days_overdue))
            elif days_overdue < 0 \
                    and -days_overdue <= options["renewal_window"]:
                add("renewal-due-soon", "warning",
                    "active subscription renews on %s, in %d "
                    "days" % (next_payment.isoformat(),
                              -days_overdue))
        if not row.get("payment_method", "").strip():
            add("missing-payment-method", "error",
                "active subscription has no saved payment method, "
                "so the renewal cannot be charged")
        if trial_end is not None and trial_end < as_of \
                and last_payment is None:
            add("trial-ended-no-payment", "error",
                "trial ended %s but no payment was ever taken"
                % trial_end.isoformat())
    elif status in ("cancelled", "expired"):
        if next_payment is not None and next_payment > as_of:
            add("cancelled-with-future-payment", "error",
                "%s subscription still has a future payment date "
                "%s" % (status, next_payment.isoformat()))

    if status == "on-hold":
        anchor = last_payment or created
        if anchor is not None:
            days_held = (as_of - anchor).days
            if days_held > options["hold_days"]:
                add("on-hold-long", "warning",
                    "subscription has been on hold for %d days, "
                    "since %s" % (days_held, anchor.isoformat()))

    if status == "pending" and trial_end is not None \
            and trial_end < as_of:
        add("trial-ended-still-pending", "warning",
            "trial ended %s but the subscription is still pending"
            % trial_end.isoformat())

    if trial_end is not None and trial_end >= as_of \
            and (as_of - trial_end).days * -1 \
            <= options["trial_window"]:
        if status in ("active", "pending"):
            add("trial-ending-soon", "warning",
                "trial ends %s, in %d days"
                % (trial_end.isoformat(),
                   (trial_end - as_of).days))

    return findings, total, period, interval


def audit(rows, options):
    """Audit all subscription rows and return (findings, report)."""
    findings = []
    seen_ids = set()
    seen_active = set()
    by_status = {}
    mrr = Decimal("0")
    active_count = 0
    for row in rows:
        row_findings, total, period, interval = audit_row(
            row, seen_ids, seen_active, options)
        findings.extend(row_findings)
        status = row.get("status", "").strip().lower() or "(blank)"
        by_status[status] = by_status.get(status, 0) + 1
        if row.get("status", "").strip().lower() == "active" \
                and total is not None and total > 0 \
                and period in VALID_PERIODS and interval:
            monthly = monthly_amount(total, period, interval)
            if monthly is not None:
                mrr += monthly
                active_count += 1
    report = {
        "subscriptions": len(rows),
        "by_status": [{"status": key, "count": value}
                      for key, value in sorted(by_status.items())],
        "active_mrr": mrr.quantize(Decimal("0.01")),
        "active_counted": active_count,
    }
    return findings, report


def summarize(findings, report):
    """Build the summary dict from findings and the report."""
    errors = sum(1 for f in findings if f.severity == "error")
    warnings = sum(1 for f in findings if f.severity == "warning")
    summary = {
        "subscriptions": report["subscriptions"],
        "findings": len(findings),
        "errors": errors,
        "warnings": warnings,
        "active_mrr": str(report["active_mrr"]),
    }
    return summary


def format_text(findings, report, summary):
    """Render the audit as human-readable text."""
    lines = []
    for finding in findings:
        lines.append(str(finding))
    if report["by_status"]:
        lines.append("")
        lines.append("Subscriptions by status:")
        for entry in report["by_status"]:
            lines.append("  %-18s %d subscriptions"
                         % (entry["status"], entry["count"]))
    lines.append("")
    lines.append("Active MRR estimate: $%s (%d active subscriptions "
                 "counted)" % (report["active_mrr"],
                               report["active_counted"]))
    lines.append("")
    lines.append("Subscriptions: %d, findings: %d, errors: %d, "
                 "warnings: %d" % (summary["subscriptions"],
                                   summary["findings"],
                                   summary["errors"],
                                   summary["warnings"]))
    if summary["errors"] == 0 and summary["warnings"] == 0:
        lines.append("All subscriptions clean.")
    return "\n".join(lines) + "\n"


def format_json(findings, report, summary):
    """Render the audit as JSON."""
    payload = {
        "summary": summary,
        "by_status": report["by_status"],
        "active_mrr": str(report["active_mrr"]),
        "findings": [f.as_dict() for f in findings],
    }
    return json.dumps(payload, indent=2) + "\n"


def read_csv(path, aliases=None):
    """Read a CSV file, normalising headers via the alias map."""
    aliases = aliases or HEADER_ALIASES
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return []
        mapped = {}
        for name in reader.fieldnames:
            if name is None:
                continue
            mapped[name] = aliases.get(normalise_header(name),
                                       normalise_header(name))
        rows = []
        for raw in reader:
            row = {}
            for name, value in raw.items():
                if name is None:
                    continue
                row[mapped[name]] = "" if value is None else value
            rows.append(row)
        return rows


def parse_args(argv):
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="Audit a WooCommerce Subscriptions CSV export "
                    "for renewal and billing problems.")
    parser.add_argument("file",
                        help="CSV file of subscriptions to audit")
    parser.add_argument("--grace-days", type=int,
                        default=DEFAULT_GRACE_DAYS,
                        help="days past the renewal date before it "
                             "counts as overdue (default: 1)")
    parser.add_argument("--hold-days", type=int,
                        default=DEFAULT_HOLD_DAYS,
                        help="flag on-hold subscriptions held "
                             "longer than this (default: 14)")
    parser.add_argument("--renewal-window", type=int,
                        default=DEFAULT_RENEWAL_WINDOW,
                        help="flag renewals due within this many "
                             "days (default: 7)")
    parser.add_argument("--trial-window", type=int,
                        default=DEFAULT_TRIAL_WINDOW,
                        help="flag trials ending within this many "
                             "days (default: 7)")
    parser.add_argument("--as-of", default=None,
                        help="reference date YYYY-MM-DD for due, "
                             "hold, and trial checks "
                             "(default: today)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on "
                             "warnings")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    return parser.parse_args(argv)


def main(argv=None):
    """Run the audit and return the process exit code."""
    args = parse_args(argv)
    try:
        as_of = date.today()
        if args.as_of:
            as_of = datetime.strptime(args.as_of,
                                      "%Y-%m-%d").date()
    except ValueError:
        print("error: --as-of must be a YYYY-MM-DD date",
              file=sys.stderr)
        return 2
    try:
        rows = read_csv(args.file)
    except FileNotFoundError:
        print("error: file not found: %s" % args.file,
              file=sys.stderr)
        return 2
    except OSError as exc:
        print("error: cannot read %s: %s" % (args.file, exc),
              file=sys.stderr)
        return 2
    if not rows:
        print("error: no data rows in %s" % args.file,
              file=sys.stderr)
        return 2
    if "subscription_id" not in rows[0]:
        print("error: no subscription id column found in %s"
              % args.file, file=sys.stderr)
        return 2
    options = {
        "grace_days": args.grace_days,
        "hold_days": args.hold_days,
        "renewal_window": args.renewal_window,
        "trial_window": args.trial_window,
        "as_of": as_of,
    }
    findings, report = audit(rows, options)
    summary = summarize(findings, report)
    if args.json:
        output = format_json(findings, report, summary)
    else:
        output = format_text(findings, report, summary)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(output)
        except OSError as exc:
            print("error: cannot write %s: %s" % (args.out, exc),
                  file=sys.stderr)
            return 2
    else:
        sys.stdout.write(output)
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
