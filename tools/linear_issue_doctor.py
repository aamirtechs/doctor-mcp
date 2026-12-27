"""Linear issue audit CLI.

Reads a Linear issue CSV export (one row per issue:
ID, Team, Title, Description, Status, Estimate,
Priority, Project ID, Project, Creator, Assignee,
Labels, Cycle Number, Cycle Name, Cycle Start, Cycle
End, Created, Updated, Started, Triaged, Completed,
Canceled, Archived, Due Date, Parent issue,
Initiatives, Project Milestone, and SLA Status when
present) and audits it for the backlog rot Linear
itself never reports in one place: duplicate issue ids
from merged exports, duplicate open titles, stale and
very old open issues, unassigned, unestimated, and
no-priority open work, overdue issues, urgent issues
going quiet, blocked issues nobody touches, issues
still open in a finished cycle, label spellings that
differ only by case, one assignee holding most of the
open or overdue work, breached SLAs, and status and
date contradictions such as a Done status with no
Completed date or a Completed date on an issue whose
status still reads In Progress.

Linear reports progress inside the product, but no
free offline CLI audits the issue CSV export itself
for these contradictions, so finding them takes a
per-issue audit of the export. This tool does that
audit locally, with no account, no API token, and no
network, which matters when the export is the whole
backlog.

Header aliases cover re-saved export variants, so an
official export and a spreadsheet round trip both
read. Optional columns that are absent entirely switch
their checks off instead of flagging every row. Labels
are comma joined in one cell. Parent issue holds the
parent identifier, for example ENG-101, and is matched
against issue ids in the file, or titles in re-saved
variants that carry titles instead.

Each problem is a finding with an issue id (or row
number when the id is missing), a check code, a
severity (error or warning), and a message. Errors are
contradictions and badly recorded issues; warnings are
patterns worth investigating. By default the run exits
1 when any error is found; --strict also fails on
warnings, and --fail-on never makes the run report
only.

A bad row is reported as a finding and skipped, so one
bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 linear_issue_doctor.py examples/sample.csv --as-of 2026-12-24
    python3 linear_issue_doctor.py issues.csv --json --check
    python3 linear_issue_doctor.py issues.csv --as-of 2026-12-24 --stale-days 14
    cat issues.csv | python3 linear_issue_doctor.py -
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
# An open issue created at least this many days ago is
# flagged as very old, on top of the stale check. An
# issue can be touched recently and still be ancient.
OLD_OPEN_DAYS = 90
# An Urgent issue silent for at least this many days
# is flagged even when the general stale limit is
# longer. Urgent work should not go quiet for a week.
URGENT_STALE_DAYS = 7
# An issue still in Triage this many days after it was
# created has missed the point of triage.
TRIAGE_OLD_DAYS = 7
# Linear estimate scales commonly top out at 21 points
# on a Fibonacci scale. Zero and anything above this
# read as placeholder or fat fingered estimates.
ESTIMATE_MAX = 21
# Concentration: at least this many overdue issues in
# the file, at least this many held by one assignee,
# and that assignee holding more than half of them.
CONCENTRATION_MIN_OVERDUE = 4
CONCENTRATION_MIN_HELD = 3
# Open load concentration uses a higher floor, because
# small teams naturally share work unevenly.
LOAD_MIN_OPEN = 8
LOAD_MIN_HELD = 5

# Status classification. Linear workflow status names
# are custom, so statuses are classified by the words
# they carry. A status matching no set is unknown and
# the status checks skip it, never guessed at. Canceled
# words are checked first, then done words, then open
# words, so "Canceled" never reads as open.
STATUS_CANCELED_WORDS = ("canceled", "cancelled",
                         "duplicate", "wontfix",
                         "won't fix", "rejected",
                         "declined")
STATUS_DONE_WORDS = ("done", "complete", "completed",
                     "finished", "closed", "shipped",
                     "resolved", "merged", "released",
                     "deployed")
STATUS_OPEN_WORDS = ("triage", "backlog", "todo",
                     "to do", "unstarted", "in progress",
                     "started", "in review", "review",
                     "blocked", "waiting", "open",
                     "new", "in flight", "active",
                     "doing", "ready", "next")

# Assignee values that mean nobody.
NO_PERSON = ("", "unassigned", "none", "-", "anonymous",
             "n/a", "na")

PLACEHOLDER_TITLES = ("", "noname", "none", "na",
                      "untitled", "notitle", "test",
                      "testing", "tbd", "newissue",
                      "newtask")

# Priority values. Linear exports the word form (No
# priority, Urgent, High, Medium, Low); re-saved files
# sometimes carry the numeric form, where 0 is no
# priority, 1 is Urgent, 2 is High, 3 is Medium, and
# 4 is Low.
PRIORITY_WORDS = {
    "": "blank",
    "no priority": "none",
    "none": "none",
    "0": "none",
    "urgent": "urgent",
    "1": "urgent",
    "high": "high",
    "2": "high",
    "medium": "medium",
    "normal": "medium",
    "3": "medium",
    "low": "low",
    "4": "low",
}

SLA_BREACHED_WORDS = ("breach", "violated", "violation",
                      "missed", "overdue")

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
# collapsed, so "Due Date", "due_date", and "DUE-DATE"
# all match. A field may match several columns at
# once; the first non-empty scalar value wins.
FIELD_HEADERS = {
    "issue_id": ("id", "issue id", "identifier",
                 "issue identifier", "key"),
    "team": ("team", "team name"),
    "title": ("title", "name", "issue title",
              "issue name", "summary"),
    "description": ("description", "desc", "details"),
    "status": ("status", "state", "workflow state",
               "status name"),
    "estimate": ("estimate", "points", "story points",
                 "estimated points"),
    "priority": ("priority", "priority name"),
    "project_id": ("project id",),
    "project": ("project", "project name"),
    "creator": ("creator", "created by", "reporter"),
    "assignee": ("assignee", "assigned to",
                 "assignee name", "owner"),
    "labels": ("labels", "label", "tags", "tag"),
    "cycle_number": ("cycle number", "cycle no"),
    "cycle_name": ("cycle name", "cycle", "sprint",
                   "sprint name"),
    "cycle_start": ("cycle start", "cycle start date",
                    "sprint start"),
    "cycle_end": ("cycle end", "cycle end date",
                  "sprint end"),
    "created": ("created", "created at", "date created",
                "creation date"),
    "updated": ("updated", "updated at", "last updated",
                "modified", "last modified"),
    "started": ("started", "started at", "start date",
                "date started"),
    "triaged": ("triaged", "triaged at", "date triaged"),
    "completed": ("completed", "completed at",
                  "completed date", "completion date",
                  "date completed", "done at"),
    "canceled": ("canceled", "cancelled", "canceled at",
                 "cancelled at", "date canceled",
                 "date cancelled"),
    "archived": ("archived", "archived at",
                 "date archived"),
    "due": ("due date", "due", "due at", "deadline",
            "due on"),
    "parent": ("parent issue", "parent", "parent id",
               "parent issue id"),
    "initiatives": ("initiatives", "initiative"),
    "milestone": ("project milestone", "milestone",
                  "project milestone id"),
    "sla": ("sla status", "sla"),
}

DATE_FIELDS = (
    ("created", "Created"),
    ("updated", "Updated"),
    ("started", "Started"),
    ("triaged", "Triaged"),
    ("completed", "Completed"),
    ("canceled", "Canceled"),
    ("archived", "Archived"),
    ("due", "Due Date"),
    ("cycle_start", "Cycle Start"),
    ("cycle_end", "Cycle End"),
)

# Date fields where a future value is a plan, never
# flagged. A future created, updated, started,
# triaged, completed, canceled, or archived date is a
# contradiction.
FUTURE_OK_FIELDS = ("due", "cycle_start", "cycle_end")


class Finding:
    """One audit finding for one issue.

    issue is the issue id (or row number when the id is
    missing, or "backlog" for a whole-file finding);
    code is the check code, for example "stale-open".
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
    trailing Z is handled) plus the date forms
    spreadsheet round trips produce, such as Dec 24,
    2026 and 24/12/2026. A naive timestamp is read as
    UTC. Returns None for an empty string or a value
    that matches no known format, so callers can report
    it instead of crashing.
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


