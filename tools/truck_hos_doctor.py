"""Audit an ELD duty-status export CSV against FMCSA hours of service rules.

Reads a CSV export of electronic logging device (ELD) duty-status records,
one row per driver per day or one row per duty-status event, and checks every
day against the hours of service rules in 49 CFR Part 395:

* 11-hour driving limit (395.3(a)(3)(i))
* 14-hour on-duty window (395.3(a)(2))
* 30-minute break after 8 cumulative driving hours (395.3(a)(3)(ii))
* 60-hour/7-day or 70-hour/8-day cycle limit (395.3(b))
* missing logs and gaps in the prior 7 days (395.8(k)(2))
* uncertified days (395.30)
* impossible days and bad data (395.8(a))

Every finding cites the rule it breaks. Output is a per-driver violation list
plus a repeat offender table, as text or JSON. Zero dependencies, Python 3.10
or newer.

Usage:

    python3 truck_hos_doctor.py logs.csv
    python3 truck_hos_doctor.py logs.csv --json --check
    python3 truck_hos_doctor.py logs.csv --as-of 2026-12-04
    python3 truck_hos_doctor.py logs.csv --cycle 60 --break-minutes 30
"""

import argparse
import csv
import json
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

VERSION = "1.0.0"

VALID_STATUSES = ("off_duty", "sleeper", "driving", "on_duty_not_driving")
DRIVING = "driving"
ON_DUTY = "on_duty_not_driving"

DRIVE_LIMIT_HOURS = 11.0
WINDOW_HOURS = 14.0
BREAK_AFTER_HOURS = 8.0
NEAR_DRIVE_HOURS = 10.5
NEAR_WINDOW_HOURS = 13.0
NEAR_CYCLE_HOURS = 5.0
LATE_BREAK_MINUTES = 450.0

RULE_11H = "395.3(a)(3)(i)"
RULE_14H = "395.3(a)(2)"
RULE_BREAK = "395.3(a)(3)(ii)"
RULE_CYCLE = "395.3(b)"
RULE_LOG = "395.8(k)(2)"
RULE_CERT = "395.30"
RULE_RECORD = "395.8(a)"

YES_VALUES = ("yes", "true", "1", "y")
NO_VALUES = ("no", "false", "0", "n")

DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y")
TIME_FORMATS = ("%H:%M", "%H:%M:%S")


@dataclass
class Finding:
    """One audit finding: a violation, a warning, or a bad data row."""

    severity: str
    rule: str
    driver_id: str
    driver_name: str
    log_date: object
    message: str
    over_minutes: object = None

    def __str__(self):
        when = self.log_date.isoformat() if self.log_date else "-"
        who = self.driver_id
        if self.driver_name:
            who += " " + self.driver_name
        return "[%s] %s %s %s: %s" % (
            self.severity.upper(), self.rule, when, who, self.message)

    def as_dict(self):
        return {
            "severity": self.severity,
            "rule": self.rule,
            "driver_id": self.driver_id,
            "driver_name": self.driver_name,
            "log_date": self.log_date.isoformat() if self.log_date else None,
            "message": self.message,
            "over_minutes": self.over_minutes,
        }


@dataclass
class DayRecord:
    """One driver-day, aggregated from its CSV rows."""

    driver_id: str
    driver_name: str
    log_date: date
    events: list = field(default_factory=list)
    driving_hours: object = None
    on_duty_hours: object = None
    break_minutes: object = None
    cycle_7day: object = None
    cycle_8day: object = None
    cycle_hours: object = None
    cycle_limit: object = None
    certified: object = None
    restart_taken: bool = False


def parse_date_value(text):
    """Parse a date from common forms, returning a date or None."""
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def parse_datetime_value(text, base_date):
    """Parse a timestamp, or a bare time on base_date. Returns datetime or None."""
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=None)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S",
                "%Y/%m/%d %H:%M", "%m/%d/%Y %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    for fmt in TIME_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
            return datetime.combine(base_date, parsed.time())
        except ValueError:
            continue
    return None


def parse_yes_no(text):
    """Parse a yes/no field. Returns True, False, or None when blank."""
    if text is None:
        return None
    text = text.strip().lower()
    if not text:
        return None
    if text in YES_VALUES:
        return True
    if text in NO_VALUES:
        return False
    return None


def _clean_row(row):
    """Return a row dict with lowercased, stripped header names."""
    cleaned = {}
    for key, value in row.items():
        if key is None:
            continue
        cleaned[key.strip().lower()] = value
    return cleaned


