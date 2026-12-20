"""Jira issues audit CLI.

Reads a Jira issues CSV export (one row per issue:
issue key, summary, issue type, status, priority,
assignee, reporter, created, updated, due date,
resolved, labels, components, sprint, story points,
parent, time spent, original and remaining
estimates, resolution, fix and affects versions,
and description when present) and audits it for
the backlog rot Jira itself never reports: done
issues with no resolution or no resolved date,
open issues carrying a resolution, resolved dates
before created dates, open issues past their due
date, stale open issues nobody has touched,
unassigned high priority work, open issues missing
priority, assignee, reporter, or a due date,
duplicate summaries in the open backlog, stories
and tasks with no story points, zero or negative
points, time logged against no estimate, remaining
estimate left on done work, reopened smells such
as a resolved date on an issue that is In Progress
again, bad or future dates, empty summaries and
descriptions, subtasks with no parent, epics with
no children in the export, label case variants
splitting filters, and open issues still sitting
in a closed sprint.

Jira reports sprint and velocity charts inside the
product, but no free offline CLI audits the issues
CSV export itself for these contradictions, so
finding them takes a per-issue audit of the export.
This tool does that audit locally, with no account,
no API token, and no network, which matters when
the export is the whole backlog.

Jira CSV exports repeat columns: Labels,
Components, and Sprint each appear once per value
on the widest issue. Repeated headers are merged,
so every value is read. Sprint cells in the raw
greenhopper form (a bracketed blob carrying name
and state) are parsed for the sprint name and
state; plain sprint names pass through as-is.

Each problem is a finding with an issue key (or row
number when the key is missing), a check code, a
severity (error or warning), and a message. Errors
are contradictions and badly recorded issues;
warnings are patterns worth investigating. By
default the run exits 1 when any error is found;
--strict also fails on warnings, and --fail-on
never makes the run report only.

A bad row is reported as a finding and skipped, so
one bad row never crashes the run. Optional columns
that are absent entirely switch their checks off
instead of flagging every row.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 jira_issue_doctor.py samples/sample.csv --as-of 2026-12-18
    python3 jira_issue_doctor.py issues.csv --json --check
    python3 jira_issue_doctor.py issues.csv --as-of 2026-12-18 --stale-days 14
    cat issues.csv | python3 jira_issue_doctor.py -
"""

import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

__version__ = "1.0.0"
VERSION = __version__

DEFAULT_STALE_DAYS = 30
DEFAULT_MAX_EXAMPLES = 5
# A done issue resolved at least this many days ago
# that still carries a sprint value is flagged. A
# sprint on recently done work is normal history;
# on very old work it only pollutes sprint reports
# built from the export.
OLD_DONE_SPRINT_DAYS = 90

VALID_PRIORITIES = ("highest", "high", "medium",
                    "low", "lowest")
HIGH_PRIORITIES = ("highest", "high")

# Status classification. Jira workflows are custom,
# so statuses are classified by the words they
# carry rather than matched against one fixed list.
# A status matching neither set is reported as
# unknown and skipped by the status-dependent
# checks, never guessed at.
DONE_WORDS = ("done", "resolved", "closed", "complete",
              "completed", "cancelled", "canceled",
              "rejected", "won't fix", "wont fix")
OPEN_WORDS = ("to do", "todo", "open", "in progress",
              "in review", "backlog", "new", "reopened",
              "blocked", "waiting", "selected",
              "in testing", "testing", "qa",
              "ready", "triage", "on hold", "hold",
              "pending", "in development", "development",
              "deploy", "code review", "review")

# Resolution values that mean no resolution was set.
NO_RESOLUTION = ("", "unresolved", "none", "-")

# Assignee and reporter values that mean nobody.
NO_PERSON = ("", "unassigned", "none", "-",
             "anonymous")

PLACEHOLDER_SUMMARIES = ("", "nosummary", "none", "na",
                         "untitled", "notitle", "test",
                         "testing", "tbd")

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
    "%d/%m/%Y %H:%M",
    "%m/%d/%Y %H:%M",
    "%d/%m/%Y",
    "%m/%d/%Y",
)

