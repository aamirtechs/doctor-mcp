#!/usr/bin/env python3
"""Offline auditor for a Calendly invitee and event export CSV.

Calendly will happily export a double-booked host, two
meetings with no buffer between them, a canceled invitee
who never rebooked, a guest booked for 3am their time, an
empty intake form, a disposable email address, and a
Saturday booking nobody meant to offer, and none of it
shows up until the no-show. Calendly's own reporting
charts the bookings as recorded. This tool audits the
export itself for the contradictions: overlapping times,
cancellations that never came back, timezone risk, missing
answers, and bookings outside working hours.

Zero dependencies, Python 3.9 or newer, no network. No
invitee data leaves the machine.

Usage:
    python3 calendly_booking_doctor.py invitees-export.csv
    python3 calendly_booking_doctor.py export.csv --strict
    python3 calendly_booking_doctor.py export.csv --json

Exit codes: 0 clean at the fail level, 1 findings at or
above the fail level, 2 file or usage error.
"""

import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

__version__ = "1.0.0"
VERSION = __version__

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

# Header aliases: canonical field -> spellings seen in
# Calendly exports and in hand-built spreadsheets. Headers
# are normalized (lowercase, underscores, hyphens, and
# parentheses folded to spaces) before matching. Intake
# question and answer columns are matched by prefix, so
# "Question 1" and "Answer 1" style columns work too.
FIELD_ALIASES = {
    "event_id": ("event id", "invitee id", "booking id", "id",
                 "event uuid", "invitee uuid", "uuid"),
    "event_type": ("event type", "event type name",
                   "event name", "meeting type", "event",
                   "type"),
    "start": ("start time", "start", "event start",
              "start date", "meeting start",
              "scheduled start", "event start time",
              "start time utc"),
    "end": ("end time", "end", "event end", "end date",
            "meeting end", "scheduled end",
            "event end time", "end time utc"),
    "invitee_name": ("invitee name", "name", "invitee",
                     "guest name", "attendee name",
                     "invitee full name"),
    "invitee_email": ("invitee email", "email",
                      "guest email", "attendee email",
                      "invitee email address",
                      "email address"),
    "timezone": ("invitee time zone", "invitee timezone",
                 "time zone", "timezone", "tz",
                 "invitee tz", "guest time zone",
                 "guest timezone"),
    "canceled": ("canceled", "cancelled", "is canceled",
                 "is cancelled", "canceled flag",
                 "cancelled flag"),
    "status": ("status", "event status", "invitee status",
               "booking status"),
    "host": ("host", "host name", "organizer",
             "organizer name", "user", "team member",
             "assigned to", "host email", "organizer email",
             "calendly user"),
    "created": ("created", "created at", "booking created",
                "date booked", "booked at", "booking time",
                "created date", "invitee created",
                "invitee created at", "booked on"),
    "location": ("location", "meeting location", "where"),
    "questions_answers": ("questions and answers",
                          "questions answers",
                          "intake answers", "answers",
                          "question answers"),
}

DATE_FIELDS = ("start", "end", "created")
FIELD_LABELS = {
    "start": "start time",
    "end": "end time",
    "created": "created time",
}

TRUE_WORDS = ("true", "yes", "y", "1", "canceled",
              "cancelled")
FALSE_WORDS = ("false", "no", "n", "0", "active",
               "confirmed", "scheduled", "")

STATUS_ALIASES = {
    "active": "active",
    "confirmed": "active",
    "scheduled": "active",
    "booked": "active",
    "upcoming": "active",
    "canceled": "canceled",
    "cancelled": "canceled",
    "completed": "completed",
    "complete": "completed",
    "done": "completed",
    "no show": "no-show",
    "no-show": "no-show",
    "noshow": "no-show",
    "rescheduled": "rescheduled",
}

DISPOSABLE_DOMAINS = (
    "mailinator.com", "tempmail.com", "temp-mail.org",
    "guerrillamail.com", "10minutemail.com", "yopmail.com",
    "throwawaymail.com", "getnada.com", "maildrop.cc",
    "sharklasers.com", "trashmail.com", "fakeinbox.com",
    "dispostable.com", "mintemail.com", "emailondeck.com",
    "burnermail.io", "mohmal.com", "tempinbox.com",
)

PLACEHOLDER_NAMES = ("test", "testing", "asdf", "qwerty",
                     "xxx", "n/a", "na", "none", "unknown",
                     "guest", "invitee")

# Approximate standard-time UTC offsets in hours for the
# timezone names Calendly exports. This is a heuristic:
# daylight saving time is ignored, so a flagged local time
# can be an hour off near a boundary. An explicit offset
# in the export (UTC+05:30, GMT-8, +05:00) always wins.
TIMEZONE_OFFSETS = {
    "utc": 0, "gmt": 0, "europe/london": 0,
    "europe/dublin": 0, "europe/lisbon": 0,
    "africa/casablanca": 1, "europe/paris": 1,
    "europe/berlin": 1, "europe/madrid": 1,
    "europe/rome": 1, "europe/amsterdam": 1,
    "europe/brussels": 1, "europe/stockholm": 1,
    "europe/warsaw": 1, "africa/lagos": 1,
    "europe/athens": 2, "europe/bucharest": 2,
    "europe/helsinki": 2, "africa/cairo": 2,
    "africa/johannesburg": 2, "asia/jerusalem": 2,
    "europe/moscow": 3, "europe/istanbul": 3,
    "asia/riyadh": 3, "africa/nairobi": 3,
    "asia/dubai": 4, "asia/baku": 4,
    "asia/karachi": 5, "asia/tashkent": 5,
    "asia/kolkata": 5.5, "asia/calcutta": 5.5,
    "asia/colombo": 5.5, "asia/kathmandu": 5.75,
    "asia/dhaka": 6, "asia/almaty": 6,
    "asia/bangkok": 7, "asia/jakarta": 7,
    "asia/ho chi minh": 7, "asia/singapore": 8,
    "asia/shanghai": 8, "asia/hong kong": 8,
    "asia/taipei": 8, "asia/manila": 8,
    "australia/perth": 8, "asia/tokyo": 9,
    "asia/seoul": 9, "australia/adelaide": 9.5,
    "australia/sydney": 10, "australia/melbourne": 10,
    "australia/brisbane": 10, "pacific/auckland": 12,
    "atlantic/azores": -1, "america/sao paulo": -3,
    "america/argentina/buenos aires": -3,
    "america/santiago": -4, "america/halifax": -4,
    "america/caracas": -4, "america/new york": -5,
    "america/toronto": -5, "america/bogota": -5,
    "america/lima": -5, "america/chicago": -6,
    "america/mexico city": -6, "america/denver": -7,
    "america/phoenix": -7, "america/los angeles": -8,
    "america/vancouver": -8, "america/tijuana": -8,
    "america/anchorage": -9, "pacific/honolulu": -10,
    "est": -5, "edt": -4, "cst": -6, "cdt": -5,
    "mst": -7, "mdt": -6, "pst": -8, "pdt": -7,
    "akst": -9, "hst": -10, "cet": 1, "cest": 2,
    "eet": 2, "ist": 5.5, "pht": 8, "sgt": 8,
    "jst": 9, "kst": 9, "aest": 10, "nzst": 12,
    "bst": 1, "ist (india)": 5.5,
    "eastern time": -5, "central time": -6,
    "mountain time": -7, "pacific time": -8,
    "eastern": -5, "central": -6, "mountain": -7,
    "pacific": -8,
}

EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")


@dataclass
class Finding:
    code: str
    severity: str  # "error" or "warning"
    booking_id: str
    invitee: str
    message: str
    row: int = 0

    def to_dict(self):
        return {
            "code": self.code,
            "severity": self.severity,
            "booking_id": self.booking_id,
            "invitee": self.invitee,
            "message": self.message,
            "row": self.row,
        }


@dataclass
class Booking:
    row: int
    booking_id: str = ""
    event_type: str = ""
    invitee_name: str = ""
    invitee_email: str = ""
    timezone_raw: str = ""
    canceled_raw: str = ""
    canceled: object = None       # True, False, or None
    status_raw: str = ""
    status: str = ""              # active, canceled, ...
    host: str = ""
    location: str = ""
    answers: list = field(default_factory=list)
    dates: dict = field(default_factory=dict)
    date_raw: dict = field(default_factory=dict)

    @property
    def label(self):
        return self.booking_id or "row %d" % self.row

    @property
    def invitee(self):
        return self.invitee_email or self.invitee_name

    @property
    def is_canceled(self):
        if self.canceled is not None:
            return bool(self.canceled)
        return self.status == "canceled"

    @property
    def is_active(self):
        return not self.is_canceled

    def date(self, name):
        return self.dates.get(name)

    @property
    def start(self):
        return self.dates.get("start")

    @property
    def end(self):
        return self.dates.get("end")

    @property
    def effective_end(self):
        """End, or start plus 30 minutes when end is
        missing, so overlap checks still see the slot."""
        if self.end is not None:
            return self.end
        if self.start is not None:
            return self.start + timedelta(minutes=30)
        return None


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
    "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y/%m/%d",
    "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M", "%m/%d/%Y",
    "%d/%m/%Y %H:%M", "%d/%m/%Y",
    "%d %b %Y %H:%M", "%d %b %Y", "%d %B %Y",
    "%b %d %Y %I:%M %p", "%b %d %Y", "%B %d %Y",
    "%d-%b-%Y", "%d-%B-%Y",
    "%Y-%m-%d %I:%M %p",
)

_OFFSET_TAIL = re.compile(
    r"([+-])(\d{1,2})(?::?(\d{2}))?\s*$")


def parse_timestamp(text):
    """Parse a date or timestamp, or return None.

    Accepts ISO 8601 and common export forms. When the
    value carries an explicit UTC offset (or Z), it is
    converted to UTC and returned naive, so every booking
    is compared on one clock. A value with no offset is
    taken as written: the host clock, which the audit
    treats as UTC plus --host-utc-offset for the invitee
    local time check.
    """
    if text is None:
        return None
    text = str(text).strip()
    if not text:
        return None
    cleaned = text.replace("T", " ").strip()
    offset = None
    if re.search(r"(Z|UTC|GMT)$", cleaned, re.IGNORECASE):
        offset = 0.0
        cleaned = re.sub(r"\s*(Z|UTC|GMT)$", "", cleaned,
                         flags=re.IGNORECASE).strip()
    else:
        match = _OFFSET_TAIL.search(cleaned)
        # Only treat a trailing +HH:MM as an offset when a
        # time precedes it, so a bare date stays a date.
        if match and re.search(r"\d:\d\d", cleaned):
            sign = 1 if match.group(1) == "+" else -1
            offset = sign * (int(match.group(2))
                             + int(match.group(3) or 0) / 60.0)
            cleaned = cleaned[:match.start()].strip()
    cleaned = re.sub(r"\.\d+$", "", cleaned)
    cleaned = cleaned.replace(",", "")
    cleaned = re.sub(r"\s+", " ", cleaned)
    for fmt in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
        if offset is not None:
            parsed = parsed - timedelta(hours=offset)
        return parsed
    return None


def parse_canceled(text):
    """Return True, False, or None when unreadable."""
    if text is None:
        return None
    key = str(text).strip().lower()
    if key in TRUE_WORDS:
        return True
    if key in FALSE_WORDS:
        return False
    return None


def normalize_status(text):
    if text is None:
        return ""
    key = re.sub(r"\s+", " ", str(text).strip().lower())
    return STATUS_ALIASES.get(key, "")


