"""Support ticket escalation and reopen audit CLI.

Reads a support ticket CSV export and audits every ticket for
escalation and reopen problems: tickets reopened after being
resolved, tickets escalated once or more than once, slow first
escalations, reopened tickets with no new agent reply, tickets
resolved then reopened within N days, escalation rates, duplicate
ticket ids, malformed rows, and invalid or future timestamps.
A per-agent summary table shows tickets, escalations, reopened
tickets, reopened tickets with no reply, and average hours to
first escalation for each agent.

Each problem is a finding with a ticket id, a rule name, a
severity (error or warning), and a message. Errors are data
problems and stuck tickets; warnings are patterns worth
investigating. --check exits 1 when any error is found, and
--strict also fails on warnings.

Timestamps are parsed defensively. A bad timestamp is reported
as a finding and the row is still audited on the fields that
did parse, so one bad row never crashes the run.

Zero dependencies, Python 3.10 or newer, standard library only.

Usage:
    python3 support_escalation_doctor.py examples/tickets.csv
    python3 support_escalation_doctor.py tickets.csv --json --check
    python3 support_escalation_doctor.py tickets.csv --as-of 2026-11-17
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_REOPEN_DAYS = 7
DEFAULT_MAX_ESCALATIONS = 2
DEFAULT_ESCALATION_HOURS = 24

RESOLVED_STATUSES = {"solved", "resolved", "closed"}
REOPENED_STATUSES = {"reopened", "re-opened"}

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
    """One audit finding for one ticket, or for the ticket set."""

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


def parse_escalation_count(text):
    """Parse an escalation count, returning (count, is_valid).

    An empty field means zero escalations. A value that is not
    a whole number is invalid and reported by the caller.
    """
    if text is None:
        return 0, True
    text = text.strip()
    if not text:
        return 0, True
    try:
        count = int(text)
    except ValueError:
        return 0, False
    if count < 0:
        return 0, False
    return count, True


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def parse_csv(path, as_of):
    """Parse a ticket CSV export.

    Returns (tickets, findings). Each ticket is a dict with the
    id, agent, team, status, the parsed timestamps, and the
    escalation count. Rows with the wrong number of fields are
    reported as malformed-row errors and skipped, never a crash.
    A UTF-8 BOM header is handled. Extra columns are ignored.
    """
    findings = []
    tickets = []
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
        id_column = find_column(header, ("id", "ticket_id"))
        if id_column is None:
            raise ValueError(
                "%s has no id or ticket_id column (header is: %s)"
                % (path, ", ".join(header)))
        created_column = find_column(
            header, ("created_at", "created", "opened_at"))
        if created_column is None:
            raise ValueError(
                "%s has no created_at column (header is: %s)"
                % (path, ", ".join(header)))
        status_column = find_column(header, ("status", "state"))
        resolved_column = find_column(
            header, ("resolved_at", "resolved", "solved_at"))
        reopened_column = find_column(
            header, ("reopened_at", "reopened"))
        escalated_column = find_column(
            header, ("escalated_at", "first_escalated_at",
                     "escalation_at"))
        count_column = find_column(
            header, ("escalation_count", "escalations",
                     "escalation_times"))
        agent_column = find_column(header, ("agent", "assignee",
                                            "agent_name"))
        team_column = find_column(header, ("team", "group"))
        reply_column = find_column(
            header, ("last_agent_reply_at", "last_reply_at",
                     "last_agent_response_at"))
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
            ticket_id = cells[id_column] or "row %d" % line_number
            if ticket_id in seen_ids:
                findings.append(Finding(
                    ticket_id, "duplicate-ticket-id", "error",
                    "ticket id appears more than once in the export"))
            else:
                seen_ids.add(ticket_id)
            ticket = {"id": ticket_id,
                      "status": (cells[status_column].lower()
                                 if status_column else ""),
                      "agent": (cells[agent_column]
                                if agent_column else ""),
                      "team": (cells[team_column]
                               if team_column else ""),
                      "created_at": None,
                      "resolved_at": None,
                      "reopened_at": None,
                      "escalated_at": None,
                      "last_agent_reply_at": None,
                      "escalation_count": 0,
                      "line": line_number}
            created_raw = cells[created_column]
            if not created_raw:
                findings.append(Finding(
                    ticket_id, "missing-timestamp", "error",
                    "created_at is empty, so the ticket has no "
                    "open date to measure against"))
            else:
                ticket["created_at"] = parse_timestamp(created_raw)
                if ticket["created_at"] is None:
                    findings.append(Finding(
                        ticket_id, "invalid-timestamp", "error",
                        "created_at %r is not a readable date"
                        % created_raw))
            for column, key, label in (
                    (resolved_column, "resolved_at", "resolved_at"),
                    (reopened_column, "reopened_at", "reopened_at"),
                    (escalated_column, "escalated_at", "escalated_at"),
                    (reply_column, "last_agent_reply_at",
                     "last_agent_reply_at")):
                if column is None:
                    continue
                raw = cells[column]
                if not raw:
                    continue
                parsed = parse_timestamp(raw)
                if parsed is None:
                    findings.append(Finding(
                        ticket_id, "invalid-timestamp", "error",
                        "%s %r is not a readable date"
                        % (label, raw)))
                else:
                    ticket[key] = parsed
            if count_column is not None:
                count, valid = parse_escalation_count(
                    cells[count_column])
                if not valid:
                    findings.append(Finding(
                        ticket_id, "invalid-escalation-count", "error",
                        "escalation_count %r is not a whole number, "
                        "so it was treated as 0"
                        % cells[count_column]))
                else:
                    ticket["escalation_count"] = count
            for key, label in (
                    ("created_at", "created_at"),
                    ("resolved_at", "resolved_at"),
                    ("reopened_at", "reopened_at"),
                    ("escalated_at", "escalated_at"),
                    ("last_agent_reply_at", "last_agent_reply_at")):
                value = ticket[key]
                if value is not None and value > as_of:
                    findings.append(Finding(
                        ticket_id, "future-timestamp", "error",
                        "%s %s is after the as-of date %s"
                        % (label, value.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M"))))
            tickets.append(ticket)
    return tickets, findings


def hours_between(start, end):
    """Return the hours from start to end as a float."""
    return (end - start).total_seconds() / 3600.0


def is_reopened(ticket):
    """Return True when the ticket was reopened after resolving."""
    return ticket["reopened_at"] is not None \
        or ticket["status"] in REOPENED_STATUSES


def is_escalated(ticket):
    """Return True when the ticket was escalated at least once."""
    return ticket["escalation_count"] > 0 \
        or ticket["escalated_at"] is not None


def audit(tickets, reopen_days=DEFAULT_REOPEN_DAYS,
          max_escalations=DEFAULT_MAX_ESCALATIONS,
          escalation_hours=DEFAULT_ESCALATION_HOURS):
    """Audit a parsed ticket list and return a list of findings."""
    findings = []
    for ticket in tickets:
        ticket_id = ticket["id"]
        created = ticket["created_at"]
        resolved = ticket["resolved_at"]
        reopened = ticket["reopened_at"]
        escalated = ticket["escalated_at"]
        reply = ticket["last_agent_reply_at"]
        count = ticket["escalation_count"]
        escalated_flag = is_escalated(ticket)
        reopened_flag = is_reopened(ticket)

        if ticket["status"] in RESOLVED_STATUSES and resolved is None:
            findings.append(Finding(
                ticket_id, "missing-resolved-date", "error",
                "status is %s but resolved_at is empty, so the "
                "resolution cannot be dated"
                % ticket["status"]))
        if not ticket["agent"]:
            findings.append(Finding(
                ticket_id, "missing-agent", "warning",
                "ticket has no agent assigned, so it cannot be "
                "counted in the per-agent summary"))
        if created is not None and resolved is not None \
                and resolved < created:
            findings.append(Finding(
                ticket_id, "resolved-before-created", "error",
                "resolved_at %s is before created_at %s"
                % (resolved.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M"))))
        if resolved is not None and reopened is not None \
                and reopened < resolved:
            findings.append(Finding(
                ticket_id, "reopened-before-resolved", "error",
                "reopened_at %s is before resolved_at %s"
                % (reopened.strftime("%Y-%m-%d %H:%M"),
                   resolved.strftime("%Y-%m-%d %H:%M"))))
        if created is not None and escalated is not None \
                and escalated < created:
            findings.append(Finding(
                ticket_id, "escalated-before-created", "error",
                "escalated_at %s is before created_at %s"
                % (escalated.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M"))))
        if resolved is not None and escalated is not None \
                and escalated > resolved \
                and (reopened is None or escalated < reopened):
            findings.append(Finding(
                ticket_id, "escalation-after-resolved", "warning",
                "escalated_at %s is after resolved_at %s with no "
                "reopen in between, so the escalation looks "
                "misdated" % (escalated.strftime("%Y-%m-%d %H:%M"),
                              resolved.strftime("%Y-%m-%d %H:%M"))))
        if count > 0 and escalated is None:
            findings.append(Finding(
                ticket_id, "escalation-count-mismatch", "warning",
                "escalation_count is %d but escalated_at is empty, "
                "so the first escalation cannot be dated" % count))
        if count == 0 and escalated is not None:
            findings.append(Finding(
                ticket_id, "escalation-count-mismatch", "warning",
                "escalated_at is set but escalation_count is 0, "
                "so the count and the date disagree"))

        if escalated_flag:
            display_count = count if count > 0 else 1
            findings.append(Finding(
                ticket_id, "escalated-ticket", "warning",
                "ticket was escalated %d time%s"
                % (display_count,
                   "" if display_count == 1 else "s")))
            if count >= 2:
                findings.append(Finding(
                    ticket_id, "multiple-escalations", "warning",
                    "ticket was escalated %d times"
                    % count))
            if count > max_escalations:
                findings.append(Finding(
                    ticket_id, "escalation-limit-exceeded", "error",
                    "ticket was escalated %d times, over the limit "
                    "of %d" % (count, max_escalations)))
            if created is not None and escalated is not None:
                wait = hours_between(created, escalated)
                if wait > escalation_hours:
                    findings.append(Finding(
                        ticket_id, "slow-first-escalation", "warning",
                        "first escalation came %.1f hours after the "
                        "ticket opened, over the limit of %d hours"
                        % (wait, escalation_hours)))

        if reopened_flag:
            findings.append(Finding(
                ticket_id, "reopened-ticket", "warning",
                "ticket was reopened after being resolved"))
            if resolved is not None and reopened is not None:
                gap_days = (reopened - resolved).total_seconds() \
                    / 86400.0
                if 0 <= gap_days <= reopen_days:
                    findings.append(Finding(
                        ticket_id, "quick-reopen", "warning",
                        "ticket was reopened %.1f days after being "
                        "resolved, within the %d day window"
                        % (gap_days, reopen_days)))
            if reopened is not None:
                if reply is None or reply <= reopened:
                    findings.append(Finding(
                        ticket_id, "reopened-no-reply", "error",
                        "ticket was reopened on %s and no agent has "
                        "replied since, so the customer is waiting"
                        % reopened.strftime("%Y-%m-%d %H:%M")))
    return findings


def summarize(tickets, findings):
    """Return the summary counts for a ticket list and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    reopened = sum(1 for ticket in tickets if is_reopened(ticket))
    escalated = sum(1 for ticket in tickets if is_escalated(ticket))
    waits = [hours_between(ticket["created_at"],
                           ticket["escalated_at"])
             for ticket in tickets
             if ticket["created_at"] is not None
             and ticket["escalated_at"] is not None
             and ticket["escalated_at"] >= ticket["created_at"]]
    per_agent = {}
    for ticket in tickets:
        agent = ticket["agent"] or "(unassigned)"
        row = per_agent.setdefault(agent, {
            "agent": agent, "tickets": 0, "escalated": 0,
            "reopened": 0, "no_reply": 0, "waits": []})
        row["tickets"] += 1
        if is_escalated(ticket):
            row["escalated"] += 1
        if is_reopened(ticket):
            row["reopened"] += 1
            reply = ticket["last_agent_reply_at"]
            reopened_at = ticket["reopened_at"]
            if reopened_at is not None and (reply is None
                                            or reply <= reopened_at):
                row["no_reply"] += 1
        if ticket["created_at"] is not None \
                and ticket["escalated_at"] is not None \
                and ticket["escalated_at"] >= ticket["created_at"]:
            row["waits"].append(hours_between(
                ticket["created_at"], ticket["escalated_at"]))
    agents = []
    for row in sorted(per_agent.values(),
                      key=lambda item: item["agent"]):
        agent_waits = row.pop("waits")
        row["avg_hours_to_escalation"] = (
            round(sum(agent_waits) / len(agent_waits), 1)
            if agent_waits else None)
        agents.append(row)
    per_team = {}
    for ticket in tickets:
        team = ticket["team"] or "(no team)"
        row = per_team.setdefault(team, {"team": team, "tickets": 0,
                                         "escalated": 0, "reopened": 0})
        row["tickets"] += 1
        if is_escalated(ticket):
            row["escalated"] += 1
        if is_reopened(ticket):
            row["reopened"] += 1
    teams = sorted(per_team.values(), key=lambda item: item["team"])
    total = len(tickets)
    return {"tickets": total,
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "reopened": reopened,
            "escalated": escalated,
            "escalation_rate": round(100.0 * escalated / total, 1)
            if total else 0.0,
            "avg_hours_to_first_escalation":
                round(sum(waits) / len(waits), 1) if waits else None,
            "per_agent": agents,
            "per_team": teams}


