#!/usr/bin/env python3
"""Offline auditor for an Intercom conversations CSV export,
with a focus on what the Fin AI agent actually did.

Zero dependencies, Python 3.9 or newer, standard library only.
Reads one conversation per row and reports the problems that
make Fin reporting hard to trust: Fin claiming a resolution the
customer rated badly, reopened, or marked not helpful; Fin
routing a conversation to support and nobody picking it up;
resolutions with no source content recorded; stale and aging
open conversations; unassigned work; CSAT ratings on
conversations nobody resolved; duplicate conversation ids; and
dates that contradict each other.

Intercom's own Fin reports show involvement and resolution
rates. They do not cross-check those numbers against CSAT,
reopens, assignees and dates in one pass, and they need a
workspace login. This tool works on the export file, offline,
in CI or in an agency script. No API key, no network: no
customer data leaves the machine.

Judgment calls, stated plainly: an assumed resolution counts
as resolved, because that is how Fin resolution rate is
usually quoted, but the report always prints confirmed and
assumed separately plus a confirmed-only rate, so the softer
half of the number is never hidden. A Fin resolution the
customer rated at or below the low CSAT threshold is an error,
not a warning, because it inflates the resolution rate with a
conversation the customer says went badly. Dates are judged at
day granularity, so a conversation closed earlier the same day
it was created is not flagged.
"""
import argparse
import csv
import io
import json
import math
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone

VERSION = "1.0.0"

# canonical field -> accepted header spellings (lowercase, with
# underscores, hyphens and dots already turned into spaces).
# Covers the Intercom conversations export labels and the
# snake_case shape an API or spreadsheet round-trip produces.
# Order matters: a column is claimed by the first field whose
# spelling matches it, so specific Fin fields come before the
# generic state, source and rating fields.
FIELD_HEADERS = {
    "conversation_id": ["conversation id", "id",
                        "intercom conversation id",
                        "conversation number", "ticket id",
                        "thread id"],
    "fin_involved": ["fin involved", "fin ai agent involved",
                     "fin ai involved", "ai agent involved",
                     "fin participated",
                     "fin ai agent participated",
                     "fin handled", "fin ai agent handled"],
    "fin_resolution": ["fin resolution",
                       "fin resolution state",
                       "fin ai agent resolution",
                       "fin outcome", "resolution state",
                       "ai resolution", "fin status",
                       "fin ai agent status",
                       "fin ai agent resolution state"],
    "fin_resolved": ["fin resolved", "resolved by fin",
                     "fin ai agent resolved", "ai resolved"],
    "fin_source": ["fin source", "fin sources",
                   "fin answer source", "answer source",
                   "sources used", "content used",
                   "fin content", "knowledge source",
                   "source article", "articles used",
                   "fin source content"],
    "fin_feedback": ["fin feedback", "ai feedback",
                     "answer feedback", "feedback",
                     "fin rating", "thumbs",
                     "fin answer feedback"],
    "csat": ["csat", "csat rating", "conversation rating",
             "conversation rating rating", "rating",
             "satisfaction rating", "customer satisfaction",
             "csat score", "rating score"],
    "created_at": ["created at", "created", "creation date",
                   "date created", "started at",
                   "conversation created at", "created date",
                   "created on"],
    "closed_at": ["closed at", "closed", "resolved at",
                  "resolution date", "closed date",
                  "date closed", "closed on"],
    "updated_at": ["updated at", "updated",
                   "last updated at", "last activity at",
                   "last activity", "modified at",
                   "last updated"],
    "first_response_at": ["first response at",
                          "first replied at",
                          "first response date",
                          "first response time at"],
    "state": ["state", "status", "conversation state",
              "conversation status"],
    "assignee": ["assignee", "assigned to", "admin assignee",
                 "teammate assignee", "owner", "assignee name",
                 "assigned admin", "assignee admin"],
    "team": ["team", "team assignee", "assigned team",
             "inbox", "team inbox", "group",
             "team assignee name"],
    "customer_email": ["customer email", "email",
                       "contact email", "user email",
                       "author email", "requester email"],
    "customer_name": ["customer name", "contact name",
                      "user name", "author name", "name"],
    "title": ["title", "subject", "conversation title"],
    "tags": ["tags", "tag", "labels", "conversation tags"],
    "channel": ["channel", "source", "conversation source",
                "source type", "medium"],
    "priority": ["priority", "is priority", "urgent",
                 "priority flag"],
    "reopened_count": ["reopened count", "reopen count",
                       "reopens", "times reopened",
                       "number of reopens", "reopened",
                       "reopenings"],
    "message_count": ["message count", "messages",
                      "conversation parts", "parts count",
                      "number of messages"],
    "first_response_time": [
        "first response time", "time to first response",
        "first response minutes",
        "first response time minutes",
        "first response time seconds",
        "first response time hours",
        "first response seconds", "first response hours",
        "response time"],
    "resolution_time": ["resolution time", "time to close",
                        "time to resolution", "close time",
                        "resolution minutes",
                        "resolution time minutes",
                        "resolution time seconds",
                        "resolution time hours",
                        "resolution hours"],
}
REQUIRED_FIELDS = ["conversation_id"]
DATE_FIELDS = ["created_at", "closed_at", "updated_at",
               "first_response_at"]
# Optional columns whose absence is worth naming in the report
# because a whole family of checks switches off with them.
SKIPPABLE_FIELDS = [f for f in FIELD_HEADERS
                    if f not in REQUIRED_FIELDS
                    and f not in ("title", "customer_name",
                                  "fin_resolved",
                                  "first_response_at")]

# Fin resolution values, normalised to lowercase with single
# spaces. Confirmed means the customer said it was resolved.
# Assumed means Fin answered and the customer went quiet.
# Routed means Fin handed the conversation to a human team.
FIN_RESOLUTION_ALIASES = {
    "confirmed resolution": "confirmed",
    "confirmed": "confirmed",
    "resolved confirmed": "confirmed",
    "fin confirmed resolution": "confirmed",
    "assumed resolution": "assumed",
    "assumed": "assumed",
    "resolved assumed": "assumed",
    "fin assumed resolution": "assumed",
    "resolved": "resolved",
    "fin resolved": "resolved",
    "resolution": "resolved",
    "routed to support": "routed",
    "routed to team": "routed",
    "routed": "routed",
    "escalated": "routed",
    "handed off": "routed",
    "handoff": "routed",
    "transferred to support": "routed",
    "routed to human": "routed",
    "unresolved": "unresolved",
    "not resolved": "unresolved",
    "no resolution": "unresolved",
    "unanswered": "unanswered",
    "no answer": "unanswered",
    "negative feedback": "negative_feedback",
}
FIN_RESOLVED_STATES = {"confirmed", "assumed", "resolved"}
FIN_ROUTED_STATES = {"routed"}

