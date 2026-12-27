"""Trello board audit CLI.

Reads a Trello board CSV export (one row per card,
from a paid-plan board export or a popular export
Power-Up) and audits it for the board rot Trello
itself never reports in one place: overdue cards not
marked complete, cards with no members, stale and
very old open cards, duplicate card ids and titles,
cards sitting in a Done list with checklists still
unfinished or due dates still in the future, overdue
cards still in an in-progress list, missing labels,
label spellings that differ only by case, missing
descriptions on active cards, archived cards mixed
into a live export, checklist and attachment counts
that do not add up, and one in-progress list quietly
holding most of the open work.

Trello shows the board as recorded, but no free
offline CLI audits the board CSV export itself for
these contradictions, so finding them takes a
per-card audit of the export. This tool does that
audit locally, with no account, no API token, and no
network, which matters when the export is the whole
board.

Exporters disagree on column names, so header
aliases cover the common variants (Card Name or
Title, List or Status, Members or Assignee, and so
on). Optional columns that are absent entirely switch
their checks off instead of flagging every row, and
the report names the skipped checks. Checklist
progress reads either one combined cell such as 3/5
or separate complete and total columns.

Each problem is a finding with a card id (or row
number when the id is missing), a check code, a
severity (error or warning), and a message. Errors are
contradictions and badly recorded cards; warnings are
patterns worth investigating. By default the run exits
1 when any error is found; --strict also fails on
warnings, and --fail-on never makes the run report
only.

A bad row is reported as a finding and skipped, so one
bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 trello_board_doctor.py examples/sample.csv --as-of 2026-12-25
    python3 trello_board_doctor.py board.csv --json --check
    python3 trello_board_doctor.py board.csv --as-of 2026-12-25 --stale-days 14
    cat board.csv | python3 trello_board_doctor.py -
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
# An open card created at least this many days ago is
# flagged as very old, on top of the stale check. A
# card can be touched recently and still be ancient.
OLD_OPEN_DAYS = 90
# An in-progress list is WIP-heavy when it holds at
# least this many open cards and more than this share
# of all open cards, so work piles up in one stage
# instead of flowing to done.
WIP_MIN_CARDS = 8
WIP_SHARE = 0.33

# List classification. Trello list names are custom,
# so lists are classified by the words they carry.
# Done words are checked first, then in-progress
# words. A list matching neither is a plain open list
# (Backlog, To Do, Ideas, and the like).
DONE_LIST_WORDS = ("done", "complete", "completed",
                   "closed", "shipped", "finished",
                   "resolved", "released", "deployed",
                   "live", "merged")
IN_PROGRESS_LIST_WORDS = ("in progress", "doing",
                          "working", "in review",
                          "review", "active", "started",
                          "wip", "qa", "testing",
                          "in flight", "progress")

# Member values that mean nobody.
NO_PERSON = ("", "unassigned", "none", "-", "anonymous",
             "n/a", "na", "no members")

PLACEHOLDER_TITLES = ("", "noname", "none", "na",
                      "untitled", "notitle", "test",
                      "testing", "tbd", "newcard",
                      "newtask")

TRUE_WORDS = ("true", "yes", "y", "1", "complete",
              "completed", "checked", "done", "x")
FALSE_WORDS = ("false", "no", "n", "0", "incomplete",
               "unchecked", "not complete", "open")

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
    "card_id": ("card id", "id", "short id",
                "card short id", "key"),
    "list": ("list", "list name", "status", "column",
             "stage", "card list"),
    "title": ("title", "card name", "name",
              "card title", "summary"),
    "description": ("description", "desc", "details",
                    "card description"),
    "members": ("members", "member", "assignee",
                "assigned to", "owners", "owner",
                "card members"),
    "labels": ("labels", "label", "tags", "tag",
               "card labels"),
    "due": ("due date", "due", "deadline", "due at",
            "due on"),
    "due_complete": ("due complete", "due completed",
                     "due date complete",
                     "marked complete",
                     "due date completed"),
    "created": ("created", "date created", "created at",
                "creation date", "date opened"),
    "last_activity": ("last activity",
                      "last activity date",
                      "date last activity", "updated",
                      "updated at", "last updated",
                      "modified", "last modified"),
    "checklist": ("checklist", "checklist progress",
                  "checklists", "checklist status",
                  "checklist items"),
    "checklist_complete": ("checklist complete",
                           "checklists complete",
                           "checklist items complete",
                           "completed checklist items",
                           "checklist completed",
                           "checklist done"),
    "checklist_total": ("checklist total",
                        "checklist items total",
                        "total checklist items",
                        "checklist count"),
    "attachments": ("attachments", "attachments count",
                    "attachment count",
                    "number of attachments",
                    "attachment"),
    "url": ("card url", "url", "link", "card link"),
    "archived": ("archived", "is archived",
                 "archive status", "card archived"),
}

DATE_FIELDS = (
    ("created", "Created"),
    ("last_activity", "Last Activity"),
    ("due", "Due Date"),
)

# Date fields where a future value is a plan, never
# flagged. A future created or last activity date is
# a contradiction.
FUTURE_OK_FIELDS = ("due",)

# Checks switched off when a column is absent, named
# in the report so a partial export never reads as a
# clean full audit.
SKIPPED_BY_FIELD = {
    "card_id": "duplicate and empty card id checks",
    "list": "done-list, in-progress, missing-list and "
            "WIP-heavy list checks",
    "title": "blank title and duplicate title checks",
    "description": "missing description checks",
    "members": "no-member checks",
    "labels": "missing label and label case checks",
    "due": "overdue and due date checks",
    "due_complete": "due-complete flag checks",
    "created": "very old card and created date checks",
    "last_activity": "stale card checks (created date "
                     "used instead when present)",
    "checklist": "checklist progress checks",
    "attachments": "attachment count checks",
    "url": "missing card URL checks",
    "archived": "archived card checks",
}


class Finding:
    """One audit finding for one card.

    card is the card id (or row number when the id is
    missing, or "board" for a whole-file finding);
    code is the check code, for example "stale-open".
    """

    def __init__(self, card, code, severity, message,
                 line=None):
        self.card = card
        self.code = code
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"card": self.card, "code": self.code,
                "severity": self.severity,
                "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.code, self.card,
                                   self.message)


def parse_timestamp(text):
    """Parse a timestamp string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a
    trailing Z is handled) plus the date forms
    spreadsheet round trips produce, such as Dec 25,
    2026 and 25/12/2026. A naive timestamp is read as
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


