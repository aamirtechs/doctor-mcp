"""ClickUp task audit CLI.

Reads a ClickUp task CSV export (one row per task,
subtasks as their own rows) and audits it for the
project rot ClickUp itself never reports: duplicate
task ids from merged exports, duplicate open task
names in the same list, open tasks past their due
date, unassigned open work, open work with no due
date or no priority, urgent work nobody has touched,
stale and very old open tasks, start dates after due
dates, created dates after updated dates, closed
tasks still carrying a future due date, time spent
running past the estimate, closed tasks with an
estimate but no time logged, tasks with no list or
space, the same tag filed under different cases,
subtasks whose parent task is not in the file, and
parents closed while subtasks remain open.

ClickUp CSV exports carry only the columns the user
picked, so header aliases detect what is present and
checks whose columns are absent are skipped and noted
in the report instead of flagging every row. ClickUp
reports progress inside the product, but no free
offline CLI audits the CSV export itself for these
contradictions. This tool does that audit locally,
with no account, no API token, and no network, which
matters when the export is the whole workspace.

A task is closed when its Status reads as closed
(closed, complete, done, and similar words) or, with
no Status column, when Date Closed is set. Custom
statuses that read as neither open nor closed are
treated as open, because a custom ClickUp status is
an open status unless it is the closed one. Tags and
assignees may be comma joined in one cell. Parent ID
holds the parent task id, and a parent task name is
also matched in re-saved variants.

Each problem is a finding with a task id (or row
number when the id is missing), a check code, a
severity (error or warning), and a message. Errors
are contradictions and badly recorded tasks; warnings
are patterns worth investigating. By default the run
exits 1 when any error is found; --strict also fails
on warnings, and --fail-on never makes the run report
only.

A bad row is reported as a finding and skipped, so one
bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 clickup_task_doctor.py examples/sample.csv --as-of 2026-12-25
    python3 clickup_task_doctor.py export.csv --json --check
    python3 clickup_task_doctor.py export.csv --as-of 2026-12-25 --stale-days 14
    cat export.csv | python3 clickup_task_doctor.py -
"""

import argparse
import csv
import io
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

__version__ = "1.0.0"
VERSION = __version__

DEFAULT_STALE_DAYS = 30
DEFAULT_MAX_EXAMPLES = 5
# An open task created at least this many days ago is
# flagged as very old, on top of the stale check. A
# task can be touched recently and still be ancient.
OLD_OPEN_DAYS = 90
# An open task at least this many days past its due
# date is flagged again as long overdue, on top of
# the overdue error.
LONG_OVERDUE_DAYS = 30
# Urgent and high priority open tasks untouched for
# at least this many days are flagged, well before
# the general stale limit.
URGENT_STALE_DAYS = 7
# Time spent at or past this multiple of the estimate
# is an error; any overrun below it is a warning.
SEVERE_OVERRUN_RATIO = 2.0
# Overdue concentration: at least this many overdue
# tasks in the file, at least this many held by one
# assignee, and that assignee holding more than half
# of all overdue work.
CONCENTRATION_MIN_OVERDUE = 4
CONCENTRATION_MIN_HELD = 3

# Status classification. Status names are custom, so
# statuses are classified by the words they carry. A
# status matching neither set is unknown and treated
# as open, never guessed closed. Negated done words
# are checked first, so "Not done" reads as open.
STATUS_OPEN_WORDS = ("not done", "incomplete",
                     "unfinished", "to do", "todo",
                     "in progress", "doing", "backlog",
                     "new", "open", "in review",
                     "review", "waiting", "blocked",
                     "upcoming", "active", "triage",
                     "queued", "planned", "ready",
                     "on hold", "paused")
STATUS_CLOSED_WORDS = ("closed", "complete",
                       "completed", "done", "finished",
                       "shipped", "resolved", "archived",
                       "launched", "cancelled",
                       "canceled", "rejected")

# Assignee values that mean nobody.
NO_PERSON = ("", "unassigned", "none", "-", "anonymous",
             "n/a", "na")

PLACEHOLDER_NAMES = ("", "noname", "none", "na",
                     "untitled", "notitle", "test",
                     "testing", "tbd", "newtask")

# Priority words and the ClickUp numeric priorities
# (1 urgent, 2 high, 3 normal, 4 low).
PRIORITY_WORDS = {
    "urgent": "urgent", "highest": "urgent",
    "critical": "urgent", "p0": "urgent",
    "1": "urgent",
    "high": "high", "p1": "high", "2": "high",
    "normal": "normal", "medium": "normal",
    "p2": "normal", "3": "normal",
    "low": "low", "lowest": "low", "p3": "low",
    "4": "low",
}
HIGH_PRIORITIES = ("urgent", "high")

TIMESTAMP_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%d/%b/%y %I:%M %p",
    "%d/%b/%Y %I:%M %p",
    "%d/%b/%y %H:%M",
    "%d/%b/%Y %H:%M",
    "%d/%b/%y",
    "%d/%b/%Y",
    "%d %b %Y %H:%M",
    "%d %b %Y",
    "%b %d %Y %I:%M %p",
    "%b %d %Y %H:%M",
    "%b %d %Y",
    "%B %d %Y %I:%M %p",
    "%B %d %Y",
    "%d %B %Y",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d",
    "%d/%m/%Y %H:%M",
    "%m/%d/%Y %H:%M",
    "%d/%m/%Y",
    "%m/%d/%Y",
    "%d-%m-%Y",
    "%m-%d-%Y",
)