# Conversation states. Snoozed counts as open for ownership,
# but a snooze is deliberate, so stale and aging checks skip
# snoozed conversations.
STATE_ALIASES = {
    "open": "open", "opened": "open", "active": "open",
    "pending": "open", "new": "open", "in progress": "open",
    "snoozed": "snoozed", "snooze": "snoozed",
    "closed": "closed", "resolved": "closed",
    "solved": "closed", "done": "closed",
    "completed": "closed",
}

TRUE_VALUES = {"true", "yes", "y", "1", "involved", "resolved"}
FALSE_VALUES = {"false", "no", "n", "0", "not involved",
                "not resolved"}

FEEDBACK_ALIASES = {
    "positive": "positive", "helpful": "positive",
    "thumbs up": "positive", "up": "positive",
    "good": "positive", "satisfied": "positive",
    "negative": "negative", "not helpful": "negative",
    "thumbs down": "negative", "down": "negative",
    "bad": "negative", "dissatisfied": "negative",
}

PRIORITY_HIGH = {"true", "yes", "y", "1", "urgent", "high",
                 "priority", "critical"}
PRIORITY_NORMAL = {"false", "no", "n", "0", "normal", "low",
                   "medium", "standard"}

EMAIL_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")


class UsageError(Exception):
    pass


def normalize_value(raw):
    """Lowercase, fold underscores and hyphens to spaces, and
    collapse runs of whitespace, so "Routed_to-Support" and
    "routed to support" read the same."""
    text = (raw or "").strip().lower()
    text = text.replace("_", " ").replace("-", " ")
    return re.sub(r"[\t\n\v\f\r \x1c-\x1f\x85\xa0"
                  r"\u1680\u2000-\u200a\u2028\u2029"
                  r"\u202f\u205f\u3000]+", " ", text).strip()


def normalize_header(raw):
    text = (raw or "").strip().lower()
    for ch in "_-./()":
        text = text.replace(ch, " ")
    return re.sub(r"[\t\n\v\f\r \x1c-\x1f\x85\xa0"
                  r"\u1680\u2000-\u200a\u2028\u2029"
                  r"\u202f\u205f\u3000]+", " ", text).strip()


def parse_bool(raw):
    """Return True, False, or None for blank or unknown."""
    text = normalize_value(raw)
    if not text:
        return None
    if text in TRUE_VALUES:
        return True
    if text in FALSE_VALUES:
        return False
    return None


def parse_state(raw):
    """Return "open", "snoozed", "closed", or None."""
    return STATE_ALIASES.get(normalize_value(raw))


def parse_fin_resolution(raw):
    """Return the canonical Fin outcome, or None."""
    return FIN_RESOLUTION_ALIASES.get(normalize_value(raw))


def parse_feedback(raw):
    return FEEDBACK_ALIASES.get(normalize_value(raw))


def parse_priority(raw):
    """Return True for priority, False for normal, None for
    blank or unknown."""
    text = normalize_value(raw)
    if not text:
        return None
    if text in PRIORITY_HIGH:
        return True
    if text in PRIORITY_NORMAL:
        return False
    return None


def parse_csat(raw):
    """Return a float rating, or None when blank or unreadable.

    Accepts "5", "4.5", "5/5" and "4 stars". Range checking is
    the caller's job, so "7" parses here and is flagged there.
    """
    text = (raw or "").strip()
    if not text:
        return None
    match = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*(?:/\s*5|stars?)?$",
                     text, flags=re.IGNORECASE)
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def parse_count(raw):
    """Return an int count, or None when blank or unreadable.
    Negative values parse so the caller can flag them."""
    text = (raw or "").strip()
    if not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", text):
        return None
    value = float(text)
    if not math.isfinite(value) or value != int(value):
        return None
    return int(value)


def parse_duration_minutes(raw, unit_hint="minutes"):
    """Return a duration in minutes as a float, or None.

    A plain number is read in the unit the header names
    (minutes unless the header says seconds or hours).
    Duration strings carry their own units: "1h 30m",
    "90 min", "2 hours", "45s" and clock form "02:30:00".
    Negative values parse so the caller can flag them.
    """
    text = (raw or "").strip().lower()
    if not text:
        return None
    clock = re.fullmatch(r"(-?)([0-9]+):([0-9]{2})(?::([0-9]{2}))?",
                         text)
    if clock:
        sign = -1 if clock.group(1) else 1
        try:
            hours = int(clock.group(2))
            minutes = int(clock.group(3))
            seconds = int(clock.group(4) or 0)
            result = sign * (hours * 60 + minutes
                             + seconds / 60.0)
        except (ValueError, OverflowError):
            return None
        return result if math.isfinite(result) else None
    if re.fullmatch(
            r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
            r"(?:[eE][+-]?[0-9]+)?", text):
        value = float(text)
    else:
        value = None
    if value is not None:
        if unit_hint == "seconds":
            result = value / 60.0
        elif unit_hint == "hours":
            result = value * 60.0
        else:
            result = value
        return result if math.isfinite(result) else None
    total = 0.0
    rest = text
    pattern = re.compile(
        r"(-?[0-9]+(?:\.[0-9]+)?)\s*"
        r"(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b")
    found = False
    for match in pattern.finditer(text):
        found = True
        amount = float(match.group(1))
        unit = match.group(2)
        if unit.startswith("h"):
            total += amount * 60.0
        elif unit.startswith("s"):
            total += amount / 60.0
        else:
            total += amount
        rest = rest.replace(match.group(0), " ", 1)
    if not found or rest.strip(" ,"):
        return None
    return total if math.isfinite(total) else None


def unit_hint_for(header_spelling):
    if header_spelling and "second" in header_spelling:
        return "seconds"
    if header_spelling and "hour" in header_spelling:
        return "hours"
    return "minutes"


