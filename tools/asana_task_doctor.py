"""Asana task audit CLI.

Reads an Asana project CSV export (one row per task,
subtasks as their own rows: task id, created at,
completed at, last modified, name, section or column,
assignee and assignee email, start date, due date,
tags, notes, projects, parent task, blocked by, and
blocking when present, plus any custom field columns,
which are ignored) and audits it for the project rot
Asana itself never reports: duplicate task ids from
merged exports, duplicate open task names in the same
project and section, open tasks past their due date,
unassigned open work, open work with no due date,
tasks completed after their due date, completed dates
before created dates, start dates after due dates,
stale open tasks nobody has touched, very old open
tasks, subtasks whose parent task is not in the file,
parents completed while subtasks remain open, blocked
by entries naming completed or missing tasks, assignee
and assignee email disagreeing, one assignee holding
most of the overdue work, low context tasks with no
notes and no tags, and sections that read as done
while the task is still open, or the reverse.

Asana reports progress inside the product, but no free
offline CLI audits the project CSV export itself for
these contradictions, so finding them takes a per-task
audit of the export. This tool does that audit locally,
with no account, no API token, and no network, which
matters when the export is the whole project.

A blank Completed At means the task is open. Tags,
Projects, Blocked By, and Blocking are comma joined in
one cell, and Parent Task holds the parent task name.
Header aliases cover the export variants seen in the
wild, so a search view export and a project export both
read. Optional columns that are absent entirely switch
their checks off instead of flagging every row.

Each problem is a finding with a task id (or row number
when the id is missing), a check code, a severity
(error or warning), and a message. Errors are
contradictions and badly recorded tasks; warnings are
patterns worth investigating. By default the run exits
1 when any error is found; --strict also fails on
warnings, and --fail-on never makes the run report
only.

A bad row is reported as a finding and skipped, so one
bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 asana_task_doctor.py examples/sample.csv --as-of 2026-12-23
    python3 asana_task_doctor.py project.csv --json --check
    python3 asana_task_doctor.py project.csv --as-of 2026-12-23 --stale-days 14
    cat project.csv | python3 asana_task_doctor.py -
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
# Overdue concentration: at least this many overdue
# tasks in the file, at least this many held by one
# assignee, and that assignee holding more than half
# of all overdue work.
CONCENTRATION_MIN_OVERDUE = 4
CONCENTRATION_MIN_HELD = 3

# Section classification. Section names are custom, so
# sections are classified by the words they carry. A
# section matching neither set is unknown and the
# section checks skip it, never guessed at. Negated
# done words are checked first, so "Not done" reads
# as open.
SECTION_OPEN_WORDS = ("not done", "incomplete",
                      "unfinished", "to do", "todo",
                      "in progress", "doing", "backlog",
                      "new", "open", "in review",
                      "review", "waiting", "blocked",
                      "upcoming", "recently assigned",
                      "do today", "do next week",
                      "in flight", "active", "triage")
SECTION_DONE_WORDS = ("done", "complete", "completed",
                      "finished", "closed", "shipped",
                      "resolved", "archived", "launched")

# Assignee values that mean nobody.
NO_PERSON = ("", "unassigned", "none", "-", "anonymous",
             "n/a", "na")

PLACEHOLDER_NAMES = ("", "noname", "none", "na",
                     "untitled", "notitle", "test",
                     "testing", "tbd", "newtask")

TRUE_WORDS = ("true", "yes", "y", "1", "completed",
              "complete", "done")
FALSE_WORDS = ("false", "no", "n", "0", "incomplete",
               "open", "")

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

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
# all match, and "Section/Column" matches
# "section column". A field may match several columns
# at once; the first non-empty scalar value wins.
FIELD_HEADERS = {
    "task_id": ("task id", "id", "gid", "task gid"),
    "name": ("name", "task name", "title"),
    "section": ("section column", "section", "column",
                "section name"),
    "assignee": ("assignee", "assigned to",
                 "assignee name", "owner"),
    "assignee_email": ("assignee email", "email",
                       "assignee e mail"),
    "created": ("created at", "created",
                "date created", "creation date"),
    "completed_at": ("completed at", "completed date",
                     "completion date", "date completed",
                     "completed"),
    "completed_flag": ("is completed", "task completed",
                       "complete", "is complete"),
    "last_modified": ("last modified",
                      "last modified at",
                      "modified at", "modified",
                      "updated at", "updated",
                      "last updated"),
    "start": ("start date", "start", "start at",
              "begins"),
    "due": ("due date", "due", "due at", "deadline",
            "due on"),
    "tags": ("tags", "tag", "labels"),
    "notes": ("notes", "note", "description",
              "task description"),
    "projects": ("projects", "project", "project name"),
    "parent": ("parent task", "parent",
               "parent task name", "parent name"),
    "blocked_by": ("blocked by", "dependencies",
                   "dependency", "waiting on"),
    "blocking": ("blocking", "blocks", "dependents"),
}

# The explicit completed date spellings, excluding the
# bare "completed", which some exports use as a
# true/false flag instead of a date.
COMPLETED_AT_EXPLICIT = ("completed at",
                         "completed date",
                         "completion date",
                         "date completed")

DATE_FIELDS = (
    ("created", "Created At"),
    ("completed_at", "Completed At"),
    ("last_modified", "Last Modified"),
    ("start", "Start Date"),
    ("due", "Due Date"),
)

# Date fields where a future value is a plan, never
# flagged. A future created, completed, or last
# modified date is a contradiction.
FUTURE_OK_FIELDS = ("start", "due")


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
    trailing Z is handled) plus the date forms Asana
    exports and workspace date formats produce, such
    as Dec 23, 2026 and 23/12/2026. A naive timestamp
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


def classify_section(text):
    """Classify a section as open, done, or unknown.

    Custom section names are matched on the words
    they carry, so "In Progress", "Recently assigned",
    and "Done" classify the way a human would read
    them. A blank section is "missing"; anything else
    unrecognised is "unknown" and the section checks
    skip it rather than guess.
    """
    if text is None:
        return "missing"
    cleaned = " ".join(text.strip().lower()
                       .replace("-", " ")
                       .replace("_", " ").split())
    if not cleaned:
        return "missing"
    for word in SECTION_OPEN_WORDS:
        if word in cleaned:
            return "open"
    for word in SECTION_DONE_WORDS:
        if word in cleaned:
            return "done"
    return "unknown"


def person_is_missing(text):
    """Return True when an assignee value is nobody."""
    if text is None:
        return True
    return text.strip().lower() in NO_PERSON


def email_is_valid(text):
    """Return True when an email value looks like an email."""
    if text is None:
        return False
    return bool(EMAIL_PATTERN.match(text.strip()))


def parse_bool_word(text):
    """Parse a true/false word, returning True, False, or None.

    Some exports carry a Completed column holding
    true or false instead of a Completed At date.
    Returns None when the value is not a boolean word,
    so the caller can try it as a date instead.
    """
    if text is None:
        return None
    cleaned = text.strip().lower()
    if cleaned in TRUE_WORDS:
        return True
    if cleaned in FALSE_WORDS and cleaned:
        return False
    return None


def split_list_cell(text):
    """Split a comma joined cell into values.

    Tags, Projects, Blocked By, and Blocking are comma
    joined in one cell in an Asana export. Semicolons
    split too, for exports that were re-saved by hand.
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
    """Parse an Asana project CSV export.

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
            "and no Name column (aliases tried: %s), so "
            "it does not look like an Asana project "
            "export (header is: %s)"
            % (source,
               ", ".join(FIELD_HEADERS["task_id"]),
               ", ".join(FIELD_HEADERS["name"]),
               ", ".join(name.strip() for name in header)))
    has_completed_at_explicit = any(
        name in COMPLETED_AT_EXPLICIT for name in normalized)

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

        assignee = cell(row, "assignee")
        assignee_email = cell(row, "assignee_email")
        if assignee_email \
                and not email_is_valid(assignee_email):
            findings.append(Finding(
                task_id, "invalid-assignee-email",
                "warning",
                "assignee email %r does not look like "
                "an email address, so assignment "
                "notifications and imports will miss it"
                % assignee_email, line=line_number))

        # A Completed column may hold a true/false word
        # instead of a date. Read the flag first, then
        # treat any remaining value as a date.
        completed_raw = cell(row, "completed_at")
        completed_flag = parse_bool_word(
            cell(row, "completed_flag"))
        completed_at_raw = completed_raw
        if completed_raw:
            word = parse_bool_word(completed_raw)
            if word is not None:
                if completed_flag is None:
                    completed_flag = word
                completed_at_raw = ""

        record = {
            "task_id": task_id,
            "raw_id": raw_id,
            "name": name,
            "has_name_column": "name" in columns,
            "section": cell(row, "section"),
            "has_section_column": "section" in columns,
            "assignee": assignee,
            "has_assignee_column": "assignee" in columns,
            "assignee_email": assignee_email,
            "has_assignee_email_column":
                "assignee_email" in columns,
            "tags": split_list_cell(cell(row, "tags")),
            "has_tags_column": "tags" in columns,
            "notes": cell(row, "notes"),
            "has_notes_column": "notes" in columns,
            "projects": split_list_cell(
                cell(row, "projects")),
            "has_projects_column": "projects" in columns,
            "parent": cell(row, "parent"),
            "has_parent_column": "parent" in columns,
            "blocked_by": split_list_cell(
                cell(row, "blocked_by")),
            "has_blocked_by_column":
                "blocked_by" in columns,
            "blocking": split_list_cell(
                cell(row, "blocking")),
            "has_blocking_column": "blocking" in columns,
            "completed_flag": completed_flag,
            "completed_at_raw": completed_at_raw,
            "has_completed_at_column":
                has_completed_at_explicit,
            "has_due_column": "due" in columns,
            "created": None,
            "completed_at": None,
            "last_modified": None,
            "start": None,
            "due": None,
            "created_blank": False,
            "completed_at_blank": False,
            "last_modified_blank": False,
            "start_blank": False,
            "due_blank": False,
            "has_created_column": "created" in columns,
            "has_last_modified_column":
                "last_modified" in columns,
            "line": line_number,
        }

        for field, label in DATE_FIELDS:
            if field not in columns:
                continue
            if field == "completed_at":
                raw = completed_at_raw
            else:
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
                # completed, or last modified dates are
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

        # Blank Completed At means open. A completed
        # date, a true flag, or an unreadable non-empty
        # Completed At value all read as completed; the
        # unreadable value already drew invalid-date.
        record["is_completed"] = bool(
            record["completed_at"] is not None
            or completed_flag is True
            or completed_at_raw)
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

    # Name and id lookups for parent and dependency
    # references, which carry task names in the export
    # and task ids in some re-saved variants.
    by_name = {}
    by_id = {}
    for task in tasks:
        normalized = normalize_name(task["name"])
        if normalized:
            by_name.setdefault(normalized, []).append(task)
        if task["raw_id"]:
            by_id.setdefault(task["raw_id"], []).append(task)

    def resolve(reference):
        """Tasks a parent or dependency reference names."""
        if reference in by_id:
            return by_id[reference]
        return by_name.get(normalize_name(reference), [])

    for task in tasks:
        is_open = not task["is_completed"]
        created = task["created"]
        completed_at = task["completed_at"]
        due = task["due"]
        start = task["start"]

        # Completed flag and completed date must agree.
        if task["completed_flag"] is False \
                and completed_at is not None:
            add(task, "completed-flag-mismatch", "error",
                "task is marked not completed but carries "
                "a Completed At date of %s, so open "
                "reports and done reports both claim it"
                % completed_at.strftime("%Y-%m-%d"))
        if task["completed_flag"] is True \
                and task["has_completed_at_column"] \
                and completed_at is None \
                and task["completed_at_blank"]:
            add(task, "completed-no-date", "warning",
                "task is marked completed with no "
                "Completed At date, so cycle time cannot "
                "be measured")

        # Date order contradictions.
        if created is not None and completed_at is not None \
                and completed_at < created:
            add(task, "completed-before-created", "error",
                "Completed At %s is before the Created "
                "At date %s"
                % (completed_at.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M")))
        if created is not None \
                and task["last_modified"] is not None \
                and task["last_modified"] < created:
            add(task, "modified-before-created", "error",
                "Last Modified %s is before the Created "
                "At date %s"
                % (task["last_modified"].strftime(
                    "%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M")))
        if start is not None and due is not None \
                and start.date() > due.date():
            add(task, "start-after-due", "error",
                "Start Date %s is after the Due Date %s, "
                "so the task is scheduled to start after "
                "it is due"
                % (start.strftime("%Y-%m-%d"),
                   due.strftime("%Y-%m-%d")))
        if start is not None and completed_at is not None \
                and completed_at.date() < start.date():
            add(task, "completed-before-start", "error",
                "task was completed %s, before its Start "
                "Date %s"
                % (completed_at.strftime("%Y-%m-%d"),
                   start.strftime("%Y-%m-%d")))
        if created is not None and due is not None \
                and due.date() < created.date():
            add(task, "due-before-created", "warning",
                "Due Date %s is before the Created At "
                "date %s, so the task was overdue the "
                "day it was created"
                % (due.strftime("%Y-%m-%d"),
                   created.strftime("%Y-%m-%d")))

        if task["has_created_column"] \
                and task["created_blank"]:
            add(task, "missing-created-date", "warning",
                "task has no Created At date, so its age "
                "cannot be judged")

        # Open work hygiene.
        if is_open and due is not None and due < as_of:
            days = max(1, (as_of.date() - due.date()).days)
            add(task, "overdue-open", "error",
                "task was due %s and is still open, %d "
                "%s overdue"
                % (due.strftime("%Y-%m-%d"), days,
                   "day" if days == 1 else "days"))
        if is_open:
            last_touch = task["last_modified"] or created
            if last_touch is not None:
                silent_days = (as_of - last_touch).days
                if silent_days >= stale_days:
                    add(task, "stale-open", "warning",
                        "open task has not been modified "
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
            if (task["has_notes_column"]
                    or task["has_tags_column"]) \
                    and not task["notes"].strip() \
                    and not task["tags"]:
                add(task, "low-context", "warning",
                    "open task has no notes and no tags, "
                    "so whoever picks it up starts from "
                    "the name alone")

        # Completed late, judged by calendar day so a
        # task completed on its due date is on time.
        if completed_at is not None and due is not None \
                and completed_at.date() > due.date():
            late_days = (completed_at.date()
                         - due.date()).days
            add(task, "completed-late", "warning",
                "task was completed %s, %d %s after its "
                "Due Date %s"
                % (completed_at.strftime("%Y-%m-%d"),
                   late_days,
                   "day" if late_days == 1 else "days",
                   due.strftime("%Y-%m-%d")))

        # Assignee and assignee email must agree. Only
        # judged when both columns are present.
        if task["has_assignee_column"] \
                and task["has_assignee_email_column"]:
            has_person = not person_is_missing(
                task["assignee"])
            has_email = bool(task["assignee_email"].strip())
            if has_person and not has_email:
                add(task, "assignee-no-email", "warning",
                    "assignee %r has no assignee email, "
                    "so the task cannot be matched to a "
                    "person on re-import"
                    % task["assignee"])
            elif has_email and not has_person:
                add(task, "email-no-assignee", "warning",
                    "assignee email %r is set with no "
                    "assignee name, so the owner reads "
                    "as nobody in the project"
                    % task["assignee_email"])

        # Section wording versus completed state.
        if task["has_section_column"]:
            section_class = classify_section(task["section"])
            if is_open and section_class == "done":
                add(task, "done-section-open", "warning",
                    "task sits in section %r, which reads "
                    "as done, but Completed At is blank, "
                    "so board reports and task reports "
                    "disagree" % task["section"])
            elif not is_open and section_class == "open":
                add(task, "completed-in-open-section",
                    "warning",
                    "task is completed but sits in "
                    "section %r, which reads as open, so "
                    "the board still shows it as live "
                    "work" % task["section"])

        # Parent task references.
        if task["has_parent_column"] and task["parent"]:
            if normalize_name(task["parent"]) \
                    == normalize_name(task["name"]) \
                    and task["name"]:
                add(task, "self-parent", "error",
                    "task names itself as its parent task, "
                    "so it rolls up into itself")
            else:
                parents = resolve(task["parent"])
                if not parents:
                    add(task, "orphaned-subtask", "error",
                        "parent task %r matches no task "
                        "name in this export, so the "
                        "subtask rolls up into nothing"
                        % task["parent"])
                elif is_open and all(
                        parent["is_completed"]
                        for parent in parents):
                    add(task,
                        "parent-completed-subtask-open",
                        "error",
                        "parent task %r is completed but "
                        "this subtask is still open, so "
                        "the parent was closed over live "
                        "work" % task["parent"])

        # Blocked by references.
        if task["has_blocked_by_column"]:
            for reference in task["blocked_by"]:
                if normalize_name(reference) \
                        == normalize_name(task["name"]) \
                        and task["name"]:
                    add(task, "self-blocked", "error",
                        "task lists itself in Blocked By, "
                        "so it can never start")
                    continue
                blockers = resolve(reference)
                if not blockers:
                    add(task, "blocked-by-missing",
                        "warning",
                        "Blocked By names %r, which "
                        "matches no task in this export, "
                        "so the dependency cannot be "
                        "checked" % reference)
                elif is_open and all(
                        blocker["is_completed"]
                        for blocker in blockers):
                    add(task, "blocked-by-completed",
                        "warning",
                        "Blocked By names %r, which is "
                        "already completed, so the task "
                        "is waiting on finished work"
                        % reference)

        # Blocking references that name nothing.
        if task["has_blocking_column"]:
            for reference in task["blocking"]:
                if normalize_name(reference) \
                        == normalize_name(task["name"]) \
                        and task["name"]:
                    continue
                if not resolve(reference):
                    add(task, "blocking-missing", "warning",
                        "Blocking names %r, which matches "
                        "no task in this export, so the "
                        "dependency cannot be checked"
                        % reference)

    # Duplicate open task names in the same project and
    # section. The first open task with a name is the
    # original; later ones are flagged against it.
    # Completed duplicates are history, often recurring
    # work, and never flagged.
    first_by_name = {}
    for task in tasks:
        if task["is_completed"]:
            continue
        normalized = normalize_name(task["name"])
        if not normalized \
                or normalized in PLACEHOLDER_NAMES:
            continue
        key = (normalized,
               tuple(sorted(
                   project.lower()
                   for project in task["projects"])),
               task["section"].strip().lower())
        original = first_by_name.get(key)
        if original is None:
            first_by_name[key] = task
        else:
            findings.append(Finding(
                task["task_id"], "duplicate-name-open",
                "warning",
                "open task duplicates the name of %s "
                "(%r) in the same project and section, "
                "so the project carries the same work "
                "twice" % (original["task_id"],
                           task["name"]),
                line=task["line"]))

    # One assignee holding most of the overdue work.
    overdue = [task for task in tasks
               if not task["is_completed"]
               and task["due"] is not None
               and task["due"] < as_of]
    counts = Counter(
        task["assignee"] for task in overdue
        if not person_is_missing(task["assignee"]))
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
            "status": ("Completed" if task["is_completed"]
                       else "Open"),
            "section": task["section"] or "-",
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
                  if not task["is_completed"]]
    completed_tasks = [task for task in tasks
                       if task["is_completed"]]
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
        last_touch = task["last_modified"] or task["created"]
        if last_touch is not None and (
                as_of - last_touch).days >= opts["stale_days"]:
            stale_open += 1
    completed_late = sum(
        1 for task in tasks
        if task["completed_at"] is not None
        and task["due"] is not None
        and task["completed_at"].date() > task["due"].date())

    def count_table(values):
        counter = Counter(values)
        return dict(sorted(counter.items(),
                           key=lambda item: (-item[1],
                                             item[0])))

    by_section = {}
    if any(task["has_section_column"] for task in tasks):
        by_section = count_table(
            task["section"] or "(no section)"
            for task in tasks)
    by_project = {}
    if any(task["has_projects_column"] for task in tasks):
        project_values = []
        for task in tasks:
            if task["projects"]:
                project_values.extend(task["projects"])
            else:
                project_values.append("(no project)")
        by_project = count_table(project_values)

    assignee_table = {}
    if has_assignee_column:
        for task in open_tasks:
            name = (task["assignee"]
                    if not person_is_missing(task["assignee"])
                    else "(unassigned)")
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
        (task["completed_at"] - task["created"]).days
        for task in tasks
        if task["completed_at"] is not None
        and task["created"] is not None
        and task["completed_at"] >= task["created"]]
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
        "completed_tasks": len(completed_tasks),
        "overdue_tasks": len(overdue_tasks),
        "unassigned_open": unassigned_open,
        "stale_open": stale_open,
        "completed_late": completed_late,
        "median_cycle_days": median_cycle,
        "by_section": by_section,
        "by_project": by_project,
        "by_assignee": by_assignee,
        "busiest_assignee": busiest,
        "overdue_aging": aging,
        "findings_by_code": dict(sorted(
            by_code.items(),
            key=lambda item: (-item[1], item[0]))),
        "per_task": per_task,
    }


def render_text(summary, findings, opts, as_of):
    """Render the text report."""
    lines = []
    lines.append("asana-task-doctor %s" % VERSION)
    lines.append("Tasks: %d  Open: %d  Completed: %d"
                 % (summary["tasks"],
                    summary["open_tasks"],
                    summary["completed_tasks"]))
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
                 "Stale open: %d  Completed late: %d"
                 % (summary["overdue_tasks"],
                    summary["unassigned_open"],
                    summary["stale_open"],
                    summary["completed_late"]))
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
    if summary["by_section"]:
        lines.append("")
        lines.append("By section:")
        for section, count in summary["by_section"].items():
            lines.append("  %s: %d" % (section, count))
    if summary["by_project"]:
        lines.append("By project:")
        for project, count in summary["by_project"].items():
            lines.append("  %s: %d" % (project, count))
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
    lines.append("%-12s %-28s %-9s %-16s %-16s %6s %8s "
                 "%5s %-6s"
                 % ("task", "name", "status", "section",
                    "assignee", "errors", "warnings",
                    "score", "risk"))
    for entry in summary["per_task"]:
        lines.append(
            "%-12s %-28s %-9s %-16s %-16s %6d %8d %5d %-6s"
            % (entry["task"], entry["name"][:28],
               entry["status"], entry["section"][:16],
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
        "tool": "asana-task-doctor",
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
        prog="asana-task-doctor",
        description="Audit an Asana project CSV export "
                    "for overdue, unassigned, stale, "
                    "duplicate, and orphaned tasks, and "
                    "project contradictions.")
    parser.add_argument("csv_file",
                        help="Asana project CSV to audit, "
                        "or - to read from stdin")
    parser.add_argument(
        "--stale-days", type=int,
        default=DEFAULT_STALE_DAYS,
        help="an open task not modified for at least "
        "this many days is stale (default: 30)")
    parser.add_argument(
        "--as-of", default=None,
        help="date to compare created, completed, "
        "modified, start, and due dates against, for "
        "example 2026-12-23 (default: now)")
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
                        version="asana-task-doctor "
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
