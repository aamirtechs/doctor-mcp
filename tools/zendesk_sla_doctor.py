"""Zendesk SLA audit CLI.

Reads a Zendesk SLA export CSV (one row per ticket per SLA
metric: ticket id, SLA policy, metric, priority, target
and actual minutes, breach flag, created, first reply
and solved timestamps, status, group, assignee) and
audits it for the SLA failures that Zendesk itself never
alerts on: metrics that breached their target, tickets
about to breach, tickets with no SLA coverage at all,
tickets that breached more than once, slow first replies
on Urgent tickets, and stale unsolved tickets that show
no breach only because no policy ever applied.

Zendesk measures up to seven SLA metrics per ticket
(first reply time, next reply time, periodic update
time, requester wait time, agent work time, total
resolution time, plus ownership time for group SLAs),
and it records breaches reliably but cannot notify
anyone when one happens. Triggers cannot be built on
SLA breach status at all, so the only supported
escalation is a time-based automation that fires about
an hour either side of the deadline. This tool turns a
raw export into a breach list, a per-policy and
per-priority breach-rate table, and an at-risk watchlist,
so a support lead can see the damage and the near
misses without paying for a dashboard product.

Each problem is a finding with a ticket id, a rule name,
a severity (error or warning), and a message. Errors are
breaches, missing coverage, and bad data; warnings are
tickets at risk, slow Urgent first replies, and stale
unsolved tickets. --check exits 1 when any error is
found, and --strict also fails on warnings.

A bad row is reported as a finding and the row is still
audited on the fields that did parse, so one bad row
never crashes the run. A breach is computed from the
numbers (actual minutes over target minutes), and the
breach flag is checked against those numbers separately,
so a flag that contradicts the numbers is itself a
finding.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 zendesk_sla_doctor.py examples/sample.csv --as-of 2026-12-05
    python3 zendesk_sla_doctor.py sla.csv --json --check
    python3 zendesk_sla_doctor.py sla.csv --as-of 2026-12-05 --risk-pct 10 --stale-days 3
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

__version__ = "1.0.0"

DEFAULT_RISK_PCT = 25
DEFAULT_STALE_DAYS = 7

METRICS = (
    "first_reply",
    "next_reply",
    "periodic_update",
    "requester_wait",
    "agent_work",
    "total_resolution",
    "ownership",
)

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

SOLVED_STATUSES = ("solved", "closed", "resolved")
UNSOLVED_STATUSES = (
    "open",
    "new",
    "pending",
    "hold",
    "in_progress",
    "in-progress",
    "awaiting",
    "triage",
)

COLUMN_ALIASES = {
    "ticket_id": ("ticket_id", "ticket", "id"),
    "sla_policy": ("sla_policy", "policy", "sla"),
    "metric": ("metric", "sla_metric", "sla metric"),
    "priority": ("priority",),
    "target_minutes": ("target_minutes", "target", "target_mins"),
    "actual_minutes": ("actual_minutes", "actual", "actual_mins"),
    "breach": ("breach", "breached", "sla_breach"),
    "created_at": ("created_at", "created", "created_date"),
    "first_reply_at": ("first_reply_at", "first_reply", "first reply"),
    "solved_at": ("solved_at", "solved", "solved_date"),
    "status": ("status", "state"),
    "group": ("group",),
    "assignee": ("assignee", "agent", "assignee_name"),
}


class Finding:
    """One audit finding for one ticket."""

    def __init__(self, ticket, rule, severity, message):
        self.ticket = ticket
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"ticket": self.ticket, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.ticket, self.message)


def parse_timestamp(text):
    """Parse a timestamp string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a trailing Z
    is handled), plus a few common export formats. A naive
    timestamp is read as UTC. Returns None for an empty
    string or a value that matches no known format, so
    callers can report it instead of crashing.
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
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_minutes(text):
    """Parse a minutes value into a Decimal, or None.

    Accepts whole numbers and decimals, with optional
    thousands commas. Returns None for an empty string or
    a value that is not a number.
    """
    if text is None:
        return None
    text = text.strip().replace(",", "")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def parse_breach_flag(text):
    """Parse a breach flag into True, False, or None.

    Accepts yes/no, true/false, y/n, and 1/0. Returns None
    for an empty string or an unrecognized value.
    """
    if text is None:
        return None
    text = text.strip().lower()
    if not text:
        return None
    if text in ("yes", "true", "y", "1"):
        return True
    if text in ("no", "false", "n", "0"):
        return False
    return None


