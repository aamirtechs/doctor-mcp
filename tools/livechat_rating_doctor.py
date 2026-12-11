"""LiveChat chat ratings audit CLI.

Reads a LiveChat chat ratings CSV export and audits every
chat for rating problems: bad-rated chats with no follow-up
note past the follow-up window, bad ratings clustered on
one agent or group, chats with a long first response and a
bad rating, long chats that were never rated, and good
ratings whose comment complains anyway. It also reports
per-agent CSAT and rating response rate tables, so a support
lead can see which agents earn ratings, which agents collect
the bad ones, and where the unrated long chats pile up.

Each problem is a finding with a chat id, a rule name, a
severity (error or warning), and a message. Errors are
overdue bad-rating follow-ups and broken data; warnings are
patterns worth investigating. --check exits 1 when any error
is found, and --strict also fails on warnings.

CSAT is the share of rated chats that are good, as a
percentage. The rating response rate is the share of chats
that were rated at all. Both are reported overall and per
agent and per group.

Timestamps are parsed defensively. A bad timestamp is
reported as a finding and the row is still audited on the
fields that did parse, so one bad row never crashes the run.

Zero dependencies, Python 3.10 or newer, standard library only.

Usage:
    python3 livechat_rating_doctor.py examples/sample.csv
    python3 livechat_rating_doctor.py ratings.csv --json --check
    python3 livechat_rating_doctor.py ratings.csv --as-of 2026-12-02
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_FOLLOWUP_DAYS = 1
DEFAULT_MIN_DURATION = 600
DEFAULT_SLOW_RESPONSE = 300
DEFAULT_CLUSTER_MIN = 3

NO_NOTE_VALUES = {"", "no", "false", "none", "n/a", "na", "-", "0"}

COMPLAINT_WORDS = (
    "terrible", "awful", "horrible", "rude", "useless",
    "unhelpful", "worst", "angry", "frustrated", "frustrating",
    "disappointed", "never again", "cancel", "refund",
    "complaint", "waste of time", "poor service", "bad service",
    "slow",
)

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
    """One audit finding for one chat, or for the chat set."""

    def __init__(self, chat, rule, severity, message):
        self.chat = chat
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"chat": self.chat, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.chat, self.message)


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


def parse_seconds(text):
    """Parse a seconds value into an int, or None if invalid.

    Accepts whole numbers and whole-number decimals such as
    "600.0". An empty string returns None, meaning the field
    was not recorded. A negative value is invalid, since a
    duration or a first response cannot be below zero.
    """
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        value = float(text)
    except ValueError:
        return None
    if value != int(value):
        return None
    return int(value)


def parse_rating(text):
    """Parse a rating into good, bad, or unrated, or None.

    Accepts good, bad, and unrated, plus positive and negative
    as synonyms for good and bad. An empty rating means the
    chat was never rated. Anything else is invalid.
    """
    if text is None:
        return "unrated"
    text = text.strip().lower()
    if text in ("", "unrated", "none", "no rating"):
        return "unrated"
    if text in ("good", "positive"):
        return "good"
    if text in ("bad", "negative"):
        return "bad"
    return None


def has_followup_note(chat):
    """Return True when the chat carries a follow-up note."""
    return chat["followup_note"].strip().lower() not in NO_NOTE_VALUES


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def parse_tags(text):
    """Split a tags field into a list of tags.

    Tags are separated by semicolons, pipes, or commas, in that
    order of preference. Empty entries are dropped. Returns an
    empty list for an empty field.
    """
    if text is None:
        return []
    text = text.strip()
    if not text:
        return []
    for separator in (";", "|", ","):
        if separator in text:
            return [part.strip() for part in text.split(separator)
                    if part.strip()]
    return [text]


def complaint_words_found(comment):
    """Return the complaint words present in a comment.

    Matching is case-insensitive and by substring, so "rude"
    matches "Rude agent". Returns the matched words in the
    order they appear in the complaint word list.
    """
    lowered = comment.lower()
    return [word for word in COMPLAINT_WORDS if word in lowered]


def parse_csv(path, as_of):
    """Parse a LiveChat chat ratings CSV export.

    Returns (chats, findings). Each chat is a dict with the id,
    agent, group, parsed start time, duration and first
    response in seconds, rating, rating comment, tags, and
    follow-up note. Rows with the wrong number of fields are
    reported as malformed-row errors and skipped, never a
    crash. A UTF-8 BOM header is handled. Extra columns are
    ignored.
    """
    findings = []
    chats = []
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
        id_column = find_column(header, ("chat_id", "id", "chat"))
        if id_column is None:
            raise ValueError(
                "%s has no chat_id or id column (header is: %s)"
                % (path, ", ".join(header)))
        agent_column = find_column(header, ("agent", "agent_name"))
        if agent_column is None:
            raise ValueError(
                "%s has no agent column (header is: %s)"
                % (path, ", ".join(header)))
        group_column = find_column(
            header, ("group", "team", "group_name"))
        started_column = find_column(
            header, ("started_at", "started", "chat_started",
                     "start_date", "started_date", "date"))
        if started_column is None:
            raise ValueError(
                "%s has no started_at column (header is: %s)"
                % (path, ", ".join(header)))
        duration_column = find_column(
            header, ("duration_seconds", "duration", "duration_secs",
                     "duration_sec"))
        rating_column = find_column(header, ("rating", "rate"))
        comment_column = find_column(
            header, ("rating_comment", "comment", "rating_text"))
        tags_column = find_column(header, ("tags", "tag"))
        first_response_column = find_column(
            header, ("first_response_seconds", "first_response",
                     "first_response_secs", "first_response_sec",
                     "first_response_time"))
        followup_column = find_column(
            header, ("followup_note", "follow_up_note", "followup",
                     "follow_up", "followup_notes"))
        seen_ids = set()
        for line_number, row in enumerate(reader, start=2):
            if not row or all(not cell.strip() for cell in row):
                continue
            if len(row) != len(header):
                findings.append(Finding(
                    "row %d" % line_number, "malformed-row", "error",
                    "row has %d fields but the header has %d, "
                    "so the row was skipped" % (len(row), len(header))))
                continue
            cells = dict(zip(header, (cell.strip() for cell in row)))
            chat_id = cells[id_column] or "row %d" % line_number
            if chat_id in seen_ids:
                findings.append(Finding(
                    chat_id, "duplicate-chat-id", "error",
                    "chat id appears more than once in the export"))
            else:
                seen_ids.add(chat_id)
            chat = {"id": chat_id,
                    "agent": cells[agent_column],
                    "group": (cells[group_column]
                              if group_column else ""),
                    "started_at": None,
                    "duration_seconds": None,
                    "rating": "unrated",
                    "rating_comment": (cells[comment_column]
                                       if comment_column else ""),
                    "tags": (parse_tags(cells[tags_column])
                             if tags_column else []),
                    "first_response_seconds": None,
                    "followup_note": (cells[followup_column]
                                      if followup_column else ""),
                    "line": line_number}
            if not chat["agent"]:
                findings.append(Finding(
                    chat_id, "missing-agent", "error",
                    "agent is empty, so the chat cannot be "
                    "attributed to anyone"))
            started_raw = cells[started_column]
            if not started_raw:
                findings.append(Finding(
                    chat_id, "missing-timestamp", "error",
                    "started_at is empty, so the chat has no "
                    "start date to measure against"))
            else:
                chat["started_at"] = parse_timestamp(started_raw)
                if chat["started_at"] is None:
                    findings.append(Finding(
                        chat_id, "invalid-timestamp", "error",
                        "started_at %r is not a readable date"
                        % started_raw))
                elif chat["started_at"] > as_of:
                    findings.append(Finding(
                        chat_id, "future-timestamp", "error",
                        "started_at %s is after the as-of date %s"
                        % (chat["started_at"].strftime(
                            "%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M"))))
            if duration_column is not None:
                raw = cells[duration_column]
                if raw:
                    parsed = parse_seconds(raw)
                    if parsed is None or parsed < 0:
                        findings.append(Finding(
                            chat_id, "invalid-duration", "error",
                            "duration_seconds %r is not a whole "
                            "number of zero or more seconds" % raw))
                    else:
                        chat["duration_seconds"] = parsed
            if rating_column is not None:
                raw = cells[rating_column]
                parsed = parse_rating(raw)
                if parsed is None:
                    findings.append(Finding(
                        chat_id, "invalid-rating", "error",
                        "rating %r is not good, bad, or unrated"
                        % raw))
                else:
                    chat["rating"] = parsed
            if first_response_column is not None:
                raw = cells[first_response_column]
                if raw:
                    parsed = parse_seconds(raw)
                    if parsed is None or parsed < 0:
                        findings.append(Finding(
                            chat_id, "invalid-first-response",
                            "error",
                            "first_response_seconds %r is not a "
                            "whole number of zero or more seconds"
                            % raw))
                    else:
                        chat["first_response_seconds"] = parsed
            duration = chat["duration_seconds"]
            first_response = chat["first_response_seconds"]
            if duration is not None and first_response is not None \
                    and first_response > duration:
                findings.append(Finding(
                    chat_id, "first-response-after-end", "error",
                    "first_response_seconds is %d but the chat "
                    "lasted only %d seconds, so the first "
                    "response cannot have come after the chat "
                    "ended" % (first_response, duration)))
            chats.append(chat)
    return chats, findings


def plural(count, singular, plural_form=None):
    """Return "1 chat" or "3 chats" style text for a count."""
    if count == 1:
        return "1 " + singular
    return "%d %s" % (count, plural_form or singular + "s")


def days_between(start, end):
    """Return the days from start to end as a float."""
    return (end - start).total_seconds() / 86400.0


def audit(chats, followup_days=DEFAULT_FOLLOWUP_DAYS,
          min_duration=DEFAULT_MIN_DURATION,
          slow_response=DEFAULT_SLOW_RESPONSE,
          cluster_min=DEFAULT_CLUSTER_MIN, as_of=None):
    """Audit a parsed chat list and return a list of findings."""
    if as_of is None:
        as_of = datetime.now(timezone.utc)
    findings = []
    for chat in chats:
        chat_id = chat["id"]
        started = chat["started_at"]
        duration = chat["duration_seconds"]
        first_response = chat["first_response_seconds"]
        rating = chat["rating"]
        comment = chat["rating_comment"]

        if rating == "bad" and not has_followup_note(chat):
            if started is not None:
                age = days_between(started, as_of)
                if age > followup_days:
                    findings.append(Finding(
                        chat_id, "bad-rating-no-followup", "error",
                        "bad rating is %.1f days old with no "
                        "follow-up note, past the %d day "
                        "follow-up window"
                        % (age, followup_days)))
        if first_response is not None \
                and first_response > slow_response \
                and rating == "bad":
            findings.append(Finding(
                chat_id, "slow-first-response-bad-rating", "warning",
                "first response took %d seconds (over %d) and "
                "the chat was rated bad"
                % (first_response, slow_response)))
        if rating == "unrated" and duration is not None \
                and duration > min_duration:
            findings.append(Finding(
                chat_id, "unrated-long-chat", "warning",
                "chat lasted %d seconds (over %d) and was "
                "never rated, so a long conversation left no "
                "feedback" % (duration, min_duration)))
        if rating == "good" and comment:
            words = complaint_words_found(comment)
            if words:
                findings.append(Finding(
                    chat_id, "good-rating-complaint-comment",
                    "warning",
                    "chat was rated good but the comment says "
                    "%s, so the rating and the comment disagree"
                    % ", ".join('"%s"' % word for word in words)))
    bad_by_agent = {}
    bad_by_group = {}
    for chat in chats:
        if chat["rating"] != "bad":
            continue
        if chat["agent"]:
            bad_by_agent[chat["agent"]] = \
                bad_by_agent.get(chat["agent"], 0) + 1
        if chat["group"]:
            bad_by_group[chat["group"]] = \
                bad_by_group.get(chat["group"], 0) + 1
    for agent in sorted(bad_by_agent):
        count = bad_by_agent[agent]
        if count >= cluster_min:
            findings.append(Finding(
                "agent:%s" % agent, "bad-rating-cluster-agent",
                "warning",
                "%s collected %s, so bad ratings are "
                "clustering on one agent" % (agent, plural(count,
                                                         "bad rating"))))
    for group in sorted(bad_by_group):
        count = bad_by_group[group]
        if count >= cluster_min:
            findings.append(Finding(
                "group:%s" % group, "bad-rating-cluster-group",
                "warning",
                "%s collected %s, so bad ratings are "
                "clustering on one group" % (group, plural(count,
                                                          "bad rating"))))
    return findings


def summarize(chats, findings, as_of):
    """Return the summary counts for a chat list and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    rule_counts = {}
    for item in findings:
        rule_counts[item.rule] = rule_counts.get(item.rule, 0) + 1
    rated = [chat for chat in chats if chat["rating"] != "unrated"]
    good = [chat for chat in chats if chat["rating"] == "good"]
    bad = [chat for chat in chats if chat["rating"] == "bad"]
    unrated = [chat for chat in chats
               if chat["rating"] == "unrated"]
    durations = [chat["duration_seconds"] for chat in chats
                 if chat["duration_seconds"] is not None]
    first_responses = [chat["first_response_seconds"] for chat in chats
                       if chat["first_response_seconds"] is not None]

    def build_table(key):
        """Build a per-agent or per-group CSAT table."""
        rows = {}
        for chat in chats:
            name = chat[key] or "(no %s)" % key
            row = rows.setdefault(name, {
                key: name, "chats": 0, "rated": 0, "good": 0,
                "bad": 0, "unrated": 0})
            row["chats"] += 1
            if chat["rating"] == "good":
                row["rated"] += 1
                row["good"] += 1
            elif chat["rating"] == "bad":
                row["rated"] += 1
                row["bad"] += 1
            else:
                row["unrated"] += 1
        table = []
        for row in sorted(rows.values(), key=lambda item: item[key]):
            rated_count = row["rated"]
            table.append({
                key: row[key],
                "chats": row["chats"],
                "rated": rated_count,
                "good": row["good"],
                "bad": row["bad"],
                "unrated": row["unrated"],
                "csat_pct": (round(100.0 * row["good"] / rated_count, 1)
                             if rated_count else None),
                "response_rate_pct": (
                    round(100.0 * rated_count / row["chats"], 1)
                    if row["chats"] else None)})
        return table

    total = len(chats)
    rated_count = len(rated)
    return {"chats": total,
            "rated": rated_count,
            "good": len(good),
            "bad": len(bad),
            "unrated": len(unrated),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "bad_no_followup": rule_counts.get(
                "bad-rating-no-followup", 0),
            "agent_clusters": rule_counts.get(
                "bad-rating-cluster-agent", 0),
            "group_clusters": rule_counts.get(
                "bad-rating-cluster-group", 0),
            "slow_bad": rule_counts.get(
                "slow-first-response-bad-rating", 0),
            "unrated_long": rule_counts.get("unrated-long-chat", 0),
            "good_complaint": rule_counts.get(
                "good-rating-complaint-comment", 0),
            "avg_duration": (round(sum(durations) / len(durations), 1)
                             if durations else None),
            "avg_first_response": (
                round(sum(first_responses) / len(first_responses), 1)
                if first_responses else None),
            "csat_pct": (round(100.0 * len(good) / rated_count, 1)
                         if rated_count else None),
            "response_rate_pct": (
                round(100.0 * rated_count / total, 1)
                if total else None),
            "per_agent": build_table("agent"),
            "per_group": build_table("group")}