def normalize_title(text):
    """Normalize a title for duplicate comparison.

    Lowercases and drops every character that is not a
    letter or digit, so "Fix login redirect", "FIX
    LOGIN REDIRECT!", and "fix-login-redirect" all
    normalize the same way.
    """
    if text is None:
        return ""
    return "".join(char for char in text.strip().lower()
                   if char.isalnum())


def is_placeholder_title(text):
    """Return True when a title is empty or a placeholder."""
    return normalize_title(text) in PLACEHOLDER_TITLES


def classify_status(text):
    """Classify a status as open, done, canceled, or unknown.

    Custom workflow status names are matched on the
    words they carry, so "In Progress", "In Review",
    "Done", and "Canceled" classify the way a human
    would read them. A blank status is "missing";
    anything else unrecognised is "unknown" and the
    status checks skip it rather than guess.
    """
    if text is None:
        return "missing"
    cleaned = " ".join(text.strip().lower()
                       .replace("-", " ")
                       .replace("_", " ").split())
    if not cleaned:
        return "missing"
    for word in STATUS_CANCELED_WORDS:
        if word in cleaned:
            return "canceled"
    for word in STATUS_DONE_WORDS:
        if word in cleaned:
            return "done"
    for word in STATUS_OPEN_WORDS:
        if word in cleaned:
            return "open"
    return "unknown"


def person_is_missing(text):
    """Return True when an assignee value is nobody."""
    if text is None:
        return True
    return text.strip().lower() in NO_PERSON


