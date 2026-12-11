"""Zendesk satisfaction ratings audit CLI.

Reads a Zendesk satisfaction-ratings CSV export (one
row per rating: rating id, ticket id, score, created
date, assignee, plus optional comment, reason, group,
channel, priority, tags, ticket created and solved
dates, first reply and full resolution times, and
requester) and audits it for the CSAT problems that
hide inside an average: invalid scores, the same
ticket rated twice, a team CSAT or response rate
below target, bad ratings with no comment or no
reason, agents whose CSAT trails the team, bad
ratings concentrated in one group, channel, or tag,
ratings that arrive more than 28 days after the
ticket was solved, offered ratings that expired
unanswered, offered ratings that carry a comment,
rated tickets with no assignee, bad-rated tickets
with no follow-up reply or reopen, exports with no
ratings at all, and samples too small to trust.

Zendesk satisfaction ratings are the standard CSAT
signal in Zendesk: a customer rates a solved ticket
good or bad, and Zendesk reports the share of good
ratings among rated tickets. Industry CSAT
benchmarks sit near 80 percent for support teams,
and a team that only watches the headline number
misses the agent who drags it down, the group
where every bad rating lands, and the bad ratings
nobody ever explained. Zendesk Explore reports
CSAT inside the paid dashboard, and the sibling
tools audit SLA policies, queue health, tickets,
users, groups, views, fields, rules, macros, and
organizations, but no free offline CLI audits a
ratings export for duplicate ratings, agent
outliers, bad-rating concentration, and missing
follow-up, so finding them takes a per-rating audit
of the export.

Each problem is a finding with a severity (error,
warning, or info), a check code such as
"csat.low-score", a count of affected rows, a
one-line fix, and up to five example rows. Errors
are invalid scores and duplicate tickets; warnings
are patterns worth investigating; info findings are
notes that never fail a run. --check exits 1 when
any error is found, and --strict also fails on
warnings.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 zendesk_csat_doctor.py examples/sample.csv
    python3 zendesk_csat_doctor.py ratings.csv --json --check
    python3 zendesk_csat_doctor.py ratings.csv --as-of 2026-12-10 --tickets tickets.csv
    python3 zendesk_csat_doctor.py ratings.csv --scale-map 1-3:bad,4-5:good
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timedelta, timezone

__version__ = "1.0.0"

DEFAULT_CSAT_WARN = 85
DEFAULT_CSAT_ERROR = 70
DEFAULT_RESPONSE_WARN = 20
DEFAULT_RESPONSE_ERROR = 10
DEFAULT_MIN_RATINGS = 10
DEFAULT_AGENT_MIN = 10
DEFAULT_AGENT_GAP = 15
DEFAULT_BAD_COMMENT_WARN = 50
DEFAULT_LATE_DAYS = 28
DEFAULT_GROUP_MIN_BAD = 5
DEFAULT_GROUP_BAD_SHARE = 50

VALID_SCORES = ("good", "bad", "offered", "unoffered")
RATED_SCORES = ("good", "bad")
OFFERED_SCORES = ("good", "bad", "offered")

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


class Finding:
    """One audit finding.

    severity is "error", "warning", or "info"; code
    is the check code, for example "csat.low-score";
    count is the number of affected rows; message is
    a one-line fix; examples is a list of up to five
    row dicts with rating_id, ticket_id, assignee,
    and score.
    """

    def __init__(self, severity, code, count, message,
                 examples=None):
        self.severity = severity
        self.code = code
        self.count = count
        self.message = message
        self.examples = examples or []

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"severity": self.severity, "code": self.code,
                "count": self.count, "message": self.message,
                "examples": self.examples}

    def __str__(self):
        return "%s [%s] x%d: %s" % (self.severity.upper(),
                                    self.code, self.count,
                                    self.message)


def example_for(row):
    """Return the short example dict for one rating row."""
    return {"rating_id": row["rating_id"],
            "ticket_id": row["ticket_id"],
            "assignee": row["assignee"] or "(unassigned)",
            "score": row["score"] or row["raw_score"]}


def parse_timestamp(text):
    """Parse a timestamp string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a
    trailing Z is handled), plus a few common export
    formats. A naive timestamp is read as UTC.
    Returns None for an empty string or a value that
    matches no known format.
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


def parse_scale_map(spec):
    """Parse a --scale-map spec into a list of ranges.

    The spec looks like "1-3:bad,4-5:good": each part
    is "lo-hi:label" or "n:label", and the label must
    be one of good, bad, offered, or unoffered.
    Raises ValueError on a malformed spec.
    """
    ranges = []
    for part in spec.split(","):
        part = part.strip()
        if not part or ":" not in part:
            raise ValueError(
                "--scale-map part %r must look like "
                "1-3:bad" % part)
        range_text, label = part.rsplit(":", 1)
        label = label.strip().lower()
        if label not in VALID_SCORES:
            raise ValueError(
                "--scale-map label %r is not one of good, "
                "bad, offered, or unoffered" % label)
        range_text = range_text.strip()
        if "-" in range_text:
            low_text, high_text = range_text.split("-", 1)
            try:
                low = int(low_text.strip())
                high = int(high_text.strip())
            except ValueError:
                raise ValueError(
                    "--scale-map range %r is not a whole "
                    "number range" % range_text)
        else:
            try:
                low = high = int(range_text)
            except ValueError:
                raise ValueError(
                    "--scale-map value %r is not a whole "
                    "number" % range_text)
        if low > high:
            raise ValueError(
                "--scale-map range %r has its low end above "
                "its high end" % range_text)
        ranges.append((low, high, label))
    return ranges


