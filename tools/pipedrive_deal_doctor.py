#!/usr/bin/env python3
"""Offline auditor for a Pipedrive deals CSV export.

Pipedrive will happily keep an open deal with no expected
close date, a rotting deal nobody has touched in a month
with no next activity booked, a won deal with no won time,
a lost deal with no lost reason, a deal at 100 percent
probability still sitting in the first stage, and two
currencies mixed into one pipeline total, and nobody
notices until the forecast review. Pipedrive's own reports
chart the data as recorded. This tool audits the export
itself for the contradictions: status, dates, probability,
stage, value, and ownership disagreeing with each other.

Zero dependencies, Python 3.9 or newer, no network. No
deal data leaves the machine.

Usage:
    python3 pipedrive_deal_doctor.py deals-export.csv
    python3 pipedrive_deal_doctor.py export.csv --strict
    python3 pipedrive_deal_doctor.py export.csv --json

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
from datetime import datetime, timedelta

__version__ = "1.0.0"
VERSION = __version__

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

STATUSES = ("open", "won", "lost")

STATUS_ALIASES = {
    "open": "open",
    "in progress": "open",
    "active": "open",
    "won": "won",
    "closed won": "won",
    "lost": "lost",
    "closed lost": "lost",
    "deleted": "deleted",
}

# Stage names Pipedrive ships with, plus the words teams
# reach for when they rename them. A stage is "late" when
# money is being discussed and "early" when it is not.
LATE_STAGE_WORDS = (
    "proposal", "negotiat", "contract", "closing", "verbal",
    "decision", "quote", "pricing", "final", "commit",
    "legal", "procurement", "signature", "signing",
)
EARLY_STAGE_WORDS = (
    "lead", "qualified", "qualifying", "contact", "discovery",
    "new", "inbound", "outbound", "research", "intro",
    "first call", "demo scheduled",
)

# Header aliases: canonical field -> spellings seen in
# Pipedrive exports and in hand-built spreadsheets. Headers
# are normalized (lowercase, underscores, hyphens, and
# parentheses folded to spaces) before matching.
FIELD_ALIASES = {
    "deal_id": ("deal id", "id", "deal", "deal number"),
    "title": ("title", "deal title", "deal name", "name"),
    "value": ("value", "deal value", "amount", "deal amount",
              "total value"),
    "currency": ("currency", "deal currency", "value currency"),
    "status": ("status", "deal status"),
    "pipeline": ("pipeline", "pipeline name", "deal pipeline"),
    "stage": ("stage", "deal stage", "pipeline stage",
              "current stage"),
    "owner": ("owner", "deal owner", "owner name", "user",
              "assigned to", "sales rep", "rep"),
    "organization": ("organization", "organisation",
                     "organization name", "organisation name",
                     "company", "account", "org"),
    "person": ("person", "person name", "contact",
               "contact person", "contact name", "lead contact"),
    "expected_close": ("expected close date", "expected close",
                       "close date", "expected closing date",
                       "forecast close date"),
    "add_time": ("add time", "created", "created date",
                 "creation date", "date created", "deal created",
                 "created at", "add date"),
    "won_time": ("won time", "won date", "date won", "won at"),
    "lost_time": ("lost time", "lost date", "date lost",
                  "lost at"),
    "lost_reason": ("lost reason", "reason lost",
                    "lost reason name"),
    "probability": ("probability", "deal probability",
                    "win probability", "probability percent",
                    "chance"),
    "last_activity": ("last activity date", "last activity",
                      "last activity time", "last touch",
                      "last contacted"),
    "next_activity": ("next activity date", "next activity",
                      "next activity time", "next step date"),
    "stage_change": ("stage change time", "stage changed",
                     "stage change date", "last stage change",
                     "moved to stage date"),
    "close_time": ("close time", "closed date", "closed at",
                   "date closed"),
}

DATE_FIELDS = ("expected_close", "add_time", "won_time",
               "lost_time", "last_activity", "next_activity",
               "stage_change", "close_time")
# Dates that describe the past: a future value is a
# contradiction. Expected close and next activity are
# plans, so a future value there is normal.
PAST_DATE_FIELDS = ("add_time", "won_time", "lost_time",
                    "last_activity", "stage_change", "close_time")

FIELD_LABELS = {
    "expected_close": "expected close date",
    "add_time": "add time",
    "won_time": "won time",
    "lost_time": "lost time",
    "last_activity": "last activity date",
    "next_activity": "next activity date",
    "stage_change": "stage change time",
    "close_time": "close time",
}


@dataclass
class Finding:
    code: str
    severity: str  # "error" or "warning"
    deal_id: str
    title: str
    message: str
    row: int = 0

    def to_dict(self):
        return {
            "code": self.code,
            "severity": self.severity,
            "deal_id": self.deal_id,
            "title": self.title,
            "message": self.message,
            "row": self.row,
        }


@dataclass
class Deal:
    row: int
    deal_id: str = ""
    title: str = ""
    value_raw: str = ""
    value: object = None          # float or None
    currency: str = ""
    status_raw: str = ""
    status: str = ""              # open, won, lost, or ""
    pipeline: str = ""
    stage: str = ""
    owner: str = ""
    organization: str = ""
    person: str = ""
    lost_reason: str = ""
    probability_raw: str = ""
    probability: object = None    # float 0..100 or None
    dates: dict = field(default_factory=dict)      # field -> datetime
    date_raw: dict = field(default_factory=dict)   # field -> raw text

    @property
    def label(self):
        return self.deal_id or "row %d" % self.row

    def date(self, name):
        return self.dates.get(name)


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
    "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y/%m/%d",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y",
    "%d/%m/%Y %H:%M", "%d/%m/%Y",
    "%d %b %Y %H:%M", "%d %b %Y", "%d %B %Y",
    "%b %d %Y", "%B %d %Y", "%d-%b-%Y", "%d-%B-%Y",
)


def parse_timestamp(text):
    """Parse a date or timestamp, or return None.

    Accepts ISO 8601 with or without a timezone and a few
    common export forms. A trailing Z or UTC offset is
    accepted and dropped: the audit compares wall-clock
    export times, like the rest of the tool.
    """
    if text is None:
        return None
    text = str(text).strip()
    if not text:
        return None
    cleaned = text.replace("T", " ").strip()
    cleaned = re.sub(r"\s*(Z|UTC|GMT)$", "", cleaned,
                     flags=re.IGNORECASE)
    cleaned = re.sub(r"([+-]\d{2}:?\d{2})$", "", cleaned).strip()
    cleaned = re.sub(r"\.\d+$", "", cleaned)
    cleaned = cleaned.replace(",", "")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    return None


def parse_value(text):
    """Parse a deal value, or return None if unreadable.

    Accepts plain numbers, thousands separators, currency
    symbols and codes, and a trailing k or m shorthand.
    Empty text returns None; the caller tells missing from
    unreadable by looking at the raw text.
    """
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    cleaned = raw.replace(",", "").replace(" ", "")
    cleaned = re.sub(r"(?i)^(usd|eur|gbp|inr|pkr|aed|aud|cad|"
                     r"[$€£₹])+", "", cleaned)
    cleaned = re.sub(r"(?i)(usd|eur|gbp|inr|pkr|aed|aud|cad|"
                     r"[$€£₹])+$", "", cleaned)
    multiplier = 1.0
    if cleaned and cleaned[-1] in "kK":
        multiplier = 1000.0
        cleaned = cleaned[:-1]
    elif cleaned and cleaned[-1] in "mM":
        multiplier = 1000000.0
        cleaned = cleaned[:-1]
    try:
        return float(cleaned) * multiplier
    except ValueError:
        return None


def parse_probability(text):
    """Parse a probability to 0..100, or return None.

    Accepts 80, 80%, and a decimal fraction like 0.8 read
    as 80. A bare 1 reads as 1 percent, not 100, because
    Pipedrive stores whole percents.
    """
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    percent = raw.endswith("%")
    cleaned = raw.rstrip("%").strip()
    try:
        number = float(cleaned)
    except ValueError:
        return None
    if not percent and "." in cleaned and 0 < number <= 1:
        number = number * 100
    return number


def normalize_status(text):
    """Return open, won, lost, deleted, or '' if unknown."""
    if text is None:
        return ""
    key = re.sub(r"\s+", " ", str(text).strip().lower())
    return STATUS_ALIASES.get(key, "")


def normalize_header(name):
    text = str(name or "").strip().lstrip("\ufeff").lower()
    text = re.sub(r"[_\-()\[\]]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def normalize_name(text):
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def title_tokens(text):
    words = re.findall(r"[a-z0-9]+", normalize_name(text))
    return set(words)


def titles_similar(first, second):
    """Same or near-same deal title.

    Exact after normalization, or a word overlap (Jaccard)
    of 0.8 or more, so "Acme renewal" and "Acme renewal
    deal" read as the same deal but "Acme renewal" and
    "Acme expansion" do not.
    """
    if normalize_name(first) == normalize_name(second):
        return bool(normalize_name(first))
    a, b = title_tokens(first), title_tokens(second)
    if not a or not b:
        return False
    return len(a & b) / len(a | b) >= 0.8


def stage_kind(stage):
    """Return 'late', 'early', or '' for a stage name."""
    text = normalize_name(stage)
    if not text:
        return ""
    if any(word in text for word in LATE_STAGE_WORDS):
        return "late"
    if any(word in text for word in EARLY_STAGE_WORDS):
        return "early"
    return ""


def format_money(value, currency=""):
    if value is None:
        return "?"
    text = "{:,.0f}".format(value) if float(value).is_integer() \
        else "{:,.2f}".format(value)
    return ("%s %s" % (currency, text)).strip()


def default_opts():
    return {
        "stale_days": 14,
        "overdue_days": 30,
        "high_value": 10000.0,
        "dup_days": 90,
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


def _parse_reader(reader, as_of):
    """Return (deals, findings, columns_present, data_rows).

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
    columns = {}  # field -> index, first match wins
    for index, name in enumerate(header):
        field_name = alias_to_field.get(normalize_header(name))
        if field_name and field_name not in columns:
            columns[field_name] = index
    if "deal_id" not in columns and "title" not in columns:
        raise InputError(
            "no Deal ID or Title column found, so this is "
            "not a Pipedrive deals export")
    present = set(columns)
    deals = []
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

        deal = Deal(row=row_number)
        deal.deal_id = cell("deal_id")
        deal.title = cell("title")
        deal.value_raw = cell("value")
        deal.value = parse_value(deal.value_raw)
        deal.currency = cell("currency").upper()
        deal.status_raw = cell("status")
        deal.status = normalize_status(deal.status_raw)
        deal.pipeline = cell("pipeline")
        deal.stage = cell("stage")
        deal.owner = cell("owner")
        deal.organization = cell("organization")
        deal.person = cell("person")
        deal.lost_reason = cell("lost_reason")
        deal.probability_raw = cell("probability")
        deal.probability = parse_probability(deal.probability_raw)
        for name in DATE_FIELDS:
            raw = cell(name)
            deal.date_raw[name] = raw
            if raw:
                parsed = parse_timestamp(raw)
                if parsed is not None:
                    deal.dates[name] = parsed
        deals.append(deal)
    return deals, findings, present, data_rows


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

