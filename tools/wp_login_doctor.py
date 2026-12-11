"""WordPress login activity audit CLI.

Reads a WordPress login activity CSV export (one row per
login event: timestamp, username, result, IP address,
user agent, country, role, failure reason, event type)
and audits it for the login abuse patterns that
WordPress hardening guides and security plugins flag:
brute-force bursts from one IP, credential stuffing
from one IP across many usernames, password spraying
of one username from many IPs, a successful login
preceded by many failures, failures against usernames
that do not exist, successful admin logins outside
business hours or on weekends, successful logins from
an IP never seen before for that user, and IPs that
kept failing after a lockout event without being
blocked, plus bad data such as malformed rows, bad
timestamps, and unknown result values, with
risk-ranked per-IP and per-username offender tables
and totals for successes, failures, lockouts, and
distinct IPs.

WordPress powers about 39 percent of all websites,
and login abuse is the most common attack against it:
Wordfence alone blocks millions of brute-force and
credential stuffing attempts every day, and the
wp-login.php endpoint is probed on nearly every
public WordPress site. Security plugins such as
Wordfence, Limit Login Attempts Reloaded, and
Wordfence Login Security run live inside WordPress
and need site access, so this tool audits the login
activity offline, before anything is changed, and
ranks which IPs and usernames are the risk.

Each problem is a finding with a subject (an IP
address, a username, or a row number), a rule name,
a severity (error or warning), and a message. Errors
are brute-force bursts, credential stuffing,
password spraying, success after failures, failures
against unknown usernames, and lockout aftermath;
warnings are admin logins outside business hours
and logins from a new IP. --check exits 1 when any
error is found, and --strict also fails on warnings.

Judgment calls, all documented here and in the README
and CHANGELOG:

* A brute-force burst is an IP with at least
  --burst-count (default 10) failures inside any
  --burst-minutes (default 60) minute window. The
  window is (t - burst-minutes, t], so a failure
  exactly --burst-minutes before the last failure in
  the window is outside it and does not count. One
  finding is reported per IP, for the window with the
  most failures.
* Credential stuffing is an IP trying at least
  --stuffing-users (default 5) distinct usernames
  among its failures inside any --burst-minutes
  window, using the same window edge rule. One
  finding is reported per IP, for the window with the
  most distinct usernames.
* Password spraying is one username tried from at
  least --spray-ips (default 5) distinct IPs among
  its failures inside any --spray-hours (default 24)
  hour window, using the same window edge rule: an
  IP whose only failure is exactly --spray-hours
  before the last failure in the window is outside
  it. One finding is reported per username, for the
  window with the most distinct IPs.
* Success after failures is a successful login
  preceded by at least 10 failures for the same
  username, from any IP, in the 24 hours before the
  success. Failures exactly 24 hours before the
  success are outside the window. One finding is
  reported per success event. The threshold of 10 is
  fixed, matching the brute-force default.
* Failures against usernames that do not exist are
  checked against an optional --users-file of real
  usernames, one per line, compared case-insensitively.
  Without it, only failures against a built-in probe
  list (admin, administrator, test, root, user) are
  flagged, because those are the names bots try first
  and a site cannot know its real users from the
  export alone. With the file, the file is the
  authority: any failing username not in the file is
  flagged, including the probe names when they are
  not in the file. Only failures are flagged, never
  successes or lockouts. One finding is reported per
  distinct unknown username, with its failure count.
* An admin login outside business hours is a
  successful login by a user whose role is
  administrator (or admin) outside --business-hours
  (default 08:00-18:00) or on a Saturday or Sunday.
  Business hours are start-inclusive and
  end-exclusive, so 08:00 passes and 18:00 warns.
  Times are read as recorded in the export, with a
  naive timestamp read as UTC. One finding is
  reported per success event.
* A new IP login is a successful login from an IP
  that never appeared in any earlier event for that
  user, when the user already has earlier events
  from a different IP. The very first event for a
  user never triggers it, since there is no baseline
  yet. Earlier means earlier in time, with file order
  breaking ties. Failures and lockouts count as
  earlier events for the baseline. One finding is
  reported per success event.
* Lockout aftermath is an IP with at least 3
  failures in the 60 minutes after a lockout event,
  meaning the lockout did not block the IP. A
  failure exactly 60 minutes after the lockout is
  inside the window. One finding is reported per IP,
  for the lockout with the most failures after it.
  The threshold of 3 and the 60 minute window are
  fixed.
* --as-of is the audit reference time. Events
  timestamped after it are out of scope: they are
  excluded from the audit and counted as future
  events in the summary. A date-only value means
  midnight UTC at the start of that day, so use the
  day after your last event, for example --as-of
  2026-12-06 for an export ending 2026-12-05.
* Rows with a bad timestamp, an unknown result
  value, a missing username, or the wrong number of
  fields are reported as bad-data errors and
  skipped, one finding each, so one bad row never
  crashes the run. A row with a blank IP address is
  still audited: its time-based checks are skipped
  and it counts in the totals with no IP.
* The result column accepts success, successful,
  and succeeded as success, failure, failed, and
  fail as failure, and lockout, locked, locked out,
  and blocked as lockout, case-insensitively. Any
  other value is an invalid-result error and the row
  is skipped.
* Dates are parsed defensively: ISO 8601 with or
  without a timezone, plus common day/month/year
  forms. A naive date is read as UTC.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 wp_login_doctor.py examples/sample.csv
    python3 wp_login_doctor.py logins.csv --as-of 2026-12-06
    python3 wp_login_doctor.py logins.csv --json --check
    python3 wp_login_doctor.py logins.csv --users-file users.txt
    cat logins.csv | python3 wp_login_doctor.py
"""

