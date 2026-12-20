#!/usr/bin/env python3
"""Offline auditor for a Salesforce Leads CSV export.

Zero dependencies, Python 3.9 or newer, standard library only.
Reads one lead per row and reports the problems that quietly
rot a Salesforce org: invalid and mistyped addresses, duplicate
leads by email, phone and name plus company, missing last name,
company, owner, email and phone, converted leads still sitting
in an open status, open leads carrying a converted date,
opted-out and do-not-call leads in a working export, New leads
nobody has ever contacted, stale open leads, Hot leads going
cold, role, disposable and free-mail addresses, website and
email domain mismatches, bulk import clusters, and bad, future
or out-of-order dates.

Salesforce will happily store all of this. Reps work list views
built on Status, Rating and Owner, conversion reporting trusts
IsConverted and ConvertedDate, and a call list built from an
export does not know a lead asked not to be called. Paid
enrichment and verification services check mailboxes online.
This tool does the offline half they skip: duplicates,
ownership, conversion hygiene, consent leakage and staleness.
No API key, no network: no lead data leaves the machine.

Judgment calls, stated plainly: an exact duplicate email is an
error, the same inbox after plus-tag stripping is only a
warning because plus addressing can be deliberate. A converted
lead is never put on the cleanup candidate list, no matter how
stale the record looks, because deleting converted history to
tidy a report is worse than a stale row. A free-mail address
(gmail.com and friends) is flagged on a lead because Salesforce
leads are a B2B object with a required Company, so the address
breaks domain-based account matching; the summary still prints
the free-mail share so a genuinely consumer list can be judged
in context.
"""
import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from urllib.parse import urlparse

VERSION = "1.0.0"

# canonical field -> accepted header spellings. Headers are
# normalised by lowercasing and dropping every non-alphanumeric
# character, so the Salesforce API names (FirstName,
# HasOptedOutOfEmail, NumberOfEmployees), the report labels
# (First Name, Email Opt Out, Employees) and snake_case all
# land on the same spelling below.
FIELD_HEADERS = {
    "lead_id": ["id", "leadid", "lead id"],
    "first_name": ["firstname", "first name"],
    "last_name": ["lastname", "last name"],
    "full_name": ["name", "fullname", "full name", "lead name"],
    "company": ["company", "companyname", "company name",
                "account", "accountname", "account name",
                "organization", "organisation"],
    "email": ["email", "emailaddress", "email address",
              "e mail"],
    "phone": ["phone", "phonenumber", "phone number",
              "telephone", "work phone"],
    "mobile": ["mobilephone", "mobile phone", "mobile",
               "mobilenumber", "mobile number", "cell",
               "cellphone"],
    "status": ["status", "leadstatus", "lead status"],
    "lead_source": ["leadsource", "lead source", "source"],
    "rating": ["rating", "leadrating", "lead rating"],
    "industry": ["industry"],
    "annual_revenue": ["annualrevenue", "annual revenue",
                       "revenue"],
    "employees": ["numberofemployees", "number of employees",
                  "employees", "employee count", "headcount"],
    "is_converted": ["isconverted", "is converted",
                     "converted"],
    "converted_date": ["converteddate", "converted date",
                       "conversion date", "date converted"],
    "created": ["createddate", "created date", "created",
                "created at", "date created", "create date"],
    "last_activity": ["lastactivitydate", "last activity date",
                      "last activity", "lastactivity",
                      "last contacted", "last contacted date"],
    "last_modified": ["lastmodifieddate", "last modified date",
                      "last modified", "lastmodified",
                      "modified date", "updated date"],
    "owner": ["ownerid", "owner id", "owner", "lead owner",
              "owner name", "assigned to", "assigned"],
    "title": ["title", "job title", "jobtitle"],
    "website": ["website", "web site", "url", "company website",
                "domain"],
    "city": ["city"],
    "state": ["state", "stateprovince", "state province",
              "province"],
    "country": ["country"],
    "postal_code": ["postalcode", "postal code", "zip",
                    "zipcode", "zip code", "postcode"],
    "do_not_call": ["donotcall", "do not call", "dnc"],
    "email_opt_out": ["hasoptedoutofemail",
                      "has opted out of email",
                      "email opt out", "opted out of email",
                      "opted out", "emailoptout",
                      "hasoptedout", "unsubscribed"],
    "description": ["description", "notes", "comments"],
}
# A file is a Salesforce Leads export when it carries at least
# one of these; anything else is rejected with exit 2 instead
# of being audited as if every lead were blank.
IDENTITY_FIELDS = ["lead_id", "email", "last_name", "company"]
DATE_FIELDS = ["created", "last_activity", "last_modified",
               "converted_date"]
BOOLEAN_FIELDS = ["is_converted", "do_not_call",
                  "email_opt_out"]
FIELD_LABELS = {
    "created": "CreatedDate",
    "last_activity": "LastActivityDate",
    "last_modified": "LastModifiedDate",
    "converted_date": "ConvertedDate",
    "is_converted": "IsConverted",
    "do_not_call": "DoNotCall",
    "email_opt_out": "HasOptedOutOfEmail",
}

# Obvious typos of common mailbox domains, mapped to the domain
# the person almost certainly meant. Deliberately small and
# conservative: only spellings with no plausible legitimate use.
DOMAIN_TYPOS = {
    "gmial.com": "gmail.com", "gamil.com": "gmail.com",
    "gnail.com": "gmail.com", "gmal.com": "gmail.com",
    "gmail.con": "gmail.com", "gmail.cm": "gmail.com",
    "gmail.co": "gmail.com", "googlemail.con": "googlemail.com",
    "hotmial.com": "hotmail.com", "hotmal.com": "hotmail.com",
    "hotmail.con": "hotmail.com", "hotmai.com": "hotmail.com",
    "yahooo.com": "yahoo.com", "yaho.com": "yahoo.com",
    "yahoo.con": "yahoo.com", "yhaoo.com": "yahoo.com",
    "outlok.com": "outlook.com", "outlook.con": "outlook.com",
    "outllook.com": "outlook.com",
    "icloud.con": "icloud.com", "icoud.com": "icloud.com",
    "aol.con": "aol.com", "live.con": "live.com",
    "msn.con": "msn.com", "protonmail.con": "protonmail.com",
    "gmx.con": "gmx.com",
}

# Disposable or throwaway mailbox domains. Also deliberately
# small: the well known public services, not a blocklist feed.
DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "guerrillamail.net",
    "10minutemail.com", "tempmail.com", "temp-mail.org",
    "throwaway.email", "yopmail.com", "sharklasers.com",
    "getnada.com", "maildrop.cc", "fakeinbox.com",
    "trashmail.com", "dispostable.com", "mintemail.com",
    "mohmal.com", "emailondeck.com", "spamgourmet.com",
    "mytemp.email", "burnermail.io",
}

# Free-mail domains. Normal for consumers, a matching problem
# on a B2B lead that also carries a Company.
FREE_MAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk",
    "ymail.com", "hotmail.com", "hotmail.co.uk", "outlook.com",
    "live.com", "msn.com", "icloud.com", "me.com", "aol.com",
    "protonmail.com", "proton.me", "gmx.com", "gmx.net",
    "mail.com", "yandex.com", "zoho.com",
}