# Canonical field -> accepted header spellings.
# Headers are matched case-insensitively after
# underscores, hyphens, slashes, colons, and
# parentheses are folded to spaces and repeated spaces
# collapsed, so "Task ID", "task_id", and "TASK-ID"
# all match, and "Parent Task" matches "parent task".
# A field may match several columns at once; the first
# non-empty scalar value wins.
FIELD_HEADERS = {
    "task_id": ("task id", "id", "task custom id",
                "custom id"),
    "name": ("task name", "name", "title", "task"),
    "status": ("status", "task status", "state"),
    "assignee": ("assignee", "assignees",
                 "assigned to", "owner"),
    "priority": ("priority", "task priority"),
    "start": ("start date", "start", "start at",
              "begins"),
    "due": ("due date", "due", "due at", "deadline",
            "due on"),
    "created": ("date created", "created at",
                "created", "creation date"),
    "updated": ("date updated", "updated at",
                "updated", "last updated",
                "last modified", "modified at",
                "modified"),
    "closed_at": ("date closed", "closed at",
                  "date done", "done at",
                  "completed at", "date completed",
                  "completion date"),
    "list": ("list", "list name"),
    "folder": ("folder", "folder name"),
    "space": ("space", "space name"),
    "tags": ("tags", "tag", "labels"),
    "time_estimate": ("time estimate", "estimate",
                      "estimated time",
                      "time estimated"),
    "time_spent": ("time spent", "spent",
                   "time tracked", "tracked time",
                   "logged time"),
    "parent": ("parent id", "parent task",
               "parent", "parent task id",
               "parent name", "parent task name"),
    "url": ("url", "task url", "link", "task link"),
}

DATE_FIELDS = (
    ("created", "Date Created"),
    ("updated", "Date Updated"),
    ("closed_at", "Date Closed"),
    ("start", "Start Date"),
    ("due", "Due Date"),
)

# Date fields where a future value is a plan, never
# flagged. A future created, updated, or closed date
# is a contradiction.
FUTURE_OK_FIELDS = ("start", "due")

TIME_FIELDS = (
    ("time_estimate", "Time Estimate"),
    ("time_spent", "Time Spent"),
)

# Checks switched off when a column is absent, named
# for the skipped-checks note in the report.
SKIPPED_BY_FIELD = (
    ("status", "status checks (no Status column)"),
    ("assignee", "unassigned checks (no Assignee "
                 "column)"),
    ("priority", "priority checks (no Priority "
                 "column)"),
    ("due", "overdue and due date checks (no Due "
            "Date column)"),
    ("start", "start date checks (no Start Date "
              "column)"),
    ("created", "age checks (no Date Created "
                "column)"),
    ("updated", "stale checks (no Date Updated "
                "column)"),
    ("closed_at", "closed date checks (no Date "
                  "Closed column)"),
    ("list", "list checks (no List column)"),
    ("space", "space checks (no Space column)"),
    ("tags", "tag checks (no Tags column)"),
    ("time_estimate", "time estimate checks (no "
                      "Time Estimate column)"),
    ("time_spent", "time spent checks (no Time "
                   "Spent column)"),
    ("parent", "parent task checks (no Parent ID "
               "column)"),
    ("url", "url checks (no URL column)"),
)


class Finding:
    """One audit finding for one task.

    task is the task id (or row number when the id is
    missing, or "backlog" for a whole-file finding);
    code is the check code, for example "overdue-open".
    """

    def __init__(self, task, code, severity, message,
                 line=None):
        self.task = task
        self.code = code
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"task": self.task, "code": self.code,
                "severity": self.severity,
                "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.code, self.task,
                                   self.message)


def parse_timestamp(text):
    """Parse a timestamp string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a
    trailing Z is handled) plus the date forms ClickUp
    exports and workspace date formats produce, such
    as Dec 25, 2026 and 25/12/2026. A naive timestamp
    is read as UTC. Returns None for an empty string
    or a value that matches no known format, so
    callers can report it instead of crashing.
    """
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    candidate = text.replace(",", " ")
    candidate = " ".join(candidate.split())
    iso_candidate = text
    if iso_candidate.endswith(("Z", "z")):
        iso_candidate = iso_candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(iso_candidate)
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


def normalize_header(name):
    """Normalize a header cell for alias matching."""
    cleaned = name.strip().lower().lstrip("\ufeff")
    for char in "_-()/:.":
        cleaned = cleaned.replace(char, " ")
    return " ".join(cleaned.split())


def normalize_name(text):
    """Normalize a task name for duplicate comparison.

    Lowercases and drops every character that is not
    a letter or digit, so "Fix login redirect",
    "FIX LOGIN REDIRECT!", and "fix-login-redirect"
    all normalize the same way.
    """
    if text is None:
        return ""
    return "".join(char for char in text.strip().lower()
                   if char.isalnum())


def is_placeholder_name(text):
    """Return True when a task name is empty or a placeholder."""
    return normalize_name(text) in PLACEHOLDER_NAMES


def classify_status(text):
    """Classify a status as open, closed, or unknown.

    Custom status names are matched on the words they
    carry, so "In Progress", "To Do", and "Closed"
    classify the way a human would read them. A blank
    status is "missing"; anything else unrecognised
    is "unknown" and treated as open, because a
    custom ClickUp status is an open status unless it
    is the closed one.
    """
    if text is None:
        return "missing"
    cleaned = " ".join(text.strip().lower()
                       .replace("-", " ")
                       .replace("_", " ").split())
    if not cleaned:
        return "missing"
    for word in STATUS_OPEN_WORDS:
        if word in cleaned:
            return "open"
    for word in STATUS_CLOSED_WORDS:
        if word in cleaned:
            return "closed"
    return "unknown"


