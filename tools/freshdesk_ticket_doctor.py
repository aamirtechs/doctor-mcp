"""Freshdesk tickets audit CLI.

Reads a Freshdesk tickets CSV export (one row per
ticket: ticket id, subject, status Open or Pending
or Resolved or Closed, priority Low or Medium or
High or Urgent, type, requester email, agent, group,
created time, first response time, resolution time,
due by time, first response due by, tags, source,
resolved time, closed time, and reopened count when
present) and audits it for the tickets that quietly
rot in the queue: open tickets with no agent, open
tickets with no first response past the first
response target, urgent and high priority tickets
left open too long, tickets past their due by time
and still open, tickets resolved with no agent or
no first response, status and date contradictions
such as a resolved time before the created time or
a closed ticket with no resolved time, reopened
tickets, duplicate tickets (same requester and
normalized subject within N days), tickets whose
subject is empty or a bare placeholder, tickets
with no requester email, and bad data such as
malformed rows, invalid dates and counts, invalid
statuses and priorities, future timestamps, and
duplicate ticket ids, plus per-agent and per-group
open ticket tables, a status summary, findings by
code, and a health score.

Freshdesk reports ticket metrics inside its paid
analytics, and the sibling tools audit Zendesk
tickets, queues, and SLA reports, but no free
offline CLI audits a Freshdesk tickets export for
unassigned, unreplied, overdue, reopened, and
stuck tickets, so finding them takes a per-ticket
audit of the export. This tool does that audit
locally, with no account and no network.

Each problem is a finding with a ticket id (or row
number when the id is missing), a check code, a
severity (error or warning), and a message. Errors
are unassigned, unreplied, overdue, duplicated, or
badly recorded tickets; warnings are patterns worth
investigating. By default the run exits 1 when any
error is found; --strict also fails on warnings,
and --fail-on never makes the run report only.

A bad row is reported as a finding and the row is
still audited on the fields that did parse, so one
bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 freshdesk_ticket_doctor.py samples/sample.csv
    python3 freshdesk_ticket_doctor.py tickets.csv --json --check
    python3 freshdesk_ticket_doctor.py tickets.csv --as-of 2026-12-13 --first-response-hours 4 --stale-days 14
    cat tickets.csv | python3 freshdesk_ticket_doctor.py -
"""

import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

__version__ = "1.0.0"
VERSION = __version__

DEFAULT_FIRST_RESPONSE_HOURS = 4
DEFAULT_STALE_DAYS = 14
DEFAULT_DUP_DAYS = 7
DEFAULT_URGENT_DAYS = 1
DEFAULT_HIGH_DAYS = 3
DEFAULT_MAX_EXAMPLES = 5

VALID_STATUSES = ("open", "pending", "resolved", "closed")
UNRESOLVED_STATUSES = ("open", "pending")
RESOLVED_STATUSES = ("resolved", "closed")
VALID_PRIORITIES = ("low", "medium", "high", "urgent")

# Freshdesk API numeric codes, accepted in exports that
# carry codes instead of labels.
STATUS_CODES = {"2": "open", "3": "pending",
                "4": "resolved", "5": "closed"}
PRIORITY_CODES = {"1": "low", "2": "medium",
                  "3": "high", "4": "urgent"}

PLACEHOLDER_SUBJECTS = ("", "nosubject", "none", "na",
                        "untitled", "notitle", "test",
                        "testing")

TIMESTAMP_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%d/%m/%Y %H:%M",
    "%m/%d/%Y %H:%M",
    "%d/%m/%Y",
    "%m/%d/%Y",
    "%d %b %Y %H:%M",
    "%d %b %Y",
    "%b %d %Y %H:%M",
    "%b %d %Y",
)

# Canonical field -> accepted header spellings. Headers
# are matched case-insensitively after underscores,
# hyphens, and repeated spaces are collapsed, so
# "Ticket ID", "ticket_id", and "TICKET-ID" all match.
FIELD_HEADERS = {
    "id": ("ticket id", "id", "ticket", "ticket number",
           "ticket no", "#"),
    "subject": ("subject", "title", "ticket subject"),
    "status": ("status", "ticket status"),
    "priority": ("priority", "ticket priority"),
    "type": ("type", "ticket type"),
    "requester_email": ("requester email", "requester",
                        "email", "contact email",
                        "requester mail"),
    "agent": ("agent", "assigned to", "assignee",
              "agent name", "responder", "agent email",
              "assignee name"),
    "group": ("group", "team", "group name"),
    "created": ("created time", "created at", "created",
                "created date", "date created",
                "creation time"),
    "first_response": ("first response time",
                       "first response",
                       "first responded at",
                       "first reply time",
                       "first response at"),
    "resolution": ("resolution time", "resolution"),
    "due_by": ("due by time", "due by", "due date",
               "resolution due by", "due time"),
    "first_due": ("first response due by",
                  "first response due",
                  "first response due time",
                  "fr due by"),
    "tags": ("tags", "tag"),
    "source": ("source", "channel", "ticket source"),
    "resolved": ("resolved time", "resolved at",
                 "resolved date", "resolved"),
    "closed": ("closed time", "closed at",
               "closed date", "closed"),
    "reopened": ("reopened count", "reopen count",
                 "reopens", "times reopened",
                 "reopened", "no of reopens"),
}

