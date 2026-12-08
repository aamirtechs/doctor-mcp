"""Zendesk organizations audit CLI.

Reads a Zendesk organizations CSV export (one row per
organization: organization id, organization name,
domain, external id, user count, ticket count, group,
notes, tags, created date, updated date, last ticket
date) and audits it for the organization sprawl that
quietly pollutes the ticket picker, routing conditions,
and reports grouped by organization: organizations
with zero users, organizations with zero tickets,
organizations with users but no ticket in 180 days,
duplicate organization names ignoring case and
separators, duplicate domains shared by two
organizations, organizations with no domain,
organizations with no external id, duplicate external
ids, organizations with no notes and no tags,
organizations with no group assigned, organizations
not updated in 365 days, organizations above the
10,000 ticket or 10,000 user merge ceiling, and users
whose email domain does not match their organization
domain (via an optional --users-file), plus bad data
such as malformed rows, invalid dates and counts, and
duplicate organization ids.

Zendesk says more than 80,000 companies use it, and
BuiltWith counts 284,793 live websites running
Zendesk, so the audience is large. Organizations
accumulate because adding one takes seconds and
nobody removes them, and an unused organization costs
nothing and breaks nothing yet still shows up in the
ticket picker, in routing conditions, and in reports
grouped by organization, with nothing in Zendesk
flagging one, so finding them takes a per-organization
count of users and tickets. The organizations list
inside the paid Admin Center has no audit view, the
documented cleanup method is per-organization API
counting by hand or a paid GDPR app, and merges are
permanent and only work when the merging organization
has 10,000 or fewer tickets and 10,000 or fewer
users, so no free offline CLI audits an organizations
export for dead, duplicate, undomained, and unmapped
organizations.

Users file format (--users-file): a CSV with a header
row, one row per user: user id, email, organization
id. Without it the email-domain-mismatch,
unknown-organization, and invalid-email checks are
skipped, not failed.

Each problem is a finding with an organization id (or
row number when the id is missing), a check name, a
severity (error or warning), and a message. Errors
are dead, duplicated, misconfigured, or badly
recorded organizations; warnings are patterns worth
investigating. --check exits 1 when any error is
found, and --strict also fails on warnings.

A bad row is reported as a finding and the row is still
audited on the fields that did parse, so one bad row
never crashes the run.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 zendesk_organization_doctor.py examples/sample.csv --users-file examples/users.csv
    python3 zendesk_organization_doctor.py organizations.csv --json --check
    python3 zendesk_organization_doctor.py organizations.csv --as-of 2026-12-06 --idle-days 180 --stale-days 365
    cat organizations.csv | python3 zendesk_organization_doctor.py -
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_IDLE_DAYS = 180
DEFAULT_STALE_DAYS = 365
MERGE_CEILING = 10000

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
    """One audit finding for one organization.

    org is the organization id (or row number when the
    id is missing, or "organizations" or "users" for
    the export-wide and users-file checks); check is
    the check name, for example "zero-users".
    """

    def __init__(self, org, check, severity, message,
                 line=None):
        self.org = org
        self.check = check
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"organization": self.org, "check": self.check,
                "severity": self.severity,
                "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(),
                                   self.check, self.org,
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


def parse_semicolon_list(text):
    """Split a semicolon-separated field into a list of items.

    Empty entries are dropped, and each item is stripped.
    """
    if text is None:
        return []
    return [item.strip() for item in text.split(";")
            if item.strip()]


def normalize_org_name(text):
    """Normalize an organization name for duplicate comparison.

    Lowercases and drops every character that is not a
    letter or digit, so "Acme Corp", "acme-corp",
    "ACME_CORP", and "Acme.Corp" all normalize to
    "acmecorp". A name that normalizes to nothing (for
    example "---") is returned as-is lowercased, so two
    such names are still compared.
    """
    if text is None:
        return ""
    cleaned = "".join(char for char in text.strip().lower()
                      if char.isalnum())
    if cleaned:
        return cleaned
    return text.strip().lower()


def normalize_domain(text):
    """Normalize one domain for comparison.

    Lowercases, strips whitespace, drops a leading
    "www.", and drops a trailing dot, so "Acme.COM",
    "www.acme.com", and "acme.com." all normalize to
    "acme.com". Returns "" for an empty value.
    """
    if text is None:
        return ""
    cleaned = text.strip().lower()
    if cleaned.startswith("www."):
        cleaned = cleaned[4:]
    return cleaned.rstrip(".")


def parse_domains(text):
    """Split a domain field into normalized domains.

    The field may hold several domains separated by
    semicolons, as Zendesk organizations can carry
    more than one domain. Empty entries are dropped.
    """
    if text is None:
        return []
    return [normalize_domain(item)
            for item in text.split(";")
            if normalize_domain(item)]


def email_domain(email):
    """Return the normalized domain of an email, or None.

    Returns None when the email has no "@", or when the
    local part or the domain part is empty, so callers
    can report it as an invalid email instead of
    crashing.
    """
    if email is None:
        return None
    cleaned = email.strip()
    if "@" not in cleaned:
        return None
    local, domain = cleaned.rsplit("@", 1)
    if not local or not domain:
        return None
    return normalize_domain(domain)


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def parse_csv_text(text, as_of):
    """Parse CSV text and return (organizations, findings)."""
    import io
    reader = csv.reader(io.StringIO(text))
    return _parse_reader(reader, "<text>", as_of)


def parse_csv(path, as_of):
    """Parse a Zendesk organizations CSV export.

    Returns (organizations, findings). Each organization
    is a dict with the id, name, domain list, external
    id, user count, ticket count, group, notes, tags,
    and created, updated, and last ticket dates. Rows
    with the wrong number of fields, or with no name,
    are reported and skipped, never a crash. A UTF-8
    BOM header is handled. Extra columns are ignored.
    The path "-" reads from stdin.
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
    """Parse rows from a csv reader into orgs and findings."""
    findings = []
    orgs = []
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
    id_column = find_column(header, ("org_id", "organization_id",
                                     "id"))
    if id_column is None:
        raise ValueError(
            "%s has no org_id column (header is: %s)"
            % (source, ", ".join(header)))
    name_column = find_column(header, ("org_name",
                                       "organization_name",
                                       "name", "title"))
    domain_column = find_column(header, ("domain", "domains"))
    external_column = find_column(header, ("external_id",
                                           "externalid"))
    user_count_column = find_column(
        header, ("user_count", "users_count", "users",
                 "user_total"))
    ticket_count_column = find_column(
        header, ("ticket_count", "tickets_count", "tickets",
                 "ticket_total"))
    group_column = find_column(header, ("group", "org_group"))
    notes_column = find_column(header, ("notes", "note"))
    tags_column = find_column(header, ("tags", "tag"))
    last_ticket_column = find_column(
        header, ("last_ticket_date", "last_ticket",
                 "last_ticket_at"))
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
                "so the row was skipped" % (len(row), len(header)),
                line=line_number))
            continue
        cells = dict(zip(header, (cell.strip() for cell in row)))
        org_id = cells[id_column] or "row %d" % line_number
        name = cells[name_column] if name_column else ""
        if not name:
            findings.append(Finding(
                org_id, "empty-name", "error",
                "row has no organization name, so the row was "
                "skipped", line=line_number))
            continue
        if cells[id_column] and cells[id_column] in seen_ids:
            findings.append(Finding(
                org_id, "duplicate-organization-id", "error",
                "organization id appears more than once in "
                "the export, so the organization was exported "
                "twice", line=line_number))
        elif cells[id_column]:
            seen_ids.add(cells[id_column])
        user_count = None
        if user_count_column is not None:
            user_count, valid = parse_count(
                cells[user_count_column])
            if not valid:
                findings.append(Finding(
                    org_id, "invalid-count", "error",
                    "user_count %r is not a valid "
                    "non-negative whole number"
                    % cells[user_count_column],
                    line=line_number))
        ticket_count = None
        if ticket_count_column is not None:
            ticket_count, valid = parse_count(
                cells[ticket_count_column])
            if not valid:
                findings.append(Finding(
                    org_id, "invalid-count", "error",
                    "ticket_count %r is not a valid "
                    "non-negative whole number"
                    % cells[ticket_count_column],
                    line=line_number))
        record = {"id": org_id,
                  "name": name,
                  "domains": parse_domains(
                      cells[domain_column]
                      if domain_column else ""),
                  "domain_raw": (cells[domain_column]
                                 if domain_column else ""),
                  "external_id": (cells[external_column]
                                  if external_column else ""),
                  "user_count": user_count,
                  "ticket_count": ticket_count,
                  "group": (cells[group_column]
                            if group_column else ""),
                  "notes": (cells[notes_column]
                            if notes_column else ""),
                  "tags": parse_semicolon_list(
                      cells[tags_column] if tags_column else ""),
                  "has_group_column": group_column is not None,
                  "has_external_id_column":
                      external_column is not None,
                  "last_ticket_date": None,
                  "created_at": None,
                  "updated_at": None,
                  "last_ticket_blank": False,
                  "has_last_ticket_column":
                      last_ticket_column is not None,
                  "line": line_number}
        for column, key, label in (
                (last_ticket_column, "last_ticket_date",
                 "last_ticket_date"),
                (created_column, "created_at", "created_at"),
                (updated_column, "updated_at", "updated_at")):
            if column is None:
                continue
            raw = cells[column]
            if not raw:
                if key == "last_ticket_date":
                    record["last_ticket_blank"] = True
                continue
            parsed = parse_timestamp(raw)
            if parsed is None:
                findings.append(Finding(
                    org_id, "invalid-timestamp", "error",
                    "%s %r is not a readable date"
                    % (label, raw), line=line_number))
            else:
                record[key] = parsed
                if parsed > as_of:
                    findings.append(Finding(
                        org_id, "future-timestamp", "error",
                        "%s %s is after the as-of date %s"
                        % (label,
                           parsed.strftime("%Y-%m-%d %H:%M"),
                           as_of.strftime("%Y-%m-%d %H:%M")),
                        line=line_number))
        orgs.append(record)
    return orgs, findings