import argparse
import bisect
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

__version__ = "1.0.0"

DEFAULT_BURST_COUNT = 10
DEFAULT_BURST_MINUTES = 60
DEFAULT_STUFFING_USERS = 5
DEFAULT_SPRAY_IPS = 5
DEFAULT_SPRAY_HOURS = 24
DEFAULT_BUSINESS_HOURS = "08:00-18:00"
SUCCESS_FAILURE_THRESHOLD = 10
SUCCESS_FAILURE_HOURS = 24
LOCKOUT_AFTERMATH_FAILURES = 3
LOCKOUT_AFTERMATH_MINUTES = 60

PROBE_USERNAMES = ("admin", "administrator", "test", "root",
                   "user")

DATE_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%d/%m/%Y %H:%M",
    "%m/%d/%Y %H:%M",
    "%d/%m/%Y",
    "%m/%d/%Y",
)

SUCCESS_RESULTS = ("success", "successful", "succeeded")
FAILURE_RESULTS = ("failure", "failed", "fail")
LOCKOUT_RESULTS = ("lockout", "locked", "locked out", "blocked")
ADMIN_ROLES = ("administrator", "admin")

BUSINESS_HOURS_RE = re.compile(
    r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$")


class Finding:
    """One audit finding for one IP, username, or row."""

    def __init__(self, subject, rule, severity, message):
        self.subject = subject
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"subject": self.subject, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.subject, self.message)


def parse_date(text):
    """Parse a date string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a trailing
    Z is handled), plus a few common export formats. A
    naive date is read as UTC. Returns None for an empty
    string or a value that matches no known format, so
    callers can report it instead of crashing.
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
        for fmt in DATE_FORMATS:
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


def parse_result(text):
    """Parse a result value, returning success, failure, or lockout.

    Returns None for a blank or unknown value, so the
    caller can report it instead of crashing.
    """
    if text is None:
        return None
    lowered = text.strip().lower()
    if lowered in SUCCESS_RESULTS:
        return "success"
    if lowered in FAILURE_RESULTS:
        return "failure"
    if lowered in LOCKOUT_RESULTS:
        return "lockout"
    return None


def parse_business_hours(text):
    """Parse an HH:MM-HH:MM range into (start, end) minutes.

    Returns None for a value that is not a readable range,
    or whose hours or minutes are out of range, or whose
    end is not after its start.
    """
    if text is None:
        return None
    match = BUSINESS_HOURS_RE.match(text.strip())
    if match is None:
        return None
    start_hour, start_minute, end_hour, end_minute = (
        int(part) for part in match.groups())
    if start_hour > 23 or end_hour > 23:
        return None
    if start_minute > 59 or end_minute > 59:
        return None
    start = start_hour * 60 + start_minute
    end = end_hour * 60 + end_minute
    if end <= start:
        return None
    return start, end


def format_business_hours(hours):
    """Format a (start, end) minute pair as HH:MM-HH:MM."""
    start, end = hours
    return "%02d:%02d-%02d:%02d" % (start // 60, start % 60,
                                   end // 60, end % 60)


def parse_int_arg(text):
    """Parse a positive integer CLI argument."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not a valid whole number" % text)
    if value < 1:
        raise argparse.ArgumentTypeError(
            "value must be at least 1")
    return value