# Local parts that belong to a function, not a person. They are
# often monitored by several people and rarely reply to a
# sequence. A shared inbox can be deliberate in B2B, so this
# is a warning, not an error.
ROLE_LOCAL_PARTS = {
    "info", "sales", "support", "admin", "hello", "contact",
    "office", "team", "help", "service", "services", "orders",
    "billing", "marketing", "noreply", "no-reply", "postmaster",
    "webmaster", "abuse", "enquiries", "inquiries", "careers",
    "jobs", "press", "legal", "privacy", "security",
}

# Values that mean somebody typed filler into a required field.
PLACEHOLDER_VALUES = {
    "test", "testing", "unknown", "n/a", "na", "none", "-",
    "--", "asdf", "xxx", "tbd", "placeholder", "no name",
    "not provided", "null", "undefined", "company",
    "self", "individual", "person",
}

# Lead Status values, normalised to lowercase words. The first
# set is the Salesforce default picklist (New, Working -
# Contacted, Nurturing, Closed - Converted, Closed - Not
# Converted); the rest are the common custom values orgs add.
# Unknown values warn rather than error, because the picklist
# is customisable.
OPEN_STATUSES = {
    "new", "open", "working", "working contacted",
    "contacted", "nurturing", "qualified",
    "marketing qualified", "sales qualified", "in progress",
    "attempted to contact", "connected", "follow up",
    "pending", "uncontacted", "not contacted",
}
CLOSED_STATUSES = {
    "closed converted", "closed not converted", "closed",
    "converted", "unqualified", "junk", "dead",
    "disqualified", "not qualified", "lost", "duplicate",
    "bad data", "no longer with company",
}
CONVERTED_STATUSES = {"closed converted", "converted"}
# Closed values that mean the lead was judged and rejected, so
# a Hot rating on one is a contradiction worth a look.
REJECTED_STATUSES = {
    "closed not converted", "unqualified", "junk", "dead",
    "disqualified", "not qualified", "lost",
}
RATINGS = {"hot", "warm", "cold"}

TRUE_VALUES = {"true", "yes", "y", "1", "checked", "t"}
FALSE_VALUES = {"false", "no", "n", "0", "unchecked", "f"}

# Salesforce Lead Ids are 15 or 18 characters and start with
# the Lead key prefix 00Q.
LEAD_ID_RE = re.compile(r"^00Q[A-Za-z0-9]{12}([A-Za-z0-9]{3})?$")
EMAIL_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")
PHONE_CHARS_RE = re.compile(r"^\+?[0-9\s().-]+$")
US_ZIP_RE = re.compile(r"^\d{5}(-\d{4})?$")
US_COUNTRIES = {"us", "usa", "united states",
                "united states of america", "u s", "u s a"}


class UsageError(Exception):
    pass


def normalize_value(raw):
    """Lowercase, fold underscores and hyphens to spaces, and
    collapse runs of whitespace. Used for status and rating
    matching so "Working - Contacted" and
    "working_contacted" read the same."""
    text = (raw or "").strip().lower()
    text = text.replace("_", " ").replace("-", " ")
    return re.sub(r"\s+", " ", text).strip()


def normalize_header(raw):
    """Lowercase and drop every non-alphanumeric character, so
    FirstName, first_name and "First Name" all compare equal
    once the accepted spellings are normalised the same way."""
    return re.sub(r"[^a-z0-9]", "", (raw or "").strip().lower())


def parse_bool(raw):
    """Return True, False, or None for blank or unknown.

    Salesforce exports checkbox fields as true/false in API
    exports and TRUE/FALSE or 1/0 after a spreadsheet
    round-trip. Anything else is unknown, and the audit warns
    rather than guessing, because guessing wrong on
    HasOptedOutOfEmail is a compliance problem.
    """
    text = normalize_value(raw)
    if not text:
        return None
    if text in TRUE_VALUES:
        return True
    if text in FALSE_VALUES:
        return False
    return None


