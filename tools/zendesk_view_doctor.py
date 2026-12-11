"""Zendesk views audit CLI.

Reads a Zendesk views CSV export (one row per view: view
id, view title, view type shared or personal, active flag,
owner, groups with access, conditions, conditions match,
columns, sort field, ticket count, last used date, created
date, updated date) and audits it for the view sprawl that
quietly breaks support queues: views returning zero
tickets, views not used in 6 months, duplicate and
near-duplicate views (same normalized condition set
ignoring case and order), views referencing a deleted
group or field (via optional --groups-file and
--fields-file), views with impossible conditions (two
values of the same field under Meet ALL), shared views
visible to no group, personal views owned by a departed
agent (via optional --departed-agents), views returning
more than a usable queue size of tickets, and views with
no sort field or sorted by updated time instead of SLA,
plus bad data such as malformed rows, invalid dates and
counts, and duplicate view ids.

Zendesk says more than 80,000 companies use it, and
BuiltWith counts 284,793 live websites running Zendesk,
so the audience is large. Audit guides tell admins to
review views quarterly and delete views inactive for 6
plus months, and configuration audit checklists flag
unused views, overlapping views, views used by zero
agents, and views returning thousands of tickets.
Zendesk caps shared views at 100 and personal views at
10, so sprawl is a real constraint, and the views list
inside the paid Admin Center has no audit view, so the
documented method is a manual review of the list, and
config hygiene lives in paid tools, so no free offline
CLI audits a views export for dead, duplicate,
impossible, and oversized views.

Conditions format: the conditions column holds
semicolon-separated field=value pairs, for example
"status=open;group=Support". The conditions_match
column holds "all" (Meet all of the following
conditions, the default when the column is missing or
empty) or "any" (Meet any of the following conditions).
Under "all", one field with two different values is
impossible, because no ticket can hold both values at
once. Under "any" the same pair is fine, since only one
of them needs to match. A repeated identical condition,
such as "status=open;status=open", is a redundant
condition warning.

Groups format: the groups column holds semicolon-separated
group names, for example "Support;Billing". A shared
view with an empty groups column is visible to no group.
Columns format: the columns column holds
semicolon-separated column names, for example
"id;subject;requester;priority". It is recorded but not
audited, because Zendesk lets a view show any columns.

Reference files: three optional plain text files, one
name per line, blank lines and lines starting with #
skipped. --groups-file lists the groups that currently
exist, so a view naming a group that is not in the file
references a deleted group. --fields-file lists the
fields that currently exist, so a condition naming a
field that is not in the file and is not a built-in
Zendesk field references a deleted field.
--departed-agents lists agents who have left, so a
personal view owned by one of them is orphaned. Without
a reference file its checks are skipped, not failed.

Each problem is a finding with a view id (or row number
when the id is missing), a check name, a severity (error
or warning), and a message. Errors are dead, duplicated,
impossible, misconfigured, or badly recorded views;
warnings are patterns worth investigating. --check exits
1 when any error is found, and --strict also fails on
warnings.

A bad row is reported as a finding and the row is still
audited on the fields that did parse, so one bad row
never crashes the run. Inactive views (active flag
false) skip the zero-ticket, idle, never-used, and
oversized checks, because they are switched off on
purpose; every other check still applies to them.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 zendesk_view_doctor.py examples/sample.csv --groups-file examples/groups.txt --fields-file examples/fields.txt --departed-agents examples/departed-agents.txt
    python3 zendesk_view_doctor.py views.csv --json --check
    python3 zendesk_view_doctor.py views.csv --as-of 2026-12-06 --idle-days 180 --max-tickets 1000
    cat views.csv | python3 zendesk_view_doctor.py -
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_IDLE_DAYS = 180
DEFAULT_MAX_TICKETS = 1000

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

TRUE_VALUES = ("true", "yes", "1", "active")
FALSE_VALUES = ("false", "no", "0", "inactive")

# Zendesk view types. A shared view is visible to groups;
# a personal view belongs to one agent.
VIEW_TYPES = (
    "shared",
    "personal",
)

# Built-in Zendesk ticket fields. These are never flagged
# as deleted fields, because they exist in every Zendesk
# account whether or not they appear in --fields-file.
# Only condition fields outside this set are checked
# against the file.
BUILTIN_FIELDS = (
    "status",
    "priority",
    "type",
    "group",
    "assignee",
    "requester",
    "organization",
    "created",
    "updated",
    "solved",
    "tags",
    "subject",
    "brand",
    "channel",
    "form",
    "via",
    "satisfaction",
    "due_date",
    "first_reply_time",
    "next_sla_breach",
    "agent",
    "submitter",
    "id",
    "ticket_id",
    "comment",
    "description",
)

# Sort fields that sort by updated time. A view sorted
# this way shows the most recently touched tickets first,
# not the tickets closest to an SLA breach.
UPDATED_SORT_FIELDS = (
    "updated",
    "updated at",
    "last updated",
    "last updated at",
)


class Finding:
    """One audit finding for one view.

    view is the view id (or row number when the id is
    missing); check is the check name, for example
    "zero-tickets".
    """

    def __init__(self, view, check, severity, message,
                 line=None):
        self.view = view
        self.check = check
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"view": self.view, "check": self.check,
                "severity": self.severity,
                "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.check, self.view,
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


def parse_flag(text, default):
    """Parse a true/false flag, returning (value, is_valid).

    Accepts true, false, yes, no, 1, 0, active, and inactive,
    case-insensitive. An empty field returns the default.
    """
    if text is None:
        return default, True
    lowered = text.strip().lower()
    if not lowered:
        return default, True
    if lowered in TRUE_VALUES:
        return True, True
    if lowered in FALSE_VALUES:
        return False, True
    return default, False


def parse_semicolon_list(text):
    """Split a semicolon-separated field into a list of items.

    Empty entries are dropped, and each item is stripped.
    """
    if text is None:
        return []
    return [item.strip() for item in text.split(";")
            if item.strip()]


def parse_conditions(text):
    """Parse a conditions field into a list of (field, value).

    Conditions are semicolon-separated field=value pairs, for
    example "status=open;group=Support". Field names are
    lowercased; values keep their case for display. Returns
    (conditions, error), where error is None on success and a
    message string when a part has no equals sign or an empty
    field or value.
    """
    if text is None:
        return [], None
    text = text.strip()
    if not text:
        return [], None
    conditions = []
    for part in text.split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            return [], ("condition %r has no '=' sign, so the "
                        "conditions could not be parsed" % part)
        field, value = part.split("=", 1)
        field = field.strip().lower()
        value = value.strip()
        if not field:
            return [], ("condition %r has no field name, so the "
                        "conditions could not be parsed" % part)
        if not value:
            return [], ("condition %r has no value, so the "
                        "conditions could not be parsed" % part)
        conditions.append((field, value))
    return conditions, None


def normalize_condition_set(conditions):
    """Normalize a condition list for duplicate comparison.

    Returns a sorted tuple of (lowercased field, lowercased
    value) pairs, so the same conditions in a different order
    or case still match. A repeated identical condition is
    kept twice, so a view with a redundant condition does
    not look identical to the same view without it.
    """
    return tuple(sorted((field.lower(), value.lower())
                        for field, value in conditions))


def normalize_sort_field(text):
    """Normalize a sort field for comparison.

    Lowercases, turns underscores into spaces, and
    collapses runs of spaces, so "updated_at", "Updated
    At", and "updated at" all normalize to "updated at".
    """
    if text is None:
        return ""
    cleaned = []
    previous_was_space = True
    for char in text.strip().lower().replace("_", " "):
        if char.isspace():
            if not previous_was_space:
                cleaned.append(" ")
                previous_was_space = True
        else:
            cleaned.append(char)
            previous_was_space = False
    return "".join(cleaned).strip()


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def load_names(path):
    """Load a plain list file into a set of lowercased names.

    One name per line, blank lines and lines starting with
    # are skipped.
    """
    try:
        with open(path, encoding="utf-8-sig") as handle:
            lines = handle.read().splitlines()
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    names = set()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        names.add(stripped.lower())
    return names


def parse_csv_text(text, as_of):
    """Parse CSV text and return (views, findings)."""
    import io
    reader = csv.reader(io.StringIO(text))
    return _parse_reader(reader, "<text>", as_of)


def parse_csv(path, as_of):
    """Parse a Zendesk views CSV export.

    Returns (views, findings). Each view is a dict with
    the id, title, type, active flag, owner, groups,
    conditions, conditions match, columns, sort field,
    ticket count, and last used, created, and updated
    dates. Rows with the wrong number of fields, or with
    no title, are reported and skipped, never a crash. A
    UTF-8 BOM header is handled. Extra columns are
    ignored. The path "-" reads from stdin.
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
    """Parse rows from a csv reader into views and findings."""
    findings = []
    views = []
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
    id_column = find_column(header, ("view_id", "view", "id"))
    if id_column is None:
        raise ValueError(
            "%s has no view_id column (header is: %s)"
            % (source, ", ".join(header)))
    title_column = find_column(header, ("view_title", "title",
                                        "name"))
    type_column = find_column(header, ("view_type", "type",
                                       "kind"))
    active_column = find_column(header, ("active", "is_active",
                                         "enabled"))
    owner_column = find_column(header, ("owner", "created_by",
                                        "author"))
    groups_column = find_column(
        header, ("groups", "group_access",
                 "visible_to_groups", "group"))
    conditions_column = find_column(header, ("conditions",
                                             "condition"))
    match_column = find_column(
        header, ("conditions_match", "match", "qualifier",
                 "match_type"))
    columns_column = find_column(header, ("columns", "column",
                                          "display_columns"))
    sort_column = find_column(header, ("sort_field", "sort",
                                       "sort_by", "order_by"))
    count_column = find_column(
        header, ("ticket_count", "tickets", "ticket_total",
                 "count"))
    last_used_column = find_column(
        header, ("last_used_at", "last_used",
                 "last_used_date"))
    created_column = find_column(
        header, ("created_at", "created", "created_date"))
    updated_column = find_column(
        header, ("updated_at", "updated", "updated_date"))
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
        view_id = cells[id_column] or "row %d" % line_number
        title = cells[title_column] if title_column else ""
        if not title:
            findings.append(Finding(
                view_id, "empty-title", "error",
                "row has no view title, so the row was skipped",
                line=line_number))
            continue
        if cells[id_column] and cells[id_column] in seen_ids:
            findings.append(Finding(
                view_id, "duplicate-view-id", "error",
                "view id appears more than once in the "
                "export, so the view was exported twice",
                line=line_number))
        elif cells[id_column]:
            seen_ids.add(cells[id_column])
        view_type = (cells[type_column].lower()
                     if type_column else "")
        if view_type not in VIEW_TYPES:
            findings.append(Finding(
                view_id, "invalid-view-type", "error",
                "view type %r is not one of %s, so the "
                "type checks were skipped"
                % (cells[type_column] if type_column else "",
                   ", ".join(VIEW_TYPES)), line=line_number))
        active = True
        if active_column is not None:
            active, valid = parse_flag(cells[active_column], True)
            if not valid:
                findings.append(Finding(
                    view_id, "invalid-flag", "error",
                    "active flag %r is not true, false, yes, "
                    "no, 1, 0, active, or inactive, so the "
                    "view was treated as active"
                    % cells[active_column], line=line_number))
        conditions, conditions_error = parse_conditions(
            cells[conditions_column] if conditions_column else "")
        if conditions_error is not None:
            findings.append(Finding(
                view_id, "invalid-conditions", "error",
                conditions_error, line=line_number))
        conditions_match = "all"
        if match_column is not None:
            raw_match = cells[match_column].strip().lower()
            if not raw_match:
                conditions_match = "all"
            elif raw_match in ("all", "any"):
                conditions_match = raw_match
            else:
                findings.append(Finding(
                    view_id, "invalid-conditions-match", "error",
                    "conditions match %r is not all or any, "
                    "so the view was treated as all"
                    % cells[match_column], line=line_number))
        ticket_count = None
        if count_column is not None:
            ticket_count, valid = parse_count(
                cells[count_column])
            if not valid:
                findings.append(Finding(
                    view_id, "invalid-count", "error",
                    "ticket_count %r is not a valid "
                    "non-negative whole number"
                    % cells[count_column],
                    line=line_number))
        record = {"id": view_id,
                  "title": title,
                  "type": view_type,
                  "active": active,
                  "owner": (cells[owner_column]
                            if owner_column else ""),
                  "groups": parse_semicolon_list(
                      cells[groups_column]
                      if groups_column else ""),
                  "conditions": conditions,
                  "conditions_valid":
                      conditions_error is None,
                  "conditions_match": conditions_match,
                  "columns": parse_semicolon_list(
                      cells[columns_column]
                      if columns_column else ""),
                  "sort_field": (cells[sort_column]
                                 if sort_column else ""),
                  "ticket_count": ticket_count,
                  "last_used_at": None,
                  "created_at": None,
                  "updated_at": None,
                  "has_last_used_column":
                      last_used_column is not None,
                  "line": line_number}
        for column, key, label in (
                (last_used_column, "last_used_at",
                 "last_used_at"),
                (created_column, "created_at", "created_at"),
                (updated_column, "updated_at", "updated_at")):
            if column is None:
                continue
            raw = cells[column]
            if not raw:
                continue
            parsed = parse_timestamp(raw)
            if parsed is None:
                findings.append(Finding(
                    view_id, "invalid-timestamp", "error",
                    "%s %r is not a readable date"
                    % (label, raw), line=line_number))
            else:
                record[key] = parsed
                if parsed > as_of:
                    findings.append(Finding(
                        view_id, "future-timestamp", "error",
                        "%s %s is after the as-of date %s"
                        % (label,
                           parsed.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M")),
                        line=line_number))
        views.append(record)
    return views, findings


def is_idle(view, as_of, idle_days):
    """Return True when an active view was last used too long ago.

    True when the view has a last used date more than
    --idle-days before the as-of date. A last used date
    exactly --idle-days ago passes. Inactive views never
    count as idle. A view with no last used date is not
    idle here; it gets the never-used warning instead.
    """
    if not view["active"]:
        return False
    if view["last_used_at"] is None:
        return False
    return (as_of - view["last_used_at"]).days > idle_days


def is_zero_tickets(view):
    """Return True when an active view returns zero tickets.

    Inactive views never count, because they are switched
    off on purpose. A view with no recorded ticket count
    is skipped, because the count is unknown, not zero.
    """
    if not view["active"]:
        return False
    return view["ticket_count"] == 0


def is_oversized(view, max_tickets):
    """Return True when an active view returns too many tickets.

    True when the ticket count is strictly above
    --max-tickets. A count exactly at the limit passes.
    Inactive views never count, and a view with no
    recorded ticket count is skipped.
    """
    if not view["active"]:
        return False
    if view["ticket_count"] is None:
        return False
    return view["ticket_count"] > max_tickets


def audit(views, as_of, idle_days=DEFAULT_IDLE_DAYS,
          max_tickets=DEFAULT_MAX_TICKETS, groups=None,
          fields=None, departed=None):
    """Audit parsed views and return a list of findings.

    groups, fields, and departed are sets of lowercased
    names, or None when the matching reference file was
    not supplied, in which case those checks are skipped.
    groups lists the groups that currently exist, fields
    lists the fields that currently exist, and departed
    lists the agents who have left.
    """
    findings = []
    for view in views:
        view_id = view["id"]
        if is_zero_tickets(view):
            findings.append(Finding(
                view_id, "zero-tickets", "error",
                "view returns 0 tickets, so it shows an "
                "empty queue", line=view["line"]))
        if view["active"] and view["has_last_used_column"] \
                and view["last_used_at"] is None:
            findings.append(Finding(
                view_id, "never-used", "warning",
                "view has no last used date, so it may "
                "never have been opened", line=view["line"]))
        elif is_idle(view, as_of, idle_days):
            findings.append(Finding(
                view_id, "idle-view", "warning",
                "view was last used %s, more than %d days "
                "before the audit date"
                % (view["last_used_at"].strftime("%Y-%m-%d"),
                   idle_days), line=view["line"]))
        if view["type"] == "shared" and not view["groups"]:
            findings.append(Finding(
                view_id, "shared-no-group", "error",
                "shared view is visible to no group, so no "
                "agent can see it", line=view["line"]))
        if view["type"] == "personal" and departed is not None \
                and view["owner"] \
                and view["owner"].strip().lower() in departed:
            findings.append(Finding(
                view_id, "departed-owner", "error",
                "personal view is owned by %r, who has left, "
                "so nobody maintains it"
                % view["owner"], line=view["line"]))
        if groups is not None:
            for group in view["groups"]:
                if group.lower() not in groups:
                    findings.append(Finding(
                        view_id, "deleted-group", "error",
                        "view gives access to group %r, which "
                        "is not in the groups file, so the "
                        "group no longer exists"
                        % group, line=view["line"]))
        if view["conditions_valid"]:
            if view["conditions_match"] == "all":
                values_by_field = {}
                for field, value in view["conditions"]:
                    values_by_field.setdefault(field,
                                               set()).add(value)
                for field in sorted(values_by_field):
                    values = values_by_field[field]
                    if len(values) > 1:
                        findings.append(Finding(
                            view_id, "impossible-conditions",
                            "error",
                            "field %r has two values under Meet "
                            "ALL (%s), so no ticket can ever "
                            "match this view"
                            % (field,
                               ", ".join(sorted(values))),
                            line=view["line"]))
            seen_pairs = set()
            for field, value in view["conditions"]:
                pair = (field, value.lower())
                if pair in seen_pairs:
                    findings.append(Finding(
                        view_id, "redundant-condition",
                        "warning",
                        "condition %s=%s is repeated, so one "
                        "copy does nothing"
                        % (field, value), line=view["line"]))
                seen_pairs.add(pair)
            if fields is not None:
                missing_fields = []
                for field, _value in view["conditions"]:
                    if field in BUILTIN_FIELDS:
                        continue
                    if field not in fields \
                            and field not in missing_fields:
                        missing_fields.append(field)
                for field in missing_fields:
                    findings.append(Finding(
                        view_id, "deleted-field", "error",
                        "view conditions reference field %r, "
                        "which is not in the fields file, "
                        "so the field no longer exists"
                        % field, line=view["line"]))
            if groups is not None:
                missing_groups = []
                for field, value in view["conditions"]:
                    if field == "group" \
                            and value.lower() not in groups \
                            and value.lower() not in [
                                item.lower()
                                for item in missing_groups]:
                        missing_groups.append(value)
                for value in missing_groups:
                    findings.append(Finding(
                        view_id, "deleted-group", "error",
                        "view conditions reference group %r, "
                        "which is not in the groups file, "
                        "so the group no longer exists"
                        % value, line=view["line"]))
        if is_oversized(view, max_tickets):
            findings.append(Finding(
                view_id, "oversized-view", "warning",
                "view returns %d tickets, more than the "
                "usable queue size of %d, so agents cannot "
                "work through it"
                % (view["ticket_count"], max_tickets),
                line=view["line"]))
        if not view["sort_field"]:
            findings.append(Finding(
                view_id, "no-sort-field", "warning",
                "view has no sort field, so tickets appear "
                "in no useful order", line=view["line"]))
        elif normalize_sort_field(view["sort_field"]) \
                in UPDATED_SORT_FIELDS:
            findings.append(Finding(
                view_id, "sort-by-updated", "warning",
                "view is sorted by %r, so the most recently "
                "touched tickets come first instead of the "
                "tickets closest to an SLA breach"
                % view["sort_field"], line=view["line"]))
    by_conditions = {}
    for view in views:
        if not view["conditions_valid"]:
            continue
        key = normalize_condition_set(view["conditions"])
        by_conditions.setdefault(key, []).append(view)
    for key in sorted(by_conditions):
        group = by_conditions[key]
        if len(group) < 2:
            continue
        seen_signatures = {}
        for view in group:
            signature = (view["conditions_match"],
                         normalize_sort_field(view["sort_field"]))
            if signature in seen_signatures:
                findings.append(Finding(
                    view["id"], "duplicate-view", "error",
                    "view has the same conditions, match, and "
                    "sort field as view %s, so the two views "
                    "show the same queue"
                    % seen_signatures[signature],
                    line=view["line"]))
            else:
                if seen_signatures:
                    findings.append(Finding(
                        view["id"], "near-duplicate-view",
                        "warning",
                        "view has the same conditions as view "
                        "%s but a different sort field or "
                        "match, so the two views overlap"
                        % group[0]["id"], line=view["line"]))
                seen_signatures[signature] = view["id"]
    return findings


def risk_level(score):
    """Return the risk level for a per-view risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def summarize(views, findings, as_of):
    """Return the summary counts for views and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    shared = sum(1 for view in views if view["type"] == "shared")
    personal = sum(1 for view in views
                   if view["type"] == "personal")
    active = sum(1 for view in views if view["active"])
    known_counts = [view["ticket_count"] for view in views
                    if view["ticket_count"] is not None]
    total_tickets = sum(known_counts)
    average = (total_tickets / len(known_counts)
               if known_counts else None)
    largest = None
    for view in views:
        if view["ticket_count"] is None:
            continue
        if largest is None \
                or view["ticket_count"] \
                > largest["ticket_count"]:
            largest = {"view": view["id"],
                       "title": view["title"],
                       "ticket_count": view["ticket_count"]}
    per_view = []
    for view in views:
        view_errors = sum(
            1 for item in findings
            if item.line == view["line"]
            and item.severity == "error")
        view_warnings = sum(
            1 for item in findings
            if item.line == view["line"]
            and item.severity == "warning")
        score = 10 * view_errors + 3 * view_warnings
        if view["last_used_at"] is not None:
            last_used = view["last_used_at"].strftime("%Y-%m-%d")
        elif view["has_last_used_column"]:
            last_used = "never"
        else:
            last_used = "n/a"
        per_view.append({
            "view": view["id"],
            "title": view["title"],
            "type": view["type"] or "(unknown)",
            "status": "active" if view["active"] else "inactive",
            "tickets": view["ticket_count"],
            "last_used": last_used,
            "errors": view_errors,
            "warnings": view_warnings,
            "score": score,
            "risk": risk_level(score),
        })
    per_view.sort(key=lambda entry: (
        -entry["score"], entry["view"]))
    return {"views": len(views),
            "shared": shared,
            "personal": personal,
            "active": active,
            "inactive": len(views) - active,
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "zero_tickets": sum(
                1 for item in findings
                if item.check == "zero-tickets"),
            "idle": sum(
                1 for item in findings
                if item.check == "idle-view"),
            "never_used": sum(
                1 for item in findings
                if item.check == "never-used"),
            "duplicates": sum(
                1 for item in findings
                if item.check == "duplicate-view"),
            "near_duplicates": sum(
                1 for item in findings
                if item.check == "near-duplicate-view"),
            "deleted_groups": sum(
                1 for item in findings
                if item.check == "deleted-group"),
            "deleted_fields": sum(
                1 for item in findings
                if item.check == "deleted-field"),
            "impossible_conditions": sum(
                1 for item in findings
                if item.check == "impossible-conditions"),
            "redundant_conditions": sum(
                1 for item in findings
                if item.check == "redundant-condition"),
            "shared_no_group": sum(
                1 for item in findings
                if item.check == "shared-no-group"),
            "departed_owner": sum(
                1 for item in findings
                if item.check == "departed-owner"),
            "oversized": sum(
                1 for item in findings
                if item.check == "oversized-view"),
            "no_sort": sum(
                1 for item in findings
                if item.check == "no-sort-field"),
            "sort_by_updated": sum(
                1 for item in findings
                if item.check == "sort-by-updated"),
            "total_tickets": total_tickets,
            "average_tickets": (round(average, 1)
                                if average is not None else None),
            "largest_view": largest,
            "per_view": per_view}


def render_text(views, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Views: %(views)d, shared: %(shared)d, "
                 "personal: %(personal)d, active: %(active)d, "
                 "inactive: %(inactive)d, findings: "
                 "%(findings)d, errors: %(errors)d, warnings: "
                 "%(warnings)d" % summary)
    lines.append("Zero tickets: %(zero_tickets)d, idle: "
                 "%(idle)d, never used: %(never_used)d, "
                 "duplicates: %(duplicates)d, near duplicates: "
                 "%(near_duplicates)d, deleted groups: "
                 "%(deleted_groups)d, deleted fields: "
                 "%(deleted_fields)d, impossible conditions: "
                 "%(impossible_conditions)d, redundant "
                 "conditions: %(redundant_conditions)d, shared "
                 "with no group: %(shared_no_group)d, departed "
                 "owner: %(departed_owner)d, oversized: "
                 "%(oversized)d, no sort field: %(no_sort)d, "
                 "sorted by updated: %(sort_by_updated)d"
                 % summary)
    lines.append("")
    lines.append("Per-view health table (riskiest first):")
    lines.append("%-8s %-24s %-9s %-8s %7s %-10s %6s %8s %5s %-6s"
                 % ("view", "title", "type", "status", "tickets",
                    "last used", "errors", "warnings", "score",
                    "risk"))
    for entry in summary["per_view"]:
        tickets_text = (str(entry["tickets"])
                        if entry["tickets"] is not None else "-")
        lines.append("%-8s %-24s %-9s %-8s %7s %-10s %6d %8d %5d "
                     "%-6s"
                     % (entry["view"], entry["title"][:24],
                        entry["type"], entry["status"],
                        tickets_text, entry["last_used"],
                        entry["errors"], entry["warnings"],
                        entry["score"], entry["risk"]))
    lines.append("")
    lines.append("Ticket summary:")
    lines.append("Total tickets across views: %d"
                 % summary["total_tickets"])
    if summary["average_tickets"] is not None:
        lines.append("Average tickets per view: %.1f"
                     % summary["average_tickets"])
    else:
        lines.append("Average tickets per view: n/a")
    largest = summary["largest_view"]
    if largest is not None:
        lines.append("Largest view: %(view)s (%(title)s) with "
                     "%(ticket_count)d tickets" % largest)
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All views clean.")
    return "\n".join(lines) + "\n"


def render_json(views, findings, summary):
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
        prog="zendesk-view-doctor",
        description="Audit a Zendesk views CSV export for "
                    "dead, duplicate, impossible, and oversized "
                    "views.")
    parser.add_argument("csv_file",
                        help="Zendesk views CSV to audit, "
                        "or - to read from stdin")
    parser.add_argument("--idle-days", type=int,
                        default=DEFAULT_IDLE_DAYS,
                        help="a view last used more than this "
                        "many days ago is idle "
                        "(default: 180)")
    parser.add_argument("--max-tickets", type=int,
                        default=DEFAULT_MAX_TICKETS,
                        help="a view returning more tickets "
                        "than this is oversized "
                        "(default: 1000)")
    parser.add_argument("--groups-file", default=None,
                        help="text file listing the groups that "
                        "currently exist, one per line")
    parser.add_argument("--fields-file", default=None,
                        help="text file listing the fields that "
                        "currently exist, one per line")
    parser.add_argument("--departed-agents", default=None,
                        help="text file listing agents who have "
                        "left, one per line")
    parser.add_argument("--as-of", default=None,
                        help="date to compare last used dates "
                        "against, for example 2026-12-06 "
                        "(default: now)")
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
    if args.idle_days < 0:
        print("error: --idle-days must be at least 0",
              file=sys.stderr)
        return 2
    if args.max_tickets < 0:
        print("error: --max-tickets must be at least 0",
              file=sys.stderr)
        return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    groups = None
    fields = None
    departed = None
    try:
        if args.groups_file is not None:
            groups = load_names(args.groups_file)
        if args.fields_file is not None:
            fields = load_names(args.fields_file)
        if args.departed_agents is not None:
            departed = load_names(args.departed_agents)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    try:
        views, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(views, as_of,
                          idle_days=args.idle_days,
                          max_tickets=args.max_tickets,
                          groups=groups, fields=fields,
                          departed=departed))
    summary = summarize(views, findings, as_of)
    if args.json:
        report = render_json(views, findings, summary)
    else:
        report = render_text(views, findings, summary)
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