TIMESTAMP_FIELDS = (
    ("created", "Created time"),
    ("due_by", "Due by time"),
    ("first_due", "First response due by"),
    ("resolved", "Resolved time"),
    ("closed", "Closed time"),
)


class Finding:
    """One audit finding for one ticket.

    ticket is the ticket id (or row number when the
    id is missing); code is the check code, for
    example "unassigned-open".
    """

    def __init__(self, ticket, code, severity, message,
                 line=None):
        self.ticket = ticket
        self.code = code
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"ticket": self.ticket, "code": self.code,
                "severity": self.severity,
                "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.code, self.ticket,
                                   self.message)


def parse_timestamp(text):
    """Parse a timestamp string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a
    trailing Z is handled), plus a few common export
    formats. A naive timestamp is read as UTC. Returns
    None for an empty string or a value that matches no
    known format, so callers can report it instead of
    crashing.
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


def parse_duration_hours(text):
    """Parse a duration into hours, or None.

    Freshdesk analytics exports sometimes carry First
    response time and Resolution time as durations
    rather than timestamps. Accepted forms: a plain
    number of hours ("2", "2.5"), clock form
    ("02:30", "02:30:00"), and unit form ("2h 30m",
    "45m", "1d 2h"). Returns None when the value is
    empty or matches none of these.
    """
    if text is None:
        return None
    cleaned = text.strip().lower()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        pass
    match = re.fullmatch(r"(\d+):(\d{1,2})(?::(\d{1,2}))?",
                         cleaned)
    if match:
        hours = int(match.group(1))
        minutes = int(match.group(2))
        seconds = int(match.group(3) or 0)
        return hours + minutes / 60.0 + seconds / 3600.0
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*(d|h|m|s)\b",
                       cleaned)
    if parts and re.fullmatch(
            r"(\d+(?:\.\d+)?\s*[dhms]\s*)+", cleaned):
        total = 0.0
        factors = {"d": 24.0, "h": 1.0, "m": 1.0 / 60.0,
                   "s": 1.0 / 3600.0}
        for value, unit in parts:
            total += float(value) * factors[unit]
        return total
    return None


def parse_count(text):
    """Parse a count field, returning (count, is_valid).

    An empty field means no count was recorded. Yes
    and true count as 1, no and false as 0, because
    some exports carry a reopened flag instead of a
    count. A value that is not a whole number, or a
    negative number, is invalid. Thousands commas are
    allowed.
    """
    if text is None:
        return None, True
    cleaned = text.strip().lower().replace(",", "")
    if not cleaned:
        return None, True
    if cleaned in ("yes", "true"):
        return 1, True
    if cleaned in ("no", "false"):
        return 0, True
    try:
        count = int(cleaned)
    except ValueError:
        return None, False
    if count < 0:
        return None, False
    return count, True


def parse_tags(text):
    """Split a tags field into a list of tags.

    Freshdesk joins tags with commas inside the quoted
    cell; other exports use semicolons. Both split.
    Empty entries are dropped.
    """
    if text is None:
        return []
    return [item.strip() for item in re.split(r"[;,]", text)
            if item.strip()]


def normalize_subject(text):
    """Normalize a subject for duplicate comparison.

    Lowercases and drops every character that is not a
    letter or digit, so "Refund request for order
    4821", "REFUND REQUEST FOR ORDER 4821!", and
    "refund-request-for-order-4821" all normalize to
    "refundrequestfororder4821".
    """
    if text is None:
        return ""
    return "".join(char for char in text.strip().lower()
                   if char.isalnum())


def is_placeholder_subject(text):
    """Return True when a subject is empty or a placeholder.

    The subject is normalized the same way as for
    duplicate comparison, so "(No Subject)", "No
    subject", "N/A", "-", and "test" all count as
    placeholders, while a real subject never does.
    """
    return normalize_subject(text) in PLACEHOLDER_SUBJECTS


def normalize_email(text):
    """Normalize a requester email for comparison."""
    if text is None:
        return ""
    return text.strip().lower()


def normalize_status(text):
    """Normalize a status value for comparison.

    Lowercases and strips whitespace, and maps the
    Freshdesk API numeric codes (2 Open, 3 Pending,
    4 Resolved, 5 Closed) to their labels.
    """
    if text is None:
        return ""
    cleaned = text.strip().lower()
    return STATUS_CODES.get(cleaned, cleaned)


def normalize_priority(text):
    """Normalize a priority value for comparison.

    Lowercases and strips whitespace, and maps the
    Freshdesk API numeric codes (1 Low, 2 Medium,
    3 High, 4 Urgent) to their labels.
    """
    if text is None:
        return ""
    cleaned = text.strip().lower()
    return PRIORITY_CODES.get(cleaned, cleaned)


def email_is_valid(email):
    """Return True when an email has a usable domain."""
    if email is None:
        return False
    cleaned = email.strip()
    if "@" not in cleaned:
        return False
    local, domain = cleaned.rsplit("@", 1)
    if not local or not domain:
        return False
    return "." in domain


def normalize_header(name):
    """Normalize a header cell for alias matching."""
    cleaned = name.strip().lower().lstrip("\ufeff")
    cleaned = cleaned.replace("_", " ").replace("-", " ")
    return " ".join(cleaned.split())


def default_opts():
    """Return the default audit options."""
    return {
        "first_response_hours": DEFAULT_FIRST_RESPONSE_HOURS,
        "stale_days": DEFAULT_STALE_DAYS,
        "dup_days": DEFAULT_DUP_DAYS,
        "urgent_days": DEFAULT_URGENT_DAYS,
        "high_days": DEFAULT_HIGH_DAYS,
        "max_examples": DEFAULT_MAX_EXAMPLES,
        "verbose": False,
    }


def parse_csv_text(text, as_of):
    """Parse CSV text and return (tickets, findings)."""
    reader = csv.reader(io.StringIO(text))
    return _parse_reader(reader, "<text>", as_of)


def parse_csv(path, as_of):
    """Parse a Freshdesk tickets CSV export.

    Returns (tickets, findings). Rows with the wrong
    number of fields are reported and skipped, never a
    crash. A UTF-8 BOM header is handled. Extra columns
    are ignored. The path "-" reads from stdin.
    """
    if path == "-":
        reader = csv.reader(sys.stdin)
        return _parse_reader(reader, "stdin", as_of)
    try:
        handle = open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    with handle:
        reader = csv.reader(handle)
        return _parse_reader(reader, path, as_of)


def _parse_reader(reader, source, as_of):
    """Parse rows from a csv reader into tickets and findings."""
    findings = []
    tickets = []
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("%s is empty, no header row found"
                         % source)
    except csv.Error as exc:
        raise ValueError("%s is not a readable CSV file: %s"
                         % (source, exc))
    normalized = [normalize_header(name) for name in header]
    columns = {}
    for field, spellings in FIELD_HEADERS.items():
        for spelling in spellings:
            if spelling in normalized:
                columns[field] = normalized.index(spelling)
                break
    if "id" not in columns:
        raise ValueError(
            "%s has no Ticket ID column (header is: %s)"
            % (source, ", ".join(
                name.strip() for name in header)))

    def cell(row, field):
        index = columns.get(field)
        if index is None:
            return ""
        return row[index].strip()

    seen_ids = set()
    for line_number, row in enumerate(reader, start=2):
        if not row or all(not value.strip() for value in row):
            continue
        if len(row) != len(header):
            findings.append(Finding(
                "row %d" % line_number, "malformed-row",
                "error",
                "row has %d fields but the header has %d, "
                "so the row was skipped"
                % (len(row), len(header)),
                line=line_number))
            continue
        raw_id = cell(row, "id")
        ticket_id = raw_id or "row %d" % line_number
        if not raw_id:
            findings.append(Finding(
                ticket_id, "empty-ticket-id", "error",
                "row has no ticket id, so the ticket is "
                "reported by its row number",
                line=line_number))
        elif raw_id in seen_ids:
            findings.append(Finding(
                ticket_id, "duplicate-ticket-id", "error",
                "ticket id appears more than once in the "
                "export, so the ticket was exported twice",
                line=line_number))
        else:
            seen_ids.add(raw_id)

        status_raw = cell(row, "status")
        status = normalize_status(status_raw)
        status_valid = True
        if "status" in columns and status not in VALID_STATUSES:
            status_valid = False
            findings.append(Finding(
                ticket_id, "invalid-status", "error",
                "status %r is not one of Open, Pending, "
                "Resolved, or Closed, so the "
                "status-dependent checks were skipped for "
                "this ticket" % status_raw,
                line=line_number))

        priority_raw = cell(row, "priority")
        priority = normalize_priority(priority_raw)
        if "priority" in columns and priority \
                and priority not in VALID_PRIORITIES:
            findings.append(Finding(
                ticket_id, "invalid-priority", "error",
                "priority %r is not one of Low, Medium, "
                "High, or Urgent" % priority_raw,
                line=line_number))

        reopened_count = None
        if "reopened" in columns:
            reopened_count, valid = parse_count(
                cell(row, "reopened"))
            if not valid:
                findings.append(Finding(
                    ticket_id, "invalid-count", "error",
                    "reopened count %r is not a valid "
                    "non-negative whole number"
                    % cell(row, "reopened"),
                    line=line_number))

        record = {
            "id": ticket_id,
            "subject": cell(row, "subject"),
            "has_subject_column": "subject" in columns,
            "status": status if status_valid else "",
            "has_status_column": "status" in columns,
            "priority": priority,
            "type": cell(row, "type"),
            "requester_email": cell(row, "requester_email"),
            "has_requester_column":
                "requester_email" in columns,
            "agent": cell(row, "agent"),
            "has_agent_column": "agent" in columns,
            "group": cell(row, "group"),
            "has_group_column": "group" in columns,
            "source": cell(row, "source"),
            "tags": parse_tags(cell(row, "tags")),
            "reopened_count": reopened_count,
            "created": None,
            "first_response": None,
            "first_response_hours": None,
            "resolution_hours": None,
            "due_by": None,
            "first_due": None,
            "resolved": None,
            "closed": None,
            "created_blank": False,
            "first_response_blank": False,
            "first_response_invalid": False,
            "resolved_blank": False,
            "closed_blank": False,
            "line": line_number,
        }

        for field, label in TIMESTAMP_FIELDS:
            if field not in columns:
                continue
            raw = cell(row, field)
            if not raw:
                if field in ("created", "resolved", "closed"):
                    record[field + "_blank"] = True
                continue
            parsed = parse_timestamp(raw)
            if parsed is None:
                findings.append(Finding(
                    ticket_id, "invalid-timestamp", "error",
                    "%s %r is not a readable date"
                    % (label, raw), line=line_number))
            else:
                record[field] = parsed
                if parsed > as_of and field in (
                        "created", "resolved", "closed"):
                    findings.append(Finding(
                        ticket_id, "future-timestamp",
                        "error",
                        "%s %s is after the as-of date %s"
                        % (label,
                           parsed.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M")),
                        line=line_number))

        # First response time is a timestamp in the ticket
        # export and a duration in some analytics exports.
        # Accept both: a duration is kept as hours and
        # turned into a moment once the created time is
        # known.
        if "first_response" in columns:
            raw = cell(row, "first_response")
            if not raw:
                record["first_response_blank"] = True
            else:
                parsed = parse_timestamp(raw)
                if parsed is not None:
                    record["first_response"] = parsed
                    if parsed > as_of:
                        findings.append(Finding(
                            ticket_id, "future-timestamp",
                            "error",
                            "First response time %s is after "
                            "the as-of date %s"
                            % (parsed.strftime(
                                "%Y-%m-%d %H:%M"),
                               as_of.strftime(
                                   "%Y-%m-%d %H:%M")),
                            line=line_number))
                else:
                    hours = parse_duration_hours(raw)
                    if hours is None or hours < 0:
                        record["first_response_invalid"] = True
                        findings.append(Finding(
                            ticket_id, "invalid-timestamp",
                            "error",
                            "First response time %r is not a "
                            "readable date or duration" % raw,
                            line=line_number))
                    else:
                        record["first_response_hours"] = hours
                        if record["created"] is not None:
                            record["first_response"] = (
                                record["created"]
                                + timedelta(hours=hours))

        # Resolution time is a duration in Freshdesk
        # analytics; a timestamp value is read as the
        # resolved moment when no Resolved time column
        # supplied one.
        if "resolution" in columns:
            raw = cell(row, "resolution")
            if raw:
                parsed = parse_timestamp(raw)
                if parsed is not None and "-" in raw:
                    if record["resolved"] is None:
                        record["resolved"] = parsed
                        record["resolved_blank"] = False
                else:
                    hours = parse_duration_hours(raw)
                    if hours is None or hours < 0:
                        findings.append(Finding(
                            ticket_id, "invalid-duration",
                            "warning",
                            "Resolution time %r is not a "
                            "readable duration" % raw,
                            line=line_number))
                    else:
                        record["resolution_hours"] = hours

        tickets.append(record)
    return tickets, findings


def first_response_delay_hours(ticket):
    """Return hours from creation to first response, or None."""
    if ticket["first_response_hours"] is not None:
        return ticket["first_response_hours"]
    if ticket["first_response"] is not None \
            and ticket["created"] is not None:
        delta = ticket["first_response"] - ticket["created"]
        return delta.total_seconds() / 3600.0
    return None


def target_text(hours):
    """Format a target duration as an adjective, e.g. 4-hour."""
    if hours < 1:
        minutes = int(round(hours * 60))
        return "%d-minute" % minutes
    if float(hours).is_integer():
        return "%d-hour" % int(hours)
    return "%g-hour" % hours


def format_hours(hours):
    """Format a duration in hours for a message."""
    minutes = int(round(hours * 60))
    whole, mins = divmod(minutes, 60)
    hour_word = "hour" if whole == 1 else "hours"
    minute_word = "minute" if mins == 1 else "minutes"
    if mins and whole:
        return "%d %s %d %s" % (whole, hour_word, mins,
                                minute_word)
    if mins:
        return "%d %s" % (mins, minute_word)
    return "%d %s" % (whole, hour_word)


def audit(tickets, as_of, opts=None):
    """Audit parsed tickets and return findings."""
    if opts is None:
        opts = default_opts()
    first_hours = opts["first_response_hours"]
    stale_days = opts["stale_days"]
    dup_days = opts["dup_days"]
    urgent_days = opts["urgent_days"]
    high_days = opts["high_days"]
    findings = []

    def add(ticket, code, severity, message):
        findings.append(Finding(ticket["id"], code, severity,
                                message, line=ticket["line"]))

    for ticket in tickets:
        status = ticket["status"]
        unresolved = status in UNRESOLVED_STATUSES
        resolved = status in RESOLVED_STATUSES
        created = ticket["created"]
        age_days = None
        if created is not None:
            age_days = (as_of - created).total_seconds() / 86400.0

        if unresolved and ticket["has_agent_column"] \
                and not ticket["agent"]:
            add(ticket, "unassigned-open", "error",
                "ticket is %s with no agent, so no one "
                "owns it" % status)

        # No first response past the target. Only
        # unresolved tickets fire here; a resolved ticket
        # with no first response is reported once, by
        # resolved-no-first-response. A first response
        # value that is present but unreadable never
        # fires, because the invalid-timestamp error
        # already flags it.
        if unresolved and ticket["first_response_blank"] \
                and not ticket["first_response_invalid"] \
                and created is not None \
                and (as_of - created).total_seconds() \
                > first_hours * 3600:
            add(ticket, "no-first-response", "error",
                "ticket has no first response, so it is "
                "past the %s first response target"
                % target_text(first_hours))

        delay = first_response_delay_hours(ticket)
        if delay is not None and delay > first_hours:
            add(ticket, "late-first-response", "warning",
                "first response came %s after creation, "
                "past the %s first response target"
                % (format_hours(delay),
                   target_text(first_hours)))

        if unresolved and ticket["first_due"] is not None \
                and ticket["first_response_blank"] \
                and ticket["first_due"] < as_of:
            add(ticket, "first-response-overdue", "error",
                "first response was due by %s and the "
                "ticket still has no first response"
                % ticket["first_due"].strftime(
                    "%Y-%m-%d %H:%M"))

        if unresolved and ticket["due_by"] is not None \
                and ticket["due_by"] < as_of:
            add(ticket, "overdue-open", "error",
                "ticket was due by %s and is still %s"
                % (ticket["due_by"].strftime(
                    "%Y-%m-%d %H:%M"), status))

        if unresolved and ticket["priority"] == "urgent" \
                and age_days is not None \
                and age_days > urgent_days:
            add(ticket, "urgent-open-too-long", "error",
                "urgent ticket has been %s for %.1f days, "
                "more than the %d day urgent limit"
                % (status, age_days, urgent_days))
        elif unresolved and ticket["priority"] == "high" \
                and age_days is not None \
                and age_days > high_days:
            add(ticket, "high-priority-stale", "warning",
                "high priority ticket has been %s for "
                "%.1f days, more than the %d day high "
                "priority limit"
                % (status, age_days, high_days))

        if unresolved and age_days is not None \
                and age_days > stale_days:
            add(ticket, "stale-open", "warning",
                "ticket has been %s since %s, more than "
                "%d days before the audit date"
                % (status,
                   created.strftime("%Y-%m-%d"), stale_days))

        if resolved and ticket["has_agent_column"] \
                and not ticket["agent"]:
            add(ticket, "resolved-no-agent", "error",
                "ticket is %s with no agent, so no one "
                "owned the fix" % status)
        if resolved and ticket["first_response_blank"]:
            add(ticket, "resolved-no-first-response",
                "error",
                "ticket is %s with no first response, so "
                "it was closed without anyone replying to "
                "the requester" % status)

        # Status and date contradictions.
        if created is not None:
            for field, label in (
                    ("first_response", "first response time"),
                    ("resolved", "resolved time"),
                    ("closed", "closed time")):
                moment = ticket[field]
                if moment is not None and moment < created:
                    add(ticket, "date-contradiction",
                        "error",
                        "%s %s is before the created time "
                        "%s"
                        % (label,
                           moment.strftime("%Y-%m-%d %H:%M"),
                           created.strftime(
                               "%Y-%m-%d %H:%M")))
        if ticket["resolved"] is not None \
                and ticket["closed"] is not None \
                and ticket["closed"] < ticket["resolved"]:
            add(ticket, "date-contradiction", "error",
                "closed time %s is before the resolved "
                "time %s"
                % (ticket["closed"].strftime(
                    "%Y-%m-%d %H:%M"),
                   ticket["resolved"].strftime(
                       "%Y-%m-%d %H:%M")))

        if resolved and ticket["resolved_blank"] \
                and ticket["resolved"] is None:
            add(ticket, "missing-resolved-time", "warning",
                "ticket is %s but has no resolved time, "
                "so its resolution time cannot be "
                "measured" % status)
        if status == "closed" and ticket["closed_blank"]:
            add(ticket, "missing-closed-time", "warning",
                "ticket is closed but has no closed time, "
                "so its close time cannot be measured")
        if status == "resolved" \
                and ticket["resolved"] is not None \
                and (as_of - ticket["resolved"]).days \
                > stale_days:
            add(ticket, "resolved-not-closed", "warning",
                "ticket was resolved %s, more than %d days "
                "before the audit date, and was never "
                "closed"
                % (ticket["resolved"].strftime("%Y-%m-%d"),
                   stale_days))

        # Reopened: a reopened count above zero, or a
        # resolved time on a ticket that is open again.
        # One warning per ticket, naming both signals
        # when both are present.
        reopened_count = ticket["reopened_count"]
        if unresolved and (
                (reopened_count is not None
                 and reopened_count > 0)
                or ticket["resolved"] is not None):
            details = []
            if reopened_count:
                details.append("reopened count is %d"
                               % reopened_count)
            if ticket["resolved"] is not None:
                details.append(
                    "it carries a resolved time of %s but "
                    "is %s again"
                    % (ticket["resolved"].strftime(
                        "%Y-%m-%d"), status))
            add(ticket, "reopened-ticket", "warning",
                "ticket was reopened after being resolved "
                "(%s), so the first fix did not hold"
                % "; ".join(details))

        if ticket["resolution_hours"] is not None \
                and created is not None \
                and ticket["resolved"] is not None:
            actual = (ticket["resolved"]
                      - created).total_seconds() / 3600.0
            stated = ticket["resolution_hours"]
            if actual >= 0 and abs(actual - stated) > max(
                    1.0, 0.5 * actual):
                add(ticket, "resolution-time-mismatch",
                    "warning",
                    "resolution time says %s but created "
                    "to resolved spans %s"
                    % (format_hours(stated),
                       format_hours(actual)))

        if unresolved and ticket["has_group_column"] \
                and not ticket["group"]:
            add(ticket, "no-group", "warning",
                "ticket is %s with no group, so it sits "
                "outside every team queue" % status)

        if ticket["has_requester_column"]:
            if not ticket["requester_email"]:
                add(ticket, "no-requester-email", "error",
                    "ticket has no requester email, so no "
                    "one can be contacted about it")
            elif not email_is_valid(ticket["requester_email"]):
                add(ticket, "invalid-requester-email",
                    "error",
                    "requester email %r has no usable "
                    "domain, so it cannot receive a reply"
                    % ticket["requester_email"])

        if ticket["has_subject_column"] \
                and is_placeholder_subject(ticket["subject"]):
            if not ticket["subject"].strip():
                detail = "ticket has an empty subject"
            else:
                detail = ("ticket subject %r is a bare "
                          "placeholder" % ticket["subject"])
            add(ticket, "empty-subject", "error",
                "%s, so the ticket cannot be searched or "
                "triaged by subject" % detail)

    # Duplicate tickets: same requester and normalized
    # subject within --dup-days, compared against the
    # previous ticket in the group in created order.
    by_requester_subject = {}
    for ticket in tickets:
        email = normalize_email(ticket["requester_email"])
        subject = normalize_subject(ticket["subject"])
        if not email or not subject:
            continue
        if ticket["created"] is None:
            continue
        key = (email, subject)
        by_requester_subject.setdefault(key, []).append(ticket)
    for key in sorted(by_requester_subject):
        group = sorted(by_requester_subject[key],
                       key=lambda item: item["created"])
        for previous, ticket in zip(group, group[1:]):
            gap = (ticket["created"]
                   - previous["created"]).days
            if gap > dup_days:
                continue
            findings.append(Finding(
                ticket["id"], "duplicate-ticket", "error",
                "ticket duplicates ticket %s: same "
                "requester (%s) and same subject %r "
                "within %d days, so the requester filed "
                "the same request twice"
                % (previous["id"], key[0],
                   ticket["subject"], dup_days),
                line=ticket["line"]))
    return findings


def risk_level(score):
    """Return the risk level for a per-ticket risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def summarize(tickets, findings):
    """Return the summary counts for tickets and findings."""
    errors = [item for item in findings
              if item.severity == "error"]
    warnings = [item for item in findings
                if item.severity == "warning"]
    by_line = defaultdict(lambda: [0, 0])
    for item in findings:
        if item.line is None:
            continue
        if item.severity == "error":
            by_line[item.line][0] += 1
        else:
            by_line[item.line][1] += 1

    per_ticket = []
    for ticket in tickets:
        ticket_errors, ticket_warnings = by_line[ticket["line"]]
        score = 10 * ticket_errors + 3 * ticket_warnings
        per_ticket.append({
            "ticket": ticket["id"],
            "subject": ticket["subject"],
            "status": ticket["status"] or "unknown",
            "priority": ticket["priority"] or "-",
            "agent": ticket["agent"] or "(unassigned)",
            "group": ticket["group"] or "(no group)",
            "errors": ticket_errors,
            "warnings": ticket_warnings,
            "score": score,
            "risk": risk_level(score),
        })
    per_ticket.sort(key=lambda entry: (-entry["score"],
                                       entry["ticket"]))

    status_counts = Counter(
        ticket["status"] or "unknown" for ticket in tickets)
    priority_counts = Counter(
        ticket["priority"] or "unknown" for ticket in tickets)
    open_tickets = [ticket for ticket in tickets
                    if ticket["status"] in UNRESOLVED_STATUSES]

    def open_table(field, blank_label):
        table = {}
        for ticket in open_tickets:
            name = ticket[field] or blank_label
            entry = table.setdefault(
                name, {field: name, "open": 0,
                       "errors": 0, "warnings": 0})
            entry["open"] += 1
            entry["errors"] += by_line[ticket["line"]][0]
            entry["warnings"] += by_line[ticket["line"]][1]
        return sorted(table.values(),
                      key=lambda entry: (-entry["open"],
                                         entry[field]))

    per_agent = open_table("agent", "(unassigned)")
    per_group = open_table("group", "(no group)")
    known_reopens = [ticket["reopened_count"]
                     for ticket in tickets
                     if ticket["reopened_count"] is not None]
    denom = max(len(tickets), 1)
    health = max(
        0, 100 - (100 * len(errors)
                  + 20 * len(warnings)) // denom)
    by_code = Counter(item.code for item in findings)
    return {
        "tickets": len(tickets),
        "findings": len(findings),
        "errors": len(errors),
        "warnings": len(warnings),
        "health_score": health,
        "open_tickets": len(open_tickets),
        "status_counts": {
            status: status_counts.get(status, 0)
            for status in VALID_STATUSES + ("unknown",)},
        "priority_counts": dict(
            [(priority, priority_counts.get(priority, 0))
             for priority in VALID_PRIORITIES]
            + [("unknown", len(tickets) - sum(
                priority_counts.get(priority, 0)
                for priority in VALID_PRIORITIES))]),
        "total_reopens": sum(known_reopens),
        "findings_by_code": dict(by_code.most_common()),
        "per_ticket": per_ticket,
        "per_agent": per_agent,
        "per_group": per_group,
        "busiest_agent": per_agent[0] if per_agent else None,
        "busiest_group": per_group[0] if per_group else None,
    }


def render_text(summary, findings, opts, as_of):
    """Render the text report."""
    lines = []
    lines.append("freshdesk-ticket-doctor %s" % VERSION)
    lines.append("Tickets: %d  Open or pending: %d"
                 % (summary["tickets"],
                    summary["open_tickets"]))
    lines.append(
        "Audit date: %s  First response target: %s  "
        "Stale limit: %d days  Duplicate window: %d days"
        % (as_of.strftime("%Y-%m-%d %H:%M"),
           format_hours(opts["first_response_hours"]),
           opts["stale_days"], opts["dup_days"]))
    lines.append("Health score: %d/100"
                 % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    busiest_group = summary["busiest_group"]
    busiest_group_line = None
    if busiest_group is not None and busiest_group["open"] > 0:
        count = busiest_group["open"]
        word = "ticket" if count == 1 else "tickets"
        busiest_group_line = ("Busiest group: %s with %d open %s"
                              % (busiest_group["group"], count, word))
        lines.append(busiest_group_line)
    lines.append("")
    lines.append("Status summary:")
    for status in VALID_STATUSES + ("unknown",):
        lines.append("  %-10s %d"
                     % (status,
                        summary["status_counts"][status]))
    lines.append("Priority summary:")
    for priority in VALID_PRIORITIES + ("unknown",):
        lines.append("  %-10s %d"
                     % (priority,
                        summary["priority_counts"][priority]))
    lines.append("Total reopens across tickets: %d"
                 % summary["total_reopens"])
    lines.append("")
    lines.append("Open tickets per agent:")
    lines.append("%-16s %5s %6s %8s"
                 % ("agent", "open", "errors", "warnings"))
    for entry in summary["per_agent"]:
        lines.append("%-16s %5d %6d %8d"
                     % (entry["agent"][:16], entry["open"],
                        entry["errors"], entry["warnings"]))
    lines.append("")
    lines.append("Open tickets per group:")
    lines.append("%-16s %5s %6s %8s"
                 % ("group", "open", "errors", "warnings"))
    for entry in summary["per_group"]:
        lines.append("%-16s %5d %6d %8d"
                     % (entry["group"][:16], entry["open"],
                        entry["errors"], entry["warnings"]))
    busiest_agent = summary["busiest_agent"]
    if busiest_agent is not None:
        count = busiest_agent["open"]
        word = "ticket" if count == 1 else "tickets"
        lines.append("Most loaded agent: %s with %d open %s"
                     % (busiest_agent["agent"], count, word))
    if busiest_group_line is not None:
        lines.append(busiest_group_line)
    lines.append("")
    lines.append("Per-ticket health table (riskiest first):")
    lines.append("%-8s %-24s %-9s %-8s %-14s %6s %8s %5s %-6s"
                 % ("ticket", "subject", "status", "priority",
                    "agent", "errors", "warnings", "score",
                    "risk"))
    for entry in summary["per_ticket"]:
        lines.append(
            "%-8s %-24s %-9s %-8s %-14s %6d %8d %5d %-6s"
            % (entry["ticket"], entry["subject"][:24],
               entry["status"], entry["priority"],
               entry["agent"][:14], entry["errors"],
               entry["warnings"], entry["score"],
               entry["risk"]))
    if findings:
        lines.append("")
        lines.append("Findings by code:")
        for code, count in summary["findings_by_code"].items():
            lines.append("  %s x%d" % (code, count))
        lines.append("")
        lines.append("Findings:")
        grouped = defaultdict(list)
        for item in findings:
            grouped[(item.severity, item.code)].append(item)
        for (severity, code), group in sorted(
                grouped.items(),
                key=lambda kv: (
                    0 if kv[0][0] == "error" else 1,
                    -len(kv[1]), kv[0][1])):
            lines.append("[%s] %s x%d"
                         % (severity.upper(), code, len(group)))
            if opts["verbose"]:
                shown = group
            else:
                shown = group[:opts["max_examples"]]
            for item in shown:
                lines.append("  %s: %s"
                             % (item.ticket, item.message))
            if len(group) > len(shown):
                lines.append(
                    "  ... and %d more (use --verbose)"
                    % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. This export is clean.")
    return "\n".join(lines) + "\n"


def render_json(summary, findings, as_of):
    """Render the JSON report."""
    report = {
        "tool": "freshdesk-ticket-doctor",
        "version": VERSION,
        "as_of": as_of.strftime("%Y-%m-%dT%H:%M:%S"),
        "summary": summary,
        "findings": [item.as_dict() for item in findings],
    }
    return json.dumps(report, indent=2) + "\n"


def parse_as_of(text):
    """Parse an --as-of date into an aware datetime, or None."""
    if text is None:
        return datetime.now(timezone.utc)
    return parse_timestamp(text)


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="freshdesk-ticket-doctor",
        description="Audit a Freshdesk tickets CSV export "
                    "for unassigned, unreplied, overdue, "
                    "reopened, and stuck tickets.")
    parser.add_argument("csv_file",
                        help="Freshdesk tickets CSV to audit, "
                        "or - to read from stdin")
    parser.add_argument(
        "--first-response-hours", type=float,
        default=DEFAULT_FIRST_RESPONSE_HOURS,
        help="an open ticket with no first response more "
        "than this many hours after creation is late "
        "(default: 4)")
    parser.add_argument(
        "--stale-days", type=int, default=DEFAULT_STALE_DAYS,
        help="an open or pending ticket older than this "
        "many days is stale, and a resolved ticket not "
        "closed after this many days is stale "
        "(default: 14)")
    parser.add_argument(
        "--dup-days", type=int, default=DEFAULT_DUP_DAYS,
        help="two tickets from the same requester with "
        "the same subject within this many days are "
        "duplicates (default: 7)")
    parser.add_argument(
        "--urgent-days", type=int,
        default=DEFAULT_URGENT_DAYS,
        help="an urgent ticket open more than this many "
        "days is an error (default: 1)")
    parser.add_argument(
        "--high-days", type=int, default=DEFAULT_HIGH_DAYS,
        help="a high priority ticket open more than this "
        "many days is a warning (default: 3)")
    parser.add_argument(
        "--as-of", default=None,
        help="date to compare created, due, and reply "
        "dates against, for example 2026-12-13 "
        "(default: now)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument(
        "--strict", action="store_true",
        help="also exit 1 on warnings")
    parser.add_argument(
        "--fail-on", choices=["error", "warning", "never"],
        default="error",
        help="severity that makes the run exit 1 "
        "(default: error; never is report only)")
    parser.add_argument(
        "--verbose", action="store_true",
        help="show every finding, not just examples")
    parser.add_argument(
        "--max-examples", type=int,
        default=DEFAULT_MAX_EXAMPLES,
        help="findings shown per code in the text report "
        "(default: 5)")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--version", action="version",
                        version="freshdesk-ticket-doctor "
                        + VERSION)
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    for name, value in (
            ("--first-response-hours",
             args.first_response_hours),
            ("--stale-days", args.stale_days),
            ("--dup-days", args.dup_days),
            ("--urgent-days", args.urgent_days),
            ("--high-days", args.high_days),
            ("--max-examples", args.max_examples)):
        if value < 0:
            print("error: %s must be at least 0" % name,
                  file=sys.stderr)
            return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    opts = default_opts()
    opts.update({
        "first_response_hours": args.first_response_hours,
        "stale_days": args.stale_days,
        "dup_days": args.dup_days,
        "urgent_days": args.urgent_days,
        "high_days": args.high_days,
        "max_examples": args.max_examples,
        "verbose": args.verbose,
    })
    try:
        tickets, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(tickets, as_of, opts))
    summary = summarize(tickets, findings)
    if args.json:
        report = render_json(summary, findings, as_of)
    else:
        report = render_text(summary, findings, opts, as_of)
    if args.out is not None:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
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