def parse_business_hours_arg(text):
    """Parse a business hours CLI argument."""
    parsed = parse_business_hours(text)
    if parsed is None:
        raise argparse.ArgumentTypeError(
            "%r is not a valid business hours range, use "
            "HH:MM-HH:MM with the end after the start" % text)
    return parsed


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def truncate(text, width):
    """Shorten text to width characters, with an ellipsis."""
    if len(text) <= width:
        return text
    return text[:width - 3] + "..."


def normalize_username(username):
    """Normalize a username for comparison."""
    return " ".join(username.strip().casefold().split())


def parse_users_file(path):
    """Read a users file into a set of normalized usernames.

    One username per line, blank lines and lines starting
    with # are ignored.
    """
    try:
        with open(path, encoding="utf-8-sig") as handle:
            lines = handle.read().splitlines()
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    users = set()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        users.add(normalize_username(stripped))
    return users


def parse_csv(handle, as_of):
    """Parse a WordPress login activity CSV export.

    Returns (events, findings, future_events). Each event
    is a dict with the timestamp, username, result, IP
    address, user agent, country, role, failure reason,
    and event type. Rows with the wrong number of fields,
    no username, an unreadable timestamp, or an unknown
    result value are reported as errors and skipped,
    never a crash. A UTF-8 BOM header is handled. Extra
    columns are ignored. Only the timestamp, username,
    result, and IP columns are required; the other
    columns are optional, and the checks that need a
    missing column are skipped. Events timestamped after
    as_of are counted as future events and excluded.
    """
    findings = []
    events = []
    future_events = 0
    reader = csv.reader(handle)
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("input is empty, no header row found")
    except csv.Error as exc:
        raise ValueError("input is not a readable CSV file: %s" % exc)
    header = [name.strip().lstrip("\ufeff") for name in header]
    timestamp_column = find_column(
        header, ("timestamp", "time", "date", "login_time"))
    username_column = find_column(
        header, ("username", "user", "login"))
    result_column = find_column(
        header, ("result", "status", "outcome"))
    ip_column = find_column(
        header, ("ip", "ip_address", "source_ip"))
    for column, label in (
            (timestamp_column, "timestamp"),
            (username_column, "username"),
            (result_column, "result"),
            (ip_column, "ip")):
        if column is None:
            raise ValueError(
                "input has no %s column (header is: %s)"
                % (label, ", ".join(header)))
    agent_column = find_column(
        header, ("user_agent", "user-agent", "ua"))
    country_column = find_column(header, ("country",))
    role_column = find_column(header, ("role",))
    reason_column = find_column(
        header, ("failure_reason", "reason", "failure reason"))
    event_column = find_column(
        header, ("event_type", "event", "type"))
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
        subject = "row %d" % line_number
        username = cells[username_column]
        if not username:
            findings.append(Finding(
                subject, "missing-username", "error",
                "row has no username, so it was skipped"))
            continue
        raw_timestamp = cells[timestamp_column]
        timestamp = parse_date(raw_timestamp)
        if timestamp is None:
            findings.append(Finding(
                subject, "invalid-timestamp", "error",
                "timestamp %r is not a readable date, so the "
                "row was skipped" % raw_timestamp))
            continue
        result = parse_result(cells[result_column])
        if result is None:
            findings.append(Finding(
                subject, "invalid-result", "error",
                "result %r is not success, failure, or "
                "lockout, so the row was skipped"
                % cells[result_column]))
            continue
        if timestamp > as_of:
            future_events += 1
            continue
        events.append({
            "timestamp": timestamp,
            "username": username,
            "result": result,
            "ip": cells[ip_column],
            "user_agent": (cells[agent_column]
                           if agent_column else ""),
            "country": (cells[country_column]
                        if country_column else ""),
            "role": (cells[role_column]
                     if role_column else ""),
            "failure_reason": (cells[reason_column]
                               if reason_column else ""),
            "event_type": (cells[event_column]
                           if event_column else ""),
            "line": line_number})
    return events, findings, future_events