def format_number(value):
    """Format a Decimal without trailing zeros."""
    if value == value.to_integral_value():
        return str(int(value))
    return str(value.normalize())


def format_pct(value):
    """Format a Decimal percentage with one decimal place."""
    return "%.1f" % value


def normalize_status(text):
    """Normalize a status string for comparison."""
    if text is None:
        return ""
    return text.strip().lower().replace(" ", "_").replace("-", "_")


def is_solved(status, solved_at):
    """Return True when a row describes a solved ticket."""
    if normalize_status(status) in SOLVED_STATUSES:
        return True
    return solved_at is not None


class Row:
    """One parsed CSV row, with its raw and parsed fields."""

    def __init__(self, number, fields):
        self.number = number
        self.fields = fields

    def get(self, name):
        """Return the raw text for a canonical column name."""
        index = self.fields.get(name)
        if index is None:
            return ""
        return index


def read_rows(path, group=None):
    """Read the CSV file, returning (header_map, rows, findings).

    header_map maps canonical column names to positions in
    the raw rows. Rows with the wrong number of fields are
    reported as malformed-row errors and skipped. Blank
    lines are skipped silently.
    """
    findings = []
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return {}, [], findings
        header = [cell.strip() for cell in header]
        header_map = {}
        lowered = [cell.lower() for cell in header]
        for canonical, aliases in COLUMN_ALIASES.items():
            for alias in aliases:
                if alias in lowered:
                    header_map[canonical] = lowered.index(alias)
                    break
        group_index = header_map.get("group")
        if group is not None and group_index is None:
            raise ValueError("--group requires a group column")
        for number, raw in enumerate(reader, start=2):
            if not raw or all(not cell.strip() for cell in raw):
                continue
            if group is not None and (group_index >= len(raw)
                                      or raw[group_index].strip() != group):
                continue
            if len(raw) != len(header):
                findings.append(Finding(
                    "row %d" % number, "malformed-row", "error",
                    "row has %d fields but the header has %d, so "
                    "the row was skipped" % (len(raw), len(header))))
                continue
            fields = {}
            for canonical, index in header_map.items():
                fields[canonical] = raw[index]
            rows.append(Row(number, fields))
    return header_map, rows, findings


