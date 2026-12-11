"""Zendesk triggers and automations audit CLI.

Reads a Zendesk triggers and automations CSV export (one
row per rule: rule id, rule name, rule type trigger or
automation, active flag, conditions, conditions match,
actions, last fired date, fire count, created and updated
dates) and audits it for the rule rot that quietly breaks
support routing: rules that never fired, rules idle past
90 days, rules with no actions, rules with impossible
conditions (two values of the same field under Meet ALL,
which no ticket can ever satisfy), rules referencing a
deleted custom field or group, automations with no
self-invalidating condition that fire every hour forever,
triggers that auto-solve or auto-close tickets, duplicate
and near-duplicate rules (same conditions ignoring case
and order), rules with too many actions, and rules with
too few fires, plus bad data such as malformed rows,
invalid dates and fire counts, and duplicate rule ids.

Trigger problems are one of the most common frustrations
for Zendesk administrators, with condition mismatches
the biggest offender: impossible logic that Zendesk never
warns about, deleted fields that silently stop a rule
matching, trigger order mistakes, and self-feeding loops
that send a requester the same email six times. Zendesk
shows trigger and automation lists inside its paid Admin
Center with no audit view, and config hygiene lives in
paid tools, so no free offline CLI audits an exported
rules file.

Conditions format: the conditions column holds
semicolon-separated field=value pairs, for example
"status=new;group=Support;priority=high". The
conditions_match column holds "all" (Meet all of the
following conditions, the default when the column is
missing) or "any" (Meet any of the following
conditions). Under "all", one field with two different
values is impossible, because no ticket can hold both
values at once. Under "any" the same pair is fine.

The deleted-field and deleted-group checks need an
optional --deleted-file (one field or group name per
line). Without it those checks are skipped. The
runaway-automation check is a field-name heuristic: an
automation counts as self-invalidating when at least one
of its condition fields names time or state (hours since,
minutes since, days since, created, updated, solved,
status, or closed), because such a condition stops being
true once the ticket moves on. An automation with no
such condition fires on the same tickets every hour.

Each problem is a finding with a rule id (or row number
when the id is missing), a rule name, a severity (error
or warning), and a message. Errors are dead, duplicated,
impossible, looping, or badly recorded rules; warnings
are patterns worth investigating. --check exits 1 when
any error is found, and --strict also fails on warnings.

A bad row is reported as a finding and the row is still
audited on the fields that did parse, so one bad row
never crashes the run. Inactive rules (active flag false)
skip the never-fired, idle, and low-fires checks, because
they are switched off on purpose.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 zendesk_trigger_doctor.py examples/sample.csv --deleted-file examples/deleted.txt
    python3 zendesk_trigger_doctor.py rules.csv --json --check
    python3 zendesk_trigger_doctor.py rules.csv --as-of 2026-12-03 --idle-days 90
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_IDLE_DAYS = 90
DEFAULT_MIN_FIRES = 1
DEFAULT_MAX_ACTIONS = 5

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

SELF_INVALIDATING_SUBSTRINGS = (
    "hours since",
    "minutes since",
    "days since",
    "created",
    "updated",
    "solved",
    "status",
    "closed",
)

AUTO_SOLVE_STATUSES = ("solved", "closed")

ACTIVE_TRUE_VALUES = ("true", "yes", "1", "active")
ACTIVE_FALSE_VALUES = ("false", "no", "0", "inactive")


class Finding:
    """One audit finding for one rule.

    rule is the rule id (or row number when the id is
    missing); rule_name is the check name, for example
    "idle-rule".
    """

    def __init__(self, rule, rule_name, severity, message,
                 line=None):
        self.rule = rule
        self.rule_name = rule_name
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"rule": self.rule, "check": self.rule_name,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.rule_name, self.rule,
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


def parse_fire_count(text):
    """Parse a fire count field, returning (count, is_valid).

    An empty field means no count was recorded. A value that
    is not a whole number, or a negative number, is invalid.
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


