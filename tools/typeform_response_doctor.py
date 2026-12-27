"""Typeform response audit CLI.

Reads a Typeform responses CSV export (one row per
response: one column per question, multi-select
questions split into one column per choice, Yes/No as
1 and 0, plus Start Date and Submit Date in UTC,
Network ID, hidden fields such as utm_source,
variables and scores, Response type where partials
are collected, Ending on newer forms, and a response
token column headed # in current exports) and audits
it for the response rot Typeform itself never reports:
duplicate Network ID clusters, identical answer sets,
the same email submitting twice, speeder rows that
finished faster than anyone could read the questions,
durations far from the file median, partial and
mostly blank responses mixing into the results, blank
answers where almost everyone else answered, hidden
field gaps breaking attribution, straight lining
across rating questions, invalid, disposable, role,
typo-domain and fake-looking emails, gibberish and
all-caps text answers, bot bursts of submissions
clustered inside a minute, and score columns holding
negative, over-100 or non-numeric values.

Typeform charts the responses as recorded, but no
free offline CLI audits the export itself for these
contradictions, so finding them takes a per-row audit
of the file. This tool does that audit locally, with
no account, no API token, and no network, which
matters when the export holds respondent emails.

Question columns are form specific, so column roles
are inferred: meta columns by header aliases, hidden
fields by attribution names such as utm_source,
email columns by header or by content, rating columns
by header words or by small whole-number values, and
multi-select choice columns by a shared question
prefix. Optional columns that are absent entirely
switch their checks off instead of flagging every row,
and a missing Start Date, Submit Date or Network ID
column is reported once for the whole file with the
aliases tried.

Each problem is a finding with a response token (or
row number when the token is missing, or "file" for a
whole-file finding), a check code, a severity (error
or warning), and a message. Errors are contradictions
and badly recorded responses; warnings are patterns
worth investigating before the numbers are trusted.
By default the run exits 1 when any error is found;
--strict also fails on warnings, and --fail-on never
makes the run report only.

A bad row is reported as a finding and skipped, so one
bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 typeform_response_doctor.py examples/sample.csv --as-of 2026-12-24
    python3 typeform_response_doctor.py responses.csv --json --check
    python3 typeform_response_doctor.py responses.csv --min-seconds 30
    cat responses.csv | python3 typeform_response_doctor.py -
"""

import argparse
import csv
import io
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

__version__ = "1.0.0"
VERSION = __version__

DEFAULT_MIN_SECONDS = 10
DEFAULT_MAX_EXAMPLES = 5
# A response answering at most this share of its
# answer columns is mostly blank. A completed response
# blank in a column at least this filled by everyone
# else is missing a required-looking answer.
MOSTLY_BLANK_SHARE = 0.3
REQUIRED_FILL_SHARE = 0.8
# A hidden field blank on at least this share of rows
# breaks attribution for that slice of the file.
HIDDEN_GAP_SHARE = 0.3
# Bot burst: at least this many submissions inside
# this many seconds.
BURST_MIN_SUBMITS = 5
BURST_WINDOW_SECONDS = 60
# Duration outliers are judged against the file
# median, and only when the median itself is long
# enough for the comparison to mean anything.
OUTLIER_MIN_MEDIAN_SECONDS = 60
LONG_DURATION_MIN_SECONDS = 3600

EMAIL_PATTERN = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")

DISPOSABLE_DOMAINS = frozenset((
    "10minutemail.com", "burnermail.io",
    "dispostable.com", "emailondeck.com",
    "fakeinbox.com", "getnada.com",
    "guerrillamail.com", "guerrillamail.net",
    "maildrop.cc", "mailinator.com", "mintemail.com",
    "mohmal.com", "sharklasers.com", "temp-mail.org",
    "tempinbox.com", "tempmail.com", "throwaway.email",
    "trashmail.com", "yopmail.com",
))

ROLE_LOCAL_PARTS = frozenset((
    "admin", "administrator", "billing", "contact",
    "enquiries", "hello", "help", "info", "inquiries",
    "marketing", "no-reply", "noreply", "office",
    "postmaster", "sales", "support", "team",
    "webmaster",
))

# Domains that read as a typing slip for a big mailbox
# provider, mapped to the domain probably meant. The
# warning says "looks like", because a few of these
# could in principle be real.
TYPO_DOMAINS = {
    "gmial.com": "gmail.com",
    "gmal.com": "gmail.com",
    "gmaill.com": "gmail.com",
    "gmail.co": "gmail.com",
    "gmail.con": "gmail.com",
    "gnail.com": "gmail.com",
    "hotmial.com": "hotmail.com",
    "hotmail.co": "hotmail.com",
    "hotmal.com": "hotmail.com",
    "icloud.co": "icloud.com",
    "outlok.com": "outlook.com",
    "outlook.co": "outlook.com",
    "protonmail.co": "protonmail.com",
    "yaho.com": "yahoo.com",
    "yahooo.com": "yahoo.com",
}

FAKE_LOCAL_PARTS = frozenset((
    "abc123", "asdf", "dummy", "fake", "foo", "qwerty",
    "sample", "test", "testing", "xxx",
))
FAKE_DOMAIN_LABELS = frozenset((
    "dummy", "example", "fake", "sample", "test",
    "testing",
))

# Hidden field names Typeform exports carry when the
# form was fed by a campaign link. Arbitrary hidden
# field names cannot be told apart from questions, so
# only attribution names and explicit hidden prefixes
# are recognised.
HIDDEN_FIELD_NAMES = frozenset((
    "fbclid", "gclid", "msclkid", "ref", "referrer",
    "utm_campaign", "utm_content", "utm_medium",
    "utm_source", "utm_term",
))

RATING_HEADER_WORDS = (
    "how likely", "how satisfied", "nps", "opinion",
    "rate ", "rating", "recommend", "satisfaction",
    "scale",
)
# Numeric answer columns with these header words are
# counts, not ratings, however small the values are.
NON_RATING_HEADER_WORDS = (
    "age", "count", "how many", "number of", "year",
)

TEST_ANSWER_WORDS = frozenset((
    "asdf", "dummy", "fake", "lorem ipsum", "sample",
    "test", "testing",
))