def parse_timezone_offset(text):
    """UTC offset in hours for a timezone cell, or None.

    An explicit offset (UTC+05:30, GMT-8, +05:00) wins.
    Otherwise the name is looked up in TIMEZONE_OFFSETS,
    an approximate standard-time table (daylight saving
    ignored). A name with a parenthetical, like
    "America/New_York (EST)", is tried whole and then by
    its parts.
    """
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    match = re.search(
        r"(?:utc|gmt)\s*([+-])\s*(\d{1,2})(?::(\d{2}))?",
        raw, re.IGNORECASE)
    if not match:
        match = re.match(r"^([+-])(\d{1,2})(?::(\d{2}))?$",
                         raw)
    if match:
        sign = 1 if match.group(1) == "+" else -1
        return sign * (int(match.group(2))
                       + int(match.group(3) or 0) / 60.0)
    key = raw.lower().replace("_", " ")
    key = re.sub(r"\s+", " ", key).strip()
    if key in TIMEZONE_OFFSETS:
        return TIMEZONE_OFFSETS[key]
    # Try the part before a parenthesis, then inside it.
    parts = re.split(r"[()]", key)
    for part in parts:
        part = part.strip()
        if part in TIMEZONE_OFFSETS:
            return TIMEZONE_OFFSETS[part]
    # Last resort: the city after the final slash.
    if "/" in key:
        city = key.rsplit("/", 1)[-1].strip()
        for name, offset in TIMEZONE_OFFSETS.items():
            if name.endswith("/" + city):
                return offset
    return None


def valid_email(text):
    return bool(EMAIL_RE.match(str(text or "").strip()))


def email_domain(text):
    text = str(text or "").strip().lower()
    return text.rsplit("@", 1)[-1] if "@" in text else ""