def parse_active(text):
    """Parse an active flag, returning (active, is_valid).

    Accepts true, false, yes, no, 1, 0, active, and inactive,
    case-insensitive. An empty field defaults to active.
    """
    if text is None:
        return True, True
    lowered = text.strip().lower()
    if not lowered:
        return True, True
    if lowered in ACTIVE_TRUE_VALUES:
        return True, True
    if lowered in ACTIVE_FALSE_VALUES:
        return False, True
    return True, False


def parse_conditions(text):
    """Parse a conditions field into a list of (field, value).

    Conditions are semicolon-separated field=value pairs, for
    example "status=new;group=Support". Field names are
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
    or case still match.
    """
    return tuple(sorted((field.lower(), value.lower())
                        for field, value in conditions))


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def parse_actions(text):
    """Split an actions field into a list of action strings.

    Actions are separated by semicolons. Empty entries are
    dropped.
    """
    if text is None:
        return []
    return [item.strip() for item in text.split(";")
            if item.strip()]


def action_value(action):
    """Return the value part of one action string."""
    return action.split(":", 1)[1].strip() \
        if ":" in action else ""


def is_assign_group(action):
    """Return True when an action assigns a ticket to a group."""
    lowered = action.lower()
    return lowered.startswith("assign group:") \
        or lowered.startswith("assign to group:")


def is_auto_solve(action):
    """Return True when an action solves or closes a ticket.

    Covers "set status: solved", "set status: closed",
    "set status to solved", "solve ticket", and
    "close ticket".
    """
    lowered = action.strip().lower()
    if lowered in ("solve ticket", "close ticket"):
        return True
    if lowered.startswith("set status:"):
        return action_value(action).lower() in AUTO_SOLVE_STATUSES
    if lowered.startswith("set status to "):
        return lowered[len("set status to "):].strip() \
            in AUTO_SOLVE_STATUSES
    return False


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


