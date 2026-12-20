"""Gorgias tickets audit CLI.

Reads a Gorgias tickets CSV export (one row per
ticket: ticket id, subject, status open or closed
or snoozed, channel such as email or chat or
Instagram, customer email, assignee, created date,
updated date, closed date, first response time or
first responded date, resolution time, satisfaction
score or CSAT, tags, priority, messages count, and
order id or Shopify fields when present) and audits
it for the tickets that quietly rot in an e-commerce
helpdesk: open tickets with no assignee, stale open
tickets, open tickets nobody has replied to, slow
first responses, snoozed tickets past their snooze,
duplicate open tickets from the same customer about
the same order, low CSAT on closed tickets with no
follow-up, tag case variants splitting saved views,
order-related tickets with no order linked, status
and date contradictions such as a closed ticket
with no closed date or an open ticket carrying one,
reopened smells, and bad data such as malformed
rows, invalid dates, invalid statuses, missing or
invalid customer emails, empty subjects, and
duplicate ticket ids, plus a channel mix summary,
an agent open-load table, median first response,
CSAT average and response rate, findings by code,
and a health score.

Gorgias reports these metrics inside its own
statistics views, and the sibling tools audit
Freshdesk and Zendesk tickets, but no free offline
CLI audits a Gorgias tickets export for unassigned,
unreplied, snoozed-forever, duplicated, and
unhappy-but-closed tickets, so finding them takes
a per-ticket audit of the export. This tool does
that audit locally, with no account and no network,
which matters when the file carries customer emails
and order numbers.

Each problem is a finding with a ticket id (or row
number when the id is missing), a check code, a
severity (error or warning), and a message. Errors
are unassigned, unreplied, duplicated, or badly
recorded tickets; warnings are patterns worth
investigating. By default the run exits 1 when any
error is found; --strict also fails on warnings,
and --fail-on never makes the run report only.

A bad row is reported as a finding and the row is
still audited on the fields that did parse, so one
bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 gorgias_ticket_doctor.py samples/sample.csv
    python3 gorgias_ticket_doctor.py tickets.csv --json --check
    python3 gorgias_ticket_doctor.py tickets.csv --as-of 2026-12-19 --stale-days 14
    cat tickets.csv | python3 gorgias_ticket_doctor.py -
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
DEFAULT_MANY_MESSAGES = 20
DEFAULT_MAX_EXAMPLES = 5

VALID_STATUSES = ("open", "snoozed", "closed")
NOT_CLOSED_STATUSES = ("open", "snoozed")
VALID_PRIORITIES = ("low", "normal", "high", "urgent")

STATUS_ALIASES = {
    "open": "open",
    "new": "open",
    "pending": "open",
    "on hold": "open",
    "on-hold": "open",
    "closed": "closed",
    "solved": "closed",
    "resolved": "closed",
    "done": "closed",
    "snoozed": "snoozed",
    "snooze": "snoozed",
    "snoozing": "snoozed",
}

PRIORITY_ALIASES = {
    "low": "low",
    "normal": "normal",
    "medium": "normal",
    "high": "high",
    "urgent": "urgent",
    "critical": "urgent",
}

CHANNEL_ALIASES = {
    "email": "email",
    "e mail": "email",
    "mail": "email",
    "chat": "chat",
    "live chat": "chat",
    "livechat": "chat",
    "phone": "phone",
    "voice": "phone",
    "call": "phone",
    "phone call": "phone",
    "voicemail": "phone",
    "sms": "sms",
    "text": "sms",
    "text message": "sms",
    "instagram": "instagram",
    "ig": "instagram",
    "facebook": "facebook",
    "messenger": "facebook",
    "facebook messenger": "facebook",
    "fb messenger": "facebook",
    "whatsapp": "whatsapp",
    "help center": "help center",
    "helpcenter": "help center",
    "form": "form",
    "contact form": "form",
    "api": "api",
    "shopify": "shopify",
    "tiktok": "tiktok",
    "twitter": "twitter",
    "x": "twitter",
}

KNOWN_CHANNELS = tuple(sorted(set(CHANNEL_ALIASES.values())))

# Channels where a customer is identified by a handle
# or a phone number, so a missing email or subject is
# a warning rather than an error.
HANDLE_CHANNELS = ("chat", "instagram", "facebook",
                   "whatsapp", "sms", "phone", "tiktok",
                   "twitter")

PLACEHOLDER_SUBJECTS = ("", "nosubject", "none", "na",
                        "untitled", "notitle", "test",
                        "testing", "newticket",
                        "newconversation")

ORDER_RELATED_TAGS = (
    "order", "orders", "refund", "refunds", "return",
    "returns", "exchange", "shipping", "delivery",
    "tracking", "chargeback", "damaged", "wrong item",
    "cancellation", "cancel order", "missing item",
    "lost package", "where is my order", "wismo",
    "discount code", "promo code",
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
    "%d %b %Y %H:%M",
    "%d %b %Y",
    "%b %d %Y %H:%M",
    "%b %d %Y",
    "%d %B %Y %H:%M",
    "%B %d %Y %H:%M",
)

# Canonical field -> accepted header spellings. Headers
# are matched case-insensitively after underscores,
# hyphens, parentheses, and repeated spaces are folded,
# so "Ticket ID", "ticket_id", and "TICKET-ID" match.
FIELD_HEADERS = {
    "id": ("ticket id", "id", "ticket", "ticket number",
           "ticket no", "#"),
    "subject": ("subject", "title", "ticket subject",
                "conversation subject"),
    "status": ("status", "ticket status"),
    "channel": ("channel", "source", "ticket channel",
                "integration", "via"),
    "customer_email": ("customer email", "email",
                       "customer", "requester email",
                       "requester", "contact email",
                       "customer mail"),
    "customer_name": ("customer name", "name",
                      "requester name"),
    "assignee": ("assignee", "assigned to", "agent",
                 "assignee name", "agent name",
                 "assignee email", "agent email",
                 "owner"),
    "team": ("team", "group", "assignee team"),
    "created": ("created date", "created at", "created",
                "date created", "created time",
                "creation date"),
    "updated": ("updated date", "updated at", "updated",
                "last updated", "last updated date",
                "modified date", "last message date"),
    "closed": ("closed date", "closed at", "closed",
               "date closed", "closed time",
               "resolved date", "solved date"),
    "first_response": ("first response time",
                       "first responded date",
                       "first response date",
                       "first responded at",
                       "first response at",
                       "first reply time",
                       "first reply date",
                       "first response",
                       "first response time minutes",
                       "first response time seconds",
                       "first response minutes"),
    "resolution": ("resolution time", "resolution",
                   "resolution time minutes",
                   "resolution time seconds",
                   "resolution minutes",
                   "time to resolution"),
    "csat": ("satisfaction score", "csat",
             "csat score", "satisfaction",
             "customer satisfaction",
             "satisfaction rating", "csat rating"),
    "tags": ("tags", "tag", "ticket tags"),
    "priority": ("priority", "ticket priority"),
    "messages": ("messages count", "message count",
                 "messages", "number of messages",
                 "total messages", "replies count"),
    "order_id": ("order id", "order number",
                 "order no", "shopify order id",
                 "shopify order", "order",
                 "order name", "shopify order number"),
    "snoozed_until": ("snoozed until", "snooze until",
                      "snoozed date", "snooze date",
                      "unsnooze date"),
}

TIMESTAMP_FIELDS = (
    ("created", "Created date"),
    ("updated", "Updated date"),
    ("closed", "Closed date"),
    ("snoozed_until", "Snoozed until"),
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


def parse_duration_hours(text, plain_unit="hours"):
    """Parse a duration into hours, or None.

    Gorgias statistics exports sometimes carry first
    response time and resolution time as durations
    rather than timestamps. Accepted forms: a plain
    number (hours by default, or minutes or seconds
    when the header says so), clock form ("02:30",
    "02:30:00"), and unit form ("2h 30m", "45m",
    "1d 2h"). Returns None when the value is empty
    or matches none of these.
    """
    if text is None:
        return None
    cleaned = text.strip().lower()
    if not cleaned:
        return None
    try:
        value = float(cleaned)
    except ValueError:
        value = None
    if value is not None:
        if plain_unit == "minutes":
            return value / 60.0
        if plain_unit == "seconds":
            return value / 3600.0
        return value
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
        for value_text, unit in parts:
            total += float(value_text) * factors[unit]
        return total
    return None


def parse_count(text):
    """Parse a count field, returning (count, is_valid).

    An empty field means no count was recorded. A
    value that is not a whole number, or a negative
    number, is invalid. Thousands commas are allowed,
    and an integral float such as "12.0" counts.
    """
    if text is None:
        return None, True
    cleaned = text.strip().replace(",", "")
    if not cleaned:
        return None, True
    try:
        value = int(cleaned)
    except ValueError:
        value = None
    if value is not None:
        if value < 0:
            return None, False
        return value, True
    try:
        value = float(cleaned)
    except ValueError:
        return None, False
    if value < 0 or not value.is_integer():
        return None, False
    return int(value), True


def parse_csat(text):
    """Parse a satisfaction value, returning (score, is_valid).

    Score is on a 1 to 5 scale. Accepted forms: a
    number from 1 to 5, a fraction such as "4/5", a
    percent such as "80%" or a bare number above 5 up
    to 100 read as a percent, and the words very
    satisfied, satisfied, neutral, unsatisfied, and
    very unsatisfied (read as 5, 4, 3, 2, and 1).
    An empty field returns (None, True): no survey
    answer was recorded. Anything else is invalid.
    """
    if text is None:
        return None, True
    cleaned = text.strip().lower()
    if not cleaned:
        return None, True
    words = {
        "very satisfied": 5.0,
        "satisfied": 4.0,
        "neutral": 3.0,
        "unsatisfied": 2.0,
        "very unsatisfied": 1.0,
        "happy": 5.0,
        "unhappy": 1.0,
    }
    if cleaned in words:
        return words[cleaned], True
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*/\s*5",
                         cleaned)
    if match:
        value = float(match.group(1))
        if 1 <= value <= 5:
            return value, True
        return None, False
    percent = cleaned.endswith("%")
    if percent:
        cleaned = cleaned[:-1].strip()
    try:
        value = float(cleaned)
    except ValueError:
        return None, False
    if percent:
        if 0 <= value <= 100:
            return value / 20.0, True
        return None, False
    if 1 <= value <= 5:
        return value, True
    if 5 < value <= 100:
        return value / 20.0, True
    return None, False


def parse_tags(text):
    """Split a tags field into a list of tags.

    Gorgias joins tags with commas inside the quoted
    cell; other exports use semicolons or pipes. All
    split. Empty entries are dropped.
    """
    if text is None:
        return []
    return [item.strip() for item in re.split(r"[;,|]", text)
            if item.strip()]


def normalize_subject(text):
    """Normalize a subject for duplicate comparison.

    Lowercases, drops leading Re: and Fwd: markers,
    and drops every character that is not a letter or
    digit, so "Re: Refund for order 4821" and "REFUND
    FOR ORDER 4821!" both normalize the same way.
    """
    if text is None:
        return ""
    cleaned = text.strip().lower()
    cleaned = re.sub(r"^(re|fwd|fw)\s*:\s*", "", cleaned)
    cleaned = re.sub(r"^(re|fwd|fw)\s*:\s*", "", cleaned)
    return "".join(char for char in cleaned
                   if char.isalnum())


def subject_tokens(text):
    """Return the word tokens of a subject, for near matches."""
    if text is None:
        return set()
    cleaned = text.strip().lower()
    cleaned = re.sub(r"^(re|fwd|fw)\s*:\s*", "", cleaned)
    return set(re.findall(r"[a-z0-9]+", cleaned))


def subjects_similar(first, second):
    """Return True when two subjects read as the same request.

    Exact after normalization, or near-same: at least
    three word tokens each and a token overlap
    (Jaccard) of 0.8 or more, so "Refund request for
    order 4821 please" and "Refund request for order
    4821" count as the same request filed twice.
    """
    if not first or not second:
        return False
    if normalize_subject(first) == normalize_subject(second):
        return bool(normalize_subject(first))
    first_tokens = subject_tokens(first)
    second_tokens = subject_tokens(second)
    if len(first_tokens) < 3 or len(second_tokens) < 3:
        return False
    union = first_tokens | second_tokens
    if not union:
        return False
    overlap = len(first_tokens & second_tokens) / len(union)
    return overlap >= 0.8


def is_placeholder_subject(text):
    """Return True when a subject is empty or a placeholder."""
    return normalize_subject(text) in PLACEHOLDER_SUBJECTS


def normalize_email(text):
    """Normalize a customer email for comparison."""
    if text is None:
        return ""
    return text.strip().lower()


def normalize_status(text):
    """Normalize a status value to open, snoozed, or closed.

    Lowercases, strips whitespace, folds hyphens and
    underscores to spaces, maps aliases such as
    Solved and Resolved to closed, and reads any
    value starting with a snooze word, such as
    "Snoozed until 2026-12-20", as snoozed. An
    unrecognised value is returned cleaned, so the
    caller can report it instead of guessing.
    """
    if text is None:
        return ""
    cleaned = text.strip().lower()
    cleaned = cleaned.replace("_", " ").replace("-", " ")
    cleaned = " ".join(cleaned.split())
    if cleaned in STATUS_ALIASES:
        return STATUS_ALIASES[cleaned]
    if cleaned.startswith(("snoozed", "snooze",
                           "snoozing")):
        return "snoozed"
    return cleaned


def snooze_hint_date(text):
    """Extract a date from a status like "Snoozed until ...".

    Returns an aware datetime or None. Only used when
    the export has no separate snoozed until column.
    """
    if text is None:
        return None
    match = re.search(r"\d{4}-\d{2}-\d{2}", text)
    if not match:
        return None
    return parse_timestamp(match.group(0))


def normalize_priority(text):
    """Normalize a priority value for comparison.

    Gorgias priorities are Low, Normal, High, and
    Urgent; Medium reads as Normal and Critical as
    Urgent, because exports from other tools use
    those words for the same levels.
    """
    if text is None:
        return ""
    cleaned = text.strip().lower()
    return PRIORITY_ALIASES.get(cleaned, cleaned)


def normalize_channel(text):
    """Normalize a channel value for comparison.

    Live chat reads as chat, Messenger as facebook,
    and similar aliases fold together, so the channel
    mix is not split by spelling. An unrecognised
    channel is returned cleaned.
    """
    if text is None:
        return ""
    cleaned = text.strip().lower()
    cleaned = cleaned.replace("_", " ").replace("-", " ")
    cleaned = " ".join(cleaned.split())
    return CHANNEL_ALIASES.get(cleaned, cleaned)


def email_is_valid(email):
    """Return True when an email has a usable domain."""
    if email is None:
        return False
    cleaned = email.strip()
    if "@" not in cleaned or " " in cleaned:
        return False
    local, domain = cleaned.rsplit("@", 1)
    if not local or not domain:
        return False
    return "." in domain


def normalize_header(name):
    """Normalize a header cell for alias matching."""
    cleaned = name.strip().lower().lstrip("\ufeff")
    cleaned = cleaned.replace("_", " ").replace("-", " ")
    cleaned = cleaned.replace("(", " ").replace(")", " ")
    return " ".join(cleaned.split())


def default_opts():
    """Return the default audit options."""
    return {
        "first_response_hours": DEFAULT_FIRST_RESPONSE_HOURS,
        "stale_days": DEFAULT_STALE_DAYS,
        "dup_days": DEFAULT_DUP_DAYS,
        "urgent_days": DEFAULT_URGENT_DAYS,
        "high_days": DEFAULT_HIGH_DAYS,
        "many_messages": DEFAULT_MANY_MESSAGES,
        "max_examples": DEFAULT_MAX_EXAMPLES,
        "verbose": False,
    }


def parse_csv_text(text, as_of):
    """Parse CSV text and return (tickets, findings)."""
    reader = csv.reader(io.StringIO(text))
    return _parse_reader(reader, "<text>", as_of)


def parse_csv(path, as_of):
    """Parse a Gorgias tickets CSV export.

    Returns (tickets, findings). Rows with the wrong
    number of fields are reported and skipped, never
    a crash. A UTF-8 BOM header is handled. Extra
    columns are ignored. The path "-" reads stdin.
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