def parse_date(raw):
    """Return a date or None. Accepts ISO dates and datetimes,
    common dashboard formats and epoch seconds or
    milliseconds. Judged at day granularity."""
    text = (raw or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{13}", text):
        text = str(int(text) // 1000)
    if re.fullmatch(r"\d{10}(\.\d+)?", text):
        try:
            return datetime.fromtimestamp(
                float(text), tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    cleaned = text.replace("T", " ").replace("Z", "").strip()
    cleaned = re.sub(r"\s+[+-]\d{2}:?\d{2}$", "", cleaned)
    cleaned = re.sub(r"\s+(AM|PM)$", "", cleaned,
                     flags=re.IGNORECASE)
    cleaned = re.sub(r"\.\d+$", "", cleaned)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                "%Y-%m-%d", "%m/%d/%Y %H:%M", "%m/%d/%Y",
                "%d/%m/%Y", "%b %d, %Y", "%B %d, %Y",
                "%d %b %Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def email_problem(email):
    """Return a short problem string, or None if the address
    is syntactically plausible. Syntax only: it cannot prove
    a mailbox exists, and does not try to."""
    text = (email or "").strip()
    if not text:
        return "blank"
    if len(text) > 254:
        return "longer than 254 characters"
    if text.count("@") != 1:
        return "does not contain exactly one @"
    local, domain = text.rsplit("@", 1)
    if not local or len(local) > 64:
        return "local part is blank or longer than 64 characters"
    if local.startswith(".") or local.endswith("."):
        return "local part starts or ends with a dot"
    if ".." in text:
        return "contains consecutive dots"
    if not EMAIL_RE.match(text):
        return "does not match a valid address shape"
    tld = domain.rsplit(".", 1)[-1]
    if len(tld) < 2 or not tld.isalpha():
        return "top level domain %r is not plausible" % tld
    return None


class Finding:
    def __init__(self, severity, code, row, conversation,
                 message, fix):
        self.severity = severity
        self.code = code
        self.row = row
        self.conversation = conversation
        self.message = message
        self.fix = fix

    def as_dict(self):
        return {"severity": self.severity, "code": self.code,
                "row": self.row,
                "conversation": self.conversation,
                "message": self.message, "fix": self.fix}


def conversation_label(row):
    cid = (row.get("conversation_id") or "").strip()
    if cid:
        return cid
    return "(row %d)" % row["_row"]


def prepare(rows, opts):
    """Parse every typed field once per row.

    Mutates each row with _dates, _state ("open", "closed" or
    None, with _snoozed kept apart), _fin_involved,
    _fin_resolution, _fin_resolved_flag, _fin_involved_effective
    and _fin_resolved_effective, _csat, _reopened,
    _message_count, _first_response_minutes,
    _resolution_minutes, _feedback, _priority and _as_of.
    Returns (as_of, source).

    The as-of date defaults to the newest date in the file, so
    the same export always audits the same way. --as-of
    overrides it. Only when the file has no readable date at
    all does the tool fall back to today, and it says so.
    """
    newest = None
    for r in rows:
        r["_dates"] = {}
        for field in DATE_FIELDS:
            parsed = parse_date(r.get(field))
            r["_dates"][field] = parsed
            if parsed is not None and \
                    (newest is None or parsed > newest):
                newest = parsed
        state = parse_state(r.get("state"))
        r["_state_raw"] = normalize_value(r.get("state"))
        r["_snoozed"] = state == "snoozed"
        r["_state"] = "open" if state == "snoozed" else state
        r["_fin_involved"] = parse_bool(r.get("fin_involved"))
        r["_fin_resolution_raw"] = normalize_value(
            r.get("fin_resolution"))
        r["_fin_resolution"] = parse_fin_resolution(
            r.get("fin_resolution"))
        r["_fin_resolved_flag"] = parse_bool(
            r.get("fin_resolved"))
        # A recorded Fin outcome means Fin was involved, even
        # when the involved flag is blank. An explicit false
        # flag beside an outcome is a contradiction, flagged
        # in audit(), but the conversation still counts as
        # Fin involved so the rates stay honest.
        r["_fin_involved_effective"] = bool(
            r["_fin_involved"] or r["_fin_resolution"]
            or r["_fin_resolved_flag"])
        r["_fin_resolved_effective"] = bool(
            r["_fin_resolution"] in FIN_RESOLVED_STATES
            or r["_fin_resolved_flag"])
        r["_csat_raw"] = (r.get("csat") or "").strip()
        r["_csat"] = parse_csat(r.get("csat"))
        r["_reopened"] = parse_count(r.get("reopened_count"))
        r["_message_count"] = parse_count(
            r.get("message_count"))
        r["_first_response_minutes"] = parse_duration_minutes(
            r.get("first_response_time"),
            unit_hint=opts.get("first_response_unit", "minutes"))
        r["_resolution_minutes"] = parse_duration_minutes(
            r.get("resolution_time"),
            unit_hint=opts.get("resolution_unit", "minutes"))
        r["_feedback_raw"] = normalize_value(
            r.get("fin_feedback"))
        r["_feedback"] = parse_feedback(r.get("fin_feedback"))
        r["_priority_raw"] = normalize_value(r.get("priority"))
        r["_priority"] = parse_priority(r.get("priority"))
    if opts.get("as_of") is not None:
        as_of, source = opts["as_of"], "--as-of flag"
    elif newest is not None:
        as_of = newest
        source = "newest date in file"
    else:
        as_of, source = date.today(), "today (no dates in file)"
    for r in rows:
        r["_as_of"] = as_of
        r["_as_of_source"] = source
    return as_of, source


# Finding codes that put a conversation on the human review
# list written by --review-out: Fin outcomes a person should
# read, and open work nobody is moving.
REVIEW_CODES = {
    "fin_resolved_low_csat", "fin_resolved_reopened",
    "fin_resolved_negative_feedback", "fin_routed_unassigned",
    "stale_open", "escalated_aging", "unassigned_open",
}


def audit(rows, opts=None):
    """rows: list of dicts keyed by canonical field, with _row.

    Returns findings. Also prepares rows in place (see prepare)
    so summarize() can reuse the parsed values.
    """
    opts = dict(opts or {})
    opts.setdefault("stale_days", 7)
    opts.setdefault("escalation_days", 3)
    opts.setdefault("first_response_sla_minutes", 240)
    opts.setdefault("low_csat_threshold", 2)
    opts.setdefault("as_of", None)
    opts.setdefault("first_response_unit", "minutes")
    opts.setdefault("resolution_unit", "minutes")
    for field in FIELD_HEADERS:
        if field != "conversation_id":
            opts.setdefault("has_" + field + "_column", True)
    findings = []

    def add(sev, code, row, label, msg, fix):
        findings.append(Finding(sev, code, row, label, msg,
                                fix))

    as_of, _source = prepare(rows, opts)
    has = lambda field: opts["has_" + field + "_column"]

    seen_ids = {}
    for r in rows:
        row = r["_row"]
        label = conversation_label(r)
        cid = (r.get("conversation_id") or "").strip()
        state = r["_state"]
        is_open = state == "open"
        is_closed = state == "closed"
        assignee = (r.get("assignee") or "").strip()
        team = (r.get("team") or "").strip()
        created = r["_dates"]["created_at"]
        closed = r["_dates"]["closed_at"]
        updated = r["_dates"]["updated_at"]
        first_at = r["_dates"]["first_response_at"]
        fin_resolved = r["_fin_resolved_effective"]
        fin_routed = r["_fin_resolution"] in FIN_ROUTED_STATES
        csat = r["_csat"]
        csat_valid = csat is not None and 1 <= csat <= 5

        if r.get("_extra_cells"):
            add("error", "bad_row", row, label,
                "Row has %d more cell(s) than the header; an "
                "unquoted comma has shifted the columns"
                % r["_extra_cells"],
                "Quote fields that contain commas and "
                "re-export.")

        # Identity: one row per conversation, with an id.
        if not cid:
            add("error", "missing_conversation_id", row, label,
                "Conversation has no id",
                "Without an id the row cannot be matched back "
                "to Intercom or deduplicated. Re-export with "
                "the conversation id column filled.")
        elif cid in seen_ids:
            add("error", "duplicate_conversation_id", row, label,
                "Conversation id %s already appears on row %d"
                % (cid, seen_ids[cid]["_row"]),
                "The same conversation counted twice inflates "
                "volume and every Fin rate. Deduplicate the "
                "export on conversation id before reporting.")
        else:
            seen_ids[cid] = r

        # State: present, recognised, and agreeing with the
        # closed date.
        if has("state"):
            if not r["_state_raw"]:
                add("warning", "missing_state", row, label,
                    "Conversation has no state",
                    "Open and closed counts, and every aging "
                    "check, depend on state. Fill it from the "
                    "source system.")
            elif state is None:
                add("warning", "unknown_state", row, label,
                    "State %r is not open, snoozed or closed"
                    % (r.get("state") or "").strip(),
                    "Check for a custom state or a typo. Until "
                    "it maps to open or closed, aging and "
                    "ownership checks skip this row.")
        if is_open and closed is not None:
            add("warning", "open_with_closed_date", row, label,
                "State is %s but a closed date of %s is set"
                % ("snoozed" if r["_snoozed"] else "open",
                   closed.isoformat()),
                "Either the conversation was reopened and the "
                "closed date is stale, or it is closed and "
                "the state is. Fix whichever is wrong so "
                "resolution reporting agrees with the queue.")
        if is_closed and has("closed_at") and closed is None \
                and not (r.get("closed_at") or "").strip():
            add("warning", "closed_without_closed_date", row,
                label,
                "Conversation is closed but has no closed date",
                "Time to close and closed-per-day reporting "
                "miss this row. Backfill the closed date.")

        # Fin fields: values this tool recognises, and flags
        # that agree with each other.
        if has("fin_involved") \
                and (r.get("fin_involved") or "").strip() \
                and r["_fin_involved"] is None:
            add("warning", "unknown_fin_involved_value", row,
                label,
                "Fin involved value %r is not true or false"
                % (r.get("fin_involved") or "").strip(),
                "Use a plain true or false so involvement "
                "rate is counted the same way everywhere.")
        if has("fin_resolution") and r["_fin_resolution_raw"] \
                and r["_fin_resolution"] is None:
            add("warning", "unknown_fin_resolution", row, label,
                "Fin resolution %r is not a value this tool "
                "recognises"
                % (r.get("fin_resolution") or "").strip(),
                "Expected confirmed resolution, assumed "
                "resolution, routed to support, unresolved "
                "or similar. Check for a typo or a custom "
                "value that splits the outcome reporting.")
        if r["_fin_involved"] is False and (
                r["_fin_resolution"] is not None
                or r["_fin_resolved_flag"]):
            add("error", "fin_resolution_without_involvement",
                row, label,
                "Fin involved is false but a Fin outcome of "
                "%r is recorded"
                % ((r.get("fin_resolution") or "").strip()
                   or "resolved"),
                "One of the two fields is wrong, and either "
                "way the involvement and resolution rates "
                "are off. Fix the flag or clear the outcome.")
        if r["_fin_resolved_flag"] is False and \
                r["_fin_resolution"] in FIN_RESOLVED_STATES:
            add("error", "fin_resolution_flag_contradiction",
                row, label,
                "Fin resolution is %s but the resolved-by-Fin "
                "flag is false" % r["_fin_resolution"],
                "The two fields disagree about whether Fin "
                "resolved this. Pick the true one so the "
                "resolution rate can be trusted.")
        elif r["_fin_resolved_flag"] is True and \
                r["_fin_resolution"] is not None and \
                r["_fin_resolution"] not in FIN_RESOLVED_STATES:
            add("error", "fin_resolution_flag_contradiction",
                row, label,
                "Resolved-by-Fin flag is true but Fin "
                "resolution is %s" % r["_fin_resolution"],
                "A routed or unresolved conversation cannot "
                "also be resolved by Fin. Fix the flag or "
                "the outcome.")
        if r["_fin_involved_effective"] and is_closed \
                and has("fin_resolution") \
                and not r["_fin_resolution_raw"] \
                and not r["_fin_resolved_flag"]:
            add("warning", "fin_involved_no_outcome", row, label,
                "Fin was involved and the conversation is "
                "closed, but no Fin outcome is recorded",
                "Missing outcomes understate the resolution "
                "rate and hide routed work. Record confirmed, "
                "assumed or routed for every Fin conversation.")

        # CSAT: readable, in range, and only where somebody
        # actually resolved something.
        if has("csat") and r["_csat_raw"]:
            if csat is None:
                add("error", "invalid_csat", row, label,
                    "CSAT value %r is not a 1 to 5 rating"
                    % r["_csat_raw"],
                    "Export the numeric rating so satisfaction "
                    "can be averaged and compared.")
            elif not csat_valid:
                add("error", "invalid_csat", row, label,
                    "CSAT rating %s is outside the 1 to 5 range"
                    % r["_csat_raw"],
                    "A rating outside 1 to 5 is a scale mix-up "
                    "or a shifted column. Fix it before it "
                    "skews the average.")
            elif is_open and not fin_resolved:
                add("warning", "csat_without_resolution", row,
                    label,
                    "CSAT rating %s on a conversation that is "
                    "still open and not resolved by Fin"
                    % r["_csat_raw"],
                    "A rating before resolution usually means "
                    "the conversation was reopened after "
                    "rating, or the rating belongs to an "
                    "earlier close. Check before counting it "
                    "as satisfaction with the final outcome.")

        # The Fin quality cross-checks: a claimed resolution
        # the customer then rated badly, reopened, or marked
        # not helpful is not a resolution.
        if fin_resolved and csat_valid \
                and csat <= opts["low_csat_threshold"]:
            add("error", "fin_resolved_low_csat", row, label,
                "Fin counts this as resolved (%s) but the "
                "customer rated it %s"
                % (r["_fin_resolution"] or "resolved",
                   r["_csat_raw"]),
                "Read the conversation. Either Fin's answer "
                "missed and the resolution should not count, "
                "or the customer needed a human sooner. "
                "These rows are where the resolution rate "
                "and the customer experience disagree.")
        reopened = r["_reopened"]
        if fin_resolved and reopened is not None \
                and reopened > 0:
            add("warning", "fin_resolved_reopened", row, label,
                "Fin counts this as resolved but the "
                "conversation was reopened %d time(s)"
                % reopened,
                "A reopen after a Fin resolution usually "
                "means the answer did not hold. Sample these "
                "to find the topics Fin closes too early.")
        if has("fin_feedback") and r["_feedback_raw"] \
                and r["_feedback"] is None:
            add("warning", "unknown_fin_feedback", row, label,
                "Fin feedback value %r is not positive or "
                "negative" % (r.get("fin_feedback") or "").strip(),
                "Use a plain positive or negative value so "
                "answer feedback can be counted.")
        if fin_resolved and r["_feedback"] == "negative":
            add("warning", "fin_resolved_negative_feedback",
                row, label,
                "Fin counts this as resolved but the customer "
                "marked the answer not helpful",
                "Negative feedback on a counted resolution "
                "is the clearest sign the answer missed. "
                "Review the source content Fin used.")
        if fin_resolved and has("fin_source") \
                and not (r.get("fin_source") or "").strip():
            add("warning", "fin_resolved_no_source", row, label,
                "Fin resolved this but no source content is "
                "recorded",
                "A resolution with no source cannot be "
                "audited or improved. Record which article "
                "or content Fin answered from.")
        if fin_resolved and is_open:
            add("warning", "fin_resolved_still_open", row, label,
                "Fin counts this as resolved but the "
                "conversation is still open",
                "Either the customer came back and it should "
                "no longer count as resolved, or nobody "
                "closed it. Close it or clear the outcome.")

        # Ownership: open work needs a person, a team, and
        # above all a routed escalation must land somewhere.
        if is_open and (has("assignee") or has("team")):
            if has("assignee"):
                unassigned = not assignee
            else:
                unassigned = not team
            if unassigned:
                add("warning", "unassigned_open", row, label,
                    "Open conversation has no assignee%s"
                    % (" (team %r is set)" % team
                       if team and has("assignee") else ""),
                    "Unassigned open work waits until somebody "
                    "notices it. Assign a teammate or route "
                    "it through an assignment rule.")
            if has("team") and not team:
                add("warning", "missing_team", row, label,
                    "Open conversation has no team",
                    "Without a team the conversation falls out "
                    "of team queues and team reporting. Set "
                    "the team inbox it belongs to.")
        if fin_routed and is_open \
                and (has("assignee") or has("team")) \
                and not assignee and not team:
            add("error", "fin_routed_unassigned", row, label,
                "Fin routed this to support but it is open "
                "with no assignee and no team",
                "This is a dropped escalation: Fin decided a "
                "human was needed and nobody picked it up. "
                "Assign it now and check the routing rule "
                "that left it unowned.")

        # Dates: shape, future dates and impossible order.
        for field in DATE_FIELDS:
            raw = (r.get(field) or "").strip()
            if not raw or not has(field):
                continue
            parsed = r["_dates"][field]
            label_field = field.replace("_at", "").replace(
                "_", " ")
            if parsed is None:
                add("warning", "invalid_date", row, label,
                    "%s value %r is not a date this tool can "
                    "read" % (label_field, raw),
                    "Export ISO dates so aging can be judged.")
            elif parsed > as_of:
                add("warning", "future_date", row, label,
                    "%s date %s is after the as-of date %s"
                    % (label_field, parsed.isoformat(),
                       as_of.isoformat()),
                    "A future date hides aging. Check the "
                    "export timezone and any hand-edited "
                    "dates.")
        if has("created_at") and created is None \
                and not (r.get("created_at") or "").strip():
            add("warning", "missing_created_date", row, label,
                "Conversation has no created date, so its age "
                "cannot be judged",
                "Without a created date an old conversation "
                "looks new. Re-export with the created date "
                "filled.")
        if created is not None and closed is not None \
                and closed < created:
            add("error", "closed_before_created", row, label,
                "Closed date %s is before the created date %s"
                % (closed.isoformat(), created.isoformat()),
                "The dates were merged from another "
                "conversation or edited. Time to close on "
                "this row is meaningless until fixed.")
        if created is not None and updated is not None \
                and updated < created:
            add("warning", "updated_before_created", row, label,
                "Updated date %s is before the created date %s"
                % (updated.isoformat(), created.isoformat()),
                "Check for merged or hand-edited dates; "
                "staleness judged from the updated date "
                "will be wrong.")
        if created is not None and first_at is not None \
                and first_at < created:
            add("warning", "first_response_before_created",
                row, label,
                "First response date %s is before the created "
                "date %s" % (first_at.isoformat(),
                             created.isoformat()),
                "The first response cannot precede the "
                "conversation. Check the export fields.")

        # Aging: stale open work, and escalated or priority
        # work that has been open too long. Snoozed rows are
        # deliberately paused and skipped.
        if is_open and not r["_snoozed"]:
            last_touch = updated or created
            if last_touch is not None:
                idle = (as_of - last_touch).days
                if idle >= opts["stale_days"]:
                    add("warning", "stale_open", row, label,
                        "Open with no update since %s, %d "
                        "days before the as-of date (window "
                        "%d days)"
                        % (last_touch.isoformat(), idle,
                           opts["stale_days"]),
                        "The customer is waiting or has given "
                        "up. Reply, snooze with a reason, or "
                        "close it.")
            if created is not None and (
                    fin_routed or r["_priority"]):
                age = (as_of - created).days
                if age >= opts["escalation_days"]:
                    why = ("Fin routed it to support"
                           if fin_routed else "it is priority")
                    add("warning", "escalated_aging", row, label,
                        "Open for %d days and %s (window %d "
                        "days)" % (age, why,
                                   opts["escalation_days"]),
                        "Escalated and priority conversations "
                        "aging in the queue are the ones "
                        "customers escalate again, louder. "
                        "Work it or set an owner and a date.")

        # Customer identity.
        if has("customer_email"):
            email = (r.get("customer_email") or "").strip()
            if not email:
                add("warning", "missing_customer_email", row,
                    label,
                    "Conversation has no customer email",
                    "Without an email the conversation cannot "
                    "be matched to a contact or company. "
                    "Backfill it from the contact record.")
            else:
                problem = email_problem(email)
                if problem:
                    add("warning", "invalid_customer_email",
                        row, label,
                        "Customer email %r is not a valid "
                        "address (%s)" % (email, problem),
                        "Fix the address so replies and CSAT "
                        "surveys reach the customer.")

        # Reporting hygiene.
        if has("tags") and not (r.get("tags") or "").strip():
            add("warning", "missing_tags", row, label,
                "Conversation has no tags",
                "Untagged conversations disappear from topic "
                "reporting, which is where Fin training "
                "priorities come from. Tag the topic.")
        if has("priority") and r["_priority_raw"] \
                and r["_priority"] is None:
            add("warning", "unknown_priority_value", row, label,
                "Priority value %r is not recognised"
                % (r.get("priority") or "").strip(),
                "Use true or false, or a plain high or "
                "normal, so priority queues filter the same "
                "way everywhere.")

        # Counts and durations: readable, not negative, and
        # agreeing with the state.
        for field, value in (
                ("reopened_count", reopened),
                ("message_count", r["_message_count"])):
            raw = (r.get(field) or "").strip()
            if has(field) and raw and value is None:
                add("error", "invalid_number", row, label,
                    "%s value %r is not a whole number"
                    % (field.replace("_", " "), raw),
                    "Export plain counts so reopens and "
                    "volume can be totalled.")
            elif value is not None and value < 0:
                add("error", "invalid_number", row, label,
                    "%s is negative (%d)"
                    % (field.replace("_", " "), value),
                    "A negative count is a broken export or "
                    "a shifted column. Fix it at the source.")
        if reopened is not None and reopened >= 2:
            add("warning", "reopened_multiple", row, label,
                "Conversation was reopened %d times" % reopened,
                "Repeated reopens mean the fix is not "
                "holding. Read the thread for the root "
                "cause instead of closing it again.")
        if r["_message_count"] == 0:
            add("warning", "zero_messages", row, label,
                "Conversation has zero messages",
                "An empty conversation is a broken import "
                "or a deleted thread. Remove it from volume "
                "reporting.")
        first_minutes = r["_first_response_minutes"]
        if has("first_response_time"):
            raw = (r.get("first_response_time") or "").strip()
            if raw and first_minutes is None:
                add("error", "invalid_number", row, label,
                    "first response time value %r is not a "
                    "duration this tool can read" % raw,
                    "Export minutes, or a duration like "
                    "1h 30m, so response time can be judged.")
            elif first_minutes is not None \
                    and first_minutes < 0:
                add("error", "invalid_number", row, label,
                    "first response time is negative (%s)"
                    % raw,
                    "A negative duration is a broken export. "
                    "Fix it at the source.")
            elif first_minutes is not None and \
                    first_minutes > \
                    opts["first_response_sla_minutes"]:
                add("warning", "slow_first_response", row, label,
                    "First response took %s minutes, past the "
                    "%d minute target"
                    % (format(first_minutes, ".0f"),
                       opts["first_response_sla_minutes"]),
                    "Slow first responses are where CSAT is "
                    "lost before help even starts. Check "
                    "coverage for the hour this arrived.")
            elif not raw and not fin_resolved and (
                    is_closed or assignee):
                add("warning", "missing_first_response", row,
                    label,
                    "No first response time recorded on a %s "
                    "conversation"
                    % ("closed" if is_closed else "assigned"),
                    "Missing response times flatter the "
                    "average. Record the first human or Fin "
                    "response for every conversation.")
        resolution_minutes = r["_resolution_minutes"]
        if has("resolution_time"):
            raw = (r.get("resolution_time") or "").strip()
            if raw and resolution_minutes is None:
                add("error", "invalid_number", row, label,
                    "resolution time value %r is not a "
                    "duration this tool can read" % raw,
                    "Export minutes, or a duration like "
                    "2h 15m, so time to close can be judged.")
            elif resolution_minutes is not None \
                    and resolution_minutes < 0:
                add("error", "invalid_number", row, label,
                    "resolution time is negative (%s)" % raw,
                    "A negative duration is a broken export. "
                    "Fix it at the source.")
            elif is_open and resolution_minutes:
                add("warning", "resolution_time_on_open", row,
                    label,
                    "Resolution time of %s minutes on a "
                    "conversation that is still open"
                    % format(resolution_minutes, ".0f"),
                    "Either it was reopened after closing or "
                    "the duration belongs to an earlier "
                    "close. Time to close reporting will "
                    "count it twice if left.")

    return findings


def review_candidates(rows, findings):
    """Conversations to write to --review-out: one entry per
    conversation id with the finding codes that put it there.
    Nothing is sent anywhere; the file is a reading list for
    a human."""
    by_row = {r["_row"]: r for r in rows}
    picked = {}
    for f in findings:
        if f.code not in REVIEW_CODES:
            continue
        r = by_row.get(f.row)
        if r is None:
            continue
        cid = (r.get("conversation_id") or "").strip()
        if not cid:
            continue
        entry = picked.setdefault(
            cid, {"conversation_id": cid, "row": f.row,
                  "codes": []})
        if f.code not in entry["codes"]:
            entry["codes"].append(f.code)
    return [picked[k] for k in sorted(picked)]


def _percent(part, whole):
    if not whole:
        return None
    return format(100.0 * part / whole, ".1f")


def summarize(rows, findings, opts=None):
    opts = dict(opts or {})
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    denom = max(len(rows), 1)
    health = max(0, 100 - (100 * len(errors)
                           + 20 * len(warnings)) // denom)
    if rows:
        as_of = rows[0]["_as_of"]
        as_of_source = rows[0]["_as_of_source"]
    elif opts.get("as_of") is not None:
        as_of, as_of_source = opts["as_of"], "--as-of flag"
    else:
        as_of, as_of_source = date.today(), "today (no rows)"

    open_rows = [r for r in rows if r["_state"] == "open"]
    closed_rows = [r for r in rows if r["_state"] == "closed"]
    snoozed = [r for r in rows if r["_snoozed"]]
    fin_involved = [r for r in rows
                    if r["_fin_involved_effective"]]
    fin_resolved = [r for r in rows
                    if r["_fin_resolved_effective"]]
    confirmed = [r for r in rows
                 if r["_fin_resolution"] == "confirmed"]
    assumed = [r for r in rows
               if r["_fin_resolution"] == "assumed"]
    routed = [r for r in rows
              if r["_fin_resolution"] in FIN_ROUTED_STATES]
    rated = [r for r in rows if r["_csat"] is not None
             and 1 <= r["_csat"] <= 5]
    low_threshold = opts.get("low_csat_threshold", 2)
    low_csat = [r for r in rated if r["_csat"] <= low_threshold]
    positive_csat = [r for r in rated if r["_csat"] >= 4]
    csat_average = None
    if rated:
        csat_average = format(
            sum(r["_csat"] for r in rated) / len(rated), ".2f")
    reopened_rows = [r for r in rows
                     if r["_reopened"] and r["_reopened"] > 0]
    total_reopens = sum(r["_reopened"] for r in reopened_rows)
    first_times = [r["_first_response_minutes"] for r in rows
                   if r["_first_response_minutes"] is not None
                   and r["_first_response_minutes"] >= 0]
    resolution_times = [r["_resolution_minutes"] for r in rows
                        if r["_resolution_minutes"] is not None
                        and r["_resolution_minutes"] >= 0]
    unassigned_open = [
        r for r in open_rows
        if not (r.get("assignee") or "").strip()
        and not (r.get("team") or "").strip()]

    by_code = Counter(f.code for f in findings)
    states = Counter(
        "snoozed" if r["_snoozed"]
        else (r["_state"] or "(blank or unknown)")
        for r in rows)
    fin_outcomes = Counter(
        r["_fin_resolution"] or "(none recorded)"
        for r in fin_involved)
    teams = Counter((r.get("team") or "").strip() or "(blank)"
                    for r in rows)
    assignees = Counter(
        (r.get("assignee") or "").strip() or "(blank)"
        for r in rows)
    channels = Counter(
        (r.get("channel") or "").strip() or "(blank)"
        for r in rows)
    skipped = [f for f in SKIPPABLE_FIELDS
               if not opts.get("has_" + f + "_column", True)]
    candidates = review_candidates(rows, findings)
    return {
        "conversations": len(rows),
        "errors": len(errors), "warnings": len(warnings),
        "health_score": health,
        "as_of": as_of.isoformat() if as_of else None,
        "as_of_source": as_of_source,
        "stale_days": opts.get("stale_days", 7),
        "escalation_days": opts.get("escalation_days", 3),
        "first_response_sla_minutes": opts.get(
            "first_response_sla_minutes", 240),
        "low_csat_threshold": low_threshold,
        "open": len(open_rows), "closed": len(closed_rows),
        "snoozed": len(snoozed),
        "fin_involved": len(fin_involved),
        "fin_involvement_rate_percent": _percent(
            len(fin_involved), len(rows)),
        "fin_resolved": len(fin_resolved),
        "fin_confirmed": len(confirmed),
        "fin_assumed": len(assumed),
        "fin_routed": len(routed),
        "fin_resolution_rate_percent": _percent(
            len(fin_resolved), len(fin_involved)),
        "fin_confirmed_only_rate_percent": _percent(
            len(confirmed), len(fin_involved)),
        "fin_deflection_rate_percent": _percent(
            len(fin_resolved), len(rows)),
        "csat_rated": len(rated),
        "csat_average": csat_average,
        "csat_positive_percent": _percent(
            len(positive_csat), len(rated)),
        "csat_low": len(low_csat),
        "reopened_conversations": len(reopened_rows),
        "total_reopens": total_reopens,
        "unassigned_open": len(unassigned_open),
        "stale_open": by_code.get("stale_open", 0),
        "escalated_aging": by_code.get("escalated_aging", 0),
        "first_response_average_minutes": (
            format(sum(first_times) / len(first_times), ".1f")
            if first_times else None),
        "first_response_median_minutes": (
            format(statistics.median(first_times), ".1f")
            if first_times else None),
        "resolution_average_minutes": (
            format(sum(resolution_times)
                   / len(resolution_times), ".1f")
            if resolution_times else None),
        "review_candidates": len(candidates),
        "skipped_columns": skipped,
        "by_state": dict(states.most_common()),
        "by_fin_resolution": dict(fin_outcomes.most_common()),
        "by_team": dict(teams.most_common()),
        "top_assignees": dict(assignees.most_common(5)),
        "by_channel": dict(channels.most_common()),
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts):
    lines = []
    lines.append("intercom-fin-doctor %s" % VERSION)
    lines.append("Conversations: %d" % summary["conversations"])
    lines.append("Health score: %d/100" % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append(
        "As of: %s (%s)  Stale window: %d days  "
        "Escalation window: %d days  "
        "First response target: %d minutes"
        % (summary["as_of"], summary["as_of_source"],
           summary["stale_days"], summary["escalation_days"],
           summary["first_response_sla_minutes"]))
    if summary["skipped_columns"]:
        lines.append(
            "Columns not in file, checks skipped: %s"
            % ", ".join(summary["skipped_columns"]))
    lines.append("")
    lines.append("Open: %d (snoozed: %d)  Closed: %d"
                 % (summary["open"], summary["snoozed"],
                    summary["closed"]))
    lines.append(
        "Fin involved: %d (%s percent of conversations)"
        % (summary["fin_involved"],
           summary["fin_involvement_rate_percent"]
           or "0.0"))
    lines.append(
        "Fin resolved: %d (confirmed %d, assumed %d)  "
        "Routed to support: %d"
        % (summary["fin_resolved"], summary["fin_confirmed"],
           summary["fin_assumed"], summary["fin_routed"]))
    if summary["fin_involved"]:
        lines.append(
            "Fin resolution rate: %s percent of Fin "
            "conversations (confirmed only: %s percent)"
            % (summary["fin_resolution_rate_percent"],
               summary["fin_confirmed_only_rate_percent"]))
        lines.append(
            "Fin deflection rate: %s percent of all "
            "conversations"
            % summary["fin_deflection_rate_percent"])
    if summary["csat_rated"]:
        lines.append(
            "CSAT: %d rated, average %s, %s percent "
            "positive (4 to 5), %d low (at or below %d)"
            % (summary["csat_rated"], summary["csat_average"],
               summary["csat_positive_percent"],
               summary["csat_low"],
               summary["low_csat_threshold"]))
    else:
        lines.append("CSAT: no valid ratings in file")
    lines.append(
        "Reopened: %d conversation(s), %d total reopens  "
        "Unassigned open: %d  Stale open: %d  "
        "Escalated aging: %d"
        % (summary["reopened_conversations"],
           summary["total_reopens"],
           summary["unassigned_open"], summary["stale_open"],
           summary["escalated_aging"]))
    if summary["first_response_average_minutes"] is not None:
        lines.append(
            "First response minutes: average %s, median %s"
            % (summary["first_response_average_minutes"],
               summary["first_response_median_minutes"]))
    if summary["resolution_average_minutes"] is not None:
        lines.append("Resolution minutes: average %s"
                     % summary["resolution_average_minutes"])
    lines.append("")
    lines.append("Review candidates: %d"
                 % summary["review_candidates"])
    lines.append(
        "Assumed resolutions count as resolved in the rates "
        "above; the confirmed-only rate is printed beside "
        "them so the softer half is never hidden.")
    for title, key in (("By state", "by_state"),
                       ("By Fin resolution",
                        "by_fin_resolution"),
                       ("By team", "by_team"),
                       ("Top assignees", "top_assignees"),
                       ("By channel", "by_channel")):
        if summary[key]:
            lines.append("")
            lines.append("%s:" % title)
            for name, count in summary[key].items():
                lines.append("  %s: %d" % (name, count))
    if findings:
        lines.append("")
        lines.append("Top fixes:")
        for code, count in list(
                summary["findings_by_code"].items())[:5]:
            lines.append("  %s x%d" % (code, count))
        lines.append("")
        lines.append("Findings:")
        grouped = defaultdict(list)
        for f in findings:
            grouped[(f.severity, f.code)].append(f)
        for (sev, code), group in sorted(
                grouped.items(),
                key=lambda kv: (0 if kv[0][0] == "error" else 1,
                                -len(kv[1]), kv[0][1])):
            lines.append("[%s] %s x%d" % (sev.upper(), code,
                                           len(group)))
            shown = group if opts["verbose"] \
                else group[:opts["max_examples"]]
            for f in shown:
                where = "row %d" % f.row if f.row else "file"
                lines.append("  %s %s: %s"
                             % (where, f.conversation,
                                f.message))
                lines.append("    fix: %s" % f.fix)
            if len(group) > len(shown):
                lines.append("  ... and %d more (use --verbose)"
                             % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. This export is clean.")
    return "\n".join(lines) + "\n"


def render_csv(findings):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["severity", "code", "row", "conversation",
                     "message", "fix"])
    for f in findings:
        writer.writerow([f.severity, f.code, f.row,
                         f.conversation, f.message, f.fix])
    return buf.getvalue()


def render_review_csv(candidates):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["conversation_id", "row", "reasons"])
    for c in candidates:
        writer.writerow([c["conversation_id"], c["row"],
                         ";".join(c["codes"])])
    return buf.getvalue()


def load_rows(path):
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            raw_text = fh.read()
    except OSError as exc:
        raise UsageError("cannot read %s: %s"
                         % (path, exc.strerror or exc))
    reader = csv.reader(io.StringIO(raw_text))
    try:
        header = next(reader)
    except StopIteration:
        raise UsageError("file is empty")
    except csv.Error as exc:
        raise UsageError("could not parse CSV: %s" % exc)
    header = [h.strip() for h in header]
    lower = [normalize_header(h) for h in header]
    col_for = {}
    header_for = {}
    claimed = set()
    for field, spellings in FIELD_HEADERS.items():
        for spelling in spellings:
            if spelling in lower:
                col = lower.index(spelling)
                if col in claimed:
                    continue
                col_for[field] = col
                header_for[field] = spelling
                claimed.add(col)
                break
    missing = [f for f in REQUIRED_FIELDS if f not in col_for]
    if missing:
        raise UsageError(
            "missing required column(s): %s. This does not look "
            "like an Intercom conversations export."
            % ", ".join(missing))
    rows = []
    try:
        records = list(reader)
    except csv.Error as exc:
        raise UsageError("could not parse CSV: %s" % exc)
    for idx, cells in enumerate(records, start=2):
        if not any(c.strip() for c in cells):
            continue
        record = {"_row": idx,
                  "_extra_cells": max(0, len(cells) - len(header))}
        for field in FIELD_HEADERS:
            col = col_for.get(field)
            record[field] = cells[col] \
                if col is not None and col < len(cells) else ""
        rows.append(record)
    return rows, header, col_for, header_for


def positive_int(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not a whole number" % text)
    if value < 1:
        raise argparse.ArgumentTypeError(
            "must be at least 1, got %d" % value)
    return value


def csat_threshold(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not a whole number" % text)
    if value < 1 or value > 5:
        raise argparse.ArgumentTypeError(
            "must be between 1 and 5, got %d" % value)
    return value


def as_of_date(text):
    parsed = parse_date(text)
    if parsed is None:
        raise argparse.ArgumentTypeError(
            "%r is not a date (use YYYY-MM-DD)" % text)
    return parsed


def build_parser():
    p = argparse.ArgumentParser(
        prog="intercom-fin-doctor",
        description="Audit an Intercom conversations CSV "
                    "export offline, with a focus on Fin: "
                    "resolutions the customer rated badly, "
                    "reopened or marked not helpful, dropped "
                    "escalations, resolutions with no source, "
                    "stale and unassigned open work, CSAT "
                    "contradictions, duplicates and bad "
                    "dates. No customer data leaves the "
                    "machine.")
    p.add_argument("csv_file",
                   help="Intercom conversations CSV export path")
    p.add_argument("--format", choices=["text", "json", "csv"],
                   default="text")
    p.add_argument("--json", action="store_true",
                   help="shortcut for --format json")
    p.add_argument("--check", action="store_true",
                   help="CI gate: exit 1 when any error is found")
    p.add_argument("--strict", action="store_true",
                   help="exit 1 on warnings as well as errors")
    p.add_argument("--fail-on", choices=["error", "warning",
                                         "never"],
                   default="error")
    p.add_argument("--stale-days", type=positive_int,
                   default=7, metavar="DAYS",
                   help="days with no update before an open "
                        "conversation counts as stale "
                        "(default 7, exactly this many counts)")
    p.add_argument("--escalation-days", type=positive_int,
                   default=3, metavar="DAYS",
                   help="days open before a Fin-routed or "
                        "priority conversation counts as "
                        "aging (default 3, exactly this many "
                        "counts)")
    p.add_argument("--first-response-sla-minutes",
                   type=positive_int, default=240,
                   metavar="MINUTES",
                   help="first response target in minutes "
                        "(default 240)")
    p.add_argument("--low-csat-threshold", type=csat_threshold,
                   default=2, metavar="RATING",
                   help="ratings at or below this count as "
                        "low CSAT (default 2)")
    p.add_argument("--as-of", type=as_of_date, default=None,
                   metavar="YYYY-MM-DD",
                   help="judge aging as of this date "
                        "(default: newest date in the file)")
    p.add_argument("--review-out", "--follow-up-out",
                   dest="review_out", metavar="FILE",
                   help="write human review candidates "
                        "(conversation id, row, reasons) to "
                        "this CSV; nothing is sent anywhere")
    p.add_argument("--verbose", action="store_true",
                   help="show every finding, not just examples")
    p.add_argument("--max-examples", type=int, default=3)
    p.add_argument("--out", help="write the report to this file")
    p.add_argument("--version", action="version",
                   version="intercom-fin-doctor " + VERSION)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    fmt = "json" if args.json else args.format
    try:
        rows, header, col_for, header_for = load_rows(
            args.csv_file)
    except UsageError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    opts = {
        "verbose": args.verbose,
        "max_examples": max(args.max_examples, 0),
        "stale_days": args.stale_days,
        "escalation_days": args.escalation_days,
        "first_response_sla_minutes":
            args.first_response_sla_minutes,
        "low_csat_threshold": args.low_csat_threshold,
        "as_of": args.as_of,
        "first_response_unit": unit_hint_for(
            header_for.get("first_response_time")),
        "resolution_unit": unit_hint_for(
            header_for.get("resolution_time")),
    }
    for field in FIELD_HEADERS:
        if field != "conversation_id":
            opts["has_" + field + "_column"] = field in col_for
    findings = audit(rows, opts)
    summary = summarize(rows, findings, opts)
    if args.review_out:
        candidates = review_candidates(rows, findings)
        try:
            with open(args.review_out, "w", newline="",
                      encoding="utf-8") as fh:
                fh.write(render_review_csv(candidates))
        except OSError as exc:
            print("error: cannot write %s: %s"
                  % (args.review_out, exc.strerror or exc),
                  file=sys.stderr)
            return 2
    if fmt == "json":
        report = json.dumps(
            {"tool": "intercom-fin-doctor",
             "version": VERSION, "summary": summary,
             "findings": [f.as_dict() for f in findings]},
            indent=2) + "\n"
    elif fmt == "csv":
        report = render_csv(findings)
    else:
        report = render_text(summary, findings, opts)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(report)
        except OSError as exc:
            print("error: cannot write %s: %s"
                  % (args.out, exc.strerror or exc),
                  file=sys.stderr)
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
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
