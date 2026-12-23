#!/usr/bin/env python3
"""Audit a Toggl Track time entries CSV export, offline.

Toggl Track records what people log. It does not stop a
timer forgotten overnight, two entries for one person at
the same time, a billable entry with no rate, an amount
that does not follow from the rate and the duration, a
weekend entry nobody meant to log, or a week that adds up
to more hours than a person can work. Those mistakes sit
in the export until payroll or a client invoice is built
from it.

This tool reads the detailed report CSV (and close
variants) and audits the file itself: overlapping and
duplicate entries, zero, negative and mismatched
durations, forgotten timers, missing project, client,
description and tags, work outside work hours and on
weekends, entries crossing midnight, future entries,
billable entries with no rate or a wrong amount, rates
that jump away from the project median, days with no
break, long streaks without a day off, weekly totals over
capacity, and a low billable share.

It runs on your own machine, in CI, or inside a payroll
script, with no account, no API token and no network. No
timesheet data leaves the machine, which matters when the
file carries every employee name, email address, client
and rate in the workspace.

Money is Decimal end to end, never float, so a one cent
difference is a real cent and not rounding noise.

Exit codes: 0 clean at the fail level, 1 findings at or
above the fail level, 2 file or usage error. By default
the run exits 1 when any error is found; --strict also
fails on warnings, and --fail-on never is report only.
"""

import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from statistics import median

VERSION = "1.0.0"

ZERO = Decimal("0")

DEFAULT_MAX_ENTRY_HOURS = 12.0
DEFAULT_FORGOTTEN_HOURS = 24.0
DEFAULT_MIN_ENTRY_MINUTES = 2.0
DEFAULT_WORK_START = 7
DEFAULT_WORK_END = 20
DEFAULT_DAILY_CAPACITY = 12.0
DEFAULT_WEEKLY_CAPACITY = 45.0
DEFAULT_MIN_BILLABLE_SHARE = Decimal("0.5")
DEFAULT_AMOUNT_TOLERANCE = Decimal("0.05")
DEFAULT_DURATION_TOLERANCE_MINUTES = 2.0
DEFAULT_BREAK_MINUTES = 30.0
DEFAULT_MAX_EXAMPLES = 5

GENERIC_DESCRIPTIONS = {
    "work", "working", "task", "tasks", "meeting",
    "meetings", "misc", "miscellaneous", "other",
    "stuff", "admin", "general", "untitled", "no title",
    "time", "hours", "job", "project", "client work",
    "calls", "email", "emails",
}

# Canonical field -> header spellings, after normalisation
# (lowercase, underscores and hyphens folded to spaces,
# parenthesised units removed). Amount and rate headers
# often carry a currency, for example "Amount (USD)", so
# they are also matched by prefix below.
ALIASES = {
    "user": {"user", "member", "name", "full name",
             "username", "employee", "person"},
    "email": {"email", "e mail", "user email",
              "member email"},
    "client": {"client", "client name"},
    "project": {"project", "project name"},
    "task": {"task", "task name"},
    "description": {"description", "entry description",
                    "title", "what", "notes", "note"},
    "billable": {"billable", "is billable", "billable?"},
    "start_date": {"start date", "start day"},
    "start_time": {"start time"},
    "start": {"start", "started", "start datetime",
              "start date time", "begin", "from"},
    "end_date": {"end date", "stop date", "end day"},
    "end_time": {"end time", "stop time"},
    "end": {"end", "stop", "ended", "end datetime",
            "end date time", "stop datetime", "to",
            "until"},
    "duration": {"duration", "hours", "time", "elapsed",
                 "duration hours", "duration h",
                 "duration seconds", "duration secs",
                 "duration minutes", "duration mins"},
    "tags": {"tags", "tag", "labels"},
    "amount": {"amount", "billable amount", "total amount",
               "amount billed"},
    "rate": {"rate", "hourly rate", "billable rate",
             "rate per hour"},
}


@dataclass
class Finding:
    severity: str
    code: str
    message: str
    row: object = None
    user: str = ""
    project: str = ""
    client: str = ""


@dataclass
class Entry:
    row: int
    user: str = ""
    email: str = ""
    client: str = ""
    project: str = ""
    task: str = ""
    description: str = ""
    billable: object = None
    start: object = None
    end: object = None
    stated_seconds: object = None
    tags: list = field(default_factory=list)
    amount: object = None
    rate: object = None
    present: set = field(default_factory=set)
    inferred_end: bool = False

    @property
    def seconds(self):
        """Effective duration in seconds, or None."""
        if self.start is not None and self.end is not None:
            return (self.end - self.start).total_seconds()
        return self.stated_seconds

    @property
    def hours(self):
        secs = self.seconds
        if secs is None:
            return None
        return secs / 3600.0


def default_opts():
    return {
        "max_entry_hours": DEFAULT_MAX_ENTRY_HOURS,
        "forgotten_hours": DEFAULT_FORGOTTEN_HOURS,
        "min_entry_minutes": DEFAULT_MIN_ENTRY_MINUTES,
        "work_start": DEFAULT_WORK_START,
        "work_end": DEFAULT_WORK_END,
        "daily_capacity": DEFAULT_DAILY_CAPACITY,
        "weekly_capacity": DEFAULT_WEEKLY_CAPACITY,
        "min_billable_share": DEFAULT_MIN_BILLABLE_SHARE,
        "amount_tolerance": DEFAULT_AMOUNT_TOLERANCE,
        "duration_tolerance_minutes":
            DEFAULT_DURATION_TOLERANCE_MINUTES,
        "break_minutes": DEFAULT_BREAK_MINUTES,
        "allow_weekends": False,
        "max_examples": DEFAULT_MAX_EXAMPLES,
        "verbose": False,
    }