def parse_csv(path, as_of):
    """Parse a Zendesk triggers and automations CSV export.

    Returns (rules, findings). Each rule is a dict with the
    id, name, type, active flag, conditions, conditions match,
    actions, last fired date, fire count, and created and
    updated dates. Rows with the wrong number of fields, or
    with no name, are reported and skipped, never a crash.
    A UTF-8 BOM header is handled. Extra columns are ignored.
    """
    findings = []
    rules = []
    try:
        handle = open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    with handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            raise ValueError("%s is empty, no header row found" % path)
        except csv.Error as exc:
            raise ValueError("%s is not a readable CSV file: %s"
                             % (path, exc))
        header = [name.strip() for name in header]
        id_column = find_column(header, ("rule_id", "rule", "id"))
        if id_column is None:
            raise ValueError(
                "%s has no rule_id column (header is: %s)"
                % (path, ", ".join(header)))
        name_column = find_column(header, ("rule_name", "name",
                                           "title"))
        type_column = find_column(header, ("rule_type", "type",
                                           "kind"))
        active_column = find_column(
            header, ("active", "is_active", "enabled"))
        conditions_column = find_column(
            header, ("conditions", "condition"))
        match_column = find_column(
            header, ("conditions_match", "match", "qualifier",
                     "match_type"))
        actions_column = find_column(header, ("actions", "action"))
        last_fired_column = find_column(
            header, ("last_fired_at", "last_fired",
                     "last_fired_date"))
        fire_count_column = find_column(
            header, ("fire_count", "fires", "times_fired"))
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
                    "so the row was skipped" % (len(row), len(header)), line=line_number))
                continue
            cells = dict(zip(header, (cell.strip() for cell in row)))
            rule_id = cells[id_column] or "row %d" % line_number
            name = cells[name_column] if name_column else ""
            if not name:
                findings.append(Finding(
                    rule_id, "empty-name", "error",
                    "row has no rule name, so the row was skipped", line=line_number))
                continue
            if cells[id_column] and cells[id_column] in seen_ids:
                findings.append(Finding(
                    rule_id, "duplicate-rule-id", "error",
                    "rule id appears more than once in the "
                    "export, so the rule was exported twice", line=line_number))
            elif cells[id_column]:
                seen_ids.add(cells[id_column])
            rule_type = (cells[type_column].lower()
                         if type_column else "")
            if rule_type not in ("trigger", "automation"):
                findings.append(Finding(
                    rule_id, "invalid-rule-type", "error",
                    "rule type %r is not trigger or automation, "
                    "so the type checks were skipped"
                    % (cells[type_column] if type_column else ""), line=line_number))
            active = True
            if active_column is not None:
                active, valid = parse_active(cells[active_column])
                if not valid:
                    findings.append(Finding(
                        rule_id, "invalid-active-flag", "error",
                        "active flag %r is not true, false, yes, "
                        "no, 1, 0, active, or inactive, so the "
                        "rule was treated as active"
                        % cells[active_column], line=line_number))
            conditions, conditions_error = parse_conditions(
                cells[conditions_column] if conditions_column else "")
            if conditions_error is not None:
                findings.append(Finding(
                    rule_id, "invalid-conditions", "error",
                    conditions_error, line=line_number))
            match = "all"
            if match_column is not None:
                raw_match = cells[match_column].strip().lower()
                if not raw_match:
                    match = "all"
                elif raw_match in ("all", "any"):
                    match = raw_match
                else:
                    findings.append(Finding(
                        rule_id, "invalid-conditions-match", "error",
                        "conditions match %r is not all or any, "
                        "so the rule was treated as all"
                        % cells[match_column], line=line_number))
            record = {"id": rule_id,
                      "name": name,
                      "type": rule_type,
                      "active": active,
                      "conditions": conditions,
                      "conditions_broken": conditions_error is not None,
                      "match": match,
                      "actions": parse_actions(
                          cells[actions_column]
                          if actions_column else ""),
                      "last_fired_at": None,
                      "fire_count": None,
                      "created_at": None,
                      "updated_at": None,
                      "line": line_number}
            for column, key, label in (
                    (last_fired_column, "last_fired_at",
                     "last_fired_at"),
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
                        rule_id, "invalid-timestamp", "error",
                        "%s %r is not a readable date"
                        % (label, raw), line=line_number))
                else:
                    record[key] = parsed
                    if parsed > as_of:
                        findings.append(Finding(
                            rule_id, "future-timestamp", "error",
                            "%s %s is after the as-of date %s"
                            % (label,
                               parsed.strftime("%Y-%m-%d %H:%M"),
                               as_of.strftime("%Y-%m-%d %H:%M")), line=line_number))
            if fire_count_column is not None:
                count, valid = parse_fire_count(
                    cells[fire_count_column])
                if not valid:
                    findings.append(Finding(
                        rule_id, "invalid-fire-count", "error",
                        "fire_count %r is not a valid "
                        "non-negative whole number"
                        % cells[fire_count_column], line=line_number))
                else:
                    record["fire_count"] = count
            rules.append(record)
    return rules, findings


def is_self_invalidating(conditions):
    """Return True when an automation can stop firing itself.

    True when at least one condition field names time or
    state (hours since, minutes since, days since, created,
    updated, solved, status, or closed), because such a
    condition stops being true once the ticket moves on.
    """
    for field, _value in conditions:
        for substring in SELF_INVALIDATING_SUBSTRINGS:
            if substring in field:
                return True
    return False


def is_idle(rule, as_of, idle_days):
    """Return True when an active rule counts as idle.

    An active rule counts as idle when its last fired date
    is more than idle_days ago. Inactive rules and rules
    that never fired never count as idle.
    """
    if not rule["active"]:
        return False
    last_fired = rule["last_fired_at"]
    if last_fired is None:
        return False
    return (as_of - last_fired).days > idle_days


def is_never_fired(rule):
    """Return True when a rule shows no evidence of firing.

    True when the fire count is zero, or when both the fire
    count and the last fired date are missing.
    """
    if rule["fire_count"] == 0:
        return True
    return rule["fire_count"] is None \
        and rule["last_fired_at"] is None