def parse_users_file(path):
    """Parse a --users-file CSV into (users, findings).

    Each user is a dict with the user id, email, and
    organization id. Rows with the wrong number of
    fields are reported and skipped. A row with an
    email that has no usable domain is reported as an
    invalid email and skipped. A row with no
    organization id is reported as an unknown
    organization and skipped.
    """
    try:
        handle = open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    users = []
    findings = []
    with handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            raise ValueError(
                "%s is empty, no header row found" % path)
        except csv.Error as exc:
            raise ValueError(
                "%s is not a readable CSV file: %s" % (path, exc))
        header = [name.strip() for name in header]
        if header:
            header[0] = header[0].lstrip("\ufeff")
        id_column = find_column(header, ("user_id", "user",
                                         "id"))
        email_column = find_column(header, ("email",
                                            "email_address"))
        org_column = find_column(header, ("org_id",
                                          "organization_id",
                                          "organization"))
        if email_column is None:
            raise ValueError(
                "%s has no email column (header is: %s)"
                % (path, ", ".join(header)))
        if org_column is None:
            raise ValueError(
                "%s has no org_id column (header is: %s)"
                % (path, ", ".join(header)))
        for line_number, row in enumerate(reader, start=2):
            if not row or all(not cell.strip()
                              for cell in row):
                continue
            if len(row) != len(header):
                findings.append(Finding(
                    "users", "malformed-row", "error",
                    "users file row %d has %d fields but the "
                    "header has %d, so the row was skipped"
                    % (line_number, len(row), len(header))))
                continue
            cells = dict(zip(header,
                             (cell.strip() for cell in row)))
            user_id = (cells[id_column]
                       if id_column else "row %d" % line_number)
            email = cells[email_column]
            org_id = cells[org_column]
            if not email or email_domain(email) is None:
                findings.append(Finding(
                    "users", "invalid-email", "error",
                    "user %s has email %r, which has no "
                    "usable domain, so the user was skipped"
                    % (user_id, email)))
                continue
            if not org_id:
                findings.append(Finding(
                    "users", "unknown-organization", "error",
                    "user %s has no organization id, so the "
                    "user cannot be matched to an organization"
                    % user_id))
                continue
            users.append({"id": user_id, "email": email,
                          "org_id": org_id,
                          "domain": email_domain(email),
                          "line": line_number})
    return users, findings