def _number(row, column, row_no, driver_id, driver_name, log_date, findings):
    """Parse a numeric column. Bad values become a finding and return None."""
    raw = row.get(column)
    if raw is None or not str(raw).strip():
        return None
    try:
        value = float(str(raw).strip())
    except ValueError:
        findings.append(Finding(
            "error", RULE_RECORD, driver_id, driver_name, log_date,
            "bad data: %s %r is not a number (%s)"
            % (column, raw, RULE_RECORD)))
        return None
    if value < 0:
        findings.append(Finding(
            "error", RULE_RECORD, driver_id, driver_name, log_date,
            "bad data: %s is %.2f, hours cannot be negative (%s)"
            % (column, value, RULE_RECORD)))
        return None
    return value


def parse_csv(path, drivers=None):
    """Parse an ELD export CSV.

    Returns (days, findings, rows) where days is a list of DayRecord, findings
    holds the bad data found while parsing, and rows is the data row count.
    """
    days = {}
    findings = []
    rows = 0
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError("empty CSV file: %s" % path)
        headers = {name.strip().lower() for name in reader.fieldnames
                   if name is not None}
        for raw_row in reader:
            row_no = reader.line_num
            row = _clean_row(raw_row)
            driver_id = (row.get("driver_id") or "").strip()
            if drivers is not None and driver_id not in drivers:
                continue
            rows += 1
            driver_name = (row.get("driver_name") or "").strip()
            if not driver_id:
                findings.append(Finding(
                    "error", RULE_RECORD, "", "", None,
                    "bad data: row %d has no driver_id (%s)"
                    % (row_no, RULE_RECORD)))
                continue
            log_date = parse_date_value(row.get("log_date"))
            if log_date is None:
                findings.append(Finding(
                    "error", RULE_RECORD, driver_id, driver_name, None,
                    "bad data: row %d has an unparseable log_date %r (%s)"
                    % (row_no, row.get("log_date"), RULE_RECORD)))
                continue
            key = (driver_id, log_date)
            day = days.get(key)
            if day is None:
                day = DayRecord(driver_id, driver_name, log_date)
                days[key] = day
            if driver_name and not day.driver_name:
                day.driver_name = driver_name
            status = (row.get("duty_status") or "").strip().lower()
            status_ok = True
            if status:
                if status not in VALID_STATUSES:
                    findings.append(Finding(
                        "error", RULE_RECORD, driver_id, driver_name,
                        log_date,
                        "bad data: unknown duty_status %r, expected one of "
                        "off_duty, sleeper, driving, on_duty_not_driving "
                        "(%s)" % (status, RULE_RECORD)))
                    status_ok = False
            start = parse_datetime_value(row.get("event_start"), log_date)
            end = parse_datetime_value(row.get("event_end"), log_date)
            if row.get("event_start") and start is None:
                findings.append(Finding(
                    "error", RULE_RECORD, driver_id, driver_name, log_date,
                    "bad data: unparseable event_start %r (%s)"
                    % (row.get("event_start"), RULE_RECORD)))
            if row.get("event_end") and end is None:
                findings.append(Finding(
                    "error", RULE_RECORD, driver_id, driver_name, log_date,
                    "bad data: unparseable event_end %r (%s)"
                    % (row.get("event_end"), RULE_RECORD)))
            if (row.get("event_start") and not row.get("event_end")
                    or row.get("event_end") and not row.get("event_start")):
                findings.append(Finding(
                    "error", RULE_RECORD, driver_id, driver_name, log_date,
                    "bad data: event_start without event_end, or the "
                    "reverse (%s)" % RULE_RECORD))
            if start is not None and end is not None:
                if end <= start:
                    findings.append(Finding(
                        "error", RULE_RECORD, driver_id, driver_name,
                        log_date,
                        "bad data: event_end %s is not after event_start "
                        "%s (%s)"
                        % (end.strftime("%H:%M"), start.strftime("%H:%M"),
                           RULE_RECORD)))
                elif status_ok and status:
                    day.events.append((start, end, status))
            for column, attr in (
                    ("driving_hours", "driving_hours"),
                    ("on_duty_hours", "on_duty_hours"),
                    ("break_minutes", "break_minutes"),
                    ("cycle_hours_7day", "cycle_7day"),
                    ("cycle_hours_8day", "cycle_8day"),
                    ("cycle_hours", "cycle_hours")):
                value = _number(row, column, row_no, driver_id,
                                driver_name, log_date, findings)
                if value is not None:
                    current = getattr(day, attr)
                    if current is None or value > current:
                        setattr(day, attr, value)
            if "cycle_limit" in headers:
                raw_limit = row.get("cycle_limit")
                if raw_limit is None or not str(raw_limit).strip():
                    findings.append(Finding(
                        "error", RULE_RECORD, driver_id, driver_name,
                        log_date,
                        "bad data: missing cycle_limit, expected 60 or 70 "
                        "(%s)" % RULE_RECORD))
                else:
                    try:
                        limit = int(str(raw_limit).strip())
                    except ValueError:
                        limit = None
                    if limit not in (60, 70):
                        findings.append(Finding(
                            "error", RULE_RECORD, driver_id, driver_name,
                            log_date,
                            "bad data: cycle_limit %r is not 60 or 70 (%s)"
                            % (raw_limit, RULE_RECORD)))
                    elif day.cycle_limit is None:
                        day.cycle_limit = limit
            if "certified" in headers:
                raw_cert = row.get("certified")
                if raw_cert is None or not str(raw_cert).strip():
                    day.certified = False
                else:
                    value = parse_yes_no(raw_cert)
                    if value is None:
                        findings.append(Finding(
                            "error", RULE_RECORD, driver_id, driver_name,
                            log_date,
                            "bad data: certified %r is not yes or no (%s)"
                            % (raw_cert, RULE_RECORD)))
                    elif value is False:
                        day.certified = False
                    elif day.certified is None:
                        day.certified = True
            restart = parse_yes_no(row.get("restart_taken"))
            if restart:
                day.restart_taken = True
    ordered = [days[key] for key in sorted(days)]
    return ordered, findings, rows