def audit(rules, as_of, idle_days=DEFAULT_IDLE_DAYS,
          min_fires=DEFAULT_MIN_FIRES,
          max_actions=DEFAULT_MAX_ACTIONS, deleted_names=None):
    """Audit parsed rules and return a list of findings.

    deleted_names is a set of lowercased deleted custom
    field and group names. When it is None, the checks that
    need it are skipped.
    """
    findings = []
    seen_condition_sets = {}
    for rule in rules:
        rule_id = rule["id"]
        conditions = rule["conditions"]
        if conditions and not rule["conditions_broken"]:
            key = normalize_condition_set(conditions)
            if key in seen_condition_sets:
                first_id, first_type, first_match = \
                    seen_condition_sets[key]
                if rule["type"] == first_type \
                        and rule["match"] == first_match:
                    findings.append(Finding(
                        rule_id, "duplicate-rule", "error",
                        "conditions match rule %s exactly "
                        "(same type, same match, same conditions "
                        "ignoring case and order), so the two "
                        "rules do the same thing" % first_id, line=rule["line"]))
                else:
                    findings.append(Finding(
                        rule_id, "near-duplicate-rule", "warning",
                        "conditions match rule %s exactly but the "
                        "type or match differs, so the two rules "
                        "overlap" % first_id, line=rule["line"]))
            else:
                seen_condition_sets[key] = (
                    rule_id, rule["type"], rule["match"])
        if not rule["actions"]:
            findings.append(Finding(
                rule_id, "no-actions", "error",
                "rule has no actions, so firing it does "
                "nothing", line=rule["line"]))
        elif len(rule["actions"]) > max_actions:
            findings.append(Finding(
                rule_id, "too-many-actions", "warning",
                "rule has %d actions, more than the maximum "
                "of %d, so it is hard to reason about"
                % (len(rule["actions"]), max_actions), line=rule["line"]))
        if not conditions and not rule["conditions_broken"]:
            if rule["type"] == "trigger":
                findings.append(Finding(
                    rule_id, "no-conditions", "warning",
                    "trigger has no conditions, so it fires on "
                    "every ticket event", line=rule["line"]))
        if conditions and not rule["conditions_broken"] \
                and rule["match"] == "all":
            values_by_field = {}
            for field, value in conditions:
                values_by_field.setdefault(field, set()).add(
                    value.lower())
            for field in sorted(values_by_field):
                values = values_by_field[field]
                if len(values) > 1:
                    findings.append(Finding(
                        rule_id, "impossible-conditions", "error",
                        "field %r has two values under Meet ALL "
                        "(%s), which no ticket can ever satisfy"
                        % (field, ", ".join(sorted(values))), line=rule["line"]))
            seen_pairs = set()
            for field, value in conditions:
                pair = (field, value.lower())
                if pair in seen_pairs:
                    findings.append(Finding(
                        rule_id, "redundant-condition", "warning",
                        "condition %s=%s repeats an earlier "
                        "condition, so it adds nothing"
                        % (field, value), line=rule["line"]))
                    break
                seen_pairs.add(pair)
        if deleted_names is not None:
            if not rule["conditions_broken"]:
                for field, value in conditions:
                    if field in deleted_names:
                        findings.append(Finding(
                            rule_id, "deleted-reference", "error",
                            "condition references custom field %r, "
                            "which no longer exists" % field,
                            line=rule["line"]))
                    if field == "group" \
                            and value.lower() in deleted_names:
                        findings.append(Finding(
                            rule_id, "deleted-reference", "error",
                            "condition references group %r, which "
                            "no longer exists" % value,
                            line=rule["line"]))
            for action in rule["actions"]:
                if not is_assign_group(action):
                    continue
                name = action_value(action)
                if name.lower() in deleted_names:
                    findings.append(Finding(
                        rule_id, "deleted-reference", "error",
                        "rule assigns to group %r, which no "
                        "longer exists" % name,
                        line=rule["line"]))
        if rule["active"]:
            if is_never_fired(rule):
                findings.append(Finding(
                    rule_id, "never-fired", "error",
                    "rule never fired", line=rule["line"]))
            elif is_idle(rule, as_of, idle_days):
                days = (as_of - rule["last_fired_at"]).days
                findings.append(Finding(
                    rule_id, "idle-rule", "error",
                    "rule was last fired %s, %d days ago, past "
                    "the %d-day limit"
                    % (rule["last_fired_at"].strftime("%Y-%m-%d"),
                       days, idle_days), line=rule["line"]))
            fire_count = rule["fire_count"]
            if fire_count is not None and 0 < fire_count < min_fires:
                findings.append(Finding(
                    rule_id, "low-fires", "warning",
                    "rule fired only %d times, below the "
                    "minimum of %d" % (fire_count, min_fires), line=rule["line"]))
        fire_count = rule["fire_count"]
        if fire_count is not None and fire_count > 0 \
                and rule["last_fired_at"] is None:
            findings.append(Finding(
                rule_id, "missing-last-fired", "warning",
                "rule fired %d times but has no last fired "
                "date" % fire_count, line=rule["line"]))
        if rule["type"] == "automation" \
                and not rule["conditions_broken"]:
            if not is_self_invalidating(conditions):
                findings.append(Finding(
                    rule_id, "runaway-automation", "error",
                    "automation has no condition on time or "
                    "state, so it fires on the same tickets "
                    "every hour forever", line=rule["line"]))
        if rule["type"] == "trigger":
            for action in rule["actions"]:
                if is_auto_solve(action):
                    findings.append(Finding(
                        rule_id, "auto-solve-trigger", "error",
                        "trigger solves or closes tickets with "
                        "action %r, so tickets close without a "
                        "human looking at them" % action, line=rule["line"]))
                    break
    return findings