def is_idle(org, as_of, idle_days):
    """Return True when an org had no tickets too long ago.

    True when the organization has a last ticket date
    more than --idle-days before the as-of date. A last
    ticket date exactly --idle-days ago passes. An
    organization with no last ticket date is not idle
    here; it gets the never-ticketed warning instead.
    """
    if org["last_ticket_date"] is None:
        return False
    return (as_of - org["last_ticket_date"]).days > idle_days


def is_stale(org, as_of, stale_days):
    """Return True when an org was not updated too long ago.

    True when the organization has an updated date more
    than --stale-days before the as-of date. An updated
    date exactly --stale-days ago passes. An
    organization with no updated date is skipped.
    """
    if org["updated_at"] is None:
        return False
    return (as_of - org["updated_at"]).days > stale_days


def audit(orgs, as_of, idle_days=DEFAULT_IDLE_DAYS,
          stale_days=DEFAULT_STALE_DAYS, users=None):
    """Audit parsed organizations and return findings.

    users is a list of parsed user dicts from
    --users-file, or None when the file was not
    supplied, in which case the email-domain-mismatch,
    unknown-organization, and invalid-email checks are
    skipped.
    """
    findings = []
    for org in orgs:
        org_id = org["id"]
        if org["user_count"] == 0:
            findings.append(Finding(
                org_id, "zero-users", "error",
                "organization has 0 users, so no one belongs "
                "to it", line=org["line"]))
        if org["ticket_count"] == 0:
            findings.append(Finding(
                org_id, "zero-tickets", "error",
                "organization has 0 tickets, so it has never "
                "been used for support", line=org["line"]))
        if org["user_count"] is not None \
                and org["user_count"] > 0:
            if org["has_last_ticket_column"] \
                    and org["last_ticket_blank"]:
                findings.append(Finding(
                    org_id, "never-ticketed", "warning",
                    "organization has users but no last ticket "
                    "date, so it may never have received a "
                    "ticket", line=org["line"]))
            elif org["ticket_count"] != 0 \
                    and is_idle(org, as_of, idle_days):
                findings.append(Finding(
                    org_id, "idle-organization", "warning",
                    "organization had its last ticket %s, more "
                    "than %d days before the audit date"
                    % (org["last_ticket_date"]
                       .strftime("%Y-%m-%d"), idle_days),
                    line=org["line"]))
        if not org["domains"]:
            if org["user_count"] != 0:
                findings.append(Finding(
                    org_id, "no-domain", "warning",
                    "organization has no domain, so routing "
                    "and domain-based reports skip it",
                    line=org["line"]))
        if org["has_external_id_column"] \
                and not org["external_id"]:
            findings.append(Finding(
                org_id, "no-external-id", "warning",
                "organization has no external id, so it cannot "
                "be matched to a record in another system",
                line=org["line"]))
        if not org["notes"] and not org["tags"]:
            findings.append(Finding(
                org_id, "no-notes-and-tags", "warning",
                "organization has no notes and no tags, so "
                "there is nothing saying what it is for",
                line=org["line"]))
        if org["has_group_column"] and not org["group"]:
            findings.append(Finding(
                org_id, "no-group", "warning",
                "organization has no group assigned, so no "
                "team owns it", line=org["line"]))
        if is_stale(org, as_of, stale_days):
            findings.append(Finding(
                org_id, "stale-organization", "warning",
                "organization was last updated %s, more than "
                "%d days before the audit date"
                % (org["updated_at"].strftime("%Y-%m-%d"),
                   stale_days), line=org["line"]))
        exceeded = []
        if org["ticket_count"] is not None \
                and org["ticket_count"] > MERGE_CEILING:
            exceeded.append("%d tickets" % org["ticket_count"])
        if org["user_count"] is not None \
                and org["user_count"] > MERGE_CEILING:
            exceeded.append("%d users" % org["user_count"])
        if exceeded:
            findings.append(Finding(
                org_id, "merge-ceiling", "warning",
                "organization has %s, above the %d merge "
                "ceiling, so it can no longer be merged away"
                % (" and ".join(exceeded), MERGE_CEILING),
                line=org["line"]))
    by_name = {}
    for org in orgs:
        key = normalize_org_name(org["name"])
        by_name.setdefault(key, []).append(org)
    for key in sorted(by_name):
        duplicates = by_name[key]
        if len(duplicates) < 2:
            continue
        first = duplicates[0]
        for org in duplicates[1:]:
            findings.append(Finding(
                org["id"], "duplicate-organization-name", "error",
                "organization name %r duplicates organization "
                "%s, so the two organizations are the same "
                "organization under two names"
                % (org["name"], first["id"]),
                line=org["line"]))
    by_domain = {}
    for org in orgs:
        for domain in org["domains"]:
            by_domain.setdefault(domain, []).append(org)
    for domain in sorted(by_domain):
        sharing = by_domain[domain]
        if len(sharing) < 2:
            continue
        first = sharing[0]
        for org in sharing[1:]:
            findings.append(Finding(
                org["id"], "duplicate-domain", "error",
                "domain %r is also used by organization %s, "
                "so two organizations claim the same domain"
                % (domain, first["id"]), line=org["line"]))
    by_external = {}
    for org in orgs:
        if org["external_id"]:
            by_external.setdefault(org["external_id"],
                                   []).append(org)
    for external_id in sorted(by_external):
        sharing = by_external[external_id]
        if len(sharing) < 2:
            continue
        first = sharing[0]
        for org in sharing[1:]:
            findings.append(Finding(
                org["id"], "duplicate-external-id", "error",
                "external id %r is also used by organization "
                "%s, so two organizations claim the same "
                "external record"
                % (external_id, first["id"]),
                line=org["line"]))
    if users is not None:
        by_id = {}
        for org in orgs:
            by_id.setdefault(org["id"], org)
        for user in users:
            org = by_id.get(user["org_id"])
            if org is None:
                findings.append(Finding(
                    user["org_id"], "unknown-organization",
                    "error",
                    "user %s (%s) belongs to organization %s, "
                    "which is not in the export, so the user "
                    "is filed under an organization that does "
                    "not exist here"
                    % (user["id"], user["email"],
                       user["org_id"])))
                continue
            if not org["domains"]:
                continue
            if user["domain"] not in org["domains"]:
                findings.append(Finding(
                    org["id"], "email-domain-mismatch", "error",
                    "user %s has email domain %r, which does "
                    "not match organization domain %s, so the "
                    "user may belong to a different "
                    "organization"
                    % (user["id"], user["domain"],
                       ", ".join(org["domains"])),
                    line=org["line"]))
    return findings