def _add(findings, code, severity, deal, message):
    findings.append(Finding(code, severity, deal.deal_id,
                            deal.title, message, deal.row))


def audit(deals, present, as_of, opts=None):
    """Run every check. Returns a list of Finding.

    An optional column that is absent entirely switches
    its checks off instead of flagging every row. Status
    dependent checks only run on deals whose status reads
    as open, won, or lost.
    """
    opts = opts or default_opts()
    stale_days = opts["stale_days"]
    overdue_days = opts["overdue_days"]
    high_value = opts["high_value"]
    dup_days = opts["dup_days"]
    findings = []

    seen_ids = {}
    for deal in deals:
        _audit_one(deal, present, as_of, opts, findings)
        if "deal_id" in present:
            if not deal.deal_id:
                _add(findings, "empty-deal-id", "error", deal,
                     "row %d has no deal id" % deal.row)
            elif deal.deal_id in seen_ids:
                _add(findings, "duplicate-deal-id", "error", deal,
                     "deal id %s also appears on row %d"
                     % (deal.deal_id, seen_ids[deal.deal_id]))
            else:
                seen_ids[deal.deal_id] = deal.row

    _audit_duplicates(deals, dup_days, findings)
    _audit_mixed_currencies(deals, present, findings)
    findings.sort(key=lambda f: (f.severity != "error",
                                 f.code, f.row))
    return findings