def audit(path, as_of=None, risk_pct=DEFAULT_RISK_PCT,
          stale_days=DEFAULT_STALE_DAYS, group=None):
    """Audit a Zendesk SLA export CSV, returning a report dict."""
    if as_of is None:
        as_of = datetime.now(timezone.utc)
    header_map, rows, findings = read_rows(path, group)
    if "ticket_id" not in header_map or "metric" not in header_map:
        raise ValueError(
            "the CSV header must include ticket_id and metric columns")

    risk_pct = Decimal(str(risk_pct))
    stale_days = Decimal(str(stale_days))

    audited_rows = 0
    ticket_ids = set()
    breached_minutes = Decimal("0")
    breached_rows = 0
    rated_rows = 0
    tables = {}
    urgent_first_replies = []
    breached_list = []
    ticket_rows = {}

    for row in rows:
        ticket = row.get("ticket_id").strip()
        if not ticket:
            findings.append(Finding(
                "row %d" % row.number, "missing-ticket-id", "error",
                "row has no ticket_id, so the row was skipped"))
            continue
        audited_rows += 1
        ticket_ids.add(ticket)
        ticket_rows.setdefault(ticket, []).append(row)

        metric = row.get("metric").strip().lower()
        priority = row.get("priority").strip()
        policy = row.get("sla_policy").strip()
        status = row.get("status")
        target_raw = row.get("target_minutes")
        actual_raw = row.get("actual_minutes")
        breach_raw = row.get("breach")
        target = parse_minutes(target_raw)
        actual = parse_minutes(actual_raw)
        flag = parse_breach_flag(breach_raw)
        solved = is_solved(status, parse_timestamp(row.get("solved_at")))

        created = parse_timestamp(row.get("created_at"))
        first_reply_at = parse_timestamp(row.get("first_reply_at"))
        solved_at = parse_timestamp(row.get("solved_at"))
        for column, raw in (("created_at", row.get("created_at")),
                            ("first_reply_at", row.get("first_reply_at")),
                            ("solved_at", row.get("solved_at"))):
            if raw.strip() and parse_timestamp(raw) is None:
                findings.append(Finding(
                    ticket, "invalid-timestamp", "error",
                    "%s '%s' is not a readable date" % (column, raw.strip())))

        if target_raw.strip() and target is None:
            findings.append(Finding(
                ticket, "invalid-minutes", "error",
                "target_minutes '%s' is not a valid number"
                % target_raw.strip()))
        if actual_raw.strip() and actual is None:
            findings.append(Finding(
                ticket, "invalid-minutes", "error",
                "actual_minutes '%s' is not a valid number"
                % actual_raw.strip()))
        if target is not None and target < 0:
            findings.append(Finding(
                ticket, "negative-minutes", "error",
                "target_minutes %s is negative"
                % format_number(target)))
        if actual is not None and actual < 0:
            findings.append(Finding(
                ticket, "negative-minutes", "error",
                "actual_minutes %s is negative"
                % format_number(actual)))

        if breach_raw.strip() and flag is None:
            findings.append(Finding(
                ticket, "invalid-breach-flag", "error",
                "breach '%s' is not a yes or no value"
                % breach_raw.strip()))

        if not priority:
            findings.append(Finding(
                ticket, "no-sla-coverage", "error",
                "priority is blank, so Zendesk applied no SLA "
                "policy to this ticket"))
        elif not policy:
            findings.append(Finding(
                ticket, "no-sla-coverage", "error",
                "sla_policy is blank, so no SLA policy covered "
                "this ticket"))

        if metric not in METRICS:
            findings.append(Finding(
                ticket, "unknown-metric", "error",
                "metric '%s' is not one of the seven Zendesk SLA "
                "metrics" % row.get("metric").strip()))
            continue

        if flag is True and target is None and not target_raw.strip():
            findings.append(Finding(
                ticket, "missing-target", "error",
                "breach is yes but target_minutes is blank, so "
                "the breach cannot be measured"))

        if (actual is None and metric == "first_reply"
                and created is not None and first_reply_at is not None):
            actual = Decimal(str(int(
                (first_reply_at - created).total_seconds() // 60)))

        breached = False
        if (target is not None and actual is not None
                and target >= 0 and actual >= 0):
            rated_rows += 1
            if actual > target:
                breached = True
                breached_rows += 1
                overrun = actual - target
                breached_minutes += overrun
                pct = overrun / target * 100 if target > 0 else Decimal("0")
                breached_list.append({
                    "ticket_id": ticket,
                    "metric": metric,
                    "priority": priority,
                    "target_minutes": format_number(target),
                    "actual_minutes": format_number(actual),
                    "overrun_minutes": format_number(overrun),
                    "overrun_pct": format_pct(pct),
                })
                findings.append(Finding(
                    ticket, "sla-breach", "error",
                    "%s breached its %s-minute target by %s minutes "
                    "(%s%% over)" % (metric, format_number(target),
                                     format_number(overrun),
                                     format_pct(pct))))
                if metric == "first_reply" and priority.lower() == "urgent":
                    findings.append(Finding(
                        ticket, "slow-urgent-first-reply", "warning",
                        "Urgent ticket first reply took %s minutes "
                        "against a %s-minute target, %s minutes over"
                        % (format_number(actual), format_number(target),
                           format_number(overrun))))
                    urgent_first_replies.append(
                        (ticket, actual, target, overrun, pct))
            elif not solved and target > 0 and actual < target:
                remaining = target - actual
                if remaining <= target * risk_pct / 100:
                    findings.append(Finding(
                        ticket, "at-risk", "warning",
                        "%s is at %s of its %s-minute target with "
                        "%s minutes left, inside the %s%% risk window"
                        % (metric, format_number(actual),
                           format_number(target), format_number(remaining),
                           format_number(risk_pct))))

        if flag is not None and actual is not None and target is not None:
            if flag and actual <= target:
                findings.append(Finding(
                    ticket, "breach-flag-mismatch", "error",
                    "breach flag says yes but actual_minutes %s is "
                    "not over the %s-minute target"
                    % (format_number(actual), format_number(target))))
            elif not flag and actual > target:
                findings.append(Finding(
                    ticket, "breach-flag-mismatch", "error",
                    "breach flag says no but actual_minutes %s is "
                    "over the %s-minute target"
                    % (format_number(actual), format_number(target))))
        elif flag is True and actual is None and target is not None:
            findings.append(Finding(
                ticket, "breach-flag-mismatch", "error",
                "breach flag says yes but no actual_minutes was "
                "recorded"))

        for key, label in (("policy", policy or "(no policy)"),
                           ("priority", priority or "(no priority)"),
                           ("metric", metric),
                           ("group", row.get("group").strip() or "(no group)")):
            bucket = tables.setdefault(key, {}).setdefault(label, [0, 0])
            if (target is not None and actual is not None
                    and target >= 0 and actual >= 0):
                bucket[0] += 1
                if breached:
                    bucket[1] += 1

    for ticket, ticket_row_list in ticket_rows.items():
        breached_metrics = {}
        for row in ticket_row_list:
            metric = row.get("metric").strip().lower()
            target = parse_minutes(row.get("target_minutes"))
            actual = parse_minutes(row.get("actual_minutes"))
            if (metric in METRICS and target is not None
                    and actual is not None and target >= 0
                    and actual >= 0 and actual > target):
                breached_metrics.setdefault(metric, 0)
                breached_metrics[metric] += 1
        if len(breached_metrics) >= 2:
            findings.append(Finding(
                ticket, "repeated-breach", "error",
                "ticket breached %d metrics: %s"
                % (len(breached_metrics),
                   ", ".join(sorted(breached_metrics)))))
        for metric, count in sorted(breached_metrics.items()):
            if count >= 2:
                findings.append(Finding(
                    ticket, "repeated-metric-breach", "error",
                    "metric %s breached %d times on this ticket"
                    % (metric, count)))

    for ticket, ticket_row_list in ticket_rows.items():
        solved_ticket = any(
            is_solved(r.get("status"),
                      parse_timestamp(r.get("solved_at")))
            for r in ticket_row_list)
        if solved_ticket:
            continue
        breached_ticket = any(
            parse_minutes(r.get("target_minutes")) is not None
            and parse_minutes(r.get("actual_minutes")) is not None
            and parse_minutes(r.get("target_minutes")) >= 0
            and parse_minutes(r.get("actual_minutes")) >= 0
            and parse_minutes(r.get("actual_minutes"))
            > parse_minutes(r.get("target_minutes"))
            for r in ticket_row_list)
        if breached_ticket:
            continue
        created_dates = [parse_timestamp(r.get("created_at"))
                         for r in ticket_row_list]
        created_dates = [d for d in created_dates if d is not None]
        if not created_dates:
            continue
        earliest = min(created_dates)
        age_days = Decimal(str((as_of - earliest).total_seconds())) / 86400
        if age_days >= stale_days:
            group = ticket_row_list[0].get("group").strip() or "(no group)"
            findings.append(Finding(
                ticket, "stale-unsolved", "warning",
                "unsolved ticket created %s, %s days ago, past the "
                "%s-day stale limit, with no breach recorded, so "
                "the policy may never have applied (group %s)"
                % (earliest.strftime("%Y-%m-%d"),
                   format_number(age_days.quantize(Decimal("0.01"))),
                   format_number(stale_days), group)))

    errors = sum(1 for f in findings if f.severity == "error")
    warnings = sum(1 for f in findings if f.severity == "warning")
    urgent_first_replies.sort(key=lambda item: item[3], reverse=True)

    def table_rows(key):
        rows_out = []
        for label, (total, breached_count) in sorted(
                tables.get(key, {}).items()):
            rate = (Decimal(breached_count) / total * 100
                    if total else Decimal("0"))
            rows_out.append({"name": label, "rows": total,
                             "breached": breached_count,
                             "breach_rate_pct": float(rate)})
        return rows_out

    summary = {
        "tickets": len(ticket_ids),
        "rows": audited_rows,
        "findings": len(findings),
        "errors": errors,
        "warnings": warnings,
        "breached_rows": breached_rows,
        "rated_rows": rated_rows,
        "total_breached_minutes": float(breached_minutes),
    }
    return {
        "summary": summary,
        "breach_rate_by_policy": table_rows("policy"),
        "breach_rate_by_priority": table_rows("priority"),
        "breach_rate_by_metric": table_rows("metric"),
        "breach_rate_by_group": table_rows("group"),
        "slowest_urgent_first_replies": [
            {"ticket": ticket, "actual_minutes": float(actual),
             "target_minutes": float(target),
             "overrun_minutes": float(overrun),
             "overrun_pct": float(pct)}
            for ticket, actual, target, overrun, pct
            in urgent_first_replies[:5]],
        "findings": [f.as_dict() for f in findings],
        "breached_rows": breached_list,
    }


def render_text(report):
    """Render the report as human-readable text."""
    lines = []
    for finding in report["findings"]:
        lines.append("%s [%s] %s: %s" % (
            finding["severity"].upper(), finding["rule"],
            finding["ticket"], finding["message"]))
    summary = report["summary"]
    lines.append("")
    lines.append(
        "Tickets: %d, rows: %d, findings: %d, errors: %d, warnings: %d"
        % (summary["tickets"], summary["rows"], summary["findings"],
           summary["errors"], summary["warnings"]))
    lines.append(
        "Breached rows: %d of %d rated rows, total breached minutes: %s"
        % (summary["breached_rows"], summary["rated_rows"],
           format_number(Decimal(str(summary["total_breached_minutes"])))))
    if summary["errors"] == 0 and summary["warnings"] == 0:
        lines.append("")
        lines.append("All tickets clean.")
    for title, key in (
            ("Breach rate by policy:", "breach_rate_by_policy"),
            ("Breach rate by priority:", "breach_rate_by_priority"),
            ("Breach rate by metric:", "breach_rate_by_metric"),
            ("Breach rate by group:", "breach_rate_by_group")):
        table = report[key]
        if not table:
            continue
        lines.append("")
        lines.append(title)
        width = max(len(row["name"]) for row in table)
        lines.append("%-*s %6s %8s %7s" % (width, "name", "rows",
                                           "breached", "rate"))
        for row in table:
            lines.append("%-*s %6d %8d %6.1f%%" % (
                width, row["name"], row["rows"], row["breached"],
                row["breach_rate_pct"]))
    urgent = report["slowest_urgent_first_replies"]
    if urgent:
        lines.append("")
        lines.append("Slowest Urgent first replies (worst first):")
        lines.append("%-10s %7s %7s %8s %7s" % (
            "ticket", "actual", "target", "overrun", "over %"))
        for item in urgent:
            lines.append("%-10s %7s %7s %8s %6.1f%%" % (
                item["ticket"],
                format_number(Decimal(str(item["actual_minutes"]))),
                format_number(Decimal(str(item["target_minutes"]))),
                format_number(Decimal(str(item["overrun_minutes"]))),
                item["overrun_pct"]))
    return "\n".join(lines) + "\n"


def build_parser():
    """Build the argument parser."""
    parser = argparse.ArgumentParser(
        description="Audit a Zendesk SLA export CSV for breaches, "
                    "near misses, and tickets with no SLA coverage.")
    parser.add_argument("csv_file", help="Zendesk SLA export CSV file")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on warnings")
    parser.add_argument("--out", metavar="FILE",
                        help="write the report to a file")
    parser.add_argument("--breached-out", metavar="FILE",
                        help="write breached metric rows to a CSV file")
    parser.add_argument("--as-of", metavar="DATE",
                        help="date to compare stale tickets against, "
                             "for example 2026-12-05 (default: now)")
    parser.add_argument("--group", metavar="NAME",
                        help="audit only rows for this group")
    parser.add_argument("--risk-pct", type=float, default=DEFAULT_RISK_PCT,
                        help="an unsolved ticket within this percent of "
                             "its target is at risk (default: 25)")
    parser.add_argument("--stale-days", type=float, default=DEFAULT_STALE_DAYS,
                        help="an unsolved ticket older than this many "
                             "days is stale (default: 7)")
    parser.add_argument("--version", action="version",
                        version="zendesk-sla-doctor %s" % __version__)
    return parser


def main(argv=None):
    """Run the CLI, returning an exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    as_of = None
    if args.as_of:
        as_of = parse_timestamp(args.as_of)
        if as_of is None:
            parser.error("--as-of '%s' is not a readable date" % args.as_of)
    try:
        report = audit(args.csv_file, as_of=as_of,
                       risk_pct=args.risk_pct, stale_days=args.stale_days,
                       group=args.group)
    except FileNotFoundError:
        print("error: file not found: %s" % args.csv_file, file=sys.stderr)
        return 2
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    if args.json:
        output = json.dumps(report, indent=2) + "\n"
    else:
        output = render_text(report)
    if args.breached_out:
        breached_fields = [
            "ticket_id", "metric", "priority",
            "target_minutes", "actual_minutes",
            "overrun_minutes", "overrun_pct",
        ]
        with open(args.breached_out, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=breached_fields)
            writer.writeheader()
            writer.writerows(report["breached_rows"])
        if not args.json:
            output += "Wrote %d breached row(s) to %s\n" % (
                len(report["breached_rows"]), args.breached_out)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(output)
    print(output, end="")
    if args.check:
        summary = report["summary"]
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