def risk_level(score):
    """Return the risk level for a per-org risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def summarize(orgs, findings, as_of, users=None):
    """Return the summary counts for orgs and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    known_users = [org["user_count"] for org in orgs
                   if org["user_count"] is not None]
    total_users = sum(known_users)
    known_tickets = [org["ticket_count"] for org in orgs
                     if org["ticket_count"] is not None]
    total_tickets = sum(known_tickets)
    largest = None
    for org in orgs:
        if org["user_count"] is None:
            continue
        if largest is None \
                or org["user_count"] > largest["user_count"]:
            largest = {"organization": org["id"],
                       "name": org["name"],
                       "user_count": org["user_count"]}
    busiest = None
    for org in orgs:
        if org["ticket_count"] is None:
            continue
        if busiest is None \
                or org["ticket_count"] > busiest["ticket_count"]:
            busiest = {"organization": org["id"],
                       "name": org["name"],
                       "ticket_count": org["ticket_count"]}
    per_org = []
    for org in orgs:
        org_errors = sum(
            1 for item in findings
            if item.line == org["line"]
            and item.severity == "error")
        org_warnings = sum(
            1 for item in findings
            if item.line == org["line"]
            and item.severity == "warning")
        score = 10 * org_errors + 3 * org_warnings
        if org["last_ticket_date"] is not None:
            last_ticket = org["last_ticket_date"].strftime(
                "%Y-%m-%d")
        elif org["has_last_ticket_column"]:
            last_ticket = "never"
        else:
            last_ticket = "n/a"
        per_org.append({
            "organization": org["id"],
            "name": org["name"],
            "users": org["user_count"],
            "tickets": org["ticket_count"],
            "last_ticket": last_ticket,
            "errors": org_errors,
            "warnings": org_warnings,
            "score": score,
            "risk": risk_level(score),
        })
    per_org.sort(key=lambda entry: (
        -entry["score"], entry["organization"]))
    return {"organizations": len(orgs),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "zero_users": sum(
                1 for item in findings
                if item.check == "zero-users"),
            "zero_tickets": sum(
                1 for item in findings
                if item.check == "zero-tickets"),
            "idle": sum(
                1 for item in findings
                if item.check == "idle-organization"),
            "never_ticketed": sum(
                1 for item in findings
                if item.check == "never-ticketed"),
            "duplicate_names": sum(
                1 for item in findings
                if item.check == "duplicate-organization-name"),
            "duplicate_domains": sum(
                1 for item in findings
                if item.check == "duplicate-domain"),
            "no_domain": sum(
                1 for item in findings
                if item.check == "no-domain"),
            "no_external_id": sum(
                1 for item in findings
                if item.check == "no-external-id"),
            "duplicate_external_ids": sum(
                1 for item in findings
                if item.check == "duplicate-external-id"),
            "no_notes_and_tags": sum(
                1 for item in findings
                if item.check == "no-notes-and-tags"),
            "no_group": sum(
                1 for item in findings
                if item.check == "no-group"),
            "stale": sum(
                1 for item in findings
                if item.check == "stale-organization"),
            "merge_ceiling": sum(
                1 for item in findings
                if item.check == "merge-ceiling"),
            "domain_mismatch": sum(
                1 for item in findings
                if item.check == "email-domain-mismatch"),
            "unknown_organizations": sum(
                1 for item in findings
                if item.check == "unknown-organization"),
            "total_users": total_users,
            "total_tickets": total_tickets,
            "users_checked":
                (len(users) if users is not None else None),
            "largest_organization": largest,
            "busiest_organization": busiest,
            "per_organization": per_org}