def parse_priority(text):
    """Parse a priority value, returning a canonical word or None.

    Urgent, High, Normal, and Low are the ClickUp
    priorities; Highest, Critical, Medium, P0 to P3,
    and the numeric 1 to 4 forms map onto them. A
    blank value and an unrecognised value both return
    None; callers tell them apart by the raw text.
    """
    if text is None:
        return None
    cleaned = text.strip().lower()
    if cleaned.endswith(".0"):
        cleaned = cleaned[:-2]
    return PRIORITY_WORDS.get(cleaned)


def parse_duration_hours(text):
    """Parse a time estimate or spent value into hours, or None.

    Accepts the forms ClickUp exports and re-saved
    files produce: "2h 30m", "2h", "90m", "1.5h",
    "2:30" (hours and minutes), "5400s", "3600000ms",
    a plain number read as hours, and a large plain
    integer of 100000 or more read as milliseconds,
    which is how the ClickUp API stores time. Returns
    None for an empty string or a value that matches
    no known form, and a negative number for a
    negative value, so callers can report both.
    """
    if text is None:
        return None
    cleaned = text.strip().lower().replace(",", "")
    if not cleaned:
        return None
    sign = 1.0
    if cleaned.startswith("-"):
        sign = -1.0
        cleaned = cleaned[1:].strip()
    if not cleaned:
        return None
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*:\s*(\d{1,2})"
                         r"(?::(\d{1,2}))?", cleaned)
    if match:
        hours = float(match.group(1))
        hours += int(match.group(2)) / 60.0
        if match.group(3):
            hours += int(match.group(3)) / 3600.0
        return round(sign * hours, 6)
    total = 0.0
    rest = cleaned
    unit_hours = {"d": 24.0, "h": 1.0, "m": 1.0 / 60.0,
                  "s": 1.0 / 3600.0, "ms": 1.0 / 3600000.0}
    found = False
    while rest:
        match = re.match(r"(\d+(?:\.\d+)?)\s*"
                         r"(ms|d|h|m|s)\b\s*", rest)
        if not match:
            break
        found = True
        total += float(match.group(1)) \
            * unit_hours[match.group(2)]
        rest = rest[match.end():]
    if found and not rest:
        return round(sign * total, 6)
    if found:
        return None
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if value >= 100000:
        value = value / 3600000.0
    return round(sign * value, 6)


def format_hours(hours):
    """Format an hours value for a finding message."""
    if hours is None:
        return "none"
    if float(hours).is_integer():
        return "%dh" % int(hours)
    return "%.1fh" % hours


def person_is_missing(text):
    """Return True when an assignee value is nobody."""
    if text is None:
        return True
    people = split_list_cell(text)
    if not people:
        return True
    return all(person.strip().lower() in NO_PERSON
               for person in people)


def split_list_cell(text):
    """Split a comma joined cell into values.

    Tags and assignees are comma joined in one cell
    in a ClickUp export. Semicolons split too, for
    exports that were re-saved by hand.
    """
    if text is None:
        return []
    return [item.strip()
            for item in re.split(r"[;,]", text)
            if item.strip()]


def default_opts():
    """Return the default audit options."""
    return {
        "stale_days": DEFAULT_STALE_DAYS,
        "max_examples": DEFAULT_MAX_EXAMPLES,
        "verbose": False,
    }


def parse_csv_text(text, as_of):
    """Parse CSV text and return (tasks, findings)."""
    reader = csv.reader(io.StringIO(text))
    return _parse_reader(reader, "<text>", as_of)