def _audit_one(deal, present, as_of, opts, findings):
    stale_days = opts["stale_days"]
    overdue_days = opts["overdue_days"]
    high_value = opts["high_value"]
    status = deal.status
    is_open = status == "open"
    is_won = status == "won"
    is_lost = status == "lost"

    # --- identity and status -------------------------------------------
    if "title" in present and not deal.title:
        _add(findings, "missing-title", "warning", deal,
             "deal has no title")
    if "status" in present:
        if not deal.status_raw:
            _add(findings, "missing-status", "error", deal,
                 "deal has no status")
        elif status == "":
            _add(findings, "invalid-status", "error", deal,
                 "status %r is not open, won, or lost"
                 % deal.status_raw)
        elif status == "deleted":
            _add(findings, "deleted-deal", "warning", deal,
                 "deleted deal is still in the export")

    # --- dates: unreadable and future ----------------------------------
    for name in DATE_FIELDS:
        raw = deal.date_raw.get(name, "")
        if raw and name not in deal.dates:
            _add(findings, "invalid-timestamp", "error", deal,
                 "%s %r does not parse as a date"
                 % (FIELD_LABELS[name], raw))
    for name in PAST_DATE_FIELDS:
        when = deal.date(name)
        if when is not None and when > as_of:
            _add(findings, "future-timestamp", "error", deal,
                 "%s %s is after the audit date %s"
                 % (FIELD_LABELS[name],
                    when.strftime("%Y-%m-%d"),
                    as_of.strftime("%Y-%m-%d")))

    # --- date contradictions -------------------------------------------
    add_time = deal.date("add_time")
    expected = deal.date("expected_close")
    won_time = deal.date("won_time")
    lost_time = deal.date("lost_time")
    close_time = deal.date("close_time")
    if add_time is not None:
        for name, when in (("won time", won_time),
                           ("lost time", lost_time),
                           ("close time", close_time)):
            if when is not None and when.date() < add_time.date():
                _add(findings, "date-contradiction", "error", deal,
                     "%s %s is before the add time %s"
                     % (name, when.strftime("%Y-%m-%d"),
                        add_time.strftime("%Y-%m-%d")))
        if expected is not None and expected.date() < add_time.date() \
                and status in STATUSES:
            _add(findings, "date-contradiction", "error", deal,
                 "expected close date %s is before the deal "
                 "was created on %s"
                 % (expected.strftime("%Y-%m-%d"),
                    add_time.strftime("%Y-%m-%d")))
        last = deal.date("last_activity")
        if last is not None and last.date() < add_time.date():
            _add(findings, "date-contradiction", "error", deal,
                 "last activity date %s is before the add "
                 "time %s" % (last.strftime("%Y-%m-%d"),
                              add_time.strftime("%Y-%m-%d")))
    if is_open and (won_time is not None or lost_time is not None
                    or close_time is not None):
        carried = [label for label, when in
                   (("won time", won_time), ("lost time", lost_time),
                    ("close time", close_time)) if when is not None]
        _add(findings, "open-with-close-time", "error", deal,
             "open deal carries a %s, so open and closed "
             "reports both claim it" % " and ".join(carried))
    if is_won and lost_time is not None:
        _add(findings, "date-contradiction", "error", deal,
             "won deal also carries a lost time %s"
             % lost_time.strftime("%Y-%m-%d"))
    if is_lost and won_time is not None:
        _add(findings, "date-contradiction", "error", deal,
             "lost deal also carries a won time %s"
             % won_time.strftime("%Y-%m-%d"))

    # --- won and lost hygiene ------------------------------------------
    if is_won and "won_time" in present and won_time is None \
            and not deal.date_raw.get("won_time"):
        _add(findings, "won-no-won-time", "error", deal,
             "won deal has no won time, so the win lands in "
             "no reporting period")
    if is_lost and "lost_time" in present and lost_time is None \
            and not deal.date_raw.get("lost_time"):
        _add(findings, "lost-no-lost-time", "warning", deal,
             "lost deal has no lost time")
    if is_lost and "lost_reason" in present \
            and not deal.lost_reason:
        _add(findings, "lost-no-lost-reason", "warning", deal,
             "lost deal has no lost reason, so the loss "
             "teaches nothing")
    if is_won and add_time is not None and won_time is not None \
            and deal.value is not None \
            and deal.value >= high_value \
            and won_time.date() == add_time.date():
        _add(findings, "high-value-same-day-won", "warning", deal,
             "high-value deal (%s) was won the same day it "
             "was created; check it is not a duplicate or a "
             "data entry shortcut"
             % format_money(deal.value, deal.currency))

    # --- value ----------------------------------------------------------
    if "value" in present:
        if deal.value_raw and deal.value is None:
            _add(findings, "invalid-value", "error", deal,
                 "value %r does not parse as a number"
                 % deal.value_raw)
        elif deal.value is not None and deal.value < 0:
            _add(findings, "invalid-value", "error", deal,
                 "value %s is negative"
                 % format_money(deal.value, deal.currency))
        elif is_open and (deal.value is None or deal.value == 0):
            if stage_kind(deal.stage) == "late":
                _add(findings, "zero-value-late-stage", "error",
                     deal,
                     "open deal in late stage %r has %s value, "
                     "so the forecast counts it as nothing"
                     % (deal.stage,
                        "no" if deal.value is None else "zero"))
            elif not deal.value_raw:
                _add(findings, "missing-value", "warning", deal,
                     "open deal has no value")
            else:
                _add(findings, "zero-value", "warning", deal,
                     "open deal has zero value")
        elif is_won and (deal.value is None or deal.value == 0):
            _add(findings, "won-zero-value", "warning", deal,
                 "won deal has %s value"
                 % ("no" if deal.value is None else "zero"))
    if "currency" in present and is_open \
            and deal.value not in (None, 0) and not deal.currency:
        _add(findings, "missing-currency", "warning", deal,
             "open deal has a value but no currency")

    # --- probability ----------------------------------------------------
    if "probability" in present and deal.probability_raw:
        if deal.probability is None:
            _add(findings, "invalid-probability", "error", deal,
                 "probability %r does not parse as a number"
                 % deal.probability_raw)
        elif deal.probability < 0 or deal.probability > 100:
            _add(findings, "invalid-probability", "error", deal,
                 "probability %s is outside 0 to 100"
                 % deal.probability_raw)
        else:
            prob = deal.probability
            kind = stage_kind(deal.stage)
            if is_open and prob >= 100:
                _add(findings, "probability-status-contradiction",
                     "error", deal,
                     "open deal at 100 percent probability; "
                     "either it is won or the probability is "
                     "wrong")
            elif is_won and prob == 0:
                _add(findings, "probability-status-contradiction",
                     "error", deal,
                     "won deal at 0 percent probability")
            elif is_lost and prob >= 100:
                _add(findings, "probability-status-contradiction",
                     "error", deal,
                     "lost deal at 100 percent probability")
            elif is_open and kind == "early" and prob >= 80:
                _add(findings, "probability-stage-mismatch",
                     "warning", deal,
                     "probability %g percent in early stage %r; "
                     "the stage or the probability is stale"
                     % (prob, deal.stage))
            elif is_open and kind == "late" and prob <= 20:
                _add(findings, "probability-stage-mismatch",
                     "warning", deal,
                     "probability %g percent in late stage %r; "
                     "the stage or the probability is stale"
                     % (prob, deal.stage))
            elif is_open and prob == 0:
                _add(findings, "probability-stage-mismatch",
                     "warning", deal,
                     "open deal at 0 percent probability; "
                     "close it lost or fix the probability")
            elif is_won and prob < 100:
                _add(findings, "probability-status-contradiction",
                     "warning", deal,
                     "won deal at %g percent probability, not "
                     "100" % prob)
            elif is_lost and prob > 0:
                _add(findings, "probability-status-contradiction",
                     "warning", deal,
                     "lost deal at %g percent probability, not 0"
                     % prob)

    # --- ownership and contacts ----------------------------------------
    if "owner" in present and is_open and not deal.owner:
        _add(findings, "missing-owner", "error", deal,
             "open deal has no owner; nobody is working it")
    elif "owner" in present and status in ("won", "lost") \
            and not deal.owner:
        _add(findings, "closed-no-owner", "warning", deal,
             "closed deal has no owner, so the outcome is "
             "credited to nobody")
    if ("person" in present or "organization" in present) \
            and status in STATUSES \
            and not deal.person and not deal.organization:
        _add(findings, "no-person-no-organization", "error", deal,
             "deal has neither a person nor an organization; "
             "there is nobody to sell to")

    # --- pipeline and stage --------------------------------------------
    if "pipeline" in present and is_open and not deal.pipeline:
        _add(findings, "missing-pipeline", "warning", deal,
             "open deal has no pipeline")
    if "stage" in present and is_open and not deal.stage:
        _add(findings, "missing-stage", "warning", deal,
             "open deal has no stage")

    # --- forecast hygiene: expected close ------------------------------
    if is_open and "expected_close" in present:
        if expected is None and not deal.date_raw.get(
                "expected_close"):
            _add(findings, "missing-expected-close-date",
                 "warning", deal,
                 "open deal has no expected close date, so "
                 "it sits outside every forecast period")
        elif expected is not None and expected < as_of:
            days = (as_of - expected).days
            if days > overdue_days:
                _add(findings, "close-date-long-past", "error",
                     deal,
                     "expected close date %s was %d days ago; "
                     "the deal is forecast in a period that "
                     "has already closed"
                     % (expected.strftime("%Y-%m-%d"), days))
            elif days > 0:
                _add(findings, "overdue-close-date", "warning",
                     deal,
                     "expected close date %s was %d days ago"
                     % (expected.strftime("%Y-%m-%d"), days))

    # --- rotting and next activity --------------------------------------
    if is_open:
        last = deal.date("last_activity") or \
            deal.date("stage_change") or add_time
        next_activity = deal.date("next_activity")
        has_next = next_activity is not None \
            and next_activity >= as_of
        if last is not None and stale_days > 0:
            idle = (as_of - last).days
            if idle > stale_days and not has_next:
                _add(findings, "rotting-deal", "warning", deal,
                     "no activity for %d days and no next "
                     "activity booked; the deal is rotting"
                     % idle)
        if "next_activity" in present and not has_next:
            if next_activity is not None \
                    and next_activity < as_of:
                _add(findings, "overdue-next-activity", "warning",
                     deal,
                     "next activity date %s has passed with "
                     "nothing booked after it"
                     % next_activity.strftime("%Y-%m-%d"))
            elif next_activity is None and not deal.date_raw.get(
                    "next_activity"):
                # Only when the deal is not already rotting:
                # rotting already says no next activity.
                already = any(f.code == "rotting-deal"
                              and f.row == deal.row
                              for f in findings)
                if not already:
                    _add(findings, "no-next-activity", "warning",
                         deal,
                         "open deal has no next activity "
                         "booked")
    if is_open and "add_time" in present and add_time is None \
            and not deal.date_raw.get("add_time"):
        _add(findings, "missing-add-time", "warning", deal,
             "open deal has no add time, so its age cannot "
             "be judged")