def parse_priority(text):
    """Parse a priority value into a level name.

    Returns "blank", "none", "urgent", "high",
    "medium", "low", or "unknown" for a value that
    matches neither the word form nor the numeric form.
    """
    if text is None:
        return "blank"
    cleaned = " ".join(text.strip().lower()
                       .replace("_", " ").split())
    return PRIORITY_WORDS.get(cleaned, "unknown")


def parse_estimate(text):
    """Parse an estimate value, returning (value, invalid).

    A blank value returns (None, False), because blank
    means unestimated, which is its own warning. A
    numeric value returns the number, as an int when it
    is whole. Anything else, including a negative
    number, returns (None, True).
    """
    if text is None or not text.strip():
        return None, False
    cleaned = text.strip()
    try:
        value = float(cleaned)
    except ValueError:
        return None, True
    if value < 0:
        return None, True
    if float(value).is_integer():
        value = int(value)
    return value, False


def split_list_cell(text):
    """Split a comma joined cell into values.

    Labels are comma joined in one cell in a Linear
    export. Semicolons split too, for exports that were
    re-saved by hand.
    """
    if text is None:
        return []
    return [item.strip()
            for item in re.split(r"[;,]", text)
            if item.strip()]


def sla_is_breached(text):
    """Return True when an SLA Status reads as breached."""
    if not text:
        return False
    cleaned = text.strip().lower()
    return any(word in cleaned
               for word in SLA_BREACHED_WORDS)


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
    """Parse a Linear issue CSV export.

    Returns (issues, findings). Rows with the wrong
    number of fields are reported and skipped, never a
    crash. A UTF-8 BOM header is handled. Extra
    columns are ignored. The path "-" reads from stdin.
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
    columns = {}
    for field, spellings in FIELD_HEADERS.items():
        indexes = []
        for spelling in spellings:
            indexes.extend(
                index for index, name in enumerate(normalized)
                if name == spelling)
        if indexes:
            columns[field] = sorted(set(indexes))
    if "issue_id" not in columns and "title" not in columns:
        raise ValueError(
            "%s has no ID column (aliases tried: %s) and "
            "no Title column (aliases tried: %s), so it "
            "does not look like a Linear issue export "
            "(header is: %s)"
            % (source,
               ", ".join(FIELD_HEADERS["issue_id"]),
               ", ".join(FIELD_HEADERS["title"]),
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
        raw_id = cell(row, "issue_id")
        issue_id = raw_id or "row %d" % line_number
        if "issue_id" in columns and not raw_id:
            findings.append(Finding(
                issue_id, "empty-issue-id", "error",
                "row has no issue id, so the issue is "
                "reported by its row number",
                line=line_number))
        elif raw_id:
            key = raw_id.upper()
            if key in seen_ids:
                findings.append(Finding(
                    issue_id, "duplicate-issue-id", "error",
                    "issue id appears more than once in "
                    "the export, so merged exports "
                    "duplicated the issue",
                    line=line_number))
            else:
                seen_ids.add(key)

        title = cell(row, "title")
        if "title" in columns and is_placeholder_title(title):
            if not title.strip():
                detail = "issue has an empty title"
            else:
                detail = ("issue title %r is a bare "
                          "placeholder" % title)
            findings.append(Finding(
                issue_id, "empty-title", "error",
                "%s, so the issue cannot be searched or "
                "triaged by title" % detail,
                line=line_number))

        estimate_raw = cell(row, "estimate")
        estimate_value, estimate_invalid = parse_estimate(
            estimate_raw)
        if estimate_invalid:
            findings.append(Finding(
                issue_id, "invalid-estimate", "error",
                "estimate %r is not a non-negative number, "
                "so cycle capacity math will skip or "
                "misread this issue" % estimate_raw,
                line=line_number))

        record = {
            "issue_id": issue_id,
            "raw_id": raw_id,
            "team": cell(row, "team"),
            "has_team_column": "team" in columns,
            "title": title,
            "has_title_column": "title" in columns,
            "description": cell(row, "description"),
            "status": cell(row, "status"),
            "has_status_column": "status" in columns,
            "estimate_raw": estimate_raw,
            "estimate": estimate_value,
            "estimate_invalid": estimate_invalid,
            "has_estimate_column": "estimate" in columns,
            "priority": cell(row, "priority"),
            "priority_level": parse_priority(
                cell(row, "priority")),
            "has_priority_column": "priority" in columns,
            "project": cell(row, "project")
                       or cell(row, "project_id"),
            "has_project_column": ("project" in columns
                                   or "project_id" in columns),
            "creator": cell(row, "creator"),
            "assignee": cell(row, "assignee"),
            "has_assignee_column": "assignee" in columns,
            "labels": split_list_cell(cell(row, "labels")),
            "has_labels_column": "labels" in columns,
            "cycle_number": cell(row, "cycle_number"),
            "cycle_name": cell(row, "cycle_name"),
            "parent": cell(row, "parent"),
            "has_parent_column": "parent" in columns,
            "sla": cell(row, "sla"),
            "has_sla_column": "sla" in columns,
            "line": line_number,
        }
        for field, label in DATE_FIELDS:
            record[field] = None
            record[field + "_blank"] = False
            record["has_" + field + "_column"] = \
                field in columns
            if field not in columns:
                continue
            raw = cell(row, field)
            if not raw:
                record[field + "_blank"] = True
                continue
            parsed = parse_timestamp(raw)
            if parsed is None:
                findings.append(Finding(
                    issue_id, "invalid-date", "error",
                    "%s %r is not a readable date"
                    % (label, raw), line=line_number))
            else:
                record[field] = parsed
                # A future due or cycle date is a plan,
                # not an error. Future created, updated,
                # started, triaged, completed, canceled,
                # or archived dates are contradictions.
                if parsed > as_of \
                        and field not in FUTURE_OK_FIELDS:
                    findings.append(Finding(
                        issue_id, "future-date", "error",
                        "%s %s is after the as-of date %s"
                        % (label,
                           parsed.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M")),
                        line=line_number))

        # Closed state. A Completed or Canceled date, an
        # Archived date, or a Done or Canceled status all
        # read as closed, so a contradictory issue draws
        # its contradiction finding and not a pile of
        # open-work warnings on top.
        record["status_class"] = classify_status(
            record["status"])
        record["is_canceled"] = bool(
            record["canceled"] is not None
            or record["status_class"] == "canceled")
        record["is_completed"] = bool(
            not record["is_canceled"]
            and (record["completed"] is not None
                 or record["status_class"] == "done"
                 or record["archived"] is not None))
        record["is_open"] = not (
            record["is_canceled"] or record["is_completed"])
        issues.append(record)
    return issues, findings


def audit(issues, as_of, opts=None):
    """Audit parsed issues and return findings."""
    if opts is None:
        opts = default_opts()
    stale_days = opts["stale_days"]
    findings = []

    def add(issue, code, severity, message):
        findings.append(Finding(issue["issue_id"], code,
                                severity, message,
                                line=issue["line"]))

    # Id and title lookups for parent references, which
    # carry the parent identifier in the export and the
    # parent title in some re-saved variants.
    by_title = {}
    by_id = {}
    for issue in issues:
        normalized = normalize_title(issue["title"])
        if normalized:
            by_title.setdefault(normalized, []).append(issue)
        if issue["raw_id"]:
            by_id.setdefault(issue["raw_id"].upper(),
                             []).append(issue)

    def resolve(reference):
        """Issues a parent reference names."""
        found = by_id.get(reference.strip().upper())
        if found:
            return found
        return by_title.get(normalize_title(reference), [])

    for issue in issues:
        is_open = issue["is_open"]
        created = issue["created"]
        updated = issue["updated"]
        started = issue["started"]
        completed = issue["completed"]
        canceled = issue["canceled"]
        due = issue["due"]
        status_class = issue["status_class"]
        last_touch = updated or created
        silent_days = ((as_of - last_touch).days
                       if last_touch is not None else None)

        # Status and date contradictions.
        if status_class == "done" \
                and issue["has_completed_column"] \
                and completed is None \
                and issue["completed_blank"]:
            add(issue, "done-no-completed-date", "warning",
                "status %r reads as done but there is no "
                "Completed date, so cycle time cannot be "
                "measured" % issue["status"])
        if completed is not None and status_class == "open":
            add(issue, "completed-date-open-status", "error",
                "issue carries a Completed date of %s but "
                "status %r still reads as open, so open "
                "reports and done reports both claim it"
                % (completed.strftime("%Y-%m-%d"),
                   issue["status"]))
        if canceled is not None and status_class == "open":
            add(issue, "canceled-date-open-status", "error",
                "issue carries a Canceled date of %s but "
                "status %r still reads as open, so the "
                "backlog still counts dead work"
                % (canceled.strftime("%Y-%m-%d"),
                   issue["status"]))
        if completed is not None and (
                canceled is not None
                or status_class == "canceled"):
            add(issue, "canceled-with-completed-date",
                "error",
                "issue is canceled but also carries a "
                "Completed date of %s, so it counts as "
                "both shipped and dropped"
                % completed.strftime("%Y-%m-%d"))
        if status_class == "canceled" \
                and issue["has_canceled_column"] \
                and canceled is None \
                and issue["canceled_blank"]:
            add(issue, "canceled-no-date", "warning",
                "status %r reads as canceled but there is "
                "no Canceled date, so when the work was "
                "dropped cannot be told" % issue["status"])
        if issue["archived"] is not None \
                and status_class == "open":
            add(issue, "archived-open-status", "warning",
                "issue was archived %s but status %r still "
                "reads as open, so archived and live "
                "reports disagree"
                % (issue["archived"].strftime("%Y-%m-%d"),
                   issue["status"]))

        # Date order contradictions.
        if created is not None and completed is not None \
                and completed < created:
            add(issue, "completed-before-created", "error",
                "Completed %s is before the Created date %s"
                % (completed.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M")))
        if created is not None and updated is not None \
                and updated < created:
            add(issue, "updated-before-created", "error",
                "Updated %s is before the Created date %s"
                % (updated.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M")))
        if created is not None and started is not None \
                and started < created:
            add(issue, "started-before-created", "error",
                "Started %s is before the Created date %s"
                % (started.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M")))
        if created is not None \
                and issue["triaged"] is not None \
                and issue["triaged"] < created:
            add(issue, "triaged-before-created", "error",
                "Triaged %s is before the Created date %s"
                % (issue["triaged"].strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M")))
        if created is not None and canceled is not None \
                and canceled < created:
            add(issue, "canceled-before-created", "error",
                "Canceled %s is before the Created date %s"
                % (canceled.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M")))
        if started is not None and completed is not None \
                and completed < started:
            add(issue, "completed-before-started", "error",
                "issue was completed %s, before its "
                "Started date %s"
                % (completed.strftime("%Y-%m-%d"),
                   started.strftime("%Y-%m-%d")))
        if issue["cycle_start"] is not None \
                and issue["cycle_end"] is not None \
                and issue["cycle_end"].date() \
                < issue["cycle_start"].date():
            add(issue, "cycle-end-before-start", "error",
                "Cycle End %s is before Cycle Start %s, "
                "so the cycle window reads backwards"
                % (issue["cycle_end"].strftime("%Y-%m-%d"),
                   issue["cycle_start"].strftime("%Y-%m-%d")))
        if created is not None and due is not None \
                and due.date() < created.date():
            add(issue, "due-before-created", "warning",
                "Due Date %s is before the Created date "
                "%s, so the issue was overdue the day it "
                "was created"
                % (due.strftime("%Y-%m-%d"),
                   created.strftime("%Y-%m-%d")))
        if started is not None and due is not None \
                and started.date() > due.date() and is_open:
            add(issue, "started-after-due", "warning",
                "issue started %s, after its Due Date %s, "
                "so it began already late"
                % (started.strftime("%Y-%m-%d"),
                   due.strftime("%Y-%m-%d")))
        if issue["has_created_column"] \
                and issue["created_blank"]:
            add(issue, "missing-created-date", "warning",
                "issue has no Created date, so its age "
                "cannot be judged")

        # SLA. A breached SLA on open work is an error;
        # on closed work it is history worth counting.
        if issue["has_sla_column"] \
                and sla_is_breached(issue["sla"]):
            if is_open:
                add(issue, "sla-breached", "error",
                    "SLA Status %r reads as breached and "
                    "the issue is still open" % issue["sla"])
            else:
                add(issue, "sla-breached", "warning",
                    "SLA Status %r reads as breached, so "
                    "this closed issue missed its SLA"
                    % issue["sla"])

        # Open work hygiene.
        if is_open and due is not None and due < as_of:
            days = max(1, (as_of.date() - due.date()).days)
            add(issue, "overdue-open", "error",
                "issue was due %s and is still open, %d "
                "%s overdue"
                % (due.strftime("%Y-%m-%d"), days,
                   "day" if days == 1 else "days"))
        if is_open:
            if silent_days is not None \
                    and silent_days >= stale_days:
                add(issue, "stale-open", "warning",
                    "open issue has not been updated "
                    "since %s, at least %d days before "
                    "the audit date"
                    % (last_touch.strftime("%Y-%m-%d"),
                       stale_days))
            if created is not None:
                age_days = (as_of - created).days
                if age_days >= OLD_OPEN_DAYS:
                    add(issue, "very-old-open", "warning",
                        "open issue was created %s, %d "
                        "days before the audit date, and "
                        "is still open"
                        % (created.strftime("%Y-%m-%d"),
                           age_days))
                if issue["status"].strip().lower() == "triage" \
                        and age_days >= TRIAGE_OLD_DAYS:
                    add(issue, "triage-old", "warning",
                        "issue has sat in Triage since "
                        "%s, %d days, so nobody has "
                        "accepted or rejected it"
                        % (created.strftime("%Y-%m-%d"),
                           age_days))
            if issue["has_assignee_column"] \
                    and person_is_missing(issue["assignee"]):
                add(issue, "unassigned-open", "warning",
                    "open issue has no assignee, so "
                    "nobody owns the next step")
            if issue["has_estimate_column"] \
                    and not issue["estimate_raw"]:
                add(issue, "unestimated-open", "warning",
                    "open issue has no estimate, so "
                    "cycle capacity planning cannot "
                    "count it")
            if issue["has_priority_column"]:
                if issue["priority_level"] in ("blank", "none"):
                    add(issue, "no-priority-open", "warning",
                        "open issue has no priority set, "
                        "so it sorts with everything "
                        "undecided")
                elif issue["priority_level"] == "unknown":
                    add(issue, "unknown-priority", "warning",
                        "priority %r is not a Linear "
                        "priority value, so priority "
                        "reports will misfile this issue"
                        % issue["priority"])
            if issue["has_project_column"] \
                    and not issue["project"]:
                add(issue, "missing-project-open", "warning",
                    "open issue belongs to no project, "
                    "so project progress reports never "
                    "count it")
            if issue["estimate"] is not None and (
                    issue["estimate"] == 0
                    or issue["estimate"] > ESTIMATE_MAX):
                add(issue, "estimate-outlier", "warning",
                    "estimate %s is outside the usual "
                    "1 to %d point range, so it reads "
                    "as a placeholder or a fat fingered "
                    "value" % (issue["estimate"],
                               ESTIMATE_MAX))
            if issue["priority_level"] == "urgent" \
                    and silent_days is not None \
                    and silent_days >= URGENT_STALE_DAYS:
                add(issue, "urgent-stale", "warning",
                    "Urgent issue has not been updated "
                    "since %s, at least %d days, so the "
                    "most urgent work is going quiet"
                    % (last_touch.strftime("%Y-%m-%d"),
                       URGENT_STALE_DAYS))
            blocked = [label for label in issue["labels"]
                       if "blocked" in label.lower()]
            if blocked and silent_days is not None \
                    and silent_days >= stale_days:
                add(issue, "blocked-stale", "warning",
                    "issue carries a %r label and has "
                    "not been updated since %s, so the "
                    "blocker is rotting unchased"
                    % (blocked[0],
                       last_touch.strftime("%Y-%m-%d")))
            if issue["cycle_end"] is not None \
                    and issue["cycle_end"].date() < as_of.date():
                add(issue, "open-in-past-cycle", "warning",
                    "open issue sits in a cycle that "
                    "ended %s, so it was carried over "
                    "or forgotten at cycle close"
                    % issue["cycle_end"].strftime("%Y-%m-%d"))

        # Completed late and after cycle end, judged by
        # calendar day so finishing on the day is on time.
        if completed is not None and due is not None \
                and completed.date() > due.date():
            late_days = (completed.date() - due.date()).days
            add(issue, "completed-late", "warning",
                "issue was completed %s, %d %s after its "
                "Due Date %s"
                % (completed.strftime("%Y-%m-%d"),
                   late_days,
                   "day" if late_days == 1 else "days",
                   due.strftime("%Y-%m-%d")))
        if completed is not None \
                and issue["cycle_end"] is not None \
                and completed.date() \
                > issue["cycle_end"].date():
            add(issue, "completed-after-cycle-end",
                "warning",
                "issue was completed %s, after its cycle "
                "ended %s, so the cycle report counted "
                "work that landed late"
                % (completed.strftime("%Y-%m-%d"),
                   issue["cycle_end"].strftime("%Y-%m-%d")))

        # Duplicate labels on one issue, by case.
        seen_labels = set()
        for label in issue["labels"]:
            key = label.strip().lower()
            if key in seen_labels:
                add(issue, "duplicate-label", "warning",
                    "label %r appears more than once on "
                    "this issue, so label counts double "
                    "count it" % label)
                break
            seen_labels.add(key)

        # Parent issue references.
        if issue["has_parent_column"] and issue["parent"]:
            parent_ref = issue["parent"].strip()
            if (issue["raw_id"]
                    and parent_ref.upper()
                    == issue["raw_id"].upper()) or (
                    issue["title"]
                    and normalize_title(parent_ref)
                    == normalize_title(issue["title"])):
                add(issue, "self-parent", "error",
                    "issue names itself as its parent "
                    "issue, so it rolls up into itself")
            else:
                parents = resolve(parent_ref)
                if not parents:
                    add(issue, "parent-not-in-file",
                        "warning",
                        "parent issue %r matches no issue "
                        "id in this export, so the "
                        "sub-issue rolls up into nothing "
                        "here" % parent_ref)
                elif is_open and all(
                        not parent["is_open"]
                        for parent in parents):
                    add(issue,
                        "parent-closed-subissue-open",
                        "error",
                        "parent issue %r is closed but "
                        "this sub-issue is still open, so "
                        "the parent was closed over live "
                        "work" % parent_ref)

    # Duplicate open titles in the same team and
    # project. The first open issue with a title is the
    # original; later ones are flagged against it.
    # Closed duplicates are history, often recurring
    # work, and never flagged.
    first_by_title = {}
    for issue in issues:
        if not issue["is_open"]:
            continue
        normalized = normalize_title(issue["title"])
        if not normalized \
                or normalized in PLACEHOLDER_TITLES:
            continue
        key = (normalized, issue["team"].strip().lower(),
               issue["project"].strip().lower())
        original = first_by_title.get(key)
        if original is None:
            first_by_title[key] = issue
        else:
            findings.append(Finding(
                issue["issue_id"], "duplicate-title-open",
                "warning",
                "open issue duplicates the title of %s "
                "(%r) in the same team and project, so "
                "the backlog carries the same work twice"
                % (original["issue_id"], issue["title"]),
                line=issue["line"]))

    # Label spellings that differ only by case, across
    # the whole file. One whole-file finding per label.
    label_variants = defaultdict(set)
    for issue in issues:
        for label in issue["labels"]:
            label_variants[label.strip().lower()].add(
                label.strip())
    for key in sorted(label_variants):
        variants = sorted(label_variants[key])
        if len(variants) > 1:
            findings.append(Finding(
                "backlog", "label-case-variants",
                "warning",
                "label appears as %s, spellings that "
                "differ only by case, so label filters "
                "split one label into several"
                % " and ".join(repr(v) for v in variants)))

    # One assignee holding most of the overdue work.
    overdue = [issue for issue in issues
               if issue["is_open"]
               and issue["due"] is not None
               and issue["due"] < as_of]
    counts = Counter(
        issue["assignee"] for issue in overdue
        if not person_is_missing(issue["assignee"]))
    if len(overdue) >= CONCENTRATION_MIN_OVERDUE and counts:
        top_name, top_count = sorted(
            counts.items(),
            key=lambda item: (-item[1], item[0]))[0]
        if top_count >= CONCENTRATION_MIN_HELD \
                and top_count * 2 > len(overdue):
            findings.append(Finding(
                "backlog", "overdue-concentration",
                "warning",
                "%s holds %d of %d overdue issues, more "
                "than half, so one person is the "
                "bottleneck for late work"
                % (top_name, top_count, len(overdue))))

    # One assignee holding most of the open work.
    open_issues = [issue for issue in issues
                   if issue["is_open"]]
    open_counts = Counter(
        issue["assignee"] for issue in open_issues
        if not person_is_missing(issue["assignee"]))
    if len(open_issues) >= LOAD_MIN_OPEN and open_counts:
        top_name, top_count = sorted(
            open_counts.items(),
            key=lambda item: (-item[1], item[0]))[0]
        if top_count >= LOAD_MIN_HELD \
                and top_count * 2 > len(open_issues):
            findings.append(Finding(
                "backlog", "open-load-concentration",
                "warning",
                "%s holds %d of %d open issues, more "
                "than half, so the backlog load is "
                "imbalanced" % (top_name, top_count,
                                len(open_issues))))
    return findings


def risk_level(score):
    """Return the risk level for a per-issue risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def summarize(issues, findings, as_of, opts=None):
    """Return the summary counts for issues and findings."""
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

    per_issue = []
    for issue in issues:
        issue_errors, issue_warnings = by_line[issue["line"]]
        score = 10 * issue_errors + 3 * issue_warnings
        if issue["is_canceled"]:
            state = "Canceled"
        elif issue["is_completed"]:
            state = "Completed"
        else:
            state = "Open"
        per_issue.append({
            "issue": issue["issue_id"],
            "title": issue["title"],
            "state": state,
            "status": issue["status"] or "-",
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
                   if issue["is_open"]]
    completed_issues = [issue for issue in issues
                        if issue["is_completed"]]
    canceled_issues = [issue for issue in issues
                       if issue["is_canceled"]]
    overdue_issues = [issue for issue in open_issues
                      if issue["due"] is not None
                      and issue["due"] < as_of]

    def column_present(flag):
        return any(issue[flag] for issue in issues)

    unassigned_open = (
        sum(1 for issue in open_issues
            if person_is_missing(issue["assignee"]))
        if column_present("has_assignee_column") else 0)
    unestimated_open = (
        sum(1 for issue in open_issues
            if not issue["estimate_raw"])
        if column_present("has_estimate_column") else 0)
    no_priority_open = (
        sum(1 for issue in open_issues
            if issue["priority_level"] in ("blank", "none"))
        if column_present("has_priority_column") else 0)
    stale_open = 0
    for issue in open_issues:
        last_touch = issue["updated"] or issue["created"]
        if last_touch is not None and (
                as_of - last_touch).days >= opts["stale_days"]:
            stale_open += 1
    completed_late = sum(
        1 for issue in issues
        if issue["completed"] is not None
        and issue["due"] is not None
        and issue["completed"].date() > issue["due"].date())

    def count_table(values):
        counter = Counter(values)
        return dict(sorted(counter.items(),
                           key=lambda item: (-item[1],
                                             item[0])))

    by_status = {}
    if column_present("has_status_column"):
        by_status = count_table(
            issue["status"] or "(no status)"
            for issue in issues)
    by_team = {}
    if column_present("has_team_column"):
        by_team = count_table(
            issue["team"] or "(no team)" for issue in issues)
    by_project = {}
    if column_present("has_project_column"):
        by_project = count_table(
            issue["project"] or "(no project)"
            for issue in issues)
    by_priority = {}
    if column_present("has_priority_column"):
        by_priority = count_table(
            issue["priority"] or "(no priority)"
            for issue in issues)

    assignee_table = {}
    if column_present("has_assignee_column"):
        for issue in open_issues:
            name = (issue["assignee"]
                    if not person_is_missing(issue["assignee"])
                    else "(unassigned)")
            entry = assignee_table.setdefault(
                name, {"assignee": name, "open": 0,
                       "overdue": 0, "errors": 0,
                       "warnings": 0})
            entry["open"] += 1
            if issue["due"] is not None \
                    and issue["due"] < as_of:
                entry["overdue"] += 1
            entry["errors"] += by_line[issue["line"]][0]
            entry["warnings"] += by_line[issue["line"]][1]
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
    for issue in overdue_issues:
        days = max(1, (as_of.date() - issue["due"].date()).days)
        if days <= 7:
            aging["1-7 days"] += 1
        elif days <= 30:
            aging["8-30 days"] += 1
        elif days <= 90:
            aging["31-90 days"] += 1
        else:
            aging["over 90 days"] += 1

    cycle_days = [
        (issue["completed"] - issue["created"]).days
        for issue in issues
        if issue["completed"] is not None
        and issue["created"] is not None
        and issue["completed"] >= issue["created"]]
    median_cycle = (statistics.median(cycle_days)
                    if cycle_days else None)
    if median_cycle is not None \
            and float(median_cycle).is_integer():
        median_cycle = int(median_cycle)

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
        "completed_issues": len(completed_issues),
        "canceled_issues": len(canceled_issues),
        "overdue_issues": len(overdue_issues),
        "unassigned_open": unassigned_open,
        "unestimated_open": unestimated_open,
        "no_priority_open": no_priority_open,
        "stale_open": stale_open,
        "completed_late": completed_late,
        "median_cycle_days": median_cycle,
        "by_status": by_status,
        "by_team": by_team,
        "by_project": by_project,
        "by_priority": by_priority,
        "by_assignee": by_assignee,
        "busiest_assignee": busiest,
        "overdue_aging": aging,
        "findings_by_code": dict(sorted(
            by_code.items(),
            key=lambda item: (-item[1], item[0]))),
        "per_issue": per_issue,
    }