TIMESTAMP_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%d/%b/%y %I:%M %p",
    "%d/%b/%Y %I:%M %p",
    "%d/%b/%y %H:%M",
    "%d/%b/%Y %H:%M",
    "%d/%b/%y",
    "%d/%b/%Y",
    "%d %b %Y %H:%M",
    "%d %b %Y",
    "%b %d %Y %I:%M %p",
    "%b %d %Y %H:%M",
    "%b %d %Y",
    "%B %d %Y %I:%M %p",
    "%B %d %Y",
    "%d %B %Y",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d",
    "%d/%m/%Y %H:%M",
    "%m/%d/%Y %H:%M",
    "%d/%m/%Y",
    "%m/%d/%Y",
    "%d-%m-%Y",
    "%m-%d-%Y",
)

# Canonical meta field -> accepted header spellings.
# Headers are matched case-insensitively after
# underscores, hyphens, slashes, colons, parentheses
# and question marks are folded to spaces and repeated
# spaces collapsed, so "Start Date (UTC)",
# "start_date_utc" and "START DATE UTC" all match.
# The response token column is headed # in current
# exports; the bare "#" survives normalization.
FIELD_HEADERS = {
    "token": ("#", "response id", "response token",
              "token"),
    "start": ("start date utc", "start date",
              "started at", "start time", "date started",
              "start"),
    "submit": ("submit date utc", "submit date",
               "submitted at", "submission date",
               "date submitted", "completed at",
               "submit time", "submit"),
    "network": ("network id", "network"),
    "response_type": ("response type", "type"),
    "ending": ("ending", "ending screen"),
}

DATE_FIELDS = (
    ("start", "Start Date"),
    ("submit", "Submit Date"),
)


class Finding:
    """One audit finding for one response.

    response is the response token (or row number when
    the token is missing, or "file" for a whole-file
    finding); code is the check code, for example
    "speeder".
    """

    def __init__(self, response, code, severity,
                 message, line=None):
        self.response = response
        self.code = code
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"response": self.response, "code": self.code,
                "severity": self.severity,
                "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.code,
                                   self.response,
                                   self.message)


def parse_timestamp(text):
    """Parse a timestamp string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a
    trailing Z is handled) plus the date forms
    re-saved exports produce, such as Dec 24, 2026 and
    24/12/2026. Typeform writes Start Date and Submit
    Date in UTC, so a naive timestamp is read as UTC.
    Returns None for an empty string or a value that
    matches no known format, so callers can report it
    instead of crashing.
    """
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    candidate = text.replace(",", " ")
    candidate = " ".join(candidate.split())
    iso_candidate = text
    if iso_candidate.endswith(("Z", "z")):
        iso_candidate = iso_candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(iso_candidate)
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


def normalize_header(name):
    """Normalize a header cell for alias matching."""
    cleaned = name.strip().lower().lstrip("\ufeff")
    for char in "_-()/:.?":
        cleaned = cleaned.replace(char, " ")
    return " ".join(cleaned.split())


def email_is_valid(text):
    """Return True when an email value looks like an email.

    Stricter than a bare @ check: the domain needs a
    dot and a final label of at least two letters, and
    the local part cannot start or end with a dot or
    hold two dots in a row, so a@a and sara..kim at a
    real domain both fail.
    """
    if text is None:
        return False
    value = text.strip()
    if not EMAIL_PATTERN.match(value):
        return False
    local, _, domain = value.partition("@")
    if local.startswith(".") or local.endswith("."):
        return False
    if ".." in value:
        return False
    top_label = domain.rsplit(".", 1)[-1]
    return len(top_label) >= 2 and top_label.isalpha()


def normalize_email(text):
    """Normalize an email for duplicate comparison.

    Lowercases and drops a plus tag, so
    Sara+survey@Gmail.com and sara@gmail.com read as
    the same respondent submitting twice.
    """
    if text is None:
        return ""
    value = text.strip().lower()
    local, at, domain = value.partition("@")
    if not at:
        return value
    local = local.split("+", 1)[0]
    return "%s@%s" % (local, domain)


def classify_email(text):
    """Classify a valid email's quality problems.

    Returns a list of (code, message detail) pairs for
    disposable domains, role addresses, typo domains
    and fake-looking addresses. An address can carry
    more than one, for example info at a disposable
    domain. Invalid addresses return an empty list;
    the caller reports those separately.
    """
    problems = []
    if not email_is_valid(text):
        return problems
    value = text.strip().lower()
    local, _, domain = value.partition("@")
    bare_local = local.split("+", 1)[0]
    if domain in DISPOSABLE_DOMAINS:
        problems.append((
            "disposable-email",
            "email %r is at a disposable domain, so the "
            "address will stop working and the response "
            "cannot be followed up" % text.strip()))
    if bare_local in ROLE_LOCAL_PARTS:
        problems.append((
            "role-email",
            "email %r is a role address, not a person, "
            "so the response is probably a test or a "
            "shared inbox rather than a respondent"
            % text.strip()))
    if domain in TYPO_DOMAINS:
        problems.append((
            "typo-domain-email",
            "email %r looks like a typo for %s, so mail "
            "to it will bounce"
            % (text.strip(), TYPO_DOMAINS[domain])))
    domain_label = domain.split(".", 1)[0]
    if bare_local in FAKE_LOCAL_PARTS \
            or domain_label in FAKE_DOMAIN_LABELS \
            or (len(bare_local) == 1
                and len(domain_label) == 1):
        problems.append((
            "fake-email",
            "email %r looks made up, so the response is "
            "probably a test or a form filler beating a "
            "required field" % text.strip()))
    return problems


def is_hidden_field(header):
    """Return True when a header names a hidden field."""
    raw = header.strip().lower()
    if raw in HIDDEN_FIELD_NAMES:
        return True
    if raw.startswith(("utm_", "utm ", "hidden_",
                       "hidden ", "hf_")):
        return True
    return normalize_header(header).startswith("hidden ")


def is_score_column(header):
    """Return True when a header names a score variable."""
    normalized = normalize_header(header)
    return normalized == "score" \
        or normalized.startswith("score ") \
        or normalized.endswith(" score")


