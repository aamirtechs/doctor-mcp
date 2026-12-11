"""Zendesk ticket fields audit CLI.

Reads a Zendesk ticket fields CSV export (one row per
field: field id, field title, field type, active flag,
required to solve flag, required to submit flag, visible
to end users flag, description, options, option count,
tickets with a value, total tickets sampled, created
date, last used date, forms using it, and an optional
sample values column) and audits it for the field rot
that quietly breaks support data: fields filled on under
5 percent of sampled tickets, fields with no description,
dropdown fields with overlapping or duplicate option
labels or tags, fields required to solve on forms where
the field never appears, fields on no ticket form at
all, text fields carrying category data that should be
a dropdown, duplicate field titles ignoring case and
separators, and forms carrying more than 2
required-to-solve fields, plus bad data such as
malformed rows, invalid dates and counts, and duplicate
field ids.

Zendesk says more than 80,000 companies use it, and
BuiltWith counts 284,793 live websites running Zendesk,
so the audience is large. Adding a ticket field takes
seconds and nobody removes one, so fields accumulate:
audit guides say to review them once a year, deactivate
anything filled on under about 5 percent of tickets,
keep to 10 to 15 well-chosen fields rather than 30
mediocre ones, and keep required-to-solve fields to 2,
because beyond that agents pick whatever is first in
the list and data quality falls. Zendesk has no field
usage report, so the documented method is a manual
ticket export followed by counting fill rates by hand,
and config hygiene lives in paid tools, so no free
offline CLI audits a fields export for dead, duplicate,
misconfigured, and over-required fields.

Options format: the options column holds
semicolon-separated entries, for example
"Billing;Technical;Refund". An entry may carry a tag
after a colon, for example "Sales:sales", where the part
before the colon is the label the agent sees and the
part after it is the tag stored on the ticket. Option
labels and tags are compared case-insensitively.

Forms format: the forms column holds semicolon-separated
ticket form names, for example
"Default ticket form;Billing form". A field with an
empty forms column appears on no ticket form.

Sample values format: the optional sample_values column
holds semicolon-separated distinct values seen on
tickets, for example "Email;Phone;Chat". It powers the
text-field category check only; without it that check
is skipped.

Each problem is a finding with a field id (or row number
when the id is missing), a check name, a severity (error
or warning), and a message. Errors are dead, duplicated,
misconfigured, or badly recorded fields; warnings are
patterns worth investigating. --check exits 1 when any
error is found, and --strict also fails on warnings.

A bad row is reported as a finding and the row is still
audited on the fields that did parse, so one bad row
never crashes the run. Inactive fields (active flag
false) skip the low-fill, no-forms, and
required-not-on-form checks, because they are switched
off on purpose.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 zendesk_field_doctor.py examples/sample.csv
    python3 zendesk_field_doctor.py fields.csv --json --check
    python3 zendesk_field_doctor.py fields.csv --as-of 2026-12-04 --min-fill 5
    cat fields.csv | python3 zendesk_field_doctor.py -
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_MIN_FILL = 5.0
DEFAULT_MAX_REQUIRED = 2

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

# Zendesk ticket field types. Dropdown, multiselect, and
# tagger are the option-carrying types; the rest carry no
# options.
FIELD_TYPES = (
    "text",
    "textarea",
    "checkbox",
    "date",
    "integer",
    "decimal",
    "dropdown",
    "multiselect",
    "regexp",
    "tagger",
)

OPTION_TYPES = ("dropdown", "multiselect", "tagger")

# A text field counts as carrying category data when its
# sample values hold this many distinct short values. One
# value is a constant, not a category, and more than ten
# is an open-ended set, not a dropdown.
CATEGORY_MIN_VALUES = 2
CATEGORY_MAX_VALUES = 10
CATEGORY_MAX_VALUE_LENGTH = 40

TRUE_VALUES = ("true", "yes", "1", "active")
FALSE_VALUES = ("false", "no", "0", "inactive")


class Finding:
    """One audit finding for one field.

    field is the field id (or row number when the id is
    missing, or a form name for form-level findings);
    check is the check name, for example "low-fill".
    """

    def __init__(self, field, check, severity, message,
                 line=None):
        self.field = field
        self.check = check
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"field": self.field, "check": self.check,
                "severity": self.severity,
                "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.check, self.field,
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


def parse_options(text):
    """Parse an options field into a list of (label, tag).

    Entries are semicolon-separated. An entry may carry a
    tag after a colon, for example "Sales:sales": the part
    before the first colon is the label, the part after it
    is the tag. An entry with no colon has no tag.
    """
    options = []
    for entry in parse_semicolon_list(text):
        if ":" in entry:
            label, tag = entry.split(":", 1)
            label = label.strip()
            tag = tag.strip()
            options.append((label, tag if tag else None))
        else:
            options.append((entry, None))
    return options


def normalize_text(text):
    """Normalize a title or label for comparison.

    Lowercases, replaces every run of non-alphanumeric
    characters with a single space, and strips the ends,
    so "Order number", "ORDER NUMBER", and "Order-Number"
    all normalize to "order number".
    """
    lowered = text.lower()
    cleaned = []
    previous_was_space = True
    for char in lowered:
        if char.isalnum():
            cleaned.append(char)
            previous_was_space = False
        elif not previous_was_space:
            cleaned.append(" ")
            previous_was_space = True
    return "".join(cleaned).strip()


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def fill_rate(field):
    """Return the fill rate percent for a field, or None.

    The fill rate is tickets with a value divided by total
    tickets sampled, times 100. It is None (unknown) when
    either count is missing, when the total sampled is
    zero, or when more tickets carry a value than were
    sampled, which is bad data covered by its own error.
    """
    with_value = field["tickets_with_value"]
    total = field["total_tickets_sampled"]
    if with_value is None or total is None or total == 0:
        return None
    if with_value > total:
        return None
    return with_value * 100.0 / total


def is_low_fill(field, min_fill):
    """Return True when a field is filled below the minimum.

    True when the fill rate is known and strictly below
    --min-fill. A fill rate exactly at the minimum passes.
    Inactive fields never count as low fill.
    """
    if not field["active"]:
        return False
    rate = fill_rate(field)
    if rate is None:
        return False
    return rate < min_fill


def parse_csv_text(text, as_of):
    """Parse CSV text and return (fields, findings)."""
    import io
    reader = csv.reader(io.StringIO(text))
    return _parse_reader(reader, "<text>", as_of)


def parse_csv(path, as_of):
    """Parse a Zendesk ticket fields CSV export.

    Returns (fields, findings). Each field is a dict with
    the id, title, type, flags, description, options,
    option count, tickets with a value, total tickets
    sampled, created and last used dates, forms, and
    sample values. Rows with the wrong number of fields,
    or with no title, are reported and skipped, never a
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
    """Parse rows from a csv reader into fields and findings."""
    findings = []
    fields = []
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
    id_column = find_column(header, ("field_id", "field", "id"))
    if id_column is None:
        raise ValueError(
            "%s has no field_id column (header is: %s)"
            % (source, ", ".join(header)))
    title_column = find_column(header, ("field_title", "title",
                                        "name"))
    type_column = find_column(header, ("field_type", "type",
                                       "kind"))
    active_column = find_column(header, ("active", "is_active",
                                         "enabled"))
    solve_column = find_column(
        header, ("required_to_solve", "required_on_solve",
                 "solve_required"))
    submit_column = find_column(
        header, ("required_to_submit", "required_on_submit",
                 "submit_required"))
    visible_column = find_column(
        header, ("visible_to_end_users", "visible_to_end_user",
                 "visible"))
    description_column = find_column(header, ("description",
                                              "desc"))
    options_column = find_column(header, ("options",
                                          "option_labels"))
    option_count_column = find_column(
        header, ("option_count", "options_count",
                 "option_total"))
    with_value_column = find_column(
        header, ("tickets_with_value", "filled_tickets",
                 "tickets_filled"))
    total_column = find_column(
        header, ("total_tickets_sampled", "total_sampled",
                 "sampled_tickets", "total_tickets"))
    created_column = find_column(
        header, ("created_at", "created", "created_date"))
    last_used_column = find_column(
        header, ("last_used_at", "last_used",
                 "last_used_date"))
    forms_column = find_column(header, ("forms", "ticket_forms",
                                        "form"))
    sample_values_column = find_column(
        header, ("sample_values", "values", "distinct_values"))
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
        field_id = cells[id_column] or "row %d" % line_number
        title = cells[title_column] if title_column else ""
        if not title:
            findings.append(Finding(
                field_id, "empty-title", "error",
                "row has no field title, so the row was skipped",
                line=line_number))
            continue
        if cells[id_column] and cells[id_column] in seen_ids:
            findings.append(Finding(
                field_id, "duplicate-field-id", "error",
                "field id appears more than once in the "
                "export, so the field was exported twice",
                line=line_number))
        elif cells[id_column]:
            seen_ids.add(cells[id_column])
        field_type = (cells[type_column].lower()
                      if type_column else "")
        if field_type not in FIELD_TYPES:
            findings.append(Finding(
                field_id, "invalid-field-type", "error",
                "field type %r is not one of %s, so the "
                "type checks were skipped"
                % (cells[type_column] if type_column else "",
                   ", ".join(FIELD_TYPES)), line=line_number))
        active = True
        if active_column is not None:
            active, valid = parse_flag(cells[active_column], True)
            if not valid:
                findings.append(Finding(
                    field_id, "invalid-flag", "error",
                    "active flag %r is not true, false, yes, "
                    "no, 1, 0, active, or inactive, so the "
                    "field was treated as active"
                    % cells[active_column], line=line_number))
        required_to_solve = False
        if solve_column is not None:
            required_to_solve, valid = parse_flag(
                cells[solve_column], False)
            if not valid:
                findings.append(Finding(
                    field_id, "invalid-flag", "error",
                    "required_to_solve flag %r is not true, "
                    "false, yes, no, 1, 0, active, or inactive, "
                    "so the field was treated as not required "
                    "to solve" % cells[solve_column],
                    line=line_number))
        required_to_submit = False
        if submit_column is not None:
            required_to_submit, valid = parse_flag(
                cells[submit_column], False)
            if not valid:
                findings.append(Finding(
                    field_id, "invalid-flag", "error",
                    "required_to_submit flag %r is not true, "
                    "false, yes, no, 1, 0, active, or inactive, "
                    "so the field was treated as not required "
                    "to submit" % cells[submit_column],
                    line=line_number))
        visible = True
        if visible_column is not None:
            visible, valid = parse_flag(cells[visible_column],
                                        True)
            if not valid:
                findings.append(Finding(
                    field_id, "invalid-flag", "error",
                    "visible_to_end_users flag %r is not true, "
                    "false, yes, no, 1, 0, active, or inactive, "
                    "so the field was treated as visible"
                    % cells[visible_column], line=line_number))
        options = parse_options(
            cells[options_column] if options_column else "")
        option_count = None
        if option_count_column is not None:
            option_count, valid = parse_count(
                cells[option_count_column])
            if not valid:
                findings.append(Finding(
                    field_id, "invalid-count", "error",
                    "option_count %r is not a valid "
                    "non-negative whole number"
                    % cells[option_count_column],
                    line=line_number))
        if option_count is not None \
                and option_count != len(options):
            findings.append(Finding(
                field_id, "option-count-mismatch", "error",
                "option_count is %d but %d options are "
                "listed, so the export disagrees with itself"
                % (option_count, len(options)), line=line_number))
        tickets_with_value = None
        if with_value_column is not None:
            tickets_with_value, valid = parse_count(
                cells[with_value_column])
            if not valid:
                findings.append(Finding(
                    field_id, "invalid-count", "error",
                    "tickets_with_value %r is not a valid "
                    "non-negative whole number"
                    % cells[with_value_column],
                    line=line_number))
        total_sampled = None
        if total_column is not None:
            total_sampled, valid = parse_count(
                cells[total_column])
            if not valid:
                findings.append(Finding(
                    field_id, "invalid-count", "error",
                    "total_tickets_sampled %r is not a valid "
                    "non-negative whole number"
                    % cells[total_column], line=line_number))
        fill_exceeds_total = False
        if tickets_with_value is not None \
                and total_sampled is not None \
                and tickets_with_value > total_sampled:
            fill_exceeds_total = True
            findings.append(Finding(
                field_id, "fill-count-exceeds-total", "error",
                "tickets_with_value is %d but only %d "
                "tickets were sampled, so the counts cannot "
                "both be right" % (tickets_with_value,
                                   total_sampled),
                line=line_number))
        record = {"id": field_id,
                  "title": title,
                  "type": field_type,
                  "active": active,
                  "required_to_solve": required_to_solve,
                  "required_to_submit": required_to_submit,
                  "visible_to_end_users": visible,
                  "description": (cells[description_column]
                                  if description_column else ""),
                  "options": options,
                  "option_count": option_count,
                  "tickets_with_value": tickets_with_value,
                  "total_tickets_sampled": total_sampled,
                  "fill_exceeds_total": fill_exceeds_total,
                  "created_at": None,
                  "last_used_at": None,
                  "forms": parse_semicolon_list(
                      cells[forms_column] if forms_column else ""),
                  "sample_values": parse_semicolon_list(
                      cells[sample_values_column]
                      if sample_values_column else ""),
                  "line": line_number}
        for column, key, label in (
                (created_column, "created_at", "created_at"),
                (last_used_column, "last_used_at",
                 "last_used_at")):
            if column is None:
                continue
            raw = cells[column]
            if not raw:
                continue
            parsed = parse_timestamp(raw)
            if parsed is None:
                findings.append(Finding(
                    field_id, "invalid-timestamp", "error",
                    "%s %r is not a readable date"
                    % (label, raw), line=line_number))
            else:
                record[key] = parsed
                if parsed > as_of:
                    findings.append(Finding(
                        field_id, "future-timestamp", "error",
                        "%s %s is after the as-of date %s"
                        % (label,
                           parsed.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M")),
                        line=line_number))
        fields.append(record)
    return fields, findings


def carries_category_data(field):
    """Return True when a text field carries category data.

    True when the field type is text and the sample values
    column lists between 2 and 10 distinct values, each
    40 characters or fewer. A small closed set of short
    values is category data that belongs in a dropdown,
    not free text. One value is a constant, more than ten
    is an open-ended set, and a long value is prose, so
    none of those count. Without a sample values column
    the check is skipped.
    """
    if field["type"] != "text":
        return False
    values = field["sample_values"]
    if not values:
        return False
    distinct = {value.lower() for value in values}
    if len(distinct) < CATEGORY_MIN_VALUES \
            or len(distinct) > CATEGORY_MAX_VALUES:
        return False
    return all(len(value) <= CATEGORY_MAX_VALUE_LENGTH
               for value in values)


def audit(fields, as_of, min_fill=DEFAULT_MIN_FILL,
          max_required=DEFAULT_MAX_REQUIRED):
    """Audit parsed fields and return a list of findings."""
    findings = []
    seen_titles = {}
    for field in fields:
        field_id = field["id"]
        normalized_title = normalize_text(field["title"])
        if normalized_title in seen_titles:
            findings.append(Finding(
                field_id, "duplicate-title", "error",
                "title %r duplicates field %s once case and "
                "separators are ignored, so agents see two "
                "fields with the same name"
                % (field["title"], seen_titles[normalized_title]),
                line=field["line"]))
        else:
            seen_titles[normalized_title] = field_id
        if is_low_fill(field, min_fill):
            rate = fill_rate(field)
            findings.append(Finding(
                field_id, "low-fill", "error",
                "field is filled on %.1f%% of sampled "
                "tickets (%d of %d), below the minimum of "
                "%.1f%%" % (rate, field["tickets_with_value"],
                            field["total_tickets_sampled"],
                            min_fill), line=field["line"]))
        elif field["active"] \
                and fill_rate(field) is None \
                and not field["fill_exceeds_total"]:
            findings.append(Finding(
                field_id, "unknown-fill-rate", "warning",
                "fill rate cannot be computed because "
                "tickets_with_value or total_tickets_sampled "
                "is missing or zero", line=field["line"]))
        if not field["description"]:
            findings.append(Finding(
                field_id, "no-description", "warning",
                "field has no description, so agents cannot "
                "tell what it is for", line=field["line"]))
        if field["type"] in OPTION_TYPES:
            if not field["options"]:
                findings.append(Finding(
                    field_id, "dropdown-no-options", "error",
                    "dropdown field has no options, so agents "
                    "have nothing to pick from",
                    line=field["line"]))
        elif field["options"]:
            findings.append(Finding(
                field_id, "options-on-non-dropdown", "warning",
                "field of type %r lists %d options, but only "
                "dropdown, multiselect, and tagger fields use "
                "options" % (field["type"],
                             len(field["options"])),
                line=field["line"]))
        if field["type"] in OPTION_TYPES and field["options"]:
            label_counts = {}
            for label, _tag in field["options"]:
                key = normalize_text(label)
                label_counts[key] = label_counts.get(key, 0) + 1
            for label in sorted(label_counts):
                if label_counts[label] > 1:
                    findings.append(Finding(
                        field_id, "duplicate-options", "error",
                        "option label %r appears %d times, so "
                        "agents see the same choice twice"
                        % (label, label_counts[label]),
                        line=field["line"]))
            tag_counts = {}
            for _label, tag in field["options"]:
                if tag is None:
                    continue
                key = tag.strip().lower()
                tag_counts[key] = tag_counts.get(key, 0) + 1
            for tag in sorted(tag_counts):
                if tag_counts[tag] > 1:
                    findings.append(Finding(
                        field_id, "duplicate-options", "error",
                        "option tag %r appears %d times, so two "
                        "choices store the same tag"
                        % (tag, tag_counts[tag]),
                        line=field["line"]))
            normalized_labels = [normalize_text(label)
                                 for label, _tag in field["options"]]
            seen_pairs = set()
            for index, first in enumerate(normalized_labels):
                for second in normalized_labels[index + 1:]:
                    if first == second:
                        continue
                    pair = tuple(sorted((first, second)))
                    if pair in seen_pairs:
                        continue
                    if second.startswith(first + " ") \
                            or first.startswith(second + " "):
                        seen_pairs.add(pair)
                        findings.append(Finding(
                            field_id, "overlapping-options",
                            "warning",
                            "option labels %r and %r overlap, "
                            "one is the other with extra words, "
                            "so agents cannot tell them apart"
                            % (first, second),
                            line=field["line"]))
        if carries_category_data(field):
            findings.append(Finding(
                field_id, "text-field-category-data", "warning",
                "text field carries %d distinct short values "
                "(%s), which is category data that should be "
                "a dropdown"
                % (len({value.lower()
                        for value in field["sample_values"]}),
                   ", ".join(field["sample_values"][:5])),
                line=field["line"]))
        if field["active"] and not field["forms"]:
            if field["required_to_solve"]:
                findings.append(Finding(
                    field_id, "required-not-on-form", "error",
                    "field is required to solve but appears on "
                    "no ticket form, so no ticket can ever be "
                    "solved", line=field["line"]))
            else:
                findings.append(Finding(
                    field_id, "no-forms", "warning",
                    "field appears on no ticket form, so no "
                    "agent ever sees it", line=field["line"]))
    required_by_form = {}
    for field in fields:
        if not field["active"] or not field["required_to_solve"]:
            continue
        for form in field["forms"]:
            required_by_form.setdefault(form, []).append(field)
    for form in sorted(required_by_form):
        required = required_by_form[form]
        if len(required) > max_required:
            findings.append(Finding(
                "form:%s" % form, "too-many-required", "error",
                "form %r carries %d required-to-solve fields "
                "(%s), more than the maximum of %d, so agents "
                "pick whatever is first in the list and data "
                "quality falls"
                % (form, len(required),
                   ", ".join(item["id"] for item in required),
                   max_required)))
    return findings


def risk_level(score):
    """Return the risk level for a per-field risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def summarize(fields, findings, as_of,
              min_fill=DEFAULT_MIN_FILL):
    """Return the summary counts for fields and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    active = sum(1 for field in fields if field["active"])
    dropdowns = sum(1 for field in fields
                    if field["type"] in OPTION_TYPES)
    text_fields = sum(1 for field in fields
                      if field["type"] in ("text", "textarea"))
    known_rates = [fill_rate(field) for field in fields
                   if field["active"]]
    known_rates = [rate for rate in known_rates
                   if rate is not None]
    average = (sum(known_rates) / len(known_rates)
               if known_rates else None)
    lowest = None
    most_filled = None
    for field in fields:
        rate = fill_rate(field)
        if rate is None:
            continue
        if field["active"] and (lowest is None
                                or rate < lowest["rate"]):
            lowest = {"field": field["id"],
                      "title": field["title"], "rate": rate}
        if most_filled is None \
                or field["tickets_with_value"] \
                > most_filled["tickets_with_value"]:
            most_filled = {"field": field["id"],
                           "title": field["title"],
                           "tickets_with_value":
                               field["tickets_with_value"]}
    per_field = []
    for field in fields:
        field_errors = sum(
            1 for item in findings
            if item.line == field["line"]
            and item.severity == "error")
        field_warnings = sum(
            1 for item in findings
            if item.line == field["line"]
            and item.severity == "warning")
        score = 10 * field_errors + 3 * field_warnings
        rate = fill_rate(field)
        per_field.append({
            "field": field["id"],
            "title": field["title"],
            "type": field["type"] or "(unknown)",
            "fill_rate": (round(rate, 1)
                          if rate is not None else None),
            "tickets_with_value": field["tickets_with_value"],
            "total_tickets_sampled":
                field["total_tickets_sampled"],
            "errors": field_errors,
            "warnings": field_warnings,
            "score": score,
            "risk": risk_level(score),
        })
    per_field.sort(key=lambda entry: (
        entry["fill_rate"] is None,
        entry["fill_rate"]
        if entry["fill_rate"] is not None else 0.0,
        entry["field"]))
    return {"fields": len(fields),
            "active": active,
            "inactive": len(fields) - active,
            "dropdowns": dropdowns,
            "text_fields": text_fields,
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "low_fill": sum(
                1 for item in findings
                if item.check == "low-fill"),
            "no_description": sum(
                1 for item in findings
                if item.check == "no-description"),
            "duplicate_options": sum(
                1 for item in findings
                if item.check == "duplicate-options"),
            "overlapping_options": sum(
                1 for item in findings
                if item.check == "overlapping-options"),
            "duplicate_titles": sum(
                1 for item in findings
                if item.check == "duplicate-title"),
            "no_forms": sum(
                1 for item in findings
                if item.check == "no-forms"),
            "required_not_on_form": sum(
                1 for item in findings
                if item.check == "required-not-on-form"),
            "text_category": sum(
                1 for item in findings
                if item.check == "text-field-category-data"),
            "forms_over_required": sum(
                1 for item in findings
                if item.check == "too-many-required"),
            "average_fill": (round(average, 1)
                             if average is not None else None),
            "lowest_fill": ({"field": lowest["field"],
                             "title": lowest["title"],
                             "fill_rate": round(lowest["rate"], 1)}
                            if lowest is not None else None),
            "most_filled": most_filled,
            "per_field": per_field}


def render_text(fields, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Fields: %(fields)d, active: %(active)d, "
                 "inactive: %(inactive)d, dropdowns: "
                 "%(dropdowns)d, text fields: %(text_fields)d, "
                 "findings: %(findings)d, errors: %(errors)d, "
                 "warnings: %(warnings)d" % summary)
    lines.append("Low fill: %(low_fill)d, no description: "
                 "%(no_description)d, duplicate options: "
                 "%(duplicate_options)d, overlapping options: "
                 "%(overlapping_options)d, duplicate titles: "
                 "%(duplicate_titles)d, no forms: %(no_forms)d, "
                 "required not on form: "
                 "%(required_not_on_form)d, text category data: "
                 "%(text_category)d, forms over required limit: "
                 "%(forms_over_required)d" % summary)
    lines.append("")
    lines.append("Per-field fill-rate table (lowest first):")
    lines.append("%-8s %-24s %-11s %7s %6s %6s %6s %8s %5s %-6s"
                 % ("field", "title", "type", "fill", "with",
                    "total", "errors", "warnings", "score",
                    "risk"))
    for entry in summary["per_field"]:
        fill_text = ("%.1f%%" % entry["fill_rate"]
                     if entry["fill_rate"] is not None else "n/a")
        with_text = (str(entry["tickets_with_value"])
                     if entry["tickets_with_value"] is not None
                     else "-")
        total_text = (str(entry["total_tickets_sampled"])
                      if entry["total_tickets_sampled"] is not None
                      else "-")
        lines.append("%-8s %-24s %-11s %7s %6s %6s %6d %8d %5d "
                     "%-6s"
                     % (entry["field"], entry["title"][:24],
                        entry["type"], fill_text, with_text,
                        total_text, entry["errors"],
                        entry["warnings"], entry["score"],
                        entry["risk"]))
    lines.append("")
    lines.append("Fill-rate summary:")
    if summary["average_fill"] is not None:
        lines.append("Average fill rate: %.1f%%"
                     % summary["average_fill"])
    else:
        lines.append("Average fill rate: n/a")
    lowest = summary["lowest_fill"]
    if lowest is not None:
        lines.append("Lowest fill: %(field)s (%(title)s) at "
                     "%(fill_rate).1f%%" % lowest)
    most_filled = summary["most_filled"]
    if most_filled is not None:
        lines.append("Most filled: %(field)s (%(title)s) with "
                     "%(tickets_with_value)d tickets carrying a "
                     "value" % most_filled)
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All fields clean.")
    return "\n".join(lines) + "\n"


def render_json(fields, findings, summary):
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
        prog="zendesk-field-doctor",
        description="Audit a Zendesk ticket fields CSV export "
                    "for dead, duplicate, misconfigured, and "
                    "over-required fields.")
    parser.add_argument("csv_file",
                        help="Zendesk ticket fields CSV to audit, "
                        "or - to read from stdin")
    parser.add_argument("--min-fill", type=float,
                        default=DEFAULT_MIN_FILL,
                        help="a field filled on less than this "
                        "percent of sampled tickets is low fill "
                        "(default: 5)")
    parser.add_argument("--max-required", type=int,
                        default=DEFAULT_MAX_REQUIRED,
                        help="a form with more required-to-solve "
                        "fields than this is over the limit "
                        "(default: 2)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare last used dates "
                        "against, for example 2026-12-04 "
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
    if args.min_fill < 0 or args.min_fill > 100:
        print("error: --min-fill must be between 0 and 100",
              file=sys.stderr)
        return 2
    if args.max_required < 0:
        print("error: --max-required must be at least 0",
              file=sys.stderr)
        return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    try:
        fields, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(fields, as_of,
                          min_fill=args.min_fill,
                          max_required=args.max_required))
    summary = summarize(fields, findings, as_of,
                        min_fill=args.min_fill)
    if args.json:
        report = render_json(fields, findings, summary)
    else:
        report = render_text(fields, findings, summary)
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