def _plain_unit(header):
    """Return the plain-number unit a duration header names."""
    if "minute" in header:
        return "minutes"
    if "second" in header:
        return "seconds"
    return "hours"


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
    matched_headers = {}
    for field, spellings in FIELD_HEADERS.items():
        for spelling in spellings:
            if spelling in normalized:
                columns[field] = normalized.index(spelling)
                matched_headers[field] = spelling
                break
    if "id" not in columns and "subject" not in columns:
        raise ValueError(
            "%s has no Ticket ID or Subject column "
            "(header is: %s)"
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
        if "id" in columns and not raw_id:
            findings.append(Finding(
                ticket_id, "empty-ticket-id", "error",
                "row has no ticket id, so the ticket is "
                "reported by its row number",
                line=line_number))
        elif raw_id and raw_id in seen_ids:
            findings.append(Finding(
                ticket_id, "duplicate-ticket-id", "error",
                "ticket id appears more than once in the "
                "export, so the ticket was exported twice",
                line=line_number))
        elif raw_id:
            seen_ids.add(raw_id)

        status_raw = cell(row, "status")
        status = normalize_status(status_raw)
        status_valid = True
        if "status" in columns and not status_raw:
            status_valid = False
            findings.append(Finding(
                ticket_id, "missing-status", "error",
                "ticket has no status, so it sits outside "
                "every queue view",
                line=line_number))
        elif "status" in columns \
                and status not in VALID_STATUSES:
            status_valid = False
            findings.append(Finding(
                ticket_id, "invalid-status", "error",
                "status %r is not open, snoozed, or "
                "closed, so the status-dependent checks "
                "were skipped for this ticket"
                % status_raw,
                line=line_number))

        priority_raw = cell(row, "priority")
        priority = normalize_priority(priority_raw)
        if "priority" in columns and priority \
                and priority not in VALID_PRIORITIES:
            findings.append(Finding(
                ticket_id, "invalid-priority", "error",
                "priority %r is not one of Low, Normal, "
                "High, or Urgent" % priority_raw,
                line=line_number))

        messages_count = None
        if "messages" in columns:
            messages_count, valid = parse_count(
                cell(row, "messages"))
            if not valid:
                findings.append(Finding(
                    ticket_id, "invalid-count", "error",
                    "messages count %r is not a valid "
                    "non-negative whole number"
                    % cell(row, "messages"),
                    line=line_number))

        csat_score = None
        csat_present = False
        if "csat" in columns:
            csat_raw = cell(row, "csat")
            csat_present = bool(csat_raw)
            csat_score, valid = parse_csat(csat_raw)
            if not valid:
                findings.append(Finding(
                    ticket_id, "invalid-csat", "error",
                    "satisfaction score %r is not a 1 to "
                    "5 score, a percent, or a satisfied "
                    "or unsatisfied word" % csat_raw,
                    line=line_number))

        record = {
            "id": ticket_id,
            "subject": cell(row, "subject"),
            "has_subject_column": "subject" in columns,
            "status": status if status_valid else "",
            "status_raw": status_raw,
            "has_status_column": "status" in columns,
            "channel": normalize_channel(cell(row, "channel")),
            "channel_raw": cell(row, "channel"),
            "has_channel_column": "channel" in columns,
            "customer_email": cell(row, "customer_email"),
            "has_customer_column":
                "customer_email" in columns,
            "assignee": cell(row, "assignee"),
            "has_assignee_column": "assignee" in columns,
            "team": cell(row, "team"),
            "priority": priority,
            "has_priority_column": "priority" in columns,
            "tags": parse_tags(cell(row, "tags")),
            "has_tags_column": "tags" in columns,
            "messages_count": messages_count,
            "has_messages_column": "messages" in columns,
            "order_id": cell(row, "order_id"),
            "has_order_column": "order_id" in columns,
            "csat_score": csat_score,
            "csat_present": csat_present,
            "has_csat_column": "csat" in columns,
            "created": None,
            "updated": None,
            "closed": None,
            "snoozed_until": None,
            "first_response": None,
            "first_response_hours": None,
            "resolution_hours": None,
            "resolution_moment": None,
            "created_blank": False,
            "closed_blank": False,
            "first_response_blank": False,
            "first_response_invalid": False,
            "line": line_number,
        }

        for field, label in TIMESTAMP_FIELDS:
            if field not in columns:
                continue
            raw = cell(row, field)
            if not raw:
                if field in ("created", "closed"):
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
                # A snoozed until date in the future is a
                # plan, never flagged; the other dates
                # describe things that already happened.
                if parsed > as_of and field in (
                        "created", "updated", "closed"):
                    findings.append(Finding(
                        ticket_id, "future-timestamp",
                        "error",
                        "%s %s is after the as-of date %s"
                        % (label,
                           parsed.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M")),
                        line=line_number))

        if record["snoozed_until"] is None \
                and record["status"] == "snoozed":
            record["snoozed_until"] = snooze_hint_date(
                status_raw)

        # First response is a timestamp in the ticket
        # export and a duration in some statistics
        # exports. Accept both: a duration is kept as
        # hours and turned into a moment once the
        # created date is known.
        if "first_response" in columns:
            raw = cell(row, "first_response")
            if not raw:
                record["first_response_blank"] = True
            else:
                parsed = parse_timestamp(raw)
                if parsed is not None and (
                        "-" in raw or "/" in raw
                        or any(char.isalpha()
                               for char in raw)):
                    record["first_response"] = parsed
                    if parsed > as_of:
                        findings.append(Finding(
                            ticket_id, "future-timestamp",
                            "error",
                            "First response %s is after "
                            "the as-of date %s"
                            % (parsed.strftime(
                                "%Y-%m-%d %H:%M"),
                               as_of.strftime(
                                   "%Y-%m-%d %H:%M")),
                            line=line_number))
                else:
                    hours = parse_duration_hours(
                        raw, _plain_unit(
                            matched_headers.get(
                                "first_response", "")))
                    if hours is None or hours < 0:
                        record["first_response_invalid"] = True
                        findings.append(Finding(
                            ticket_id, "invalid-timestamp",
                            "error",
                            "First response %r is not a "
                            "readable date or duration" % raw,
                            line=line_number))
                    else:
                        record["first_response_hours"] = hours
                        if record["created"] is not None:
                            record["first_response"] = (
                                record["created"]
                                + timedelta(hours=hours))

        # Resolution time is a duration in statistics
        # exports; a timestamp value is kept as the
        # resolution moment for the mismatch check, but
        # never fills in a missing closed date, because
        # that would hide the missing date.
        if "resolution" in columns:
            raw = cell(row, "resolution")
            if raw:
                parsed = parse_timestamp(raw)
                if parsed is not None and "-" in raw:
                    record["resolution_moment"] = parsed
                else:
                    hours = parse_duration_hours(
                        raw, _plain_unit(
                            matched_headers.get(
                                "resolution", "")))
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


def order_related_tags(ticket):
    """Return the order-related tags a ticket carries."""
    related = []
    for tag in ticket["tags"]:
        cleaned = tag.strip().lower().replace("_", " ")
        cleaned = cleaned.replace("-", " ")
        cleaned = " ".join(cleaned.split())
        if cleaned in ORDER_RELATED_TAGS:
            related.append(tag)
    return related


def audit(tickets, as_of, opts=None):
    """Audit parsed tickets and return findings."""
    if opts is None:
        opts = default_opts()
    first_hours = opts["first_response_hours"]
    stale_days = opts["stale_days"]
    dup_days = opts["dup_days"]
    urgent_days = opts["urgent_days"]
    high_days = opts["high_days"]
    many_messages = opts["many_messages"]
    findings = []

    def add(ticket, code, severity, message):
        findings.append(Finding(ticket["id"], code, severity,
                                message, line=ticket["line"]))

    for ticket in tickets:
        status = ticket["status"]
        is_open = status == "open"
        is_snoozed = status == "snoozed"
        is_closed = status == "closed"
        not_closed = status in NOT_CLOSED_STATUSES
        created = ticket["created"]
        updated = ticket["updated"]
        closed = ticket["closed"]
        last_activity = updated or created
        age_days = None
        if created is not None:
            age_days = (as_of - created).total_seconds() / 86400.0
        idle_days = None
        if last_activity is not None:
            idle_days = (as_of - last_activity).total_seconds() \
                / 86400.0

        if is_open and ticket["has_assignee_column"] \
                and not ticket["assignee"]:
            add(ticket, "unassigned-open", "error",
                "ticket is open with no assignee, so no "
                "one owns it")
        if is_snoozed and ticket["has_assignee_column"] \
                and not ticket["assignee"]:
            add(ticket, "unassigned-snoozed", "warning",
                "ticket is snoozed with no assignee, so "
                "no one owns it when it wakes up")
        if is_closed and ticket["has_assignee_column"] \
                and not ticket["assignee"]:
            add(ticket, "closed-no-assignee", "warning",
                "ticket is closed with no assignee, so "
                "no one owned the fix")

        # No first response past the target. A first
        # response value that is present but unreadable
        # never fires, because the invalid-timestamp
        # error already flags it. A closed ticket with
        # no first response was closed without a reply.
        if is_open and ticket["first_response_blank"] \
                and not ticket["first_response_invalid"] \
                and created is not None \
                and (as_of - created).total_seconds() \
                > first_hours * 3600:
            add(ticket, "no-first-response", "error",
                "ticket has no first response, so it is "
                "past the %s first response target"
                % target_text(first_hours))
        if is_closed and ticket["first_response_blank"]:
            add(ticket, "closed-no-first-response", "error",
                "ticket is closed with no first response, "
                "so it was closed without anyone replying "
                "to the customer")

        delay = first_response_delay_hours(ticket)
        if delay is not None and delay > first_hours:
            add(ticket, "slow-first-response", "warning",
                "first response came %s after creation, "
                "past the %s first response target"
                % (format_hours(delay),
                   target_text(first_hours)))

        if is_open and idle_days is not None \
                and idle_days > stale_days:
            add(ticket, "stale-open", "warning",
                "ticket is open with no activity since "
                "%s, more than %d days before the audit "
                "date"
                % (last_activity.strftime("%Y-%m-%d"),
                   stale_days))

        if is_open and ticket["priority"] == "urgent" \
                and age_days is not None \
                and age_days > urgent_days:
            add(ticket, "urgent-open-too-long", "error",
                "urgent ticket has been open for %.1f "
                "days, more than the %d day urgent limit"
                % (age_days, urgent_days))
        elif is_open and ticket["priority"] == "high" \
                and age_days is not None \
                and age_days > high_days:
            add(ticket, "high-priority-stale", "warning",
                "high priority ticket has been open for "
                "%.1f days, more than the %d day high "
                "priority limit"
                % (age_days, high_days))

        # Snoozed tickets: past their snooze date is an
        # error, because the ticket should have woken
        # up; no snooze date and no activity for the
        # stale window is a warning, because it may be
        # snoozed forever.
        if is_snoozed and ticket["snoozed_until"] is not None \
                and ticket["snoozed_until"] < as_of:
            add(ticket, "snooze-expired", "error",
                "ticket was snoozed until %s and is still "
                "snoozed, so it never woke up"
                % ticket["snoozed_until"].strftime(
                    "%Y-%m-%d %H:%M"))
        elif is_snoozed and idle_days is not None \
                and idle_days > stale_days:
            add(ticket, "stale-snoozed", "warning",
                "ticket is snoozed with no activity since "
                "%s, more than %d days before the audit "
                "date, so it may be snoozed forever"
                % (last_activity.strftime("%Y-%m-%d"),
                   stale_days))

        # Status and closed date contradictions.
        if is_closed and ticket["closed_blank"] \
                and closed is None:
            add(ticket, "closed-no-closed-date", "warning",
                "ticket is closed but has no closed date, "
                "so its resolution time cannot be "
                "measured")
        if not_closed and closed is not None:
            add(ticket, "open-with-closed-date", "error",
                "ticket is %s but carries a closed date "
                "of %s, so open and closed reports both "
                "claim it"
                % (status, closed.strftime("%Y-%m-%d")))

        if created is not None:
            for field, label in (
                    ("first_response", "first response"),
                    ("updated", "updated date"),
                    ("closed", "closed date")):
                moment = ticket[field]
                if moment is not None and moment < created:
                    add(ticket, "date-contradiction",
                        "error",
                        "%s %s is before the created date "
                        "%s"
                        % (label,
                           moment.strftime("%Y-%m-%d %H:%M"),
                           created.strftime(
                               "%Y-%m-%d %H:%M")))
        if ticket["first_response"] is not None \
                and closed is not None \
                and ticket["first_response"] > closed:
            add(ticket, "date-contradiction", "error",
                "first response %s is after the closed "
                "date %s"
                % (ticket["first_response"].strftime(
                    "%Y-%m-%d %H:%M"),
                   closed.strftime("%Y-%m-%d %H:%M")))

        # Reopened smell: activity after the closed
        # date on a ticket that still reads closed.
        if is_closed and closed is not None \
                and updated is not None and updated > closed:
            add(ticket, "reopened-smell", "warning",
                "ticket was updated %s, after its closed "
                "date %s, so the customer may have "
                "replied after closure"
                % (updated.strftime("%Y-%m-%d"),
                   closed.strftime("%Y-%m-%d")))

        if is_closed and ticket["csat_score"] is not None \
                and ticket["csat_score"] <= 2:
            add(ticket, "low-csat-closed", "warning",
                "closed ticket scored %.1f/5 on CSAT, so "
                "the customer left unhappy and needs a "
                "follow-up" % ticket["csat_score"])
        if not_closed and ticket["csat_present"]:
            add(ticket, "csat-before-close", "warning",
                "ticket is %s but already carries a "
                "satisfaction score, so the survey fired "
                "before the ticket closed" % status)

        if is_open and ticket["messages_count"] is not None \
                and many_messages > 0 \
                and ticket["messages_count"] >= many_messages:
            add(ticket, "many-messages-open", "warning",
                "open ticket already has %d messages, so "
                "the conversation is going in circles"
                % ticket["messages_count"])
        if is_closed and ticket["messages_count"] == 0:
            add(ticket, "closed-no-messages", "warning",
                "closed ticket has 0 messages, so it was "
                "closed without any conversation")

        if ticket["has_order_column"] \
                and not ticket["order_id"]:
            related = order_related_tags(ticket)
            if related:
                add(ticket, "missing-order-link", "warning",
                    "ticket is tagged %s but has no order "
                    "linked, so the agent cannot see the "
                    "order from the ticket"
                    % ", ".join(related))

        if ticket["resolution_hours"] is not None \
                and created is not None \
                and closed is not None:
            actual = (closed - created).total_seconds() \
                / 3600.0
            stated = ticket["resolution_hours"]
            if actual >= 0 and abs(actual - stated) > max(
                    1.0, 0.5 * actual):
                add(ticket, "resolution-time-mismatch",
                    "warning",
                    "resolution time says %s but created "
                    "to closed spans %s"
                    % (format_hours(stated),
                       format_hours(actual)))

        if ticket["has_channel_column"]:
            if not ticket["channel"]:
                add(ticket, "missing-channel", "warning",
                    "ticket has no channel, so it is "
                    "missing from the channel mix")
            elif ticket["channel"] not in KNOWN_CHANNELS:
                add(ticket, "unknown-channel", "warning",
                    "channel %r is not a channel this "
                    "tool recognises, so check the export "
                    "spelling" % ticket["channel_raw"])

        if ticket["has_priority_column"] and not_closed \
                and not ticket["priority"]:
            add(ticket, "missing-priority", "warning",
                "ticket is %s with no priority, so it "
                "cannot be sorted against the queue"
                % status)

        if ticket["created_blank"]:
            add(ticket, "missing-created-date", "warning",
                "ticket has no created date, so its age "
                "cannot be judged")

        if ticket["has_customer_column"]:
            if not ticket["customer_email"]:
                # Chat and social customers are identified
                # by a handle, so a missing email there
                # is a warning; on email it is an error,
                # because no one can be replied to.
                severity = "warning" \
                    if ticket["channel"] in HANDLE_CHANNELS \
                    else "error"
                add(ticket, "missing-customer-email",
                    severity,
                    "ticket has no customer email, so the "
                    "customer cannot be contacted by email")
            elif not email_is_valid(ticket["customer_email"]):
                add(ticket, "invalid-customer-email",
                    "error",
                    "customer email %r has no usable "
                    "domain, so it cannot receive a reply"
                    % ticket["customer_email"])

        if ticket["has_subject_column"] \
                and is_placeholder_subject(ticket["subject"]):
            if not ticket["subject"].strip():
                detail = "ticket has an empty subject"
            else:
                detail = ("ticket subject %r is a bare "
                          "placeholder" % ticket["subject"])
            severity = "warning" \
                if ticket["channel"] in HANDLE_CHANNELS \
                else "error"
            add(ticket, "empty-subject", severity,
                "%s, so the ticket cannot be searched or "
                "triaged by subject" % detail)

        seen_tags = set()
        for tag in ticket["tags"]:
            key = tag.strip().lower()
            if key in seen_tags:
                add(ticket, "duplicate-tag", "warning",
                    "tag %r appears more than once on "
                    "the ticket" % tag)
                break
            seen_tags.add(key)

    # Duplicate open tickets: same customer, same or
    # near-same subject, both still not closed, within
    # --dup-days. The earlier ticket is the original;
    # later ones are flagged against the previous
    # ticket in the group in created order.
    by_customer = {}
    for ticket in tickets:
        if ticket["status"] not in NOT_CLOSED_STATUSES:
            continue
        email = normalize_email(ticket["customer_email"])
        if not email or not ticket["subject"].strip():
            continue
        if ticket["created"] is None:
            continue
        by_customer.setdefault(email, []).append(ticket)
    for email in sorted(by_customer):
        group = sorted(by_customer[email],
                       key=lambda item: (item["created"],
                                         item["line"]))
        for index, ticket in enumerate(group):
            for previous in reversed(group[:index]):
                gap = (ticket["created"]
                       - previous["created"]).days
                if gap > dup_days:
                    continue
                if subjects_similar(previous["subject"],
                                    ticket["subject"]):
                    findings.append(Finding(
                        ticket["id"],
                        "duplicate-open-ticket", "error",
                        "ticket duplicates open ticket %s: "
                        "same customer (%s) and same or "
                        "near-same subject %r within %d "
                        "days, so the customer filed the "
                        "same request twice"
                        % (previous["id"], email,
                           ticket["subject"], dup_days),
                        line=ticket["line"]))
                    break

    # Tag case variants: Refund and refund split saved
    # views and tag reports. Only the minority
    # spelling is flagged, once per ticket carrying
    # it, so the fix list stays short.
    spellings = {}
    first_seen = {}
    for ticket in tickets:
        for tag in ticket["tags"]:
            key = tag.strip().lower()
            spellings.setdefault(key, Counter())[tag] += 1
            if (key, tag) not in first_seen:
                first_seen[(key, tag)] = len(first_seen)
    canonical = {}
    for key, counter in spellings.items():
        if len(counter) < 2:
            continue
        canonical[key] = sorted(
            counter.items(),
            key=lambda item: (-item[1],
                              first_seen[(key, item[0])])
        )[0][0]
    for ticket in tickets:
        flagged = set()
        for tag in ticket["tags"]:
            key = tag.strip().lower()
            if key in canonical and tag != canonical[key] \
                    and key not in flagged:
                flagged.add(key)
                add(ticket, "tag-case-variant", "warning",
                    "tag %r differs only by case from "
                    "the usual spelling %r, so tag views "
                    "and reports split in two"
                    % (tag, canonical[key]))
    return findings


def risk_level(score):
    """Return the risk level for a per-ticket risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def _median(values):
    """Return the median of a list of numbers, or None."""
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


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
            "channel": ticket["channel"] or "-",
            "assignee": ticket["assignee"] or "(unassigned)",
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
    channel_counts = Counter(
        ticket["channel"] or "unknown" for ticket in tickets)
    open_tickets = [ticket for ticket in tickets
                    if ticket["status"] == "open"]
    snoozed_tickets = [ticket for ticket in tickets
                       if ticket["status"] == "snoozed"]
    closed_tickets = [ticket for ticket in tickets
                      if ticket["status"] == "closed"]

    per_agent_table = {}
    for ticket in open_tickets:
        name = ticket["assignee"] or "(unassigned)"
        entry = per_agent_table.setdefault(
            name, {"assignee": name, "open": 0,
                   "errors": 0, "warnings": 0})
        entry["open"] += 1
        entry["errors"] += by_line[ticket["line"]][0]
        entry["warnings"] += by_line[ticket["line"]][1]
    per_agent = sorted(
        per_agent_table.values(),
        key=lambda entry: (-entry["open"], entry["assignee"]))
    named_loads = [entry["open"] for entry in per_agent
                   if entry["assignee"] != "(unassigned)"]
    median_load = _median(named_loads)
    busiest_agent = per_agent[0] if per_agent else None
    named_busiest = max(named_loads) if named_loads else None
    load_ratio = None
    if median_load and named_busiest is not None:
        load_ratio = round(named_busiest / median_load, 2)
    load_imbalanced = bool(
        len(named_loads) >= 3 and named_busiest is not None
        and named_busiest >= 5 and load_ratio is not None
        and load_ratio >= 2)

    delays = []
    for ticket in tickets:
        delay = first_response_delay_hours(ticket)
        if delay is not None and delay >= 0:
            delays.append(delay)
    median_first = _median(delays)

    has_csat = any(ticket["has_csat_column"]
                   for ticket in tickets)
    csat_scores = [ticket["csat_score"]
                   for ticket in closed_tickets
                   if ticket["csat_score"] is not None]
    csat_average = None
    csat_rate = None
    if csat_scores:
        csat_average = round(
            sum(csat_scores) / len(csat_scores), 2)
    if has_csat and closed_tickets:
        csat_rate = round(
            100.0 * len(csat_scores) / len(closed_tickets), 1)
    low_csat = sum(1 for score in csat_scores if score <= 2)

    has_order = any(ticket["has_order_column"]
                    for ticket in tickets)
    order_related = [ticket for ticket in tickets
                     if order_related_tags(ticket)]
    missing_order = [ticket for ticket in order_related
                     if not ticket["order_id"]]
    missing_order_share = None
    if has_order and order_related:
        missing_order_share = round(
            100.0 * len(missing_order) / len(order_related), 1)

    tag_counts = Counter()
    for ticket in tickets:
        for tag in ticket["tags"]:
            tag_counts[tag] += 1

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
        "snoozed_tickets": len(snoozed_tickets),
        "closed_tickets": len(closed_tickets),
        "status_counts": {
            status: status_counts.get(status, 0)
            for status in VALID_STATUSES + ("unknown",)},
        "channel_counts": dict(channel_counts.most_common()),
        "priority_counts": dict(
            [(priority, priority_counts.get(priority, 0))
             for priority in VALID_PRIORITIES]
            + [("unknown", len(tickets) - sum(
                priority_counts.get(priority, 0)
                for priority in VALID_PRIORITIES))]),
        "median_first_response_hours": (
            round(median_first, 2)
            if median_first is not None else None),
        "first_response_count": len(delays),
        "csat_average": csat_average,
        "csat_responses": len(csat_scores),
        "csat_response_rate_percent": csat_rate,
        "csat_low_count": low_csat,
        "order_related_tickets": len(order_related),
        "missing_order_link_count": (
            len(missing_order) if has_order else None),
        "missing_order_link_share_percent":
            missing_order_share,
        "top_tags": dict(tag_counts.most_common(5)),
        "findings_by_code": dict(by_code.most_common()),
        "per_ticket": per_ticket,
        "per_agent": per_agent,
        "busiest_agent": busiest_agent,
        "median_agent_open_load": median_load,
        "agent_load_ratio": load_ratio,
        "agent_load_imbalanced": load_imbalanced,
    }


def render_text(summary, findings, opts, as_of):
    """Render the text report."""
    lines = []
    lines.append("gorgias-ticket-doctor %s" % VERSION)
    lines.append(
        "Tickets: %d  Open: %d  Snoozed: %d  Closed: %d"
        % (summary["tickets"], summary["open_tickets"],
           summary["snoozed_tickets"],
           summary["closed_tickets"]))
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
    if summary["median_first_response_hours"] is not None:
        count = summary["first_response_count"]
        word = "ticket" if count == 1 else "tickets"
        lines.append(
            "Median first response: %s across %d %s"
            % (format_hours(
                summary["median_first_response_hours"]),
               count, word))
    if summary["csat_response_rate_percent"] is not None:
        if summary["csat_average"] is not None:
            lines.append(
                "CSAT: %.2f/5 from %d of %d closed "
                "tickets (%.1f%% response rate), %d low"
                % (summary["csat_average"],
                   summary["csat_responses"],
                   summary["closed_tickets"],
                   summary["csat_response_rate_percent"],
                   summary["csat_low_count"]))
        else:
            lines.append(
                "CSAT: no responses from %d closed "
                "tickets (0.0%% response rate)"
                % summary["closed_tickets"])
    if summary["missing_order_link_share_percent"] \
            is not None:
        lines.append(
            "Order link: %d of %d order-related tickets "
            "have no order linked (%.1f%%)"
            % (summary["missing_order_link_count"],
               summary["order_related_tickets"],
               summary["missing_order_link_share_percent"]))
    busiest = summary["busiest_agent"]
    if busiest is not None and busiest["open"] > 0:
        count = busiest["open"]
        word = "ticket" if count == 1 else "tickets"
        lines.append("Busiest agent: %s with %d open %s"
                     % (busiest["assignee"], count, word))
    if summary["agent_load_ratio"] is not None:
        note = " (imbalanced)" \
            if summary["agent_load_imbalanced"] else ""
        lines.append(
            "Agent open load: median %g, busiest named "
            "agent is %.2fx the median%s"
            % (summary["median_agent_open_load"],
               summary["agent_load_ratio"], note))
    lines.append("")
    lines.append("Status summary:")
    for status in VALID_STATUSES + ("unknown",):
        lines.append("  %-10s %d"
                     % (status,
                        summary["status_counts"][status]))
    lines.append("Channel mix:")
    total = max(summary["tickets"], 1)
    for channel, count in summary["channel_counts"].items():
        lines.append("  %-14s %d (%.1f%%)"
                     % (channel, count,
                        100.0 * count / total))
    lines.append("Priority summary:")
    for priority in VALID_PRIORITIES + ("unknown",):
        lines.append("  %-10s %d"
                     % (priority,
                        summary["priority_counts"][priority]))
    if summary["top_tags"]:
        lines.append("Top tags:")
        for tag, count in summary["top_tags"].items():
            lines.append("  %s: %d" % (tag, count))
    lines.append("")
    lines.append("Open tickets per agent:")
    lines.append("%-16s %5s %6s %8s"
                 % ("assignee", "open", "errors", "warnings"))
    for entry in summary["per_agent"]:
        lines.append("%-16s %5d %6d %8d"
                     % (entry["assignee"][:16], entry["open"],
                        entry["errors"], entry["warnings"]))
    lines.append("")
    lines.append("Per-ticket health table (riskiest first):")
    lines.append(
        "%-8s %-24s %-8s %-8s %-10s %-14s %6s %8s %5s %-6s"
        % ("ticket", "subject", "status", "priority",
           "channel", "assignee", "errors", "warnings",
           "score", "risk"))
    for entry in summary["per_ticket"]:
        lines.append(
            "%-8s %-24s %-8s %-8s %-10s %-14s %6d %8d %5d %-6s"
            % (entry["ticket"], entry["subject"][:24],
               entry["status"], entry["priority"],
               entry["channel"][:10],
               entry["assignee"][:14], entry["errors"],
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
        "tool": "gorgias-ticket-doctor",
        "version": VERSION,
        "as_of": as_of.strftime("%Y-%m-%dT%H:%M:%S"),
        "summary": summary,
        "findings": [item.as_dict() for item in findings],
    }
    return json.dumps(report, indent=2) + "\n"


def render_csv(findings):
    """Render findings as CSV, one finding per row."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["ticket", "code", "severity", "message"])
    for item in findings:
        writer.writerow([item.ticket, item.code,
                         item.severity, item.message])
    return buffer.getvalue()


def parse_as_of(text):
    """Parse an --as-of date into an aware datetime, or None."""
    if text is None:
        return datetime.now(timezone.utc)
    return parse_timestamp(text)


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="gorgias-ticket-doctor",
        description="Audit a Gorgias tickets CSV export "
                    "for unassigned, unreplied, stale, "
                    "snoozed-forever, duplicated, and "
                    "unhappy-but-closed tickets.")
    parser.add_argument("csv_file",
                        help="Gorgias tickets CSV to audit, "
                        "or - to read from stdin")
    parser.add_argument(
        "--format", choices=["text", "json", "csv"],
        default="text",
        help="report format; csv is one finding per row "
        "(default: text)")
    parser.add_argument(
        "--first-response-hours", type=float,
        default=DEFAULT_FIRST_RESPONSE_HOURS,
        help="an open ticket with no first response more "
        "than this many hours after creation is late "
        "(default: 4)")
    parser.add_argument(
        "--stale-days", type=int, default=DEFAULT_STALE_DAYS,
        help="an open or snoozed ticket with no activity "
        "for more than this many days is stale "
        "(default: 14)")
    parser.add_argument(
        "--dup-days", type=int, default=DEFAULT_DUP_DAYS,
        help="two not-closed tickets from the same "
        "customer with the same or near-same subject "
        "within this many days are duplicates "
        "(default: 7)")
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
        "--many-messages", type=int,
        default=DEFAULT_MANY_MESSAGES,
        help="an open ticket with at least this many "
        "messages is flagged; 0 switches the check off "
        "(default: 20)")
    parser.add_argument(
        "--as-of", default=None,
        help="date to compare created, updated, closed, "
        "and snooze dates against, for example "
        "2026-12-19 (default: now)")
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
                        version="gorgias-ticket-doctor "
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
            ("--many-messages", args.many_messages),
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
        "many_messages": args.many_messages,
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
    report_format = "json" if args.json else args.format
    if report_format == "json":
        report = render_json(summary, findings, as_of)
    elif report_format == "csv":
        report = render_csv(findings)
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
