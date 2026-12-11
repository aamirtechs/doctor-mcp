"""Support handoff audit CLI.

Reads a support ticket transfer log CSV export and audits
every ticket for handoff problems: tickets transferred more
than twice, tickets that bounced back to a group they already
left, tickets reopened after a handoff, tickets where the
first agent transferred before ever replying, and tickets
with no internal handoff note. It also reports low CSAT after
a transfer, and per-agent and per-group transfer rate tables,
so a support lead can see which agents and groups hand
tickets off most and where the bounces happen.

Each problem is a finding with a ticket id, a rule name, a
severity (error or warning), and a message. Errors are broken
handoffs and broken data; warnings are patterns worth
investigating. --check exits 1 when any error is found, and
--strict also fails on warnings.

CSAT scores are read on either scale: a value of 5 or below
is a 1 to 5 score, a value above 5 is a 0 to 100 score and is
divided by 20. A normalised score of 2 or below after a
transfer is a low CSAT warning.

Timestamps are parsed defensively. A bad timestamp is
reported as a finding and the row is still audited on the
fields that did parse, so one bad row never crashes the run.

Zero dependencies, Python 3.10 or newer, standard library only.

Usage:
    python3 support_handoff_doctor.py examples/handoffs.csv
    python3 support_handoff_doctor.py handoffs.csv --json --check
    python3 support_handoff_doctor.py handoffs.csv --as-of 2026-11-17
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_MAX_TRANSFERS = 2
DEFAULT_REOPEN_DAYS = 7
LOW_CSAT = 2.0
MANY_GROUPS = 3

NO_NOTE_VALUES = {"", "no", "false", "none", "n/a", "na", "-", "0"}
TRUE_VALUES = {"yes", "true", "1", "y", "t"}
FALSE_VALUES = {"no", "false", "0", "n", "f", ""}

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


def parse_name_list(text):
    """Split an agent or group list field into a list of names.

    Lists are separated by semicolons, pipes, or commas, in that
    order of preference. Empty entries are dropped. Returns an
    empty list for an empty field.
    """
    if text is None:
        return []
    text = text.strip()
    if not text:
        return []
    for separator in (";", "|", ","):
        if separator in text:
            return [part.strip() for part in text.split(separator)
                    if part.strip()]
    return [text]


def parse_transfer_count(text):
    """Parse a transfer count into an int, or None if invalid.

    Accepts whole numbers and whole-number decimals such as
    "3.0". A negative count is invalid, since a ticket cannot
    be transferred fewer than zero times.
    """
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        value = float(text)
    except ValueError:
        return None
    if value != int(value):
        return None
    return int(value)


def parse_csat(text):
    """Parse a CSAT score into a normalised 1 to 5 float, or None.

    A value of 5 or below is read as a 1 to 5 score; a value
    above 5 is read as a 0 to 100 score and divided by 20.
    Returns None for an empty string or a value outside 0 to
    100, so callers can report it instead of crashing.
    """
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if value < 0 or value > 100:
        return None
    if value > 5:
        return value / 20.0
    return value


def parse_reopened(text):
    """Parse a reopened flag into True, False, or None if invalid.

    Accepts yes/no, true/false, 1/0, and y/n/t/f. An empty
    string means not reopened. Anything else is invalid.
    """
    if text is None:
        return False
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


def bounced_groups(groups):
    """Return the groups a ticket bounced back to, in order.

    A group has bounced when it appears, then a different group
    handles the ticket, then the same group appears again. A
    group listed twice in a row is a repeat handling, not a
    bounce, so it is not reported.
    """
    bounced = []
    for group in dict.fromkeys(groups):
        positions = [index for index, item in enumerate(groups)
                     if item == group]
        for first, second in zip(positions, positions[1:]):
            if second - first > 1:
                bounced.append(group)
                break
    return bounced


def parse_csv(path, as_of):
    """Parse a support ticket transfer log CSV export.

    Returns (tickets, findings). Each ticket is a dict with the
    id, subject, parsed timestamps, transfer count, agent and
    group lists, first and last agent, reopened flag, handoff
    note, and normalised CSAT score. Rows with the wrong number
    of fields are reported as malformed-row errors and skipped,
    never a crash. A UTF-8 BOM header is handled. Extra columns
    are ignored.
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
        subject_column = find_column(header, ("subject", "title"))
        resolved_column = find_column(
            header, ("resolved_at", "resolved", "solved_at",
                     "closed_at"))
        count_column = find_column(
            header, ("transfer_count", "transfers", "handoffs"))
        agents_column = find_column(
            header, ("agents", "agent_list", "handlers"))
        groups_column = find_column(
            header, ("groups", "group_list", "teams"))
        first_agent_column = find_column(
            header, ("first_agent", "first_assignee"))
        last_agent_column = find_column(
            header, ("last_agent", "last_assignee", "current_agent"))
        first_reply_column = find_column(
            header, ("first_reply_at", "first_response_at",
                     "first_reply"))
        first_transfer_column = find_column(
            header, ("first_transfer_at", "first_transfer",
                     "transferred_at"))
        reopened_column = find_column(
            header, ("reopened", "reopened_flag", "is_reopened"))
        reopened_at_column = find_column(
            header, ("reopened_at", "reopen_date", "reopened_date"))
        note_column = find_column(
            header, ("handoff_note", "internal_note", "note",
                     "handoff_notes"))
        csat_column = find_column(
            header, ("csat", "csat_score", "satisfaction",
                     "satisfaction_score"))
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
                      "subject": (cells[subject_column]
                                  if subject_column else ""),
                      "created_at": None,
                      "resolved_at": None,
                      "transfer_count": None,
                      "agents": [],
                      "groups": [],
                      "first_agent": (cells[first_agent_column]
                                      if first_agent_column else ""),
                      "last_agent": (cells[last_agent_column]
                                     if last_agent_column else ""),
                      "first_reply_at": None,
                      "first_transfer_at": None,
                      "reopened": False,
                      "reopened_at": None,
                      "handoff_note": (cells[note_column]
                                       if note_column else ""),
                      "csat": None,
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
                    (first_reply_column, "first_reply_at",
                     "first_reply_at"),
                    (first_transfer_column, "first_transfer_at",
                     "first_transfer_at"),
                    (reopened_at_column, "reopened_at",
                     "reopened_at")):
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
            for key, label in (
                    ("created_at", "created_at"),
                    ("resolved_at", "resolved_at"),
                    ("first_reply_at", "first_reply_at"),
                    ("first_transfer_at", "first_transfer_at"),
                    ("reopened_at", "reopened_at")):
                value = ticket[key]
                if value is not None and value > as_of:
                    findings.append(Finding(
                        ticket_id, "future-timestamp", "error",
                        "%s %s is after the as-of date %s"
                        % (label, value.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M"))))
            if count_column is not None:
                raw = cells[count_column]
                if raw:
                    parsed = parse_transfer_count(raw)
                    if parsed is None or parsed < 0:
                        findings.append(Finding(
                            ticket_id, "invalid-transfer-count",
                            "error",
                            "transfer_count %r is not a whole "
                            "number of zero or more" % raw))
                    else:
                        ticket["transfer_count"] = parsed
            if agents_column is not None:
                ticket["agents"] = parse_name_list(cells[agents_column])
            if groups_column is not None:
                ticket["groups"] = parse_name_list(cells[groups_column])
            if reopened_column is not None:
                parsed = parse_reopened(cells[reopened_column])
                if parsed is None:
                    findings.append(Finding(
                        ticket_id, "invalid-reopened-flag", "error",
                        "reopened %r is not a yes or no value"
                        % cells[reopened_column]))
                else:
                    ticket["reopened"] = parsed
            if csat_column is not None:
                raw = cells[csat_column]
                if raw:
                    parsed = parse_csat(raw)
                    if parsed is None:
                        findings.append(Finding(
                            ticket_id, "invalid-csat", "error",
                            "csat %r is not a score from 0 to 5 "
                            "or 0 to 100" % raw))
                    else:
                        ticket["csat"] = parsed
            tickets.append(ticket)
    return tickets, findings


def plural(count, singular, plural_form=None):
    """Return "1 time" or "3 times" style text for a count."""
    if count == 1:
        return "1 " + singular
    return "%d %s" % (count, plural_form or singular + "s")


def days_between(start, end):
    """Return the days from start to end as a float."""
    return (end - start).total_seconds() / 86400.0


def has_handoff_note(ticket):
    """Return True when the ticket carries an internal note."""
    return ticket["handoff_note"].strip().lower() not in NO_NOTE_VALUES


def ticket_agents(ticket):
    """Return the set of agents who handled a ticket.

    Uses the agent list when it has entries; when the list is
    empty, falls back to the first and last agent fields, so a
    ticket is still attributed to someone.
    """
    if ticket["agents"]:
        return set(ticket["agents"])
    return {name for name in (ticket["first_agent"],
                              ticket["last_agent"]) if name}


def audit(tickets, max_transfers=DEFAULT_MAX_TRANSFERS,
          reopen_days=DEFAULT_REOPEN_DAYS, as_of=None):
    """Audit a parsed ticket list and return a list of findings."""
    if as_of is None:
        as_of = datetime.now(timezone.utc)
    findings = []
    for ticket in tickets:
        ticket_id = ticket["id"]
        created = ticket["created_at"]
        resolved = ticket["resolved_at"]
        first_reply = ticket["first_reply_at"]
        first_transfer = ticket["first_transfer_at"]
        reopened_at = ticket["reopened_at"]
        count = ticket["transfer_count"]
        agents = ticket["agents"]
        groups = ticket["groups"]

        if created is not None and resolved is not None \
                and resolved < created:
            findings.append(Finding(
                ticket_id, "resolved-before-created", "error",
                "resolved_at %s is before created_at %s"
                % (resolved.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M"))))
        if created is not None and first_reply is not None \
                and first_reply < created:
            findings.append(Finding(
                ticket_id, "first-reply-before-created", "error",
                "first_reply_at %s is before created_at %s"
                % (first_reply.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M"))))
        if created is not None and first_transfer is not None \
                and first_transfer < created:
            findings.append(Finding(
                ticket_id, "first-transfer-before-created", "error",
                "first_transfer_at %s is before created_at %s"
                % (first_transfer.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M"))))
        if resolved is not None and reopened_at is not None \
                and reopened_at < resolved:
            findings.append(Finding(
                ticket_id, "reopened-before-resolved", "error",
                "reopened_at %s is before resolved_at %s"
                % (reopened_at.strftime("%Y-%m-%d %H:%M"),
                   resolved.strftime("%Y-%m-%d %H:%M"))))

        if count is not None and agents:
            if count != len(agents) - 1:
                findings.append(Finding(
                    ticket_id, "transfer-count-mismatch", "error",
                    "transfer_count is %d but the agent list "
                    "has %d agents, which implies %s"
                    % (count, len(agents),
                       plural(len(agents) - 1, "transfer"))))
        if agents:
            if ticket["first_agent"] \
                    and ticket["first_agent"] != agents[0]:
                findings.append(Finding(
                    ticket_id, "agent-list-mismatch", "error",
                    "first_agent is %s but the agent list starts "
                    "with %s" % (ticket["first_agent"], agents[0])))
            elif ticket["last_agent"] \
                    and ticket["last_agent"] != agents[-1]:
                findings.append(Finding(
                    ticket_id, "agent-list-mismatch", "error",
                    "last_agent is %s but the agent list ends "
                    "with %s" % (ticket["last_agent"], agents[-1])))
        if count is not None and count >= 1 and not agents:
            findings.append(Finding(
                ticket_id, "missing-agent-list", "error",
                "ticket was transferred %s but the agent "
                "list is empty, so nobody is recorded as "
                "handling it" % plural(count, "time")))
        if count is not None and count >= 1 \
                and (not ticket["first_agent"]
                     or not ticket["last_agent"]):
            findings.append(Finding(
                ticket_id, "missing-agent", "error",
                "ticket was transferred %s but the first "
                "or last agent is missing"
                % plural(count, "time")))

        if count is not None and count > max_transfers:
            findings.append(Finding(
                ticket_id, "excessive-transfers", "error",
                "ticket was transferred %s, over the "
                "limit of %d" % (plural(count, "time"),
                                 max_transfers)))
        bounced = bounced_groups(groups)
        if bounced:
            findings.append(Finding(
                ticket_id, "group-bounce", "error",
                "ticket bounced back to %s after another group "
                "handled it, so the customer had to repeat "
                "their problem" % " and ".join(bounced)))
        if len(set(groups)) >= MANY_GROUPS:
            findings.append(Finding(
                ticket_id, "many-groups", "warning",
                "ticket passed through %d groups (%s)"
                % (len(set(groups)), ", ".join(sorted(set(groups))))))

        if ticket["reopened"] and count is not None and count >= 1:
            if resolved is not None and reopened_at is not None \
                    and reopened_at < resolved:
                pass
            elif resolved is None or reopened_at is None \
                    or days_between(resolved, reopened_at) \
                    <= reopen_days:
                findings.append(Finding(
                    ticket_id, "reopened-after-handoff", "error",
                    "ticket was reopened after being transferred "
                    "%s, so the handoff did not stick"
                    % plural(count, "time")))
            else:
                findings.append(Finding(
                    ticket_id, "reopened-late", "warning",
                    "ticket was reopened %.1f days after "
                    "resolution, outside the %d day reopen "
                    "window, so it may be a new issue rather "
                    "than a failed handoff"
                    % (days_between(resolved, reopened_at),
                       reopen_days)))

        if first_transfer is not None:
            if first_reply is None:
                findings.append(Finding(
                    ticket_id, "no-reply-before-transfer", "error",
                    "the first agent transferred the ticket at %s "
                    "without ever replying to the customer"
                    % first_transfer.strftime("%Y-%m-%d %H:%M")))
            elif first_reply > first_transfer:
                findings.append(Finding(
                    ticket_id, "no-reply-before-transfer", "error",
                    "the first agent transferred the ticket at %s "
                    "before replying at %s"
                    % (first_transfer.strftime("%Y-%m-%d %H:%M"),
                       first_reply.strftime("%Y-%m-%d %H:%M"))))

        if count is not None and count >= 1 \
                and not has_handoff_note(ticket):
            findings.append(Finding(
                ticket_id, "no-handoff-note", "warning",
                "ticket was transferred %s with no "
                "internal handoff note, so the next agent "
                "started blind" % plural(count, "time")))
        if count is not None and count >= 1 \
                and ticket["csat"] is not None \
                and ticket["csat"] <= LOW_CSAT:
            findings.append(Finding(
                ticket_id, "low-csat-after-transfer", "warning",
                "CSAT is %.1f out of 5 after %s"
                % (ticket["csat"], plural(count, "transfer"))))
    return findings


def summarize(tickets, findings, as_of,
              max_transfers=DEFAULT_MAX_TRANSFERS):
    """Return the summary counts for a ticket list and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    rule_counts = {}
    for item in findings:
        rule_counts[item.rule] = rule_counts.get(item.rule, 0) + 1
    resolved_tickets = [ticket for ticket in tickets
                        if ticket["resolved_at"] is not None]
    known = [ticket for ticket in tickets
             if ticket["transfer_count"] is not None]
    total_transfers = sum(ticket["transfer_count"] for ticket in known)
    transferred = [ticket for ticket in known
                   if ticket["transfer_count"] >= 1]
    csat_values = [ticket["csat"] for ticket in tickets
                   if ticket["csat"] is not None]
    depth_buckets = {"0": [], "1": [], "2": [], "3+": []}
    for ticket in known:
        count = ticket["transfer_count"]
        key = "3+" if count >= 3 else str(count)
        if ticket["csat"] is not None:
            depth_buckets[key].append(ticket["csat"])
    csat_by_depth = {}
    for key in ("0", "1", "2", "3+"):
        values = depth_buckets[key]
        csat_by_depth[key] = (round(sum(values) / len(values), 1)
                              if values else None)
    per_agent = {}
    for ticket in tickets:
        for agent in ticket_agents(ticket):
            row = per_agent.setdefault(agent, {
                "agent": agent, "tickets": 0, "transfers": 0,
                "known": 0, "transferred": 0, "excessive": 0})
            row["tickets"] += 1
            if ticket["transfer_count"] is None:
                continue
            row["known"] += 1
            row["transfers"] += ticket["transfer_count"]
            if ticket["transfer_count"] >= 1:
                row["transferred"] += 1
            if ticket["transfer_count"] > max_transfers:
                row["excessive"] += 1
    agents = []
    for row in sorted(per_agent.values(),
                      key=lambda item: item["agent"]):
        known_count = row.pop("known")
        agents.append({
            "agent": row["agent"],
            "tickets": row["tickets"],
            "transfers": row["transfers"],
            "avg_transfers": (round(row["transfers"] / known_count, 1)
                              if known_count else None),
            "transfer_rate_pct": (
                round(100.0 * row["transferred"] / known_count, 1)
                if known_count else None),
            "excessive": row["excessive"]})
    per_group = {}
    for ticket in tickets:
        bounced = set(bounced_groups(ticket["groups"]))
        for group in set(ticket["groups"]):
            row = per_group.setdefault(group, {
                "group": group, "tickets": 0, "transfers": 0,
                "known": 0, "transferred": 0, "excessive": 0,
                "bounces": 0})
            row["tickets"] += 1
            if group in bounced:
                row["bounces"] += 1
            if ticket["transfer_count"] is None:
                continue
            row["known"] += 1
            row["transfers"] += ticket["transfer_count"]
            if ticket["transfer_count"] >= 1:
                row["transferred"] += 1
            if ticket["transfer_count"] > max_transfers:
                row["excessive"] += 1
    groups = []
    for row in sorted(per_group.values(),
                      key=lambda item: item["group"]):
        known_count = row.pop("known")
        groups.append({
            "group": row["group"],
            "tickets": row["tickets"],
            "transfers": row["transfers"],
            "avg_transfers": (round(row["transfers"] / known_count, 1)
                              if known_count else None),
            "transfer_rate_pct": (
                round(100.0 * row["transferred"] / known_count, 1)
                if known_count else None),
            "excessive": row["excessive"],
            "bounces": row["bounces"]})
    total = len(tickets)
    return {"tickets": total,
            "resolved": len(resolved_tickets),
            "open": total - len(resolved_tickets),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "excessive_transfers": rule_counts.get(
                "excessive-transfers", 0),
            "group_bounces": rule_counts.get("group-bounce", 0),
            "reopened_after_handoff": rule_counts.get(
                "reopened-after-handoff", 0),
            "no_reply_before_transfer": rule_counts.get(
                "no-reply-before-transfer", 0),
            "no_handoff_note": rule_counts.get("no-handoff-note", 0),
            "low_csat_after_transfer": rule_counts.get(
                "low-csat-after-transfer", 0),
            "many_groups": rule_counts.get("many-groups", 0),
            "reopened_late": rule_counts.get("reopened-late", 0),
            "total_transfers": total_transfers,
            "transferred_tickets": len(transferred),
            "known_transfer_counts": len(known),
            "avg_transfers": (round(total_transfers / len(known), 1)
                              if known else None),
            "transfer_rate_pct": (
                round(100.0 * len(transferred) / len(known), 1)
                if known else None),
            "avg_csat": (round(sum(csat_values) / len(csat_values), 1)
                         if csat_values else None),
            "csat_by_depth": csat_by_depth,
            "per_agent": agents,
            "per_group": groups}


def format_csat_depth(csat_by_depth):
    """Format the CSAT by transfer depth line for text output."""
    parts = []
    for key, label in (("0", "0 transfers"), ("1", "1 transfer"),
                       ("2", "2 transfers"), ("3+", "3+ transfers")):
        value = csat_by_depth[key]
        parts.append("%s: %s" % (
            label, "%.1f" % value if value is not None else "-"))
    return ", ".join(parts)


def render_text(tickets, findings, summary, max_transfers):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Tickets: %(tickets)d, resolved: %(resolved)d, "
                 "open: %(open)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Excessive transfers (over %(limit)d): "
                 "%(excessive_transfers)d, group bounces: "
                 "%(group_bounces)d, reopened after handoff: "
                 "%(reopened_after_handoff)d, no reply before "
                 "transfer: %(no_reply_before_transfer)d"
                 % dict(summary, limit=max_transfers))
    lines.append("No handoff note: %(no_handoff_note)d, low CSAT "
                 "after transfer: %(low_csat_after_transfer)d, "
                 "many groups: %(many_groups)d, reopened late: "
                 "%(reopened_late)d" % summary)
    lines.append("Total transfers: %(total_transfers)d, average "
                 "transfers per ticket: %(avg)s, tickets "
                 "transferred: %(transferred_tickets)d of "
                 "%(known_transfer_counts)d "
                 "(%(transfer_rate_pct)s%%)"
                 % dict(summary,
                        avg=("%.1f" % summary["avg_transfers"]
                             if summary["avg_transfers"] is not None
                             else "-"),
                        transfer_rate_pct=(
                            "%.1f" % summary["transfer_rate_pct"]
                            if summary["transfer_rate_pct"] is not None
                            else "-")))
    if summary["avg_csat"] is None:
        lines.append("Average CSAT: none")
    else:
        lines.append("Average CSAT: %.1f out of 5 (%s)"
                     % (summary["avg_csat"],
                        format_csat_depth(summary["csat_by_depth"])))
    lines.append("")
    lines.append("Per-agent summary:")
    lines.append("%-12s %7s %9s %4s %6s %9s"
                 % ("agent", "tickets", "transfers", "avg",
                    "rate%", "excessive"))
    for row in summary["per_agent"]:
        avg = ("%.1f" % row["avg_transfers"]
               if row["avg_transfers"] is not None else "-")
        rate = ("%.1f" % row["transfer_rate_pct"]
                if row["transfer_rate_pct"] is not None else "-")
        lines.append("%-12s %7d %9d %4s %6s %9d"
                     % (row["agent"], row["tickets"],
                        row["transfers"], avg, rate,
                        row["excessive"]))
    lines.append("")
    lines.append("Per-group summary:")
    lines.append("%-12s %7s %9s %4s %6s %9s %7s"
                 % ("group", "tickets", "transfers", "avg",
                    "rate%", "excessive", "bounces"))
    for row in summary["per_group"]:
        avg = ("%.1f" % row["avg_transfers"]
               if row["avg_transfers"] is not None else "-")
        rate = ("%.1f" % row["transfer_rate_pct"]
                if row["transfer_rate_pct"] is not None else "-")
        lines.append("%-12s %7d %9d %4s %6s %9d %7d"
                     % (row["group"], row["tickets"],
                        row["transfers"], avg, rate,
                        row["excessive"], row["bounces"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("Handoffs are clean.")
    return "\n".join(lines) + "\n"


def render_json(tickets, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="support-handoff-doctor",
        description="Audit a support ticket transfer log CSV "
                    "for excessive transfers, group bounces, "
                    "reopens after handoff, transfers before a "
                    "first reply, and missing handoff notes.")
    parser.add_argument("csv_file", help="transfer log CSV export "
                                         "to audit")
    parser.add_argument("--max-transfers", type=int,
                        default=DEFAULT_MAX_TRANSFERS,
                        help="most transfers allowed before a ticket "
                        "is flagged as excessive "
                        "(default: %d)" % DEFAULT_MAX_TRANSFERS)
    parser.add_argument("--reopen-days", type=int,
                        default=DEFAULT_REOPEN_DAYS,
                        help="a reopen within this many days of "
                        "resolution counts as a reopen after "
                        "handoff (default: %d)" % DEFAULT_REOPEN_DAYS)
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
    if args.max_transfers < 0:
        print("error: --max-transfers must be at least 0",
              file=sys.stderr)
        return 2
    if args.reopen_days < 0:
        print("error: --reopen-days must be at least 0",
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
                          max_transfers=args.max_transfers,
                          reopen_days=args.reopen_days,
                          as_of=as_of))
    summary = summarize(tickets, findings, as_of,
                        max_transfers=args.max_transfers)
    if args.json:
        report = render_json(tickets, findings, summary)
    else:
        report = render_text(tickets, findings, summary,
                             args.max_transfers)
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