# Canonical field -> accepted header spellings.
# Headers are matched case-insensitively after
# underscores, hyphens, and parentheses are folded
# to spaces and repeated spaces collapsed, so
# "Issue key", "issue_key", and "ISSUE-KEY" all
# match, and "Custom field (Story Points)" matches
# "custom field story points". A field may match
# several columns at once: Jira repeats Labels,
# Components, and Sprint, and every repeated column
# is merged.
FIELD_HEADERS = {
    "key": ("issue key", "key", "issue", "ticket key"),
    "issue_id": ("issue id", "id"),
    "summary": ("summary", "title", "issue summary"),
    "type": ("issue type", "type", "issuetype"),
    "status": ("status", "issue status"),
    "priority": ("priority", "issue priority"),
    "assignee": ("assignee", "assigned to",
                 "assignee name"),
    "reporter": ("reporter", "reported by",
                 "reporter name", "creator"),
    "created": ("created", "created date",
                "date created", "created at"),
    "updated": ("updated", "updated date",
                "date updated", "last updated",
                "updated at"),
    "due": ("due date", "due", "due by", "deadline"),
    "resolved": ("resolved", "resolved date",
                 "date resolved", "resolution date",
                 "resolved at"),
    "labels": ("labels", "label"),
    "components": ("components", "component"),
    "sprint": ("sprint", "custom field sprint",
               "sprints"),
    "story_points": ("story points",
                     "custom field story points",
                     "story point estimate",
                     "custom field story point estimate",
                     "points"),
    "parent": ("parent", "parent key",
               "custom field parent"),
    "epic_link": ("epic link",
                  "custom field epic link", "epic"),
    "parent_summary": ("parent summary",),
    "time_spent": ("time spent", "timespent",
                   "time spent seconds"),
    "original_estimate": ("original estimate",
                          "timeoriginalestimate",
                          "original time estimate"),
    "remaining_estimate": ("remaining estimate",
                           "timeestimate",
                           "remaining time estimate"),
    "resolution": ("resolution",),
    "fix_versions": ("fix versions", "fix version",
                     "fixversion"),
    "affects_versions": ("affects versions",
                         "affects version",
                         "affected versions"),
    "description": ("description", "issue description"),
}

# Fields whose repeated columns merge into a list.
LIST_FIELDS = ("labels", "components", "sprint",
               "fix_versions", "affects_versions")

DATE_FIELDS = (
    ("created", "Created"),
    ("updated", "Updated"),
    ("due", "Due date"),
    ("resolved", "Resolved"),
)

TIME_FIELDS = (
    ("time_spent", "Time Spent"),
    ("original_estimate", "Original Estimate"),
    ("remaining_estimate", "Remaining Estimate"),
)

KEY_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9]*-\d+")


class Finding:
    """One audit finding for one issue.

    issue is the issue key (or row number when the
    key is missing); code is the check code, for
    example "overdue-open".
    """

    def __init__(self, issue, code, severity, message,
                 line=None):
        self.issue = issue
        self.code = code
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"issue": self.issue, "code": self.code,
                "severity": self.severity,
                "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.code, self.issue,
                                   self.message)