def normalize_header(name):
    text = str(name or "").strip().lstrip("\ufeff").lower()
    text = re.sub(r"[_\-()\[\]:]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def normalize_name(text):
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def format_offset(hours):
    sign = "+" if hours >= 0 else "-"
    whole = int(abs(hours))
    minutes = int(round((abs(hours) - whole) * 60))
    if minutes == 60:
        whole += 1
        minutes = 0
    return "UTC%s%02d:%02d" % (sign, whole, minutes)


def parse_clock(text):
    """Parse HH:MM (24 hour) to a time, or raise."""
    match = re.match(r"^(\d{1,2}):(\d{2})$", str(text).strip())
    if not match:
        raise argparse.ArgumentTypeError(
            "invalid time: %r (use HH:MM)" % text)
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise argparse.ArgumentTypeError(
            "invalid time: %r (use HH:MM)" % text)
    return time(hour, minute)


def default_opts():
    return {
        "buffer_minutes": 10,
        "work_start": time(9, 0),
        "work_end": time(17, 0),
        "host_utc_offset": 0.0,
        "min_lead_hours": 1.0,
        "max_lead_days": 90.0,
        "format": "text",
        "strict": False,
        "check": False,
        "fail_on": "error",
        "verbose": False,
        "max_examples": 5,
    }


# ---------------------------------------------------------------------------
# CSV reading
# ---------------------------------------------------------------------------

class InputError(Exception):
    pass


def parse_csv_text(text, as_of):
    reader = csv.reader(io.StringIO(text))
    return _parse_reader(reader, as_of)


def parse_csv(path, as_of):
    if path == "-":
        return parse_csv_text(sys.stdin.read(), as_of)
    try:
        with open(path, "r", encoding="utf-8-sig",
                  newline="") as handle:
            return _parse_reader(csv.reader(handle), as_of)
    except OSError as exc:
        raise InputError("cannot read %s: %s" % (path, exc))


def _is_answer_header(normalized):
    return bool(re.match(r"^(answer|response)\b",
                         normalized)) or \
        normalized in ("answers",)


def _is_question_header(normalized):
    return bool(re.match(r"^(question|intake question)\b",
                         normalized))


def _parse_reader(reader, as_of):
    """Return (bookings, findings, columns_present, rows).

    Malformed rows (more or fewer cells than the header)
    become findings and are skipped, never silently
    shifted into the wrong columns.
    """
    rows = [row for row in reader
            if row and any(cell.strip() for cell in row)]
    if not rows:
        raise InputError("file is empty: no header row")
    header = rows[0]
    alias_to_field = {}
    for field_name, aliases in FIELD_ALIASES.items():
        for alias in aliases:
            alias_to_field.setdefault(alias, field_name)
    columns = {}        # field -> index, first match wins
    answer_columns = []  # indexes of intake answer cells
    question_columns = []
    for index, name in enumerate(header):
        normalized = normalize_header(name)
        field_name = alias_to_field.get(normalized)
        if field_name and field_name not in columns:
            columns[field_name] = index
        elif _is_answer_header(normalized):
            answer_columns.append(index)
        elif _is_question_header(normalized):
            question_columns.append(index)
    if not answer_columns and \
            "questions_answers" not in columns:
        # Question columns with no paired answer columns
        # still count as intake cells to check. When real
        # answer columns exist the question text itself is
        # never counted as an answer.
        answer_columns = question_columns
    if not any(name in columns for name in
               ("start", "invitee_email", "event_type")):
        raise InputError(
            "no Start Time, Invitee Email, or Event Type "
            "column found, so this is not a Calendly "
            "invitee export")
    present = set(columns)
    if answer_columns:
        present.add("answers")
    bookings = []
    findings = []
    data_rows = 0
    for offset, row in enumerate(rows[1:]):
        row_number = offset + 2
        data_rows += 1
        if len(row) != len(header):
            findings.append(Finding(
                "malformed-row", "error", "", "",
                "row %d has %d cells but the header has %d; "
                "the row was skipped" % (row_number, len(row),
                                         len(header)),
                row_number))
            continue

        def cell(field_name):
            index = columns.get(field_name)
            return row[index].strip() if index is not None else ""

        booking = Booking(row=row_number)
        booking.booking_id = cell("event_id")
        booking.event_type = cell("event_type")
        booking.invitee_name = cell("invitee_name")
        booking.invitee_email = cell("invitee_email")
        booking.timezone_raw = cell("timezone")
        booking.canceled_raw = cell("canceled")
        booking.canceled = parse_canceled(booking.canceled_raw) \
            if "canceled" in present else None
        booking.status_raw = cell("status")
        booking.status = normalize_status(booking.status_raw)
        booking.host = cell("host")
        booking.location = cell("location")
        combined = cell("questions_answers")
        if combined:
            booking.answers.append(combined)
        elif "questions_answers" in present:
            booking.answers.append("")
        for index in answer_columns:
            booking.answers.append(row[index].strip())
        for name in DATE_FIELDS:
            raw = cell(name)
            booking.date_raw[name] = raw
            if raw:
                parsed = parse_timestamp(raw)
                if parsed is not None:
                    booking.dates[name] = parsed
        bookings.append(booking)
    return bookings, findings, present, data_rows


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

def _add(findings, code, severity, booking, message):
    findings.append(Finding(code, severity,
                            booking.booking_id,
                            booking.invitee, message,
                            booking.row))


def audit(bookings, present, as_of, opts=None):
    """Run every check. Returns a list of Finding.

    An optional column that is absent entirely switches
    its checks off instead of flagging every row.
    Canceled bookings skip the checks that only matter
    for a meeting that will happen (overlap, buffer,
    working hours, intake, timezone risk, lead time).
    """
    opts = opts or default_opts()
    findings = []
    seen_ids = {}
    for booking in bookings:
        _audit_one(booking, present, as_of, opts, findings)
        if "event_id" in present:
            if not booking.booking_id:
                _add(findings, "empty-booking-id", "error",
                     booking,
                     "row %d has no booking id" % booking.row)
            elif booking.booking_id in seen_ids:
                _add(findings, "duplicate-booking-id", "error",
                     booking,
                     "booking id %s also appears on row %d"
                     % (booking.booking_id,
                        seen_ids[booking.booking_id]))
            else:
                seen_ids[booking.booking_id] = booking.row
    _audit_overlaps(bookings, present, opts, findings)
    _audit_duplicates(bookings, findings)
    _audit_cancellations(bookings, as_of, findings)
    _audit_cancellation_rates(bookings, findings)
    findings.sort(key=lambda f: (f.severity != "error",
                                 f.code, f.row))
    return findings


def _audit_one(booking, present, as_of, opts, findings):
    start = booking.start
    end = booking.end
    created = booking.date("created")
    active = booking.is_active

    # --- identity ----------------------------------------------
    if "event_type" in present and not booking.event_type:
        _add(findings, "missing-event-type", "warning",
             booking, "booking has no event type")
    if "invitee_name" in present:
        if not booking.invitee_name:
            _add(findings, "missing-invitee-name", "warning",
                 booking,
                 "invitee has no name; the host walks in "
                 "blind")
        elif normalize_name(booking.invitee_name) in \
                PLACEHOLDER_NAMES:
            _add(findings, "placeholder-invitee-name",
                 "warning", booking,
                 "invitee name %r looks like a placeholder "
                 "or a test booking" % booking.invitee_name)
    if "invitee_email" in present:
        if not booking.invitee_email:
            _add(findings, "missing-invitee-email", "error",
                 booking,
                 "invitee has no email, so no confirmation "
                 "or reminder can reach them")
        elif not valid_email(booking.invitee_email):
            _add(findings, "invalid-invitee-email", "error",
                 booking,
                 "invitee email %r does not parse as an "
                 "email address" % booking.invitee_email)
        elif email_domain(booking.invitee_email) in \
                DISPOSABLE_DOMAINS:
            _add(findings, "disposable-invitee-email",
                 "warning", booking,
                 "invitee email %s is on a disposable "
                 "domain; reminders and follow-up will "
                 "bounce into the void"
                 % booking.invitee_email)
    if "host" in present and active and not booking.host:
        _add(findings, "missing-host", "warning", booking,
             "active booking has no host")

    # --- canceled flag and status -------------------------------
    if "canceled" in present and booking.canceled_raw \
            and booking.canceled is None:
        _add(findings, "invalid-canceled-flag", "error",
             booking,
             "canceled value %r is not true or false"
             % booking.canceled_raw)
    if "status" in present and booking.status_raw \
            and not booking.status:
        _add(findings, "invalid-status", "warning", booking,
             "status %r is not a status this audit knows"
             % booking.status_raw)
    if booking.canceled is not None and booking.status:
        if booking.canceled and booking.status == "active":
            _add(findings, "status-contradiction", "error",
                 booking,
                 "canceled flag is true but the status says "
                 "active; one report will count a meeting "
                 "that is not happening")
        elif not booking.canceled and \
                booking.status == "canceled":
            _add(findings, "status-contradiction", "error",
                 booking,
                 "status says canceled but the canceled "
                 "flag is false")
    if booking.status == "active" and start is not None \
            and (booking.effective_end or start) < as_of:
        _add(findings, "past-event-still-active", "warning",
             booking,
             "event ended %s but the status still says "
             "active; it was never completed, canceled, or "
             "marked no-show"
             % (booking.effective_end or start).strftime(
                 "%Y-%m-%d %H:%M"))

    # --- times ---------------------------------------------------
    for name in DATE_FIELDS:
        raw = booking.date_raw.get(name, "")
        if raw and name not in booking.dates:
            _add(findings, "invalid-timestamp", "error",
                 booking,
                 "%s %r does not parse as a date"
                 % (FIELD_LABELS[name], raw))
    if "start" in present and start is None \
            and not booking.date_raw.get("start"):
        _add(findings, "missing-start-time", "error", booking,
             "booking has no start time")
    if "end" in present and active and end is None \
            and not booking.date_raw.get("end") \
            and start is not None:
        _add(findings, "missing-end-time", "warning", booking,
             "active booking has no end time; overlap "
             "checks assume 30 minutes")
    if start is not None and end is not None:
        if end < start:
            _add(findings, "end-before-start", "error",
                 booking,
                 "end time %s is before the start time %s"
                 % (end.strftime("%Y-%m-%d %H:%M"),
                    start.strftime("%Y-%m-%d %H:%M")))
        elif end == start:
            _add(findings, "zero-duration", "warning",
                 booking,
                 "end time equals the start time; a zero "
                 "minute meeting")
        elif (end - start) > timedelta(hours=4):
            _add(findings, "long-duration", "warning",
                 booking,
                 "booking runs %.1f hours; check the end "
                 "time is not a data entry slip"
                 % ((end - start).total_seconds() / 3600.0))
    if created is not None and start is not None \
            and created > start:
        _add(findings, "created-after-start", "error",
             booking,
             "booking was created %s, after the event "
             "start %s"
             % (created.strftime("%Y-%m-%d %H:%M"),
                start.strftime("%Y-%m-%d %H:%M")))

    if not active or start is None:
        return

    # --- working hours and weekends ------------------------------
    work_start = opts["work_start"]
    work_end = opts["work_end"]
    end_clock = (end or booking.effective_end).time()
    crosses_midnight = end is not None and \
        end.date() > start.date()
    if start.time() < work_start or start.time() >= work_end \
            or crosses_midnight or end_clock > work_end:
        _add(findings, "outside-working-hours", "warning",
             booking,
             "booking runs %s to %s, outside working hours "
             "%s to %s"
             % (start.strftime("%H:%M"),
                (end or booking.effective_end).strftime(
                    "%H:%M"),
                work_start.strftime("%H:%M"),
                work_end.strftime("%H:%M")))
    if start.weekday() >= 5:
        _add(findings, "weekend-booking", "warning", booking,
             "booking starts on a %s"
             % start.strftime("%A"))

    # --- invitee timezone risk ------------------------------------
    if "timezone" in present:
        if not booking.timezone_raw:
            _add(findings, "missing-invitee-timezone",
                 "warning", booking,
                 "invitee has no time zone recorded, so "
                 "nobody can tell what local time they "
                 "booked for")
        else:
            offset = parse_timezone_offset(
                booking.timezone_raw)
            if offset is None:
                _add(findings, "unknown-invitee-timezone",
                     "warning", booking,
                     "invitee time zone %r is not a name or "
                     "offset this audit can read"
                     % booking.timezone_raw)
            else:
                # Start is on the host clock (UTC plus the
                # host offset). Invitee local time shifts
                # by the difference between the offsets.
                local = start + timedelta(
                    hours=offset - opts["host_utc_offset"])
                reasons = []
                if local.hour < 7 or local.hour >= 22:
                    reasons.append(
                        "starts at %s invitee local time"
                        % local.strftime("%H:%M"))
                if abs(offset - opts["host_utc_offset"]) >= 9:
                    reasons.append(
                        "invitee is %s, %.1f hours from the "
                        "host clock"
                        % (format_offset(offset),
                           abs(offset
                               - opts["host_utc_offset"])))
                if reasons:
                    _add(findings, "invitee-timezone-risk",
                         "warning", booking,
                         "no-show risk: %s (time zone %r; "
                         "named zones use approximate "
                         "standard offsets)"
                         % (" and ".join(reasons),
                            booking.timezone_raw))

    # --- intake answers --------------------------------------------
    if "answers" in present or \
            "questions_answers" in present:
        missing = sum(1 for answer in booking.answers
                      if not answer)
        if booking.answers and missing:
            _add(findings, "missing-intake-answers",
                 "warning", booking,
                 "%d of %d intake answer(s) are blank; "
                 "the host has to ask cold"
                 % (missing, len(booking.answers)))

    # --- booking lead time ------------------------------------------
    if created is not None and created <= start:
        lead_hours = (start - created).total_seconds() / 3600.0
        if lead_hours < opts["min_lead_hours"]:
            _add(findings, "short-lead-time", "warning",
                 booking,
                 "booked only %.1f hours before the start; "
                 "the host may not see it in time"
                 % lead_hours)
        elif lead_hours > opts["max_lead_days"] * 24:
            _add(findings, "long-lead-time", "warning",
                 booking,
                 "booked %.0f days before the start; "
                 "far-out bookings are the ones people "
                 "forget" % (lead_hours / 24.0))


def _host_key(booking, present):
    if "host" in present:
        return normalize_name(booking.host) or "(no host)"
    return "(all hosts)"


def _audit_overlaps(bookings, present, opts, findings):
    """Double bookings and missing buffers, per host.

    Only active bookings with a start time take part.
    When the export has no host column every booking is
    treated as one host's calendar, which the report
    says out loud. Touching meetings (one ends exactly
    when the next starts) are not double bookings, but
    they have no buffer.
    """
    by_host = defaultdict(list)
    for booking in bookings:
        if booking.is_active and booking.start is not None \
                and (booking.end is None
                     or booking.end > booking.start):
            by_host[_host_key(booking, present)].append(booking)
    buffer_minutes = opts["buffer_minutes"]
    for host, group in by_host.items():
        group.sort(key=lambda b: (b.start, b.row))
        for index, booking in enumerate(group):
            for earlier in group[:index]:
                if booking.start < earlier.effective_end and \
                        earlier.start < booking.effective_end:
                    _add(findings, "double-booking", "error",
                         booking,
                         "overlaps booking %s (%s to %s) on "
                         "the same host calendar (%s)"
                         % (earlier.label,
                            earlier.start.strftime(
                                "%Y-%m-%d %H:%M"),
                            earlier.effective_end.strftime(
                                "%H:%M"),
                            booking.host or host))
                    break
        if buffer_minutes <= 0:
            continue
        for previous, booking in zip(group, group[1:]):
            gap = (booking.start
                   - previous.effective_end).total_seconds() / 60.0
            if 0 <= gap < buffer_minutes:
                _add(findings, "no-buffer", "warning", booking,
                     "starts %.0f minutes after booking %s "
                     "ends; the buffer is %d minutes, so "
                     "one overrun eats this meeting"
                     % (gap, previous.label, buffer_minutes))


def _audit_duplicates(bookings, findings):
    """Same invitee, same event type, same day, twice."""
    seen = {}
    for booking in bookings:
        if not booking.is_active or booking.start is None:
            continue
        email = normalize_name(booking.invitee_email)
        if not email:
            continue
        key = (email, normalize_name(booking.event_type),
               booking.start.date())
        if key in seen:
            _add(findings, "duplicate-same-day", "warning",
                 booking,
                 "same invitee already has a %r booking "
                 "that day (booking %s); one of them is "
                 "probably a duplicate"
                 % (booking.event_type or "(no event type)",
                    seen[key].label))
        else:
            seen[key] = booking


def _is_completed(booking, as_of):
    if booking.is_canceled:
        return False
    if booking.status in ("completed", "no-show"):
        return True
    if booking.status == "active":
        return False
    return booking.start is not None and booking.start < as_of


def _audit_cancellations(bookings, as_of, findings):
    """Cancellation patterns per invitee email.

    One finding per invitee, by strength: three or more
    cancellations is a reschedule loop; two with nothing
    completed and nothing rebooked is repeat
    cancellations; one with no later active booking is
    canceled and never rebooked. The stronger finding
    replaces the weaker ones so one invitee is not
    flagged three times for the same story.
    """
    by_email = defaultdict(list)
    for booking in bookings:
        email = normalize_name(booking.invitee_email)
        if email and valid_email(email):
            by_email[email].append(booking)
    for email, group in by_email.items():
        canceled = [b for b in group if b.is_canceled]
        if not canceled:
            continue
        active = [b for b in group if b.is_active]
        completed = [b for b in group
                     if _is_completed(b, as_of)]
        canceled.sort(key=lambda b: (b.start or datetime.min,
                                     b.row))
        last_canceled = canceled[-1]
        rebooked = any(
            b.start is not None
            and last_canceled.start is not None
            and b.start > last_canceled.start
            for b in active)
        upcoming = any(b.start is not None
                       and b.start >= as_of for b in active)
        if len(canceled) >= 3:
            _add(findings, "reschedule-loop", "warning",
                 canceled[2],
                 "invitee %s has canceled %d times%s; "
                 "chasing a slot is not working, send a "
                 "shorter option or ask what changed"
                 % (email, len(canceled),
                    "" if rebooked else
                    " and never rebooked"))
        elif len(canceled) == 2 and not completed \
                and not upcoming:
            _add(findings, "repeat-cancellations",
                 "warning", canceled[1],
                 "invitee %s canceled twice with no "
                 "completed meeting and nothing rebooked"
                 % email)
        elif not rebooked and not upcoming:
            _add(findings, "canceled-never-rebooked",
                 "warning", last_canceled,
                 "invitee %s canceled and has no later "
                 "active booking; the lead went quiet"
                 % email)


def _audit_cancellation_rates(bookings, findings):
    """Event types canceling at 40 percent or more over
    at least five bookings. One finding per event type,
    attached to its first canceled booking."""
    by_type = defaultdict(list)
    for booking in bookings:
        if booking.event_type:
            by_type[booking.event_type].append(booking)
    for event_type, group in by_type.items():
        if len(group) < 5:
            continue
        canceled = [b for b in group if b.is_canceled]
        rate = len(canceled) / len(group)
        if canceled and rate >= 0.4:
            _add(findings, "high-cancellation-rate",
                 "warning", canceled[0],
                 "event type %r cancels %.0f%% of the time "
                 "(%d of %d bookings); the offer, the "
                 "length, or the reminder flow needs work"
                 % (event_type, rate * 100, len(canceled),
                    len(group)))


# ---------------------------------------------------------------------------
# Summary and rendering
# ---------------------------------------------------------------------------

def risk_level(score):
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def _median(values):
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def summarize(bookings, findings, present, as_of):
    errors = sum(1 for f in findings if f.severity == "error")
    warnings = sum(1 for f in findings
                   if f.severity == "warning")
    total = len(bookings)
    health = 100 if total == 0 else max(
        0, 100 - (100 * errors + 20 * warnings) // total)
    canceled = [b for b in bookings if b.is_canceled]
    active = [b for b in bookings if b.is_active]
    completed = [b for b in bookings
                 if _is_completed(b, as_of)]
    upcoming = [b for b in active if b.start is not None
                and b.start >= as_of]
    no_shows = [b for b in bookings
                if b.status == "no-show"]

    def rate_rows(key_of, order=None):
        groups = defaultdict(list)
        for booking in bookings:
            key = key_of(booking)
            if key is not None:
                groups[key].append(booking)
        keys = order if order is not None else sorted(
            groups, key=lambda k: (-len(groups[k]), k))
        rows = []
        for key in keys:
            if key not in groups:
                continue
            group = groups[key]
            group_canceled = sum(1 for b in group
                                 if b.is_canceled)
            rows.append({
                "name": key,
                "bookings": len(group),
                "canceled": group_canceled,
                "cancellation_rate": round(
                    100.0 * group_canceled / len(group), 1),
            })
        return rows

    by_event_type = rate_rows(
        lambda b: b.event_type or "(no event type)")
    weekdays = ("Monday", "Tuesday", "Wednesday",
                "Thursday", "Friday", "Saturday", "Sunday")
    by_weekday = rate_rows(
        lambda b: weekdays[b.start.weekday()]
        if b.start is not None else None,
        order=weekdays)

    durations = [
        (b.end - b.start).total_seconds() / 60.0
        for b in bookings
        if b.start is not None and b.end is not None
        and b.end > b.start]
    leads = [
        (b.start - b.date("created")).total_seconds() / 3600.0
        for b in bookings
        if b.start is not None and b.date("created") is not None
        and b.date("created") <= b.start]
    invitees = {normalize_name(b.invitee_email)
                for b in bookings if b.invitee_email}
    per_invitee = Counter(
        normalize_name(b.invitee_email) for b in bookings
        if b.invitee_email)
    repeat_invitees = sum(1 for count in per_invitee.values()
                          if count > 1)

    per_booking = {}
    for finding in findings:
        entry = per_booking.setdefault(
            finding.row, {"errors": 0, "warnings": 0})
        entry["errors" if finding.severity == "error"
              else "warnings"] += 1
    booking_rows = []
    for booking in bookings:
        counts = per_booking.get(booking.row,
                                 {"errors": 0, "warnings": 0})
        score = 10 * counts["errors"] + 3 * counts["warnings"]
        booking_rows.append({
            "booking_id": booking.booking_id,
            "event_type": booking.event_type,
            "invitee": booking.invitee,
            "host": booking.host,
            "start": booking.start.strftime("%Y-%m-%d %H:%M")
            if booking.start else "",
            "canceled": booking.is_canceled,
            "errors": counts["errors"],
            "warnings": counts["warnings"],
            "score": score, "risk": risk_level(score),
            "row": booking.row,
        })
    booking_rows.sort(key=lambda r: (-r["score"], r["row"]))

    host_rows = {}
    for booking in bookings:
        host = booking.host or "(no host)"
        entry = host_rows.setdefault(
            host, {"host": host, "bookings": 0, "active": 0,
                   "canceled": 0, "errors": 0, "warnings": 0})
        entry["bookings"] += 1
        entry["canceled" if booking.is_canceled
              else "active"] += 1
        counts = per_booking.get(booking.row,
                                 {"errors": 0, "warnings": 0})
        entry["errors"] += counts["errors"]
        entry["warnings"] += counts["warnings"]
    hosts = sorted(host_rows.values(),
                   key=lambda r: (-r["bookings"], r["host"]))

    return {
        "bookings": total,
        "active": len(active),
        "canceled": len(canceled),
        "completed": len(completed),
        "upcoming": len(upcoming),
        "no_shows": len(no_shows),
        "cancellation_rate": (
            round(100.0 * len(canceled) / total, 1)
            if total else None),
        "errors": errors,
        "warnings": warnings,
        "health": health,
        "unique_invitees": len(invitees),
        "repeat_invitees": repeat_invitees,
        "double_bookings": sum(
            1 for f in findings
            if f.code == "double-booking"),
        "no_buffer": sum(1 for f in findings
                         if f.code == "no-buffer"),
        "median_duration_minutes": _median(durations),
        "median_lead_hours": (
            round(_median(leads), 1) if leads else None),
        "by_event_type": by_event_type,
        "by_weekday": by_weekday,
        "hosts": hosts,
        "booking_rows": booking_rows,
        "findings_by_code": dict(Counter(f.code
                                         for f in findings)),
    }


def render_text(summary, findings, opts, as_of, present):
    lines = []
    lines.append("calendly-booking-doctor %s" % VERSION)
    lines.append("Bookings: %d  Active: %d  Canceled: %d  "
                 "Completed: %d  Upcoming: %d"
                 % (summary["bookings"], summary["active"],
                    summary["canceled"], summary["completed"],
                    summary["upcoming"]))
    lines.append("Audit date: %s  Buffer: %d minutes  "
                 "Working hours: %s to %s  Host clock: %s"
                 % (as_of.strftime("%Y-%m-%d %H:%M"),
                    opts["buffer_minutes"],
                    opts["work_start"].strftime("%H:%M"),
                    opts["work_end"].strftime("%H:%M"),
                    format_offset(opts["host_utc_offset"])))
    if "host" not in present:
        lines.append("Note: no host column, so overlap and "
                     "buffer checks treat every booking as "
                     "one host calendar.")
    lines.append("Health score: %d/100" % summary["health"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    if summary["cancellation_rate"] is not None:
        lines.append("Cancellation rate: %.1f%% (%d of %d)"
                     % (summary["cancellation_rate"],
                        summary["canceled"],
                        summary["bookings"]))
    lines.append("Unique invitees: %d  Repeat invitees: %d"
                 "  Double bookings: %d  No buffer: %d"
                 % (summary["unique_invitees"],
                    summary["repeat_invitees"],
                    summary["double_bookings"],
                    summary["no_buffer"]))
    if summary["median_duration_minutes"] is not None:
        lines.append("Median duration: %g minutes"
                     % summary["median_duration_minutes"])
    if summary["median_lead_hours"] is not None:
        lines.append("Median booking lead time: %g hours"
                     % summary["median_lead_hours"])
    if summary["by_event_type"]:
        lines.append("")
        lines.append("Cancellation rate by event type:")
        lines.append("%-28s %9s %9s %8s"
                     % ("event type", "bookings",
                        "canceled", "rate"))
        for entry in summary["by_event_type"]:
            lines.append("%-28s %9d %9d %7.1f%%"
                         % (entry["name"][:28],
                            entry["bookings"],
                            entry["canceled"],
                            entry["cancellation_rate"]))
    if summary["by_weekday"]:
        lines.append("")
        lines.append("Cancellation rate by weekday:")
        lines.append("%-28s %9s %9s %8s"
                     % ("weekday", "bookings", "canceled",
                        "rate"))
        for entry in summary["by_weekday"]:
            lines.append("%-28s %9d %9d %7.1f%%"
                         % (entry["name"], entry["bookings"],
                            entry["canceled"],
                            entry["cancellation_rate"]))
    if summary["hosts"]:
        lines.append("")
        lines.append("Bookings per host:")
        lines.append("%-20s %9s %7s %9s %7s %9s"
                     % ("host", "bookings", "active",
                        "canceled", "errors", "warnings"))
        for entry in summary["hosts"]:
            lines.append("%-20s %9d %7d %9d %7d %9d"
                         % (entry["host"][:20],
                            entry["bookings"],
                            entry["active"],
                            entry["canceled"],
                            entry["errors"],
                            entry["warnings"]))
    if summary["booking_rows"]:
        lines.append("")
        lines.append("Per-booking health table "
                     "(riskiest first):")
        lines.append("%-8s %-20s %-24s %-16s %7s %9s %6s %s"
                     % ("booking", "event type", "invitee",
                        "start", "errors", "warnings",
                        "score", "risk"))
        for row in summary["booking_rows"]:
            lines.append(
                "%-8s %-20s %-24s %-16s %7d %9d %6d %s"
                % ((row["booking_id"]
                    or "row %d" % row["row"])[:8],
                   row["event_type"][:20],
                   row["invitee"][:24], row["start"],
                   row["errors"], row["warnings"],
                   row["score"], row["risk"]))
    if findings:
        lines.append("")
        lines.append("Findings by code:")
        for code, count in sorted(
                summary["findings_by_code"].items(),
                key=lambda item: (-item[1], item[0])):
            lines.append("  %-34s %d" % (code, count))
        lines.append("")
        lines.append("Findings:")
        grouped = defaultdict(list)
        for finding in findings:
            grouped[(finding.severity, finding.code)].append(
                finding)
        for (severity, code), group in sorted(
                grouped.items(),
                key=lambda item: (item[0][0] != "error",
                                  item[0][1])):
            lines.append("%s %s (%d):"
                         % (severity.upper(), code, len(group)))
            shown = group if opts["verbose"] else \
                group[:opts["max_examples"]]
            for finding in shown:
                label = finding.booking_id or \
                    "row %d" % finding.row
                invitee = (" %r" % finding.invitee) \
                    if finding.invitee else ""
                lines.append("  booking %s%s: %s"
                             % (label, invitee,
                                finding.message))
            if len(group) > len(shown):
                lines.append("  ... and %d more (use --verbose)"
                             % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. The export is clean.")
    return "\n".join(lines) + "\n"


def render_json(summary, findings, as_of):
    payload = {
        "tool": "calendly-booking-doctor",
        "version": VERSION,
        "as_of": as_of.strftime("%Y-%m-%d %H:%M:%S"),
        "summary": {key: value for key, value in summary.items()
                    if key != "booking_rows"},
        "bookings": summary["booking_rows"],
        "findings": [f.to_dict() for f in findings],
    }
    return json.dumps(payload, indent=2) + "\n"


def render_csv(findings):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["severity", "code", "booking_id",
                     "invitee", "row", "message"])
    for finding in findings:
        writer.writerow([finding.severity, finding.code,
                         finding.booking_id, finding.invitee,
                         finding.row, finding.message])
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_as_of(text):
    parsed = parse_timestamp(text)
    if parsed is None:
        raise argparse.ArgumentTypeError(
            "invalid --as-of date: %r (use YYYY-MM-DD)" % text)
    return parsed


def build_parser():
    parser = argparse.ArgumentParser(
        prog="calendly-booking-doctor",
        description="Audit a Calendly invitee CSV export "
                    "offline: double bookings, missing "
                    "buffers, cancellations that never "
                    "rebooked, invitee timezone risk, "
                    "missing intake answers, and bookings "
                    "outside working hours.")
    parser.add_argument("csv_file",
                        help="Calendly invitee CSV path, or "
                             "- for stdin")
    parser.add_argument("--format", choices=("text", "json",
                                             "csv"),
                        default="text",
                        help="report format (default text)")
    parser.add_argument("--json", action="store_true",
                        help="shortcut for --format json")
    parser.add_argument("--check", action="store_true",
                        help="CI gate: exit 1 when any error "
                             "is found")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 on warnings as well as "
                             "errors")
    parser.add_argument("--fail-on",
                        choices=("error", "warning", "never"),
                        default="error",
                        help="fail level; --strict and --check "
                             "override it")
    parser.add_argument("--buffer-minutes", type=int,
                        default=10,
                        help="minimum gap between meetings "
                             "on one host calendar (default "
                             "10, 0 switches the check off)")
    parser.add_argument("--work-start", type=parse_clock,
                        default=time(9, 0),
                        help="working day start HH:MM "
                             "(default 09:00)")
    parser.add_argument("--work-end", type=parse_clock,
                        default=time(17, 0),
                        help="working day end HH:MM "
                             "(default 17:00)")
    parser.add_argument("--host-utc-offset", type=float,
                        default=0.0,
                        help="host clock UTC offset in hours, "
                             "for invitee local time (default "
                             "0, so start times read as UTC)")
    parser.add_argument("--min-lead-hours", type=float,
                        default=1.0,
                        help="bookings made closer than this "
                             "to the start are flagged "
                             "(default 1)")
    parser.add_argument("--max-lead-days", type=float,
                        default=90.0,
                        help="bookings made further out than "
                             "this are flagged (default 90)")
    parser.add_argument("--as-of", type=parse_as_of,
                        default=None,
                        help="judge past and upcoming as of "
                             "this date (YYYY-MM-DD)")
    parser.add_argument("--verbose", action="store_true",
                        help="show every finding, not just "
                             "examples")
    parser.add_argument("--max-examples", type=int, default=5,
                        help="example findings per check code "
                             "in text mode (default 5)")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--version", action="version",
                        version="calendly-booking-doctor "
                        + VERSION)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.work_start >= args.work_end:
        parser.error("--work-start must be before --work-end")
    if args.buffer_minutes < 0:
        parser.error("--buffer-minutes cannot be negative")
    if args.min_lead_hours < 0 or args.max_lead_days < 0:
        parser.error("lead time limits cannot be negative")
    opts = default_opts()
    opts.update({
        "buffer_minutes": args.buffer_minutes,
        "work_start": args.work_start,
        "work_end": args.work_end,
        "host_utc_offset": args.host_utc_offset,
        "min_lead_hours": args.min_lead_hours,
        "max_lead_days": args.max_lead_days,
        "format": "json" if args.json else args.format,
        "strict": args.strict,
        "check": args.check,
        "fail_on": args.fail_on,
        "verbose": args.verbose,
        "max_examples": max(0, args.max_examples),
    })
    as_of = args.as_of or datetime.now().replace(
        microsecond=0)
    try:
        bookings, parse_findings, present, _rows = parse_csv(
            args.csv_file, as_of)
    except InputError as exc:
        print("calendly-booking-doctor: %s" % exc,
              file=sys.stderr)
        return 2
    findings = parse_findings + audit(bookings, present,
                                      as_of, opts)
    findings.sort(key=lambda f: (f.severity != "error",
                                 f.code, f.row))
    summary = summarize(bookings, findings, present, as_of)
    if opts["format"] == "json":
        report = render_json(summary, findings, as_of)
    elif opts["format"] == "csv":
        report = render_csv(findings)
    else:
        report = render_text(summary, findings, opts, as_of,
                             present)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(report)
        except OSError as exc:
            print("calendly-booking-doctor: cannot write %s: %s"
                  % (args.out, exc), file=sys.stderr)
            return 2
    else:
        sys.stdout.write(report)
    if args.strict:
        fail_on = "warning"
    elif args.check:
        fail_on = "error"
    else:
        fail_on = args.fail_on
    if fail_on == "never":
        return 0
    if summary["errors"]:
        return 1
    if fail_on == "warning" and summary["warnings"]:
        return 1
    return 0


def main_entry():
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