def _merge_intervals(intervals):
    """Merge overlapping (start, end) intervals, returning a sorted list."""
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _minutes_between(start, end):
    return (end - start).total_seconds() / 60.0


def _overlap_minutes(intervals, start, end):
    """Minutes of merged intervals that fall at or after start, before end."""
    total = 0.0
    for first, last in intervals:
        low = max(first, start)
        high = min(last, end)
        if high > low:
            total += _minutes_between(low, high)
    return total


def analyze_events(events, break_threshold):
    """Derive hours and break/window overruns from one day of events.

    Returns a dict with driving_hours, on_duty_hours, longest_break,
    window_over_minutes, break_over_minutes, and late_break.
    """
    driving = [(s, e) for s, e, status in events if status == DRIVING]
    on_duty = [(s, e) for s, e, status in events
               if status in (DRIVING, ON_DUTY)]
    merged_driving = _merge_intervals(driving)
    merged_on_duty = _merge_intervals(on_duty)
    driving_hours = sum(_minutes_between(s, e) for s, e in merged_driving) / 60.0
    on_duty_hours = sum(_minutes_between(s, e) for s, e in merged_on_duty) / 60.0
    duty_starts = [s for s, e, status in events
                   if status in (DRIVING, ON_DUTY)]
    window_over = 0.0
    if duty_starts and merged_driving:
        window_end = min(duty_starts) + timedelta(hours=WINDOW_HOURS)
        far_future = max(e for s, e in merged_driving) + timedelta(days=1)
        window_over = _overlap_minutes(merged_driving, window_end, far_future)
    ordered = sorted(events)
    cum_driving = 0.0
    run = 0.0
    longest_break = 0.0
    break_over = 0.0
    late_break = False
    prev_end = None
    break_after = BREAK_AFTER_HOURS * 60.0
    for start, end, status in ordered:
        gap = 0.0
        if prev_end is not None and start > prev_end:
            gap = _minutes_between(prev_end, start)
        duration = _minutes_between(start, end)
        if status == DRIVING:
            run += gap
            if run >= break_threshold:
                if cum_driving >= LATE_BREAK_MINUTES and not late_break:
                    late_break = True
                cum_driving = 0.0
                run = 0.0
            if cum_driving >= break_after:
                break_over += duration
            elif cum_driving + duration > break_after:
                break_over += cum_driving + duration - break_after
            cum_driving += duration
            run = 0.0
        else:
            run += gap + duration
            if run > longest_break:
                longest_break = run
            if run >= break_threshold:
                if cum_driving >= LATE_BREAK_MINUTES and not late_break:
                    late_break = True
                cum_driving = 0.0
        if prev_end is None or end > prev_end:
            prev_end = end
    return {
        "driving_hours": driving_hours,
        "on_duty_hours": on_duty_hours,
        "longest_break": longest_break,
        "window_over_minutes": window_over,
        "break_over_minutes": break_over,
        "late_break": late_break,
    }