def _audit_duplicates(deals, dup_days, findings):
    """Duplicate open deals: same organization (or person
    when there is no organization) and a same or near-same
    title, created within the duplicate window when both
    add times are known. The later deal is flagged."""
    open_deals = [d for d in deals if d.status == "open"]
    for index, deal in enumerate(open_deals):
        key = normalize_name(deal.organization) or \
            normalize_name(deal.person)
        if not key or not deal.title:
            continue
        for earlier in open_deals[:index]:
            earlier_key = normalize_name(earlier.organization) \
                or normalize_name(earlier.person)
            if earlier_key != key:
                continue
            if not titles_similar(deal.title, earlier.title):
                continue
            if deal.date("add_time") and earlier.date("add_time"):
                gap = abs((deal.date("add_time")
                           - earlier.date("add_time")).days)
                if dup_days > 0 and gap > dup_days:
                    continue
            _add(findings, "duplicate-deal", "error", deal,
                 "looks like a duplicate of deal %s (%r) for "
                 "the same %s"
                 % (earlier.label, earlier.title,
                    "organization" if deal.organization
                    else "person"))
            break


def _audit_mixed_currencies(deals, present, findings):
    """One pipeline, several currencies: the pipeline
    total adds unlike money. Only the minority currency
    deals are flagged, once each."""
    if "currency" not in present or "pipeline" not in present:
        return
    by_pipeline = defaultdict(list)
    for deal in deals:
        if deal.status == "open" and deal.pipeline \
                and deal.currency:
            by_pipeline[normalize_name(deal.pipeline)].append(deal)
    for deals_in_pipeline in by_pipeline.values():
        counts = Counter(d.currency for d in deals_in_pipeline)
        if len(counts) < 2:
            continue
        majority = counts.most_common(1)[0][0]
        for deal in deals_in_pipeline:
            if deal.currency != majority:
                _add(findings, "mixed-currency-pipeline",
                     "warning", deal,
                     "pipeline %r mixes currencies (%s); this "
                     "deal is in %s while most open deals are "
                     "in %s, so the pipeline total adds unlike "
                     "money"
                     % (deal.pipeline,
                        ", ".join(sorted(counts)),
                        deal.currency, majority))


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