def parse_score(text):
    """Parse a score cell into a float, or None.

    A trailing percent sign is accepted, so 85 and 85%
    both read as 85. Returns None for blank or
    non-numeric values; the caller tells the two apart
    by looking at the raw cell.
    """
    if text is None:
        return None
    value = text.strip().rstrip("%").strip()
    if not value:
        return None
    try:
        return float(value.replace(",", ""))
    except ValueError:
        return None


def classify_response_type(text):
    """Classify a Response type value.

    Returns "partial", "completed" or "unknown". A
    blank or unrecognised value is unknown and the
    caller infers from the Submit Date instead of
    guessing here.
    """
    if text is None:
        return "unknown"
    cleaned = text.strip().lower()
    if "partial" in cleaned or "incomplete" in cleaned:
        return "partial"
    if "complete" in cleaned:
        return "completed"
    return "unknown"


def gibberish_reason(text):
    """Return why a text answer looks like gibberish, or None.

    Catches keyboard mashing (asdf, qwerty), one
    character repeated, a long word with no vowels, and
    the same word repeated over and over. Short real
    answers such as names and cities pass, because the
    checks need length before they fire.
    """
    if text is None:
        return None
    value = text.strip()
    lowered = value.lower()
    if len(value) < 4:
        return None
    for mash in ("asdf", "qwerty", "zxcv", "hjkl"):
        if mash in lowered.replace(" ", ""):
            return "keyboard mashing"
    if re.search(r"(.)\1{4,}", lowered):
        return "one character repeated"
    words = re.findall(r"[a-z]+", lowered)
    for word in words:
        if len(word) >= 7 \
                and not any(vowel in word
                            for vowel in "aeiou"):
            return "a long word with no vowels"
    if len(words) >= 3 and len(set(words)) == 1:
        return "the same word repeated"
    return None


def is_all_caps(text):
    """Return True when a text answer is shouted."""
    if text is None:
        return False
    letters = [char for char in text if char.isalpha()]
    if len(letters) < 12:
        return False
    upper = sum(1 for char in letters if char.isupper())
    return upper / len(letters) >= 0.9


def is_test_answer(text):
    """Return True when an answer is a bare test word."""
    if text is None:
        return False
    cleaned = " ".join(text.strip().lower().split())
    return cleaned in TEST_ANSWER_WORDS \
        or cleaned.startswith("lorem ipsum")


def default_opts():
    """Return the default audit options."""
    return {
        "min_seconds": DEFAULT_MIN_SECONDS,
        "max_examples": DEFAULT_MAX_EXAMPLES,
        "verbose": False,
    }


def parse_csv_text(text, as_of):
    """Parse CSV text and return (responses, findings)."""
    reader = csv.reader(io.StringIO(text))
    return _parse_reader(reader, "<text>", as_of)