def normalize_score(raw, scale_map):
    """Normalize a raw score value to a label, or an error.

    Returns (label, None) on success, or (None,
    error message) when the value cannot be mapped.
    Labels are matched case-insensitively with
    surrounding whitespace trimmed, so "Good",
    "GOOD", and " good " all become "good". A
    numeric score is mapped only through --scale-map:
    without it the error says to pass --scale-map,
    and with it a number outside every range is an
    error too.
    """
    if raw is None:
        return None, "score is empty"
    cleaned = raw.strip()
    if not cleaned:
        return None, "score is empty"
    lowered = cleaned.lower()
    if lowered in VALID_SCORES:
        return lowered, None
    try:
        number = int(cleaned)
    except ValueError:
        return None, ("score %r is not good, bad, offered, "
                      "or unoffered" % raw)
    if not scale_map:
        return None, ("numeric score %r has an unknown scale, "
                      "pass --scale-map" % raw)
    for low, high, label in scale_map:
        if low <= number <= high:
            return label, None
    return None, ("numeric score %r is outside the "
                  "--scale-map ranges" % raw)


def split_tags(text):
    """Split a tags field on commas or semicolons."""
    if text is None:
        return []
    parts = text.replace(";", ",").split(",")
    return [part.strip() for part in parts if part.strip()]


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def parse_ratings_csv(path, as_of, scale_map):
    """Parse a Zendesk satisfaction-ratings CSV export.

    Returns (rows, findings, notes, columns). Each
    row is a dict with the rating id, ticket id,
    normalized score (or None when the score is
    invalid), raw score, created date, assignee,
    comment, reason, group, channel, priority, tags,
    ticket created and solved dates, and source
    line. Rows with an invalid score get an
    csat.invalid-score error finding and are kept
    with score None, so they never enter the CSAT
    math. A missing required column, a missing
    file, or an unreadable created or solved date
    raises ValueError, which the CLI turns into
    exit code 2. A UTF-8 BOM header is handled, and
    extra columns are ignored.
    """
    try:
        handle = open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    with handle:
        reader = csv.reader(handle)
        return _parse_ratings_reader(reader, path, as_of,
                                     scale_map)


def _parse_ratings_reader(reader, source, as_of, scale_map):
    """Parse rating rows from a csv reader."""
    findings = []
    notes = []
    rows = []
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("%s is empty, no header row found"
                         % source)
    except csv.Error as exc:
        raise ValueError("%s is not a readable CSV file: %s"
                         % (source, exc))
    header = [name.strip() for name in header]
    if header:
        header[0] = header[0].lstrip("\ufeff")
    required = ("rating_id", "ticket_id", "score",
                "created_at", "assignee")
    for column in required:
        if column not in header:
            raise ValueError(
                "%s is missing required column %s (header "
                "is: %s)" % (source, column,
                             ", ".join(header)))
    optional = {}
    for column in ("comment", "reason", "group", "channel",
                   "priority", "tags", "ticket_created_at",
                   "ticket_solved_at", "first_reply_time_min",
                   "full_resolution_time_min", "requester"):
        optional[column] = column in header
    for line_number, row in enumerate(reader, start=2):
        if not row or all(not cell.strip() for cell in row):
            continue
        if len(row) != len(header):
            findings.append(Finding(
                "error", "csat.malformed-row", 1,
                "row %d has %d fields but the header has %d, "
                "so the row was skipped"
                % (line_number, len(row), len(header)),
                [{"rating_id": "row %d" % line_number,
                  "ticket_id": "-", "assignee": "-",
                  "score": "-"}]))
            continue
        cells = dict(zip(header, row))
        raw_created = cells["created_at"]
        created = parse_timestamp(raw_created)
        if raw_created.strip() and created is None:
            raise ValueError(
                "row %d: created_at %r is not a readable date"
                % (line_number, raw_created))
        if not raw_created.strip():
            raise ValueError(
                "row %d: created_at is empty, so the rating "
                "has no date" % line_number)
        solved = None
        if optional["ticket_solved_at"]:
            raw_solved = cells["ticket_solved_at"]
            if raw_solved.strip():
                solved = parse_timestamp(raw_solved)
                if solved is None:
                    raise ValueError(
                        "row %d: ticket_solved_at %r is not a "
                        "readable date" % (line_number,
                                           raw_solved))
        ticket_created = None
        if optional["ticket_created_at"]:
            raw_ticket_created = cells["ticket_created_at"]
            if raw_ticket_created.strip():
                ticket_created = parse_timestamp(
                    raw_ticket_created)
                if ticket_created is None:
                    raise ValueError(
                        "row %d: ticket_created_at %r is not "
                        "a readable date"
                        % (line_number, raw_ticket_created))
        raw_score = cells["score"]
        score, score_error = normalize_score(raw_score,
                                             scale_map)
        record = {
            "rating_id": cells["rating_id"].strip(),
            "ticket_id": cells["ticket_id"].strip(),
            "score": score,
            "raw_score": raw_score.strip(),
            "created_at": created,
            "assignee": cells["assignee"].strip(),
            "comment": (cells["comment"]
                        if optional["comment"] else ""),
            "reason": (cells["reason"]
                       if optional["reason"] else ""),
            "group": (cells["group"]
                      if optional["group"] else ""),
            "channel": (cells["channel"]
                        if optional["channel"] else ""),
            "priority": (cells["priority"]
                         if optional["priority"] else ""),
            "tags": split_tags(cells["tags"])
                    if optional["tags"] else [],
            "ticket_created_at": ticket_created,
            "ticket_solved_at": solved,
            "first_reply_time_min": (
                cells["first_reply_time_min"]
                if optional["first_reply_time_min"] else ""),
            "full_resolution_time_min": (
                cells["full_resolution_time_min"]
                if optional["full_resolution_time_min"]
                else ""),
            "requester": (cells["requester"]
                          if optional["requester"] else ""),
            "line": line_number,
        }
        if score is None:
            findings.append(Finding(
                "error", "csat.invalid-score", 1,
                "%s: %s, so the rating was left out of the "
                "CSAT math" % (record["rating_id"] or
                               "row %d" % line_number,
                               score_error),
                [example_for(record)]))
        rows.append(record)
    return rows, findings, notes, optional