def max_in_window(times, window):
    """Return (max count, end time) in any sliding window.

    The window is (t - window, t], so a time exactly one
    window before the last time in the window is outside
    it. Times must be sorted.
    """
    best_count = 0
    best_end = None
    left = 0
    for right, moment in enumerate(times):
        while times[left] <= moment - window:
            left += 1
        count = right - left + 1
        if count > best_count:
            best_count = count
            best_end = moment
    return best_count, best_end


def max_distinct_in_window(pairs, window):
    """Return (max distinct, end time) in any sliding window.

    Pairs are (time, key) sorted by time. The window is
    (t - window, t], so a pair exactly one window before
    the last pair in the window is outside it.
    """
    best_count = 0
    best_end = None
    counts = Counter()
    left = 0
    for right, (moment, key) in enumerate(pairs):
        while pairs[left][0] <= moment - window:
            old_key = pairs[left][1]
            counts[old_key] -= 1
            if counts[old_key] == 0:
                del counts[old_key]
            left += 1
        counts[key] += 1
        if len(counts) > best_count:
            best_count = len(counts)
            best_end = moment
    return best_count, best_end


def check_brute_force(events, burst_count, burst_minutes):
    """Flag IPs with many failures inside one window."""
    findings = []
    window = timedelta(minutes=burst_minutes)
    failures_by_ip = defaultdict(list)
    for event in events:
        if event["result"] == "failure" and event["ip"]:
            failures_by_ip[event["ip"]].append(event["timestamp"])
    for ip in sorted(failures_by_ip):
        times = sorted(failures_by_ip[ip])
        count, end = max_in_window(times, window)
        if count >= burst_count:
            findings.append(Finding(
                ip, "brute-force-burst", "error",
                "IP %s had %d failed logins in %d minutes, "
                "ending %s, so it looks like a brute-force "
                "attack and should be blocked"
                % (ip, count, burst_minutes,
                   end.strftime("%Y-%m-%d %H:%M"))))
    return findings


def check_credential_stuffing(events, stuffing_users,
                              burst_minutes):
    """Flag IPs trying many usernames inside one window."""
    findings = []
    window = timedelta(minutes=burst_minutes)
    failures_by_ip = defaultdict(list)
    for event in events:
        if event["result"] == "failure" and event["ip"]:
            failures_by_ip[event["ip"]].append(
                (event["timestamp"],
                 normalize_username(event["username"])))
    for ip in sorted(failures_by_ip):
        pairs = sorted(failures_by_ip[ip])
        count, end = max_distinct_in_window(pairs, window)
        if count >= stuffing_users:
            findings.append(Finding(
                ip, "credential-stuffing", "error",
                "IP %s tried %d distinct usernames in %d "
                "minutes, ending %s, so it looks like "
                "credential stuffing and should be blocked"
                % (ip, count, burst_minutes,
                   end.strftime("%Y-%m-%d %H:%M"))))
    return findings


def check_password_spraying(events, spray_ips, spray_hours):
    """Flag usernames tried from many IPs inside one window."""
    findings = []
    window = timedelta(hours=spray_hours)
    failures_by_user = defaultdict(list)
    for event in events:
        if event["result"] == "failure" and event["ip"]:
            failures_by_user[normalize_username(
                event["username"])].append(
                    (event["timestamp"], event["ip"]))
    display = {}
    for event in events:
        key = normalize_username(event["username"])
        if key not in display:
            display[key] = event["username"]
    for key in sorted(failures_by_user):
        pairs = sorted(failures_by_user[key])
        count, end = max_distinct_in_window(pairs, window)
        if count >= spray_ips:
            findings.append(Finding(
                display[key], "password-spraying", "error",
                "username %s was tried from %d distinct IPs "
                "in %d hours, ending %s, so it looks like "
                "password spraying and the account should be "
                "checked"
                % (display[key], count, spray_hours,
                   end.strftime("%Y-%m-%d %H:%M"))))
    return findings