def risk_level(score):
    """Return the risk level for a per-rule risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def summarize(rules, findings, as_of,
              idle_days=DEFAULT_IDLE_DAYS):
    """Return the summary counts for rules and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    active = sum(1 for rule in rules if rule["active"])
    triggers = sum(1 for rule in rules if rule["type"] == "trigger")
    automations = sum(1 for rule in rules
                      if rule["type"] == "automation")
    known_counts = [rule["fire_count"] for rule in rules
                    if rule["fire_count"] is not None]
    total_fires = sum(known_counts, 0)
    fired = sum(1 for rule in rules
                if rule["fire_count"] is not None
                and rule["fire_count"] > 0)
    never_fired = sum(1 for rule in rules if is_never_fired(rule))
    average = (total_fires / len(known_counts)
               if known_counts else 0.0)
    most_fired = None
    for rule in rules:
        if rule["fire_count"] is None:
            continue
        if most_fired is None \
                or rule["fire_count"] > most_fired["fire_count"]:
            most_fired = rule
    per_rule = []
    for rule in rules:
        rule_errors = sum(
            1 for item in findings
            if item.line == rule["line"] and item.severity == "error")
        rule_warnings = sum(
            1 for item in findings
            if item.line == rule["line"]
            and item.severity == "warning")
        score = 10 * rule_errors + 3 * rule_warnings
        per_rule.append({
            "rule": rule["id"],
            "name": rule["name"],
            "type": rule["type"] or "(unknown)",
            "errors": rule_errors,
            "warnings": rule_warnings,
            "score": score,
            "risk": risk_level(score),
        })
    per_rule.sort(key=lambda entry: (-entry["score"], entry["rule"]))
    return {"rules": len(rules),
            "active": active,
            "inactive": len(rules) - active,
            "triggers": triggers,
            "automations": automations,
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "total_fires": total_fires,
            "fired": fired,
            "never_fired": never_fired,
            "average_fires": round(average, 1),
            "most_fired": ({
                "rule": most_fired["id"],
                "name": most_fired["name"],
                "fire_count": most_fired["fire_count"]}
                if most_fired is not None else None),
            "idle": sum(1 for rule in rules
                        if is_idle(rule, as_of, idle_days)),
            "duplicate_rules": sum(
                1 for item in findings
                if item.rule_name == "duplicate-rule"),
            "near_duplicate_rules": sum(
                1 for item in findings
                if item.rule_name == "near-duplicate-rule"),
            "runaway_automations": sum(
                1 for item in findings
                if item.rule_name == "runaway-automation"),
            "auto_solve_triggers": sum(
                1 for item in findings
                if item.rule_name == "auto-solve-trigger"),
            "impossible_conditions": sum(
                1 for item in findings
                if item.rule_name == "impossible-conditions"),
            "per_rule": per_rule}