def classify_list(text):
    """Classify a list as done, in-progress, open, or missing.

    Custom list names are matched on the words they
    carry, so "Done", "Shipped", "Doing", and
    "In Progress" classify the way a human would read
    them. A blank list is "missing"; anything else is
    a plain "open" list such as Backlog or To Do.
    """
    if text is None:
        return "missing"
    cleaned = " ".join(text.strip().lower()
                       .replace("-", " ")
                       .replace("_", " ").split())
    if not cleaned:
        return "missing"
    for word in DONE_LIST_WORDS:
        if word in cleaned:
            return "done"
    for word in IN_PROGRESS_LIST_WORDS:
        if word in cleaned:
            return "in-progress"
    return "open"


def split_list_cell(text):
    """Split a comma joined cell into values.

    Members and labels are comma joined in one cell in
    most Trello exports. Semicolons split too, for
    exports that were re-saved by hand.
    """
    if text is None:
        return []
    return [item.strip()
            for item in re.split(r"[;,]", text)
            if item.strip()]


def parse_bool(text):
    """Parse a flag cell, returning True, False, or None.

    None means the cell is blank or holds a value that
    reads as neither true nor false, so callers can
    tell an explicit false from no information.
    """
    if text is None:
        return None
    cleaned = " ".join(text.strip().lower()
                       .replace("_", " ").split())
    if cleaned in TRUE_WORDS:
        return True
    if cleaned in FALSE_WORDS:
        return False
    return None


def parse_count(text):
    """Parse a count cell, returning (value, invalid).

    A blank value returns (None, False). A whole
    number returns it. Anything else, including a
    negative or fractional number, returns
    (None, True).
    """
    if text is None or not text.strip():
        return None, False
    cleaned = text.strip()
    try:
        value = float(cleaned)
    except ValueError:
        return None, True
    if value < 0 or not float(value).is_integer():
        return None, True
    return int(value), False