def load_tickets(path, as_of):
    """Load an optional tickets CSV for the follow-up check.

    Returns a dict from ticket id to a dict with
    status, last_reply_at, and reopened_at. A
    missing file or an unreadable reply or reopen
    date raises ValueError, which the CLI turns into
    exit code 2.
    """
    try:
        handle = open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    with handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            raise ValueError("%s is empty, no header row "
                             "found" % path)
        header = [name.strip() for name in header]
        if header:
            header[0] = header[0].lstrip("\ufeff")
        if "ticket_id" not in header:
            raise ValueError(
                "%s is missing required column ticket_id "
                "(header is: %s)" % (path, ", ".join(header)))
        tickets = {}
        for line_number, row in enumerate(reader, start=2):
            if not row or all(not cell.strip() for cell in row):
                continue
            if len(row) != len(header):
                continue
            cells = dict(zip(header, row))
            ticket_id = cells["ticket_id"].strip()
            if not ticket_id:
                continue
            last_reply = None
            if "last_reply_at" in header:
                raw = cells["last_reply_at"]
                if raw.strip():
                    last_reply = parse_timestamp(raw)
                    if last_reply is None:
                        raise ValueError(
                            "tickets row %d: last_reply_at %r "
                            "is not a readable date"
                            % (line_number, raw))
            reopened = None
            if "reopened_at" in header:
                raw = cells["reopened_at"]
                if raw.strip():
                    reopened = parse_timestamp(raw)
                    if reopened is None:
                        raise ValueError(
                            "tickets row %d: reopened_at %r "
                            "is not a readable date"
                            % (line_number, raw))
            tickets[ticket_id] = {
                "status": cells.get("status", "").strip(),
                "last_reply_at": last_reply,
                "reopened_at": reopened,
            }
    return tickets


def dedupe_rows(rows):
    """Keep only the latest rating per ticket id.

    Rows are grouped by ticket id, and the row with
    the latest created date wins; when two rows share
    a date the later row in the file wins. Returns
    (deduped rows, duplicate groups), where each
    duplicate group is the list of rows sharing one
    ticket id, in file order.
    """
    by_ticket = {}
    for row in rows:
        by_ticket.setdefault(row["ticket_id"], []).append(row)
    deduped = []
    duplicate_groups = []
    for ticket_id in sorted(by_ticket):
        group = by_ticket[ticket_id]
        if len(group) > 1:
            duplicate_groups.append(group)
        latest = group[0]
        for row in group[1:]:
            if row["created_at"] >= latest["created_at"]:
                latest = row
        deduped.append(latest)
    deduped.sort(key=lambda row: row["created_at"])
    return deduped, duplicate_groups


def csat_of(rows):
    """Return the CSAT percent of rated rows, or None.

    CSAT is good divided by good plus bad, times 100.
    Returns None when there are no rated rows, so the
    report prints n/a instead of 0 percent.
    """
    good = sum(1 for row in rows if row["score"] == "good")
    bad = sum(1 for row in rows if row["score"] == "bad")
    if good + bad == 0:
        return None
    return good * 100.0 / (good + bad)


def response_rate_of(rows):
    """Return the response rate percent of rows, or None.

    The response rate is rated rows (good plus bad)
    divided by offered rows (good, bad, or offered),
    times 100. Returns None when nothing was
    offered, so the report prints n/a.
    """
    offered = sum(1 for row in rows
                  if row["score"] in OFFERED_SCORES)
    rated = sum(1 for row in rows
                if row["score"] in RATED_SCORES)
    if offered == 0:
        return None
    return rated * 100.0 / offered