def render_text(tickets, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Tickets: %(tickets)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Reopened: %(reopened)d, escalated: %(escalated)d, "
                 "escalation rate: %(escalation_rate)s%%"
                 % summary)
    if summary["avg_hours_to_first_escalation"] is None:
        lines.append("Average hours to first escalation: none")
    else:
        lines.append("Average hours to first escalation: %.1f"
                     % summary["avg_hours_to_first_escalation"])
    lines.append("")
    lines.append("Per-agent summary:")
    lines.append("%-12s %7s %10s %9s %9s %10s"
                 % ("agent", "tickets", "escalated", "reopened",
                    "no-reply", "avg hours"))
    for row in summary["per_agent"]:
        avg = ("%.1f" % row["avg_hours_to_escalation"]
               if row["avg_hours_to_escalation"] is not None else "-")
        lines.append("%-12s %7d %10d %9d %9d %10s"
                     % (row["agent"], row["tickets"],
                        row["escalated"], row["reopened"],
                        row["no_reply"], avg))
    lines.append("")
    lines.append("Per-team summary:")
    for row in summary["per_team"]:
        lines.append("%s: %d tickets, %d escalated, %d reopened"
                     % (row["team"], row["tickets"],
                        row["escalated"], row["reopened"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All tickets clean.")
    return "\n".join(lines) + "\n"


def render_json(tickets, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="support-escalation-doctor",
        description="Audit a support ticket CSV export for "
                    "escalation and reopen problems.")
    parser.add_argument("csv_file", help="ticket CSV export to audit")
    parser.add_argument("--reopen-days", type=int,
                        default=DEFAULT_REOPEN_DAYS,
                        help="a reopen within this many days of "
                        "resolution is a quick reopen "
                        "(default: %d)" % DEFAULT_REOPEN_DAYS)
    parser.add_argument("--max-escalations", type=int,
                        default=DEFAULT_MAX_ESCALATIONS,
                        help="most escalations allowed per ticket "
                        "(default: %d)" % DEFAULT_MAX_ESCALATIONS)
    parser.add_argument("--escalation-hours", type=int,
                        default=DEFAULT_ESCALATION_HOURS,
                        help="a first escalation later than this "
                        "many hours after opening is slow "
                        "(default: %d)" % DEFAULT_ESCALATION_HOURS)
    parser.add_argument("--as-of", default=None,
                        help="date to compare timestamps against, "
                        "for example 2026-11-17 (default: now)")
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
    if args.reopen_days < 0:
        print("error: --reopen-days must be at least 0",
              file=sys.stderr)
        return 2
    if args.max_escalations < 0:
        print("error: --max-escalations must be at least 0",
              file=sys.stderr)
        return 2
    if args.escalation_hours < 0:
        print("error: --escalation-hours must be at least 0",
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
        tickets, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(tickets,
                          reopen_days=args.reopen_days,
                          max_escalations=args.max_escalations,
                          escalation_hours=args.escalation_hours))
    summary = summarize(tickets, findings)
    if args.json:
        report = render_json(tickets, findings, summary)
    else:
        report = render_text(tickets, findings, summary)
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