def parse_csv(path, as_of):
    """Parse a Typeform responses CSV export.

    Returns (responses, findings). Rows with the wrong
    number of fields are reported and skipped, never a
    crash. A UTF-8 BOM header is handled. The path "-"
    reads from stdin. A file with no Start Date, no
    Submit Date and no Network ID column is rejected,
    because nothing in it ties it to a Typeform export;
    one or two of them missing is reported once for
    the whole file and the remaining checks still run.
    """
    if path == "-":
        reader = csv.reader(sys.stdin)
        return _parse_reader(reader, "stdin", as_of)
    try:
        handle = open(path, newline="",
                      encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    with handle:
        reader = csv.reader(handle)
        return _parse_reader(reader, path, as_of)


def _classify_columns(header, rows):
    """Infer the role of every column in the export.

    Meta columns match header aliases. Hidden fields
    and score variables match their names. Everything
    else is an answer column, and answer columns are
    further read as email, rating, multi-select choice
    or plain text columns from their headers and
    values, because question wording is form specific.
    """
    normalized = [normalize_header(name) for name in header]
    meta = {}
    claimed = set()
    for field, spellings in FIELD_HEADERS.items():
        for spelling in spellings:
            for index, name in enumerate(normalized):
                if name == spelling and index not in claimed:
                    meta[field] = index
                    claimed.add(index)
                    break
            if field in meta:
                break
    hidden = []
    score = []
    answers = []
    for index, name in enumerate(header):
        if index in claimed:
            continue
        if is_hidden_field(name):
            hidden.append(index)
        elif is_score_column(name):
            score.append(index)
        else:
            answers.append(index)

    def values(index):
        return [row[index].strip() for row in rows
                if row[index].strip()]

    email_columns = []
    for index in answers:
        if "email" in normalized[index] \
                or "e mail" in normalized[index]:
            email_columns.append(index)
            continue
        filled = values(index)
        if len(filled) >= 2:
            shaped = sum(1 for value in filled
                         if "@" in value)
            if shaped / len(filled) >= 0.5:
                email_columns.append(index)

    # Multi-select questions split into one column per
    # choice, sharing the question text before " - ".
    # A group only counts when its cells really are
    # mostly 1, 0 or blank, so a rating header that
    # happens to carry a dash is not misread.
    groups = defaultdict(list)
    for index in answers:
        if " - " in header[index]:
            prefix = header[index].split(" - ", 1)[0]
            groups[prefix.strip().lower()].append(index)
    multi_groups = []
    multi_columns = set()
    for prefix, indexes in sorted(groups.items()):
        if len(indexes) < 2:
            continue
        cells = [row[index].strip() for row in rows
                 for index in indexes if row[index].strip()]
        if not cells:
            continue
        binary = sum(1 for value in cells
                     if value in ("0", "1"))
        if binary / len(cells) >= 0.8:
            multi_groups.append((prefix, indexes))
            multi_columns.update(indexes)

    rating_columns = []
    for index in answers:
        if index in email_columns or index in multi_columns:
            continue
        lowered = header[index].strip().lower()
        hinted = any(word in lowered
                     for word in RATING_HEADER_WORDS)
        if any(word in lowered
               for word in NON_RATING_HEADER_WORDS) \
                and not hinted:
            continue
        filled = values(index)
        numbers = []
        for value in filled:
            try:
                numbers.append(float(value))
            except ValueError:
                numbers = None
                break
        if numbers is None or not numbers:
            continue
        whole = all(number == int(number)
                    for number in numbers)
        small = all(0 <= number <= 10 for number in numbers)
        # A column holding only 0 and 1 is a Yes/No
        # question, not a rating scale, unless the
        # header says rating outright.
        binary_only = set(numbers) <= {0.0, 1.0}
        if whole and small and (hinted or not binary_only) \
                and len(numbers) >= 3:
            rating_columns.append(index)

    fill = {}
    for index in range(len(header)):
        filled = sum(1 for row in rows if row[index].strip())
        fill[index] = (filled, len(rows))
    return {
        "header": header,
        "meta": meta,
        "hidden_columns": hidden,
        "score_columns": score,
        "answer_columns": answers,
        "email_columns": email_columns,
        "rating_columns": rating_columns,
        "multi_groups": multi_groups,
        "multi_columns": sorted(multi_columns),
        "fill": fill,
    }


def _parse_reader(reader, source, as_of):
    """Parse rows from a csv reader into responses and findings."""
    findings = []
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("%s is empty, no header row found"
                         % source)
    except csv.Error as exc:
        raise ValueError("%s is not a readable CSV file: %s"
                         % (source, exc))
    header = [name.strip() for name in header]
    normalized = [normalize_header(name) for name in header]
    present = {}
    for field, spellings in FIELD_HEADERS.items():
        present[field] = any(name in spellings
                             for name in normalized)
    if not (present["start"] or present["submit"]
            or present["network"]):
        raise ValueError(
            "%s has no Start Date column (aliases tried: "
            "%s), no Submit Date column (aliases tried: "
            "%s) and no Network ID column (aliases tried: "
            "%s), so it does not look like a Typeform "
            "responses export (header is: %s)"
            % (source,
               ", ".join(FIELD_HEADERS["start"]),
               ", ".join(FIELD_HEADERS["submit"]),
               ", ".join(FIELD_HEADERS["network"]),
               ", ".join(header)))
    missing_labels = {
        "start": ("missing-start-column", "Start Date"),
        "submit": ("missing-submit-column", "Submit Date"),
        "network": ("missing-network-column", "Network ID"),
    }
    for field in ("start", "submit", "network"):
        if not present[field]:
            code, label = missing_labels[field]
            findings.append(Finding(
                "file", code, "warning",
                "the export has no %s column (aliases "
                "tried: %s), so the checks that need it "
                "are switched off for this file"
                % (label, ", ".join(FIELD_HEADERS[field]))))

    raw_rows = []
    for line_number, row in enumerate(reader, start=2):
        if not row or all(not value.strip() for value in row):
            continue
        if len(row) != len(header):
            findings.append(Finding(
                "row %d" % line_number, "malformed-row",
                "error",
                "row has %d fields but the header has %d, "
                "so the row was skipped"
                % (len(row), len(header)),
                line=line_number))
            continue
        raw_rows.append((line_number, row))

    meta = _classify_columns(
        header, [row for _, row in raw_rows])
    columns = meta["meta"]

    def cell(row, field):
        index = columns.get(field)
        if index is None:
            return ""
        return row[index].strip()

    responses = []
    seen_tokens = set()
    for line_number, row in raw_rows:
        token = cell(row, "token")
        response_id = token or "row %d" % line_number
        if "token" in columns and not token:
            findings.append(Finding(
                response_id, "missing-response-id",
                "warning",
                "row has no response token, so the "
                "response is reported by its row number",
                line=line_number))
        elif token:
            if token in seen_tokens:
                findings.append(Finding(
                    response_id, "duplicate-response-id",
                    "error",
                    "response token appears more than once "
                    "in the export, so merged exports "
                    "duplicated the response",
                    line=line_number))
            else:
                seen_tokens.add(token)

        record = {
            "response": response_id,
            "token": token,
            "line": line_number,
            "network": cell(row, "network"),
            "response_type_raw": cell(row, "response_type"),
            "ending": cell(row, "ending"),
            "answers": {header[index]: row[index].strip()
                        for index in meta["answer_columns"]},
            "hidden": {header[index]: row[index].strip()
                       for index in meta["hidden_columns"]},
            "scores": {header[index]: row[index].strip()
                       for index in meta["score_columns"]},
            "start": None,
            "submit": None,
            "start_raw": cell(row, "start"),
            "submit_raw": cell(row, "submit"),
            "meta": meta,
        }
        for field, label in DATE_FIELDS:
            if field not in columns:
                continue
            raw = cell(row, field)
            if not raw:
                continue
            parsed = parse_timestamp(raw)
            if parsed is None:
                findings.append(Finding(
                    response_id, "invalid-date", "error",
                    "%s %r is not a readable date"
                    % (label, raw), line=line_number))
            else:
                record[field] = parsed
                # Judged by calendar day, so a response
                # submitted later on the audit date is
                # not from the future.
                if parsed.date() > as_of.date():
                    findings.append(Finding(
                        response_id, "future-date", "error",
                        "%s %s is after the as-of date %s"
                        % (label,
                           parsed.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d")),
                        line=line_number))
        duration = None
        if record["start"] is not None \
                and record["submit"] is not None:
            duration = (record["submit"]
                        - record["start"]).total_seconds()
        record["duration_seconds"] = duration
        answered = sum(1 for value in record["answers"].values()
                       if value)
        record["answered"] = answered
        record["answer_total"] = len(record["answers"])
        record["type_class"] = classify_response_type(
            record["response_type_raw"])
        record["is_partial"] = (
            record["type_class"] == "partial"
            or (record["type_class"] == "unknown"
                and not record["submit_raw"]
                and bool(record["start_raw"])))
        responses.append(record)
    return responses, findings


def audit(responses, as_of, opts=None):
    """Audit parsed responses and return findings."""
    if opts is None:
        opts = default_opts()
    min_seconds = opts["min_seconds"]
    findings = []
    if not responses:
        return findings
    meta = responses[0]["meta"]
    header = meta["header"]
    columns = meta["meta"]
    total = len(responses)

    def add(record, code, severity, message):
        findings.append(Finding(record["response"], code,
                                severity, message,
                                line=record["line"]))

    def fill_share(index):
        filled, rows = meta["fill"][index]
        return filled / rows if rows else 0.0

    email_names = [header[index]
                   for index in meta["email_columns"]]
    rating_names = [header[index]
                    for index in meta["rating_columns"]]
    multi_names = {header[index]
                   for index in meta["multi_columns"]}
    required_names = []
    for index in meta["answer_columns"]:
        name = header[index]
        if name in email_names or name in multi_names:
            continue
        filled, _ = meta["fill"][index]
        if filled >= 4 \
                and fill_share(index) >= REQUIRED_FILL_SHARE:
            required_names.append(name)
    email_required = [name for name in email_names
                      if meta["fill"][header.index(name)][0] >= 4
                      and fill_share(header.index(name))
                      >= REQUIRED_FILL_SHARE]
    ending_required = False
    if "ending" in columns:
        filled, _ = meta["fill"][columns["ending"]]
        ending_required = filled >= 4 and \
            fill_share(columns["ending"]) >= REQUIRED_FILL_SHARE

    durations = sorted(
        record["duration_seconds"] for record in responses
        if record["duration_seconds"] is not None
        and record["duration_seconds"] >= 0)
    median_duration = (statistics.median(durations)
                       if len(durations) >= 5 else None)

    for record in responses:
        start = record["start"]
        submit = record["submit"]
        duration = record["duration_seconds"]
        answer_total = record["answer_total"]
        blank_share = 1.0
        if answer_total:
            blank_share = 1.0 - record["answered"] / answer_total
        mostly_blank = answer_total >= 3 \
            and blank_share >= 1.0 - MOSTLY_BLANK_SHARE
        all_blank = answer_total > 0 and record["answered"] == 0

        # Meta contradictions.
        if "network" in columns and not record["network"]:
            add(record, "missing-network-id", "warning",
                "response has no Network ID, so it cannot "
                "be checked against duplicate submissions "
                "from the same network")
        if "start" in columns and not record["start_raw"] \
                and record["submit_raw"]:
            add(record, "missing-start-date", "warning",
                "response has a Submit Date but no Start "
                "Date, so its completion time cannot be "
                "judged")
        if record["type_class"] == "completed" \
                and "submit" in columns \
                and not record["submit_raw"]:
            add(record, "completed-no-submit", "error",
                "response is marked Completed but has no "
                "Submit Date, so completion reports and "
                "date reports disagree about it")
        if start is not None and submit is not None \
                and submit < start:
            add(record, "submit-before-start", "error",
                "Submit Date %s is before the Start Date "
                "%s, so the response finished before it "
                "began"
                % (submit.strftime("%Y-%m-%d %H:%M:%S"),
                   start.strftime("%Y-%m-%d %H:%M:%S")))

        # Speed and duration outliers. A negative
        # duration already drew submit-before-start and
        # is never also a speeder.
        if duration is not None and 0 <= duration < min_seconds:
            add(record, "speeder", "warning",
                "response was submitted %d seconds after "
                "it started, under the %d second minimum, "
                "faster than the questions can be read"
                % (int(duration), min_seconds))
        elif duration is not None and duration >= 0 \
                and median_duration is not None \
                and median_duration >= OUTLIER_MIN_MEDIAN_SECONDS:
            if duration < median_duration / 4:
                add(record, "fast-duration-outlier", "warning",
                    "response took %d seconds against a "
                    "file median of %d seconds, under a "
                    "quarter of the typical time"
                    % (int(duration), int(median_duration)))
            elif duration > max(median_duration * 8,
                                LONG_DURATION_MIN_SECONDS):
                add(record, "long-duration-outlier", "warning",
                    "response took %d seconds against a "
                    "file median of %d seconds, so the "
                    "form was probably left open and the "
                    "duration means nothing"
                    % (int(duration), int(median_duration)))

        # Partial and blank responses.
        if record["type_class"] == "partial":
            add(record, "partial-response", "warning",
                "response is marked Partial, so it mixes "
                "into completion and conversion rates "
                "unless partials are filtered out")
        elif record["is_partial"]:
            add(record, "partial-response", "warning",
                "response started but never submitted, so "
                "it is a partial response mixing into "
                "the results")
        if all_blank:
            add(record, "blank-response", "error",
                "response answers none of the %d answer "
                "columns, so it carries no information "
                "and only inflates the response count"
                % answer_total)
        elif mostly_blank:
            add(record, "mostly-blank-response", "warning",
                "response answers only %d of %d answer "
                "columns, so most of it is blank"
                % (record["answered"], answer_total))

        # Missing answers where almost everyone else
        # answered. Partial and mostly blank responses
        # are already flagged whole, so they are not
        # flagged again column by column.
        if not record["is_partial"] and not mostly_blank \
                and not all_blank:
            missing = [name for name in required_names
                       if not record["answers"].get(name)]
            if missing:
                add(record, "missing-required-answer",
                    "warning",
                    "response leaves %s blank, a question "
                    "at least %d%% of respondents "
                    "answered, so the answer was probably "
                    "required or skipped by a logic jump"
                    % (", ".join(repr(name)
                                 for name in missing),
                       int(REQUIRED_FILL_SHARE * 100)))
            for name in email_required:
                if not record["answers"].get(name):
                    add(record, "missing-email", "warning",
                        "response leaves %r blank, an email "
                        "question at least %d%% of "
                        "respondents answered, so this "
                        "respondent cannot be contacted"
                        % (name,
                           int(REQUIRED_FILL_SHARE * 100)))
            if ending_required and not record["ending"]:
                add(record, "missing-ending", "warning",
                    "completed response has no Ending, "
                    "although at least %d%% of responses "
                    "carry one, so ending based reporting "
                    "misses it"
                    % int(REQUIRED_FILL_SHARE * 100))

        # Email quality, per email column.
        for name in email_names:
            value = record["answers"].get(name, "")
            if not value:
                continue
            if not email_is_valid(value):
                add(record, "invalid-email", "error",
                    "email %r in %r does not look like an "
                    "email address, so it cannot be "
                    "mailed or matched to a customer"
                    % (value, name))
                continue
            for code, detail in classify_email(value):
                add(record, code, "warning", detail)

        # Straight lining across rating questions.
        if len(rating_names) >= 4:
            ratings = [record["answers"].get(name, "")
                       for name in rating_names]
            ratings = [value for value in ratings if value]
            if len(ratings) >= 4:
                top_value, top_count = Counter(
                    ratings).most_common(1)[0]
                if top_count == len(ratings) or (
                        len(ratings) >= 5
                        and top_count / len(ratings) >= 0.8):
                    add(record, "straight-lining", "warning",
                        "response gives %r to %d of %d "
                        "rating questions, the straight "
                        "lining pattern of someone clicking "
                        "through without reading"
                        % (top_value, top_count,
                           len(ratings)))

        # Text answer quality. Email, rating and
        # multi-select columns are not prose, and
        # numeric answers are not judged as text.
        gibberish = []
        shouting = []
        test_answers = []
        for name, value in record["answers"].items():
            if not value or name in email_names \
                    or name in rating_names \
                    or name in multi_names:
                continue
            try:
                float(value)
                continue
            except ValueError:
                pass
            if is_test_answer(value):
                test_answers.append(name)
                continue
            reason = gibberish_reason(value)
            if reason:
                gibberish.append("%r (%s)" % (name, reason))
            if is_all_caps(value):
                shouting.append(name)
        if test_answers:
            add(record, "test-response", "warning",
                "response answers %s with a bare test "
                "word, so it is probably the form owner "
                "checking the form"
                % ", ".join(repr(name)
                            for name in test_answers))
        if gibberish:
            add(record, "gibberish-text", "warning",
                "text answer in %s looks like gibberish, "
                "so the response was probably filled to "
                "beat a required field"
                % ", ".join(gibberish))
        if shouting:
            add(record, "all-caps-text", "warning",
                "text answer in %s is written in all "
                "caps, worth a look before it is quoted "
                "or mailed back"
                % ", ".join(repr(name) for name in shouting))

        # Multi-select choice columns hold 1 or 0.
        for prefix, indexes in meta["multi_groups"]:
            names = [header[index] for index in indexes]
            values = [record["answers"].get(name, "")
                      for name in names]
            odd = [value for value in values
                   if value and value not in ("0", "1")]
            if odd:
                add(record, "invalid-choice-value", "warning",
                    "multi-select question %r holds %r "
                    "instead of 1 or 0, so choice counts "
                    "for it will be wrong"
                    % (prefix, odd[0]))
            elif not record["is_partial"] \
                    and not mostly_blank and not all_blank \
                    and not any(value == "1"
                                for value in values):
                selectors = sum(
                    1 for other in responses
                    if any(other["answers"].get(name) == "1"
                           for name in names))
                if total and selectors / total >= 0.5:
                    add(record, "no-choice-selected",
                        "warning",
                        "response selects none of the "
                        "choices for %r, although at least "
                        "half of respondents selected one"
                        % prefix)

        # Score variables.
        for name, raw in record["scores"].items():
            if not raw:
                continue
            score = parse_score(raw)
            if score is None:
                add(record, "score-not-numeric", "warning",
                    "score %r in %r is not a number, so "
                    "score averages and pass rates will "
                    "skip or choke on it" % (raw, name))
            elif score < 0:
                add(record, "score-out-of-range", "error",
                    "score %s in %r is negative, outside "
                    "any score range" % (raw, name))
            elif score > 100:
                add(record, "score-over-100", "warning",
                    "score %s in %r is over 100, so either "
                    "it is a points total rather than a "
                    "percentage or the scoring logic "
                    "double counted" % (raw, name))
            if record["is_partial"] or all_blank:
                add(record, "score-on-partial", "warning",
                    "score %r is recorded on a partial or "
                    "blank response, so it should not "
                    "count toward score reporting" % raw)

    # Duplicate Network ID clusters. The first response
    # on a network is the original; later ones are
    # flagged against it. A shared office network can
    # explain a pair, so this warns rather than errors.
    first_by_network = {}
    for record in responses:
        network = record["network"]
        if not network:
            continue
        original = first_by_network.get(network)
        if original is None:
            first_by_network[network] = record
        else:
            add(record, "duplicate-network-id", "warning",
                "Network ID %r already submitted as %s, "
                "so the same network sent more than one "
                "response" % (network, original["response"]))

    # The same email submitting twice, plus tags and
    # case folded away.
    first_by_email = {}
    for record in responses:
        for name in email_names:
            value = record["answers"].get(name, "")
            if not value or not email_is_valid(value):
                continue
            key = normalize_email(value)
            original = first_by_email.get(key)
            if original is None:
                first_by_email[key] = record
            elif original is not record:
                add(record, "duplicate-email", "warning",
                    "email %r already submitted as %s, so "
                    "the same respondent is counted twice"
                    % (value, original["response"]))
            break

    # Identical answer sets. Blank and mostly blank
    # responses are excluded, because empty rows all
    # match each other and are already flagged.
    first_by_answers = {}
    for record in responses:
        if record["answer_total"] < 3:
            continue
        answered_share = (record["answered"]
                          / record["answer_total"])
        if answered_share < 1.0 - MOSTLY_BLANK_SHARE:
            continue
        key = tuple(record["answers"][header[index]]
                    for index in meta["answer_columns"])
        original = first_by_answers.get(key)
        if original is None:
            first_by_answers[key] = record
        else:
            add(record, "duplicate-answers", "warning",
                "every answer matches %s exactly, so the "
                "response was probably submitted or "
                "exported twice" % original["response"])

    # Hidden field gaps, judged per column for the
    # whole file rather than row by row.
    for index in meta["hidden_columns"]:
        filled, rows = meta["fill"][index]
        if rows >= 5 and filled / rows <= 1.0 - HIDDEN_GAP_SHARE:
            findings.append(Finding(
                "file", "hidden-field-gap", "warning",
                "hidden field %r is blank on %d of %d "
                "responses, so attribution reporting "
                "misses that slice of the file"
                % (header[index], rows - filled, rows)))

    # Bot bursts: many submissions inside a minute.
    submits = sorted(
        record["submit"] for record in responses
        if record["submit"] is not None)
    index = 0
    while index < len(submits):
        end = index
        while end + 1 < len(submits) and (
                submits[end + 1] - submits[index]
                ).total_seconds() <= BURST_WINDOW_SECONDS:
            end += 1
        count = end - index + 1
        if count >= BURST_MIN_SUBMITS:
            findings.append(Finding(
                "file", "bot-burst", "warning",
                "%d responses were submitted within %d "
                "seconds starting %s UTC, the clustered "
                "pattern of a bot run or a form shared "
                "to a room at once"
                % (count, BURST_WINDOW_SECONDS,
                   submits[index].strftime(
                       "%Y-%m-%d %H:%M:%S"))))
            index = end + 1
        else:
            index += 1
    return findings


def risk_level(score):
    """Return the risk level for a per-response risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def summarize(responses, findings, as_of, opts=None):
    """Return the summary counts for responses and findings."""
    if opts is None:
        opts = default_opts()
    errors = [item for item in findings
              if item.severity == "error"]
    warnings = [item for item in findings
                if item.severity == "warning"]
    by_line = defaultdict(lambda: [0, 0])
    for item in findings:
        if item.line is None:
            continue
        if item.severity == "error":
            by_line[item.line][0] += 1
        else:
            by_line[item.line][1] += 1

    meta = responses[0]["meta"] if responses else {
        "header": [], "meta": {}, "hidden_columns": [],
        "score_columns": [], "answer_columns": [],
        "email_columns": [], "rating_columns": [],
        "multi_groups": [], "multi_columns": [],
        "fill": {},
    }
    header = meta["header"]
    email_names = [header[index]
                   for index in meta["email_columns"]]

    per_response = []
    for record in responses:
        record_errors, record_warnings = by_line[record["line"]]
        score = 10 * record_errors + 3 * record_warnings
        email = ""
        for name in email_names:
            if record["answers"].get(name):
                email = record["answers"][name]
                break
        duration = record["duration_seconds"]
        per_response.append({
            "response": record["response"],
            "email": email or "-",
            "status": ("Partial" if record["is_partial"]
                       else "Completed"),
            "duration_seconds": (
                int(duration) if duration is not None
                and duration >= 0 else None),
            "answered": record["answered"],
            "answer_total": record["answer_total"],
            "errors": record_errors,
            "warnings": record_warnings,
            "score": score,
            "risk": risk_level(score),
        })
    per_response.sort(key=lambda entry: (-entry["score"],
                                         entry["response"]))

    partials = sum(1 for record in responses
                   if record["is_partial"])
    durations = [record["duration_seconds"]
                 for record in responses
                 if record["duration_seconds"] is not None
                 and record["duration_seconds"] >= 0]
    median_duration = (statistics.median(durations)
                       if durations else None)
    if median_duration is not None \
            and float(median_duration).is_integer():
        median_duration = int(median_duration)

    def count_table(values):
        counter = Counter(values)
        return dict(sorted(counter.items(),
                           key=lambda item: (-item[1],
                                             item[0])))

    by_type = {}
    if "response_type" in meta["meta"]:
        by_type = count_table(
            record["response_type_raw"] or "(blank)"
            for record in responses)
    by_ending = {}
    if "ending" in meta["meta"]:
        by_ending = count_table(
            record["ending"] or "(no ending)"
            for record in responses)
    by_source = {}
    for index in meta["hidden_columns"]:
        if header[index].strip().lower() == "utm_source":
            by_source = count_table(
                record["hidden"].get(header[index])
                or "(no utm_source)"
                for record in responses)
            break

    blank_rates = []
    for index in meta["answer_columns"]:
        filled, rows = meta["fill"][index]
        blank_rates.append({
            "question": header[index],
            "answered": filled,
            "blank": rows - filled,
            "blank_percent": (
                round(100 * (rows - filled) / rows)
                if rows else 0),
        })
    blank_rates.sort(key=lambda entry: (
        -entry["blank_percent"], entry["question"]))

    codes = Counter(item.code for item in findings)
    denom = max(len(responses), 1)
    health = max(
        0, 100 - (100 * len(errors)
                  + 20 * len(warnings)) // denom)
    return {
        "responses": len(responses),
        "findings": len(findings),
        "errors": len(errors),
        "warnings": len(warnings),
        "health_score": health,
        "completed_responses": len(responses) - partials,
        "partial_responses": partials,
        "median_duration_seconds": median_duration,
        "speeders": codes.get("speeder", 0),
        "duplicate_network_ids": codes.get(
            "duplicate-network-id", 0),
        "duplicate_emails": codes.get("duplicate-email", 0),
        "answer_columns": len(meta["answer_columns"]),
        "email_columns": email_names,
        "hidden_columns": [header[index] for index
                           in meta["hidden_columns"]],
        "score_columns": [header[index] for index
                          in meta["score_columns"]],
        "by_response_type": by_type,
        "by_ending": by_ending,
        "by_utm_source": by_source,
        "blank_rates": blank_rates,
        "findings_by_code": dict(sorted(
            codes.items(),
            key=lambda item: (-item[1], item[0]))),
        "per_response": per_response,
    }


def render_text(summary, findings, opts, as_of):
    """Render the text report."""
    lines = []
    lines.append("typeform-response-doctor %s" % VERSION)
    lines.append("Responses: %d  Completed: %d  Partial: %d"
                 % (summary["responses"],
                    summary["completed_responses"],
                    summary["partial_responses"]))
    lines.append(
        "Audit date: %s  Speeder minimum: %d seconds"
        % (as_of.strftime("%Y-%m-%d %H:%M"),
           opts["min_seconds"]))
    lines.append("Health score: %d/100"
                 % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"],
                    summary["warnings"]))
    lines.append("Speeders: %d  Duplicate Network IDs: %d  "
                 "Duplicate emails: %d"
                 % (summary["speeders"],
                    summary["duplicate_network_ids"],
                    summary["duplicate_emails"]))
    median_duration = summary["median_duration_seconds"]
    lines.append("Median completion time: %s"
                 % ("%s seconds" % median_duration
                    if median_duration is not None
                    else "n/a"))
    lines.append("Answer columns: %d  Email columns: %s  "
                 "Hidden fields: %s  Score columns: %s"
                 % (summary["answer_columns"],
                    ", ".join(summary["email_columns"])
                    or "none",
                    ", ".join(summary["hidden_columns"])
                    or "none",
                    ", ".join(summary["score_columns"])
                    or "none"))
    if summary["by_response_type"]:
        lines.append("")
        lines.append("By response type:")
        for name, count in summary["by_response_type"].items():
            lines.append("  %s: %d" % (name, count))
    if summary["by_ending"]:
        lines.append("By ending:")
        for name, count in summary["by_ending"].items():
            lines.append("  %s: %d" % (name, count))
    if summary["by_utm_source"]:
        lines.append("By utm_source:")
        for name, count in summary["by_utm_source"].items():
            lines.append("  %s: %d" % (name, count))
    if summary["blank_rates"]:
        lines.append("")
        lines.append("Blank answers per question "
                     "(most blank first):")
        for entry in summary["blank_rates"][:10]:
            lines.append("  %s: %d of %d blank (%d%%)"
                         % (entry["question"][:48],
                            entry["blank"],
                            entry["answered"] + entry["blank"],
                            entry["blank_percent"]))
    lines.append("")
    lines.append("Per-response health table "
                 "(riskiest first):")
    lines.append("%-12s %-26s %-9s %8s %9s %6s %8s %5s %-6s"
                 % ("response", "email", "status",
                    "seconds", "answered", "errors",
                    "warnings", "score", "risk"))
    for entry in summary["per_response"]:
        seconds = entry["duration_seconds"]
        lines.append(
            "%-12s %-26s %-9s %8s %9s %6d %8d %5d %-6s"
            % (entry["response"][:12], entry["email"][:26],
               entry["status"],
               seconds if seconds is not None else "-",
               "%d/%d" % (entry["answered"],
                          entry["answer_total"]),
               entry["errors"], entry["warnings"],
               entry["score"], entry["risk"]))
    if findings:
        lines.append("")
        lines.append("Findings by code:")
        for code, count in \
                summary["findings_by_code"].items():
            lines.append("  %s x%d" % (code, count))
        lines.append("")
        lines.append("Findings:")
        grouped = defaultdict(list)
        for item in findings:
            grouped[(item.severity, item.code)].append(item)
        for (severity, code), group in sorted(
                grouped.items(),
                key=lambda kv: (
                    0 if kv[0][0] == "error" else 1,
                    -len(kv[1]), kv[0][1])):
            lines.append("[%s] %s x%d"
                         % (severity.upper(), code,
                            len(group)))
            if opts["verbose"]:
                shown = group
            else:
                shown = group[:opts["max_examples"]]
            for item in shown:
                lines.append("  %s: %s"
                             % (item.response, item.message))
            if len(group) > len(shown):
                lines.append(
                    "  ... and %d more (use --verbose)"
                    % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. This export is clean.")
    return "\n".join(lines) + "\n"


def render_json(summary, findings, as_of):
    """Render the JSON report."""
    report = {
        "tool": "typeform-response-doctor",
        "version": VERSION,
        "as_of": as_of.strftime("%Y-%m-%dT%H:%M:%S"),
        "summary": summary,
        "findings": [item.as_dict() for item in findings],
    }
    return json.dumps(report, indent=2) + "\n"


def render_csv(findings):
    """Render findings as CSV, one finding per row."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["response", "code", "severity",
                     "message"])
    for item in findings:
        writer.writerow([item.response, item.code,
                         item.severity, item.message])
    return buffer.getvalue()