def parse_csv(path, as_of):
    """Parse a ClickUp task CSV export.

    Returns (tasks, findings). Rows with the wrong
    number of fields are reported and skipped, never
    a crash. A UTF-8 BOM header is handled. Extra
    columns, including custom fields, are ignored.
    The path "-" reads from stdin.
    """
    if path == "-":
        reader = csv.reader(sys.stdin)
        return _parse_reader(reader, "stdin", as_of)
    try:
        handle = open(path, newline="",
                      encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    with handle:
        reader = csv.reader(handle)
        return _parse_reader(reader, path, as_of)


def _parse_reader(reader, source, as_of):
    """Parse rows from a csv reader into tasks and findings."""
    findings = []
    tasks = []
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
        indexes = []
        for spelling in spellings:
            indexes.extend(
                index for index, name in enumerate(normalized)
                if name == spelling)
        if indexes:
            columns[field] = sorted(set(indexes))
    if "task_id" not in columns and "name" not in columns:
        raise ValueError(
            "%s has no Task ID column (aliases tried: %s) "
            "and no Task Name column (aliases tried: %s), "
            "so it does not look like a ClickUp task "
            "export (header is: %s)"
            % (source,
               ", ".join(FIELD_HEADERS["task_id"]),
               ", ".join(FIELD_HEADERS["name"]),
               ", ".join(name.strip() for name in header)))

    def cell(row, field):
        """First non-empty scalar value across repeats."""
        for index in columns.get(field, []):
            value = row[index].strip()
            if value:
                return value
        return ""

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
        raw_id = cell(row, "task_id")
        task_id = raw_id or "row %d" % line_number
        if "task_id" in columns and not raw_id:
            findings.append(Finding(
                task_id, "empty-task-id", "error",
                "row has no task id, so the task is "
                "reported by its row number",
                line=line_number))
        elif raw_id:
            if raw_id in seen_ids:
                findings.append(Finding(
                    task_id, "duplicate-task-id", "error",
                    "task id appears more than once in "
                    "the export, so merged exports or a "
                    "re-import duplicated the task",
                    line=line_number))
            else:
                seen_ids.add(raw_id)

        name = cell(row, "name")
        if "name" in columns and is_placeholder_name(name):
            if not name.strip():
                detail = "task has an empty name"
            else:
                detail = ("task name %r is a bare "
                          "placeholder" % name)
            findings.append(Finding(
                task_id, "empty-name", "error",
                "%s, so the task cannot be searched or "
                "triaged by name" % detail,
                line=line_number))

        status = cell(row, "status")
        priority_raw = cell(row, "priority")
        record = {
            "task_id": task_id,
            "raw_id": raw_id,
            "name": name,
            "status": status,
            "status_class": classify_status(status),
            "assignee": cell(row, "assignee"),
            "priority_raw": priority_raw,
            "priority": parse_priority(priority_raw),
            "list": cell(row, "list"),
            "folder": cell(row, "folder"),
            "space": cell(row, "space"),
            "tags": split_list_cell(cell(row, "tags")),
            "parent": cell(row, "parent"),
            "url": cell(row, "url"),
            "created": None,
            "updated": None,
            "closed_at": None,
            "start": None,
            "due": None,
            "created_blank": False,
            "updated_blank": False,
            "closed_at_blank": False,
            "start_blank": False,
            "due_blank": False,
            "time_estimate": None,
            "time_spent": None,
            "time_estimate_blank": False,
            "time_spent_blank": False,
            "line": line_number,
        }
        for field in FIELD_HEADERS:
            record["has_%s_column" % field] = \
                field in columns

        for field, label in DATE_FIELDS:
            if field not in columns:
                continue
            raw = cell(row, field)
            if not raw:
                record[field + "_blank"] = True
                continue
            parsed = parse_timestamp(raw)
            if parsed is None:
                findings.append(Finding(
                    task_id, "invalid-date", "error",
                    "%s %r is not a readable date"
                    % (label, raw), line=line_number))
            else:
                record[field] = parsed
                # A future start or due date is a plan,
                # not an error. Future created,
                # updated, or closed dates are
                # contradictions.
                if parsed > as_of \
                        and field not in FUTURE_OK_FIELDS:
                    findings.append(Finding(
                        task_id, "future-date", "error",
                        "%s %s is after the as-of date %s"
                        % (label,
                           parsed.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M")),
                        line=line_number))

        for field, label in TIME_FIELDS:
            if field not in columns:
                continue
            raw = cell(row, field)
            if not raw:
                record[field + "_blank"] = True
                continue
            parsed = parse_duration_hours(raw)
            if parsed is None or parsed < 0:
                findings.append(Finding(
                    task_id, "invalid-time", "error",
                    "%s %r is not a readable duration"
                    % (label, raw), line=line_number))
            else:
                record[field] = parsed

        # Closed means a closed-reading status, or a
        # Date Closed with no Status column to read.
        # An unknown custom status reads as open.
        if record["has_status_column"]:
            record["is_closed"] = \
                record["status_class"] == "closed"
        else:
            record["is_closed"] = \
                record["closed_at"] is not None
        tasks.append(record)
    return tasks, findings


def audit(tasks, as_of, opts=None):
    """Audit parsed tasks and return findings."""
    if opts is None:
        opts = default_opts()
    stale_days = opts["stale_days"]
    findings = []

    def add(task, code, severity, message):
        findings.append(Finding(task["task_id"], code,
                                severity, message,
                                line=task["line"]))

    # Id and name lookups for parent references, which
    # carry the parent task id in the export and the
    # parent task name in some re-saved variants.
    by_name = {}
    by_id = {}
    for task in tasks:
        normalized = normalize_name(task["name"])
        if normalized:
            by_name.setdefault(normalized, []).append(task)
        if task["raw_id"]:
            by_id.setdefault(task["raw_id"], []).append(task)

    def resolve(reference):
        """Tasks a parent reference names."""
        if reference in by_id:
            return by_id[reference]
        return by_name.get(normalize_name(reference), [])

    for task in tasks:
        is_open = not task["is_closed"]
        created = task["created"]
        updated = task["updated"]
        closed_at = task["closed_at"]
        due = task["due"]
        start = task["start"]
        estimate = task["time_estimate"]
        spent = task["time_spent"]

        # Status and Date Closed must agree, when both
        # columns are present.
        if task["has_status_column"] \
                and task["has_closed_at_column"]:
            if is_open and closed_at is not None:
                add(task, "open-with-closed-date", "error",
                    "status %r reads as open but Date "
                    "Closed is %s, so open reports and "
                    "done reports both claim it"
                    % (task["status"],
                       closed_at.strftime("%Y-%m-%d")))
            if task["is_closed"] and closed_at is None \
                    and task["closed_at_blank"]:
                add(task, "closed-no-date", "warning",
                    "task is closed with no Date Closed, "
                    "so cycle time cannot be measured")
        if task["has_status_column"] \
                and task["status_class"] == "missing":
            add(task, "missing-status", "warning",
                "task has no status, so it reads as open "
                "in every board and list view")

        # Date order contradictions.
        if created is not None and updated is not None \
                and updated < created:
            add(task, "updated-before-created", "error",
                "Date Updated %s is before the Date "
                "Created %s, so the task was changed "
                "before it existed"
                % (updated.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M")))
        if created is not None and closed_at is not None \
                and closed_at < created:
            add(task, "closed-before-created", "error",
                "Date Closed %s is before the Date "
                "Created %s"
                % (closed_at.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M")))
        if start is not None and due is not None \
                and start.date() > due.date():
            add(task, "start-after-due", "error",
                "Start Date %s is after the Due Date %s, "
                "so the task is scheduled to start after "
                "it is due"
                % (start.strftime("%Y-%m-%d"),
                   due.strftime("%Y-%m-%d")))
        if start is not None and closed_at is not None \
                and closed_at.date() < start.date():
            add(task, "closed-before-start", "error",
                "task was closed %s, before its Start "
                "Date %s"
                % (closed_at.strftime("%Y-%m-%d"),
                   start.strftime("%Y-%m-%d")))
        if created is not None and due is not None \
                and due.date() < created.date():
            add(task, "due-before-created", "warning",
                "Due Date %s is before the Date Created "
                "%s, so the task was overdue the day it "
                "was created"
                % (due.strftime("%Y-%m-%d"),
                   created.strftime("%Y-%m-%d")))
        if task["has_created_column"] \
                and task["created_blank"]:
            add(task, "missing-created-date", "warning",
                "task has no Date Created, so its age "
                "cannot be judged")

        # Open work hygiene.
        if is_open and due is not None and due < as_of:
            days = max(1, (as_of.date() - due.date()).days)
            add(task, "overdue-open", "error",
                "task was due %s and is still open, %d "
                "%s overdue"
                % (due.strftime("%Y-%m-%d"), days,
                   "day" if days == 1 else "days"))
            if days >= LONG_OVERDUE_DAYS:
                add(task, "long-overdue-open", "warning",
                    "open task is %d days past its due "
                    "date, at least %d, so it needs a "
                    "decision rather than another week"
                    % (days, LONG_OVERDUE_DAYS))
        if task["is_closed"] and due is not None \
                and due.date() > as_of.date():
            add(task, "closed-future-due", "warning",
                "task is closed but its Due Date %s is "
                "still in the future, so the plan was "
                "never updated to match the finish"
                % due.strftime("%Y-%m-%d"))
        if is_open:
            last_touch = updated or created
            silent_days = None
            if last_touch is not None:
                silent_days = (as_of - last_touch).days
                if silent_days >= stale_days:
                    add(task, "stale-open", "warning",
                        "open task has not been updated "
                        "since %s, at least %d days "
                        "before the audit date"
                        % (last_touch.strftime("%Y-%m-%d"),
                           stale_days))
            if created is not None:
                age_days = (as_of - created).days
                if age_days >= OLD_OPEN_DAYS:
                    add(task, "very-old-open", "warning",
                        "open task was created %s, %d "
                        "days before the audit date, and "
                        "is still open"
                        % (created.strftime("%Y-%m-%d"),
                           age_days))
            if task["has_assignee_column"] \
                    and person_is_missing(task["assignee"]):
                add(task, "unassigned-open", "warning",
                    "open task has no assignee, so nobody "
                    "owns the next step")
            if task["has_due_column"] and task["due_blank"]:
                add(task, "missing-due-date", "warning",
                    "open task has no due date, so "
                    "nothing forces a decision on it")
            if task["has_list_column"] \
                    and not task["list"].strip():
                add(task, "missing-list", "warning",
                    "open task has no list, so it sits "
                    "outside every list view")
            if task["has_space_column"] \
                    and not task["space"].strip():
                add(task, "missing-space", "warning",
                    "open task has no space, so it sits "
                    "outside every space view")
            if task["priority"] in HIGH_PRIORITIES \
                    and silent_days is not None \
                    and silent_days >= URGENT_STALE_DAYS:
                add(task, "urgent-stale", "warning",
                    "%s priority open task has not been "
                    "updated since %s, at least %d days "
                    "before the audit date"
                    % (task["priority"],
                       last_touch.strftime("%Y-%m-%d"),
                       URGENT_STALE_DAYS))

        # Priority hygiene, open tasks only for the
        # missing case; an unrecognised value warns on
        # any task because it breaks priority reports.
        if task["has_priority_column"]:
            if is_open and not task["priority_raw"]:
                add(task, "missing-priority", "warning",
                    "open task has no priority, so it "
                    "sorts below work that was triaged")
            elif task["priority_raw"] \
                    and task["priority"] is None:
                add(task, "unknown-priority", "warning",
                    "priority %r is not a ClickUp "
                    "priority (urgent, high, normal, "
                    "low), so priority reports will "
                    "misfile it" % task["priority_raw"])

        # Time estimate versus time spent.
        if estimate is not None and spent is not None \
                and estimate > 0 and spent > estimate:
            ratio = spent / estimate
            severity = ("error"
                        if ratio >= SEVERE_OVERRUN_RATIO
                        else "warning")
            add(task, "time-overrun", severity,
                "time spent %s is %.1f times the "
                "estimate %s, so the estimate or the "
                "scope was wrong"
                % (format_hours(spent), ratio,
                   format_hours(estimate)))
        if task["is_closed"] \
                and task["has_time_estimate_column"] \
                and task["has_time_spent_column"] \
                and estimate is not None and estimate > 0 \
                and (spent is None or spent == 0):
            add(task, "estimate-no-time-closed", "warning",
                "closed task carries a %s estimate but "
                "no time spent, so the time was never "
                "logged or the work never happened"
                % format_hours(estimate))
        if task["has_time_estimate_column"] \
                and spent is not None and spent > 0 \
                and (estimate is None or estimate == 0):
            add(task, "spent-no-estimate", "warning",
                "task has %s of time spent with no "
                "estimate, so the overrun cannot be "
                "judged" % format_hours(spent))

        # URL shape.
        if task["has_url_column"] and task["url"] \
                and not task["url"].lower().startswith(
                    ("http://", "https://")):
            add(task, "invalid-url", "warning",
                "url %r does not start with http:// or "
                "https://, so it will not open as a "
                "link" % task["url"])

        # Parent task references.
        if task["has_parent_column"] and task["parent"]:
            if task["parent"] == task["raw_id"] \
                    and task["raw_id"] or (
                        normalize_name(task["parent"])
                        == normalize_name(task["name"])
                        and task["name"]
                        and task["parent"] not in by_id):
                add(task, "self-parent", "error",
                    "task names itself as its parent task, "
                    "so it rolls up into itself")
            else:
                parents = resolve(task["parent"])
                if not parents:
                    add(task, "orphaned-subtask", "error",
                        "parent %r matches no task in "
                        "this export, so the subtask "
                        "rolls up into nothing"
                        % task["parent"])
                elif is_open and all(
                        parent["is_closed"]
                        for parent in parents):
                    add(task, "parent-closed-subtask-open",
                        "error",
                        "parent task %r is closed but "
                        "this subtask is still open, so "
                        "the parent was closed over live "
                        "work" % task["parent"])

    # Duplicate open task names in the same list. The
    # first open task with a name is the original;
    # later ones are flagged against it. Closed
    # duplicates are history, often recurring work,
    # and never flagged.
    first_by_name = {}
    for task in tasks:
        if task["is_closed"]:
            continue
        normalized = normalize_name(task["name"])
        if not normalized \
                or normalized in PLACEHOLDER_NAMES:
            continue
        key = (normalized, task["list"].strip().lower())
        original = first_by_name.get(key)
        if original is None:
            first_by_name[key] = task
        else:
            findings.append(Finding(
                task["task_id"], "duplicate-name-open",
                "warning",
                "open task duplicates the name of %s "
                "(%r) in the same list, so the list "
                "carries the same work twice"
                % (original["task_id"], task["name"]),
                line=task["line"]))

    # Tag case variants: the same tag filed as Bug and
    # bug splits every tag report in two. The most
    # common spelling is canonical; tasks carrying a
    # different spelling are flagged once per tag.
    spellings = defaultdict(Counter)
    for task in tasks:
        for tag in task["tags"]:
            spellings[tag.lower()][tag] += 1
    canonical = {}
    for lowered, counter in spellings.items():
        if len(counter) > 1:
            canonical[lowered] = sorted(
                counter.items(),
                key=lambda item: (-item[1], item[0]))[0][0]
    for task in tasks:
        flagged = set()
        for tag in task["tags"]:
            lowered = tag.lower()
            if lowered in canonical \
                    and tag != canonical[lowered] \
                    and lowered not in flagged:
                flagged.add(lowered)
                findings.append(Finding(
                    task["task_id"], "tag-case-variant",
                    "warning",
                    "tag %r is also filed as %r in this "
                    "export, so tag reports split the "
                    "same tag in two"
                    % (tag, canonical[lowered]),
                    line=task["line"]))

    # One assignee holding most of the overdue work.
    overdue = [task for task in tasks
               if not task["is_closed"]
               and task["due"] is not None
               and task["due"] < as_of]
    counts = Counter()
    for task in overdue:
        for person in split_list_cell(task["assignee"]):
            if person.strip().lower() not in NO_PERSON:
                counts[person] += 1
    if len(overdue) >= CONCENTRATION_MIN_OVERDUE and counts:
        top_name, top_count = sorted(
            counts.items(),
            key=lambda item: (-item[1], item[0]))[0]
        if top_count >= CONCENTRATION_MIN_HELD \
                and top_count * 2 > len(overdue):
            findings.append(Finding(
                "backlog", "overdue-concentration",
                "warning",
                "%s holds %d of %d overdue tasks, more "
                "than half, so one person is the "
                "bottleneck for late work"
                % (top_name, top_count, len(overdue))))
    return findings


def risk_level(score):
    """Return the risk level for a per-task risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def skipped_checks(tasks):
    """Return notes for checks switched off by absent columns."""
    if not tasks:
        return []
    first = tasks[0]
    return [note for field, note in SKIPPED_BY_FIELD
            if not first["has_%s_column" % field]]


def summarize(tasks, findings, as_of, opts=None):
    """Return the summary counts for tasks and findings."""
    if opts is None:
        opts = default_opts()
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

    per_task = []
    for task in tasks:
        task_errors, task_warnings = by_line[task["line"]]
        score = 10 * task_errors + 3 * task_warnings
        per_task.append({
            "task": task["task_id"],
            "name": task["name"],
            "status": task["status"] or (
                "Closed" if task["is_closed"] else "Open"),
            "priority": task["priority"]
                        or task["priority_raw"] or "-",
            "list": task["list"] or "-",
            "assignee": (task["assignee"]
                         if not person_is_missing(
                             task["assignee"])
                         else "(unassigned)"),
            "errors": task_errors,
            "warnings": task_warnings,
            "score": score,
            "risk": risk_level(score),
        })
    per_task.sort(key=lambda entry: (-entry["score"],
                                     entry["task"]))

    open_tasks = [task for task in tasks
                  if not task["is_closed"]]
    closed_tasks = [task for task in tasks
                    if task["is_closed"]]
    overdue_tasks = [task for task in open_tasks
                     if task["due"] is not None
                     and task["due"] < as_of]
    has_assignee_column = any(
        task["has_assignee_column"] for task in tasks)
    unassigned_open = (
        sum(1 for task in open_tasks
            if person_is_missing(task["assignee"]))
        if has_assignee_column else 0)
    stale_open = 0
    for task in open_tasks:
        last_touch = task["updated"] or task["created"]
        if last_touch is not None and (
                as_of - last_touch).days >= opts["stale_days"]:
            stale_open += 1
    urgent_open = sum(1 for task in open_tasks
                      if task["priority"]
                      in HIGH_PRIORITIES)
    time_overruns = sum(1 for item in findings
                        if item.code == "time-overrun")

    def count_table(values):
        counter = Counter(values)
        return dict(sorted(counter.items(),
                           key=lambda item: (-item[1],
                                             item[0])))

    by_status = {}
    if any(task["has_status_column"] for task in tasks):
        by_status = count_table(
            task["status"] or "(no status)"
            for task in tasks)
    by_list = {}
    if any(task["has_list_column"] for task in tasks):
        by_list = count_table(
            task["list"] or "(no list)" for task in tasks)
    by_space = {}
    if any(task["has_space_column"] for task in tasks):
        by_space = count_table(
            task["space"] or "(no space)"
            for task in tasks)
    by_priority = {}
    if any(task["has_priority_column"] for task in tasks):
        by_priority = count_table(
            task["priority"]
            or (task["priority_raw"] + " (unknown)"
                if task["priority_raw"]
                else "(no priority)")
            for task in tasks)

    assignee_table = {}
    if has_assignee_column:
        for task in open_tasks:
            people = [person for person in
                      split_list_cell(task["assignee"])
                      if person.strip().lower()
                      not in NO_PERSON]
            if not people:
                people = ["(unassigned)"]
            for name in people:
                entry = assignee_table.setdefault(
                    name, {"assignee": name, "open": 0,
                           "overdue": 0, "errors": 0,
                           "warnings": 0})
                entry["open"] += 1
                if task["due"] is not None \
                        and task["due"] < as_of:
                    entry["overdue"] += 1
                entry["errors"] += by_line[task["line"]][0]
                entry["warnings"] += by_line[task["line"]][1]
    by_assignee = sorted(
        assignee_table.values(),
        key=lambda entry: (-entry["open"],
                           entry["assignee"]))
    busiest = None
    for entry in by_assignee:
        if entry["assignee"] != "(unassigned)":
            busiest = entry
            break
    if busiest is None and by_assignee:
        busiest = by_assignee[0]

    aging = {"1-7 days": 0, "8-30 days": 0,
              "31-90 days": 0, "over 90 days": 0}
    for task in overdue_tasks:
        days = max(1, (as_of.date() - task["due"].date()).days)
        if days <= 7:
            aging["1-7 days"] += 1
        elif days <= 30:
            aging["8-30 days"] += 1
        elif days <= 90:
            aging["31-90 days"] += 1
        else:
            aging["over 90 days"] += 1

    cycle_days = [
        (task["closed_at"] - task["created"]).days
        for task in tasks
        if task["closed_at"] is not None
        and task["created"] is not None
        and task["closed_at"] >= task["created"]]
    median_cycle = (statistics.median(cycle_days)
                    if cycle_days else None)
    if median_cycle is not None \
            and float(median_cycle).is_integer():
        median_cycle = int(median_cycle)

    denom = max(len(tasks), 1)
    health = max(
        0, 100 - (100 * len(errors)
                  + 20 * len(warnings)) // denom)
    by_code = Counter(item.code for item in findings)
    return {
        "tasks": len(tasks),
        "findings": len(findings),
        "errors": len(errors),
        "warnings": len(warnings),
        "health_score": health,
        "open_tasks": len(open_tasks),
        "closed_tasks": len(closed_tasks),
        "overdue_tasks": len(overdue_tasks),
        "unassigned_open": unassigned_open,
        "stale_open": stale_open,
        "urgent_high_open": urgent_open,
        "time_overruns": time_overruns,
        "median_cycle_days": median_cycle,
        "by_status": by_status,
        "by_list": by_list,
        "by_space": by_space,
        "by_priority": by_priority,
        "by_assignee": by_assignee,
        "busiest_assignee": busiest,
        "overdue_aging": aging,
        "findings_by_code": dict(sorted(
            by_code.items(),
            key=lambda item: (-item[1], item[0]))),
        "skipped_checks": skipped_checks(tasks),
        "per_task": per_task,
    }


def render_text(summary, findings, opts, as_of):
    """Render the text report."""
    lines = []
    lines.append("clickup-task-doctor %s" % VERSION)
    lines.append("Tasks: %d  Open: %d  Closed: %d"
                 % (summary["tasks"],
                    summary["open_tasks"],
                    summary["closed_tasks"]))
    lines.append(
        "Audit date: %s  Stale limit: %d days"
        % (as_of.strftime("%Y-%m-%d %H:%M"),
           opts["stale_days"]))
    lines.append("Health score: %d/100"
                 % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"],
                    summary["warnings"]))
    lines.append("Overdue: %d  Unassigned open: %d  "
                 "Stale open: %d  Urgent/high open: %d  "
                 "Time overruns: %d"
                 % (summary["overdue_tasks"],
                    summary["unassigned_open"],
                    summary["stale_open"],
                    summary["urgent_high_open"],
                    summary["time_overruns"]))
    median_cycle = summary["median_cycle_days"]
    lines.append("Median cycle time: %s"
                 % ("%s days" % median_cycle
                    if median_cycle is not None
                    else "n/a"))
    busiest = summary["busiest_assignee"]
    if busiest is not None and busiest["open"] > 0:
        count = busiest["open"]
        word = "task" if count == 1 else "tasks"
        lines.append(
            "Busiest assignee: %s with %d open %s"
            % (busiest["assignee"], count, word))
    if summary["skipped_checks"]:
        lines.append("Skipped checks: %s"
                     % "; ".join(summary["skipped_checks"]))
    for title, key in (("By status:", "by_status"),
                       ("By list:", "by_list"),
                       ("By space:", "by_space"),
                       ("By priority:", "by_priority")):
        if summary[key]:
            lines.append("")
            lines.append(title)
            for name, count in summary[key].items():
                lines.append("  %s: %d" % (name, count))
    if summary["overdue_tasks"]:
        lines.append("Overdue aging:")
        for bucket, count in \
                summary["overdue_aging"].items():
            lines.append("  %s: %d" % (bucket, count))
    if summary["by_assignee"]:
        lines.append("")
        lines.append("Open tasks per assignee:")
        lines.append("%-20s %5s %7s %6s %8s"
                     % ("assignee", "open", "overdue",
                        "errors", "warnings"))
        for entry in summary["by_assignee"]:
            lines.append("%-20s %5d %7d %6d %8d"
                         % (entry["assignee"][:20],
                            entry["open"], entry["overdue"],
                            entry["errors"],
                            entry["warnings"]))
    lines.append("")
    lines.append("Per-task health table (riskiest first):")
    lines.append("%-12s %-28s %-12s %-9s %-16s %-16s "
                 "%6s %8s %5s %-6s"
                 % ("task", "name", "status", "priority",
                    "list", "assignee", "errors",
                    "warnings", "score", "risk"))
    for entry in summary["per_task"]:
        lines.append(
            "%-12s %-28s %-12s %-9s %-16s %-16s %6d %8d "
            "%5d %-6s"
            % (entry["task"], entry["name"][:28],
               entry["status"][:12],
               entry["priority"][:9],
               entry["list"][:16],
               entry["assignee"][:16], entry["errors"],
               entry["warnings"], entry["score"],
               entry["risk"]))
    if findings:
        lines.append("")
        lines.append("Findings by code:")
        for code, count in \
                summary["findings_by_code"].items():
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
                         % (severity.upper(), code,
                            len(group)))
            if opts["verbose"]:
                shown = group
            else:
                shown = group[:opts["max_examples"]]
            for item in shown:
                lines.append("  %s: %s"
                             % (item.task, item.message))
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
        "tool": "clickup-task-doctor",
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
    writer.writerow(["task", "code", "severity",
                     "message"])
    for item in findings:
        writer.writerow([item.task, item.code,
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
        prog="clickup-task-doctor",
        description="Audit a ClickUp task CSV export "
                    "for overdue, unassigned, stale, "
                    "duplicate, and orphaned tasks, time "
                    "overruns, and workspace "
                    "contradictions.")
    parser.add_argument("csv_file",
                        help="ClickUp task CSV to audit, "
                        "or - to read from stdin")
    parser.add_argument(
        "--stale-days", type=int,
        default=DEFAULT_STALE_DAYS,
        help="an open task not updated for at least "
        "this many days is stale (default: 30)")
    parser.add_argument(
        "--as-of", default=None,
        help="date to compare created, updated, "
        "closed, start, and due dates against, for "
        "example 2026-12-25 (default: now)")
    parser.add_argument(
        "--format", choices=["text", "json", "csv"],
        default=None,
        help="report format; csv is one finding per "
        "row (default: text)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument(
        "--strict", action="store_true",
        help="also exit 1 on warnings")
    parser.add_argument(
        "--fail-on", choices=["error", "warning",
                              "never"],
        default="error",
        help="severity that makes the run exit 1 "
        "(default: error; never is report only)")
    parser.add_argument(
        "--verbose", action="store_true",
        help="show every finding, not just examples")
    parser.add_argument(
        "--max-examples", type=int,
        default=DEFAULT_MAX_EXAMPLES,
        help="findings shown per code in the text "
        "report (default: 5)")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--version", action="version",
                        version="clickup-task-doctor "
                        + VERSION)
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    for name, value in (
            ("--stale-days", args.stale_days),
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
        "stale_days": args.stale_days,
        "max_examples": args.max_examples,
        "verbose": args.verbose,
    })
    try:
        tasks, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(tasks, as_of, opts))
    summary = summarize(tasks, findings, as_of, opts)
    report_format = args.format or "text"
    if args.json:
        report_format = "json"
    if report_format == "json":
        report = render_json(summary, findings, as_of)
    elif report_format == "csv":
        report = render_csv(findings)
    else:
        report = render_text(summary, findings, opts,
                             as_of)
    if args.out is not None:
        try:
            with open(args.out, "w",
                      encoding="utf-8") as handle:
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