def render_text(orgs, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Organizations: %(organizations)d, findings: "
                 "%(findings)d, errors: %(errors)d, warnings: "
                 "%(warnings)d" % summary)
    lines.append("Zero users: %(zero_users)d, zero tickets: "
                 "%(zero_tickets)d, idle: %(idle)d, never "
                 "ticketed: %(never_ticketed)d, duplicate "
                 "names: %(duplicate_names)d, duplicate "
                 "domains: %(duplicate_domains)d, no domain: "
                 "%(no_domain)d, no external id: "
                 "%(no_external_id)d, duplicate external ids: "
                 "%(duplicate_external_ids)d, no notes and "
                 "tags: %(no_notes_and_tags)d, no group: "
                 "%(no_group)d, stale: %(stale)d, merge "
                 "ceiling: %(merge_ceiling)d, domain mismatch: "
                 "%(domain_mismatch)d, unknown organizations: "
                 "%(unknown_organizations)d" % summary)
    lines.append("")
    lines.append("Per-organization health table (riskiest first):")
    lines.append("%-8s %-24s %6s %7s %-10s %6s %8s %5s %-6s"
                 % ("org", "name", "users", "tickets",
                    "last ticket", "errors", "warnings",
                    "score", "risk"))
    for entry in summary["per_organization"]:
        users_text = (str(entry["users"])
                      if entry["users"] is not None else "-")
        tickets_text = (str(entry["tickets"])
                        if entry["tickets"] is not None else "-")
        lines.append("%-8s %-24s %6s %7s %-10s %6d %8d %5d "
                     "%-6s"
                     % (entry["organization"],
                        entry["name"][:24], users_text,
                        tickets_text, entry["last_ticket"],
                        entry["errors"], entry["warnings"],
                        entry["score"], entry["risk"]))
    lines.append("")
    lines.append("Organization summary:")
    lines.append("Total users across organizations: %d"
                 % summary["total_users"])
    lines.append("Total tickets across organizations: %d"
                 % summary["total_tickets"])
    if summary["users_checked"] is not None:
        lines.append("Users checked against organizations: %d"
                     % summary["users_checked"])
    largest = summary["largest_organization"]
    if largest is not None:
        lines.append("Largest organization: %(organization)s "
                     "(%(name)s) with %(user_count)d users"
                     % largest)
    busiest = summary["busiest_organization"]
    if busiest is not None:
        lines.append("Busiest organization: %(organization)s "
                     "(%(name)s) with %(ticket_count)d tickets"
                     % busiest)
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All organizations clean.")
    return "\n".join(lines) + "\n"