def parse_checklist(text):
    """Parse a combined checklist cell.

    Accepts "3/5" and "3 of 5" (complete and total)
    and "60%" (percent only, total unknown). Returns
    (complete, total, percent, invalid); blank cells
    return all None with invalid False.
    """
    if text is None or not text.strip():
        return None, None, None, False
    cleaned = text.strip()
    match = re.fullmatch(r"(\d+)\s*(?:/|of)\s*(\d+)",
                         cleaned, re.IGNORECASE)
    if match:
        return int(match.group(1)), int(match.group(2)), \
            None, False
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%", cleaned)
    if match:
        percent = float(match.group(1))
        if percent > 100:
            return None, None, None, True
        return None, None, percent, False
    return None, None, None, True


def default_opts():
    """Return the default audit options."""
    return {
        "stale_days": DEFAULT_STALE_DAYS,
        "max_examples": DEFAULT_MAX_EXAMPLES,
        "verbose": False,
    }


def parse_csv_text(text, as_of):
    """Parse CSV text and return (cards, findings)."""
    reader = csv.reader(io.StringIO(text))
    return _parse_reader(reader, "<text>", as_of)


def parse_csv(path, as_of):
    """Parse a Trello board CSV export.

    Returns (cards, findings). Rows with the wrong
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
    """Parse rows from a csv reader into cards and findings."""
    findings = []
    cards = []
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
    if "card_id" not in columns and "title" not in columns:
        raise ValueError(
            "%s has no Card ID column (aliases tried: %s) "
            "and no Card Name column (aliases tried: %s), "
            "so it does not look like a Trello board "
            "export (header is: %s)"
            % (source,
               ", ".join(FIELD_HEADERS["card_id"]),
               ", ".join(FIELD_HEADERS["title"]),
               ", ".join(name.strip() for name in header)))

    def cell(row, field):
        """First non-empty scalar value across repeats."""
        for index in columns.get(field, []):
            value = row[index].strip()
            if value:
                return value
        return ""

    has_checklist = ("checklist" in columns
                     or "checklist_complete" in columns
                     or "checklist_total" in columns)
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
        raw_id = cell(row, "card_id")
        card_id = raw_id or "row %d" % line_number
        if "card_id" in columns and not raw_id:
            findings.append(Finding(
                card_id, "empty-card-id", "error",
                "row has no card id, so the card is "
                "reported by its row number",
                line=line_number))
        elif raw_id:
            key = raw_id.lower()
            if key in seen_ids:
                findings.append(Finding(
                    card_id, "duplicate-card-id", "error",
                    "card id appears more than once in "
                    "the export, so merged exports "
                    "duplicated the card",
                    line=line_number))
            else:
                seen_ids.add(key)

        title = cell(row, "title")
        if "title" in columns and is_placeholder_title(title):
            if not title.strip():
                detail = "card has an empty title"
            else:
                detail = ("card title %r is a bare "
                          "placeholder" % title)
            findings.append(Finding(
                card_id, "empty-title", "error",
                "%s, so the card cannot be searched or "
                "triaged by title" % detail,
                line=line_number))

        members = [name for name in
                   split_list_cell(cell(row, "members"))
                   if name.strip().lower() not in NO_PERSON]
        due_complete_raw = cell(row, "due_complete")
        due_complete = parse_bool(due_complete_raw)
        archived_raw = cell(row, "archived")
        archived_flag = parse_bool(archived_raw)
        # Some exporters put the archive date in the
        # Archived cell instead of a flag. A readable
        # date there reads as archived.
        is_archived = bool(
            archived_flag is True
            or (archived_raw and archived_flag is None
                and parse_timestamp(archived_raw)
                is not None))

        # Checklist progress: one combined cell, or
        # separate complete and total columns. The
        # separate columns win when both are present.
        cl_complete, cl_total, cl_percent, cl_invalid = \
            parse_checklist(cell(row, "checklist"))
        complete_raw = cell(row, "checklist_complete")
        total_raw = cell(row, "checklist_total")
        if complete_raw or total_raw:
            parsed_complete, bad_complete = \
                parse_count(complete_raw)
            parsed_total, bad_total = parse_count(total_raw)
            if bad_complete or bad_total:
                cl_invalid = True
            else:
                if parsed_complete is not None:
                    cl_complete = parsed_complete
                if parsed_total is not None:
                    cl_total = parsed_total
                cl_percent = None
        if cl_complete is not None and cl_total is not None \
                and cl_complete > cl_total:
            cl_invalid = True
        if cl_invalid:
            findings.append(Finding(
                card_id, "invalid-checklist", "error",
                "checklist progress %r does not add up "
                "(complete cannot pass total, and counts "
                "cannot be negative or unreadable), so "
                "progress reports will misread this card"
                % (cell(row, "checklist")
                   or "%s/%s" % (complete_raw, total_raw)),
                line=line_number))

        attachments_raw = cell(row, "attachments")
        attachments, attachments_invalid = \
            parse_count(attachments_raw)
        if attachments_invalid:
            findings.append(Finding(
                card_id, "invalid-attachments", "error",
                "attachments count %r is not a "
                "non-negative whole number, so "
                "attachment reports will skip or "
                "misread this card" % attachments_raw,
                line=line_number))

        list_name = cell(row, "list")
        record = {
            "card_id": card_id,
            "raw_id": raw_id,
            "list": list_name,
            "list_class": classify_list(list_name),
            "has_list_column": "list" in columns,
            "title": title,
            "has_title_column": "title" in columns,
            "description": cell(row, "description"),
            "has_description_column":
                "description" in columns,
            "members": members,
            "has_members_column": "members" in columns,
            "labels": split_list_cell(cell(row, "labels")),
            "has_labels_column": "labels" in columns,
            "due_complete": due_complete,
            "due_complete_raw": due_complete_raw,
            "has_due_complete_column":
                "due_complete" in columns,
            "checklist_complete": cl_complete,
            "checklist_total": cl_total,
            "checklist_percent": cl_percent,
            "checklist_invalid": cl_invalid,
            "has_checklist_column": has_checklist,
            "attachments": attachments,
            "has_attachments_column":
                "attachments" in columns,
            "url": cell(row, "url"),
            "has_url_column": "url" in columns,
            "is_archived": is_archived,
            "has_archived_column": "archived" in columns,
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
                    card_id, "invalid-date", "error",
                    "%s %r is not a readable date"
                    % (label, raw), line=line_number))
            else:
                record[field] = parsed
                # A future due date is a plan, not an
                # error. A future created or last
                # activity date is a contradiction.
                if parsed > as_of \
                        and field not in FUTURE_OK_FIELDS:
                    findings.append(Finding(
                        card_id, "future-date", "error",
                        "%s %s is after the as-of date %s"
                        % (label,
                           parsed.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M")),
                        line=line_number))

        # Open state reads the list and the archive
        # flag: a card in a done-like list, or archived,
        # is not open work. The due-complete flag alone
        # does not close a card still sitting in an
        # open list; that mismatch draws its own
        # finding instead.
        record["is_done_list"] = \
            record["list_class"] == "done"
        record["is_in_progress"] = \
            record["list_class"] == "in-progress"
        record["is_open"] = not (
            is_archived or record["is_done_list"])
        cards.append(record)
    # Skipped checks ride on every record so summarize
    # can name them even for an empty board.
    skipped = []
    present = set(columns)
    if has_checklist:
        present.add("checklist")
    for field, note in SKIPPED_BY_FIELD.items():
        if field not in present:
            skipped.append(note)
    for record in cards:
        record["skipped_checks"] = skipped
    return cards, findings


def checklist_state(card):
    """Return complete, incomplete, or unknown for a card."""
    if card["checklist_invalid"]:
        return "unknown"
    total = card["checklist_total"]
    complete = card["checklist_complete"]
    if total is not None and complete is not None:
        if total == 0:
            return "unknown"
        return "complete" if complete >= total \
            else "incomplete"
    percent = card["checklist_percent"]
    if percent is not None:
        return "complete" if percent >= 100 \
            else "incomplete"
    return "unknown"


def audit(cards, as_of, opts=None):
    """Audit parsed cards and return findings."""
    if opts is None:
        opts = default_opts()
    stale_days = opts["stale_days"]
    findings = []

    def add(card, code, severity, message):
        findings.append(Finding(card["card_id"], code,
                                severity, message,
                                line=card["line"]))

    for card in cards:
        is_open = card["is_open"]
        created = card["created"]
        activity = card["last_activity"]
        due = card["due"]
        last_touch = activity or created
        silent_days = ((as_of - last_touch).days
                       if last_touch is not None else None)
        state = checklist_state(card)

        if card["is_archived"]:
            add(card, "archived-in-export", "warning",
                "card is archived but sits in this export, "
                "so board counts include dead work")

        # Date order contradictions.
        if created is not None and activity is not None \
                and activity < created:
            add(card, "activity-before-created", "error",
                "Last Activity %s is before the Created "
                "date %s"
                % (activity.strftime("%Y-%m-%d %H:%M"),
                   created.strftime("%Y-%m-%d %H:%M")))
        if created is not None and due is not None \
                and due.date() < created.date():
            add(card, "due-before-created", "warning",
                "Due Date %s is before the Created date "
                "%s, so the card was overdue the day it "
                "was created"
                % (due.strftime("%Y-%m-%d"),
                   created.strftime("%Y-%m-%d")))
        if card["has_created_column"] \
                and card["created_blank"] \
                and not card["is_archived"]:
            add(card, "missing-created-date", "warning",
                "card has no Created date, so its age "
                "cannot be judged")

        # Due-complete flag values that read as neither
        # true nor false.
        if card["has_due_complete_column"] \
                and card["due_complete_raw"] \
                and card["due_complete"] is None:
            add(card, "unknown-due-complete", "warning",
                "Due Complete value %r reads as neither "
                "true nor false, so overdue reports will "
                "guess at this card"
                % card["due_complete_raw"])

        # Done-list contradictions.
        if card["is_done_list"] and not card["is_archived"]:
            if state == "incomplete":
                add(card, "done-list-incomplete-checklist",
                    "error",
                    "card sits in done-like list %r but "
                    "its checklist is not complete, so "
                    "the list says shipped and the "
                    "checklist says otherwise"
                    % card["list"])
            if due is not None \
                    and due.date() > as_of.date():
                add(card, "done-list-future-due", "warning",
                    "card sits in done-like list %r but "
                    "its Due Date %s is still in the "
                    "future, so it was moved to done "
                    "before its own deadline"
                    % (card["list"],
                       due.strftime("%Y-%m-%d")))
            if card["due_complete"] is False:
                add(card, "done-list-due-incomplete",
                    "warning",
                    "card sits in done-like list %r but "
                    "its due date is not marked "
                    "complete, so due-date reports still "
                    "count it as unfinished"
                    % card["list"])
        if is_open and card["due_complete"] is True:
            add(card, "due-complete-not-done", "warning",
                "due date is marked complete but the "
                "card still sits in open list %r, so "
                "the flag says finished and the board "
                "says otherwise" % (card["list"] or "-"))
        if is_open and state == "complete":
            add(card, "checklist-complete-not-done",
                "warning",
                "checklist is complete but the card "
                "still sits in open list %r, so finished "
                "work is inflating the open lists"
                % (card["list"] or "-"))

        # Overdue: due date passed, not marked
        # complete, not archived, not in a done list.
        # Due exactly on the audit date is not overdue.
        overdue = bool(
            is_open and due is not None
            and due.date() < as_of.date()
            and card["due_complete"] is not True)
        if overdue:
            days = (as_of.date() - due.date()).days
            add(card, "overdue-open", "error",
                "card was due %s and is not marked "
                "complete, %d %s overdue"
                % (due.strftime("%Y-%m-%d"), days,
                   "day" if days == 1 else "days"))
            if card["is_in_progress"]:
                add(card, "overdue-in-progress", "warning",
                    "overdue card still sits in "
                    "in-progress list %r, so late work "
                    "is blocking the active stage"
                    % card["list"])

        # Open work hygiene. Done-list and archived
        # cards are history; flagging them would bury
        # the open work that still needs decisions.
        if is_open:
            if card["has_list_column"] \
                    and card["list_class"] == "missing":
                add(card, "missing-list", "warning",
                    "open card has no list, so board "
                    "views hide it while counts still "
                    "include it")
            if silent_days is not None \
                    and silent_days >= stale_days:
                add(card, "stale-open", "warning",
                    "open card has had no activity "
                    "since %s, at least %d days before "
                    "the audit date"
                    % (last_touch.strftime("%Y-%m-%d"),
                       stale_days))
            if created is not None:
                age_days = (as_of - created).days
                if age_days >= OLD_OPEN_DAYS:
                    add(card, "very-old-open", "warning",
                        "open card was created %s, %d "
                        "days before the audit date, and "
                        "is still open"
                        % (created.strftime("%Y-%m-%d"),
                           age_days))
            if card["has_members_column"] \
                    and not card["members"]:
                add(card, "no-members-open", "warning",
                    "open card has no members, so nobody "
                    "owns the next step")
            if card["has_labels_column"] \
                    and not card["labels"]:
                add(card, "missing-labels-open", "warning",
                    "open card has no labels, so label "
                    "filters and reports never count it")
            if card["has_description_column"] \
                    and card["is_in_progress"] \
                    and not card["description"]:
                add(card, "missing-description-active",
                    "warning",
                    "card in active list %r has no "
                    "description, so whoever picks it "
                    "up starts from the title alone"
                    % card["list"])

        # Card URL. A missing URL breaks the jump back
        # from a spreadsheet row to the live card; a
        # value that is not a web address is a broken
        # link waiting to be clicked.
        if card["has_url_column"] and not card["is_archived"]:
            if not card["url"]:
                add(card, "missing-card-url", "warning",
                    "card has no Card URL, so this row "
                    "cannot be traced back to the live "
                    "card")
            elif not card["url"].lower().startswith(
                    ("http://", "https://")):
                add(card, "invalid-card-url", "warning",
                    "Card URL %r is not a web address, "
                    "so the link back to the live card "
                    "is broken" % card["url"])

        # Duplicate labels on one card, by case.
        seen_labels = set()
        for label in card["labels"]:
            key = label.strip().lower()
            if key in seen_labels:
                add(card, "duplicate-label", "warning",
                    "label %r appears more than once on "
                    "this card, so label counts double "
                    "count it" % label)
                break
            seen_labels.add(key)

    # Duplicate open titles across the board. The
    # first open card with a title is the original;
    # later ones are flagged against it. Done and
    # archived duplicates are history, often recurring
    # work, and never flagged.
    first_by_title = {}
    for card in cards:
        if not card["is_open"]:
            continue
        normalized = normalize_title(card["title"])
        if not normalized \
                or normalized in PLACEHOLDER_TITLES:
            continue
        original = first_by_title.get(normalized)
        if original is None:
            first_by_title[normalized] = card
        else:
            findings.append(Finding(
                card["card_id"], "duplicate-title-open",
                "warning",
                "open card duplicates the title of %s "
                "(%r), so the board carries the same "
                "work twice"
                % (original["card_id"], card["title"]),
                line=card["line"]))

    # Label spellings that differ only by case, across
    # the whole file. One whole-file finding per label.
    label_variants = defaultdict(set)
    for card in cards:
        for label in card["labels"]:
            label_variants[label.strip().lower()].add(
                label.strip())
    for key in sorted(label_variants):
        variants = sorted(label_variants[key])
        if len(variants) > 1:
            findings.append(Finding(
                "board", "label-case-variants", "warning",
                "label appears as %s, spellings that "
                "differ only by case, so label filters "
                "split one label into several"
                % " and ".join(repr(v) for v in variants)))

    # WIP-heavy in-progress lists: one active stage
    # holding a large share of all open cards.
    open_cards = [card for card in cards if card["is_open"]]
    if open_cards:
        list_counts = Counter(
            card["list"] for card in open_cards
            if card["is_in_progress"])
        for list_name in sorted(list_counts):
            count = list_counts[list_name]
            if count >= WIP_MIN_CARDS \
                    and count > WIP_SHARE * len(open_cards):
                findings.append(Finding(
                    "board", "wip-heavy-list", "warning",
                    "in-progress list %r holds %d of %d "
                    "open cards, over %d%%, so work is "
                    "piling up in one stage instead of "
                    "flowing to done"
                    % (list_name, count, len(open_cards),
                       int(WIP_SHARE * 100))))
    return findings


def risk_level(score):
    """Return the risk level for a per-card risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def summarize(cards, findings, as_of, opts=None):
    """Return the summary counts for cards and findings."""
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

    per_card = []
    for card in cards:
        card_errors, card_warnings = by_line[card["line"]]
        score = 10 * card_errors + 3 * card_warnings
        if card["is_archived"]:
            state = "Archived"
        elif card["is_done_list"]:
            state = "Done"
        else:
            state = "Open"
        per_card.append({
            "card": card["card_id"],
            "title": card["title"],
            "state": state,
            "list": card["list"] or "-",
            "members": (", ".join(card["members"])
                        if card["members"]
                        else "(no members)"),
            "errors": card_errors,
            "warnings": card_warnings,
            "score": score,
            "risk": risk_level(score),
        })
    per_card.sort(key=lambda entry: (-entry["score"],
                                     entry["card"]))

    open_cards = [card for card in cards if card["is_open"]]
    done_cards = [card for card in cards
                  if card["is_done_list"]
                  and not card["is_archived"]]
    archived_cards = [card for card in cards
                      if card["is_archived"]]
    overdue_cards = [card for card in open_cards
                     if card["due"] is not None
                     and card["due"].date() < as_of.date()
                     and card["due_complete"] is not True]

    def column_present(flag):
        return any(card[flag] for card in cards)

    no_members_open = (
        sum(1 for card in open_cards if not card["members"])
        if column_present("has_members_column") else 0)
    missing_labels_open = (
        sum(1 for card in open_cards if not card["labels"])
        if column_present("has_labels_column") else 0)
    stale_open = 0
    for card in open_cards:
        last_touch = card["last_activity"] or card["created"]
        if last_touch is not None and (
                as_of - last_touch).days >= opts["stale_days"]:
            stale_open += 1
    done_incomplete_checklist = sum(
        1 for card in done_cards
        if checklist_state(card) == "incomplete")

    def count_table(values):
        counter = Counter(values)
        return dict(sorted(counter.items(),
                           key=lambda item: (-item[1],
                                             item[0])))

    by_list = {}
    if column_present("has_list_column"):
        by_list = count_table(
            card["list"] or "(no list)" for card in cards)
    by_label = {}
    if column_present("has_labels_column"):
        by_label = count_table(
            label for card in cards
            for label in card["labels"])

    overdue_ids = {id(card) for card in overdue_cards}
    member_table = {}
    if column_present("has_members_column"):
        for card in open_cards:
            names = card["members"] or ["(no members)"]
            for name in names:
                entry = member_table.setdefault(
                    name, {"member": name, "open": 0,
                           "overdue": 0, "errors": 0,
                           "warnings": 0})
                entry["open"] += 1
                if id(card) in overdue_ids:
                    entry["overdue"] += 1
                entry["errors"] += by_line[card["line"]][0]
                entry["warnings"] += by_line[card["line"]][1]
    by_member = sorted(
        member_table.values(),
        key=lambda entry: (-entry["open"], entry["member"]))
    busiest = None
    for entry in by_member:
        if entry["member"] != "(no members)":
            busiest = entry
            break
    if busiest is None and by_member:
        busiest = by_member[0]

    aging = {"1-7 days": 0, "8-30 days": 0,
              "31-90 days": 0, "over 90 days": 0}
    for card in overdue_cards:
        days = (as_of.date() - card["due"].date()).days
        if days <= 7:
            aging["1-7 days"] += 1
        elif days <= 30:
            aging["8-30 days"] += 1
        elif days <= 90:
            aging["31-90 days"] += 1
        else:
            aging["over 90 days"] += 1

    skipped = cards[0]["skipped_checks"] if cards else []
    denom = max(len(cards), 1)
    health = max(
        0, 100 - (100 * len(errors)
                  + 20 * len(warnings)) // denom)
    by_code = Counter(item.code for item in findings)
    return {
        "cards": len(cards),
        "findings": len(findings),
        "errors": len(errors),
        "warnings": len(warnings),
        "health_score": health,
        "open_cards": len(open_cards),
        "done_cards": len(done_cards),
        "archived_cards": len(archived_cards),
        "overdue_cards": len(overdue_cards),
        "no_members_open": no_members_open,
        "missing_labels_open": missing_labels_open,
        "stale_open": stale_open,
        "done_incomplete_checklist":
            done_incomplete_checklist,
        "by_list": by_list,
        "by_label": by_label,
        "by_member": by_member,
        "busiest_member": busiest,
        "overdue_aging": aging,
        "skipped_checks": skipped,
        "findings_by_code": dict(sorted(
            by_code.items(),
            key=lambda item: (-item[1], item[0]))),
        "per_card": per_card,
    }


def render_text(summary, findings, opts, as_of):
    """Render the text report."""
    lines = []
    lines.append("trello-board-doctor %s" % VERSION)
    lines.append("Cards: %d  Open: %d  Done: %d  "
                 "Archived: %d"
                 % (summary["cards"],
                    summary["open_cards"],
                    summary["done_cards"],
                    summary["archived_cards"]))
    lines.append(
        "Audit date: %s  Stale limit: %d days"
        % (as_of.strftime("%Y-%m-%d %H:%M"),
           opts["stale_days"]))
    lines.append("Health score: %d/100"
                 % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"],
                    summary["warnings"]))
    lines.append("Overdue: %d  No members open: %d  "
                 "Missing labels open: %d"
                 % (summary["overdue_cards"],
                    summary["no_members_open"],
                    summary["missing_labels_open"]))
    lines.append("Stale open: %d  Done with incomplete "
                 "checklist: %d"
                 % (summary["stale_open"],
                    summary["done_incomplete_checklist"]))
    busiest = summary["busiest_member"]
    if busiest is not None and busiest["open"] > 0:
        count = busiest["open"]
        word = "card" if count == 1 else "cards"
        lines.append(
            "Busiest member: %s with %d open %s"
            % (busiest["member"], count, word))
    if summary["skipped_checks"]:
        lines.append("Skipped checks (column absent): %s"
                     % "; ".join(summary["skipped_checks"]))
    for label, table in (("By list:", summary["by_list"]),
                         ("By label:",
                          summary["by_label"])):
        if table:
            lines.append("")
            lines.append(label)
            for name, count in table.items():
                lines.append("  %s: %d" % (name, count))
    if summary["overdue_cards"]:
        lines.append("Overdue aging:")
        for bucket, count in \
                summary["overdue_aging"].items():
            lines.append("  %s: %d" % (bucket, count))
    if summary["by_member"]:
        lines.append("")
        lines.append("Open cards per member:")
        lines.append("%-20s %5s %7s %6s %8s"
                     % ("member", "open", "overdue",
                        "errors", "warnings"))
        for entry in summary["by_member"]:
            lines.append("%-20s %5d %7d %6d %8d"
                         % (entry["member"][:20],
                            entry["open"], entry["overdue"],
                            entry["errors"],
                            entry["warnings"]))
    lines.append("")
    lines.append("Per-card health table (riskiest first):")
    lines.append("%-12s %-28s %-9s %-14s %-16s %6s %8s "
                 "%5s %-6s"
                 % ("card", "title", "state", "list",
                    "members", "errors", "warnings",
                    "score", "risk"))
    for entry in summary["per_card"]:
        lines.append(
            "%-12s %-28s %-9s %-14s %-16s %6d %8d %5d %-6s"
            % (entry["card"], entry["title"][:28],
               entry["state"], entry["list"][:14],
               entry["members"][:16], entry["errors"],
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
                             % (item.card, item.message))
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
        "tool": "trello-board-doctor",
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
    writer.writerow(["card", "code", "severity", "message"])
    for item in findings:
        writer.writerow([item.card, item.code,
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
        prog="trello-board-doctor",
        description="Audit a Trello board CSV export "
                    "for overdue, stale, unowned, and "
                    "duplicate cards, and list and "
                    "checklist contradictions.")
    parser.add_argument("csv_file",
                        help="Trello board CSV to audit, "
                        "or - to read from stdin")
    parser.add_argument(
        "--stale-days", type=int,
        default=DEFAULT_STALE_DAYS,
        help="an open card with no activity for at "
        "least this many days is stale (default: 30)")
    parser.add_argument(
        "--as-of", default=None,
        help="date to compare created, last activity, "
        "and due dates against, for example 2026-12-25 "
        "(default: now)")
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
                        version="trello-board-doctor "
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
        cards, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(cards, as_of, opts))
    summary = summarize(cards, findings, as_of, opts)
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