def parse_as_of(text):
    """Parse an --as-of date into an aware datetime, or None."""
    if text is None:
        return datetime.now(timezone.utc)
    return parse_timestamp(text)


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="typeform-response-doctor",
        description="Audit a Typeform responses CSV "
                    "export for duplicate, speeder, "
                    "partial and fake responses, email "
                    "quality problems, hidden field "
                    "gaps, and score contradictions.")
    parser.add_argument("csv_file",
                        help="Typeform responses CSV to "
                        "audit, or - to read from stdin")
    parser.add_argument(
        "--min-seconds", type=int,
        default=DEFAULT_MIN_SECONDS,
        help="a response submitted in under this many "
        "seconds is a speeder (default: 10)")
    parser.add_argument(
        "--as-of", default=None,
        help="date to compare Start Date and Submit "
        "Date against, for example 2026-12-24 "
        "(default: now)")
    parser.add_argument(
        "--format", choices=["text", "json", "csv"],
        default=None,
        help="report format; csv is one finding per "
        "row (default: text)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument(
        "--strict", action="store_true",
        help="also exit 1 on warnings")
    parser.add_argument(
        "--fail-on", choices=["error", "warning",
                              "never"],
        default="error",
        help="severity that makes the run exit 1 "
        "(default: error; never is report only)")
    parser.add_argument(
        "--verbose", action="store_true",
        help="show every finding, not just examples")
    parser.add_argument(
        "--max-examples", type=int,
        default=DEFAULT_MAX_EXAMPLES,
        help="findings shown per code in the text "
        "report (default: 5)")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--version", action="version",
                        version="typeform-response-doctor "
                        + VERSION)
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    for name, value in (
            ("--min-seconds", args.min_seconds),
            ("--max-examples", args.max_examples)):
        if value < 0:
            print("error: %s must be at least 0" % name,
                  file=sys.stderr)
            return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    opts = default_opts()
    opts.update({
        "min_seconds": args.min_seconds,
        "max_examples": args.max_examples,
        "verbose": args.verbose,
    })
    try:
        responses, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(responses, as_of, opts))
    summary = summarize(responses, findings, as_of, opts)
    report_format = args.format or "text"
    if args.json:
        report_format = "json"
    if report_format == "json":
        report = render_json(summary, findings, as_of)
    elif report_format == "csv":
        report = render_csv(findings)
    else:
        report = render_text(summary, findings, opts,
                             as_of)
    if args.out is not None:
        try:
            with open(args.out, "w",
                      encoding="utf-8") as handle:
                handle.write(report)
        except OSError as exc:
            print("error: cannot write %s: %s"
                  % (args.out, exc), file=sys.stderr)
            return 2
    else:
        sys.stdout.write(report)
    fail_on = args.fail_on
    if args.strict:
        fail_on = "warning"
    elif args.check:
        fail_on = "error"
    if fail_on == "never":
        return 0
    if summary["errors"]:
        return 1
    if fail_on == "warning" and summary["warnings"]:
        return 1
    return 0


def main_entry():
    """Console script entry point."""
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