def normalize_header(header):
    text = (header or "").strip().lower()
    text = re.sub(r"\([^)]*\)", " ", text)
    text = text.replace("_", " ").replace("-", " ")
    text = re.sub(r"[^a-z0-9? ]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def map_headers(headers):
    """Map canonical field names to column indexes."""
    mapping = {}
    normalized = [normalize_header(h) for h in headers]
    # Currency-carrying headers such as "Amount (USD)" lose
    # the parenthesised part in normalisation, but a copy
    # saved as "Amount USD" keeps it, so prefix rules run
    # as a fallback for amount and rate only.
    for field_name, spellings in ALIASES.items():
        for index, name in enumerate(normalized):
            if name in spellings and index not in \
                    mapping.values():
                mapping[field_name] = index
                break
    for field_name in ("amount", "rate"):
        if field_name in mapping:
            continue
        for index, name in enumerate(normalized):
            if index in mapping.values():
                continue
            if name == field_name or name.startswith(
                    field_name + " "):
                mapping[field_name] = index
                break
    # A bare "date" column next to a start time is the
    # start date in some spreadsheet copies.
    if "start_date" not in mapping and "start" not in mapping:
        for index, name in enumerate(normalized):
            if name == "date" and index not in \
                    mapping.values():
                mapping["start_date"] = index
                break
    return mapping


def parse_money(text):
    """Parse a money or rate cell to Decimal, or None."""
    if text is None:
        return None
    raw = str(text).strip()
    if not raw or raw in ("-", "--"):
        return None
    negative = False
    if raw.startswith("(") and raw.endswith(")"):
        negative = True
        raw = raw[1:-1].strip()
    raw = re.sub(r"(?i)\b(usd|eur|gbp|aud|cad|nzd|chf|"
                 r"jpy|inr|pkr)\b", " ", raw)
    raw = raw.replace("$", " ").replace("€", " ") \
        .replace("£", " ").strip()
    if raw.endswith("-"):
        negative = True
        raw = raw[:-1].strip()
    if raw.startswith("+"):
        raw = raw[1:].strip()
    if raw.startswith("-"):
        negative = True
        raw = raw[1:].strip()
    raw = raw.replace(" ", "")
    if not raw:
        return None
    # European decimal comma form, for example 1.234,56,
    # as semicolon locale exports produce. A lone comma
    # with digits either side and no dot is a decimal
    # comma too; commas in groups of three are thousands.
    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        parts = raw.split(",")
        if len(parts) == 2 and len(parts[1]) != 3:
            raw = raw.replace(",", ".")
        else:
            raw = raw.replace(",", "")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    return -value if negative else value


def parse_billable(text):
    """Parse a billable cell to True, False or None."""
    if text is None:
        return None
    raw = str(text).strip().lower()
    if not raw:
        return None
    if raw in ("yes", "y", "true", "1", "billable",
               "billed"):
        return True
    if raw in ("no", "n", "false", "0", "non billable",
               "non-billable", "not billable",
               "unbillable"):
        return False
    return None


def parse_duration(text, header=""):
    """Parse a duration cell to seconds (float) or None.

    Accepts HH:MM:SS and HH:MM (the Toggl forms, hours may
    pass 24), decimal hours (1.5), unit forms (1h 30m,
    90m, 5400s), and a plain number read as decimal hours
    unless the header says seconds or minutes. A leading
    minus gives a negative duration, which the audit
    flags rather than hiding.
    """
    if text is None:
        return None
    raw = str(text).strip().lower()
    if not raw or raw in ("-", "--"):
        return None
    sign = 1.0
    if raw.startswith("-"):
        sign = -1.0
        raw = raw[1:].strip()
    elif raw.startswith("+"):
        raw = raw[1:].strip()
    match = re.fullmatch(
        r"(\d+):([0-5]?\d)(?::([0-5]?\d))?", raw)
    if match:
        hours = int(match.group(1))
        minutes = int(match.group(2))
        seconds = int(match.group(3) or 0)
        return sign * (hours * 3600 + minutes * 60
                       + seconds)
    match = re.fullmatch(
        r"(?:(\d+(?:\.\d+)?)\s*h)?\s*"
        r"(?:(\d+(?:\.\d+)?)\s*m(?:in)?)?\s*"
        r"(?:(\d+(?:\.\d+)?)\s*s(?:ec)?)?", raw)
    if match and any(match.groups()):
        hours = float(match.group(1) or 0)
        minutes = float(match.group(2) or 0)
        seconds = float(match.group(3) or 0)
        return sign * (hours * 3600 + minutes * 60
                       + seconds)
    try:
        value = float(raw.replace(",", "."))
    except ValueError:
        return None
    # The unit may sit in parentheses, as in
    # "Duration (seconds)", so read the raw header here
    # rather than the normalised form that drops them.
    name = (header or "").lower()
    if "second" in name or "secs" in name:
        return sign * value
    if "minute" in name or "mins" in name:
        return sign * value * 60
    return sign * value * 3600


DATE_FORMATS = (
    "%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%d.%m.%Y",
    "%d-%m-%Y", "%b %d %Y", "%B %d %Y", "%d %b %Y",
    "%d %B %Y", "%Y%m%d",
)

DATETIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M",
    "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p",
    "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M",
    "%b %d %Y %H:%M:%S", "%b %d %Y %H:%M",
)


def parse_date(text):
    """Parse a date cell to a date, or None."""
    if text is None:
        return None
    raw = str(text).strip().replace(",", " ")
    raw = re.sub(r"\s+", " ", raw)
    if not raw:
        return None
    # An ISO datetime in a date column: keep the date part.
    if "T" in raw:
        raw = raw.split("T")[0]
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    parsed = parse_datetime(text)
    return parsed.date() if parsed else None


def parse_time(text):
    """Parse a time cell to a time, or None."""
    if text is None:
        return None
    raw = str(text).strip().upper()
    if not raw:
        return None
    for fmt in ("%H:%M:%S", "%H:%M", "%I:%M:%S %p",
                "%I:%M %p", "%I %p"):
        try:
            return datetime.strptime(raw, fmt).time()
        except ValueError:
            continue
    return None