def render_text(rules, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Rules: %(rules)d, active: %(active)d, "
                 "inactive: %(inactive)d, triggers: %(triggers)d, "
                 "automations: %(automations)d, findings: "
                 "%(findings)d, errors: %(errors)d, warnings: "
                 "%(warnings)d" % summary)
    lines.append("Total fires: %(total_fires)d, rules fired: "
                 "%(fired)d, never fired: %(never_fired)d, idle "
                 "rules: %(idle)d, duplicate rules: "
                 "%(duplicate_rules)d, near-duplicate rules: "
                 "%(near_duplicate_rules)d, runaway automations: "
                 "%(runaway_automations)d, auto-solve triggers: "
                 "%(auto_solve_triggers)d, impossible conditions: "
                 "%(impossible_conditions)d" % summary)
    lines.append("")
    lines.append("Per-rule risk table:")
    lines.append("%-8s %-24s %-10s %6s %8s %5s %-6s"
                 % ("rule", "name", "type", "errors", "warnings",
                    "score", "risk"))
    for entry in summary["per_rule"]:
        lines.append("%-8s %-24s %-10s %6d %8d %5d %-6s"
                     % (entry["rule"], entry["name"][:24],
                        entry["type"], entry["errors"],
                        entry["warnings"], entry["score"],
                        entry["risk"]))
    lines.append("")
    lines.append("Fire-count summary:")
    lines.append("Total fires: %(total_fires)d, rules with fires: "
                 "%(fired)d, never fired: %(never_fired)d, "
                 "average fires per rule: %(average_fires).1f"
                 % summary)
    most_fired = summary["most_fired"]
    if most_fired is not None:
        lines.append("Most fired: %(rule)s (%(name)s) with "
                     "%(fire_count)d fires" % most_fired)
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All rules clean.")
    return "\n".join(lines) + "\n"


def render_json(rules, findings, summary):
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
        prog="zendesk-trigger-doctor",
        description="Audit a Zendesk triggers and automations "
                    "CSV export for dead, impossible, looping, "
                    "and duplicated rules.")
    parser.add_argument("csv_file",
                        help="Zendesk triggers and automations "
                        "CSV to audit")
    parser.add_argument("--deleted-file", default=None,
                        help="text file with one deleted custom "
                        "field or group name per line, used to "
                        "flag rules referencing a deleted field "
                        "or group")
    parser.add_argument("--idle-days", type=int,
                        default=DEFAULT_IDLE_DAYS,
                        help="a rule last fired more than this "
                        "many days ago is idle (default: 90)")
    parser.add_argument("--min-fires", type=int,
                        default=DEFAULT_MIN_FIRES,
                        help="a rule fired fewer times than this "
                        "is low fires (default: 1)")
    parser.add_argument("--max-actions", type=int,
                        default=DEFAULT_MAX_ACTIONS,
                        help="a rule with more actions than this "
                        "has too many actions (default: 5)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare last fired dates "
                        "against, for example 2026-12-03 "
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
    if args.min_fires < 0:
        print("error: --min-fires must be at least 0",
              file=sys.stderr)
        return 2
    if args.max_actions < 0:
        print("error: --max-actions must be at least 0",
              file=sys.stderr)
        return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    deleted_names = None
    if args.deleted_file is not None:
        try:
            deleted_names = load_names(args.deleted_file)
        except ValueError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
    try:
        rules, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(rules, as_of,
                          idle_days=args.idle_days,
                          min_fires=args.min_fires,
                          max_actions=args.max_actions,
                          deleted_names=deleted_names))
    summary = summarize(rules, findings, as_of,
                        idle_days=args.idle_days)
    if args.json:
        report = render_json(rules, findings, summary)
    else:
        report = render_text(rules, findings, summary)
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