def check_success_after_failures(events):
    """Flag successes preceded by many failures for the user."""
    findings = []
    window = timedelta(hours=SUCCESS_FAILURE_HOURS)
    failures_by_user = defaultdict(list)
    for event in events:
        if event["result"] == "failure":
            failures_by_user[normalize_username(
                event["username"])].append(event["timestamp"])
    for key in failures_by_user:
        failures_by_user[key].sort()
    ordered = sorted(events,
                     key=lambda item: (item["timestamp"],
                                       item["line"]))
    for event in ordered:
        if event["result"] != "success":
            continue
        key = normalize_username(event["username"])
        times = failures_by_user.get(key, [])
        start = bisect.bisect_right(times,
                                    event["timestamp"] - window)
        end = bisect.bisect_left(times, event["timestamp"])
        count = end - start
        if count >= SUCCESS_FAILURE_THRESHOLD:
            findings.append(Finding(
                event["username"], "success-after-failures",
                "error",
                "username %s logged in successfully at %s "
                "after %d failed logins in the previous %d "
                "hours, so the account may be compromised "
                "and its password should be reset"
                % (event["username"],
                   event["timestamp"].strftime("%Y-%m-%d %H:%M"),
                   count, SUCCESS_FAILURE_HOURS)))
    return findings


def check_unknown_usernames(events, known_users):
    """Flag failures against usernames that do not exist.

    Without a users file, known_users is None and only
    failures against the built-in probe list are flagged.
    With a file, any failing username not in the file is
    flagged.
    """
    findings = []
    failures_by_user = defaultdict(int)
    display = {}
    for event in events:
        if event["result"] != "failure":
            continue
        key = normalize_username(event["username"])
        failures_by_user[key] += 1
        if key not in display:
            display[key] = event["username"]
    for key in sorted(failures_by_user):
        if known_users is None:
            is_unknown = key in PROBE_USERNAMES
        else:
            is_unknown = key not in known_users
        if not is_unknown:
            continue
        count = failures_by_user[key]
        findings.append(Finding(
            display[key], "unknown-username", "error",
            "username %s does not exist and had %d failed "
            "login%s, so it looks like a bot probing for "
            "accounts"
            % (display[key], count,
               "s" if count != 1 else "")))
    return findings


def check_admin_outside_hours(events, business_hours):
    """Flag admin successes outside business hours or weekends."""
    findings = []
    start, end = business_hours
    ordered = sorted(events,
                     key=lambda item: (item["timestamp"],
                                       item["line"]))
    for event in ordered:
        if event["result"] != "success":
            continue
        if event["role"].strip().lower() not in ADMIN_ROLES:
            continue
        moment = event["timestamp"]
        if moment.weekday() >= 5:
            reason = "on a %s" % moment.strftime("%A")
        else:
            minutes = moment.hour * 60 + moment.minute
            if start <= minutes < end:
                continue
            reason = "at %s, outside business hours %s" % (
                moment.strftime("%H:%M"),
                format_business_hours(business_hours))
        findings.append(Finding(
            event["username"], "admin-outside-hours", "warning",
            "administrator %s logged in successfully %s, "
            "so check whether that login was expected"
            % (event["username"], reason)))
    return findings


def check_new_ip_logins(events):
    """Flag successes from an IP never seen before for the user."""
    findings = []
    seen_ips = defaultdict(set)
    ordered = sorted(events,
                     key=lambda item: (item["timestamp"],
                                       item["line"]))
    for event in ordered:
        key = normalize_username(event["username"])
        ip = event["ip"]
        if event["result"] == "success" and ip:
            if seen_ips[key] and ip not in seen_ips[key]:
                findings.append(Finding(
                    event["username"], "new-ip-login", "warning",
                    "username %s logged in successfully from "
                    "IP %s at %s, an IP never seen before for "
                    "that user, so check whether that login "
                    "was expected"
                    % (event["username"], ip,
                       event["timestamp"].strftime(
                           "%Y-%m-%d %H:%M"))))
        if ip:
            seen_ips[key].add(ip)
    return findings