def group_key(row, group_by):
    """Return the grouping key for one row and --group-by.

    Assignee groups use the assignee name, with an
    empty assignee reported as "(unassigned)"; group
    and channel use the value or "(no group)" and
    "(no channel)"; tag returns a list, since one
    rating can carry several tags.
    """
    if group_by == "assignee":
        return [row["assignee"] or "(unassigned)"]
    if group_by == "group":
        return [row["group"].strip() or "(no group)"]
    if group_by == "channel":
        return [row["channel"].strip() or "(no channel)"]
    tags = row["tags"]
    return tags if tags else ["(no tag)"]


def audit(deduped, duplicate_groups, as_of, columns,
          tickets=None, csat_warn=DEFAULT_CSAT_WARN,
          csat_error=DEFAULT_CSAT_ERROR,
          response_warn=DEFAULT_RESPONSE_WARN,
          response_error=DEFAULT_RESPONSE_ERROR,
          min_ratings=DEFAULT_MIN_RATINGS,
          agent_min=DEFAULT_AGENT_MIN,
          agent_gap=DEFAULT_AGENT_GAP,
          bad_comment_warn=DEFAULT_BAD_COMMENT_WARN,
          group_by="assignee"):
    """Audit deduped rating rows and return (findings, notes).

    findings from parsing (invalid scores and
    malformed rows) are passed in separately by the
    caller and are not rebuilt here. Checks that
    need a missing optional column are skipped with
    a note, never a failure. The duplicate-ticket
    error is raised here, from the duplicate groups
    found by dedupe_rows, with every row in the
    group listed as an example.
    """
    findings = []
    notes = []
    rated = [row for row in deduped
             if row["score"] in RATED_SCORES]
    good = sum(1 for row in rated if row["score"] == "good")
    bad_rows = [row for row in rated if row["score"] == "bad"]
    team_csat = csat_of(rated)
    response_rate = response_rate_of(deduped)

    for group in duplicate_groups:
        ticket_id = group[0]["ticket_id"]
        findings.append(Finding(
            "error", "csat.duplicate-ticket", len(group),
            "ticket %s was rated %d times, so only the "
            "latest rating counted in the CSAT math; keep "
            "one rating per ticket in the export"
            % (ticket_id, len(group)),
            [example_for(row) for row in group[:5]]))

    if not rated:
        findings.append(Finding(
            "warning", "csat.no-ratings", 1,
            "no ratings in the export are good or bad, so "
            "CSAT is n/a; check the export covers solved "
            "tickets that were actually rated",
            [example_for(row) for row in deduped[:5]]))
    elif team_csat is not None:
        if team_csat < csat_error:
            findings.append(Finding(
                "error", "csat.low-score", 1,
                "team CSAT is %.2f%%, below the %.0f%% error "
                "line; read the bad-rating reasons and "
                "follow up the worst agents first"
                % (team_csat, csat_error),
                [example_for(row) for row in bad_rows[:5]]))
        elif team_csat < csat_warn:
            findings.append(Finding(
                "warning", "csat.low-score", 1,
                "team CSAT is %.2f%%, below the %.0f%% warn "
                "line; read the bad-rating reasons and "
                "follow up the worst agents first"
                % (team_csat, csat_warn),
                [example_for(row) for row in bad_rows[:5]]))

    if response_rate is not None:
        if response_rate < response_error:
            findings.append(Finding(
                "error", "csat.low-response-rate", 1,
                "response rate is %.2f%%, below the %.0f%% "
                "error line; fewer customers are rating at "
                "all, so ask for ratings on more solved "
                "tickets" % (response_rate, response_error)))
        elif response_rate < response_warn:
            findings.append(Finding(
                "warning", "csat.low-response-rate", 1,
                "response rate is %.2f%%, below the %.0f%% "
                "warn line; fewer customers are rating at "
                "all, so ask for ratings on more solved "
                "tickets" % (response_rate, response_warn)))

    if columns["comment"]:
        if bad_rows:
            without = [row for row in bad_rows
                       if not row["comment"].strip()]
            percent = len(without) * 100.0 / len(bad_rows)
            if percent > bad_comment_warn:
                findings.append(Finding(
                    "warning", "csat.bad-without-comment",
                    len(without),
                    "%.1f%% of bad ratings have no comment, "
                    "above the %.0f%% line; ask for a reason "
                    "on the rating form so bad ratings can "
                    "be acted on" % (percent,
                                     bad_comment_warn),
                    [example_for(row) for row in without[:5]]))
    else:
        notes.append("bad-without-comment check skipped "
                     "(no comment column)")

    if columns["reason"]:
        for row in bad_rows:
            if not row["reason"].strip():
                findings.append(Finding(
                    "warning", "csat.bad-without-reason", 1,
                    "bad rating %s has no reason recorded, "
                    "so nobody knows what went wrong; add a "
                    "reason to the rating form"
                    % (row["rating_id"] or row["ticket_id"]),
                    [example_for(row)]))
    else:
        notes.append("bad-without-reason check skipped "
                     "(no reason column)")

    if rated and team_csat is not None:
        by_assignee = {}
        for row in rated:
            name = row["assignee"] or "(unassigned)"
            by_assignee.setdefault(name, []).append(row)
        for name in sorted(by_assignee):
            if name == "(unassigned)":
                continue
            agent_rows = by_assignee[name]
            if len(agent_rows) < agent_min:
                continue
            agent_csat = csat_of(agent_rows)
            if agent_csat is None:
                continue
            gap = team_csat - agent_csat
            if gap >= agent_gap:
                findings.append(Finding(
                    "warning", "csat.agent-outlier", 1,
                    "%s has CSAT %.2f%% on %d rated tickets, "
                    "%.2f points below the team %.2f%%; "
                    "coach this agent first"
                    % (name, agent_csat, len(agent_rows),
                       gap, team_csat),
                    [example_for(row)
                     for row in agent_rows[:5]
                     if row["score"] == "bad"] or
                    [example_for(row) for row in
                     agent_rows[:5]]))

    if rated:
        group_column = {"group": "group",
                        "channel": "channel",
                        "tag": "tags"}.get(group_by)
        if group_column is not None \
                and not columns.get(group_column, False):
            notes.append("group-concentration check skipped "
                         "(no %s column)" % group_column)
        else:
            grouped = {}
            for row in rated:
                for key in group_key(row, group_by):
                    grouped.setdefault(key, []).append(row)
            for key in sorted(grouped):
                members = grouped[key]
                bad_count = sum(1 for row in members
                                if row["score"] == "bad")
                share = (bad_count * 100.0 / len(members)
                         if members else 0.0)
                if (bad_count >= DEFAULT_GROUP_MIN_BAD
                        and share >= DEFAULT_GROUP_BAD_SHARE):
                    findings.append(Finding(
                        "warning", "csat.group-concentration", 1,
                        "%s has %d bad ratings out of %d rated "
                        "(%.1f%% bad), so the problem is "
                        "concentrated there, not spread across "
                        "the team; look at that %s first"
                        % (key, bad_count, len(members), share,
                           group_by),
                        [example_for(row) for row in members[:5]
                         if row["score"] == "bad"]))
    else:
        notes.append("group-concentration check skipped "
                     "(no rated tickets)")

    if columns["ticket_solved_at"]:
        late_limit = timedelta(days=DEFAULT_LATE_DAYS)
        for row in deduped:
            solved = row["ticket_solved_at"]
            if solved is None:
                continue
            if row["created_at"] - solved > late_limit:
                findings.append(Finding(
                    "warning", "csat.late-rating", 1,
                    "rating %s arrived %d days after ticket "
                    "%s was solved, past the %d-day window, "
                    "so the customer rated a stale memory; "
                    "send the rating request sooner"
                    % (row["rating_id"] or row["ticket_id"],
                       (row["created_at"] - solved).days,
                       row["ticket_id"], DEFAULT_LATE_DAYS),
                    [example_for(row)]))
    else:
        notes.append("late-rating check skipped "
                     "(no ticket_solved_at column)")

    expired_limit = timedelta(days=DEFAULT_LATE_DAYS)
    for row in deduped:
        if row["score"] != "offered":
            continue
        if as_of - row["created_at"] > expired_limit:
            findings.append(Finding(
                "info", "csat.offered-expired", 1,
                "offered rating %s is %d days old and still "
                "unanswered, past the %d-day window; it no "
                "longer counts toward the response rate"
                % (row["rating_id"] or row["ticket_id"],
                   (as_of - row["created_at"]).days,
                   DEFAULT_LATE_DAYS),
                [example_for(row)]))

    if columns["comment"]:
        for row in deduped:
            if (row["score"] == "offered"
                    and row["comment"].strip()):
                findings.append(Finding(
                    "warning", "csat.offered-with-comment", 1,
                    "offered rating %s carries a comment "
                    "even though the customer never rated; "
                    "read the comment, it may be feedback "
                    "in disguise"
                    % (row["rating_id"] or row["ticket_id"]),
                    [example_for(row)]))
    else:
        notes.append("offered-with-comment check skipped "
                     "(no comment column)")

    for row in rated:
        if not row["assignee"]:
            findings.append(Finding(
                "warning", "csat.unassigned-rated", 1,
                "rated ticket %s has no assignee, so the "
                "rating cannot be credited to anyone; "
                "assign the ticket before it is solved"
                % row["ticket_id"],
                [example_for(row)]))

    if tickets is None:
        notes.append("follow-up check skipped "
                     "(no tickets file)")
    else:
        for row in bad_rows:
            ticket = tickets.get(row["ticket_id"])
            if ticket is None:
                continue
            replied = (ticket["last_reply_at"] is not None
                       and ticket["last_reply_at"]
                       > row["created_at"])
            reopened = (ticket["reopened_at"] is not None
                        and ticket["reopened_at"]
                        > row["created_at"])
            if not replied and not reopened:
                findings.append(Finding(
                    "warning", "csat.bad-no-followup", 1,
                    "bad-rated ticket %s has no later reply "
                    "or reopen, so the customer was never "
                    "followed up; reply to the ticket"
                    % row["ticket_id"],
                    [example_for(row)]))

    if len(rated) < min_ratings:
        findings.append(Finding(
            "info", "csat.small-sample", 1,
            "only %d rated tickets, below the %d minimum; "
            "small sample, treat with caution"
            % (len(rated), min_ratings)))

    return findings, notes


