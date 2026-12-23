#!/usr/bin/env python3
"""Offline auditor for an Eventbrite attendee CSV export.

Eventbrite will happily export a refunded attendee who is
still on the door list, a checked-in guest whose ticket
was refunded, the same person registered three times, a
typo email that will never get the reminder, an order for
four with only two attendee rows, and a free ticket type
with a 60 percent no-show rate, and none of it shows up
until event day. Eventbrite's own reporting charts the
registrations as recorded. This tool audits the export
itself for the contradictions: duplicate attendees,
refunds that can still walk in, quantity and price
mismatches, missing answers, and no-show risk by ticket
type.

Zero dependencies, Python 3.9 or newer, no network. No
attendee data leaves the machine.

Usage:
    python3 eventbrite_attendee_doctor.py attendees.csv
    python3 eventbrite_attendee_doctor.py attendees.csv --strict
    python3 eventbrite_attendee_doctor.py attendees.csv --json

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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

__version__ = "1.0.0"
VERSION = __version__

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

# Header aliases: canonical field -> spellings seen in
# Eventbrite attendee, order, and check-in exports and in
# hand-built spreadsheets. Headers are normalized
# (lowercase, underscores, hyphens, hashes, and parentheses
# folded to spaces) before matching, so "Order #",
# "order_id", and "ORDER ID" all land on order_id.
# Custom-question columns are matched separately: any
# unmapped header containing a question mark, or starting
# with "question" or "answer", is read as a custom
# question answer column, because Eventbrite exports each
# custom question under its own question text.
FIELD_ALIASES = {
    "order_id": ("order", "order id", "order number",
                 "order no", "order code"),
    "attendee_id": ("attendee id", "attendee number",
                    "attendee no", "barcode",
                    "ticket id", "ticket number",
                    "ticket barcode", "registration id",
                    "attendee"),
    "order_date": ("order date", "registered",
                   "registration date", "date registered",
                   "registered at", "order created",
                   "created", "created at", "purchase date",
                   "date ordered"),
    "event_name": ("event name", "event", "event title"),
    "event_start": ("event start", "event start date",
                    "start date", "event date",
                    "event start time", "start"),
    "event_end": ("event end", "event end date",
                  "end date", "event end time", "end"),
    "attendee_name": ("attendee name", "name",
                      "attendee full name", "full name",
                      "guest name"),
    "attendee_first": ("attendee first name",
                       "first name", "attendee firstname"),
    "attendee_last": ("attendee last name", "last name",
                      "surname", "attendee lastname"),
    "attendee_email": ("attendee email", "email",
                       "email address",
                       "attendee email address",
                       "guest email"),
    "buyer_name": ("buyer name", "buyer",
                   "purchaser name", "order name",
                   "buyer full name"),
    "buyer_first": ("buyer first name",),
    "buyer_last": ("buyer last name",),
    "buyer_email": ("buyer email", "purchaser email",
                    "order email",
                    "buyer email address"),
    "ticket_type": ("ticket type", "ticket",
                    "ticket name", "ticket class",
                    "registration type"),
    "ticket_price": ("ticket price", "price",
                     "price paid", "ticket cost",
                     "amount paid", "paid", "ticket amount"),
    "order_total": ("order total", "total paid",
                    "gross", "gross sales", "order gross",
                    "total"),
    "quantity": ("quantity", "qty", "tickets",
                 "number of tickets", "ticket quantity",
                 "attendees in order"),
    "status": ("attendee status", "status",
               "order status", "registration status",
               "ticket status"),
    "checked_in": ("checked in", "checkedin",
                   "check in", "checkin",
                   "is checked in", "attended flag"),
    "checked_in_date": ("checked in date",
                        "check in date",
                        "checked in at", "checkin date",
                        "check in time"),
    "refunded": ("refunded", "is refunded",
                 "refund status", "refund"),
    "phone": ("phone", "phone number", "mobile",
              "cell phone", "attendee phone",
              "buyer phone", "telephone"),
    "capacity": ("capacity", "event capacity",
                 "venue capacity"),
}

DATE_FIELDS = ("order_date", "event_start", "event_end",
               "checked_in_date")
FIELD_LABELS = {
    "order_date": "order date",
    "event_start": "event start",
    "event_end": "event end",
    "checked_in_date": "checked-in date",
}

TRUE_WORDS = ("true", "yes", "y", "1", "checked in",
               "checked-in", "attended", "present")
FALSE_WORDS = ("false", "no", "n", "0", "not checked in",
               "absent", "")

STATUS_ALIASES = {
    "attending": "attending",
    "registered": "attending",
    "confirmed": "attending",
    "going": "attending",
    "active": "attending",
    "complete": "attending",
    "completed": "attending",
    "placed": "attending",
    "checked in": "checked-in",
    "checked-in": "checked-in",
    "check in": "checked-in",
    "attended": "attended",
    "present": "attended",
    "no show": "no-show",
    "no-show": "no-show",
    "noshow": "no-show",
    "did not attend": "no-show",
    "refunded": "refunded",
    "refund": "refunded",
    "partially refunded": "refunded",
    "canceled": "canceled",
    "cancelled": "canceled",
    "voided": "canceled",
    "void": "canceled",
    "transferred": "transferred",
    "pending": "pending",
    "awaiting payment": "pending",
    "waitlist": "waitlisted",
    "waitlisted": "waitlisted",
    "abandoned": "abandoned",
    "deleted": "canceled",
    "": "attending",
}

# Statuses that mean the ticket should not get anyone in.
DEAD_STATUSES = ("refunded", "canceled", "transferred",
                 "abandoned")
# Statuses counted as a live registration.
LIVE_STATUSES = ("attending", "checked-in", "attended",
                 "no-show", "pending")

DISPOSABLE_DOMAINS = frozenset((
    "mailinator.com", "guerrillamail.com",
    "10minutemail.com", "tempmail.com", "temp-mail.org",
    "throwawaymail.com", "yopmail.com", "sharklasers.com",
    "getnada.com", "maildrop.cc", "dispostable.com",
    "fakeinbox.com", "trashmail.com", "mintemail.com",
    "mohmal.com", "emailondeck.com", "spamgourmet.com",
    "mytemp.email", "tempinbox.com", "burnermail.io",
))

ROLE_LOCALPARTS = frozenset((
    "info", "admin", "support", "sales", "hello",
    "contact", "office", "team", "events", "event",
    "registration", "registrations", "tickets",
    "noreply", "no-reply", "donotreply", "postmaster",
    "webmaster", "help", "enquiries", "inquiries",
    "bookings", "reception", "hr", "marketing",
))

# Common mailbox domains a typo is measured against.
COMMON_DOMAINS = (
    "gmail.com", "yahoo.com", "hotmail.com",
    "outlook.com", "icloud.com", "aol.com",
    "protonmail.com", "live.com", "msn.com",
    "googlemail.com", "yahoo.co.uk", "hotmail.co.uk",
)

PLACEHOLDER_NAMES = frozenset((
    "test", "testing", "guest", "attendee", "tbd",
    "unknown", "n/a", "na", "none", "x", "xx", "aaa",
    "asdf", "name", "first last", "john doe",
    "jane doe", "placeholder", "ticket holder",
    "ticket", "plus one", "plus 1", "+1",
))

EMAIL_RE = re.compile(
    r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


@dataclass
class Finding:
    severity: str
    code: str
    row: int
    message: str

    def as_dict(self):
        return {"severity": self.severity,
                "code": self.code, "row": self.row,
                "message": self.message}


class InputError(Exception):
    pass


def default_opts():
    return {
        "format": "text",
        "strict": False,
        "check": False,
        "fail_on": "error",
        "capacity": None,
        "ticket_prices": {},
        "max_tickets_per_email": 4,
        "no_show_threshold": 0.5,
        "min_group": 5,
        "late_registration_hours": 0.0,
        "price_tolerance": 0.01,
        "question_columns": (),
        "verbose": False,
        "max_examples": 5,
    }


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def normalize_header(header):
    text = (header or "").strip().lower()
    text = text.replace("#", " ")
    text = re.sub(r"[_\-()\[\]:.]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _alias_map():
    mapping = {}
    for field, aliases in FIELD_ALIASES.items():
        for alias in aliases:
            mapping.setdefault(normalize_header(alias),
                               field)
    return mapping


ALIAS_MAP = _alias_map()


def parse_date(value):
    """Parse a date or datetime, or return None.

    Accepts ISO 8601 and common export forms. A value with
    an explicit UTC offset or Z converts to UTC; a value
    with no offset reads as written. Returns a naive
    datetime so every value compares on one clock.
    """
    text = (value or "").strip()
    if not text:
        return None
    candidate = text.replace("Z", "+00:00") \
        if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                    "%Y-%m-%d", "%m/%d/%Y %I:%M %p",
                    "%m/%d/%Y %H:%M", "%m/%d/%Y",
                    "%d/%m/%Y %H:%M", "%d/%m/%Y",
                    "%b %d, %Y %I:%M %p", "%b %d, %Y",
                    "%B %d, %Y %I:%M %p", "%B %d, %Y",
                    "%Y/%m/%d %H:%M", "%Y/%m/%d",
                    "%d-%b-%Y %H:%M", "%d-%b-%Y"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(
            timezone.utc).replace(tzinfo=None)
    return parsed


def parse_as_of(value):
    parsed = parse_date(value)
    if parsed is None:
        raise argparse.ArgumentTypeError(
            "not a date: %s" % value)
    return parsed


def parse_money(value):
    """Parse a money cell to a float, or None.

    Handles currency symbols and codes, thousands commas,
    accounting parentheses for negatives, and the word
    Free as zero. Blank returns None; unreadable text
    returns the string "invalid" so the caller can flag
    it instead of silently treating it as zero.
    """
    text = (value or "").strip()
    if not text:
        return None
    if text.lower() in ("free", "complimentary", "comp",
                        "no charge", "-"):
        return 0.0
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    text = re.sub(r"(?i)\b(usd|eur|gbp|cad|aud)\b", "",
                  text)
    text = text.replace("$", "").replace("€", "") \
        .replace("£", "").replace(",", "").strip()
    if text.startswith("+"):
        text = text[1:]
    try:
        amount = float(text)
    except ValueError:
        return "invalid"
    return -amount if negative else amount


def parse_int(value):
    text = (value or "").strip()
    if not text:
        return None
    try:
        return int(float(text.replace(",", "")))
    except ValueError:
        return "invalid"


def parse_bool(value):
    text = (value or "").strip().lower()
    if text in TRUE_WORDS:
        return True
    if text in FALSE_WORDS:
        return False
    return "invalid"


def normalize_status(value):
    text = re.sub(r"\s+", " ",
                  (value or "").strip().lower())
    return STATUS_ALIASES.get(text)


def valid_email(value):
    return bool(EMAIL_RE.match((value or "").strip()))


def edit_distance(a, b):
    """Levenshtein distance, small strings only."""
    if abs(len(a) - len(b)) > 2:
        return 3
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, 1):
        current = [i]
        for j, char_b in enumerate(b, 1):
            current.append(min(
                previous[j] + 1,
                current[j - 1] + 1,
                previous[j - 1] + (char_a != char_b)))
        previous = current
    return previous[-1]


SAFE_DOMAINS = frozenset((
    "mail.com", "gmx.com", "gmx.net", "yandex.com",
    "qq.com", "163.com", "126.com", "proton.me",
    "fastmail.com", "zoho.com", "tutanota.com",
    "hey.com", "me.com", "mac.com", "inbox.com",
    "rediffmail.com", "naver.com", "web.de", "orange.fr",
    "free.fr", "libero.it", "bol.com.br", "uol.com.br",
))


def typo_domain(domain):
    """Return the common domain this looks like a typo of."""
    domain = (domain or "").lower()
    if domain in COMMON_DOMAINS or domain in SAFE_DOMAINS:
        return None
    for common in COMMON_DOMAINS:
        if edit_distance(domain, common) <= 2:
            return common
    return None


def money_text(amount):
    if amount is None:
        return "blank"
    if amount == int(amount):
        return "$%d" % int(amount)
    return "$%.2f" % amount


def read_rows(path):
    if path == "-":
        text = sys.stdin.read()
    else:
        try:
            with open(path, "r", encoding="utf-8-sig",
                      newline="") as handle:
                text = handle.read()
        except OSError as exc:
            raise InputError("cannot read %s: %s"
                             % (path, exc.strerror or exc))
    if not text.strip():
        raise InputError("file is empty")
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        raise InputError("file is empty")
    return rows


def map_headers(headers, question_columns=()):
    """Map column index to canonical field or question.

    Returns (field_by_index, question_by_index, present)
    where present is the set of canonical fields found.
    The first column claiming a field wins; later
    duplicates are ignored.
    """
    forced = {normalize_header(name)
              for name in question_columns}
    field_by_index = {}
    question_by_index = {}
    present = set()
    for index, header in enumerate(headers):
        normalized = normalize_header(header)
        if normalized in forced:
            question_by_index[index] = header.strip()
            continue
        field = ALIAS_MAP.get(normalized)
        if field and field not in present:
            field_by_index[index] = field
            present.add(field)
            continue
        if field:
            continue
        raw = (header or "").strip()
        if "?" in raw or normalized.startswith(
                ("question", "answer")):
            question_by_index[index] = raw
    return field_by_index, question_by_index, present


def parse_csv(path, opts=None):
    """Parse an export into attendee dicts plus findings.

    Returns (attendees, findings, present, data_rows).
    Raises InputError when the file cannot be an attendee
    export at all: unreadable, empty, or carrying none of
    Attendee Email, Order #, or Ticket Type.
    """
    opts = opts or default_opts()
    rows = read_rows(path)
    headers = rows[0]
    field_by_index, question_by_index, present = \
        map_headers(headers, opts.get("question_columns",
                                      ()))
    if not present.intersection(
            ("attendee_email", "order_id", "ticket_type")):
        raise InputError(
            "no Attendee Email, Order #, or Ticket Type "
            "column found; is this an Eventbrite attendee "
            "export?")
    if question_by_index:
        present = set(present) | {"custom_questions"}
    attendees = []
    findings = []
    data_rows = 0
    for offset, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue
        data_rows += 1
        if len(row) != len(headers):
            findings.append(Finding(
                "error", "malformed_row", offset,
                "row %d has %d fields, the header has %d; "
                "row skipped" % (offset, len(row),
                                 len(headers))))
            continue
        raw = {}
        for index, field in field_by_index.items():
            raw[field] = row[index].strip()
        answers = {question_by_index[index]:
                   row[index].strip()
                   for index in question_by_index}
        attendees.append(build_attendee(offset, raw,
                                       answers, findings))
    return attendees, findings, present, data_rows


def join_name(raw, full, first, last):
    if raw.get(full):
        return raw[full]
    parts = [raw.get(first, ""), raw.get(last, "")]
    return " ".join(part for part in parts if part)


def build_attendee(row_number, raw, answers, findings):
    attendee = {"row": row_number, "raw": raw,
                "answers": answers}
    attendee["name"] = join_name(
        raw, "attendee_name", "attendee_first",
        "attendee_last")
    attendee["buyer_name"] = join_name(
        raw, "buyer_name", "buyer_first", "buyer_last")
    attendee["email"] = raw.get("attendee_email",
                                "").strip().lower()
    attendee["buyer_email"] = raw.get(
        "buyer_email", "").strip().lower()
    attendee["order_id"] = raw.get("order_id", "")
    attendee["attendee_id"] = raw.get("attendee_id", "")
    attendee["ticket_type"] = raw.get("ticket_type", "")
    attendee["event_name"] = raw.get("event_name", "")
    attendee["phone"] = raw.get("phone", "")
    for field in DATE_FIELDS:
        value = raw.get(field, "")
        parsed = parse_date(value)
        attendee[field] = parsed
        if value and parsed is None:
            findings.append(Finding(
                "error", "invalid_date", row_number,
                "row %d: unreadable %s %r"
                % (row_number, FIELD_LABELS[field], value)))
    for field in ("ticket_price", "order_total"):
        value = parse_money(raw.get(field, ""))
        attendee[field] = value
        if value == "invalid":
            findings.append(Finding(
                "error", "invalid_price", row_number,
                "row %d: unreadable %s %r"
                % (row_number, field.replace("_", " "),
                   raw.get(field, ""))))
            attendee[field] = None
    quantity = parse_int(raw.get("quantity", ""))
    attendee["quantity"] = quantity
    if quantity == "invalid":
        findings.append(Finding(
            "error", "invalid_quantity", row_number,
            "row %d: unreadable quantity %r"
            % (row_number, raw.get("quantity", ""))))
        attendee["quantity"] = None
    capacity = parse_int(raw.get("capacity", ""))
    attendee["capacity"] = capacity \
        if isinstance(capacity, int) else None
    status = normalize_status(raw.get("status", ""))
    attendee["status_raw"] = raw.get("status", "")
    attendee["status"] = status
    if status is None:
        attendee["status"] = "attending"
        findings.append(Finding(
            "warning", "unknown_status", row_number,
            "row %d: unknown status %r, treated as "
            "attending" % (row_number,
                           raw.get("status", ""))))
    checked = parse_bool(raw.get("checked_in", ""))
    attendee["checked_in_flag"] = checked
    if checked == "invalid":
        findings.append(Finding(
            "error", "invalid_checked_in", row_number,
            "row %d: unreadable checked-in flag %r"
            % (row_number, raw.get("checked_in", ""))))
        checked = None
    attendee["checked_in"] = bool(checked) or \
        attendee["status"] in ("checked-in", "attended")
    refunded = parse_bool(raw.get("refunded", ""))
    attendee["refunded"] = bool(refunded) or \
        attendee["status"] == "refunded"
    if attendee["refunded"] and \
            attendee["status"] == "attending":
        attendee["status"] = "refunded"
    attendee["dead"] = attendee["status"] in \
        DEAD_STATUSES or attendee["refunded"]
    attendee["live"] = not attendee["dead"] and \
        attendee["status"] in LIVE_STATUSES
    return attendee


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

def subject(attendee):
    if attendee["name"]:
        return attendee["name"]
    if attendee["email"]:
        return attendee["email"]
    if attendee["order_id"]:
        return "order %s" % attendee["order_id"]
    return "row %d" % attendee["row"]


def audit(attendees, present, as_of, opts=None):
    opts = opts or default_opts()
    findings = []

    def add(severity, code, row, message):
        findings.append(Finding(severity, code, row,
                                message))

    live = [a for a in attendees if a["live"]]
    event_start = most_common_date(attendees,
                                   "event_start")
    event_end = most_common_date(attendees, "event_end")
    event_over = bool(event_start and as_of > event_start)

    for a in attendees:
        row = a["row"]
        who = subject(a)
        # Identity and contactability.
        if "attendee_email" in present:
            if not a["email"]:
                if a["live"]:
                    add("error", "missing_email", row,
                        "row %d: %s has no attendee email, "
                        "so no ticket or reminder can "
                        "reach them" % (row, who))
            elif not valid_email(a["email"]):
                add("error", "invalid_email", row,
                    "row %d: attendee email %r is not a "
                    "valid address" % (row, a["email"]))
            elif a["live"]:
                local, _, domain = a["email"].partition("@")
                if domain in DISPOSABLE_DOMAINS:
                    add("warning", "disposable_email", row,
                        "row %d: %s registered with "
                        "disposable domain %s"
                        % (row, who, domain))
                typo = typo_domain(domain)
                if typo:
                    add("warning", "typo_email", row,
                        "row %d: %s email domain %s looks "
                        "like a typo of %s"
                        % (row, who, domain, typo))
                if local in ROLE_LOCALPARTS:
                    add("warning", "role_email", row,
                        "row %d: %s registered with role "
                        "address %s, reminders may go to a "
                        "shared inbox" % (row, who,
                                          a["email"]))
        if "buyer_email" in present and a["buyer_email"] \
                and not valid_email(a["buyer_email"]):
            add("error", "invalid_buyer_email", row,
                "row %d: buyer email %r is not a valid "
                "address" % (row, a["buyer_email"]))
        name_present = bool(present.intersection(
            ("attendee_name", "attendee_first",
             "attendee_last")))
        if name_present and a["live"] and not a["name"]:
            add("error", "missing_name", row,
                "row %d: attendee on order %s has no name "
                "for the door list"
                % (row, a["order_id"] or "?"))
        elif a["live"] and a["name"].strip().lower() \
                in PLACEHOLDER_NAMES:
            add("warning", "placeholder_name", row,
                "row %d: attendee name %r looks like a "
                "placeholder" % (row, a["name"]))
        if "phone" in present and a["live"]:
            if not a["phone"]:
                add("warning", "missing_phone", row,
                    "row %d: %s has no phone number"
                    % (row, who))
            elif len(re.sub(r"\D", "", a["phone"])) < 7:
                add("warning", "invalid_phone", row,
                    "row %d: %s phone %r has too few "
                    "digits" % (row, who, a["phone"]))
        # Dead tickets that can still walk in.
        if a["dead"] and a["checked_in"]:
            add("error", "checked_in_dead_ticket", row,
                "row %d: %s is %s but marked checked in; "
                "a refunded or canceled ticket got in, "
                "or the refund was recorded after entry"
                % (row, who, a["status"]))
        elif a["dead"]:
            add("warning", "dead_ticket_listed", row,
                "row %d: %s is %s but still on this "
                "export; keep them off the door list"
                % (row, who, a["status"]))
        if a["status"] == "no-show" and a["checked_in"]:
            add("error", "no_show_checked_in", row,
                "row %d: %s is marked no-show and checked "
                "in at the same time" % (row, who))
        if a["status"] == "attended" and \
                a["checked_in_flag"] is False:
            add("warning", "attended_not_checked_in", row,
                "row %d: %s is marked attended but the "
                "checked-in flag says no" % (row, who))
        if a["checked_in"] and event_start and \
                as_of < event_start and a["live"]:
            add("warning", "checked_in_before_event", row,
                "row %d: %s is checked in before the "
                "event starts; test check-in or wrong "
                "event export" % (row, who))
        # Timing.
        if a["order_date"] and a["event_start"]:
            late_by = a["order_date"] - a["event_start"]
            if a["event_end"] and \
                    a["order_date"] > a["event_end"]:
                add("error", "registered_after_event", row,
                    "row %d: %s registered %s, after the "
                    "event ended %s"
                    % (row, who, fmt_dt(a["order_date"]),
                       fmt_dt(a["event_end"])))
            elif late_by > timedelta(
                    hours=opts["late_registration_hours"]):
                add("warning", "late_registration", row,
                    "row %d: %s registered %s, after the "
                    "event start %s; door sale or wrong "
                    "event"
                    % (row, who, fmt_dt(a["order_date"]),
                       fmt_dt(a["event_start"])))
        if a["order_date"] and a["order_date"] > as_of \
                and a["live"]:
            add("warning", "future_registration", row,
                "row %d: %s order date %s is after the "
                "audit date %s"
                % (row, who, fmt_dt(a["order_date"]),
                   fmt_dt(as_of)))
        if a["checked_in_date"] and a["order_date"] and \
                a["checked_in_date"] < a["order_date"]:
            add("error", "checked_in_before_order", row,
                "row %d: %s checked in %s, before ordering "
                "%s" % (row, who,
                        fmt_dt(a["checked_in_date"]),
                        fmt_dt(a["order_date"])))
        # Money on the row.
        price = a["ticket_price"]
        if price is not None and price < 0:
            add("error", "negative_price", row,
                "row %d: %s ticket price is negative (%s)"
                % (row, who, money_text(price)))
        if price is not None and a["ticket_type"]:
            named_free = "free" in \
                a["ticket_type"].lower() or \
                "complimentary" in a["ticket_type"].lower()
            if named_free and price > 0:
                add("warning", "free_ticket_priced", row,
                    "row %d: ticket type %r sounds free "
                    "but %s paid %s"
                    % (row, a["ticket_type"], who,
                       money_text(price)))
            elif not named_free and price == 0 and \
                    a["live"]:
                add("warning", "paid_ticket_zero_price",
                    row,
                    "row %d: %s holds %r at $0; comp, "
                    "promo, or a pricing mistake"
                    % (row, who, a["ticket_type"]))
            expected = expected_price(a["ticket_type"],
                                      opts)
            if expected is not None and abs(
                    price - expected) > \
                    opts["price_tolerance"]:
                add("error", "ticket_price_mismatch", row,
                    "row %d: %s paid %s for %r, expected %s"
                    % (row, who, money_text(price),
                       a["ticket_type"],
                       money_text(expected)))
        if "ticket_type" in present and a["live"] and \
                not a["ticket_type"]:
            add("warning", "missing_ticket_type", row,
                "row %d: %s has no ticket type"
                % (row, who))
        if a["quantity"] is not None and \
                a["quantity"] <= 0 and a["live"]:
            add("error", "order_no_attendees", row,
                "row %d: order %s has quantity %d but a "
                "live attendee row"
                % (row, a["order_id"] or "?",
                   a["quantity"]))
        # Custom questions.
        if a["live"]:
            for question, answer in a["answers"].items():
                if not answer:
                    add("warning", "missing_answer", row,
                        "row %d: %s left %r blank"
                        % (row, who, question))

    audit_duplicates(attendees, live, present, opts, add)
    audit_orders(attendees, present, opts, add)
    audit_ticket_types(attendees, live, present, opts,
                       event_over, add)
    audit_capacity(attendees, live, present, opts, add)
    return findings


def most_common_date(attendees, field):
    values = [a[field] for a in attendees if a[field]]
    if not values:
        return None
    return Counter(values).most_common(1)[0][0]


def fmt_dt(value):
    if value is None:
        return "?"
    if value.hour or value.minute:
        return value.strftime("%Y-%m-%d %H:%M")
    return value.strftime("%Y-%m-%d")


def expected_price(ticket_type, opts):
    prices = opts.get("ticket_prices") or {}
    lowered = {name.lower(): price
               for name, price in prices.items()}
    return lowered.get(ticket_type.strip().lower())


def audit_duplicates(attendees, live, present, opts, add):
    # Same barcode or attendee id twice: one of the rows
    # is a copy, and either copy can be scanned at the
    # door.
    by_id = defaultdict(list)
    for a in attendees:
        if a["attendee_id"]:
            by_id[a["attendee_id"]].append(a)
    for attendee_id, group in sorted(by_id.items()):
        if len(group) > 1:
            rows = ", ".join(str(a["row"]) for a in group)
            add("error", "duplicate_attendee_id",
                group[0]["row"],
                "attendee id %s appears %d times (rows "
                "%s); the same ticket can be scanned "
                "twice" % (attendee_id, len(group), rows))
    # Same person, same ticket type, more than once.
    by_person = defaultdict(list)
    for a in live:
        if a["email"] and a["name"]:
            key = (a["email"], a["name"].strip().lower(),
                   a["ticket_type"].strip().lower())
            by_person[key].append(a)
    for (email, name, ticket), group in sorted(
            by_person.items()):
        if len(group) > 1:
            rows = ", ".join(str(a["row"]) for a in group)
            add("warning", "duplicate_attendee",
                group[0]["row"],
                "%s (%s) holds %d live %s registrations "
                "(rows %s); duplicate signup or seats "
                "bought under one name"
                % (group[0]["name"], email, len(group),
                   ticket or "ticket", rows))
    # One inbox holding a block of tickets.
    by_email = defaultdict(list)
    for a in live:
        if a["email"]:
            by_email[a["email"]].append(a)
    limit = opts["max_tickets_per_email"]
    for email, group in sorted(by_email.items()):
        if limit and len(group) > limit:
            add("warning", "many_tickets_one_email",
                group[0]["row"],
                "%s holds %d live tickets, over the "
                "limit of %d; group order, or one person "
                "hoarding free seats"
                % (email, len(group), limit))
        names = {a["name"].strip().lower()
                 for a in group if a["name"]}
        if len(names) > 1 and len(group) > 1:
            add("warning", "email_multiple_names",
                group[0]["row"],
                "%s is registered under %d different "
                "names (%s); reminders reach one inbox "
                "for all of them"
                % (email, len(names),
                   ", ".join(sorted(
                       {a["name"] for a in group
                        if a["name"]}))))
    # Byte-identical live rows under different orders.
    seen = {}
    for a in live:
        key = (a["email"], a["name"].strip().lower(),
               a["ticket_type"].strip().lower(),
               a["ticket_price"])
        if not a["email"]:
            continue
        if key in seen and seen[key]["order_id"] != \
                a["order_id"] and a["order_id"]:
            add("warning", "duplicate_registration",
                a["row"],
                "row %d repeats row %d exactly (%s, %s) "
                "under a different order"
                % (a["row"], seen[key]["row"], a["name"]
                   or a["email"],
                   a["ticket_type"] or "ticket"))
        else:
            seen.setdefault(key, a)


def audit_orders(attendees, present, opts, add):
    by_order = defaultdict(list)
    for a in attendees:
        if a["order_id"]:
            by_order[a["order_id"]].append(a)
    for order_id, group in sorted(by_order.items()):
        buyers = {a["buyer_email"] for a in group
                  if a["buyer_email"]}
        if len(buyers) > 1:
            add("error", "order_multiple_buyers",
                group[0]["row"],
                "order %s has %d different buyers (%s); "
                "merged export or reused order number"
                % (order_id, len(buyers),
                   ", ".join(sorted(buyers))))
        # Quantity against attendee rows only makes sense
        # on an attendee-level export, which is the one
        # carrying attendee ids. An orders export has one
        # row per order and quantity above one is normal.
        if "attendee_id" in present and \
                "quantity" in present:
            quantities = {a["quantity"] for a in group
                          if a["quantity"] is not None}
            if len(quantities) > 1:
                add("warning", "order_quantity_varies",
                    group[0]["row"],
                    "order %s rows disagree on quantity "
                    "(%s)" % (order_id, ", ".join(
                        str(q) for q in
                        sorted(quantities))))
            elif quantities:
                quantity = quantities.pop()
                if quantity != len(group):
                    add("error", "quantity_mismatch",
                        group[0]["row"],
                        "order %s says quantity %d but has "
                        "%d attendee rows; attendees are "
                        "missing from the export or the "
                        "order was partly refunded"
                        % (order_id, quantity, len(group)))
        # Order total against the sum of ticket prices,
        # when every row carries a price.
        totals = {a["order_total"] for a in group
                  if a["order_total"] is not None}
        prices = [a["ticket_price"] for a in group]
        if len(totals) == 1 and all(
                p is not None for p in prices) and \
                len(group) > 0:
            total = totals.pop()
            summed = sum(prices)
            tolerance = max(opts["price_tolerance"],
                            0.02 * abs(total))
            if abs(total - summed) > tolerance:
                add("warning", "order_total_mismatch",
                    group[0]["row"],
                    "order %s total is %s but its ticket "
                    "prices sum to %s; fees, a discount, "
                    "or a partial refund"
                    % (order_id, money_text(total),
                       money_text(summed)))
    # An order row with nobody on it.
    for a in attendees:
        if a["order_id"] and not a["name"] and \
                not a["email"] and a["live"]:
            add("error", "order_no_attendees", a["row"],
                "row %d: order %s has no attendee name "
                "or email; nobody can be checked in "
                "against it" % (a["row"], a["order_id"]))


def audit_ticket_types(attendees, live, present, opts,
                       event_over, add):
    by_type = defaultdict(list)
    for a in live:
        if a["ticket_type"]:
            by_type[a["ticket_type"]].append(a)
    for ticket, group in sorted(by_type.items()):
        prices = sorted({a["ticket_price"] for a in group
                         if a["ticket_price"] is not None})
        if len(prices) > 1 and \
                prices[-1] - prices[0] > \
                opts["price_tolerance"]:
            add("warning", "ticket_price_variance",
                group[0]["row"],
                "ticket type %r sold at %d prices (%s); "
                "early bird tiers, promo codes, or a "
                "price edited mid-sale"
                % (ticket, len(prices), ", ".join(
                    money_text(p) for p in prices)))
    if not event_over or ("checked_in" not in present
                          and "status" not in present):
        return
    rates = {}
    for ticket, group in sorted(by_type.items()):
        if len(group) < opts["min_group"]:
            continue
        no_shows = sum(1 for a in group
                       if not a["checked_in"])
        rate = no_shows / len(group)
        rates[ticket] = (rate, len(group), group)
        if rate >= opts["no_show_threshold"]:
            add("warning", "high_no_show", group[0]["row"],
                "ticket type %r: %d of %d attendees "
                "never checked in (%.0f%% no-show); "
                "overbook it, remind harder, or charge "
                "for it" % (ticket, no_shows, len(group),
                            rate * 100))
    # Free seats emptying while paid seats fill is the
    # classic Eventbrite planning trap.
    free = [a for a in live
            if a["ticket_price"] == 0]
    paid = [a for a in live
            if a["ticket_price"] is not None
            and a["ticket_price"] > 0]
    if len(free) >= opts["min_group"] and \
            len(paid) >= opts["min_group"]:
        free_rate = sum(1 for a in free
                        if not a["checked_in"]) / len(free)
        paid_rate = sum(1 for a in paid
                        if not a["checked_in"]) / len(paid)
        if free_rate - paid_rate >= 0.30:
            add("warning", "free_no_show_gap",
                free[0]["row"],
                "free tickets no-showed at %.0f%% "
                "against %.0f%% for paid tickets; free "
                "registrations are inflating the headcount"
                % (free_rate * 100, paid_rate * 100))


def audit_capacity(attendees, live, present, opts, add):
    capacity = opts.get("capacity")
    if capacity is None:
        values = [a["capacity"] for a in attendees
                  if a["capacity"]]
        capacity = max(values) if values else None
    if not capacity:
        return
    registered = len(live)
    if registered > capacity:
        add("error", "over_capacity", 0,
            "%d live registrations against a capacity "
            "of %d; %d people have a ticket and no seat"
            % (registered, capacity,
               registered - capacity))
    elif registered >= 0.95 * capacity:
        add("warning", "near_capacity", 0,
            "%d live registrations against a capacity "
            "of %d (%.0f%% full)"
            % (registered, capacity,
               100 * registered / capacity))


# ---------------------------------------------------------------------------
# Summary and rendering
# ---------------------------------------------------------------------------

def summarize(attendees, findings, present, as_of,
              data_rows=None):
    errors = sum(1 for f in findings
                 if f.severity == "error")
    warnings = sum(1 for f in findings
                   if f.severity == "warning")
    total = len(attendees)
    health = 100 if total == 0 else max(
        0, round(100 - (100 * errors + 20 * warnings)
                 / total))
    live = [a for a in attendees if a["live"]]
    event_names = Counter(a["event_name"]
                          for a in attendees
                          if a["event_name"])
    by_ticket = {}
    groups = defaultdict(list)
    for a in live:
        groups[a["ticket_type"] or "(no ticket type)"] \
            .append(a)
    for ticket in sorted(groups):
        group = groups[ticket]
        checked = sum(1 for a in group if a["checked_in"])
        prices = [a["ticket_price"] for a in group
                  if a["ticket_price"] is not None]
        by_ticket[ticket] = {
            "registrations": len(group),
            "checked_in": checked,
            "no_show_rate": round(
                1 - checked / len(group), 4)
            if group else 0,
            "revenue": round(sum(prices), 2),
        }
    return {
        "rows": data_rows if data_rows is not None
        else total,
        "attendees": total,
        "live_registrations": len(live),
        "orders": len({a["order_id"] for a in attendees
                       if a["order_id"]}),
        "checked_in": sum(1 for a in live
                          if a["checked_in"]),
        "refunded_or_canceled": sum(
            1 for a in attendees if a["dead"]),
        "waitlisted": sum(1 for a in attendees
                          if a["status"] == "waitlisted"),
        "unique_emails": len({a["email"] for a in live
                              if a["email"]}),
        "free_registrations": sum(
            1 for a in live if a["ticket_price"] == 0),
        "paid_registrations": sum(
            1 for a in live
            if a["ticket_price"] is not None
            and a["ticket_price"] > 0),
        "ticket_revenue": round(sum(
            a["ticket_price"] for a in live
            if a["ticket_price"] is not None), 2),
        "event_name": event_names.most_common(1)[0][0]
        if event_names else None,
        "event_start": fmt_dt(most_common_date(
            attendees, "event_start"))
        if most_common_date(attendees, "event_start")
        else None,
        "errors": errors,
        "warnings": warnings,
        "health": health,
        "by_ticket_type": by_ticket,
        "findings_by_code": dict(sorted(Counter(
            f.code for f in findings).items())),
    }


def render_text(summary, findings, opts, as_of, present):
    lines = []
    lines.append("Eventbrite attendee audit")
    lines.append("=" * 25)
    if summary["event_name"]:
        lines.append("Event: %s" % summary["event_name"])
    if summary["event_start"]:
        lines.append("Event start: %s"
                     % summary["event_start"])
    lines.append("Audit date: %s" % fmt_dt(as_of))
    lines.append("Rows: %d (%d attendees parsed)"
                 % (summary["rows"],
                    summary["attendees"]))
    lines.append("Live registrations: %d across %d "
                 "orders, %d unique emails"
                 % (summary["live_registrations"],
                    summary["orders"],
                    summary["unique_emails"]))
    lines.append("Checked in: %d, refunded or canceled: "
                 "%d, waitlisted: %d"
                 % (summary["checked_in"],
                    summary["refunded_or_canceled"],
                    summary["waitlisted"]))
    lines.append("Free registrations: %d, paid: %d, "
                 "ticket revenue: %s"
                 % (summary["free_registrations"],
                    summary["paid_registrations"],
                    money_text(summary["ticket_revenue"])))
    lines.append("Health score: %d/100"
                 % summary["health"])
    lines.append("Errors: %d, warnings: %d"
                 % (summary["errors"],
                    summary["warnings"]))
    if summary["by_ticket_type"]:
        lines.append("")
        lines.append("By ticket type (live registrations)")
        for ticket, stats in \
                summary["by_ticket_type"].items():
            lines.append(
                "  %s: %d registered, %d checked in, "
                "%.0f%% no-show, %s revenue"
                % (ticket, stats["registrations"],
                   stats["checked_in"],
                   stats["no_show_rate"] * 100,
                   money_text(stats["revenue"])))
    if summary["findings_by_code"]:
        lines.append("")
        lines.append("Findings by code")
        for code, count in \
                summary["findings_by_code"].items():
            lines.append("  %s: %d" % (code, count))
    if findings:
        lines.append("")
        lines.append("Findings")
        grouped = defaultdict(list)
        for finding in findings:
            grouped[(finding.severity,
                     finding.code)].append(finding)
        for (severity, code) in sorted(
                grouped,
                key=lambda key: (key[0] != "error",
                                 key[1])):
            group = grouped[(severity, code)]
            limit = len(group) if opts["verbose"] else \
                opts["max_examples"]
            for finding in group[:limit]:
                lines.append("  [%s] %s: %s"
                             % (severity.upper(), code,
                                finding.message))
            if len(group) > limit:
                lines.append(
                    "  ... and %d more %s findings "
                    "(--verbose shows all)"
                    % (len(group) - limit, code))
    else:
        lines.append("")
        lines.append("No findings. This export is clean.")
    return "\n".join(lines) + "\n"


def render_json(summary, findings, as_of):
    payload = {"tool": "eventbrite-attendee-doctor",
               "version": VERSION,
               "as_of": fmt_dt(as_of),
               "summary": summary,
               "findings": [f.as_dict()
                            for f in findings]}
    return json.dumps(payload, indent=2) + "\n"


def render_csv(findings):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["severity", "code", "row",
                     "message"])
    for finding in findings:
        writer.writerow([finding.severity, finding.code,
                         finding.row, finding.message])
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_ticket_price(value):
    name, sep, price = value.rpartition("=")
    if not sep or not name.strip():
        raise argparse.ArgumentTypeError(
            "expected NAME=PRICE, got %r" % value)
    amount = parse_money(price)
    if amount is None or amount == "invalid":
        raise argparse.ArgumentTypeError(
            "not a price: %r" % value)
    return name.strip(), amount


def build_parser():
    parser = argparse.ArgumentParser(
        prog="eventbrite-attendee-doctor",
        description="Audit an Eventbrite attendee CSV "
                    "export offline: duplicate attendees, "
                    "refunded tickets still on the door "
                    "list, quantity and price mismatches, "
                    "typo emails, missing answers, and "
                    "no-show rate by ticket type.")
    parser.add_argument("csv_file",
                        help="Eventbrite attendee CSV "
                             "path, or - for stdin")
    parser.add_argument("--format", choices=("text",
                                             "json",
                                             "csv"),
                        default="text",
                        help="report format (default text)")
    parser.add_argument("--json", action="store_true",
                        help="shortcut for --format json")
    parser.add_argument("--check", action="store_true",
                        help="CI gate: exit 1 when any "
                             "error is found")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 on warnings as well "
                             "as errors")
    parser.add_argument("--fail-on",
                        choices=("error", "warning",
                                 "never"),
                        default="error",
                        help="fail level; --strict and "
                             "--check override it")
    parser.add_argument("--capacity", type=int,
                        default=None,
                        help="venue capacity; live "
                             "registrations above it are "
                             "an error")
    parser.add_argument("--ticket-price",
                        type=parse_ticket_price,
                        action="append", default=[],
                        metavar="NAME=PRICE",
                        help="expected price for a ticket "
                             "type, repeatable, for "
                             "example --ticket-price "
                             "'General Admission=25'")
    parser.add_argument("--max-tickets-per-email",
                        type=int, default=4,
                        help="warn when one email holds "
                             "more live tickets than this "
                             "(default 4, 0 switches it "
                             "off)")
    parser.add_argument("--no-show-threshold",
                        type=float, default=0.5,
                        help="no-show rate at or above "
                             "which a ticket type is "
                             "flagged after the event "
                             "(default 0.5)")
    parser.add_argument("--min-group", type=int,
                        default=5,
                        help="smallest ticket-type group "
                             "the rate checks judge "
                             "(default 5)")
    parser.add_argument("--late-registration-hours",
                        type=float, default=0.0,
                        help="grace hours after event "
                             "start before a registration "
                             "counts as late (default 0)")
    parser.add_argument("--price-tolerance", type=float,
                        default=0.01,
                        help="money difference ignored "
                             "by the price checks "
                             "(default 0.01)")
    parser.add_argument("--question-columns",
                        default="",
                        help="comma-separated header "
                             "names to treat as custom "
                             "question answers even "
                             "without a question mark")
    parser.add_argument("--as-of", type=parse_as_of,
                        default=None,
                        help="judge past and upcoming as "
                             "of this date (YYYY-MM-DD)")
    parser.add_argument("--verbose", action="store_true",
                        help="show every finding, not "
                             "just examples")
    parser.add_argument("--max-examples", type=int,
                        default=5,
                        help="example findings per check "
                             "code in text mode "
                             "(default 5)")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--version", action="version",
                        version="eventbrite-attendee-"
                                "doctor " + VERSION)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.capacity is not None and args.capacity <= 0:
        parser.error("--capacity must be positive")
    if args.max_tickets_per_email < 0:
        parser.error("--max-tickets-per-email cannot be "
                     "negative")
    if not 0 <= args.no_show_threshold <= 1:
        parser.error("--no-show-threshold must be "
                     "between 0 and 1")
    if args.min_group < 1:
        parser.error("--min-group must be at least 1")
    if args.late_registration_hours < 0 or \
            args.price_tolerance < 0:
        parser.error("tolerances cannot be negative")
    opts = default_opts()
    opts.update({
        "capacity": args.capacity,
        "ticket_prices": dict(args.ticket_price),
        "max_tickets_per_email":
            args.max_tickets_per_email,
        "no_show_threshold": args.no_show_threshold,
        "min_group": args.min_group,
        "late_registration_hours":
            args.late_registration_hours,
        "price_tolerance": args.price_tolerance,
        "question_columns": tuple(
            name.strip() for name in
            args.question_columns.split(",")
            if name.strip()),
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
        attendees, parse_findings, present, rows = \
            parse_csv(args.csv_file, opts)
    except InputError as exc:
        print("eventbrite-attendee-doctor: %s" % exc,
              file=sys.stderr)
        return 2
    findings = parse_findings + audit(attendees, present,
                                      as_of, opts)
    findings.sort(key=lambda f: (f.severity != "error",
                                 f.code, f.row))
    summary = summarize(attendees, findings, present,
                        as_of, rows)
    if opts["format"] == "json":
        report = render_json(summary, findings, as_of)
    elif opts["format"] == "csv":
        report = render_csv(findings)
    else:
        report = render_text(summary, findings, opts,
                             as_of, present)
    if args.out:
        try:
            with open(args.out, "w",
                      encoding="utf-8") as handle:
                handle.write(report)
        except OSError as exc:
            print("eventbrite-attendee-doctor: cannot "
                  "write %s: %s" % (args.out, exc),
                  file=sys.stderr)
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