def check_lockout_aftermath(events):
    """Flag IPs that kept failing after a lockout event."""
    findings = []
    window = timedelta(minutes=LOCKOUT_AFTERMATH_MINUTES)
    failures_by_ip = defaultdict(list)
    lockouts_by_ip = defaultdict(list)
    for event in events:
        if not event["ip"]:
            continue
        if event["result"] == "failure":
            failures_by_ip[event["ip"]].append(event["timestamp"])
        elif event["result"] == "lockout":
            lockouts_by_ip[event["ip"]].append(event["timestamp"])
    for ip in failures_by_ip:
        failures_by_ip[ip].sort()
    for ip in sorted(lockouts_by_ip):
        times = failures_by_ip.get(ip, [])
        best_count = 0
        best_lockout = None
        for lockout in sorted(lockouts_by_ip[ip]):
            start = bisect.bisect_right(times, lockout)
            end = bisect.bisect_right(times, lockout + window)
            count = end - start
            if count > best_count:
                best_count = count
                best_lockout = lockout
        if best_count >= LOCKOUT_AFTERMATH_FAILURES:
            findings.append(Finding(
                ip, "lockout-aftermath", "error",
                "IP %s had %d failed logins in the %d "
                "minutes after a lockout at %s, so the "
                "lockout did not block it and it should be "
                "blocked"
                % (ip, best_count, LOCKOUT_AFTERMATH_MINUTES,
                   best_lockout.strftime("%Y-%m-%d %H:%M"))))
    return findings


def audit(events, known_users=None,
          burst_count=DEFAULT_BURST_COUNT,
          burst_minutes=DEFAULT_BURST_MINUTES,
          stuffing_users=DEFAULT_STUFFING_USERS,
          spray_ips=DEFAULT_SPRAY_IPS,
          spray_hours=DEFAULT_SPRAY_HOURS,
          business_hours=parse_business_hours(
              DEFAULT_BUSINESS_HOURS)):
    """Audit parsed login events and return findings."""
    findings = []
    findings.extend(check_brute_force(events, burst_count,
                                      burst_minutes))
    findings.extend(check_credential_stuffing(
        events, stuffing_users, burst_minutes))
    findings.extend(check_password_spraying(events, spray_ips,
                                           spray_hours))
    findings.extend(check_success_after_failures(events))
    findings.extend(check_unknown_usernames(events, known_users))
    findings.extend(check_admin_outside_hours(events,
                                              business_hours))
    findings.extend(check_new_ip_logins(events))
    findings.extend(check_lockout_aftermath(events))
    return findings


def ip_offender_table(events, findings):
    """Return the risk-ranked per-IP table rows.

    One row per distinct IP, ranked by errors largest
    first, then warnings largest first, then IP. Each
    row carries the failure, success, and lockout
    counts, the distinct username count, and a risk
    label: high when any error is present, medium when
    only warnings are present, and clean when there are
    no findings.
    """
    counts = {}
    for item in findings:
        key = item.subject
        errors, warnings = counts.get(key, (0, 0))
        if item.severity == "error":
            errors += 1
        else:
            warnings += 1
        counts[key] = (errors, warnings)
    stats = {}
    for event in events:
        if not event["ip"]:
            continue
        row = stats.setdefault(event["ip"], {
            "failures": 0, "successes": 0, "lockouts": 0,
            "usernames": set()})
        if event["result"] == "failure":
            row["failures"] += 1
        elif event["result"] == "success":
            row["successes"] += 1
        elif event["result"] == "lockout":
            row["lockouts"] += 1
        row["usernames"].add(normalize_username(
            event["username"]))
    rows = []
    for ip in sorted(stats):
        errors, warnings = counts.get(ip, (0, 0))
        if errors > 0:
            risk = "high"
        elif warnings > 0:
            risk = "medium"
        else:
            risk = "clean"
        rows.append({
            "ip": ip,
            "failures": stats[ip]["failures"],
            "successes": stats[ip]["successes"],
            "lockouts": stats[ip]["lockouts"],
            "usernames": len(stats[ip]["usernames"]),
            "errors": errors,
            "warnings": warnings,
            "findings": errors + warnings,
            "risk": risk})
    rows.sort(key=lambda item: (-item["errors"],
                                -item["warnings"],
                                item["ip"]))
    return rows