def parse_date(raw):
    """Return a date or None. Accepts ISO dates and datetimes
    (Salesforce API exports CreatedDate like
    2026-12-18T10:00:00.000+0000), report formats such as
    12/18/2026 10:00 AM, and epoch seconds or milliseconds."""
    text = (raw or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{13}", text):
        text = str(int(text) // 1000)
    if re.fullmatch(r"\d{10}(\.\d+)?", text):
        try:
            return datetime.fromtimestamp(
                float(text), tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    cleaned = text.replace("T", " ").replace("Z", " ").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    # Drop a trailing timezone offset, with or without a colon
    # or a separating space, as in +0000 or +00:00.
    cleaned = re.sub(r"\s*[+-]\d{2}:?\d{2}$", "", cleaned)
    cleaned = re.sub(r"\.\d+(?=\s|$)", "", cleaned)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                "%Y-%m-%d", "%m/%d/%Y %I:%M %p",
                "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M",
                "%m/%d/%Y", "%d/%m/%Y", "%b %d, %Y",
                "%B %d, %Y", "%Y/%m/%d", "%d-%b-%Y",
                "%d %b %Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def created_cluster_key(raw):
    """Key for the bulk import check: the created timestamp
    truncated to the minute, so 10:00:12 and 10:00:47 from one
    import job cluster together but a rep creating leads all
    morning does not. Date-only values cluster by day."""
    text = (raw or "").strip()
    parsed = parse_date(text)
    if parsed is None:
        return None
    match = re.search(r"(\d{1,2}):(\d{2})", text)
    if match and ("T" in text or " " in text):
        return "%s %02d:%02d" % (parsed.isoformat(),
                                 int(match.group(1)),
                                 int(match.group(2)))
    return parsed.isoformat()


def email_problem(email):
    """Return a short problem string, or None if the address
    is syntactically plausible. This is syntax only: it cannot
    prove a mailbox exists, and does not try to."""
    text = (email or "").strip()
    if not text:
        return "blank"
    if len(text) > 254:
        return "longer than 254 characters"
    if text.count("@") != 1:
        return "does not contain exactly one @"
    local, domain = text.rsplit("@", 1)
    if not local or len(local) > 64:
        return "local part is blank or longer than 64 characters"
    if local.startswith(".") or local.endswith("."):
        return "local part starts or ends with a dot"
    if ".." in text:
        return "contains consecutive dots"
    if not EMAIL_RE.match(text):
        return "does not match a valid address shape"
    tld = domain.rsplit(".", 1)[-1]
    if len(tld) < 2 or not tld.isalpha():
        return "top level domain %r is not plausible" % tld
    return None


def split_email(email):
    text = (email or "").strip()
    if "@" not in text:
        return text.lower(), ""
    local, domain = text.rsplit("@", 1)
    return local.lower(), domain.lower()


def normalized_email(email, strip_plus=True):
    """Case-folded address, optionally with the plus tag cut.

    Plus addressing (name+shop@example.com) usually reaches the
    same inbox as name@example.com, so the two are reported as
    probable duplicates, never as certain ones.
    """
    local, domain = split_email(email)
    if strip_plus:
        local = local.split("+", 1)[0]
    if not domain:
        return local
    return local + "@" + domain


def phone_problem(phone):
    """Return a problem string or None. Accepts international
    formats: a leading +, spaces, dashes, dots and brackets.
    Checks shape and digit count only (7 to 15 digits, the
    E.164 range), never the country or carrier."""
    text = (phone or "").strip()
    if not text:
        return None
    if not PHONE_CHARS_RE.match(text):
        return "contains characters a phone number cannot have"
    digits = re.sub(r"\D", "", text)
    if len(digits) < 7:
        return "has only %d digits" % len(digits)
    if len(digits) > 15:
        return "has %d digits, past the 15 digit E.164 limit" \
            % len(digits)
    return None


def normalized_phone(phone):
    """Digits only, with a leading US country code removed, so
    +1 (415) 555-0132 and 415.555.0132 compare equal."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits


def parse_number(raw):
    """Return a float or None. Accepts currency symbols,
    thousands separators and a trailing k or m suffix, as in
    $1,200,000 and 1.2m, which is how revenue arrives after a
    spreadsheet round-trip."""
    text = (raw or "").strip().lower()
    if not text:
        return None
    text = text.replace("$", "").replace(",", "").strip()
    multiplier = 1.0
    if text.endswith("k"):
        multiplier, text = 1000.0, text[:-1].strip()
    elif text.endswith("m"):
        multiplier, text = 1000000.0, text[:-1].strip()
    try:
        return float(text) * multiplier
    except ValueError:
        return None


def website_domain(raw):
    """Return the registrable-looking domain of a Website
    value, or None when the value has no plausible domain.
    Accepts bare domains and full URLs, strips a leading www."""
    text = (raw or "").strip().lower()
    if not text or " " in text:
        return None
    if "://" not in text:
        text = "https://" + text
    host = urlparse(text).hostname or ""
    if host.startswith("www."):
        host = host[4:]
    if "." not in host or not re.fullmatch(
            r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", host):
        return None
    tld = host.rsplit(".", 1)[-1]
    if len(tld) < 2 or not tld.isalpha():
        return None
    return host


def domains_match(email_domain, site_domain):
    """True when the domains are equal or one is a subdomain
    of the other, so mail.acme.com on acme.com is fine."""
    if not email_domain or not site_domain:
        return False
    return (email_domain == site_domain
            or email_domain.endswith("." + site_domain)
            or site_domain.endswith("." + email_domain))


class Finding:
    def __init__(self, severity, code, row, lead, message, fix):
        self.severity = severity
        self.code = code
        self.row = row
        self.lead = lead
        self.message = message
        self.fix = fix

    def as_dict(self):
        return {"severity": self.severity, "code": self.code,
                "row": self.row, "lead": self.lead,
                "message": self.message, "fix": self.fix}


def lead_name(row):
    parts = [(row.get("first_name") or "").strip(),
             (row.get("last_name") or "").strip()]
    name = " ".join(part for part in parts if part)
    return name or (row.get("full_name") or "").strip()


def lead_label(row):
    email = (row.get("email") or "").strip()
    if email:
        return email
    name = lead_name(row)
    if name:
        return name
    lead_id = (row.get("lead_id") or "").strip()
    if lead_id:
        return lead_id
    return "(row %d)" % row["_row"]


def prepare(rows, opts):
    """Parse dates, statuses, ratings and checkboxes once.

    Mutates each row with _dates (field -> date or None),
    _status and _rating (normalised or None), _bools (field ->
    True, False or None) and _as_of. Returns (as_of, source).

    The as-of date defaults to the newest date in the file, so
    the same export always audits the same way. --as-of
    overrides it. Only when the file has no readable date at
    all does the tool fall back to today, and it says so.
    """
    newest = None
    for r in rows:
        r["_dates"] = {}
        for field in DATE_FIELDS:
            parsed = parse_date(r.get(field))
            r["_dates"][field] = parsed
            if parsed is not None and \
                    (newest is None or parsed > newest):
                newest = parsed
        status = normalize_value(r.get("status"))
        r["_status_raw"] = status
        r["_status"] = status if status in (
            OPEN_STATUSES | CLOSED_STATUSES) else None
        rating = normalize_value(r.get("rating"))
        r["_rating_raw"] = rating
        r["_rating"] = rating if rating in RATINGS else None
        r["_bools"] = {field: parse_bool(r.get(field))
                       for field in BOOLEAN_FIELDS}
    if opts.get("as_of") is not None:
        as_of, source = opts["as_of"], "--as-of flag"
    elif newest is not None:
        as_of = newest
        source = "newest date in file"
    else:
        as_of, source = date.today(), "today (no dates in file)"
    for r in rows:
        r["_as_of"] = as_of
        r["_as_of_source"] = source
    return as_of, source


# Finding codes that put a lead on the cleanup candidate list
# written by --cleanup-out. Converted leads are always
# excluded.
CLEANUP_CODES = {
    "invalid_email", "domain_typo", "disposable_domain",
    "duplicate_email", "unreachable_lead",
    "email_opt_out_open", "do_not_call_open",
    "never_contacted_new", "stale_open_lead",
}


def audit(rows, opts=None):
    """rows: list of dicts keyed by canonical field, with _row.

    Returns findings. Also prepares rows in place (see prepare)
    so summarize() can reuse the parsed values.
    """
    opts = dict(opts or {})
    opts.setdefault("stale_days", 90)
    opts.setdefault("new_lead_days", 7)
    opts.setdefault("bulk_threshold", 10)
    opts.setdefault("as_of", None)
    for field in FIELD_HEADERS:
        opts.setdefault("has_" + field + "_column", True)
    findings = []

    def add(sev, code, row, lead, msg, fix):
        findings.append(Finding(sev, code, row, lead, msg, fix))

    as_of, _source = prepare(rows, opts)
    has_activity_col = opts["has_last_activity_column"]

    seen_exact = {}
    seen_plus = {}
    seen_phone = {}
    seen_name_company = {}
    seen_lead_id = {}
    for r in rows:
        row = r["_row"]
        label = lead_label(r)
        email = (r.get("email") or "").strip()
        local, domain = split_email(email)
        status = r["_status"]
        rating = r["_rating"]
        is_open = status in OPEN_STATUSES
        is_closed = status in CLOSED_STATUSES
        converted = r["_bools"]["is_converted"] is True
        company = (r.get("company") or "").strip()
        name = lead_name(r)
        phone = (r.get("phone") or "").strip()
        mobile = (r.get("mobile") or "").strip()
        created = r["_dates"]["created"]
        activity = r["_dates"]["last_activity"]
        converted_date = r["_dates"]["converted_date"]

        if r.get("_extra_cells"):
            add("error", "bad_row", row, label,
                "Row has %d more cell(s) than the header; an "
                "unquoted comma has shifted the columns"
                % r["_extra_cells"],
                "Quote fields that contain commas and "
                "re-export.")

        # Salesforce required fields and record identity.
        last_name = (r.get("last_name") or "").strip()
        if opts["has_last_name_column"] and not last_name \
                and not (r.get("full_name") or "").strip():
            add("error", "missing_last_name", row, label,
                "Lead has no LastName, a required Salesforce "
                "field",
                "A lead with no last name cannot be saved or "
                "converted cleanly. Find the name, merge the "
                "record into the real lead, or delete it.")
        elif normalize_value(last_name) in PLACEHOLDER_VALUES:
            add("warning", "placeholder_last_name", row, label,
                "LastName %r is filler, not a name" % last_name,
                "Replace placeholder names before reps or "
                "personalised emails use them.")
        if opts["has_first_name_column"] and last_name and \
                not (r.get("first_name") or "").strip() and \
                not (r.get("full_name") or "").strip():
            add("warning", "missing_first_name", row, label,
                "Lead has no FirstName",
                "Personalised outreach and duplicate matching "
                "both need a first name. Fill it in or merge "
                "the record.")
        if opts["has_company_column"] and not company:
            add("error", "missing_company", row, label,
                "Lead has no Company, a required Salesforce "
                "field",
                "A lead with no company cannot convert into "
                "an account. Find the company, merge the "
                "record, or delete it.")
        elif normalize_value(company) in PLACEHOLDER_VALUES:
            add("warning", "placeholder_company", row, label,
                "Company %r is filler, not a company" % company,
                "Placeholder companies pollute account reports "
                "and break conversion. Replace it with the "
                "real company.")
        lead_id = (r.get("lead_id") or "").strip()
        if lead_id:
            if not LEAD_ID_RE.match(lead_id):
                add("warning", "invalid_lead_id", row, label,
                    "Id %r is not a Salesforce Lead Id (15 or "
                    "18 characters starting 00Q)" % lead_id,
                    "Check the export: this row may be a "
                    "contact, an account, or a spreadsheet "
                    "invention, and updates keyed on it will "
                    "fail.")
            id_key = lead_id.lower()
            if id_key in seen_lead_id:
                add("error", "duplicate_lead_id", row, label,
                    "Id %s already appears on row %d"
                    % (lead_id, seen_lead_id[id_key]),
                    "The same record exported twice inflates "
                    "every count. De-duplicate the export "
                    "before importing or reporting.")
            else:
                seen_lead_id[id_key] = row

        # Reachability: email, phone, and the two together.
        problem = email_problem(email) if email else None
        if email and problem:
            add("error", "invalid_email", row, label,
                "Email %r is not a plausible address (%s)"
                % (email, problem),
                "Fix the address from the source system or "
                "remove the lead from send lists. Syntax "
                "only: this tool cannot prove a mailbox "
                "exists.")
        if not email and not phone and not mobile:
            if opts["has_email_column"] or \
                    opts["has_phone_column"] or \
                    opts["has_mobile_column"]:
                add("error", "unreachable_lead", row, label,
                    "Lead has no email, no phone and no "
                    "mobile, so nobody can contact them",
                    "Find a contact channel, merge the record "
                    "into the real lead, or delete it. It "
                    "inflates pipeline while being unworkable.")
        elif not email and opts["has_email_column"]:
            add("warning", "missing_email", row, label,
                "Lead has no email address",
                "Sequences, matching and conversion all key "
                "on email. Add the address or accept this "
                "lead is phone-only.")
        elif email and not phone and not mobile and \
                (opts["has_phone_column"]
                 or opts["has_mobile_column"]):
            add("warning", "missing_phone", row, label,
                "Lead has neither Phone nor MobilePhone",
                "Reps cannot call this lead. Add a number "
                "or accept it is email-only.")
        for field, value, code in (
                ("phone", phone, "invalid_phone"),
                ("mobile", mobile, "invalid_mobile")):
            issue = phone_problem(value)
            if issue:
                add("warning", code, row, label,
                    "%s %r %s"
                    % ("Phone" if field == "phone"
                       else "MobilePhone", value, issue),
                    "Fix the number or clear it. Diallers "
                    "reject malformed numbers and reps stop "
                    "trusting the record.")

        # Address quality: typos, role, disposable, free-mail.
        if email and not problem:
            if domain in DOMAIN_TYPOS:
                add("warning", "domain_typo", row, label,
                    "Email domain %s looks like a typo of %s"
                    % (domain, DOMAIN_TYPOS[domain]),
                    "Confirm and fix to %s. Mail to the typo "
                    "domain bounces or goes nowhere."
                    % DOMAIN_TYPOS[domain])
            if local.split("+", 1)[0] in ROLE_LOCAL_PARTS:
                add("warning", "role_address", row, label,
                    "Email %r is a role address, not a person"
                    % email,
                    "Shared inboxes rarely reply to a "
                    "sequence. Find the named person or keep "
                    "this out of rep cadences.")
            if domain in DISPOSABLE_DOMAINS:
                add("warning", "disposable_domain", row, label,
                    "Email domain %s is a disposable mailbox "
                    "service" % domain,
                    "Throwaway addresses are not buyers. "
                    "Remove from cadences and check the form "
                    "that let it in.")
            if domain in FREE_MAIL_DOMAINS and company:
                add("warning", "free_mail_company_lead", row,
                    label,
                    "Lead at %r uses free-mail domain %s"
                    % (company, domain),
                    "A gmail.com style address on a company "
                    "lead breaks domain-based account "
                    "matching. Ask for the work address.")

        # Duplicates: exact email, plus tag, phone, name and
        # company. Exact is an error, the rest are warnings
        # because each can occasionally be legitimate.
        if email and not problem:
            exact_key = normalized_email(email, strip_plus=False)
            plus_key = normalized_email(email, strip_plus=True)
            if exact_key in seen_exact:
                add("error", "duplicate_email", row, label,
                    "Email %r already appears on row %d"
                    % (email, seen_exact[exact_key]),
                    "Merge the duplicates in Salesforce so "
                    "activity, owner and status live on one "
                    "record.")
            else:
                seen_exact[exact_key] = row
                if plus_key in seen_plus:
                    add("warning", "duplicate_plus_tag", row,
                        label,
                        "Email %r reaches the same inbox as "
                        "row %d once the plus tag is removed"
                        % (email, seen_plus[plus_key]),
                        "Plus addressing can be deliberate, so "
                        "confirm before merging.")
                else:
                    seen_plus[plus_key] = row
        phone_keys = []
        for value in (phone, mobile):
            digits = normalized_phone(value)
            if len(digits) >= 7 and not phone_problem(value):
                phone_keys.append(digits)
        dup_phone_row = None
        for digits in phone_keys:
            if digits in seen_phone:
                other_row, other_email = seen_phone[digits]
                if other_row != row and \
                        other_email != normalized_email(
                        email, strip_plus=False):
                    dup_phone_row = other_row
                    break
        if dup_phone_row is not None:
            add("warning", "duplicate_phone", row, label,
                "Phone number already appears on row %d under "
                "a different email" % dup_phone_row,
                "Same number, different email usually means "
                "one person twice, or a shared switchboard. "
                "Confirm before merging.")
        for digits in phone_keys:
            seen_phone.setdefault(
                digits,
                (row, normalized_email(email, strip_plus=False)))
        if name and company:
            nc_key = (normalize_value(name),
                      normalize_value(company))
            if nc_key in seen_name_company:
                other_row, other_email = \
                    seen_name_company[nc_key]
                if other_email != normalized_email(
                        email, strip_plus=False):
                    add("warning", "probable_duplicate", row,
                        label,
                        "Same name and company as row %d under "
                        "a different email" % other_row,
                        "Probably one person with two "
                        "addresses. Confirm and merge so reps "
                        "do not work the same lead twice.")
            else:
                seen_name_company[nc_key] = (
                    row, normalized_email(email,
                                          strip_plus=False))

        # Status, rating and conversion contradictions. These
        # are the fields list views and conversion reports
        # trust, so a contradiction here is worked or counted
        # wrong until somebody fixes the record.
        if opts["has_status_column"]:
            if not r["_status_raw"]:
                add("warning", "missing_status", row, label,
                    "Lead has no Status",
                    "Status drives every list view. Set it, "
                    "or the lead falls out of rep queues.")
            elif status is None:
                add("warning", "unknown_status", row, label,
                    "Status %r is not a Salesforce default or "
                    "common custom value"
                    % (r.get("status") or "").strip(),
                    "Custom statuses can be deliberate. "
                    "Confirm this one is, and that list views "
                    "include it, or fix the spelling.")
        if opts["has_rating_column"] and r["_rating_raw"] \
                and rating is None:
            add("warning", "unknown_rating", row, label,
                "Rating %r is not Hot, Warm or Cold"
                % (r.get("rating") or "").strip(),
                "Custom ratings can be deliberate. Confirm "
                "this one is, or fix the spelling so "
                "prioritisation views catch the lead.")
        if converted and is_open:
            add("error", "converted_open_status", row, label,
                "IsConverted is true but Status %r is still "
                "open" % (r.get("status") or "").strip(),
                "A converted lead in an open status gets "
                "worked like a fresh prospect and counted in "
                "open pipeline. Close the status or undo "
                "the conversion flag.")
        if status in CONVERTED_STATUSES and \
                opts["has_is_converted_column"] and not converted:
            add("error", "closed_converted_not_flagged", row,
                label,
                "Status is %r but IsConverted is not true"
                % (r.get("status") or "").strip(),
                "Conversion reports key on IsConverted, so "
                "this conversion is invisible. Set the flag "
                "through a real conversion, or correct the "
                "status.")
        if (converted or status in CONVERTED_STATUSES) and \
                opts["has_converted_date_column"] and \
                not (r.get("converted_date") or "").strip():
            add("error", "converted_no_date", row, label,
                "Lead is converted but ConvertedDate is blank",
                "Conversion timing reports cannot place this "
                "lead. Backfill the date from the account "
                "or opportunity it became.")
        if converted_date is not None and not converted and \
                status not in CONVERTED_STATUSES and \
                opts["has_is_converted_column"]:
            add("error", "converted_date_not_converted", row,
                label,
                "ConvertedDate is %s but the lead is not "
                "marked converted"
                % converted_date.isoformat(),
                "Either the conversion happened and "
                "IsConverted and Status are stale, or the "
                "date is wrong. Fix one side so reports "
                "agree.")
        if rating == "hot" and status in REJECTED_STATUSES:
            add("warning", "hot_rejected_lead", row, label,
                "Rating is Hot but Status %r says the lead "
                "was rejected"
                % (r.get("status") or "").strip(),
                "One of the two fields is stale. A Hot lead "
                "should be worked, a rejected lead should "
                "not top prioritisation views.")

        # Consent: opted-out and do-not-call leads in a working
        # export. The record can be valid; working it is not.
        for field in BOOLEAN_FIELDS:
            raw = (r.get(field) or "").strip()
            if raw and opts["has_" + field + "_column"] and \
                    r["_bools"][field] is None:
                add("warning", "unknown_boolean_value", row,
                    label,
                    "%s value %r is not true or false"
                    % (FIELD_LABELS[field], raw),
                    "Checkbox fields must export as true or "
                    "false. Anything else is read as unknown, "
                    "which is dangerous on consent fields.")
        if r["_bools"]["email_opt_out"] is True and is_open:
            add("warning", "email_opt_out_open", row, label,
                "HasOptedOutOfEmail is true but the lead is "
                "still in an open status",
                "Exclude this lead from every send and "
                "sequence, and check list views do not pick "
                "it up. Working an opted-out lead is a "
                "compliance problem, not a data tidy.")
        if r["_bools"]["do_not_call"] is True and is_open:
            add("warning", "do_not_call_open", row, label,
                "DoNotCall is true but the lead is still in "
                "an open status",
                "Exclude this lead from call lists and "
                "diallers. Working a do-not-call lead is a "
                "compliance problem, not a data tidy.")

        # Ownership and attribution.
        if opts["has_owner_column"] and \
                not (r.get("owner") or "").strip():
            add("warning", "missing_owner", row, label,
                "Lead has no OwnerId or owner",
                "Nobody owns the follow-up, so the lead "
                "falls out of every rep list view. Assign "
                "an owner or a queue.")
        if opts["has_lead_source_column"] and \
                not (r.get("lead_source") or "").strip():
            add("warning", "missing_lead_source", row, label,
                "Lead has no LeadSource",
                "Source reporting cannot credit the channel "
                "that produced this lead. Fill it in, "
                "especially on imported records.")

        # Website shape and website versus email domain.
        website = (r.get("website") or "").strip()
        if website:
            site_domain = website_domain(website)
            if site_domain is None:
                add("warning", "invalid_website", row, label,
                    "Website %r has no plausible domain"
                    % website,
                    "Fix the Website field. Reps and matching "
                    "tools both follow it.")
            elif email and not problem and domain and \
                    domain not in FREE_MAIL_DOMAINS and \
                    domain not in DISPOSABLE_DOMAINS and \
                    domain not in DOMAIN_TYPOS and \
                    not domains_match(domain, site_domain):
                add("warning", "website_email_mismatch", row,
                    label,
                    "Email domain %s does not match Website "
                    "domain %s" % (domain, site_domain),
                    "Either the person changed jobs, the "
                    "company association is wrong, or the "
                    "website is. Confirm before outreach "
                    "references the wrong company.")

        # Firmographics: revenue and headcount shape.
        revenue_raw = (r.get("annual_revenue") or "").strip()
        if revenue_raw:
            revenue = parse_number(revenue_raw)
            if revenue is None:
                add("warning", "invalid_annual_revenue", row,
                    label,
                    "AnnualRevenue %r is not a number"
                    % revenue_raw,
                    "Revenue segmentation skips unreadable "
                    "values. Export the raw number.")
            elif revenue < 0:
                add("warning", "negative_annual_revenue", row,
                    label,
                    "AnnualRevenue is %s, below zero"
                    % revenue_raw,
                    "Negative revenue is a data entry error "
                    "that distorts territory and scoring "
                    "rules. Fix or clear it.")
            elif revenue == 0:
                add("warning", "zero_annual_revenue", row,
                    label,
                    "AnnualRevenue is zero",
                    "Zero usually means unknown typed as a "
                    "number. Clear it so segmentation treats "
                    "the lead as unknown, not tiny.")
        employees_raw = (r.get("employees") or "").strip()
        if employees_raw:
            employees = parse_number(employees_raw)
            if employees is None:
                add("warning", "invalid_employee_count", row,
                    label,
                    "NumberOfEmployees %r is not a number"
                    % employees_raw,
                    "Headcount segmentation skips unreadable "
                    "values. Export the raw number.")
            elif employees < 0 or employees != int(employees):
                add("warning", "invalid_employee_count", row,
                    label,
                    "NumberOfEmployees is %s, not a whole "
                    "headcount" % employees_raw,
                    "Fix the headcount. Fractional or "
                    "negative employees distort scoring and "
                    "territory rules.")
            elif employees == 0:
                add("warning", "zero_employee_count", row,
                    label,
                    "NumberOfEmployees is zero",
                    "Zero usually means unknown typed as a "
                    "number. Clear it so segmentation treats "
                    "the lead as unknown, not empty.")

        # Location shape: US ZIP only, other countries have
        # their own formats this tool does not judge.
        postal = (r.get("postal_code") or "").strip()
        country = normalize_value(r.get("country"))
        if postal and country in US_COUNTRIES and \
                not US_ZIP_RE.match(postal):
            add("warning", "invalid_postal_code", row, label,
                "PostalCode %r is not a US ZIP code"
                % postal,
                "Territory assignment keys on ZIP. Fix the "
                "code or the country.")

        # Dates: shape, future dates and impossible order.
        for field in DATE_FIELDS:
            raw = (r.get(field) or "").strip()
            if not raw or not opts["has_" + field + "_column"]:
                continue
            parsed = r["_dates"][field]
            if parsed is None:
                add("warning", "invalid_date", row, label,
                    "%s value %r is not a date this tool can "
                    "read" % (FIELD_LABELS[field], raw),
                    "Export ISO dates so staleness and "
                    "conversion timing can be judged.")
            elif parsed > as_of:
                add("warning", "future_date", row, label,
                    "%s date %s is after the as-of date %s"
                    % (FIELD_LABELS[field],
                       parsed.isoformat(), as_of.isoformat()),
                    "A future date hides a stale lead or "
                    "invents a conversion. Check the source "
                    "system clock and the export.")
        if opts["has_created_column"] and \
                not (r.get("created") or "").strip():
            add("warning", "missing_created_date", row, label,
                "Lead has no CreatedDate",
                "Age, staleness and speed-to-lead reporting "
                "all need CreatedDate. Check the export "
                "includes it.")
        if created is not None and activity is not None and \
                activity < created:
            add("warning", "activity_before_created", row,
                label,
                "LastActivityDate %s is before CreatedDate "
                "%s" % (activity.isoformat(),
                        created.isoformat()),
                "Activity cannot predate the lead. One of "
                "the dates is wrong, and staleness is being "
                "judged on it.")
        modified = r["_dates"]["last_modified"]
        if created is not None and modified is not None and \
                modified < created:
            add("warning", "modified_before_created", row,
                label,
                "LastModifiedDate %s is before CreatedDate "
                "%s" % (modified.isoformat(),
                        created.isoformat()),
                "A record cannot be modified before it "
                "exists. Check for a bad import mapping.")
        if created is not None and converted_date is not None \
                and converted_date < created:
            add("error", "converted_before_created", row,
                label,
                "ConvertedDate %s is before CreatedDate %s"
                % (converted_date.isoformat(),
                   created.isoformat()),
                "A lead cannot convert before it exists. "
                "Conversion cycle reporting is wrong until "
                "one date is fixed.")
        if activity is not None and converted_date is not None \
                and activity > converted_date and converted:
            add("warning", "activity_after_conversion", row,
                label,
                "LastActivityDate %s is after ConvertedDate "
                "%s" % (activity.isoformat(),
                        converted_date.isoformat()),
                "Activity on a converted lead usually "
                "belongs on the contact or account. Check "
                "reps are not still working the lead.")

        # Staleness and speed to lead. Closed and converted
        # leads are history, not rot, so they are skipped.
        # Opted-out and do-not-call leads keep their consent
        # finding and skip silence checks: nobody should be
        # chasing them anyway.
        silenced = r["_bools"]["email_opt_out"] is True or \
            r["_bools"]["do_not_call"] is True
        stale = False
        if is_open and not converted and not silenced:
            if status == "new" and activity is None and \
                    has_activity_col and created is not None:
                age = (as_of - created).days
                if age >= opts["new_lead_days"]:
                    add("warning", "never_contacted_new", row,
                        label,
                        "Status is New, created %d days ago, "
                        "with no activity ever" % age,
                        "Speed to lead is the whole game on "
                        "New leads. Work it today, reassign "
                        "it, or close it honestly.")
                    stale = True
            elif activity is not None:
                idle = (as_of - activity).days
                if idle >= opts["stale_days"]:
                    add("warning", "stale_open_lead", row,
                        label,
                        "Open lead with no activity for %d "
                        "days (stale window %d)"
                        % (idle, opts["stale_days"]),
                        "Work it, nurture it, or close it. "
                        "Stale open leads inflate pipeline "
                        "and hide the leads worth calling.")
                    stale = True
            elif has_activity_col and created is not None:
                age = (as_of - created).days
                if age >= opts["stale_days"]:
                    add("warning", "stale_open_lead", row,
                        label,
                        "Open lead created %d days ago with "
                        "no activity ever (stale window %d)"
                        % (age, opts["stale_days"]),
                        "Work it, nurture it, or close it. "
                        "Stale open leads inflate pipeline "
                        "and hide the leads worth calling.")
                    stale = True
        if stale and rating == "hot":
            add("warning", "hot_lead_stale", row, label,
                "Rating is Hot but the lead is stale or "
                "never contacted",
                "Hot leads going cold is the most "
                "expensive rot in the org. Work it first "
                "or downgrade the rating honestly.")

    # Bulk import smell: a large block of leads created in the
    # same minute (or same day, for date-only exports) is the
    # shape of a purchased or migrated list, not organic
    # demand. One finding per block.
    if rows and opts["has_created_column"]:
        clusters = defaultdict(list)
        for r in rows:
            key = created_cluster_key(r.get("created"))
            if key is not None:
                clusters[key].append(r)
        for key in sorted(clusters):
            block = clusters[key]
            if len(block) >= opts["bulk_threshold"] and \
                    len(block) * 5 >= len(rows):
                sources = Counter(
                    (r.get("lead_source") or "").strip()
                    or "(blank)" for r in block)
                top_source, top_count = sources.most_common(1)[0]
                add("warning", "bulk_import_smell", 0, "(file)",
                    "%d leads share CreatedDate %s (%d of them "
                    "LeadSource %r), %s percent of the export"
                    % (len(block), key, top_count, top_source,
                       format(100.0 * len(block) / len(rows),
                              ".1f")),
                    "A same-minute block is an import, not "
                    "demand. Confirm the list was consented "
                    "and deduplicated before reps work it.")
    return findings


def is_converted_row(row):
    return row["_bools"]["is_converted"] is True or \
        row["_status"] in CONVERTED_STATUSES


def cleanup_candidates(rows, findings):
    """Leads to write to --cleanup-out: one entry per lead
    with the finding codes that put it there. Converted leads
    are never included. Leads with no email are included by
    name or Id, because an unreachable lead is exactly what a
    human needs to review. Nothing is sent anywhere; the file
    is a review and suppression list for a human."""
    by_row = {r["_row"]: r for r in rows}
    picked = {}
    for f in findings:
        if f.code not in CLEANUP_CODES:
            continue
        r = by_row.get(f.row)
        if r is None or is_converted_row(r):
            continue
        email = (r.get("email") or "").strip()
        key = email.lower() or lead_label(r).lower()
        entry = picked.setdefault(key, {
            "email": email,
            "lead": lead_label(r),
            "row": f.row,
            "codes": [],
        })
        if f.code not in entry["codes"]:
            entry["codes"].append(f.code)
    return [picked[k] for k in sorted(picked)]


def summarize(rows, findings, opts=None):
    opts = dict(opts or {})
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    denom = max(len(rows), 1)
    health = max(0, 100 - (100 * len(errors)
                           + 20 * len(warnings)) // denom)
    as_of = rows[0]["_as_of"] if rows else opts.get("as_of")
    as_of_source = rows[0]["_as_of_source"] if rows \
        else "no rows"

    with_email = [r for r in rows
                  if (r.get("email") or "").strip()]
    opted_out = [r for r in rows
                 if r["_bools"]["email_opt_out"] is True]
    do_not_call = [r for r in rows
                   if r["_bools"]["do_not_call"] is True]
    open_leads = [r for r in rows
                  if r["_status"] in OPEN_STATUSES]
    converted = [r for r in rows if is_converted_row(r)]
    closed = [r for r in rows
              if r["_status"] in CLOSED_STATUSES]
    mailable = [r for r in open_leads
                if (r.get("email") or "").strip()
                and not email_problem(r.get("email"))
                and r["_bools"]["email_opt_out"] is not True]
    callable_leads = [
        r for r in open_leads
        if ((r.get("phone") or "").strip()
            or (r.get("mobile") or "").strip())
        and r["_bools"]["do_not_call"] is not True]
    role = [r for r in rows
            if split_email(r.get("email"))[0].split("+", 1)[0]
            in ROLE_LOCAL_PARTS]
    disposable = [r for r in rows
                  if split_email(r.get("email"))[1]
                  in DISPOSABLE_DOMAINS]
    free_mail = [r for r in rows
                 if split_email(r.get("email"))[1]
                 in FREE_MAIL_DOMAINS]
    with_company = [r for r in rows
                    if (r.get("company") or "").strip()]
    with_owner = [r for r in rows
                  if (r.get("owner") or "").strip()]
    with_phone = [r for r in rows
                  if (r.get("phone") or "").strip()
                  or (r.get("mobile") or "").strip()]
    with_source = [r for r in rows
                   if (r.get("lead_source") or "").strip()]

    # Cleanup estimate. Mailable now is the unique valid,
    # not-opted-out addresses on open leads. After cleaning
    # removes the cleanup candidates, so the estimate is what
    # a send list built from this export could fall to once a
    # human has reviewed the candidates. It is an estimate
    # from the export, not a Salesforce report.
    mailable_emails = {normalized_email(r.get("email"),
                                        strip_plus=False)
                       for r in mailable}
    candidates = cleanup_candidates(rows, findings)
    candidate_emails = {c["email"].lower() for c in candidates
                        if c["email"]}
    after = len(mailable_emails - candidate_emails)
    reduction = None
    if mailable_emails:
        reduction = format(
            100.0 * (len(mailable_emails) - after)
            / len(mailable_emails), ".1f")

    by_code = Counter(f.code for f in findings)
    statuses = Counter(
        (r.get("status") or "").strip() or "(blank)"
        for r in rows)
    ratings = Counter(
        (r.get("rating") or "").strip() or "(blank)"
        for r in rows)
    sources = Counter((r.get("lead_source") or "").strip()
                      or "(blank)" for r in rows)
    domains = Counter(split_email(r.get("email"))[1]
                      or "(none)" for r in rows)
    return {
        "leads": len(rows),
        "errors": len(errors), "warnings": len(warnings),
        "health_score": health,
        "as_of": as_of.isoformat() if as_of else None,
        "as_of_source": as_of_source,
        "stale_days": opts.get("stale_days", 90),
        "new_lead_days": opts.get("new_lead_days", 7),
        "open_leads": len(open_leads),
        "converted_leads": len(converted),
        "closed_leads": len(closed),
        "with_email": len(with_email),
        "mailable": len(mailable),
        "callable": len(callable_leads),
        "opted_out": len(opted_out),
        "do_not_call": len(do_not_call),
        "never_contacted_new":
            by_code.get("never_contacted_new", 0),
        "stale": by_code.get("stale_open_lead", 0),
        "duplicates": by_code.get("duplicate_email", 0)
        + by_code.get("duplicate_plus_tag", 0)
        + by_code.get("duplicate_phone", 0)
        + by_code.get("probable_duplicate", 0)
        + by_code.get("duplicate_lead_id", 0),
        "role_addresses": len(role),
        "role_share_percent": format(
            100.0 * len(role) / denom, ".1f"),
        "disposable": len(disposable),
        "free_mail": len(free_mail),
        "free_mail_share_percent": format(
            100.0 * len(free_mail) / denom, ".1f"),
        "with_company": len(with_company),
        "with_owner": len(with_owner),
        "with_phone": len(with_phone),
        "with_lead_source": len(with_source),
        "cleanup_candidates": len(candidates),
        "estimated_mailable_after_cleaning": after,
        "estimated_reduction_percent": reduction,
        "by_status": dict(statuses.most_common()),
        "by_rating": dict(ratings.most_common()),
        "by_source": dict(sources.most_common()),
        "top_domains": dict(domains.most_common(5)),
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts):
    lines = []
    lines.append("salesforce-lead-doctor %s" % VERSION)
    lines.append("Leads: %d" % summary["leads"])
    lines.append("Health score: %d/100"
                 % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append("As of: %s (%s)  Stale window: %d days  "
                 "New-lead window: %d days"
                 % (summary["as_of"], summary["as_of_source"],
                    summary["stale_days"],
                    summary["new_lead_days"]))
    lines.append("")
    lines.append("Open: %d  Converted: %d  Closed: %d"
                 % (summary["open_leads"],
                    summary["converted_leads"],
                    summary["closed_leads"]))
    lines.append("With email: %d  Mailable open: %d  "
                 "Callable open: %d  Opted out: %d  "
                 "Do not call: %d"
                 % (summary["with_email"], summary["mailable"],
                    summary["callable"], summary["opted_out"],
                    summary["do_not_call"]))
    lines.append("Never-contacted New: %d  Stale open: %d  "
                 "Duplicate findings: %d"
                 % (summary["never_contacted_new"],
                    summary["stale"], summary["duplicates"]))
    lines.append("Role addresses: %d (%s percent)  "
                 "Disposable domains: %d  "
                 "Free-mail addresses: %d (%s percent)"
                 % (summary["role_addresses"],
                    summary["role_share_percent"],
                    summary["disposable"], summary["free_mail"],
                    summary["free_mail_share_percent"]))
    lines.append("With company: %d  With owner: %d  "
                 "With phone: %d  With lead source: %d"
                 % (summary["with_company"],
                    summary["with_owner"],
                    summary["with_phone"],
                    summary["with_lead_source"]))
    lines.append("")
    lines.append("Cleanup candidates: %d"
                 % summary["cleanup_candidates"])
    lines.append("Estimated mailable after cleaning: %d%s"
                 % (summary["estimated_mailable_after_cleaning"],
                    " (%s percent lower)"
                    % summary["estimated_reduction_percent"]
                    if summary["estimated_reduction_percent"]
                    is not None else ""))
    lines.append("Converted leads are never cleanup "
                 "candidates, however stale the record.")
    for title, key in (("By status:", "by_status"),
                       ("By rating:", "by_rating"),
                       ("By lead source:", "by_source"),
                       ("Top domains:", "top_domains")):
        if summary[key]:
            lines.append("")
            lines.append(title)
            for name, count in summary[key].items():
                lines.append("  %s: %d" % (name, count))
    if findings:
        lines.append("")
        lines.append("Top fixes:")
        for code, count in list(
                summary["findings_by_code"].items())[:5]:
            lines.append("  %s x%d" % (code, count))
        lines.append("")
        lines.append("Findings:")
        grouped = defaultdict(list)
        for f in findings:
            grouped[(f.severity, f.code)].append(f)
        for (sev, code), group in sorted(
                grouped.items(),
                key=lambda kv: (0 if kv[0][0] == "error" else 1,
                                -len(kv[1]), kv[0][1])):
            lines.append("[%s] %s x%d" % (sev.upper(), code,
                                           len(group)))
            shown = group if opts["verbose"] \
                else group[:opts["max_examples"]]
            for f in shown:
                where = "row %d" % f.row if f.row else "file"
                lines.append("  %s %s: %s"
                             % (where, f.lead, f.message))
                lines.append("    fix: %s" % f.fix)
            if len(group) > len(shown):
                lines.append("  ... and %d more (use --verbose)"
                             % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. This lead list is clean.")
    return "\n".join(lines) + "\n"


def render_csv(findings):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["severity", "code", "row", "lead",
                     "message", "fix"])
    for f in findings:
        writer.writerow([f.severity, f.code, f.row, f.lead,
                         f.message, f.fix])
    return buf.getvalue()


def render_cleanup_csv(candidates):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["email", "lead", "row", "reasons"])
    for c in candidates:
        writer.writerow([c["email"], c["lead"], c["row"],
                         ";".join(c["codes"])])
    return buf.getvalue()


def load_rows(path):
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            raw_text = fh.read()
    except OSError as exc:
        raise UsageError("cannot read %s: %s"
                         % (path, exc.strerror or exc))
    except UnicodeDecodeError as exc:
        raise UsageError("cannot read %s: not UTF-8 text (%s)"
                         % (path, exc))
    try:
        reader = csv.reader(io.StringIO(raw_text))
        records = list(reader)
    except csv.Error as exc:
        raise UsageError("cannot parse %s as CSV: %s"
                         % (path, exc))
    if not records:
        raise UsageError("file is empty")
    header = [h.strip() for h in records[0]]
    normalized = [normalize_header(h) for h in header]
    col_for = {}
    header_for = {}
    for field, spellings in FIELD_HEADERS.items():
        for spelling in spellings:
            key = normalize_header(spelling)
            if key in normalized:
                col_for[field] = normalized.index(key)
                header_for[field] = header[col_for[field]]
                break
    if not any(field in col_for for field in IDENTITY_FIELDS):
        raise UsageError(
            "no Id, Email, LastName or Company column found. "
            "This does not look like a Salesforce Leads "
            "export.")
    rows = []
    for idx, cells in enumerate(records[1:], start=2):
        if not any(c.strip() for c in cells):
            continue
        record = {"_row": idx,
                  "_extra_cells": max(0, len(cells) - len(header))}
        for field in FIELD_HEADERS:
            col = col_for.get(field)
            record[field] = cells[col] \
                if col is not None and col < len(cells) else ""
        rows.append(record)
    return rows, header, col_for, header_for


def positive_int(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not a whole number" % text)
    if value < 1:
        raise argparse.ArgumentTypeError(
            "must be at least 1, got %d" % value)
    return value


def as_of_date(text):
    parsed = parse_date(text)
    if parsed is None:
        raise argparse.ArgumentTypeError(
            "%r is not a date (use YYYY-MM-DD)" % text)
    return parsed


def build_parser():
    p = argparse.ArgumentParser(
        prog="salesforce-lead-doctor",
        description="Audit a Salesforce Leads CSV export "
                    "offline: invalid and mistyped addresses, "
                    "duplicates by email and phone, missing "
                    "last name, company, owner, email and "
                    "phone, converted leads in open statuses, "
                    "opted-out and do-not-call leads in a "
                    "working export, never-contacted New "
                    "leads, stale open leads, role, disposable "
                    "and free-mail addresses. No lead data "
                    "leaves the machine.")
    p.add_argument("csv_file",
                   help="Salesforce Leads CSV export path")
    p.add_argument("--format", choices=["text", "json", "csv"],
                   default="text")
    p.add_argument("--json", action="store_true",
                   help="shortcut for --format json")
    p.add_argument("--check", action="store_true",
                   help="CI gate: exit 1 when any error is found")
    p.add_argument("--strict", action="store_true",
                   help="exit 1 on warnings as well as errors")
    p.add_argument("--fail-on", choices=["error", "warning",
                                         "never"],
                   default="error")
    p.add_argument("--stale-days", type=positive_int,
                   default=90, metavar="DAYS",
                   help="days with no activity before an open "
                        "lead counts as stale (default 90, "
                        "exactly this many counts)")
    p.add_argument("--new-lead-days", type=positive_int,
                   default=7, metavar="DAYS",
                   help="days a New lead can sit with no "
                        "activity before it counts as never "
                        "contacted (default 7, exactly this "
                        "many counts)")
    p.add_argument("--bulk-threshold", type=positive_int,
                   default=10, metavar="N",
                   help="leads created in the same minute "
                        "needed to flag a bulk import smell, "
                        "when they are also at least 20 "
                        "percent of the export (default 10)")
    p.add_argument("--as-of", type=as_of_date, default=None,
                   metavar="YYYY-MM-DD",
                   help="judge staleness as of this date "
                        "(default: newest date in the file)")
    p.add_argument("--cleanup-out", "--suppress-out",
                   dest="cleanup_out", metavar="FILE",
                   help="write cleanup candidates to this CSV "
                        "for human review; nothing is sent "
                        "anywhere and converted leads are "
                        "never included")
    p.add_argument("--verbose", action="store_true",
                   help="show every finding, not just examples")
    p.add_argument("--max-examples", type=int, default=3)
    p.add_argument("--out", help="write the report to this file")
    p.add_argument("--version", action="version",
                   version="salesforce-lead-doctor " + VERSION)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    fmt = "json" if args.json else args.format
    try:
        rows, header, col_for, header_for = load_rows(
            args.csv_file)
    except UsageError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    opts = {
        "verbose": args.verbose,
        "max_examples": max(args.max_examples, 0),
        "stale_days": args.stale_days,
        "new_lead_days": args.new_lead_days,
        "bulk_threshold": args.bulk_threshold,
        "as_of": args.as_of,
    }
    for field in FIELD_HEADERS:
        opts["has_" + field + "_column"] = field in col_for
    findings = audit(rows, opts)
    summary = summarize(rows, findings, opts)
    if args.cleanup_out:
        candidates = cleanup_candidates(rows, findings)
        try:
            with open(args.cleanup_out, "w", newline="",
                      encoding="utf-8") as fh:
                fh.write(render_cleanup_csv(candidates))
        except OSError as exc:
            print("error: cannot write %s: %s"
                  % (args.cleanup_out, exc.strerror or exc),
                  file=sys.stderr)
            return 2
    if fmt == "json":
        report = json.dumps(
            {"tool": "salesforce-lead-doctor",
             "version": VERSION, "summary": summary,
             "findings": [f.as_dict() for f in findings]},
            indent=2) + "\n"
    elif fmt == "csv":
        report = render_csv(findings)
    else:
        report = render_text(summary, findings, opts)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(report)
        except OSError as exc:
            print("error: cannot write %s: %s"
                  % (args.out, exc.strerror or exc),
                  file=sys.stderr)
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
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