def _cycle_hours(day, limit):
    """Pick the cycle-hours column that matches the effective limit."""
    if limit == 60:
        for value in (day.cycle_7day, day.cycle_hours, day.cycle_8day):
            if value is not None:
                return value
    else:
        for value in (day.cycle_8day, day.cycle_hours, day.cycle_7day):
            if value is not None:
                return value
    return None


def _over_minutes(hours_over):
    return int(round(hours_over * 60.0))


def audit(days, as_of, cycle_default=70, break_threshold=30.0):
    """Audit day records against Part 395, returning findings."""
    findings = []
    as_of_date = as_of.date() if isinstance(as_of, datetime) else as_of
    for day in days:
        driver_id = day.driver_id
        name = day.driver_name
        log_date = day.log_date
        if day.events:
            analysis = analyze_events(day.events, break_threshold)
            driving = analysis["driving_hours"]
            on_duty = analysis["on_duty_hours"]
            event_mode = True
        else:
            analysis = None
            driving = day.driving_hours
            on_duty = day.on_duty_hours
            event_mode = False
        if day.events:
            ordered = sorted(day.events)
            running_end = None
            for start, end, status in ordered:
                if running_end is not None and start < running_end:
                    findings.append(Finding(
                        "error", RULE_RECORD, driver_id, name, log_date,
                        "impossible day: duty events overlap at %s, two "
                        "statuses cover the same time (%s)"
                        % (start.strftime("%H:%M"), RULE_RECORD)))
                    break
                if running_end is None or end > running_end:
                    running_end = end
        if driving is not None and driving > DRIVE_LIMIT_HOURS:
            over = _over_minutes(driving - DRIVE_LIMIT_HOURS)
            findings.append(Finding(
                "error", RULE_11H, driver_id, name, log_date,
                "driving %.2f hours exceeds the 11-hour driving limit by "
                "%d minutes (%s)" % (driving, over, RULE_11H),
                over_minutes=over))
        elif driving is not None and driving > NEAR_DRIVE_HOURS:
            findings.append(Finding(
                "warning", RULE_11H, driver_id, name, log_date,
                "driving %.2f hours is within 30 minutes of the 11-hour "
                "driving limit (%s)" % (driving, RULE_11H)))
        if event_mode and analysis["window_over_minutes"] > 0:
            over = int(round(analysis["window_over_minutes"]))
            findings.append(Finding(
                "error", RULE_14H, driver_id, name, log_date,
                "driving continued %d minutes past the 14-hour on-duty "
                "window (%s)" % (over, RULE_14H),
                over_minutes=over))
        elif event_mode and analysis:
            duty_starts = [s for s, e, status in day.events
                           if status in (DRIVING, ON_DUTY)]
            duty_ends = [e for s, e, status in day.events
                         if status in (DRIVING, ON_DUTY)]
            if duty_starts and duty_ends:
                span = _minutes_between(min(duty_starts),
                                        max(duty_ends)) / 60.0
                if NEAR_WINDOW_HOURS < span <= WINDOW_HOURS:
                    findings.append(Finding(
                        "warning", RULE_14H, driver_id, name, log_date,
                        "on-duty window ran %.2f hours, within 1 hour of "
                        "the 14-hour limit (%s)" % (span, RULE_14H)))
        elif (not event_mode and on_duty is not None
                and on_duty > WINDOW_HOURS and driving
                and driving > 0):
            findings.append(Finding(
                "warning", RULE_14H, driver_id, name, log_date,
                "on-duty time is %.2f hours, over 14 hours, but the "
                "14-hour window cannot be verified from day totals alone, "
                "check the event times (%s)" % (on_duty, RULE_14H)))
        elif (not event_mode and on_duty is not None
                and NEAR_WINDOW_HOURS < on_duty <= WINDOW_HOURS
                and driving and driving > 0):
            findings.append(Finding(
                "warning", RULE_14H, driver_id, name, log_date,
                "on-duty time is %.2f hours, within 1 hour of the "
                "14-hour window (%s)" % (on_duty, RULE_14H)))
        if event_mode and analysis["break_over_minutes"] > 0:
            over = int(round(analysis["break_over_minutes"]))
            findings.append(Finding(
                "error", RULE_BREAK, driver_id, name, log_date,
                "drove %d minutes past 8 cumulative driving hours without "
                "a %.0f-minute break (%s)"
                % (over, break_threshold, RULE_BREAK),
                over_minutes=over))
        elif event_mode and analysis["late_break"]:
            findings.append(Finding(
                "warning", RULE_BREAK, driver_id, name, log_date,
                "break was taken after 7.5 cumulative driving hours, "
                "close to the 8-hour break point (%s)" % RULE_BREAK))
        elif not event_mode and driving is not None and driving > BREAK_AFTER_HOURS:
            if day.break_minutes is None:
                findings.append(Finding(
                    "warning", RULE_BREAK, driver_id, name, log_date,
                    "drove %.2f hours with no break recorded, the "
                    "30-minute break after 8 driving hours cannot be "
                    "verified (%s)" % (driving, RULE_BREAK)))
            elif day.break_minutes < break_threshold:
                over = _over_minutes(driving - BREAK_AFTER_HOURS)
                findings.append(Finding(
                    "error", RULE_BREAK, driver_id, name, log_date,
                    "drove %.2f hours with only a %.0f-minute break, under "
                    "the %.0f-minute break required after 8 driving hours "
                    "(%s)"
                    % (driving, day.break_minutes, break_threshold,
                       RULE_BREAK),
                    over_minutes=over))
        limit = day.cycle_limit if day.cycle_limit is not None else cycle_default
        cycle = _cycle_hours(day, limit)
        if cycle is not None and not day.restart_taken:
            if cycle > limit:
                over = _over_minutes(cycle - limit)
                findings.append(Finding(
                    "error", RULE_CYCLE, driver_id, name, log_date,
                    "cycle total %.2f hours exceeds the %d-hour limit by "
                    "%d minutes with no 34-hour restart (%s)"
                    % (cycle, limit, over, RULE_CYCLE),
                    over_minutes=over))
            elif cycle >= limit - NEAR_CYCLE_HOURS:
                findings.append(Finding(
                    "warning", RULE_CYCLE, driver_id, name, log_date,
                    "cycle total %.2f hours is within %.0f hours of the "
                    "%d-hour limit (%s)"
                    % (cycle, NEAR_CYCLE_HOURS, limit, RULE_CYCLE)))
        if day.certified is False:
            findings.append(Finding(
                "error", RULE_CERT, driver_id, name, log_date,
                "log was never reviewed and certified by the driver (%s)"
                % RULE_CERT))
        if (driving is not None and on_duty is not None
                and driving + on_duty > 24.0):
            findings.append(Finding(
                "error", RULE_RECORD, driver_id, name, log_date,
                "impossible day: driving %.2f hours plus on-duty %.2f "
                "hours is over 24 hours in a day (%s)"
                % (driving, on_duty, RULE_RECORD)))
        if driving is not None and driving > 0 and on_duty == 0:
            findings.append(Finding(
                "error", RULE_RECORD, driver_id, name, log_date,
                "impossible day: %.2f driving hours with zero on-duty "
                "hours (%s)" % (driving, RULE_RECORD)))
    by_driver = {}
    for day in days:
        by_driver.setdefault(day.driver_id, []).append(day)
    for driver_id in sorted(by_driver):
        group = by_driver[driver_id]
        name = next((item.driver_name for item in group
                     if item.driver_name), "")
        dates = sorted(item.log_date for item in group)
        first, last = dates[0], dates[-1]
        present = set(dates)
        end = last if last < as_of_date else as_of_date
        current = first
        while current <= end:
            if current not in present:
                findings.append(Finding(
                    "error", RULE_LOG, driver_id, name, current,
                    "no log on file for %s, a daily record is required "
                    "(%s)" % (current.isoformat(), RULE_LOG)))
            current += timedelta(days=1)
        gap = (as_of_date - last).days
        if gap > 1:
            findings.append(Finding(
                "warning", RULE_LOG, driver_id, name, last,
                "no log since %s, %d days before the as-of date (%s)"
                % (last.isoformat(), gap, RULE_LOG)))
    return findings