def parse_datetime(text):
    """Parse a datetime cell to a naive datetime or None.

    Timezone offsets are read and dropped: the checks work
    in the wall clock time the export shows, which is how
    Toggl presents a workspace in one timezone.
    """
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    iso = raw.replace("Z", "+00:00") if raw.endswith("Z") \
        else raw
    try:
        parsed = datetime.fromisoformat(iso)
        return parsed.replace(tzinfo=None)
    except ValueError:
        pass
    cleaned = re.sub(
        r"\s*([+-]\d{2}:?\d{2}|UTC|GMT)$", "", raw,
        flags=re.IGNORECASE)
    cleaned = cleaned.replace(",", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    for fmt in DATETIME_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    only_date = None
    for fmt in DATE_FORMATS:
        try:
            only_date = datetime.strptime(cleaned, fmt)
            break
        except ValueError:
            continue
    if only_date is not None:
        return only_date
    return None


def parse_as_of(text):
    """Parse --as-of to a date. None text means today.

    Returns None for an unreadable value so the caller can
    reject it with exit 2; a missing value is today.
    """
    if text is None:
        return date.today()
    parsed = parse_date(text)
    return parsed


def money_text(value):
    return format(value.quantize(Decimal("0.01")), "f")


def hours_text(seconds):
    if seconds is None:
        return "-"
    return "%.2f" % (seconds / 3600.0)


def duration_text(seconds):
    if seconds is None:
        return "-"
    sign = "-" if seconds < 0 else ""
    total = int(round(abs(seconds)))
    return "%s%d:%02d:%02d" % (
        sign, total // 3600, (total % 3600) // 60,
        total % 60)


def read_text(path):
    if path == "-":
        return sys.stdin.read()
    try:
        with open(path, "r", encoding="utf-8-sig",
                  newline="") as handle:
            return handle.read()
    except OSError as exc:
        raise ValueError("cannot read %s: %s"
                         % (path, exc.strerror or exc))


def detect_delimiter(header_line):
    counts = {d: header_line.count(d)
              for d in (",", "\t", ";", "|")}
    best = max(counts, key=lambda d: counts[d])
    return best if counts[best] else ","


def _cell(cells, mapping, field_name):
    index = mapping.get(field_name)
    if index is None or index >= len(cells):
        return ""
    return (cells[index] or "").strip()


def _combine(date_text, time_text, combined_text):
    """Build a datetime from split or combined columns.

    Returns (datetime or None, state) where state is
    "ok", "missing" (nothing recorded) or "invalid"
    (something recorded that does not parse).
    """
    if combined_text:
        parsed = parse_datetime(combined_text)
        return (parsed, "ok" if parsed else "invalid")
    if not date_text and not time_text:
        return None, "missing"
    day = parse_date(date_text) if date_text else None
    clock = parse_time(time_text) if time_text else None
    if date_text and day is None:
        return None, "invalid"
    if time_text and clock is None:
        return None, "invalid"
    if day is None:
        return None, "missing"
    return datetime.combine(day, clock or time(0, 0)), "ok"


def parse_entries(path):
    """Read the export. Returns (entries, findings, present).

    Raises ValueError for a file that is not a time entry
    export at all, which the caller turns into exit 2.
    """
    text = read_text(path)
    if not text.strip():
        raise ValueError("the file is empty")
    lines = text.splitlines()
    delimiter = detect_delimiter(lines[0])
    reader = csv.reader(io.StringIO(text),
                        delimiter=delimiter)
    rows = list(reader)
    if not rows:
        raise ValueError("the file is empty")
    headers = rows[0]
    mapping = map_headers(headers)
    has_when = any(name in mapping for name in
                   ("start", "start_date", "duration"))
    has_who = any(name in mapping for name in
                  ("user", "project", "description"))
    if not has_when or not has_who:
        raise ValueError(
            "no start or duration column, or no user, "
            "project or description column, so this is not "
            "a Toggl time entries export (headers found: "
            + ", ".join(h.strip() for h in headers if h.strip())
            + ")")
    present = set(mapping)
    duration_header = headers[mapping["duration"]] \
        if "duration" in mapping else ""
    entries = []
    findings = []
    for offset, cells in enumerate(rows[1:]):
        row_number = offset + 2
        if not any((c or "").strip() for c in cells):
            continue
        if len(cells) != len(headers):
            findings.append(Finding(
                "error", "malformed-row",
                "row has %d cells but the header has %d, "
                "so a column has shifted; the row is "
                "skipped" % (len(cells), len(headers)),
                row=row_number))
            continue
        entry = Entry(row=row_number, present=set(present))
        entry.user = _cell(cells, mapping, "user")
        entry.email = _cell(cells, mapping, "email")
        entry.client = _cell(cells, mapping, "client")
        entry.project = _cell(cells, mapping, "project")
        entry.task = _cell(cells, mapping, "task")
        entry.description = _cell(cells, mapping,
                                  "description")
        raw_tags = _cell(cells, mapping, "tags")
        entry.tags = [t.strip() for t in
                      re.split(r"[;,]", raw_tags)
                      if t.strip()]
        raw_billable = _cell(cells, mapping, "billable")
        entry.billable = parse_billable(raw_billable)
        if raw_billable and entry.billable is None:
            findings.append(Finding(
                "warning", "invalid-billable",
                "billable value %r is not a yes or no, so "
                "the entry is treated as unknown"
                % raw_billable,
                row=row_number, user=entry.user,
                project=entry.project,
                    client=entry.client))
        raw_duration = _cell(cells, mapping, "duration")
        if raw_duration:
            entry.stated_seconds = parse_duration(
                raw_duration, duration_header)
            if entry.stated_seconds is None:
                findings.append(Finding(
                    "error", "invalid-duration",
                    "duration %r does not parse"
                    % raw_duration,
                    row=row_number, user=entry.user,
                    project=entry.project,
                    client=entry.client))
        for field_name in ("amount", "rate"):
            raw = _cell(cells, mapping, field_name)
            if raw:
                value = parse_money(raw)
                if value is None:
                    findings.append(Finding(
                        "error", "invalid-" + field_name,
                        "%s %r does not parse as money"
                        % (field_name, raw),
                        row=row_number, user=entry.user,
                        project=entry.project,
                    client=entry.client))
                else:
                    setattr(entry, field_name, value)
        start, start_state = _combine(
            _cell(cells, mapping, "start_date"),
            _cell(cells, mapping, "start_time"),
            _cell(cells, mapping, "start"))
        end, end_state = _combine(
            _cell(cells, mapping, "end_date"),
            _cell(cells, mapping, "end_time"),
            _cell(cells, mapping, "end"))
        entry.start = start
        entry.end = end
        entry._start_state = start_state
        entry._end_state = end_state
        entry._end_date_given = bool(
            _cell(cells, mapping, "end_date")
            or _cell(cells, mapping, "end"))
        # An end time with no end date, earlier than the
        # start, is a night shift ending the next day, not
        # a negative entry. Toggl detailed exports always
        # carry the end date, so this only repairs copies
        # that lost it.
        if (entry.start is not None
                and entry.end is not None
                and not entry._end_date_given
                and entry.end <= entry.start):
            entry.end += timedelta(days=1)
        # Start plus a stated duration implies the end,
        # which lets the overlap and hours checks run on
        # exports that carry no end column.
        if (entry.start is not None and entry.end is None
                and entry.stated_seconds is not None
                and entry.stated_seconds > 0):
            entry.end = entry.start + timedelta(
                seconds=entry.stated_seconds)
            entry.inferred_end = True
        entries.append(entry)
    return entries, findings, present


def _who(entry):
    return entry.user or "(no user)"


def _label(entry):
    bits = []
    if entry.start is not None:
        bits.append(entry.start.strftime("%Y-%m-%d %H:%M"))
    if entry.project:
        bits.append(entry.project)
    if entry.description:
        bits.append(entry.description[:40])
    return " ".join(bits) if bits else "row %d" % entry.row


def audit(entries, as_of, opts):
    """Run every check and return the findings."""
    findings = []

    def add(severity, code, message, entry=None,
            user="", project=""):
        findings.append(Finding(
            severity, code, message,
            row=entry.row if entry else None,
            user=(entry.user if entry else user),
            project=(entry.project if entry else project),
            client=(entry.client if entry else "")))

    for entry in entries:
        present = entry.present
        secs = entry.seconds
        # Identity and classification gaps.
        if "user" in present and not entry.user:
            add("error", "missing-user",
                "entry has no user, so its hours belong to "
                "nobody on payroll", entry)
        if "email" in present:
            if entry.user and not entry.email:
                add("warning", "missing-email",
                    "%s has no email address" % _who(entry),
                    entry)
            elif entry.email and "@" not in entry.email:
                add("warning", "invalid-email",
                    "email %r has no @ in it" % entry.email,
                    entry)
        if "project" in present and not entry.project:
            add("warning", "missing-project",
                "entry has no project (%s)" % _label(entry),
                entry)
        if "client" in present and entry.project \
                and not entry.client:
            add("warning", "missing-client",
                "project %s entry has no client, so it "
                "cannot be invoiced to anyone"
                % entry.project, entry)
        if "description" in present \
                and not entry.description:
            add("warning", "missing-description",
                "entry has no description (%s)"
                % _label(entry), entry)
        elif entry.description:
            lowered = entry.description.strip().lower()
            if lowered in GENERIC_DESCRIPTIONS \
                    or len(lowered) < 4:
                add("warning", "generic-description",
                    "description %r says nothing a client "
                    "or manager can check"
                    % entry.description, entry)
        if "tags" in present and not entry.tags:
            add("warning", "missing-tags",
                "entry has no tags (%s)" % _label(entry),
                entry)
        # When it happened.
        if entry._start_state == "missing":
            add("error", "missing-start",
                "entry has no start date or time", entry)
        elif entry._start_state == "invalid":
            add("error", "invalid-start",
                "start date or time does not parse", entry)
        if entry._end_state == "invalid":
            add("error", "invalid-end",
                "end date or time does not parse", entry)
        if entry.start is not None \
                and entry.start.date() > as_of:
            add("error", "future-entry",
                "entry starts %s, after the audit date %s"
                % (entry.start.strftime("%Y-%m-%d %H:%M"),
                   as_of.isoformat()), entry)
        if entry.end is not None and entry.start is not None \
                and entry.end < entry.start:
            add("error", "end-before-start",
                "entry ends %s before it starts %s"
                % (entry.end.strftime("%Y-%m-%d %H:%M"),
                   entry.start.strftime("%Y-%m-%d %H:%M")),
                entry)
        running = (entry.start is not None
                   and entry.end is None
                   and entry.stated_seconds is None)
        if running:
            age_days = (as_of - entry.start.date()).days
            if age_days >= 1:
                add("error", "stale-running-entry",
                    "timer started %s is still running %d "
                    "day(s) later, so it was forgotten"
                    % (entry.start.strftime(
                        "%Y-%m-%d %H:%M"), age_days), entry)
            else:
                add("warning", "running-entry",
                    "timer started %s has no end or "
                    "duration yet"
                    % entry.start.strftime(
                        "%Y-%m-%d %H:%M"), entry)
        # How long it lasted.
        if entry.stated_seconds is not None \
                and entry.stated_seconds < 0:
            add("error", "negative-duration",
                "stated duration is %s"
                % duration_text(entry.stated_seconds),
                entry)
        elif secs is not None and secs == 0:
            add("error", "zero-duration",
                "entry lasts no time at all (%s)"
                % _label(entry), entry)
        elif secs is not None and secs > 0:
            hours = secs / 3600.0
            if hours > opts["forgotten_hours"]:
                add("error", "forgotten-timer",
                    "entry runs %s hours (%s), over the %s "
                    "hour forgotten timer limit; somebody "
                    "left it running"
                    % ("%.2f" % hours, _label(entry),
                       "%g" % opts["forgotten_hours"]),
                    entry)
            elif hours > opts["max_entry_hours"]:
                add("warning", "long-entry",
                    "single entry runs %s hours (%s), over "
                    "the %s hour limit"
                    % ("%.2f" % hours, _label(entry),
                       "%g" % opts["max_entry_hours"]),
                    entry)
            if secs < opts["min_entry_minutes"] * 60:
                add("warning", "short-entry",
                    "entry lasts %s, under the %g minute "
                    "minimum; a misclick or a timer "
                    "stopped at once"
                    % (duration_text(secs),
                       opts["min_entry_minutes"]), entry)
        if (entry.start is not None
                and entry.end is not None
                and not entry.inferred_end
                and entry.stated_seconds is not None
                and entry.stated_seconds >= 0
                and entry.end >= entry.start):
            actual = (entry.end - entry.start).total_seconds()
            drift = abs(actual - entry.stated_seconds)
            if drift > opts["duration_tolerance_minutes"] * 60:
                add("error", "duration-mismatch",
                    "stated duration %s but start to end "
                    "is %s, a %s difference (%s)"
                    % (duration_text(entry.stated_seconds),
                       duration_text(actual),
                       duration_text(drift), _label(entry)),
                    entry)
        # Calendar shape.
        if entry.start is not None:
            if not opts["allow_weekends"] \
                    and entry.start.weekday() >= 5:
                add("warning", "weekend-work",
                    "entry starts on a %s (%s)"
                    % (entry.start.strftime("%A"),
                       _label(entry)), entry)
            outside = entry.start.hour < opts["work_start"]
            if entry.end is not None and secs and secs > 0:
                end_clock = entry.end
                if end_clock.date() == entry.start.date():
                    if end_clock.hour > opts["work_end"] \
                            or (end_clock.hour
                                == opts["work_end"]
                                and end_clock.minute > 0):
                        outside = True
                elif end_clock.time() != time(0, 0):
                    outside = True
            if outside:
                add("warning", "outside-work-hours",
                    "entry runs outside %02d:00 to %02d:00 "
                    "(%s to %s)"
                    % (opts["work_start"], opts["work_end"],
                       entry.start.strftime("%H:%M"),
                       entry.end.strftime("%Y-%m-%d %H:%M")
                       if entry.end else "?"), entry)
            if entry.end is not None \
                    and entry.end.date() > entry.start.date() \
                    and not (entry.end.time() == time(0, 0)
                             and (entry.end.date()
                                  - entry.start.date()).days
                             == 1):
                add("warning", "crosses-midnight",
                    "entry crosses midnight (%s to %s), so "
                    "its hours land on two days"
                    % (entry.start.strftime(
                        "%Y-%m-%d %H:%M"),
                       entry.end.strftime(
                        "%Y-%m-%d %H:%M")), entry)
        # Money.
        if entry.amount is not None and entry.amount < ZERO:
            add("error", "negative-amount",
                "amount is %s" % money_text(entry.amount),
                entry)
        if entry.rate is not None and entry.rate < ZERO:
            add("error", "negative-rate",
                "rate is %s" % money_text(entry.rate), entry)
        if entry.billable is True:
            if "rate" in present and (entry.rate is None
                                      or entry.rate == ZERO):
                add("warning", "billable-no-rate",
                    "billable entry has no rate, so it "
                    "bills at zero (%s)" % _label(entry),
                    entry)
            if "amount" in present and (entry.amount is None
                                        or entry.amount
                                        == ZERO):
                add("warning", "billable-no-amount",
                    "billable entry has no amount (%s)"
                    % _label(entry), entry)
            if (entry.rate is not None and entry.rate > ZERO
                    and entry.amount is not None
                    and secs is not None and secs > 0):
                expected = (entry.rate
                            * Decimal(str(secs))
                            / Decimal(3600))
                if abs(entry.amount - expected) > \
                        opts["amount_tolerance"]:
                    add("error", "billable-amount-mismatch",
                        "amount %s but %s hours at rate %s "
                        "is %s (%s)"
                        % (money_text(entry.amount),
                           "%.2f" % (secs / 3600.0),
                           money_text(entry.rate),
                           money_text(expected),
                           _label(entry)), entry)
        if entry.billable is False \
                and entry.amount is not None \
                and entry.amount > ZERO:
            add("warning", "nonbillable-amount",
                "non-billable entry carries an amount of "
                "%s" % money_text(entry.amount), entry)

    _audit_duplicates(entries, add)
    _audit_overlaps(entries, add)
    _audit_rates(entries, add)
    _audit_days_and_weeks(entries, opts, add)
    _audit_people(entries, opts, add)
    _audit_projects(entries, add)
    return findings


def _audit_duplicates(entries, add):
    seen = {}
    for entry in entries:
        if entry.start is None:
            continue
        key = (entry.user.lower(), entry.start, entry.end,
               entry.project.lower(),
               entry.description.lower())
        if key in seen:
            add("error", "duplicate-entry",
                "exact copy of row %d (same user, start, "
                "end, project and description: %s), so "
                "the hours count twice"
                % (seen[key].row, _label(entry)), entry)
        else:
            seen[key] = entry


def _audit_overlaps(entries, add):
    by_user = defaultdict(list)
    for entry in entries:
        if entry.start is not None and entry.end is not None \
                and entry.end > entry.start:
            by_user[entry.user.lower()].append(entry)
    for user_key in sorted(by_user):
        ordered = sorted(by_user[user_key],
                         key=lambda e: (e.start, e.end,
                                        e.row))
        # Exact duplicates are already reported as such;
        # counting them again as overlaps would double
        # the noise for one mistake.
        duplicate_rows = set()
        seen = set()
        for entry in ordered:
            key = (entry.start, entry.end,
                   entry.project.lower(),
                   entry.description.lower())
            if key in seen:
                duplicate_rows.add(entry.row)
            seen.add(key)
        furthest = None
        for entry in ordered:
            if furthest is not None \
                    and entry.start < furthest.end \
                    and entry.row not in duplicate_rows:
                overlap = (min(entry.end, furthest.end)
                           - entry.start).total_seconds()
                add("error", "overlap",
                    "%s overlaps row %d by %s (%s), so the "
                    "same minutes are logged twice"
                    % (_who(entry), furthest.row,
                       duration_text(overlap),
                       _label(entry)), entry)
            if furthest is None or entry.end > furthest.end:
                furthest = entry


def _audit_rates(entries, add):
    by_project = defaultdict(list)
    for entry in entries:
        if entry.billable is True and entry.rate is not None \
                and entry.rate > ZERO and entry.project:
            by_project[entry.project].append(entry)
    for project in sorted(by_project):
        group = by_project[project]
        if len(group) < 3:
            continue
        middle = median([float(e.rate) for e in group])
        if middle <= 0:
            continue
        for entry in group:
            rate = float(entry.rate)
            if abs(rate - middle) > 0.5 * middle:
                add("warning", "rate-outlier",
                    "rate %s on project %s is far from the "
                    "project median rate %s (%s)"
                    % (money_text(entry.rate), project,
                       money_text(Decimal(str(middle))),
                       _label(entry)), entry)


def _valid_seconds(entry):
    secs = entry.seconds
    if secs is None or secs <= 0:
        return None
    return secs


def _audit_days_and_weeks(entries, opts, add):
    by_day = defaultdict(list)
    by_week = defaultdict(float)
    week_users = {}
    for entry in entries:
        secs = _valid_seconds(entry)
        if secs is None or entry.start is None:
            continue
        day_key = (entry.user, entry.start.date())
        by_day[day_key].append(entry)
        iso = entry.start.date().isocalendar()
        week_key = (entry.user, iso[0], iso[1])
        by_week[week_key] += secs
        week_users[week_key] = entry.user
    for (user, day) in sorted(by_day):
        group = sorted(by_day[(user, day)],
                       key=lambda e: (e.start, e.row))
        total = sum(_valid_seconds(e) for e in group)
        if total / 3600.0 > opts["daily_capacity"]:
            add("warning", "daily-total-high",
                "%s logged %s hours on %s, over the %g "
                "hour daily capacity"
                % (user or "(no user)",
                   "%.2f" % (total / 3600.0),
                   day.isoformat(),
                   opts["daily_capacity"]),
                user=user)
        if total >= 6 * 3600:
            longest_gap = 0.0
            furthest_end = None
            for entry in group:
                if entry.end is None:
                    continue
                if furthest_end is not None:
                    gap = (entry.start
                           - furthest_end).total_seconds()
                    longest_gap = max(longest_gap, gap)
                if furthest_end is None \
                        or entry.end > furthest_end:
                    furthest_end = entry.end
            if longest_gap < opts["break_minutes"] * 60:
                add("warning", "no-break-day",
                    "%s logged %s hours on %s with no gap "
                    "of %g minutes or more, so no break is "
                    "recorded"
                    % (user or "(no user)",
                       "%.2f" % (total / 3600.0),
                       day.isoformat(),
                       opts["break_minutes"]),
                    user=user)
    for week_key in sorted(by_week):
        total = by_week[week_key]
        if total / 3600.0 > opts["weekly_capacity"]:
            user, year, week = week_key
            add("warning", "weekly-over-capacity",
                "%s logged %s hours in ISO week %04d-W%02d, "
                "over the %g hour weekly capacity"
                % (user or "(no user)",
                   "%.2f" % (total / 3600.0), year, week,
                   opts["weekly_capacity"]),
                user=user)


def _audit_people(entries, opts, add):
    by_user = defaultdict(list)
    for entry in entries:
        if entry.user:
            by_user[entry.user].append(entry)
    for user in sorted(by_user):
        group = by_user[user]
        emails = {e.email.lower() for e in group if e.email}
        if len(emails) > 1:
            add("warning", "user-multiple-emails",
                "%s appears with %d email addresses (%s), "
                "so two accounts may be merged or split"
                % (user, len(emails),
                   ", ".join(sorted(emails))), user=user)
        total = sum(_valid_seconds(e) or 0 for e in group)
        billable = sum(_valid_seconds(e) or 0 for e in group
                       if e.billable is True)
        has_billable_column = any("billable" in e.present
                                  for e in group)
        if has_billable_column and total >= 20 * 3600:
            share = (Decimal(str(billable))
                     / Decimal(str(total))) if total else ZERO
            if share < opts["min_billable_share"]:
                add("warning", "low-billable-share",
                    "%s is %.1f%% billable over %s hours, "
                    "under the %.0f%% floor"
                    % (user, float(share) * 100,
                       "%.2f" % (total / 3600.0),
                       float(opts["min_billable_share"])
                       * 100), user=user)
        durations = [_valid_seconds(e) for e in group]
        durations = [d for d in durations if d]
        if len(durations) >= 8:
            rounded = sum(1 for d in durations
                          if d % 1800 == 0)
            if rounded / len(durations) >= 0.8:
                add("warning", "suspicious-rounding",
                    "%d of %s entries for %s are exact "
                    "half hour multiples, which reads as "
                    "time written from memory, not timed"
                    % (rounded, len(durations), user),
                    user=user)
        days = sorted({e.start.date() for e in group
                       if e.start is not None})
        streak_start = None
        previous = None
        streak = 0
        for day in days + [None]:
            if day is not None and previous is not None \
                    and (day - previous).days == 1:
                streak += 1
            else:
                if streak >= 7:
                    add("warning", "long-streak",
                        "%s logged time %d days in a row "
                        "from %s with no day off"
                        % (user, streak,
                           streak_start.isoformat()),
                        user=user)
                streak = 1
                streak_start = day
            previous = day


def _audit_projects(entries, add):
    clients_by_project = defaultdict(set)
    for entry in entries:
        if entry.project and entry.client:
            clients_by_project[entry.project].add(
                entry.client)
    for project in sorted(clients_by_project):
        clients = clients_by_project[project]
        if len(clients) > 1:
            add("warning", "project-multiple-clients",
                "project %s is logged under %d clients "
                "(%s), so one of them is wrong or the "
                "project name is shared"
                % (project, len(clients),
                   ", ".join(sorted(clients))),
                project=project)


def risk_level(score):
    if score >= 20:
        return "HIGH"
    if score >= 10:
        return "MEDIUM"
    if score > 0:
        return "LOW"
    return "OK"


def _group_summary(entries, findings, key_name, key_fn):
    groups = {}
    for entry in entries:
        key = key_fn(entry)
        if not key:
            continue
        bucket = groups.setdefault(key, {
            key_name: key, "entries": 0, "seconds": 0.0,
            "billable_seconds": 0.0, "amount": ZERO,
            "errors": 0, "warnings": 0,
        })
        bucket["entries"] += 1
        secs = _valid_seconds(entry)
        if secs:
            bucket["seconds"] += secs
            if entry.billable is True:
                bucket["billable_seconds"] += secs
        if entry.amount is not None:
            bucket["amount"] += entry.amount
    for finding in findings:
        key = getattr(finding, key_name, "")
        if key and key in groups:
            if finding.severity == "error":
                groups[key]["errors"] += 1
            else:
                groups[key]["warnings"] += 1
    result = []
    for bucket in groups.values():
        score = bucket["errors"] * 10 + bucket["warnings"] * 2
        share = None
        if bucket["seconds"] > 0:
            share = round(bucket["billable_seconds"]
                          / bucket["seconds"] * 100, 1)
        result.append({
            key_name: bucket[key_name],
            "entries": bucket["entries"],
            "hours": hours_text(bucket["seconds"]),
            "seconds": int(round(bucket["seconds"])),
            "billable_hours": hours_text(
                bucket["billable_seconds"]),
            "billable_share_percent": share,
            "amount": money_text(bucket["amount"]),
            "errors": bucket["errors"],
            "warnings": bucket["warnings"],
            "score": score,
            "risk": risk_level(score),
        })
    result.sort(key=lambda item: (-item["score"],
                                  -item["seconds"],
                                  item[key_name]))
    return result


def summarize(entries, findings):
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings
                if f.severity == "warning"]
    total_seconds = sum(_valid_seconds(e) or 0
                        for e in entries)
    billable_seconds = sum(_valid_seconds(e) or 0
                           for e in entries
                           if e.billable is True)
    nonbillable_seconds = sum(_valid_seconds(e) or 0
                              for e in entries
                              if e.billable is False)
    amount_total = sum((e.amount for e in entries
                        if e.amount is not None), ZERO)
    starts = [e.start for e in entries if e.start]
    ends = [e.end for e in entries if e.end]
    denom = max(len(entries), 1)
    health = max(0, 100 - (100 * len(errors)
                           + 20 * len(warnings)) // denom)
    by_code = Counter(f.code for f in findings)
    weekly = defaultdict(float)
    for entry in entries:
        secs = _valid_seconds(entry)
        if secs and entry.start and entry.user:
            iso = entry.start.date().isocalendar()
            weekly[(entry.user, iso[0], iso[1])] += secs
    weekly_rows = [{
        "user": user, "iso_year": year, "iso_week": week,
        "hours": hours_text(seconds),
        "seconds": int(round(seconds)),
    } for (user, year, week), seconds in weekly.items()]
    weekly_rows.sort(key=lambda r: (-r["seconds"], r["user"],
                                    r["iso_year"],
                                    r["iso_week"]))
    return {
        "rows": len(entries),
        "users": len({e.user for e in entries if e.user}),
        "projects": len({e.project for e in entries
                         if e.project}),
        "clients": len({e.client for e in entries
                        if e.client}),
        "findings": len(findings),
        "errors": len(errors),
        "warnings": len(warnings),
        "health_score": health,
        "total_hours": hours_text(total_seconds),
        "total_seconds": int(round(total_seconds)),
        "billable_hours": hours_text(billable_seconds),
        "nonbillable_hours": hours_text(nonbillable_seconds),
        "billable_share_percent": (
            round(billable_seconds / total_seconds * 100, 1)
            if total_seconds > 0 else None),
        "amount_total": money_text(amount_total),
        "date_from": (min(starts).date().isoformat()
                      if starts else None),
        "date_to": (max(ends or starts).date().isoformat()
                    if starts else None),
        "by_code": dict(sorted(by_code.items())),
        "per_user": _group_summary(
            entries, findings, "user", lambda e: e.user),
        "per_project": _group_summary(
            entries, findings, "project",
            lambda e: e.project),
        "per_client": _group_summary(
            entries, findings, "client", lambda e: e.client),
        "weekly": weekly_rows,
    }


def render_text(summary, findings, opts, as_of):
    lines = []
    lines.append("toggl-timesheet-doctor " + VERSION)
    lines.append(
        "Rows: %d  Users: %d  Projects: %d  Clients: %d"
        % (summary["rows"], summary["users"],
           summary["projects"], summary["clients"]))
    lines.append(
        "Audit date: %s  Work hours: %02d:00 to %02d:00  "
        "Weekly capacity: %g h"
        % (as_of.isoformat(), opts["work_start"],
           opts["work_end"], opts["weekly_capacity"]))
    lines.append("Health score: %d/100"
                 % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    share = summary["billable_share_percent"]
    lines.append(
        "Hours: %s  Billable: %s (%s)  Non-billable: %s  "
        "Amount: %s"
        % (summary["total_hours"], summary["billable_hours"],
           ("%.1f%%" % share) if share is not None else "-",
           summary["nonbillable_hours"],
           summary["amount_total"]))
    if summary["date_from"]:
        lines.append("Dates: %s to %s"
                     % (summary["date_from"],
                        summary["date_to"]))
    if summary["per_user"]:
        lines.append("")
        lines.append("Per-user table (riskiest first):")
        lines.append(
            "%-24s %7s %8s %8s %10s %6s %8s %5s %s"
            % ("user", "entries", "hours", "bill %",
               "amount", "errors", "warnings", "score",
               "risk"))
        for item in summary["per_user"]:
            share = item["billable_share_percent"]
            lines.append(
                "%-24s %7d %8s %8s %10s %6d %8d %5d %s"
                % (item["user"][:24], item["entries"],
                   item["hours"],
                   ("%.1f" % share) if share is not None
                   else "-",
                   item["amount"], item["errors"],
                   item["warnings"], item["score"],
                   item["risk"]))
    if summary["per_project"]:
        lines.append("")
        lines.append("Per-project table (riskiest first):")
        lines.append(
            "%-24s %7s %8s %8s %10s %6s %8s %5s %s"
            % ("project", "entries", "hours", "bill %",
               "amount", "errors", "warnings", "score",
               "risk"))
        for item in summary["per_project"]:
            share = item["billable_share_percent"]
            lines.append(
                "%-24s %7d %8s %8s %10s %6d %8d %5d %s"
                % (item["project"][:24], item["entries"],
                   item["hours"],
                   ("%.1f" % share) if share is not None
                   else "-",
                   item["amount"], item["errors"],
                   item["warnings"], item["score"],
                   item["risk"]))
    if summary["per_client"]:
        lines.append("")
        lines.append("Per-client table (riskiest first):")
        lines.append(
            "%-24s %7s %8s %8s %10s %6s %8s %5s %s"
            % ("client", "entries", "hours", "bill %",
               "amount", "errors", "warnings", "score",
               "risk"))
        for item in summary["per_client"]:
            share = item["billable_share_percent"]
            lines.append(
                "%-24s %7d %8s %8s %10s %6d %8d %5d %s"
                % (item["client"][:24], item["entries"],
                   item["hours"],
                   ("%.1f" % share) if share is not None
                   else "-",
                   item["amount"], item["errors"],
                   item["warnings"], item["score"],
                   item["risk"]))
    if summary["weekly"]:
        lines.append("")
        lines.append("Weekly totals (busiest first):")
        for item in summary["weekly"][:10]:
            lines.append(
                "  %-24s %04d-W%02d  %8s h"
                % (item["user"][:24], item["iso_year"],
                   item["iso_week"], item["hours"]))
        if len(summary["weekly"]) > 10:
            lines.append("  ... and %d more user-weeks"
                         % (len(summary["weekly"]) - 10))
    if findings:
        lines.append("")
        lines.append("Findings by code:")
        for code, count in sorted(
                summary["by_code"].items(),
                key=lambda pair: (-pair[1], pair[0])):
            lines.append("  %-28s %d" % (code, count))
        grouped = defaultdict(list)
        for finding in findings:
            grouped[finding.code].append(finding)
        for severity in ("error", "warning"):
            codes = sorted(
                code for code, group in grouped.items()
                if group[0].severity == severity)
            if not codes:
                continue
            lines.append("")
            lines.append("%ss:" % severity.capitalize())
            for code in codes:
                group = grouped[code]
                lines.append("  %s (%d):" % (code, len(group)))
                shown = group if opts["verbose"] else \
                    group[:opts["max_examples"]]
                for finding in shown:
                    where = ("row %d" % finding.row
                             if finding.row else "summary")
                    lines.append("    [%s] %s"
                                 % (where, finding.message))
                if len(group) > len(shown):
                    lines.append(
                        "    ... and %d more (use --verbose)"
                        % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. The timesheet is clean.")
    return "\n".join(lines) + "\n"


def render_json(summary, findings, as_of):
    payload = {
        "tool": "toggl-timesheet-doctor",
        "version": VERSION,
        "as_of": as_of.isoformat(),
        "summary": summary,
        "findings": [{
            "severity": f.severity,
            "code": f.code,
            "row": f.row,
            "user": f.user or None,
            "project": f.project or None,
            "client": f.client or None,
            "message": f.message,
        } for f in findings],
    }
    return json.dumps(payload, indent=2) + "\n"


def render_csv(findings):
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["severity", "code", "row", "user",
                     "project", "client", "message"])
    for finding in findings:
        writer.writerow([
            finding.severity, finding.code,
            finding.row if finding.row is not None else "",
            finding.user, finding.project, finding.client,
            finding.message])
    return buffer.getvalue()


def _decimal_arg(text):
    try:
        return Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(
            "%r is not a number" % text)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="toggl-timesheet-doctor",
        description="Audit a Toggl Track time entries CSV "
                    "export offline: overlaps, duplicates, "
                    "forgotten timers, missing project, "
                    "client, description and tags, weekend "
                    "and outside-hours work, billable "
                    "entries with no rate or a wrong "
                    "amount, and weekly totals over "
                    "capacity.")
    parser.add_argument(
        "timesheet_file",
        help="Toggl detailed report CSV path, or - for "
             "stdin")
    parser.add_argument(
        "--format", choices=["text", "json", "csv"],
        default="text",
        help="report format (default: text; csv is one "
             "finding per row)")
    parser.add_argument(
        "--max-entry-hours", type=float,
        default=DEFAULT_MAX_ENTRY_HOURS,
        help="single entry length in hours over which a "
             "long-entry warning fires (default: 12)")
    parser.add_argument(
        "--forgotten-hours", type=float,
        default=DEFAULT_FORGOTTEN_HOURS,
        help="single entry length in hours over which a "
             "forgotten-timer error fires (default: 24)")
    parser.add_argument(
        "--min-entry-minutes", type=float,
        default=DEFAULT_MIN_ENTRY_MINUTES,
        help="entry length in minutes under which a "
             "short-entry warning fires (default: 2)")
    parser.add_argument(
        "--work-start", type=int, default=DEFAULT_WORK_START,
        help="work day start hour, 0 to 23 (default: 7)")
    parser.add_argument(
        "--work-end", type=int, default=DEFAULT_WORK_END,
        help="work day end hour, 1 to 24 (default: 20)")
    parser.add_argument(
        "--allow-weekends", action="store_true",
        help="do not warn about Saturday and Sunday work")
    parser.add_argument(
        "--daily-capacity", type=float,
        default=DEFAULT_DAILY_CAPACITY,
        help="hours per user per day over which a warning "
             "fires (default: 12)")
    parser.add_argument(
        "--weekly-capacity", type=float,
        default=DEFAULT_WEEKLY_CAPACITY,
        help="hours per user per ISO week over which a "
             "warning fires (default: 45)")
    parser.add_argument(
        "--min-billable-share", type=_decimal_arg,
        default=DEFAULT_MIN_BILLABLE_SHARE,
        help="billable share floor as a fraction, judged "
             "once a user passes 20 hours (default: 0.5)")
    parser.add_argument(
        "--amount-tolerance", type=_decimal_arg,
        default=DEFAULT_AMOUNT_TOLERANCE,
        help="money difference allowed before an amount "
             "that does not follow from rate and duration "
             "is flagged (default: 0.05)")
    parser.add_argument(
        "--duration-tolerance-minutes", type=float,
        default=DEFAULT_DURATION_TOLERANCE_MINUTES,
        help="minutes of drift allowed between the stated "
             "duration and start to end (default: 2)")
    parser.add_argument(
        "--break-minutes", type=float,
        default=DEFAULT_BREAK_MINUTES,
        help="gap in minutes that counts as a break on a "
             "day of 6 hours or more (default: 30)")
    parser.add_argument(
        "--as-of", default=None,
        help="date to judge future entries and running "
             "timers against, for example 2026-12-21 "
             "(default: today)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="also exit 1 on warnings")
    parser.add_argument(
        "--fail-on", choices=["error", "warning", "never"],
        default="error",
        help="severity that makes the run exit 1 "
             "(default: error; never is report only)")
    parser.add_argument("--verbose", action="store_true",
                        help="show every finding, not just "
                             "examples")
    parser.add_argument(
        "--max-examples", type=int,
        default=DEFAULT_MAX_EXAMPLES,
        help="findings shown per code in the text report "
             "(default: 5)")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--version", action="version",
                        version="toggl-timesheet-doctor "
                        + VERSION)
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    problems = []
    if args.max_entry_hours <= 0:
        problems.append("--max-entry-hours must be over 0")
    if args.forgotten_hours <= 0:
        problems.append("--forgotten-hours must be over 0")
    if args.forgotten_hours < args.max_entry_hours:
        problems.append("--forgotten-hours must be at "
                        "least --max-entry-hours")
    if args.min_entry_minutes < 0:
        problems.append("--min-entry-minutes must be at "
                        "least 0")
    if not 0 <= args.work_start <= 23:
        problems.append("--work-start must be 0 to 23")
    if not 1 <= args.work_end <= 24:
        problems.append("--work-end must be 1 to 24")
    if args.work_end <= args.work_start:
        problems.append("--work-end must be after "
                        "--work-start")
    if args.daily_capacity <= 0:
        problems.append("--daily-capacity must be over 0")
    if args.weekly_capacity <= 0:
        problems.append("--weekly-capacity must be over 0")
    if args.min_billable_share < ZERO \
            or args.min_billable_share > Decimal("1"):
        problems.append("--min-billable-share must be "
                        "between 0 and 1")
    if args.amount_tolerance < ZERO:
        problems.append("--amount-tolerance must be at "
                        "least 0")
    if args.duration_tolerance_minutes < 0:
        problems.append("--duration-tolerance-minutes must "
                        "be at least 0")
    if args.break_minutes < 0:
        problems.append("--break-minutes must be at least 0")
    if args.max_examples < 0:
        problems.append("--max-examples must be at least 0")
    if problems:
        for problem in problems:
            print("error: " + problem, file=sys.stderr)
        return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    opts = default_opts()
    opts.update({
        "max_entry_hours": args.max_entry_hours,
        "forgotten_hours": args.forgotten_hours,
        "min_entry_minutes": args.min_entry_minutes,
        "work_start": args.work_start,
        "work_end": args.work_end,
        "allow_weekends": args.allow_weekends,
        "daily_capacity": args.daily_capacity,
        "weekly_capacity": args.weekly_capacity,
        "min_billable_share": args.min_billable_share,
        "amount_tolerance": args.amount_tolerance,
        "duration_tolerance_minutes":
            args.duration_tolerance_minutes,
        "break_minutes": args.break_minutes,
        "max_examples": args.max_examples,
        "verbose": args.verbose,
    })
    try:
        entries, findings, _present = parse_entries(
            args.timesheet_file)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(entries, as_of, opts))
    summary = summarize(entries, findings)
    report_format = "json" if args.json else args.format
    if report_format == "json":
        report = render_json(summary, findings, as_of)
    elif report_format == "csv":
        report = render_csv(findings)
    else:
        report = render_text(summary, findings, opts, as_of)
    if args.out is not None:
        try:
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(report)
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