def username_offender_table(events, findings):
    """Return the risk-ranked per-username table rows.

    One row per distinct username, ranked by errors
    largest first, then warnings largest first, then
    username, case-insensitively.
    """
    counts = {}
    for item in findings:
        key = normalize_username(item.subject)
        errors, warnings = counts.get(key, (0, 0))
        if item.severity == "error":
            errors += 1
        else:
            warnings += 1
        counts[key] = (errors, warnings)
    stats = {}
    display = {}
    for event in events:
        key = normalize_username(event["username"])
        if key not in display:
            display[key] = event["username"]
        row = stats.setdefault(key, {
            "failures": 0, "successes": 0, "ips": set()})
        if event["result"] == "failure":
            row["failures"] += 1
        elif event["result"] == "success":
            row["successes"] += 1
        if event["ip"]:
            row["ips"].add(event["ip"])
    rows = []
    for key in sorted(stats):
        errors, warnings = counts.get(key, (0, 0))
        if errors > 0:
            risk = "high"
        elif warnings > 0:
            risk = "medium"
        else:
            risk = "clean"
        rows.append({
            "username": display[key],
            "failures": stats[key]["failures"],
            "successes": stats[key]["successes"],
            "ips": len(stats[key]["ips"]),
            "errors": errors,
            "warnings": warnings,
            "findings": errors + warnings,
            "risk": risk})
    rows.sort(key=lambda item: (-item["errors"],
                                -item["warnings"],
                                item["username"].casefold()))
    return rows