def render_text(summary, findings, opts, as_of):
    """Render the text report."""
    lines = []
    lines.append("linear-issue-doctor %s" % VERSION)
    lines.append("Issues: %d  Open: %d  Completed: %d  "
                 "Canceled: %d"
                 % (summary["issues"],
                    summary["open_issues"],
                    summary["completed_issues"],
                    summary["canceled_issues"]))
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
                 "Unestimated open: %d  No priority open: %d"
                 % (summary["overdue_issues"],
                    summary["unassigned_open"],
                    summary["unestimated_open"],
                    summary["no_priority_open"]))
    lines.append("Stale open: %d  Completed late: %d"
                 % (summary["stale_open"],
                    summary["completed_late"]))
    median_cycle = summary["median_cycle_days"]
    lines.append("Median cycle time: %s"
                 % ("%s days" % median_cycle
                    if median_cycle is not None
                    else "n/a"))
    busiest = summary["busiest_assignee"]
    if busiest is not None and busiest["open"] > 0:
        count = busiest["open"]
        word = "issue" if count == 1 else "issues"
        lines.append(
            "Busiest assignee: %s with %d open %s"
            % (busiest["assignee"], count, word))
    for label, table in (("By status:", summary["by_status"]),
                         ("By team:", summary["by_team"]),
                         ("By project:", summary["by_project"]),
                         ("By priority:",
                          summary["by_priority"])):
        if table:
            lines.append("")
            lines.append(label)
            for name, count in table.items():
                lines.append("  %s: %d" % (name, count))
    if summary["overdue_issues"]:
        lines.append("Overdue aging:")
        for bucket, count in \
                summary["overdue_aging"].items():
            lines.append("  %s: %d" % (bucket, count))
    if summary["by_assignee"]:
        lines.append("")
        lines.append("Open issues per assignee:")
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
    lines.append("Per-issue health table (riskiest first):")
    lines.append("%-12s %-28s %-9s %-14s %-16s %6s %8s "
                 "%5s %-6s"
                 % ("issue", "title", "state", "status",
                    "assignee", "errors", "warnings",
                    "score", "risk"))
    for entry in summary["per_issue"]:
        lines.append(
            "%-12s %-28s %-9s %-14s %-16s %6d %8d %5d %-6s"
            % (entry["issue"], entry["title"][:28],
               entry["state"], entry["status"][:14],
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
        "tool": "linear-issue-doctor",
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
        prog="linear-issue-doctor",
        description="Audit a Linear issue CSV export "
                    "for stale, unassigned, unestimated, "
                    "overdue, and duplicate issues, and "
                    "status and date contradictions.")
    parser.add_argument("csv_file",
                        help="Linear issue CSV to audit, "
                        "or - to read from stdin")
    parser.add_argument(
        "--stale-days", type=int,
        default=DEFAULT_STALE_DAYS,
        help="an open issue not updated for at least "
        "this many days is stale (default: 30)")
    parser.add_argument(
        "--as-of", default=None,
        help="date to compare created, updated, "
        "completed, cycle, and due dates against, for "
        "example 2026-12-24 (default: now)")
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
                        version="linear-issue-doctor "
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
    summary = summarize(issues, findings, as_of, opts)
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
