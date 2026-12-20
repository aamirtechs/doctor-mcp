"""Zendesk groups audit CLI.

Reads a Zendesk groups CSV export (one row per group: group
id, group name, description, agent count, active agent
count, open ticket count, default group flag, private
flag, agents list, last ticket date, created date,
updated date) and audits it for the group sprawl that
quietly breaks support routing: groups with zero agents,
groups with agents but zero active agents, groups with
no tickets in 90 days, groups with exactly one active
agent (a single point of failure), duplicate group names
ignoring case and separators, groups with no
description, no group marked as the default group,
agents in no group at all (via an optional --agents-file),
agents in more than 5 groups, groups not updated in 365
days, plus bad data such as malformed rows, invalid
dates and counts, and duplicate group ids.

Zendesk says more than 80,000 companies use it, and
BuiltWith counts 284,793 live websites running Zendesk,
so the audience is large. Audit guides tell admins to
review groups quarterly and delete groups with no
agents or no tickets, and configuration audit checklists
flag unused groups, overlapping groups, groups with a
single agent, and groups with no default. Zendesk caps
groups at 2,000, so sprawl is a real constraint, and the
groups list inside the paid Admin Center has no audit
view, so the documented method is a manual review of
the list, and config hygiene lives in paid tools such
as Salto and Configly, so no free offline CLI audits a
groups export for dead, idle, duplicated, and
single-agent groups.

Agents format: the agents column holds semicolon-separated
agent names, for example "Maya Chen;Omar Haddad". The
agents file (--agents-file) lists the agents that
currently exist, one name per line, blank lines and
lines starting with # skipped. Without it the
agent-in-no-group, agent-in-many-groups, and
unknown-agent checks are skipped, not failed.

Each problem is a finding with a group id (or row number
when the id is missing), a check name, a severity (error
or warning), and a message. Errors are dead, duplicated,
misconfigured, or badly recorded groups; warnings are
patterns worth investigating. --check exits 1 when any
error is found, and --strict also fails on warnings.

A bad row is reported as a finding and the row is still
audited on the fields that did parse, so one bad row
never crashes the run.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 zendesk_group_doctor.py examples/sample.csv --agents-file examples/agents.txt
    python3 zendesk_group_doctor.py groups.csv --json --check
    python3 zendesk_group_doctor.py groups.csv --as-of 2026-12-06 --idle-days 90 --stale-days 365 --max-groups 5
    cat groups.csv | python3 zendesk_group_doctor.py -
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_IDLE_DAYS = 90
DEFAULT_STALE_DAYS = 365
DEFAULT_MAX_GROUPS = 5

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


class Finding:
    """One audit finding for one group.

    group is the group id (or row number when the id is
    missing, or "groups" or "agents" for the two
    export-wide checks); check is the check name, for
    example "zero-agents".
    """

    def __init__(self, group, check, severity, message,
                 line=None):
        self.group = group
        self.check = check
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"group": self.group, "check": self.check,
                "severity": self.severity,
                "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.check, self.group,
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


def normalize_group_name(text):
    """Normalize a group name for duplicate comparison.

    Lowercases and drops every character that is not a
    letter or digit, so "Support Team", "support-team",
    "SUPPORT_TEAM", and "Support.Team" all normalize to
    "supportteam". A name that normalizes to nothing (for
    example "---") is returned as-is lowercased, so two
    such names are still compared.
    """
    if text is None:
        return ""
    cleaned = "".join(char for char in text.strip().lower()
                      if char.isalnum())
    if cleaned:
        return cleaned
    return text.strip().lower()


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def load_names(path):
    """Load a plain list file into a dict of names.

    One name per line, blank lines and lines starting with
    # are skipped. Keys are lowercased for case-insensitive
    matching; values keep the name as written, for display.
    """
    try:
        with open(path, encoding="utf-8-sig") as handle:
            lines = handle.read().splitlines()
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    names = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        names.setdefault(stripped.lower(), stripped)
    return names


def parse_csv_text(text, as_of):
    """Parse CSV text and return (groups, findings)."""
    import io
    reader = csv.reader(io.StringIO(text))
    return _parse_reader(reader, "<text>", as_of)


def parse_csv(path, as_of):
    """Parse a Zendesk groups CSV export.

    Returns (groups, findings). Each group is a dict with
    the id, name, description, agent count, active agent
    count, open ticket count, default group flag, private
    flag, agents list, and last ticket, created, and
    updated dates. Rows with the wrong number of fields,
    or with no name, are reported and skipped, never a
    crash. A UTF-8 BOM header is handled. Extra columns
    are ignored. The path "-" reads from stdin.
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
    """Parse rows from a csv reader into groups and findings."""
    findings = []
    groups = []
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
    id_column = find_column(header, ("group_id", "group", "id"))
    if id_column is None:
        raise ValueError(
            "%s has no group_id column (header is: %s)"
            % (source, ", ".join(header)))
    name_column = find_column(header, ("group_name", "name",
                                       "title"))
    description_column = find_column(header, ("description",
                                              "desc"))
    agent_count_column = find_column(
        header, ("agent_count", "agents_count", "agent_total"))
    active_count_column = find_column(
        header, ("active_agent_count", "active_agents"))
    ticket_count_column = find_column(
        header, ("open_ticket_count", "open_tickets", "tickets",
                 "ticket_count"))
    default_column = find_column(
        header, ("default_group", "is_default", "default"))
    private_column = find_column(header, ("private",
                                          "is_private"))
    agents_column = find_column(
        header, ("agents", "agent_list", "members",
                 "agent_names"))
    last_ticket_column = find_column(
        header, ("last_ticket_date", "last_ticket",
                 "last_ticket_at"))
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
        group_id = cells[id_column] or "row %d" % line_number
        name = cells[name_column] if name_column else ""
        if not name:
            findings.append(Finding(
                group_id, "empty-name", "error",
                "row has no group name, so the row was skipped",
                line=line_number))
            continue
        if cells[id_column] and cells[id_column] in seen_ids:
            findings.append(Finding(
                group_id, "duplicate-group-id", "error",
                "group id appears more than once in the "
                "export, so the group was exported twice",
                line=line_number))
        elif cells[id_column]:
            seen_ids.add(cells[id_column])
        default_group = False
        if default_column is not None:
            default_group, valid = parse_flag(
                cells[default_column], False)
            if not valid:
                findings.append(Finding(
                    group_id, "invalid-flag", "error",
                    "default_group flag %r is not true, false, "
                    "yes, no, 1, 0, active, or inactive, so "
                    "the group was treated as not the default "
                    "group" % cells[default_column],
                    line=line_number))
        private = False
        if private_column is not None:
            private, valid = parse_flag(cells[private_column],
                                        False)
            if not valid:
                findings.append(Finding(
                    group_id, "invalid-flag", "error",
                    "private flag %r is not true, false, yes, "
                    "no, 1, 0, active, or inactive, so the "
                    "group was treated as not private"
                    % cells[private_column], line=line_number))
        agent_count = None
        if agent_count_column is not None:
            agent_count, valid = parse_count(
                cells[agent_count_column])
            if not valid:
                findings.append(Finding(
                    group_id, "invalid-count", "error",
                    "agent_count %r is not a valid "
                    "non-negative whole number"
                    % cells[agent_count_column],
                    line=line_number))
        active_agent_count = None
        if active_count_column is not None:
            active_agent_count, valid = parse_count(
                cells[active_count_column])
            if not valid:
                findings.append(Finding(
                    group_id, "invalid-count", "error",
                    "active_agent_count %r is not a valid "
                    "non-negative whole number"
                    % cells[active_count_column],
                    line=line_number))
        open_ticket_count = None
        if ticket_count_column is not None:
            open_ticket_count, valid = parse_count(
                cells[ticket_count_column])
            if not valid:
                findings.append(Finding(
                    group_id, "invalid-count", "error",
                    "open_ticket_count %r is not a valid "
                    "non-negative whole number"
                    % cells[ticket_count_column],
                    line=line_number))
        record = {"id": group_id,
                  "name": name,
                  "description": (cells[description_column]
                                  if description_column else ""),
                  "agent_count": agent_count,
                  "active_agent_count": active_agent_count,
                  "open_ticket_count": open_ticket_count,
                  "default_group": default_group,
                  "private": private,
                  "agents": parse_semicolon_list(
                      cells[agents_column]
                      if agents_column else ""),
                  "last_ticket_date": None,
                  "created_at": None,
                  "updated_at": None,
                  "last_ticket_blank": False,
                  "has_last_ticket_column":
                      last_ticket_column is not None,
                  "has_default_column":
                      default_column is not None,
                  "has_agents_column":
                      agents_column is not None,
                  "line": line_number}
        for column, key, label in (
                (last_ticket_column, "last_ticket_date",
                 "last_ticket_date"),
                (created_column, "created_at", "created_at"),
                (updated_column, "updated_at", "updated_at")):
            if column is None:
                continue
            raw = cells[column]
            if not raw:
                if key == "last_ticket_date":
                    record["last_ticket_blank"] = True
                continue
            parsed = parse_timestamp(raw)
            if parsed is None:
                findings.append(Finding(
                    group_id, "invalid-timestamp", "error",
                    "%s %r is not a readable date"
                    % (label, raw), line=line_number))
            else:
                record[key] = parsed
                if parsed > as_of:
                    findings.append(Finding(
                        group_id, "future-timestamp", "error",
                        "%s %s is after the as-of date %s"
                        % (label,
                           parsed.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M")),
                        line=line_number))
        groups.append(record)
    return groups, findings


def is_idle(group, as_of, idle_days):
    """Return True when a group had no tickets too long ago.

    True when the group has a last ticket date more than
    --idle-days before the as-of date. A last ticket date
    exactly --idle-days ago passes. A group with no last
    ticket date is not idle here; it gets the
    never-ticketed warning instead.
    """
    if group["last_ticket_date"] is None:
        return False
    return (as_of - group["last_ticket_date"]).days > idle_days


def is_stale(group, as_of, stale_days):
    """Return True when a group was not updated too long ago.

    True when the group has an updated date more than
    --stale-days before the as-of date. An updated date
    exactly --stale-days ago passes. A group with no
    updated date is skipped.
    """
    if group["updated_at"] is None:
        return False
    return (as_of - group["updated_at"]).days > stale_days


def audit(groups, as_of, idle_days=DEFAULT_IDLE_DAYS,
          stale_days=DEFAULT_STALE_DAYS,
          max_groups=DEFAULT_MAX_GROUPS, agents=None):
    """Audit parsed groups and return a list of findings.

    agents is a dict of lowercased agent names to the names
    as written in --agents-file, or None when the file was
    not supplied, in which case the agent-in-no-group,
    agent-in-many-groups, and unknown-agent checks are
    skipped.
    """
    findings = []
    for group in groups:
        group_id = group["id"]
        if group["agent_count"] == 0:
            findings.append(Finding(
                group_id, "zero-agents", "error",
                "group has 0 agents, so no one can work its "
                "tickets", line=group["line"]))
        elif group["agent_count"] is not None \
                and group["agent_count"] > 0 \
                and group["active_agent_count"] == 0:
            findings.append(Finding(
                group_id, "no-active-agents", "error",
                "group has %d agents but 0 active agents, so "
                "no one can work its tickets"
                % group["agent_count"], line=group["line"]))
        if group["active_agent_count"] == 1:
            findings.append(Finding(
                group_id, "single-active-agent", "warning",
                "group has exactly 1 active agent, so that "
                "agent is a single point of failure",
                line=group["line"]))
        if group["has_last_ticket_column"] \
                and group["last_ticket_blank"] \
                and group["agent_count"] is not None \
                and group["agent_count"] > 0:
            findings.append(Finding(
                group_id, "never-ticketed", "warning",
                "group has no last ticket date, so it may "
                "never have received a ticket",
                line=group["line"]))
        elif is_idle(group, as_of, idle_days):
            findings.append(Finding(
                group_id, "idle-group", "warning",
                "group had its last ticket %s, more than %d "
                "days before the audit date"
                % (group["last_ticket_date"]
                   .strftime("%Y-%m-%d"), idle_days),
                line=group["line"]))
        if not group["description"]:
            findings.append(Finding(
                group_id, "no-description", "warning",
                "group has no description, so agents cannot "
                "tell what it is for", line=group["line"]))
        if is_stale(group, as_of, stale_days):
            findings.append(Finding(
                group_id, "stale-group", "warning",
                "group was last updated %s, more than %d days "
                "before the audit date"
                % (group["updated_at"].strftime("%Y-%m-%d"),
                   stale_days), line=group["line"]))
        if group["agents"] and group["agent_count"] is not None \
                and len(group["agents"]) != group["agent_count"]:
            findings.append(Finding(
                group_id, "agent-count-mismatch", "error",
                "agent_count is %d but the agents list has %d "
                "names, so the export disagrees with itself"
                % (group["agent_count"],
                   len(group["agents"])), line=group["line"]))
        if (group.get("has_agents_column", False)
                and group["agent_count"] is not None
                and group["agent_count"] > 0
                and not group["agents"]):
            findings.append(Finding(
                group_id, "no-agents-list", "warning",
                "group has %d agent(s) but the agents list is empty, "
                "so the export cannot say who the agents are"
                % group["agent_count"], line=group["line"]))
        if group["agent_count"] is not None \
                and group["active_agent_count"] is not None \
                and group["active_agent_count"] \
                > group["agent_count"]:
            findings.append(Finding(
                group_id, "active-agents-exceed-total", "error",
                "active_agent_count is %d but agent_count is "
                "only %d, so the counts cannot both be right"
                % (group["active_agent_count"],
                   group["agent_count"]), line=group["line"]))
        if agents is not None:
            seen_unknown = []
            for agent in group["agents"]:
                if agent.lower() not in agents \
                        and agent.lower() not in seen_unknown:
                    seen_unknown.append(agent.lower())
                    findings.append(Finding(
                        group_id, "unknown-agent", "error",
                        "agent %r is in this group but not in "
                        "the agents file, so the agent may no "
                        "longer exist" % agent,
                        line=group["line"]))
    by_name = {}
    for group in groups:
        key = normalize_group_name(group["name"])
        by_name.setdefault(key, []).append(group)
    for key in sorted(by_name):
        duplicates = by_name[key]
        if len(duplicates) < 2:
            continue
        first = duplicates[0]
        for group in duplicates[1:]:
            findings.append(Finding(
                group["id"], "duplicate-group-name", "error",
                "group name %r duplicates group %s, so the "
                "two groups are the same group under two "
                "names" % (group["name"], first["id"]),
                line=group["line"]))
    if agents is not None:
        membership = {}
        for group in groups:
            for agent in group["agents"]:
                membership.setdefault(agent.lower(),
                                      []).append(group)
        for name in sorted(agents):
            if name not in membership:
                findings.append(Finding(
                    "agents", "agent-in-no-group", "error",
                    "agent %r is in the agents file but in no "
                    "group, so the agent receives no tickets"
                    % agents[name]))
        for name in sorted(membership):
            member_groups = membership[name]
            if len(member_groups) > max_groups:
                first = member_groups[0]
                findings.append(Finding(
                    first["id"], "agent-in-many-groups",
                    "warning",
                    "agent %r is in %d groups (%s), more than "
                    "the limit of %d, so the agent is spread "
                    "too thin"
                    % (first["agents"][
                        [item.lower() for item in
                         first["agents"]].index(name)],
                       len(member_groups),
                       ", ".join(item["id"]
                                 for item in member_groups),
                       max_groups),
                    line=first["line"]))
    if groups and any(group["has_default_column"]
                      for group in groups) \
            and not any(group["default_group"]
                        for group in groups):
        findings.append(Finding(
            "groups", "no-default-group", "error",
            "no group is marked as the default group, so new "
            "tickets have no default group to land in"))
    return findings


def risk_level(score):
    """Return the risk level for a per-group risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def summarize(groups, findings, as_of, agents=None):
    """Return the summary counts for groups and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    default_groups = sum(1 for group in groups
                         if group["default_group"])
    private_groups = sum(1 for group in groups
                         if group["private"])
    known_agents = [group["agent_count"] for group in groups
                    if group["agent_count"] is not None]
    total_agents = sum(known_agents)
    known_active = [group["active_agent_count"] for group in groups
                    if group["active_agent_count"] is not None]
    total_active = sum(known_active)
    known_tickets = [group["open_ticket_count"] for group in groups
                     if group["open_ticket_count"] is not None]
    total_tickets = sum(known_tickets)
    distinct_agents = set()
    for group in groups:
        for agent in group["agents"]:
            distinct_agents.add(agent.lower())
    largest = None
    for group in groups:
        if group["agent_count"] is None:
            continue
        if largest is None \
                or group["agent_count"] > largest["agent_count"]:
            largest = {"group": group["id"],
                       "name": group["name"],
                       "agent_count": group["agent_count"]}
    busiest = None
    for group in groups:
        if group["open_ticket_count"] is None:
            continue
        if busiest is None \
                or group["open_ticket_count"] \
                > busiest["open_ticket_count"]:
            busiest = {"group": group["id"],
                       "name": group["name"],
                       "open_ticket_count":
                           group["open_ticket_count"]}
    per_group = []
    for group in groups:
        group_errors = sum(
            1 for item in findings
            if item.line == group["line"]
            and item.severity == "error")
        group_warnings = sum(
            1 for item in findings
            if item.line == group["line"]
            and item.severity == "warning")
        score = 10 * group_errors + 3 * group_warnings
        if group["last_ticket_date"] is not None:
            last_ticket = group["last_ticket_date"].strftime(
                "%Y-%m-%d")
        elif group["has_last_ticket_column"]:
            last_ticket = "never"
        else:
            last_ticket = "n/a"
        per_group.append({
            "group": group["id"],
            "name": group["name"],
            "agents": group["agent_count"],
            "active": group["active_agent_count"],
            "tickets": group["open_ticket_count"],
            "last_ticket": last_ticket,
            "errors": group_errors,
            "warnings": group_warnings,
            "score": score,
            "risk": risk_level(score),
        })
    per_group.sort(key=lambda entry: (
        -entry["score"], entry["group"]))
    return {"groups": len(groups),
            "default_groups": default_groups,
            "private_groups": private_groups,
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "zero_agents": sum(
                1 for item in findings
                if item.check == "zero-agents"),
            "no_active_agents": sum(
                1 for item in findings
                if item.check == "no-active-agents"),
            "idle": sum(
                1 for item in findings
                if item.check == "idle-group"),
            "never_ticketed": sum(
                1 for item in findings
                if item.check == "never-ticketed"),
            "single_active_agent": sum(
                1 for item in findings
                if item.check == "single-active-agent"),
            "duplicate_names": sum(
                1 for item in findings
                if item.check == "duplicate-group-name"),
            "no_description": sum(
                1 for item in findings
                if item.check == "no-description"),
            "no_default_group": sum(
                1 for item in findings
                if item.check == "no-default-group"),
            "agents_in_no_group": sum(
                1 for item in findings
                if item.check == "agent-in-no-group"),
            "agents_in_many_groups": sum(
                1 for item in findings
                if item.check == "agent-in-many-groups"),
            "stale": sum(
                1 for item in findings
                if item.check == "stale-group"),
            "unknown_agents": sum(
                1 for item in findings
                if item.check == "unknown-agent"),
            "total_agents": total_agents,
            "total_active_agents": total_active,
            "total_open_tickets": total_tickets,
            "distinct_agents": len(distinct_agents),
            "agents_in_no_group_count":
                (sum(1 for item in findings
                     if item.check == "agent-in-no-group")
                 if agents is not None else None),
            "agents_in_many_groups_count":
                (sum(1 for item in findings
                     if item.check == "agent-in-many-groups")
                 if agents is not None else None),
            "largest_group": largest,
            "busiest_group": busiest,
            "per_group": per_group}


def render_text(groups, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    summary_line = ("Groups: %(groups)d, default: "
                     "%(default_groups)d, private: "
                     "%(private_groups)d, findings: %(findings)d, "
                     "errors: %(errors)d, warnings: %(warnings)d"
                     % summary)
    busiest = summary["busiest_group"]
    if busiest is not None:
        summary_line += (", busiest group: %(group)s (%(name)s) "
                         "with %(open_ticket_count)d open tickets"
                         % busiest)
    lines.append(summary_line)
    lines.append("Zero agents: %(zero_agents)d, no active "
                 "agents: %(no_active_agents)d, idle: %(idle)d, "
                 "never ticketed: %(never_ticketed)d, single "
                 "active agent: %(single_active_agent)d, "
                 "duplicate names: %(duplicate_names)d, no "
                 "description: %(no_description)d, no default "
                 "group: %(no_default_group)d, agents in no "
                 "group: %(agents_in_no_group)d, agents in "
                 "many groups: %(agents_in_many_groups)d, "
                 "stale: %(stale)d, unknown agents: "
                 "%(unknown_agents)d" % summary)
    lines.append("")
    lines.append("Per-group health table (riskiest first):")
    lines.append("%-8s %-24s %6s %6s %7s %-10s %6s %8s %5s %-6s"
                 % ("group", "name", "agents", "active",
                    "tickets", "last ticket", "errors",
                    "warnings", "score", "risk"))
    for entry in summary["per_group"]:
        agents_text = (str(entry["agents"])
                       if entry["agents"] is not None else "-")
        active_text = (str(entry["active"])
                       if entry["active"] is not None else "-")
        tickets_text = (str(entry["tickets"])
                        if entry["tickets"] is not None else "-")
        lines.append("%-8s %-24s %6s %6s %7s %-10s %6d %8d %5d "
                     "%-6s"
                     % (entry["group"], entry["name"][:24],
                        agents_text, active_text, tickets_text,
                        entry["last_ticket"], entry["errors"],
                        entry["warnings"], entry["score"],
                        entry["risk"]))
    lines.append("")
    lines.append("Agent summary:")
    lines.append("Total agents across groups: %d"
                 % summary["total_agents"])
    lines.append("Total active agents across groups: %d"
                 % summary["total_active_agents"])
    lines.append("Total open tickets across groups: %d"
                 % summary["total_open_tickets"])
    lines.append("Distinct agents: %d"
                 % summary["distinct_agents"])
    if summary["agents_in_no_group_count"] is not None:
        lines.append("Agents in no group: %d"
                     % summary["agents_in_no_group_count"])
    if summary["agents_in_many_groups_count"] is not None:
        lines.append("Agents in too many groups: %d"
                     % summary["agents_in_many_groups_count"])
    largest = summary["largest_group"]
    if largest is not None:
        lines.append("Largest group: %(group)s (%(name)s) with "
                     "%(agent_count)d agents" % largest)
    busiest = summary["busiest_group"]
    if busiest is not None:
        lines.append("Busiest group: %(group)s (%(name)s) with "
                     "%(open_ticket_count)d open tickets"
                     % busiest)
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All groups clean.")
    return "\n".join(lines) + "\n"


def render_json(groups, findings, summary):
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
        prog="zendesk-group-doctor",
        description="Audit a Zendesk groups CSV export for "
                    "dead, idle, duplicated, and single-agent "
                    "groups.")
    parser.add_argument("csv_file",
                        help="Zendesk groups CSV to audit, "
                        "or - to read from stdin")
    parser.add_argument("--idle-days", type=int,
                        default=DEFAULT_IDLE_DAYS,
                        help="a group with no tickets for more "
                        "than this many days is idle "
                        "(default: 90)")
    parser.add_argument("--stale-days", type=int,
                        default=DEFAULT_STALE_DAYS,
                        help="a group not updated for more than "
                        "this many days is stale "
                        "(default: 365)")
    parser.add_argument("--max-groups", type=int,
                        default=DEFAULT_MAX_GROUPS,
                        help="an agent in more groups than this "
                        "is spread too thin (default: 5)")
    parser.add_argument("--agents-file", default=None,
                        help="text file listing the agents that "
                        "currently exist, one per line")
    parser.add_argument("--as-of", default=None,
                        help="date to compare last ticket and "
                        "updated dates against, for example "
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
    if args.idle_days < 0:
        print("error: --idle-days must be at least 0",
              file=sys.stderr)
        return 2
    if args.stale_days < 0:
        print("error: --stale-days must be at least 0",
              file=sys.stderr)
        return 2
    if args.max_groups < 0:
        print("error: --max-groups must be at least 0",
              file=sys.stderr)
        return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    agents = None
    try:
        if args.agents_file is not None:
            agents = load_names(args.agents_file)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    try:
        groups, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(groups, as_of,
                          idle_days=args.idle_days,
                          stale_days=args.stale_days,
                          max_groups=args.max_groups,
                          agents=agents))
    summary = summarize(groups, findings, as_of, agents=agents)
    if args.json:
        report = render_json(groups, findings, summary)
    else:
        report = render_text(groups, findings, summary)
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