def parse_timestamp(text):
    """Parse a timestamp string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a
    trailing Z is handled), the Jira display form
    (18/Dec/26 10:30 AM), plus a few common export
    formats. A naive timestamp is read as UTC.
    Returns None for an empty string or a value that
    matches no known format, so callers can report
    it instead of crashing.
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


def parse_number(text):
    """Parse a plain number, returning (value, is_valid).

    An empty field means no value was recorded and
    returns (None, True). Thousands commas are
    allowed. A non-numeric value returns
    (None, False).
    """
    if text is None:
        return None, True
    cleaned = text.strip().replace(",", "")
    if not cleaned:
        return None, True
    try:
        return float(cleaned), True
    except ValueError:
        return None, False


def parse_time_seconds(text):
    """Parse a Jira time value into seconds.

    Jira CSV exports carry Time Spent and the
    estimates as plain seconds. The duration form
    Jira shows in the UI (1w 2d 3h 30m) is also
    accepted, with Jira's default calendar of a
    5 day week and an 8 hour day. Returns
    (seconds, is_valid); an empty field is
    (None, True).
    """
    if text is None:
        return None, True
    cleaned = text.strip().lower()
    if not cleaned:
        return None, True
    value, valid = parse_number(cleaned)
    if valid:
        return value, True
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*(w|d|h|m|s)\b",
                       cleaned)
    if parts and re.fullmatch(
            r"(\d+(?:\.\d+)?\s*[wdhms]\s*)+", cleaned):
        factors = {"w": 5 * 8 * 3600.0, "d": 8 * 3600.0,
                   "h": 3600.0, "m": 60.0, "s": 1.0}
        total = 0.0
        for amount, unit in parts:
            total += float(amount) * factors[unit]
        return total, True
    return None, False


def format_hours(seconds):
    """Format a duration in seconds as hours for a message."""
    hours = seconds / 3600.0
    if float(hours).is_integer():
        return "%dh" % int(hours)
    return "%.1fh" % hours


def normalize_header(name):
    """Normalize a header cell for alias matching."""
    cleaned = name.strip().lower().lstrip("\ufeff")
    for char in "_-()":
        cleaned = cleaned.replace(char, " ")
    return " ".join(cleaned.split())


def normalize_summary(text):
    """Normalize a summary for duplicate comparison.

    Lowercases and drops every character that is not
    a letter or digit, so "Fix login redirect",
    "FIX LOGIN REDIRECT!", and "fix-login-redirect"
    all normalize the same way.
    """
    if text is None:
        return ""
    return "".join(char for char in text.strip().lower()
                   if char.isalnum())


def is_placeholder_summary(text):
    """Return True when a summary is empty or a placeholder."""
    return normalize_summary(text) in PLACEHOLDER_SUMMARIES


def classify_status(text):
    """Classify a status as open, done, or unknown.

    Custom workflow names are matched on the words
    they carry, so "In Review", "Selected for
    Development", and "Done" classify the way a
    human would read them. A blank status is
    "missing"; anything else unrecognised is
    "unknown" and the status-dependent checks skip
    it rather than guess.
    """
    if text is None:
        return "missing"
    cleaned = " ".join(text.strip().lower()
                       .replace("-", " ")
                       .replace("_", " ").split())
    if not cleaned:
        return "missing"
    for word in DONE_WORDS:
        if word in cleaned:
            return "done"
    for word in OPEN_WORDS:
        if word in cleaned:
            return "open"
    return "unknown"


def normalize_priority(text):
    """Normalize a priority value for comparison."""
    if text is None:
        return ""
    return " ".join(text.strip().lower().split())


def normalize_type(text):
    """Normalize an issue type for comparison.

    Folds case, spaces, and hyphens, so "Sub-task",
    "Subtask", and "sub task" all read "subtask",
    and "User Story" reads "userstory".
    """
    if text is None:
        return ""
    return "".join(char for char in text.strip().lower()
                   if char.isalnum())


def has_resolution(text):
    """Return True when a resolution value is a real one.

    Jira writes "Unresolved" on open issues; that,
    an empty cell, and a dash all mean no resolution
    was set.
    """
    if text is None:
        return False
    return text.strip().lower() not in NO_RESOLUTION


def person_is_missing(text):
    """Return True when an assignee or reporter is nobody."""
    if text is None:
        return True
    return text.strip().lower() in NO_PERSON


def extract_issue_key(text):
    """Extract an issue key like PROJ-123 from a cell, or ''.

    Parent and Epic Link cells carry a bare key in
    some exports and "PROJ-123: Summary text" in
    others. Both yield the key.
    """
    if not text:
        return ""
    match = KEY_PATTERN.search(text.strip())
    if match:
        return match.group(0).upper()
    return ""


def parse_sprint_cell(text):
    """Parse one Sprint cell into (name, state or None).

    Plain exports carry the sprint name. Raw
    exports carry the greenhopper blob, a bracketed
    list with name= and state= pairs, where state
    is ACTIVE, CLOSED, or FUTURE. The blob is the
    only place sprint state is determinable from
    the export alone.
    """
    cleaned = text.strip()
    if not cleaned:
        return None
    if "name=" in cleaned or cleaned.startswith("["):
        name_match = re.search(r"name=([^,\]]+)", cleaned)
        state_match = re.search(r"state=([^,\]]+)", cleaned)
        name = (name_match.group(1).strip()
                if name_match else cleaned)
        state = (state_match.group(1).strip().lower()
                 if state_match else None)
        return {"name": name, "state": state}
    return {"name": cleaned, "state": None}


def split_list_cell(field, text):
    """Split one list-field cell into values.

    Labels cannot contain commas or semicolons in
    Jira, so both split. Components and versions
    may contain commas in their names, so only
    semicolons split. Sprint cells are never split
    on commas because the greenhopper blob uses
    them; semicolons separate multiple sprints
    packed into one cell.
    """
    if text is None:
        return []
    separators = r"[;,]" if field == "labels" else r";"
    return [item.strip()
            for item in re.split(separators, text)
            if item.strip()]


def default_opts():
    """Return the default audit options."""
    return {
        "stale_days": DEFAULT_STALE_DAYS,
        "max_examples": DEFAULT_MAX_EXAMPLES,
        "verbose": False,
    }


def parse_csv_text(text, as_of):
    """Parse CSV text and return (issues, findings)."""
    reader = csv.reader(io.StringIO(text))
    return _parse_reader(reader, "<text>", as_of)


def parse_csv(path, as_of):
    """Parse a Jira issues CSV export.

    Returns (issues, findings). Rows with the wrong
    number of fields are reported and skipped, never
    a crash. A UTF-8 BOM header is handled. Extra
    columns are ignored. Repeated columns (Labels,
    Components, Sprint, versions) are merged. The
    path "-" reads from stdin.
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
    """Parse rows from a csv reader into issues and findings."""
    findings = []
    issues = []
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("%s is empty, no header row found"
                         % source)
    except csv.Error as exc:
        raise ValueError("%s is not a readable CSV file: %s"
                         % (source, exc))
    normalized = [normalize_header(name) for name in header]
    # Every column index matching a field, in file
    # order, so repeated Jira columns all merge. The
    # first alias that matches anywhere wins for
    # scalar fields, but all columns carrying any
    # accepted spelling are collected for list
    # fields and for repeated scalar headers.
    columns = {}
    for field, spellings in FIELD_HEADERS.items():
        indexes = []
        for spelling in spellings:
            indexes.extend(
                index for index, name in enumerate(normalized)
                if name == spelling)
        if indexes:
            columns[field] = sorted(set(indexes))
    if "key" not in columns and "summary" not in columns:
        raise ValueError(
            "%s has no Issue key or Summary column, so "
            "it does not look like a Jira issues export "
            "(header is: %s)"
            % (source, ", ".join(
                name.strip() for name in header)))

    def cell(row, field):
        """First non-empty scalar value across repeats."""
        for index in columns.get(field, []):
            value = row[index].strip()
            if value:
                return value
        return ""

    def list_cell(row, field):
        """All values across repeated list columns."""
        values = []
        for index in columns.get(field, []):
            values.extend(
                split_list_cell(field, row[index]))
        return values

    seen_keys = set()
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
        raw_key = cell(row, "key")
        issue_key = raw_key or "row %d" % line_number
        if "key" in columns and not raw_key:
            findings.append(Finding(
                issue_key, "empty-issue-key", "error",
                "row has no issue key, so the issue is "
                "reported by its row number",
                line=line_number))
        elif raw_key:
            folded = raw_key.upper()
            if folded in seen_keys:
                findings.append(Finding(
                    issue_key, "duplicate-issue-key",
                    "error",
                    "issue key appears more than once in "
                    "the export, so the issue was "
                    "exported twice",
                    line=line_number))
            else:
                seen_keys.add(folded)

        status_raw = cell(row, "status")
        status_class = (classify_status(status_raw)
                        if "status" in columns
                        else "unknown")
        if "status" in columns and status_class == "missing":
            findings.append(Finding(
                issue_key, "missing-status", "error",
                "issue has no status, so it sits outside "
                "every workflow column",
                line=line_number))
        elif "status" in columns \
                and status_class == "unknown":
            findings.append(Finding(
                issue_key, "unknown-status", "warning",
                "status %r does not read as open or done, "
                "so the status-dependent checks were "
                "skipped for this issue" % status_raw,
                line=line_number))

        priority_raw = cell(row, "priority")
        priority = normalize_priority(priority_raw)
        if "priority" in columns and priority \
                and priority not in VALID_PRIORITIES:
            findings.append(Finding(
                issue_key, "unknown-priority", "warning",
                "priority %r is not one of Highest, "
                "High, Medium, Low, or Lowest, so "
                "priority filters and reports will "
                "miss it" % priority_raw,
                line=line_number))

        story_points = None
        story_points_raw = cell(row, "story_points")
        if "story_points" in columns and story_points_raw:
            value, valid = parse_number(story_points_raw)
            if not valid:
                findings.append(Finding(
                    issue_key, "invalid-story-points",
                    "error",
                    "story points %r is not a number, so "
                    "velocity reports will drop or "
                    "misread it" % story_points_raw,
                    line=line_number))
            elif value < 0:
                findings.append(Finding(
                    issue_key, "negative-story-points",
                    "error",
                    "story points is %g, and negative "
                    "points corrupt every velocity and "
                    "burndown total" % value,
                    line=line_number))
                story_points = value
            else:
                story_points = value

        times = {}
        for field, label in TIME_FIELDS:
            times[field] = None
            if field not in columns:
                continue
            raw = cell(row, field)
            if not raw:
                continue
            value, valid = parse_time_seconds(raw)
            if not valid or value < 0:
                findings.append(Finding(
                    issue_key, "invalid-time-value",
                    "warning",
                    "%s %r is not a readable time value "
                    "(seconds, or a duration like 2h 30m)"
                    % (label, raw),
                    line=line_number))
            else:
                times[field] = value

        labels = list_cell(row, "labels")
        sprints = []
        for value in list_cell(row, "sprint"):
            parsed_sprint = parse_sprint_cell(value)
            if parsed_sprint is not None:
                sprints.append(parsed_sprint)

        record = {
            "key": issue_key,
            "raw_key": raw_key,
            "issue_id": cell(row, "issue_id"),
            "summary": cell(row, "summary"),
            "has_summary_column": "summary" in columns,
            "type_raw": cell(row, "type"),
            "type": normalize_type(cell(row, "type")),
            "status_raw": status_raw,
            "status_class": status_class,
            "has_status_column": "status" in columns,
            "priority": priority,
            "has_priority_column": "priority" in columns,
            "assignee": cell(row, "assignee"),
            "has_assignee_column": "assignee" in columns,
            "reporter": cell(row, "reporter"),
            "has_reporter_column": "reporter" in columns,
            "labels": labels,
            "components": list_cell(row, "components"),
            "sprints": sprints,
            "has_sprint_column": "sprint" in columns,
            "story_points": story_points,
            "has_story_points_column":
                "story_points" in columns,
            "parent_raw": cell(row, "parent"),
            "epic_link_raw": cell(row, "epic_link"),
            "parent_key": extract_issue_key(
                cell(row, "parent")),
            "epic_key": extract_issue_key(
                cell(row, "epic_link")),
            "parent_summary": cell(row, "parent_summary"),
            "has_parent_column": (
                "parent" in columns
                or "epic_link" in columns
                or "parent_summary" in columns),
            "time_spent": times["time_spent"],
            "original_estimate": times["original_estimate"],
            "remaining_estimate":
                times["remaining_estimate"],
            "has_time_spent_column":
                "time_spent" in columns,
            "has_original_estimate_column":
                "original_estimate" in columns,
            "has_remaining_estimate_column":
                "remaining_estimate" in columns,
            "resolution": cell(row, "resolution"),
            "has_resolution_column":
                "resolution" in columns,
            "fix_versions": list_cell(row, "fix_versions"),
            "affects_versions":
                list_cell(row, "affects_versions"),
            "description": cell(row, "description"),
            "has_description_column":
                "description" in columns,
            "has_due_column": "due" in columns,
            "has_resolved_column": "resolved" in columns,
            "created": None,
            "updated": None,
            "due": None,
            "resolved": None,
            "created_blank": False,
            "updated_blank": False,
            "due_blank": False,
            "resolved_blank": False,
            "has_created_column": "created" in columns,
            "has_updated_column": "updated" in columns,
            "line": line_number,
        }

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
                    issue_key, "invalid-date", "error",
                    "%s %r is not a readable date"
                    % (label, raw), line=line_number))
            else:
                record[field] = parsed
                # A future due date is a plan, not an
                # error. Future created, updated, or
                # resolved dates are contradictions.
                if parsed > as_of and field != "due":
                    findings.append(Finding(
                        issue_key, "future-date", "error",
                        "%s %s is after the as-of date %s"
                        % (label,
                           parsed.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M")),
                        line=line_number))
        issues.append(record)
    return issues, findings


def audit(issues, as_of, opts=None):
    """Audit parsed issues and return findings."""
    if opts is None:
        opts = default_opts()
    stale_days = opts["stale_days"]
    findings = []

    def add(issue, code, severity, message):
        findings.append(Finding(issue["key"], code,
                                severity, message,
                                line=issue["line"]))

    for issue in issues:
        status_class = issue["status_class"]
        is_open = status_class == "open"
        is_done = status_class == "done"
        created = issue["created"]
        resolved = issue["resolved"]
        resolution_set = has_resolution(issue["resolution"])

        # Status, resolution, and resolved date must
        # agree with each other.
        if is_done and issue["has_resolution_column"] \
                and not resolution_set:
            add(issue, "done-no-resolution", "error",
                "issue is %s with no resolution, so "
                "reports cannot tell fixed from wont-fix"
                % issue["status_raw"])
        if is_done and issue["has_resolved_column"] \
                and resolved is None \
                and issue["resolved_blank"]:
            add(issue, "done-no-resolved-date", "error",
                "issue is %s with no resolved date, so "
                "cycle time cannot be measured"
                % issue["status_raw"])
        if is_open and resolution_set:
            add(issue, "open-with-resolution", "error",
                "issue is %s but carries resolution %r, "
                "so done reports and open reports both "
                "claim it"
                % (issue["status_raw"],
                   issue["resolution"]))
        if is_open and resolved is not None:
            add(issue, "reopened-smell", "warning",
                "issue is %s but carries a resolved date "
                "of %s, so it was resolved once and "
                "reopened, or the date was never cleared"
                % (issue["status_raw"],
                   resolved.strftime("%Y-%m-%d")))

        # Date order contradictions.
        if created is not None and resolved is not None \
                and resolved < created:
            add(issue, "resolved-before-created", "error",
                "resolved date %s is before the created "
                "date %s"
                % (resolved.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M")))
        if created is not None \
                and issue["updated"] is not None \
                and issue["updated"] < created:
            add(issue, "updated-before-created", "error",
                "updated date %s is before the created "
                "date %s"
                % (issue["updated"].strftime(
                    "%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M")))
        if created is not None \
                and issue["due"] is not None \
                and issue["due"] < created:
            add(issue, "due-before-created", "warning",
                "due date %s is before the created date "
                "%s, so the issue was overdue the day "
                "it was filed"
                % (issue["due"].strftime("%Y-%m-%d"),
                   created.strftime("%Y-%m-%d")))

        if issue["has_created_column"] \
                and issue["created_blank"]:
            add(issue, "missing-created-date", "warning",
                "issue has no created date, so its age "
                "cannot be judged")

        # Open backlog hygiene.
        if is_open and issue["due"] is not None \
                and issue["due"] < as_of:
            add(issue, "overdue-open", "error",
                "issue was due %s and is still %s"
                % (issue["due"].strftime("%Y-%m-%d"),
                   issue["status_raw"]))
        if is_open:
            last_touch = issue["updated"] or created
            if last_touch is not None:
                silent_days = (as_of - last_touch).days
                if silent_days >= stale_days:
                    add(issue, "stale-open", "warning",
                        "open issue has not been updated "
                        "since %s, at least %d days "
                        "before the audit date"
                        % (last_touch.strftime("%Y-%m-%d"),
                           stale_days))
            if issue["has_priority_column"] \
                    and not issue["priority"]:
                add(issue, "missing-priority", "warning",
                    "open issue has no priority, so "
                    "priority-ordered backlogs bury it")
            if issue["has_assignee_column"] \
                    and person_is_missing(issue["assignee"]):
                if issue["priority"] in HIGH_PRIORITIES:
                    add(issue, "unassigned-high-priority",
                        "error",
                        "%s priority issue is %s with no "
                        "assignee, so the most urgent "
                        "work has no owner"
                        % (issue["priority"].title(),
                           issue["status_raw"]))
                else:
                    add(issue, "missing-assignee",
                        "warning",
                        "open issue has no assignee, so "
                        "nobody owns the next step")
            if issue["has_reporter_column"] \
                    and person_is_missing(issue["reporter"]):
                add(issue, "missing-reporter", "warning",
                    "open issue has no reporter, so "
                    "nobody can confirm the fix")
            if issue["has_due_column"] \
                    and issue["due_blank"] \
                    and issue["type"] != "epic":
                add(issue, "missing-due-date", "warning",
                    "open issue has no due date, so "
                    "nothing forces a decision on it")

        # Story points.
        if issue["has_story_points_column"]:
            points = issue["story_points"]
            pointable = issue["type"] in (
                "story", "userstory", "task")
            if is_open and pointable and points is None:
                add(issue, "missing-story-points",
                    "warning",
                    "open %s has no story points, so "
                    "sprint capacity planning skips it"
                    % (issue["type_raw"] or "issue"))
            elif points is not None and points == 0 \
                    and is_open and pointable:
                add(issue, "zero-story-points", "warning",
                    "open %s has 0 story points, which "
                    "reads as free work in velocity "
                    "reports"
                    % (issue["type_raw"] or "issue"))

        # Time tracking.
        if issue["time_spent"] \
                and issue["has_original_estimate_column"] \
                and not issue["original_estimate"]:
            add(issue, "time-spent-no-estimate",
                "warning",
                "%s logged with no original estimate, "
                "so estimate accuracy cannot be judged"
                % format_hours(issue["time_spent"]))
        if is_done and issue["remaining_estimate"]:
            add(issue, "remaining-estimate-on-done",
                "warning",
                "issue is %s but still carries %s of "
                "remaining estimate, which inflates "
                "remaining-work reports"
                % (issue["status_raw"],
                   format_hours(
                       issue["remaining_estimate"])))

        # Summary and description.
        if issue["has_summary_column"] \
                and is_placeholder_summary(
                    issue["summary"]):
            if not issue["summary"].strip():
                detail = "issue has an empty summary"
            else:
                detail = ("issue summary %r is a bare "
                          "placeholder"
                          % issue["summary"])
            add(issue, "empty-summary", "error",
                "%s, so the issue cannot be searched "
                "or triaged by summary" % detail)
        if issue["has_description_column"] \
                and not issue["description"].strip():
            add(issue, "empty-description", "warning",
                "issue has no description, so whoever "
                "picks it up starts from the summary "
                "alone")

        # Hierarchy.
        if issue["type"] == "subtask" \
                and issue["has_parent_column"] \
                and not issue["parent_raw"].strip() \
                and not issue["epic_link_raw"].strip():
            add(issue, "subtask-no-parent", "error",
                "subtask has no parent, so it rolls up "
                "into nothing and parent progress "
                "reports miss it")

        # Labels repeated on one issue.
        label_counts = Counter(
            label.lower() for label in issue["labels"])
        for label in sorted(label_counts):
            if label_counts[label] > 1:
                add(issue, "duplicate-label", "warning",
                    "label %r appears %d times on this "
                    "issue across the repeated Labels "
                    "columns" % (label, label_counts[label]))

        # Sprints. State is only determinable when
        # the export carries the greenhopper blob;
        # plain sprint names never fire the state
        # checks.
        for sprint in issue["sprints"]:
            if is_open and sprint["state"] == "closed":
                add(issue, "open-in-closed-sprint",
                    "warning",
                    "open issue still sits in closed "
                    "sprint %r, so it fell out of the "
                    "sprint without being replanned"
                    % sprint["name"])
            if is_done and sprint["state"] == "active":
                add(issue, "done-in-active-sprint",
                    "warning",
                    "issue is %s but still sits in "
                    "active sprint %r, which distorts "
                    "the sprint report"
                    % (issue["status_raw"],
                       sprint["name"]))
        if is_done and issue["sprints"] \
                and resolved is not None \
                and (as_of - resolved).days \
                >= OLD_DONE_SPRINT_DAYS:
            add(issue, "stale-sprint-on-done", "warning",
                "issue was resolved %s, at least %d "
                "days ago, but still carries sprint "
                "%r in the export"
                % (resolved.strftime("%Y-%m-%d"),
                   OLD_DONE_SPRINT_DAYS,
                   issue["sprints"][0]["name"]))

    # Duplicate summaries among open issues. The
    # first open issue with a summary is the
    # original; later ones are flagged against it.
    first_by_summary = {}
    for issue in issues:
        if issue["status_class"] != "open":
            continue
        normalized = normalize_summary(issue["summary"])
        if not normalized \
                or normalized in PLACEHOLDER_SUMMARIES:
            continue
        original = first_by_summary.get(normalized)
        if original is None:
            first_by_summary[normalized] = issue
        else:
            findings.append(Finding(
                issue["key"], "duplicate-summary-open",
                "warning",
                "open issue duplicates the summary of "
                "%s (%r), so the backlog carries the "
                "same work twice"
                % (original["key"], issue["summary"]),
                line=issue["line"]))

    # Epics with no children in the export. Only
    # judged when the export carries a parent or
    # epic column to judge from; a partial export
    # can still make a real epic look childless, so
    # this is a warning, never an error.
    if any(issue["has_parent_column"] for issue in issues):
        child_parent_keys = set()
        child_parent_summaries = set()
        for issue in issues:
            if issue["parent_key"]:
                child_parent_keys.add(issue["parent_key"])
            if issue["epic_key"]:
                child_parent_keys.add(issue["epic_key"])
            if issue["parent_summary"].strip():
                child_parent_summaries.add(
                    normalize_summary(
                        issue["parent_summary"]))
        for issue in issues:
            if issue["type"] != "epic":
                continue
            key = issue["raw_key"].upper()
            if key and key in child_parent_keys:
                continue
            if normalize_summary(issue["summary"]) \
                    in child_parent_summaries:
                continue
            findings.append(Finding(
                issue["key"], "epic-no-children",
                "warning",
                "epic has no child issues in this "
                "export, so it is either empty or its "
                "children were exported separately",
                line=issue["line"]))

    # Label case variants. Only the minority
    # spelling is flagged, once per issue carrying
    # it, so the row that needs renaming stands out
    # instead of every issue with the label.
    spellings = {}
    for issue in issues:
        for label in set(issue["labels"]):
            spellings.setdefault(label.lower(), Counter())
            spellings[label.lower()][label] += 1
    majority = {}
    for lowered, counter in spellings.items():
        if len(counter) > 1:
            majority[lowered] = sorted(
                counter.items(),
                key=lambda item: (-item[1], item[0]))[0][0]
    for issue in issues:
        flagged = set()
        for label in issue["labels"]:
            lowered = label.lower()
            if lowered in majority \
                    and label != majority[lowered] \
                    and lowered not in flagged:
                flagged.add(lowered)
                findings.append(Finding(
                    issue["key"], "label-case-variant",
                    "warning",
                    "label %r differs only by case from "
                    "%r used on most issues, which "
                    "splits label filters"
                    % (label, majority[lowered]),
                    line=issue["line"]))
    return findings


def risk_level(score):
    """Return the risk level for a per-issue risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def summarize(issues, findings):
    """Return the summary counts for issues and findings."""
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

    per_issue = []
    for issue in issues:
        issue_errors, issue_warnings = by_line[issue["line"]]
        score = 10 * issue_errors + 3 * issue_warnings
        per_issue.append({
            "issue": issue["key"],
            "summary": issue["summary"],
            "status": issue["status_raw"] or "unknown",
            "priority": issue["priority"] or "-",
            "assignee": (issue["assignee"]
                         if not person_is_missing(
                             issue["assignee"])
                         else "(unassigned)"),
            "errors": issue_errors,
            "warnings": issue_warnings,
            "score": score,
            "risk": risk_level(score),
        })
    per_issue.sort(key=lambda entry: (-entry["score"],
                                      entry["issue"]))

    open_issues = [issue for issue in issues
                   if issue["status_class"] == "open"]
    done_issues = [issue for issue in issues
                   if issue["status_class"] == "done"]

    def count_table(values):
        counter = Counter(values)
        return dict(sorted(counter.items(),
                           key=lambda item: (-item[1],
                                             item[0])))

    by_status = count_table(
        issue["status_raw"] or "(missing)"
        for issue in issues)
    by_type = count_table(
        issue["type_raw"] or "(missing)"
        for issue in issues)
    by_priority = {
        priority: sum(1 for issue in issues
                      if issue["priority"] == priority)
        for priority in VALID_PRIORITIES}
    by_priority["unknown"] = len(issues) - sum(
        by_priority.values())

    assignee_table = {}
    for issue in open_issues:
        name = (issue["assignee"]
                if not person_is_missing(issue["assignee"])
                else "(unassigned)")
        entry = assignee_table.setdefault(
            name, {"assignee": name, "open": 0,
                   "errors": 0, "warnings": 0})
        entry["open"] += 1
        entry["errors"] += by_line[issue["line"]][0]
        entry["warnings"] += by_line[issue["line"]][1]
    by_assignee = sorted(
        assignee_table.values(),
        key=lambda entry: (-entry["open"],
                           entry["assignee"]))

    def top_values(field_values):
        counter = Counter()
        for values in field_values:
            counter.update(set(values))
        return dict(sorted(counter.items(),
                           key=lambda item: (-item[1],
                                             item[0]))[:5])

    top_labels = top_values(
        issue["labels"] for issue in issues)
    top_components = top_values(
        issue["components"] for issue in issues)
    top_sprints = top_values(
        [sprint["name"] for sprint in issue["sprints"]]
        for issue in issues)

    open_points = sum(
        issue["story_points"] for issue in open_issues
        if issue["story_points"] is not None
        and issue["story_points"] > 0)
    if float(open_points).is_integer():
        open_points = int(open_points)

    denom = max(len(issues), 1)
    health = max(
        0, 100 - (100 * len(errors)
                  + 20 * len(warnings)) // denom)
    by_code = Counter(item.code for item in findings)
    return {
        "issues": len(issues),
        "findings": len(findings),
        "errors": len(errors),
        "warnings": len(warnings),
        "health_score": health,
        "open_issues": len(open_issues),
        "done_issues": len(done_issues),
        "by_status": by_status,
        "by_type": by_type,
        "by_priority": by_priority,
        "by_assignee": by_assignee,
        "busiest_assignee": (by_assignee[0]
                             if by_assignee else None),
        "open_story_points": open_points,
        "top_labels": top_labels,
        "top_components": top_components,
        "top_sprints": top_sprints,
        "findings_by_code": dict(sorted(
            by_code.items(),
            key=lambda item: (-item[1], item[0]))),
        "per_issue": per_issue,
    }


def render_text(summary, findings, opts, as_of):
    """Render the text report."""
    lines = []
    lines.append("jira-issue-doctor %s" % VERSION)
    lines.append("Issues: %d  Open: %d  Done: %d"
                 % (summary["issues"],
                    summary["open_issues"],
                    summary["done_issues"]))
    lines.append(
        "Audit date: %s  Stale limit: %d days"
        % (as_of.strftime("%Y-%m-%d %H:%M"),
           opts["stale_days"]))
    lines.append("Health score: %d/100"
                 % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"],
                    summary["warnings"]))
    lines.append("Open story points: %s"
                 % summary["open_story_points"])
    busiest = summary["busiest_assignee"]
    if busiest is not None and busiest["open"] > 0:
        count = busiest["open"]
        word = "issue" if count == 1 else "issues"
        lines.append(
            "Busiest assignee: %s with %d open %s"
            % (busiest["assignee"], count, word))
    lines.append("")
    lines.append("By status:")
    for status, count in summary["by_status"].items():
        lines.append("  %s: %d" % (status, count))
    lines.append("By type:")
    for type_name, count in summary["by_type"].items():
        lines.append("  %s: %d" % (type_name, count))
    lines.append("By priority:")
    for priority in VALID_PRIORITIES + ("unknown",):
        lines.append("  %-10s %d"
                     % (priority,
                        summary["by_priority"][priority]))
    if summary["top_labels"]:
        lines.append("Top labels:")
        for label, count in summary["top_labels"].items():
            lines.append("  %s: %d" % (label, count))
    if summary["top_components"]:
        lines.append("Top components:")
        for name, count in \
                summary["top_components"].items():
            lines.append("  %s: %d" % (name, count))
    if summary["top_sprints"]:
        lines.append("Top sprints:")
        for name, count in summary["top_sprints"].items():
            lines.append("  %s: %d" % (name, count))
    lines.append("")
    lines.append("Open issues per assignee:")
    lines.append("%-20s %5s %6s %8s"
                 % ("assignee", "open", "errors",
                    "warnings"))
    for entry in summary["by_assignee"]:
        lines.append("%-20s %5d %6d %8d"
                     % (entry["assignee"][:20],
                        entry["open"], entry["errors"],
                        entry["warnings"]))
    lines.append("")
    lines.append("Per-issue health table (riskiest first):")
    lines.append("%-10s %-28s %-14s %-8s %-16s %6s %8s "
                 "%5s %-6s"
                 % ("issue", "summary", "status",
                    "priority", "assignee", "errors",
                    "warnings", "score", "risk"))
    for entry in summary["per_issue"]:
        lines.append(
            "%-10s %-28s %-14s %-8s %-16s %6d %8d %5d %-6s"
            % (entry["issue"], entry["summary"][:28],
               entry["status"][:14], entry["priority"],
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
                             % (item.issue, item.message))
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
        "tool": "jira-issue-doctor",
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
    writer.writerow(["issue", "code", "severity",
                     "message"])
    for item in findings:
        writer.writerow([item.issue, item.code,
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
        prog="jira-issue-doctor",
        description="Audit a Jira issues CSV export "
                    "for done issues with no resolution, "
                    "overdue and stale open issues, "
                    "unassigned high priority work, "
                    "missing story points, and backlog "
                    "contradictions.")
    parser.add_argument("csv_file",
                        help="Jira issues CSV to audit, "
                        "or - to read from stdin")
    parser.add_argument(
        "--stale-days", type=int,
        default=DEFAULT_STALE_DAYS,
        help="an open issue not updated for at least "
        "this many days is stale (default: 30)")
    parser.add_argument(
        "--as-of", default=None,
        help="date to compare created, updated, due, "
        "and resolved dates against, for example "
        "2026-12-18 (default: now)")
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
                        version="jira-issue-doctor "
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
        issues, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(issues, as_of, opts))
    summary = summarize(issues, findings)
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