def summarize(rows, deduped, findings,
              agent_min=DEFAULT_AGENT_MIN,
              agent_gap=DEFAULT_AGENT_GAP,
              csat_warn=DEFAULT_CSAT_WARN):
    """Return the headline counts and tables for the report."""
    rated = [row for row in deduped
             if row["score"] in RATED_SCORES]
    good = sum(1 for row in rated if row["score"] == "good")
    bad = sum(1 for row in rated if row["score"] == "bad")
    offered = sum(1 for row in deduped
                  if row["score"] == "offered")
    unoffered = sum(1 for row in deduped
                    if row["score"] == "unoffered")
    team_csat = csat_of(rated)
    response_rate = response_rate_of(deduped)
    errors = sum(1 for item in findings
                 if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    infos = sum(1 for item in findings
                if item.severity == "info")
    if errors:
        verdict = "FAIL"
    elif warnings:
        verdict = "WARN"
    else:
        verdict = "PASS"

    by_assignee = {}
    for row in deduped:
        name = row["assignee"] or "(unassigned)"
        entry = by_assignee.setdefault(
            name, {"assignee": name, "rated": 0, "good": 0,
                   "bad": 0, "offered": 0})
        if row["score"] in RATED_SCORES:
            entry["rated"] += 1
            if row["score"] == "good":
                entry["good"] += 1
            else:
                entry["bad"] += 1
        elif row["score"] == "offered":
            entry["offered"] += 1
    assignee_table = []
    for entry in by_assignee.values():
        agent_rows = [row for row in rated
                      if (row["assignee"] or "(unassigned)")
                      == entry["assignee"]]
        entry_csat = csat_of(agent_rows)
        entry_response = response_rate_of(
            [row for row in deduped
             if (row["assignee"] or "(unassigned)")
             == entry["assignee"]])
        if entry_csat is not None and team_csat is not None:
            gap = team_csat - entry_csat
            if (entry["assignee"] != "(unassigned)"
                    and entry["rated"] >= agent_min
                    and gap >= agent_gap):
                flag = "OUTLIER"
            elif entry_csat < csat_warn:
                flag = "LOW"
            else:
                flag = "OK"
        else:
            flag = "OK"
        assignee_table.append({
            "assignee": entry["assignee"],
            "rated": entry["rated"],
            "good": entry["good"],
            "bad": entry["bad"],
            "csat": entry_csat,
            "response_rate": entry_response,
            "flag": flag,
        })
    assignee_table.sort(key=lambda entry: (
        -entry["rated"], entry["assignee"]))

    def build_group_table(field):
        grouped = {}
        for row in deduped:
            if field == "group":
                key = row["group"].strip() or "(no group)"
            else:
                key = row["channel"].strip() or "(no channel)"
            entry = grouped.setdefault(
                key, {"name": key, "rated": 0, "good": 0,
                      "bad": 0})
            if row["score"] in RATED_SCORES:
                entry["rated"] += 1
                if row["score"] == "good":
                    entry["good"] += 1
                else:
                    entry["bad"] += 1
        table = []
        for entry in grouped.values():
            bad_share = (entry["bad"] * 100.0 / entry["rated"]
                         if entry["rated"] else None)
            table.append({
                "name": entry["name"],
                "rated": entry["rated"],
                "good": entry["good"],
                "bad": entry["bad"],
                "bad_share": bad_share,
                "csat": csat_of(
                    [row for row in rated
                     if ((row["group"].strip()
                          or "(no group)") if field == "group"
                         else (row["channel"].strip()
                               or "(no channel)"))
                     == entry["name"]]),
            })
        table.sort(key=lambda entry: (
            -entry["bad"], -entry["rated"], entry["name"]))
        return table

    reasons = {}
    for row in rated:
        if row["score"] != "bad":
            continue
        reason = row["reason"].strip()
        if not reason:
            continue
        reasons[reason] = reasons.get(reason, 0) + 1
    reason_table = [{"reason": reason, "count": count}
                    for reason, count in sorted(
                        reasons.items(),
                        key=lambda item: (-item[1], item[0]))]

    created_dates = [row["created_at"] for row in rows]
    return {
        "rows_read": len(rows),
        "tickets": len(deduped),
        "offered": offered + len(rated),
        "rated": len(rated),
        "good": good,
        "bad": bad,
        "unoffered": unoffered,
        "csat": team_csat,
        "response_rate": response_rate,
        "verdict": verdict,
        "findings": len(findings),
        "errors": errors,
        "warnings": warnings,
        "infos": infos,
        "date_min": min(created_dates) if created_dates else None,
        "date_max": max(created_dates) if created_dates else None,
        "by_assignee": assignee_table,
        "by_group": build_group_table("group"),
        "by_channel": build_group_table("channel"),
        "bad_reasons": reason_table,
    }


def pct_text(value):
    """Format a percent or n/a."""
    if value is None:
        return "n/a"
    return "%.2f%%" % value


def render_text(source, as_of, summary, findings, notes,
                columns):
    """Render the text report."""
    lines = []
    lines.append("zendesk-csat-doctor %s" % __version__)
    lines.append("file: %s" % source)
    lines.append("rows read: %d" % summary["rows_read"])
    lines.append("as-of: %s" % as_of.strftime("%Y-%m-%d"))
    if summary["date_min"] is not None:
        lines.append("date range: %s to %s"
                     % (summary["date_min"].strftime("%Y-%m-%d"),
                        summary["date_max"].strftime("%Y-%m-%d")))
    lines.append("")
    lines.append("Headline:")
    lines.append("%-14s %6s" % ("offered", summary["offered"]))
    lines.append("%-14s %6d" % ("rated", summary["rated"]))
    lines.append("%-14s %6d" % ("good", summary["good"]))
    lines.append("%-14s %6d" % ("bad", summary["bad"]))
    lines.append("%-14s %6d" % ("unoffered",
                                summary["unoffered"]))
    lines.append("%-14s %6s" % ("CSAT",
                                pct_text(summary["csat"])))
    lines.append("%-14s %6s" % ("response rate",
                                pct_text(
                                    summary["response_rate"])))
    lines.append("%-14s %6s" % ("verdict",
                                summary["verdict"]))
    lines.append("")
    lines.append("By assignee:")
    lines.append("%-14s %5s %5s %5s %8s %8s %-7s"
                 % ("assignee", "rated", "good", "bad",
                    "CSAT", "response", "flag"))
    for entry in summary["by_assignee"]:
        lines.append("%-14s %5d %5d %5d %8s %8s %-7s"
                     % (entry["assignee"][:14],
                        entry["rated"], entry["good"],
                        entry["bad"],
                        pct_text(entry["csat"]),
                        pct_text(entry["response_rate"]),
                        entry["flag"]))
    lines.append("")
    lines.append("By group (bad count desc):")
    lines.append("%-14s %5s %5s %5s %9s %8s"
                 % ("group", "rated", "good", "bad",
                    "bad share", "CSAT"))
    for entry in summary["by_group"]:
        lines.append("%-14s %5d %5d %5d %9s %8s"
                     % (entry["name"][:14], entry["rated"],
                        entry["good"], entry["bad"],
                        pct_text(entry["bad_share"]),
                        pct_text(entry["csat"])))
    lines.append("")
    lines.append("By channel (bad count desc):")
    lines.append("%-14s %5s %5s %5s %9s %8s"
                 % ("channel", "rated", "good", "bad",
                    "bad share", "CSAT"))
    for entry in summary["by_channel"]:
        lines.append("%-14s %5d %5d %5d %9s %8s"
                     % (entry["name"][:14], entry["rated"],
                        entry["good"], entry["bad"],
                        pct_text(entry["bad_share"]),
                        pct_text(entry["csat"])))
    if columns["reason"]:
        lines.append("")
        lines.append("Bad-rating reasons:")
        lines.append("%-30s %5s" % ("reason", "count"))
        for entry in summary["bad_reasons"]:
            lines.append("%-30s %5d"
                         % (entry["reason"][:30],
                            entry["count"]))
    lines.append("")
    lines.append("Findings: %d (%d errors, %d warnings, %d "
                 "info)" % (summary["findings"],
                            summary["errors"],
                            summary["warnings"],
                            summary["infos"]))
    for item in findings:
        lines.append("")
        lines.append(str(item))
        for example in item.examples[:5]:
            lines.append("    rating %s, ticket %s, %s, %s"
                         % (example["rating_id"] or "-",
                            example["ticket_id"],
                            example["assignee"],
                            example["score"]))
    if notes:
        lines.append("")
        lines.append("Notes:")
        for note in notes:
            lines.append("  - %s" % note)
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All ratings clean.")
    return "\n".join(lines) + "\n"


def render_json(source, as_of, summary, findings, notes):
    """Render the JSON report."""
    report = dict(summary)
    report["file"] = source
    report["as_of"] = as_of.strftime("%Y-%m-%d")
    if summary["date_min"] is not None:
        report["date_min"] = summary["date_min"].strftime(
            "%Y-%m-%d %H:%M")
        report["date_max"] = summary["date_max"].strftime(
            "%Y-%m-%d %H:%M")
    report["date_min"] = report.get("date_min")
    report["date_max"] = report.get("date_max")
    for entry in report["by_assignee"]:
        entry["csat"] = (round(entry["csat"], 2)
                         if entry["csat"] is not None else None)
        entry["response_rate"] = (
            round(entry["response_rate"], 2)
            if entry["response_rate"] is not None else None)
    for entry in report["by_group"] + report["by_channel"]:
        entry["bad_share"] = (round(entry["bad_share"], 2)
                              if entry["bad_share"] is not None
                              else None)
        entry["csat"] = (round(entry["csat"], 2)
                         if entry["csat"] is not None else None)
    report["csat"] = (round(report["csat"], 2)
                      if report["csat"] is not None else None)
    report["response_rate"] = (
        round(report["response_rate"], 2)
        if report["response_rate"] is not None else None)
    report["findings"] = [item.as_dict() for item in findings]
    report["notes"] = notes
    return json.dumps(report, indent=2) + "\n"


def parse_as_of(text):
    """Parse an --as-of date into an aware datetime, or None."""
    if text is None:
        return datetime.now(timezone.utc)
    return parse_timestamp(text)


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="zendesk-csat-doctor",
        description="Audit a Zendesk satisfaction-ratings "
                    "CSV export for CSAT problems: invalid "
                    "scores, duplicate ratings, low CSAT or "
                    "response rate, agent outliers, and bad "
                    "ratings with no comment, reason, or "
                    "follow-up.")
    parser.add_argument("csv_file",
                        help="Zendesk satisfaction-ratings "
                        "CSV to audit")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on "
                        "warnings")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--as-of", default=None,
                        help="date to compare offered and "
                        "late ratings against, for example "
                        "2026-12-10 (default: today)")
    parser.add_argument("--min-ratings", type=int,
                        default=DEFAULT_MIN_RATINGS,
                        help="fewer than this many rated "
                        "tickets is a small sample "
                        "(default: 10)")
    parser.add_argument("--csat-warn", type=float,
                        default=DEFAULT_CSAT_WARN,
                        help="warn when team CSAT is below "
                        "this percent (default: 85)")
    parser.add_argument("--csat-error", type=float,
                        default=DEFAULT_CSAT_ERROR,
                        help="error when team CSAT is below "
                        "this percent (default: 70)")
    parser.add_argument("--response-warn", type=float,
                        default=DEFAULT_RESPONSE_WARN,
                        help="warn when the response rate is "
                        "below this percent (default: 20)")
    parser.add_argument("--response-error", type=float,
                        default=DEFAULT_RESPONSE_ERROR,
                        help="error when the response rate is "
                        "below this percent (default: 10)")
    parser.add_argument("--agent-min", type=int,
                        default=DEFAULT_AGENT_MIN,
                        help="an assignee needs at least this "
                        "many rated tickets to be an outlier "
                        "(default: 10)")
    parser.add_argument("--agent-gap", type=float,
                        default=DEFAULT_AGENT_GAP,
                        help="an assignee this many CSAT "
                        "points below the team is an outlier "
                        "(default: 15)")
    parser.add_argument("--bad-comment-warn", type=float,
                        default=DEFAULT_BAD_COMMENT_WARN,
                        help="warn when more than this percent "
                        "of bad ratings have no comment "
                        "(default: 50)")
    parser.add_argument("--group-by",
                        choices=("assignee", "group",
                                 "channel", "tag"),
                        default="assignee",
                        help="field the group-concentration "
                        "check groups by (default: assignee)")
    parser.add_argument("--tickets", default=None,
                        help="optional tickets CSV "
                        "(ticket_id, status, last_reply_at, "
                        "reopened_at) for the bad-no-followup "
                        "check")
    parser.add_argument("--scale-map", default=None,
                        help="map numeric scores, for example "
                        "1-3:bad,4-5:good")
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    for name, value in (
            ("--min-ratings", args.min_ratings),
            ("--agent-min", args.agent_min)):
        if value < 0:
            print("error: %s must be at least 0"
                  % name, file=sys.stderr)
            return 2
    for name, value in (
            ("--csat-warn", args.csat_warn),
            ("--csat-error", args.csat_error),
            ("--response-warn", args.response_warn),
            ("--response-error", args.response_error),
            ("--agent-gap", args.agent_gap),
            ("--bad-comment-warn", args.bad_comment_warn)):
        if value < 0 or value > 100:
            print("error: %s must be between 0 and 100"
                  % name, file=sys.stderr)
            return 2
    if args.csat_error > args.csat_warn:
        print("error: --csat-error must not be above "
              "--csat-warn", file=sys.stderr)
        return 2
    if args.response_error > args.response_warn:
        print("error: --response-error must not be above "
              "--response-warn", file=sys.stderr)
        return 2
    scale_map = None
    if args.scale_map is not None:
        try:
            scale_map = parse_scale_map(args.scale_map)
        except ValueError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    try:
        rows, parse_findings, _notes, columns = \
            parse_ratings_csv(args.csv_file, as_of, scale_map)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    tickets = None
    if args.tickets is not None:
        try:
            tickets = load_tickets(args.tickets, as_of)
        except ValueError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
    deduped, duplicate_groups = dedupe_rows(rows)
    findings, notes = audit(
        deduped, duplicate_groups, as_of, columns,
        tickets=tickets, csat_warn=args.csat_warn,
        csat_error=args.csat_error,
        response_warn=args.response_warn,
        response_error=args.response_error,
        min_ratings=args.min_ratings,
        agent_min=args.agent_min, agent_gap=args.agent_gap,
        bad_comment_warn=args.bad_comment_warn,
        group_by=args.group_by)
    findings = parse_findings + findings
    summary = summarize(rows, deduped, findings,
                        agent_min=args.agent_min,
                        agent_gap=args.agent_gap,
                        csat_warn=args.csat_warn)
    if args.json:
        report = render_json(args.csv_file, as_of, summary,
                             findings, notes)
    else:
        report = render_text(args.csv_file, as_of, summary,
                             findings, notes, columns)
    if args.out is not None:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(report)
        except OSError as exc:
            print("error: cannot write %s: %s"
                  % (args.out, exc), file=sys.stderr)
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
