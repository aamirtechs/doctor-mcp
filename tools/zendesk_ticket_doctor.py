"""Zendesk tickets audit CLI.

Reads a Zendesk tickets CSV export (one row per
ticket: ticket id, subject, status new or open or
pending or on-hold or solved or closed, priority,
requester email, assignee, group, created date,
first public reply date, solved date, closed date,
reopen count, last agent reply date, last requester
reply date, comment count, tags) and audits it for
the tickets that quietly rot in the queue: tickets
with no assignee, tickets with no first public reply
past the first-reply target, tickets solved with no
agent reply at all, tickets reopened after being
solved, tickets stuck in pending past N days,
tickets solved but not closed past N days, tickets
open past N days with no agent reply since
creation, tickets with no requester email,
duplicate tickets (same requester and normalized
subject within N days), tickets whose subject is
empty or a bare placeholder, and bad data such as
malformed rows, invalid dates and counts, invalid
statuses and priorities, and duplicate ticket ids,
plus per-assignee and per-group open-ticket tables
and a status summary.

Zendesk says more than 80,000 companies use it,
and BuiltWith counts 284,793 live websites running
Zendesk. First reply time is one of the three core
KPIs in the Zendesk Benchmark, and a July 2026
triage analysis of a real 1,847-ticket queue found
34 percent breached first-response SLA, 22 percent
breached resolution SLA, a median first response of
6.4 hours against a 4-hour target, and one in six
tickets bounced to another team with no owner.
Zendesk Explore reports ticket metrics inside the
paid dashboard, and the sibling tools audit SLA
policies, queue health, users, groups, views,
fields, rules, and organizations, but no free
offline CLI audits a tickets export for
unassigned, unreplied, reopened, and stuck
tickets, so finding them takes a per-ticket audit
of the export.

Each problem is a finding with a ticket id (or row
number when the id is missing), a check name, a
severity (error or warning), and a message. Errors
are unassigned, unreplied, reopened, duplicated,
or badly recorded tickets; warnings are patterns
worth investigating. --check exits 1 when any
error is found, and --strict also fails on
warnings.

A bad row is reported as a finding and the row is
still audited on the fields that did parse, so one
bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 zendesk_ticket_doctor.py examples/sample.csv
    python3 zendesk_ticket_doctor.py tickets.csv --json --check
    python3 zendesk_ticket_doctor.py tickets.csv --as-of 2026-12-06 --first-reply-hours 4 --pending-days 7
    cat tickets.csv | python3 zendesk_ticket_doctor.py -
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_FIRST_REPLY_HOURS = 4
DEFAULT_PENDING_DAYS = 7
DEFAULT_STALE_DAYS = 30
DEFAULT_DUP_DAYS = 7

VALID_STATUSES = ("new", "open", "pending", "on-hold",
                  "solved", "closed")
UNRESOLVED_STATUSES = ("new", "open", "pending", "on-hold")
VALID_PRIORITIES = ("low", "normal", "high", "urgent")

PLACEHOLDER_SUBJECTS = ("", "nosubject", "none", "na",
                        "untitled", "notitle")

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
    """One audit finding for one ticket.

    ticket is the ticket id (or row number when the
    id is missing, or "tickets" for export-wide
    checks); check is the check name, for example
    "no-assignee".
    """

    def __init__(self, ticket, check, severity, message,
                 line=None):
        self.ticket = ticket
        self.check = check
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"ticket": self.ticket, "check": self.check,
                "severity": self.severity,
                "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.check, self.ticket,
                                   self.message)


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


def parse_count(text):
    """Parse a count field, returning (count, is_valid).

    An empty field means no count was recorded. A value that
    is not a whole number, or a negative number, is invalid.
    Thousands commas are allowed.
    """
    if text is None:
        return None, True
    text = text.strip().replace(",", "")
    if not text:
        return None, True
    try:
        count = int(text)
    except ValueError:
        return None, False
    if count < 0:
        return None, False
    return count, True


def parse_semicolon_list(text):
    """Split a semicolon-separated field into a list of items.

    Empty entries are dropped, and each item is stripped.
    """
    if text is None:
        return []
    return [item.strip() for item in text.split(";")
            if item.strip()]


def normalize_subject(text):
    """Normalize a subject for duplicate comparison.

    Lowercases and drops every character that is not a
    letter or digit, so "Refund request for order 4821",
    "REFUND REQUEST FOR ORDER 4821!", and
    "refund-request-for-order-4821" all normalize to
    "refundrequestfororder4821".
    """
    if text is None:
        return ""
    return "".join(char for char in text.strip().lower()
                   if char.isalnum())


def is_placeholder_subject(text):
    """Return True when a subject is empty or a bare placeholder.

    The subject is normalized the same way as for
    duplicate comparison, so "(No Subject)", "No
    subject", "N/A", and "-" all count as placeholders,
    while a real subject never does.
    """
    return normalize_subject(text) in PLACEHOLDER_SUBJECTS


def normalize_email(text):
    """Normalize a requester email for duplicate comparison.

    Lowercases and strips whitespace. Returns "" for an
    empty value.
    """
    if text is None:
        return ""
    return text.strip().lower()


def normalize_status(text):
    """Normalize a status value for comparison.

    Lowercases, strips whitespace, and turns spaces and
    underscores into hyphens, so "On Hold", "on_hold",
    and "on-hold" all normalize to "on-hold".
    """
    if text is None:
        return ""
    cleaned = text.strip().lower()
    cleaned = cleaned.replace("_", "-").replace(" ", "-")
    while "--" in cleaned:
        cleaned = cleaned.replace("--", "-")
    return cleaned


def email_is_valid(email):
    """Return True when an email has a usable domain.

    Returns False when the email has no "@", or when the
    local part or the domain part is empty.
    """
    if email is None:
        return False
    cleaned = email.strip()
    if "@" not in cleaned:
        return False
    local, domain = cleaned.rsplit("@", 1)
    if not local or not domain:
        return False
    return True


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def parse_csv_text(text, as_of):
    """Parse CSV text and return (tickets, findings)."""
    import io
    reader = csv.reader(io.StringIO(text))
    return _parse_reader(reader, "<text>", as_of)


def parse_csv(path, as_of):
    """Parse a Zendesk tickets CSV export.

    Returns (tickets, findings). Each ticket is a dict
    with the id, subject, status, priority, requester
    email, assignee, group, created, first public
    reply, solved, closed, last agent reply, and last
    requester reply dates, the reopen count, and the
    comment count. Rows with the wrong number of fields
    are reported and skipped, never a crash. A UTF-8
    BOM header is handled. Extra columns are ignored.
    The path "-" reads from stdin.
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
        raise ValueError("%s is empty, no header row found" % source)
    except csv.Error as exc:
        raise ValueError("%s is not a readable CSV file: %s"
                         % (source, exc))
    header = [name.strip() for name in header]
    if header:
        header[0] = header[0].lstrip("\ufeff")
    id_column = find_column(header, ("ticket_id", "ticket",
                                     "id"))
    if id_column is None:
        raise ValueError(
            "%s has no ticket_id column (header is: %s)"
            % (source, ", ".join(header)))
    subject_column = find_column(header, ("subject", "title"))
    status_column = find_column(header, ("status",))
    priority_column = find_column(header, ("priority",))
    requester_column = find_column(
        header, ("requester_email", "requester", "requester_id",
                 "email"))
    assignee_column = find_column(
        header, ("assignee", "assignee_name", "agent",
                 "assignee_email"))
    group_column = find_column(header, ("group",))
    created_column = find_column(
        header, ("created_at", "created", "created_date"))
    first_reply_column = find_column(
        header, ("first_public_reply_at",
                 "first_public_reply_date", "first_reply_at",
                 "first_reply_date", "first_reply"))
    solved_column = find_column(
        header, ("solved_at", "solved", "solved_date"))
    closed_column = find_column(
        header, ("closed_at", "closed", "closed_date"))
    reopen_column = find_column(
        header, ("reopen_count", "reopens", "reopened_count",
                 "reopen"))
    last_agent_column = find_column(
        header, ("last_agent_reply_at",
                 "last_agent_reply_date", "last_agent_reply"))
    last_requester_column = find_column(
        header, ("last_requester_reply_at",
                 "last_requester_reply_date",
                 "last_requester_reply"))
    comment_column = find_column(
        header, ("comment_count", "comments", "comment_total"))
    tags_column = find_column(header, ("tags", "tag"))
    seen_ids = set()
    for line_number, row in enumerate(reader, start=2):
        if not row or all(not cell.strip() for cell in row):
            continue
        if len(row) != len(header):
            findings.append(Finding(
                "row %d" % line_number, "malformed-row", "error",
                "row has %d fields but the header has %d, "
                "so the row was skipped" % (len(row), len(header)),
                line=line_number))
            continue
        cells = dict(zip(header, (cell.strip() for cell in row)))
        raw_id = cells[id_column]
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
        status_raw = (cells[status_column]
                      if status_column else "")
        status = normalize_status(status_raw)
        status_valid = True
        if status_column is not None and status not in VALID_STATUSES:
            status_valid = False
            findings.append(Finding(
                ticket_id, "invalid-status", "error",
                "status %r is not one of new, open, pending, "
                "on-hold, solved, or closed, so the "
                "status-dependent checks were skipped for "
                "this ticket" % status_raw,
                line=line_number))
        priority_raw = (cells[priority_column]
                        if priority_column else "")
        priority = priority_raw.strip().lower()
        if priority_column is not None and priority \
                and priority not in VALID_PRIORITIES:
            findings.append(Finding(
                ticket_id, "invalid-priority", "error",
                "priority %r is not one of low, normal, "
                "high, or urgent" % priority_raw,
                line=line_number))
        reopen_count = None
        if reopen_column is not None:
            reopen_count, valid = parse_count(
                cells[reopen_column])
            if not valid:
                findings.append(Finding(
                    ticket_id, "invalid-count", "error",
                    "reopen_count %r is not a valid "
                    "non-negative whole number"
                    % cells[reopen_column],
                    line=line_number))
        comment_count = None
        if comment_column is not None:
            comment_count, valid = parse_count(
                cells[comment_column])
            if not valid:
                findings.append(Finding(
                    ticket_id, "invalid-count", "error",
                    "comment_count %r is not a valid "
                    "non-negative whole number"
                    % cells[comment_column],
                    line=line_number))
        record = {"id": ticket_id,
                  "subject": (cells[subject_column]
                              if subject_column else ""),
                  "has_subject_column": subject_column is not None,
                  "status": status if status_valid else "",
                  "has_status_column": status_column is not None,
                  "priority": priority,
                  "requester_email": (cells[requester_column]
                                      if requester_column else ""),
                  "has_requester_column":
                      requester_column is not None,
                  "assignee": (cells[assignee_column]
                               if assignee_column else ""),
                  "group": (cells[group_column]
                            if group_column else ""),
                  "reopen_count": reopen_count,
                  "comment_count": comment_count,
                  "tags": parse_semicolon_list(
                      cells[tags_column] if tags_column else ""),
                  "created_at": None,
                  "first_public_reply_at": None,
                  "solved_at": None,
                  "closed_at": None,
                  "last_agent_reply_at": None,
                  "last_requester_reply_at": None,
                  "first_reply_blank": False,
                  "first_reply_invalid": False,
                  "last_agent_reply_blank": False,
                  "last_agent_reply_invalid": False,
                  "solved_blank": False,
                  "solved_invalid": False,
                  "closed_blank": False,
                  "closed_invalid": False,
                  "created_blank": False,
                  "line": line_number}
        for column, key, label, blank_key, invalid_key in (
                (created_column, "created_at", "created_at",
                 "created_blank", None),
                (first_reply_column, "first_public_reply_at",
                 "first_public_reply_at", "first_reply_blank",
                 "first_reply_invalid"),
                (solved_column, "solved_at", "solved_at",
                 "solved_blank", "solved_invalid"),
                (closed_column, "closed_at", "closed_at",
                 "closed_blank", "closed_invalid"),
                (last_agent_column, "last_agent_reply_at",
                 "last_agent_reply_at", "last_agent_reply_blank",
                 "last_agent_reply_invalid"),
                (last_requester_column,
                 "last_requester_reply_at",
                 "last_requester_reply_at", None, None)):
            if column is None:
                continue
            raw = cells[column]
            if not raw:
                if blank_key is not None:
                    record[blank_key] = True
                continue
            parsed = parse_timestamp(raw)
            if parsed is None:
                findings.append(Finding(
                    ticket_id, "invalid-timestamp", "error",
                    "%s %r is not a readable date"
                    % (label, raw), line=line_number))
                if invalid_key is not None:
                    record[invalid_key] = True
            else:
                record[key] = parsed
                if parsed > as_of:
                    findings.append(Finding(
                        ticket_id, "future-timestamp", "error",
                        "%s %s is after the as-of date %s"
                        % (label,
                           parsed.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M")),
                        line=line_number))
        tickets.append(record)
    return tickets, findings


def is_first_reply_late(ticket, as_of, first_reply_hours):
    """Return True when the first public reply is too late.

    True when the ticket is unresolved and the first
    public reply came more than --first-reply-hours
    after creation, or when there is no first public
    reply at all and the ticket was created more than
    --first-reply-hours ago. A first reply exactly
    --first-reply-hours after creation passes. A
    ticket created within the window with no reply yet
    passes, since it is not late yet. A first reply
    date that is present but unreadable is skipped
    here, because the invalid-timestamp error already
    flags it and lateness cannot be proved.
    """
    if ticket["status"] not in UNRESOLVED_STATUSES:
        return False
    if ticket["first_public_reply_at"] is not None:
        if ticket["created_at"] is None:
            return False
        delta = (ticket["first_public_reply_at"]
                 - ticket["created_at"])
        return delta.total_seconds() > first_reply_hours * 3600
    if ticket["first_reply_invalid"]:
        return False
    if ticket["created_at"] is None:
        return False
    delta = as_of - ticket["created_at"]
    return delta.total_seconds() > first_reply_hours * 3600


def first_reply_delay_text(ticket, as_of, first_reply_hours):
    """Return the message text for a late first reply."""
    if ticket["first_public_reply_at"] is not None:
        delta = (ticket["first_public_reply_at"]
                 - ticket["created_at"])
        minutes = int(round(delta.total_seconds() / 60))
        hours, mins = divmod(minutes, 60)
        hour_word = "hour" if hours == 1 else "hours"
        minute_word = "minute" if mins == 1 else "minutes"
        if mins:
            delay = "%d %s %d %s" % (hours, hour_word, mins,
                                     minute_word)
        else:
            delay = "%d %s" % (hours, hour_word)
        return ("first public reply came %s after creation, "
                "past the %d-hour first-reply target"
                % (delay, first_reply_hours))
    delta = as_of - ticket["created_at"]
    return ("ticket has no first public reply, so it is "
            "past the %d-hour first-reply target"
            % first_reply_hours)


def is_stuck_pending(ticket, as_of, pending_days):
    """Return True when a pending ticket is too old.

    True when the ticket is pending and was created
    more than --pending-days before the as-of date. A
    ticket pending exactly --pending-days passes.
    """
    if ticket["status"] != "pending":
        return False
    if ticket["created_at"] is None:
        return False
    return (as_of - ticket["created_at"]).days > pending_days


def is_solved_not_closed(ticket, as_of, stale_days):
    """Return True when a solved ticket was never closed.

    True when the ticket is solved and was solved more
    than --stale-days before the as-of date. A ticket
    solved exactly --stale-days before the audit date
    passes.
    """
    if ticket["status"] != "solved":
        return False
    if ticket["solved_at"] is None:
        return False
    return (as_of - ticket["solved_at"]).days > stale_days


def is_no_agent_reply_open(ticket, as_of, pending_days):
    """Return True when an open ticket never got an agent reply.

    True when the ticket is unresolved, has no first
    public reply and no last agent reply recorded, and
    was created more than --pending-days before the
    as-of date. This is the week-scale escalation of
    the first-reply breach: the ticket has been
    ignored for over a week, not just past the
    first-reply target. A reply date that is present
    but unreadable skips the check, because the
    invalid-timestamp error already flags it.
    """
    if ticket["status"] not in UNRESOLVED_STATUSES:
        return False
    if not ticket["first_reply_blank"]:
        return False
    if not ticket["last_agent_reply_blank"]:
        return False
    if ticket["created_at"] is None:
        return False
    return (as_of - ticket["created_at"]).days > pending_days


def audit(tickets, as_of, first_reply_hours=DEFAULT_FIRST_REPLY_HOURS,
          pending_days=DEFAULT_PENDING_DAYS,
          stale_days=DEFAULT_STALE_DAYS,
          dup_days=DEFAULT_DUP_DAYS):
    """Audit parsed tickets and return findings."""
    findings = []
    for ticket in tickets:
        ticket_id = ticket["id"]
        status = ticket["status"]
        unresolved = status in UNRESOLVED_STATUSES
        if unresolved and not ticket["assignee"]:
            findings.append(Finding(
                ticket_id, "no-assignee", "error",
                "ticket has no assignee, so no one owns it",
                line=ticket["line"]))
        if is_first_reply_late(ticket, as_of, first_reply_hours):
            findings.append(Finding(
                ticket_id, "no-first-reply", "error",
                first_reply_delay_text(ticket, as_of,
                                       first_reply_hours),
                line=ticket["line"]))
        if status in ("solved", "closed"):
            no_reply = (ticket["first_reply_blank"]
                        and ticket["last_agent_reply_blank"])
            if no_reply or ticket["comment_count"] == 0:
                findings.append(Finding(
                    ticket_id, "solved-no-agent-reply", "error",
                    "ticket is %s with no agent reply at all, "
                    "so it was closed without anyone talking "
                    "to the requester" % status,
                    line=ticket["line"]))
        if unresolved and (
                (ticket["reopen_count"] is not None
                 and ticket["reopen_count"] > 0)
                or ticket["solved_at"] is not None):
            findings.append(Finding(
                ticket_id, "reopened-after-solved", "error",
                "ticket was reopened after being solved, so "
                "the first fix did not hold",
                line=ticket["line"]))
        if is_stuck_pending(ticket, as_of, pending_days):
            findings.append(Finding(
                ticket_id, "stuck-pending", "warning",
                "ticket has been pending since %s, more "
                "than %d days before the audit date"
                % (ticket["created_at"].strftime("%Y-%m-%d"),
                   pending_days),
                line=ticket["line"]))
        if is_solved_not_closed(ticket, as_of, stale_days):
            findings.append(Finding(
                ticket_id, "solved-not-closed", "warning",
                "ticket was solved %s, more than %d days "
                "before the audit date, and was never closed"
                % (ticket["solved_at"].strftime("%Y-%m-%d"),
                   stale_days),
                line=ticket["line"]))
        if is_no_agent_reply_open(ticket, as_of, pending_days):
            findings.append(Finding(
                ticket_id, "no-agent-reply-open", "warning",
                "ticket has had no agent reply since it was "
                "created %s, more than %d days ago"
                % (ticket["created_at"].strftime("%Y-%m-%d"),
                   pending_days),
                line=ticket["line"]))
        if ticket["has_requester_column"]:
            if not ticket["requester_email"]:
                findings.append(Finding(
                    ticket_id, "no-requester-email", "error",
                    "ticket has no requester email, so no one "
                    "can be contacted about it",
                    line=ticket["line"]))
            elif not email_is_valid(ticket["requester_email"]):
                findings.append(Finding(
                    ticket_id, "invalid-requester-email", "error",
                    "requester email %r has no usable domain, "
                    "so it cannot receive a reply"
                    % ticket["requester_email"],
                    line=ticket["line"]))
        if ticket["has_subject_column"] \
                and is_placeholder_subject(ticket["subject"]):
            if not ticket["subject"].strip():
                detail = "ticket has an empty subject"
            else:
                detail = ("ticket subject %r is a bare "
                          "placeholder" % ticket["subject"])
            findings.append(Finding(
                ticket_id, "empty-subject", "error",
                "%s, so the ticket cannot be searched or "
                "triaged by subject" % detail,
                line=ticket["line"]))
        if status == "solved" and ticket["solved_blank"]:
            findings.append(Finding(
                ticket_id, "missing-solved-date", "warning",
                "ticket is solved but has no solved date, so "
                "its resolution time cannot be measured",
                line=ticket["line"]))
        if status == "closed" and ticket["solved_blank"]:
            findings.append(Finding(
                ticket_id, "missing-solved-date", "warning",
                "ticket is closed but has no solved date, so "
                "its resolution time cannot be measured",
                line=ticket["line"]))
        if status == "closed" and ticket["closed_blank"]:
            findings.append(Finding(
                ticket_id, "missing-closed-date", "warning",
                "ticket is closed but has no closed date, so "
                "its close time cannot be measured",
                line=ticket["line"]))
    by_requester_subject = {}
    for ticket in tickets:
        email = normalize_email(ticket["requester_email"])
        subject = normalize_subject(ticket["subject"])
        if not email or not subject:
            continue
        if ticket["created_at"] is None:
            continue
        key = (email, subject)
        by_requester_subject.setdefault(key, []).append(ticket)
    for key in sorted(by_requester_subject):
        group = sorted(by_requester_subject[key],
                       key=lambda item: item["created_at"])
        for previous, ticket in zip(group, group[1:]):
            gap = (ticket["created_at"]
                   - previous["created_at"]).days
            if gap > dup_days:
                continue
            findings.append(Finding(
                ticket["id"], "duplicate-ticket", "error",
                "ticket duplicates ticket %s: same requester "
                "(%s) and same subject %r within %d days, so "
                "the requester filed the same request twice"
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


def summarize(tickets, findings, as_of):
    """Return the summary counts for tickets and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    per_ticket = []
    for ticket in tickets:
        ticket_errors = sum(
            1 for item in findings
            if item.line == ticket["line"]
            and item.severity == "error")
        ticket_warnings = sum(
            1 for item in findings
            if item.line == ticket["line"]
            and item.severity == "warning")
        score = 10 * ticket_errors + 3 * ticket_warnings
        per_ticket.append({
            "ticket": ticket["id"],
            "subject": ticket["subject"],
            "status": ticket["status"] or "unknown",
            "priority": ticket["priority"] or "-",
            "assignee": ticket["assignee"] or "(unassigned)",
            "errors": ticket_errors,
            "warnings": ticket_warnings,
            "score": score,
            "risk": risk_level(score),
        })
    per_ticket.sort(key=lambda entry: (
        -entry["score"], entry["ticket"]))
    status_counts = {}
    for ticket in tickets:
        status = ticket["status"] or "unknown"
        status_counts[status] = status_counts.get(status, 0) + 1
    open_tickets = [ticket for ticket in tickets
                    if ticket["status"] in UNRESOLVED_STATUSES]
    per_assignee = {}
    for ticket in open_tickets:
        name = ticket["assignee"] or "(unassigned)"
        entry = per_assignee.setdefault(
            name, {"assignee": name, "open": 0, "errors": 0,
                   "warnings": 0})
        entry["open"] += 1
        entry["errors"] += sum(
            1 for item in findings
            if item.line == ticket["line"]
            and item.severity == "error")
        entry["warnings"] += sum(
            1 for item in findings
            if item.line == ticket["line"]
            and item.severity == "warning")
    assignee_table = sorted(per_assignee.values(),
                            key=lambda entry: (
                                -entry["open"], entry["assignee"]))
    per_group = {}
    for ticket in open_tickets:
        name = ticket["group"] or "(no group)"
        entry = per_group.setdefault(
            name, {"group": name, "open": 0, "errors": 0,
                   "warnings": 0})
        entry["open"] += 1
        entry["errors"] += sum(
            1 for item in findings
            if item.line == ticket["line"]
            and item.severity == "error")
        entry["warnings"] += sum(
            1 for item in findings
            if item.line == ticket["line"]
            and item.severity == "warning")
    group_table = sorted(per_group.values(),
                         key=lambda entry: (
                             -entry["open"], entry["group"]))
    known_comments = [ticket["comment_count"] for ticket in tickets
                      if ticket["comment_count"] is not None]
    known_reopens = [ticket["reopen_count"] for ticket in tickets
                     if ticket["reopen_count"] is not None]
    busiest_assignee = assignee_table[0] if assignee_table else None
    busiest_group = group_table[0] if group_table else None
    return {"tickets": len(tickets),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "no_assignee": sum(
                1 for item in findings
                if item.check == "no-assignee"),
            "no_first_reply": sum(
                1 for item in findings
                if item.check == "no-first-reply"),
            "solved_no_agent_reply": sum(
                1 for item in findings
                if item.check == "solved-no-agent-reply"),
            "reopened_after_solved": sum(
                1 for item in findings
                if item.check == "reopened-after-solved"),
            "stuck_pending": sum(
                1 for item in findings
                if item.check == "stuck-pending"),
            "solved_not_closed": sum(
                1 for item in findings
                if item.check == "solved-not-closed"),
            "no_agent_reply_open": sum(
                1 for item in findings
                if item.check == "no-agent-reply-open"),
            "no_requester_email": sum(
                1 for item in findings
                if item.check == "no-requester-email"),
            "duplicate_tickets": sum(
                1 for item in findings
                if item.check == "duplicate-ticket"),
            "empty_subject": sum(
                1 for item in findings
                if item.check == "empty-subject"),
            "duplicate_ticket_ids": sum(
                1 for item in findings
                if item.check == "duplicate-ticket-id"),
            "malformed_rows": sum(
                1 for item in findings
                if item.check == "malformed-row"),
            "empty_ticket_ids": sum(
                1 for item in findings
                if item.check == "empty-ticket-id"),
            "invalid_timestamps": sum(
                1 for item in findings
                if item.check == "invalid-timestamp"),
            "future_timestamps": sum(
                1 for item in findings
                if item.check == "future-timestamp"),
            "invalid_counts": sum(
                1 for item in findings
                if item.check == "invalid-count"),
            "invalid_statuses": sum(
                1 for item in findings
                if item.check == "invalid-status"),
            "invalid_priorities": sum(
                1 for item in findings
                if item.check == "invalid-priority"),
            "invalid_requester_emails": sum(
                1 for item in findings
                if item.check == "invalid-requester-email"),
            "missing_solved_dates": sum(
                1 for item in findings
                if item.check == "missing-solved-date"),
            "missing_closed_dates": sum(
                1 for item in findings
                if item.check == "missing-closed-date"),
            "total_comments": sum(known_comments),
            "total_reopens": sum(known_reopens),
            "open_tickets": len(open_tickets),
            "status_counts": status_counts,
            "per_ticket": per_ticket,
            "per_assignee": assignee_table,
            "per_group": group_table,
            "busiest_assignee": busiest_assignee,
            "busiest_group": busiest_group}


def render_text(tickets, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Tickets: %(tickets)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("No assignee: %(no_assignee)d, no first reply: "
                 "%(no_first_reply)d, solved with no agent reply: "
                 "%(solved_no_agent_reply)d, reopened after "
                 "solved: %(reopened_after_solved)d, stuck "
                 "pending: %(stuck_pending)d, solved not closed: "
                 "%(solved_not_closed)d, no agent reply open: "
                 "%(no_agent_reply_open)d, no requester email: "
                 "%(no_requester_email)d, duplicate tickets: "
                 "%(duplicate_tickets)d, empty subject: "
                 "%(empty_subject)d, duplicate ticket ids: "
                 "%(duplicate_ticket_ids)d, malformed rows: "
                 "%(malformed_rows)d, empty ticket ids: "
                 "%(empty_ticket_ids)d, invalid timestamps: "
                 "%(invalid_timestamps)d, future timestamps: "
                 "%(future_timestamps)d, invalid counts: "
                 "%(invalid_counts)d, invalid statuses: "
                 "%(invalid_statuses)d, invalid priorities: "
                 "%(invalid_priorities)d, invalid requester "
                 "emails: %(invalid_requester_emails)d, missing "
                 "solved dates: %(missing_solved_dates)d, "
                 "missing closed dates: %(missing_closed_dates)d"
                 % summary)
    lines.append("")
    lines.append("Per-ticket health table (riskiest first):")
    lines.append("%-8s %-24s %-8s %-7s %-12s %6s %8s %5s %-6s"
                 % ("ticket", "subject", "status", "priority",
                    "assignee", "errors", "warnings", "score",
                    "risk"))
    for entry in summary["per_ticket"]:
        lines.append("%-8s %-24s %-8s %-7s %-12s %6d %8d %5d "
                     "%-6s"
                     % (entry["ticket"],
                        entry["subject"][:24], entry["status"],
                        entry["priority"],
                        entry["assignee"][:12],
                        entry["errors"], entry["warnings"],
                        entry["score"], entry["risk"]))
    lines.append("")
    lines.append("Open tickets per assignee:")
    lines.append("%-12s %5s %6s %8s"
                 % ("assignee", "open", "errors", "warnings"))
    for entry in summary["per_assignee"]:
        lines.append("%-12s %5d %6d %8d"
                     % (entry["assignee"][:12], entry["open"],
                        entry["errors"], entry["warnings"]))
    lines.append("")
    lines.append("Open tickets per group:")
    lines.append("%-12s %5s %6s %8s"
                 % ("group", "open", "errors", "warnings"))
    for entry in summary["per_group"]:
        lines.append("%-12s %5d %6d %8d"
                     % (entry["group"][:12], entry["open"],
                        entry["errors"], entry["warnings"]))
    lines.append("")
    lines.append("Ticket summary:")
    lines.append("Open tickets: %d (new, open, pending, or "
                 "on-hold)" % summary["open_tickets"])
    status_parts = []
    for status in ("new", "open", "pending", "on-hold",
                   "solved", "closed", "unknown"):
        count = summary["status_counts"].get(status, 0)
        status_parts.append("%s %d" % (status, count))
    lines.append("Status counts: %s" % ", ".join(status_parts))
    lines.append("Total comments across tickets: %d"
                 % summary["total_comments"])
    lines.append("Total reopens across tickets: %d"
                 % summary["total_reopens"])
    busiest_assignee = summary["busiest_assignee"]
    if busiest_assignee is not None:
        count = busiest_assignee["open"]
        word = "ticket" if count == 1 else "tickets"
        lines.append("Most loaded assignee: %s with %d open %s"
                     % (busiest_assignee["assignee"], count,
                        word))
    busiest_group = summary["busiest_group"]
    if busiest_group is not None:
        count = busiest_group["open"]
        word = "ticket" if count == 1 else "tickets"
        lines.append("Busiest group: %s with %d open %s"
                     % (busiest_group["group"], count, word))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All tickets clean.")
    return "\n".join(lines) + "\n"


def render_json(tickets, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def parse_as_of(text):
    """Parse an --as-of date into an aware datetime, or None."""
    if text is None:
        return datetime.now(timezone.utc)
    return parse_timestamp(text)


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="zendesk-ticket-doctor",
        description="Audit a Zendesk tickets CSV export for "
                    "unassigned, unreplied, reopened, and stuck "
                    "tickets.")
    parser.add_argument("csv_file",
                        help="Zendesk tickets CSV to audit, "
                        "or - to read from stdin")
    parser.add_argument("--first-reply-hours", type=int,
                        default=DEFAULT_FIRST_REPLY_HOURS,
                        help="a ticket with no first public "
                        "reply more than this many hours after "
                        "creation is late (default: 4)")
    parser.add_argument("--pending-days", type=int,
                        default=DEFAULT_PENDING_DAYS,
                        help="a ticket pending, or open with no "
                        "agent reply, for more than this many "
                        "days is stuck (default: 7)")
    parser.add_argument("--stale-days", type=int,
                        default=DEFAULT_STALE_DAYS,
                        help="a ticket solved for more than this "
                        "many days without being closed is stale "
                        "(default: 30)")
    parser.add_argument("--dup-days", type=int,
                        default=DEFAULT_DUP_DAYS,
                        help="two tickets from the same requester "
                        "with the same subject within this many "
                        "days are duplicates (default: 7)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare created, solved, "
                        "and reply dates against, for example "
                        "2026-12-06 (default: now)")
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
    if args.first_reply_hours < 0:
        print("error: --first-reply-hours must be at least 0",
              file=sys.stderr)
        return 2
    if args.pending_days < 0:
        print("error: --pending-days must be at least 0",
              file=sys.stderr)
        return 2
    if args.stale_days < 0:
        print("error: --stale-days must be at least 0",
              file=sys.stderr)
        return 2
    if args.dup_days < 0:
        print("error: --dup-days must be at least 0",
              file=sys.stderr)
        return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    try:
        tickets, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(tickets, as_of,
                          first_reply_hours=args.first_reply_hours,
                          pending_days=args.pending_days,
                          stale_days=args.stale_days,
                          dup_days=args.dup_days))
    summary = summarize(tickets, findings, as_of)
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