def render_json(orgs, findings, summary):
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
        prog="zendesk-organization-doctor",
        description="Audit a Zendesk organizations CSV export "
                    "for dead, idle, duplicated, undomained, "
                    "and unmapped organizations.")
    parser.add_argument("csv_file",
                        help="Zendesk organizations CSV to audit, "
                        "or - to read from stdin")
    parser.add_argument("--idle-days", type=int,
                        default=DEFAULT_IDLE_DAYS,
                        help="an organization with users and no "
                        "ticket for more than this many days is "
                        "idle (default: 180)")
    parser.add_argument("--stale-days", type=int,
                        default=DEFAULT_STALE_DAYS,
                        help="an organization not updated for more "
                        "than this many days is stale "
                        "(default: 365)")
    parser.add_argument("--users-file", default=None,
                        help="CSV of users (user id, email, org "
                        "id) to check email domains against "
                        "organization domains")
    parser.add_argument("--as-of", default=None,
                        help="date to compare last ticket and "
                        "updated dates against, for example "
                        "2026-12-06 (default: now)")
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
    if args.stale_days < 0:
        print("error: --stale-days must be at least 0",
              file=sys.stderr)
        return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    users = None
    users_findings = []
    try:
        if args.users_file is not None:
            users, users_findings = parse_users_file(
                args.users_file)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    try:
        orgs, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(users_findings)
    findings.extend(audit(orgs, as_of,
                          idle_days=args.idle_days,
                          stale_days=args.stale_days,
                          users=users))
    summary = summarize(orgs, findings, as_of, users=users)
    if args.json:
        report = render_json(orgs, findings, summary)
    else:
        report = render_text(orgs, findings, summary)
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