def summarize(deals, findings, present, as_of):
    errors = sum(1 for f in findings if f.severity == "error")
    warnings = sum(1 for f in findings
                   if f.severity == "warning")
    total = len(deals)
    health = 100 if total == 0 else max(
        0, 100 - (100 * errors + 20 * warnings) // total)
    by_status = Counter(d.status or "unknown" for d in deals)
    open_deals = [d for d in deals if d.status == "open"]
    won_deals = [d for d in deals if d.status == "won"]
    lost_deals = [d for d in deals if d.status == "lost"]

    def value_by_currency(group):
        totals = defaultdict(float)
        for deal in group:
            if deal.value:
                totals[deal.currency or "(no currency)"] += \
                    deal.value
        return dict(sorted(totals.items()))

    # Pipeline value by stage, open deals only, per currency
    # so unlike money is never added together.
    stage_value = {}
    for deal in open_deals:
        stage = deal.stage or "(no stage)"
        entry = stage_value.setdefault(
            stage, {"deals": 0, "value_by_currency": {}})
        entry["deals"] += 1
        if deal.value:
            currency = deal.currency or "(no currency)"
            entry["value_by_currency"][currency] = \
                entry["value_by_currency"].get(currency, 0.0) \
                + deal.value
    weighted = defaultdict(float)
    for deal in open_deals:
        if deal.value and deal.probability is not None \
                and 0 <= deal.probability <= 100:
            weighted[deal.currency or "(no currency)"] += \
                deal.value * deal.probability / 100.0

    rotting = sum(1 for f in findings if f.code == "rotting-deal")
    overdue = sum(1 for f in findings
                  if f.code in ("overdue-close-date",
                                "close-date-long-past"))
    with_close = sum(1 for d in open_deals
                     if d.date("expected_close") is not None)
    with_next = sum(1 for d in open_deals
                    if d.date("next_activity") is not None
                    and d.date("next_activity") >= as_of)
    ages = [(as_of - d.date("add_time")).days
            for d in open_deals if d.date("add_time")
            and d.date("add_time") <= as_of]
    closed = len(won_deals) + len(lost_deals)

    per_deal = {}
    for finding in findings:
        entry = per_deal.setdefault(finding.row,
                                    {"errors": 0, "warnings": 0})
        entry["errors" if finding.severity == "error"
              else "warnings"] += 1
    deal_rows = []
    for deal in deals:
        counts = per_deal.get(deal.row,
                              {"errors": 0, "warnings": 0})
        score = 10 * counts["errors"] + 3 * counts["warnings"]
        deal_rows.append({
            "deal_id": deal.deal_id, "title": deal.title,
            "status": deal.status or "unknown",
            "stage": deal.stage, "owner": deal.owner,
            "value": deal.value, "currency": deal.currency,
            "errors": counts["errors"],
            "warnings": counts["warnings"],
            "score": score, "risk": risk_level(score),
            "row": deal.row,
        })
    deal_rows.sort(key=lambda r: (-r["score"], r["row"]))

    owner_rows = {}
    for deal in open_deals:
        owner = deal.owner or "(unassigned)"
        entry = owner_rows.setdefault(
            owner, {"owner": owner, "open": 0, "errors": 0,
                    "warnings": 0})
        entry["open"] += 1
        counts = per_deal.get(deal.row,
                              {"errors": 0, "warnings": 0})
        entry["errors"] += counts["errors"]
        entry["warnings"] += counts["warnings"]
    owners = sorted(owner_rows.values(),
                    key=lambda r: (-r["open"], r["owner"]))

    return {
        "deals": total,
        "open": len(open_deals),
        "won": len(won_deals),
        "lost": len(lost_deals),
        "errors": errors,
        "warnings": warnings,
        "health": health,
        "by_status": dict(by_status),
        "by_pipeline": dict(Counter(
            d.pipeline or "(no pipeline)" for d in deals)),
        "open_value_by_currency": value_by_currency(open_deals),
        "won_value_by_currency": value_by_currency(won_deals),
        "weighted_pipeline_by_currency": dict(
            sorted(weighted.items())),
        "stage_value": stage_value,
        "rotting": rotting,
        "overdue_close": overdue,
        "open_with_expected_close": with_close,
        "open_with_next_activity": with_next,
        "forecast_hygiene": {
            "expected_close_share": (
                round(100.0 * with_close / len(open_deals), 1)
                if open_deals else None),
            "next_activity_share": (
                round(100.0 * with_next / len(open_deals), 1)
                if open_deals else None),
        },
        "win_rate": (round(100.0 * len(won_deals) / closed, 1)
                     if closed else None),
        "median_open_age_days": _median(ages),
        "owners": owners,
        "deal_rows": deal_rows,
        "findings_by_code": dict(Counter(f.code
                                         for f in findings)),
    }


def _money_map_text(totals):
    if not totals:
        return "none"
    return ", ".join(format_money(value, currency)
                     for currency, value in totals.items())


def render_text(summary, findings, opts, as_of):
    lines = []
    lines.append("pipedrive-deal-doctor %s" % VERSION)
    lines.append("Deals: %d  Open: %d  Won: %d  Lost: %d"
                 % (summary["deals"], summary["open"],
                    summary["won"], summary["lost"]))
    lines.append("Audit date: %s  Stale limit: %d days  "
                 "Close date long past after: %d days  "
                 "High value at: %s"
                 % (as_of.strftime("%Y-%m-%d %H:%M"),
                    opts["stale_days"], opts["overdue_days"],
                    format_money(opts["high_value"])))
    lines.append("Health score: %d/100" % summary["health"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append("Open pipeline value: %s"
                 % _money_map_text(
                     summary["open_value_by_currency"]))
    lines.append("Weighted pipeline (value x probability): %s"
                 % _money_map_text(
                     summary["weighted_pipeline_by_currency"]))
    lines.append("Won value: %s"
                 % _money_map_text(
                     summary["won_value_by_currency"]))
    if summary["win_rate"] is not None:
        lines.append("Win rate: %.1f%% of %d closed deals"
                     % (summary["win_rate"],
                        summary["won"] + summary["lost"]))
    hygiene = summary["forecast_hygiene"]
    if summary["open"]:
        lines.append(
            "Forecast hygiene: %d of %d open deals have an "
            "expected close date (%.1f%%), %d have a next "
            "activity booked (%.1f%%)"
            % (summary["open_with_expected_close"],
               summary["open"],
               hygiene["expected_close_share"] or 0.0,
               summary["open_with_next_activity"],
               hygiene["next_activity_share"] or 0.0))
    lines.append("Rotting deals: %d  Overdue close dates: %d"
                 % (summary["rotting"],
                    summary["overdue_close"]))
    if summary["median_open_age_days"] is not None:
        lines.append("Median open deal age: %g days"
                     % summary["median_open_age_days"])
    lines.append("")
    lines.append("Status summary:")
    for status in ("open", "won", "lost", "deleted", "unknown"):
        if status in summary["by_status"]:
            lines.append("  %-10s %d"
                         % (status, summary["by_status"][status]))
    if summary["by_pipeline"]:
        lines.append("Pipeline summary:")
        for pipeline, count in sorted(
                summary["by_pipeline"].items(),
                key=lambda item: (-item[1], item[0])):
            lines.append("  %-24s %d" % (pipeline[:24], count))
    if summary["stage_value"]:
        lines.append("")
        lines.append("Open pipeline value by stage:")
        for stage, entry in sorted(
                summary["stage_value"].items(),
                key=lambda item: (-item[1]["deals"], item[0])):
            lines.append("  %-24s %3d deals  %s"
                         % (stage[:24], entry["deals"],
                            _money_map_text(
                                entry["value_by_currency"])))
    if summary["owners"]:
        lines.append("")
        lines.append("Open deals per owner:")
        lines.append("%-20s %5s %7s %9s"
                     % ("owner", "open", "errors", "warnings"))
        for entry in summary["owners"]:
            lines.append("%-20s %5d %7d %9d"
                         % (entry["owner"][:20], entry["open"],
                            entry["errors"], entry["warnings"]))
    if summary["deal_rows"]:
        lines.append("")
        lines.append("Per-deal health table (riskiest first):")
        lines.append("%-8s %-24s %-7s %-18s %-14s %7s %9s "
                     "%6s %s"
                     % ("deal", "title", "status", "stage",
                        "owner", "errors", "warnings", "score",
                        "risk"))
        for row in summary["deal_rows"]:
            lines.append(
                "%-8s %-24s %-7s %-18s %-14s %7d %9d %6d %s"
                % ((row["deal_id"] or "row %d" % row["row"])[:8],
                   row["title"][:24], row["status"][:7],
                   row["stage"][:18],
                   (row["owner"] or "(unassigned)")[:14],
                   row["errors"], row["warnings"], row["score"],
                   row["risk"]))
    if findings:
        lines.append("")
        lines.append("Findings by code:")
        for code, count in sorted(
                summary["findings_by_code"].items(),
                key=lambda item: (-item[1], item[0])):
            lines.append("  %-38s %d" % (code, count))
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
                label = finding.deal_id or \
                    "row %d" % finding.row
                title = (" %r" % finding.title) \
                    if finding.title else ""
                lines.append("  deal %s%s: %s"
                             % (label, title, finding.message))
            if len(group) > len(shown):
                lines.append("  ... and %d more (use --verbose)"
                             % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. The export is clean.")
    return "\n".join(lines) + "\n"


def render_json(summary, findings, as_of):
    payload = {
        "tool": "pipedrive-deal-doctor",
        "version": VERSION,
        "as_of": as_of.strftime("%Y-%m-%d %H:%M:%S"),
        "summary": {key: value for key, value in summary.items()
                    if key != "deal_rows"},
        "deals": summary["deal_rows"],
        "findings": [f.to_dict() for f in findings],
    }
    return json.dumps(payload, indent=2) + "\n"


def render_csv(findings):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["severity", "code", "deal_id", "title",
                     "row", "message"])
    for finding in findings:
        writer.writerow([finding.severity, finding.code,
                         finding.deal_id, finding.title,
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
        prog="pipedrive-deal-doctor",
        description="Audit a Pipedrive deals CSV export "
                    "offline: rotting deals, missing close "
                    "dates, probability and stage "
                    "contradictions, duplicate deals, mixed "
                    "currencies, and forecast hygiene.")
    parser.add_argument("csv_file",
                        help="Pipedrive deals CSV path, or - "
                             "for stdin")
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
    parser.add_argument("--stale-days", type=int, default=14,
                        help="days with no activity before an "
                             "open deal with no next activity "
                             "is rotting (default 14, 0 "
                             "switches rotting off)")
    parser.add_argument("--overdue-days", type=int, default=30,
                        help="days past the expected close "
                             "date before it is an error "
                             "instead of a warning (default 30)")
    parser.add_argument("--high-value", type=float,
                        default=10000.0,
                        help="value at or above which a deal "
                             "won the day it was created is "
                             "flagged (default 10000)")
    parser.add_argument("--dup-days", type=int, default=90,
                        help="window for duplicate open deals "
                             "(default 90, 0 means no window)")
    parser.add_argument("--as-of", type=parse_as_of,
                        default=None,
                        help="judge staleness, rotting, and "
                             "future dates as of this date "
                             "(YYYY-MM-DD)")
    parser.add_argument("--verbose", action="store_true",
                        help="show every finding, not just "
                             "examples")
    parser.add_argument("--max-examples", type=int, default=5,
                        help="example findings per check code "
                             "in text mode (default 5)")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--version", action="version",
                        version="pipedrive-deal-doctor " + VERSION)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    opts = default_opts()
    opts.update({
        "stale_days": args.stale_days,
        "overdue_days": args.overdue_days,
        "high_value": args.high_value,
        "dup_days": args.dup_days,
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
        deals, parse_findings, present, _rows = parse_csv(
            args.csv_file, as_of)
    except InputError as exc:
        print("pipedrive-deal-doctor: %s" % exc, file=sys.stderr)
        return 2
    findings = parse_findings + audit(deals, present, as_of, opts)
    findings.sort(key=lambda f: (f.severity != "error",
                                 f.code, f.row))
    summary = summarize(deals, findings, present, as_of)
    if opts["format"] == "json":
        report = render_json(summary, findings, as_of)
    elif opts["format"] == "csv":
        report = render_csv(findings)
    else:
        report = render_text(summary, findings, opts, as_of)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(report)
        except OSError as exc:
            print("pipedrive-deal-doctor: cannot write %s: %s"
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