def summarize(days, findings, rows):
    """Return the summary counts and the per-driver repeat offender table."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings if item.severity == "warning")
    drivers = sorted({day.driver_id for day in days})
    by_rule = {}
    for item in findings:
        if item.severity == "error":
            by_rule[item.rule] = by_rule.get(item.rule, 0) + 1
    per_driver = {}
    for item in findings:
        row = per_driver.setdefault(item.driver_id, {
            "driver_id": item.driver_id,
            "driver_name": item.driver_name,
            "errors": 0, "warnings": 0, "over_minutes": 0,
            "worst_day": None, "worst_minutes": 0,
            "by_day": {}})
        if item.severity == "error":
            row["errors"] += 1
        else:
            row["warnings"] += 1
        if item.over_minutes:
            row["over_minutes"] += item.over_minutes
            if item.log_date is not None:
                key = item.log_date.isoformat()
                row["by_day"][key] = (row["by_day"].get(key, 0)
                                      + item.over_minutes)
    table = []
    for driver_id in drivers:
        row = per_driver.get(driver_id)
        if row is None:
            table.append({
                "driver_id": driver_id,
                "driver_name": next((day.driver_name for day in days
                                     if day.driver_id == driver_id), ""),
                "errors": 0, "warnings": 0, "over_minutes": 0,
                "worst_day": ""})
            continue
        worst_day = ""
        if row["by_day"]:
            worst_day = max(sorted(row["by_day"]),
                            key=lambda key: row["by_day"][key])
        table.append({
            "driver_id": row["driver_id"],
            "driver_name": row["driver_name"],
            "errors": row["errors"],
            "warnings": row["warnings"],
            "over_minutes": row["over_minutes"],
            "worst_day": worst_day})
    table.sort(key=lambda item: (-item["errors"], -item["over_minutes"],
                                 item["driver_id"]))
    return {
        "rows": rows,
        "drivers": len(drivers),
        "days": len(days),
        "errors": errors,
        "warnings": warnings,
        "findings": len(findings),
        "violations_by_rule": dict(sorted(by_rule.items())),
        "per_driver": table,
    }


def render_text(days, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Rows: %(rows)d, drivers: %(drivers)d, days: %(days)d, "
                 "errors: %(errors)d, warnings: %(warnings)d" % summary)
    if summary["violations_by_rule"]:
        lines.append("")
        lines.append("Violations by rule:")
        for rule, count in summary["violations_by_rule"].items():
            lines.append("  %s  %d" % (rule, count))
    over_by_rule = {}
    for item in findings:
        if item.over_minutes is not None and item.over_minutes > 0:
            over_by_rule[item.rule] = over_by_rule.get(item.rule, 0) + item.over_minutes
    if over_by_rule:
        lines.append("")
        lines.append("Over-limit minutes by rule:")
        for rule, minutes in over_by_rule.items():
            lines.append("  %s  %d" % (rule, minutes))
    lines.append("")
    lines.append("Repeat offenders:")
    lines.append("%-8s %-18s %6s %8s %10s %12s"
                 % ("driver", "name", "errors", "warnings", "over (min)",
                    "worst day"))
    for row in summary["per_driver"]:
        lines.append("%-8s %-18s %6d %8d %10d %12s"
                     % (row["driver_id"], row["driver_name"][:18],
                        row["errors"], row["warnings"],
                        row["over_minutes"], row["worst_day"] or "-"))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All logs clean.")
    return "\n".join(lines) + "\n"


def render_json(days, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="truck-hos-doctor",
        description="Audit an ELD duty-status CSV export against the "
                    "FMCSA hours of service rules in 49 CFR Part 395.")
    parser.add_argument("csv_file", help="ELD duty-status CSV export to audit")
    parser.add_argument("--as-of", default=None,
                        help="date to compare logs against, for example "
                             "2026-12-04 (default: today)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on warnings")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--drivers", metavar="ID[,ID...]",
                        help="audit only the listed driver IDs")
    parser.add_argument("--cycle", type=int, choices=(60, 70), default=70,
                        help="cycle limit in hours when a row has no "
                             "cycle_limit, 60 or 70 (default: 70)")
    parser.add_argument("--break-minutes", type=float, default=30.0,
                        help="break length in minutes required after 8 "
                             "cumulative driving hours (default: 30)")
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    if args.as_of is None:
        as_of = datetime.now().date()
    else:
        as_of = parse_date_value(args.as_of)
        if as_of is None:
            print("error: --as-of %r is not a readable date"
                  % args.as_of, file=sys.stderr)
            return 2
    drivers = None
    if args.drivers is not None:
        drivers = {item.strip() for item in args.drivers.split(",")}
        if "" in drivers:
            print("error: --drivers requires nonempty driver IDs", file=sys.stderr)
            return 2
    try:
        days, findings, rows = parse_csv(args.csv_file, drivers)
    except (OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(days, as_of, args.cycle, args.break_minutes))
    summary = summarize(days, findings, rows)
    if args.json:
        report = render_json(days, findings, summary)
    else:
        report = render_text(days, findings, summary)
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