def format_table(table, key):
    """Format a per-agent or per-group table for text output."""
    lines = ["%-12s %5s %5s %4s %4s %7s %6s %6s"
             % (key, "chats", "rated", "good", "bad",
                "unrated", "csat%", "resp%")]
    for row in table:
        csat = ("%.1f" % row["csat_pct"]
                if row["csat_pct"] is not None else "-")
        resp = ("%.1f" % row["response_rate_pct"]
                if row["response_rate_pct"] is not None else "-")
        lines.append("%-12s %5d %5d %4d %4d %7d %6s %6s"
                     % (row[key], row["chats"], row["rated"],
                        row["good"], row["bad"], row["unrated"],
                        csat, resp))
    return lines


def render_text(chats, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Chats: %(chats)d, rated: %(rated)d, good: "
                 "%(good)d, bad: %(bad)d, unrated: %(unrated)d, "
                 "findings: %(findings)d, errors: %(errors)d, "
                 "warnings: %(warnings)d" % summary)
    lines.append("Bad ratings with no follow-up: "
                 "%(bad_no_followup)d, agent clusters: "
                 "%(agent_clusters)d, group clusters: "
                 "%(group_clusters)d, slow first response with "
                 "bad rating: %(slow_bad)d" % summary)
    lines.append("Unrated long chats: %(unrated_long)d, good "
                 "ratings with complaint comments: "
                 "%(good_complaint)d" % summary)
    avg_duration = ("%.1f" % summary["avg_duration"]
                    if summary["avg_duration"] is not None else "-")
    avg_response = ("%.1f" % summary["avg_first_response"]
                    if summary["avg_first_response"] is not None
                    else "-")
    csat = ("%.1f" % summary["csat_pct"]
            if summary["csat_pct"] is not None else "-")
    resp = ("%.1f" % summary["response_rate_pct"]
            if summary["response_rate_pct"] is not None else "-")
    lines.append("Average duration: %s seconds, average first "
                 "response: %s seconds" % (avg_duration, avg_response))
    lines.append("CSAT: %s%% good of rated chats, rating response "
                 "rate: %s%% of chats rated" % (csat, resp))
    lines.append("")
    lines.append("Per-agent summary:")
    lines.extend(format_table(summary["per_agent"], "agent"))
    lines.append("")
    lines.append("Per-group summary:")
    lines.extend(format_table(summary["per_group"], "group"))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("Ratings are clean.")
    return "\n".join(lines) + "\n"