def summarize(events, findings, future_events):
    """Return the summary counts for a login event list."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    distinct_ips = {event["ip"] for event in events if event["ip"]}
    distinct_users = {normalize_username(event["username"])
                      for event in events}
    bad_data_rules = ("malformed-row", "missing-username",
                      "invalid-timestamp", "invalid-result")
    return {"events": len(events),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "successes": sum(
                1 for event in events
                if event["result"] == "success"),
            "failures": sum(
                1 for event in events
                if event["result"] == "failure"),
            "lockouts": sum(
                1 for event in events
                if event["result"] == "lockout"),
            "distinct_ips": len(distinct_ips),
            "distinct_usernames": len(distinct_users),
            "future_events": future_events,
            "brute_force_bursts": sum(
                1 for item in findings
                if item.rule == "brute-force-burst"),
            "credential_stuffing": sum(
                1 for item in findings
                if item.rule == "credential-stuffing"),
            "password_spraying": sum(
                1 for item in findings
                if item.rule == "password-spraying"),
            "success_after_failures": sum(
                1 for item in findings
                if item.rule == "success-after-failures"),
            "unknown_usernames": sum(
                1 for item in findings
                if item.rule == "unknown-username"),
            "admin_outside_hours": sum(
                1 for item in findings
                if item.rule == "admin-outside-hours"),
            "new_ip_logins": sum(
                1 for item in findings
                if item.rule == "new-ip-login"),
            "lockout_aftermath": sum(
                1 for item in findings
                if item.rule == "lockout-aftermath"),
            "bad_data": sum(
                1 for item in findings
                if item.rule in bad_data_rules),
            "ip_table": ip_offender_table(events, findings),
            "username_table": username_offender_table(
                events, findings)}


def render_text(events, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Events: %(events)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Successes: %(successes)d, failures: "
                 "%(failures)d, lockouts: %(lockouts)d, "
                 "distinct IPs: %(distinct_ips)d, distinct "
                 "usernames: %(distinct_usernames)d, future "
                 "events: %(future_events)d" % summary)
    lines.append("Brute-force bursts: %(brute_force_bursts)d, "
                 "credential stuffing: %(credential_stuffing)d, "
                 "password spraying: %(password_spraying)d, "
                 "success after failures: "
                 "%(success_after_failures)d, unknown "
                 "usernames: %(unknown_usernames)d, admin "
                 "outside hours: %(admin_outside_hours)d, new "
                 "IP logins: %(new_ip_logins)d, lockout "
                 "aftermath: %(lockout_aftermath)d, bad data: "
                 "%(bad_data)d" % summary)
    lines.append("")
    lines.append("IP offender table:")
    lines.append("%-15s %8s %9s %8s %5s %8s %6s"
                 % ("ip", "failures", "successes", "lockouts",
                    "users", "findings", "risk"))
    for row in summary["ip_table"]:
        lines.append("%-15s %8d %9d %8d %5d %8d %6s"
                     % (truncate(row["ip"], 15),
                        row["failures"], row["successes"],
                        row["lockouts"], row["usernames"],
                        row["findings"], row["risk"]))
    lines.append("")
    lines.append("Username offender table:")
    lines.append("%-15s %8s %9s %3s %8s %6s"
                 % ("username", "failures", "successes", "ips",
                    "findings", "risk"))
    for row in summary["username_table"]:
        lines.append("%-15s %8d %9d %3d %8d %6s"
                     % (truncate(row["username"], 15),
                        row["failures"], row["successes"],
                        row["ips"], row["findings"], row["risk"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All logins clean.")
    return "\n".join(lines) + "\n"


def render_json(events, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="wp-login-doctor",
        description="Audit a WordPress login activity CSV "
                    "export for brute-force bursts, credential "
                    "stuffing, password spraying, success after "
                    "failures, failures against unknown "
                    "usernames, admin logins outside business "
                    "hours, logins from a new IP, and IPs that "
                    "kept failing after a lockout.")
    parser.add_argument("csv_file", nargs="?",
                        default="-",
                        help="WordPress login activity CSV to "
                        "audit, or - to read from stdin "
                        "(default: -)")
    parser.add_argument("--burst-count", type=parse_int_arg,
                        default=DEFAULT_BURST_COUNT,
                        help="failures from one IP inside the "
                        "burst window that count as a "
                        "brute-force burst (default: 10)")
    parser.add_argument("--burst-minutes", type=parse_int_arg,
                        default=DEFAULT_BURST_MINUTES,
                        help="minutes in the brute-force and "
                        "credential stuffing window "
                        "(default: 60)")
    parser.add_argument("--stuffing-users", type=parse_int_arg,
                        default=DEFAULT_STUFFING_USERS,
                        help="distinct usernames tried by one IP "
                        "inside the burst window that count as "
                        "credential stuffing (default: 5)")
    parser.add_argument("--spray-ips", type=parse_int_arg,
                        default=DEFAULT_SPRAY_IPS,
                        help="distinct IPs trying one username "
                        "inside the spray window that count as "
                        "password spraying (default: 5)")
    parser.add_argument("--spray-hours", type=parse_int_arg,
                        default=DEFAULT_SPRAY_HOURS,
                        help="hours in the password spraying "
                        "window (default: 24)")
    parser.add_argument("--users-file", default=None,
                        help="file of real usernames, one per "
                        "line; without it only the built-in "
                        "probe names are flagged as unknown "
                        "usernames")
    parser.add_argument("--business-hours",
                        type=parse_business_hours_arg,
                        default=parse_business_hours(
                            DEFAULT_BUSINESS_HOURS),
                        help="business hours as HH:MM-HH:MM, for "
                        "the admin login check "
                        "(default: 08:00-18:00)")
    parser.add_argument("--as-of", default=None,
                        help="audit reference time, for example "
                        "2026-12-06; events after it are out of "
                        "scope (default: now)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on warnings")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    return parser


def open_input(path):
    """Open the CSV input, from a file or stdin."""
    if path == "-":
        return sys.stdin
    try:
        return open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    if args.as_of is None:
        as_of = datetime.now(timezone.utc)
    else:
        as_of = parse_date(args.as_of)
        if as_of is None:
            print("error: --as-of %r is not a readable date"
                  % args.as_of, file=sys.stderr)
            return 2
    known_users = None
    if args.users_file is not None:
        try:
            known_users = parse_users_file(args.users_file)
        except ValueError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
    try:
        handle = open_input(args.csv_file)
        close_handle = handle is not sys.stdin
        try:
            events, findings, future_events = parse_csv(
                handle, as_of)
        finally:
            if close_handle:
                handle.close()
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    audit_findings = audit(
        events, known_users=known_users,
        burst_count=args.burst_count,
        burst_minutes=args.burst_minutes,
        stuffing_users=args.stuffing_users,
        spray_ips=args.spray_ips,
        spray_hours=args.spray_hours,
        business_hours=args.business_hours)
    findings.extend(audit_findings)
    summary = summarize(events, findings, future_events)
    if args.json:
        report = render_json(events, findings, summary)
    else:
        report = render_text(events, findings, summary)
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