def render_json(chats, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="livechat-rating-doctor",
        description="Audit a LiveChat chat ratings CSV export "
                    "for overdue bad-rating follow-ups, bad "
                    "rating clusters, slow first responses with "
                    "bad ratings, long unrated chats, and good "
                    "ratings with complaint comments.")
    parser.add_argument("csv_file", help="chat ratings CSV export "
                                         "to audit")
    parser.add_argument("--followup-days", type=int,
                        default=DEFAULT_FOLLOWUP_DAYS,
                        help="a bad rating older than this many "
                        "days with no follow-up note is overdue "
                        "(default: %d)" % DEFAULT_FOLLOWUP_DAYS)
    parser.add_argument("--min-duration", type=int,
                        default=DEFAULT_MIN_DURATION,
                        help="an unrated chat longer than this "
                        "many seconds is flagged "
                        "(default: %d)" % DEFAULT_MIN_DURATION)
    parser.add_argument("--slow-response", type=int,
                        default=DEFAULT_SLOW_RESPONSE,
                        help="a first response slower than this "
                        "many seconds counts as slow "
                        "(default: %d)" % DEFAULT_SLOW_RESPONSE)
    parser.add_argument("--cluster-min", type=int,
                        default=DEFAULT_CLUSTER_MIN,
                        help="an agent or group with at least this "
                        "many bad ratings counts as a cluster "
                        "(default: %d)" % DEFAULT_CLUSTER_MIN)
    parser.add_argument("--as-of", default=None,
                        help="date to compare timestamps against, "
                        "for example 2026-12-02 (default: now)")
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
    if args.followup_days < 0:
        print("error: --followup-days must be at least 0",
              file=sys.stderr)
        return 2
    if args.min_duration < 0:
        print("error: --min-duration must be at least 0",
              file=sys.stderr)
        return 2
    if args.slow_response < 0:
        print("error: --slow-response must be at least 0",
              file=sys.stderr)
        return 2
    if args.cluster_min < 1:
        print("error: --cluster-min must be at least 1",
              file=sys.stderr)
        return 2
    if args.as_of is None:
        as_of = datetime.now(timezone.utc)
    else:
        as_of = parse_timestamp(args.as_of)
        if as_of is None:
            print("error: --as-of %r is not a readable date"
                  % args.as_of, file=sys.stderr)
            return 2
    try:
        chats, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(chats,
                          followup_days=args.followup_days,
                          min_duration=args.min_duration,
                          slow_response=args.slow_response,
                          cluster_min=args.cluster_min,
                          as_of=as_of))
    summary = summarize(chats, findings, as_of)
    if args.json:
        report = render_json(chats, findings, summary)
    else:
        report = render_text(chats, findings, summary)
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
