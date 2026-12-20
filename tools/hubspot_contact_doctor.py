#!/usr/bin/env python3
"""Offline auditor for a HubSpot contacts CSV export.

Zero dependencies, Python 3.9 or newer, standard library only.
Reads one contact per row and reports the problems that quietly
rot a HubSpot portal: invalid and mistyped addresses, duplicate
contacts by email and by phone, missing name, company, owner and
phone, lifecycle stage and lead status values that contradict
each other, unsubscribed or opted-out contacts sitting in a
mailable export, never-engaged and stale contacts, role and
disposable addresses, free-mail addresses on company contacts,
and bad or future dates.

HubSpot will happily store all of this. Marketing contacts are
billed, sales reps work from owner and lead status, and a
sequence sent to a typo domain or an opted-out contact does
real damage before anyone notices. Paid enrichment and
verification services check mailboxes online. This tool does
the offline half they skip: duplicates, ownership, lifecycle
hygiene, consent leakage and staleness. No API key, no network:
no contact data leaves the machine.

Judgment calls, stated plainly: an exact duplicate email is an
error, the same inbox after plus-tag stripping is only a
warning because plus addressing can be deliberate. A customer
or evangelist is never put on the cleanup candidate list, no
matter how stale the record looks, because deleting a customer
to tidy a report is worse than a stale row. A free-mail address
(gmail.com and friends) is only flagged when the contact also
has a company, which is the B2B mismatch that breaks account
matching; a consumer subscriber on gmail.com is normal.
"""
import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone

VERSION = "1.0.0"

# canonical field -> accepted header spellings (lowercase, with
# underscores already turned into spaces). Covers the HubSpot
# contacts export labels (First Name, Email, Phone Number,
# Company Name, Contact owner, Lifecycle Stage, Lead Status,
# Create Date, Last Activity Date) and the snake_case shape an
# API or spreadsheet round-trip produces.
FIELD_HEADERS = {
    "email": ["email", "email address", "e mail",
              "contact email", "primary email"],
    "first_name": ["first name", "firstname"],
    "last_name": ["last name", "lastname"],
    "full_name": ["full name", "name", "contact name"],
    "phone": ["phone", "phone number", "mobile phone number",
              "mobile", "mobile number", "contact phone",
              "telephone"],
    "company": ["company", "company name",
                "associated company", "organization",
                "organisation", "account name"],
    "owner": ["contact owner", "owner", "hubspot owner",
              "assigned to", "contact owner name"],
    "lifecycle": ["lifecycle stage", "contact lifecycle stage",
                  "lifecycle", "hs lifecycle stage"],
    "lead_status": ["lead status", "hs lead status",
                    "contact lead status"],
    "created": ["create date", "created", "created at",
                "date created", "contact create date",
                "create date time"],
    "last_activity": ["last activity date", "last activity",
                      "last contacted", "last contacted date",
                      "last engagement date", "last engagement",
                      "notes last contacted"],
    "subscription": ["email subscription status",
                     "subscription status",
                     "marketing subscription status",
                     "email opt out", "opted out",
                     "opt out", "unsubscribed",
                     "marketing emails opt out",
                     "opted out of email"],
    "source": ["original source", "lead source", "source",
               "contact source", "original source type"],
}
REQUIRED_FIELDS = ["email"]
DATE_FIELDS = ["created", "last_activity"]

# Subscription headers whose value is an opt-out flag (true
# means opted out) rather than a status (subscribed means in).
OPT_OUT_FLAG_HEADERS = {
    "email opt out", "opted out", "opt out", "unsubscribed",
    "marketing emails opt out", "opted out of email",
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
# on a contact that also carries a company.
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
}

# HubSpot default lifecycle stages, normalised to lowercase
# with single spaces. MQL and SQL abbreviations are accepted
# and folded onto the long forms.
LIFECYCLE_ALIASES = {
    "subscriber": "subscriber",
    "lead": "lead",
    "marketing qualified lead": "marketing qualified lead",
    "mql": "marketing qualified lead",
    "sales qualified lead": "sales qualified lead",
    "sql": "sales qualified lead",
    "opportunity": "opportunity",
    "customer": "customer",
    "evangelist": "evangelist",
    "other": "other",
}
CUSTOMER_STAGES = {"customer", "evangelist"}
WORKING_STAGES = {"lead", "marketing qualified lead",
                  "sales qualified lead", "opportunity"}

# HubSpot default lead status values, normalised the same way.
LEAD_STATUSES = {
    "new", "open", "in progress", "open deal", "unqualified",
    "attempted to contact", "connected", "bad timing",
}
# Lead statuses that make no sense on a paying customer.
CUSTOMER_BAD_LEAD_STATUSES = {
    "new", "open", "attempted to contact", "unqualified",
    "bad timing",
}
# Lead statuses that mean sales is actively working the
# contact, which contradicts a bare subscriber stage.
ACTIVE_LEAD_STATUSES = {"in progress", "open deal", "connected"}

OPTED_OUT_VALUES = {
    "unsubscribed", "opted out", "opt out", "not subscribed",
    "unsubscribe", "suppressed", "bounced", "hard bounce",
}
SUBSCRIBED_VALUES = {
    "subscribed", "opted in", "opt in", "active", "confirmed",
    "never subscribed", "not opted out",
}
TRUE_VALUES = {"true", "yes", "y", "1"}
FALSE_VALUES = {"false", "no", "n", "0"}

EMAIL_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")
PHONE_CHARS_RE = re.compile(r"^\+?[0-9\s().-]+$")


class UsageError(Exception):
    pass


def normalize_value(raw):
    """Lowercase, fold underscores and hyphens to spaces, and
    collapse runs of whitespace. Used for stage and status
    matching so "Marketing-Qualified Lead" and
    "marketing_qualified_lead" read the same."""
    text = (raw or "").strip().lower()
    text = text.replace("_", " ").replace("-", " ")
    return re.sub(r"\s+", " ", text).strip()


def parse_subscription(raw, opt_out_flag=False):
    """Return "out", "in", or None for blank or unknown.

    When the column is an opt-out flag (for example "Marketing
    emails opt out"), true means out and false means in. When
    it is a status column, subscribed means in and unsubscribed
    means out. A bare true or false in a status column is read
    as subscribed or not subscribed, which matches how a
    spreadsheet round-trip usually writes it.
    """
    text = normalize_value(raw)
    if not text:
        return None
    if text in OPTED_OUT_VALUES:
        return "out"
    if text in SUBSCRIBED_VALUES:
        return "in"
    if text in TRUE_VALUES:
        return "out" if opt_out_flag else "in"
    if text in FALSE_VALUES:
        return "in" if opt_out_flag else "out"
    return None


def parse_date(raw):
    """Return a date or None. Accepts ISO dates and datetimes,
    common dashboard formats and epoch seconds or
    milliseconds (HubSpot exports both)."""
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
    cleaned = text.replace("T", " ").replace("Z", "").strip()
    cleaned = re.sub(r"\s+[+-]\d{2}:?\d{2}$", "", cleaned)
    cleaned = re.sub(r"\s+(AM|PM)$", "", cleaned,
                     flags=re.IGNORECASE)
    cleaned = re.sub(r"\.\d+$", "", cleaned)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                "%Y-%m-%d", "%m/%d/%Y %H:%M", "%m/%d/%Y",
                "%d/%m/%Y", "%b %d, %Y", "%B %d, %Y",
                "%Y/%m/%d"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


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


class Finding:
    def __init__(self, severity, code, row, contact, message,
                 fix):
        self.severity = severity
        self.code = code
        self.row = row
        self.contact = contact
        self.message = message
        self.fix = fix

    def as_dict(self):
        return {"severity": self.severity, "code": self.code,
                "row": self.row, "contact": self.contact,
                "message": self.message, "fix": self.fix}


def contact_label(row):
    email = (row.get("email") or "").strip()
    if email:
        return email
    name = " ".join(
        part for part in ((row.get("first_name") or "").strip(),
                          (row.get("last_name") or "").strip())
        if part) or (row.get("full_name") or "").strip()
    if name:
        return name
    return "(row %d)" % row["_row"]


def contact_name(row):
    parts = [(row.get("first_name") or "").strip(),
             (row.get("last_name") or "").strip()]
    name = " ".join(part for part in parts if part)
    return name or (row.get("full_name") or "").strip()


def prepare(rows, opts):
    """Parse dates, stages and subscription once per row.

    Mutates each row with _dates (field -> date or None),
    _lifecycle and _lead_status (normalised or None),
    _subscription ("in", "out" or None) and _as_of. Returns
    (as_of, source).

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
        lifecycle = normalize_value(r.get("lifecycle"))
        r["_lifecycle_raw"] = lifecycle
        r["_lifecycle"] = LIFECYCLE_ALIASES.get(lifecycle)
        lead_status = normalize_value(r.get("lead_status"))
        r["_lead_status_raw"] = lead_status
        r["_lead_status"] = lead_status \
            if lead_status in LEAD_STATUSES else None
        r["_subscription"] = parse_subscription(
            r.get("subscription"),
            opt_out_flag=opts.get("subscription_optout_flag",
                                  False))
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


# Finding codes that put a contact on the cleanup candidate
# list written by --cleanup-out. Customers and evangelists are
# always excluded.
CLEANUP_CODES = {
    "invalid_email", "domain_typo", "disposable_domain",
    "duplicate_email", "opted_out_contact",
    "subscriber_opted_out", "never_engaged",
    "stale_contact",
}


def audit(rows, opts=None):
    """rows: list of dicts keyed by canonical field, with _row.

    Returns findings. Also prepares rows in place (see prepare)
    so summarize() can reuse the parsed values.
    """
    opts = dict(opts or {})
    opts.setdefault("stale_days", 180)
    opts.setdefault("never_engaged_days", 30)
    opts.setdefault("bulk_threshold", 10)
    opts.setdefault("as_of", None)
    opts.setdefault("subscription_optout_flag", False)
    for field in FIELD_HEADERS:
        if field != "email":
            opts.setdefault("has_" + field + "_column", True)
    findings = []

    def add(sev, code, row, contact, msg, fix):
        findings.append(Finding(sev, code, row, contact, msg,
                                fix))

    as_of, _source = prepare(rows, opts)
    has_activity_col = opts["has_last_activity_column"]

    seen_exact = {}
    seen_plus = {}
    seen_phone = {}
    seen_name_company = {}
    for r in rows:
        row = r["_row"]
        label = contact_label(r)
        email = (r.get("email") or "").strip()
        local, domain = split_email(email)
        lifecycle = r["_lifecycle"]
        lead_status = r["_lead_status"]
        opted_out = r["_subscription"] == "out"
        company = (r.get("company") or "").strip()
        name = contact_name(r)

        if r.get("_extra_cells"):
            add("error", "bad_row", row, label,
                "Row has %d more cell(s) than the header; an "
                "unquoted comma has shifted the columns"
                % r["_extra_cells"],
                "Quote fields that contain commas and "
                "re-export.")

        # Address syntax, typos, role, disposable and free-mail
        # domains, then duplicates.
        problem = email_problem(email)
        if not email:
            add("error", "missing_email", row, label,
                "Contact has no email address",
                "A contact with no address cannot be mailed "
                "or matched to a company by domain. Find the "
                "address, merge the record into the real "
                "contact, or delete it.")
            if lifecycle == "subscriber":
                add("warning", "subscriber_no_email", row, label,
                    "Lifecycle stage is subscriber but the "
                    "contact has no email address to subscribe "
                    "with",
                    "A subscriber with no address is a broken "
                    "import or a merged-away record. Fix the "
                    "address or move the stage to other.")
        elif problem:
            add("error", "invalid_email", row, label,
                "Email %r is not a valid address (%s)"
                % (email, problem),
                "Fix the address from the source system or "
                "remove the contact. A sequence or campaign "
                "sent to it bounces, and bounces hurt the "
                "sending domain for everyone else.")
        else:
            if domain in DOMAIN_TYPOS:
                add("warning", "domain_typo", row, label,
                    "Domain %s looks like a typo of %s"
                    % (domain, DOMAIN_TYPOS[domain]),
                    "Confirm the corrected address before "
                    "changing it. Mail to the typo domain "
                    "bounces and the real person never sees "
                    "it, so the contact looks unresponsive "
                    "when they never got the message.")
            if domain in DISPOSABLE_DOMAINS:
                add("warning", "disposable_domain", row, label,
                    "Domain %s is a disposable mailbox service"
                    % domain,
                    "These inboxes are abandoned quickly and "
                    "rarely become customers. Remove the "
                    "contact unless there is real activity "
                    "on the record.")
            base_local = local.split("+", 1)[0]
            if base_local in ROLE_LOCAL_PARTS:
                add("warning", "role_address", row, label,
                    "Local part %r is a role address, not a "
                    "person" % base_local,
                    "Role inboxes are shared and rarely reply "
                    "to a sequence. Keep them only where a "
                    "shared inbox is genuinely the contact.")
            if domain in FREE_MAIL_DOMAINS and company:
                add("warning", "free_mail_company_contact", row,
                    label,
                    "Contact has company %r but a free-mail "
                    "address at %s" % (company, domain),
                    "Free-mail addresses break domain-based "
                    "company matching and usually mean a "
                    "personal inbox on a work record. Ask for "
                    "the work address or confirm the company "
                    "association by hand.")

            # Duplicates, reported both ways: exact after case
            # folding is an error, same inbox after plus-tag
            # stripping is a warning because plus addressing
            # can be deliberate.
            exact = normalized_email(email, strip_plus=False)
            plus = normalized_email(email, strip_plus=True)
            if exact in seen_exact:
                add("error", "duplicate_email", row, label,
                    "Email %s already appears on row %d "
                    "(case does not make it a different "
                    "contact)" % (exact,
                                  seen_exact[exact]["_row"]),
                    "Merge the contacts in HubSpot so owner, "
                    "lifecycle stage and activity history sit "
                    "on one record. Two records split the "
                    "history and can double-count marketing "
                    "contacts.")
            elif plus in seen_plus:
                add("warning", "duplicate_plus_tag", row, label,
                    "Email %s reaches the same inbox as row %d "
                    "once the plus tag is removed"
                    % (email, seen_plus[plus]["_row"]),
                    "Plus addressing can be deliberate, so "
                    "confirm before merging. If it is one "
                    "person, two records split activity and "
                    "ownership.")
            else:
                seen_plus.setdefault(plus, r)
            seen_exact.setdefault(exact, r)

        # Duplicate contacts by phone: same number, different
        # record. Only judged on numbers long enough to be
        # real, so short junk does not collide.
        phone = (r.get("phone") or "").strip()
        digits = normalized_phone(phone)
        if len(digits) >= 7:
            first = seen_phone.get(digits)
            if first is not None and \
                    normalized_email(first.get("email"),
                                     strip_plus=False) != \
                    normalized_email(email, strip_plus=False):
                add("warning", "duplicate_phone", row, label,
                    "Phone %s already appears on row %d (%s)"
                    % (phone, first["_row"],
                       contact_label(first)),
                    "Same number on two records usually means "
                    "one person imported twice with different "
                    "emails. Check both records and merge if "
                    "they are the same contact.")
            else:
                seen_phone.setdefault(digits, r)

        # Probable duplicate by name and company, when the
        # emails differ so the checks above stayed quiet.
        if name and company:
            key = (normalize_value(name),
                   normalize_value(company))
            first = seen_name_company.get(key)
            if first is not None and \
                    normalized_email(first.get("email"),
                                     strip_plus=False) != \
                    normalized_email(email, strip_plus=False):
                add("warning", "probable_duplicate", row, label,
                    "Name and company %r at %r already appear "
                    "on row %d (%s)"
                    % (name, company, first["_row"],
                       contact_label(first)),
                    "Same person at the same company under "
                    "two emails splits activity and ownership. "
                    "Merge, keeping the address they reply "
                    "from.")
            else:
                seen_name_company.setdefault(key, r)

        # Missing and placeholder identity fields. An absent
        # column switches its check off; a present column with
        # blank values is the finding.
        if opts["has_first_name_column"] or \
                opts["has_last_name_column"] or \
                opts["has_full_name_column"]:
            if not name:
                add("warning", "missing_name", row, label,
                    "Contact has no name",
                    "A nameless contact cannot be personalised "
                    "or recognised in a list view. Backfill "
                    "the name from the source or merge the "
                    "record away.")
            elif normalize_value(name) in PLACEHOLDER_VALUES:
                add("warning", "placeholder_name", row, label,
                    "Name %r is placeholder filler, not a name"
                    % name,
                    "Placeholder names leak into personalised "
                    "emails. Replace with the real name or "
                    "blank it and treat the record as "
                    "incomplete.")
        if opts["has_company_column"]:
            if not company:
                add("warning", "missing_company", row, label,
                    "Contact has no company",
                    "Without a company the contact cannot be "
                    "matched to an account, and account-based "
                    "lists and reports miss them. Associate "
                    "the company or confirm they are a "
                    "consumer contact.")
            elif normalize_value(company) in PLACEHOLDER_VALUES:
                add("warning", "placeholder_company", row, label,
                    "Company %r is placeholder filler, not a "
                    "company" % company,
                    "Placeholder companies pollute account "
                    "reports. Replace with the real company "
                    "or clear the field.")
        if opts["has_owner_column"] and \
                not (r.get("owner") or "").strip():
            add("warning", "missing_owner", row, label,
                "Contact has no owner",
                "An unowned contact gets no follow-up and "
                "falls out of every rep's list view. Assign "
                "an owner or route it through a round-robin "
                "workflow.")

        # Phone presence and shape.
        if opts["has_phone_column"]:
            if not phone:
                add("warning", "missing_phone", row, label,
                    "Contact has no phone number",
                    "No number means no call task can be "
                    "worked. Backfill from the source system "
                    "if sales is expected to call this "
                    "contact.")
            else:
                p_problem = phone_problem(phone)
                if p_problem:
                    add("warning", "invalid_phone", row, label,
                        "Phone %r %s" % (phone, p_problem),
                        "Store numbers in international format, "
                        "for example +44 20 7946 0958, so call "
                        "tasks and diallers do not fail or "
                        "reach a stranger.")

        # Lifecycle stage and lead status: missing, unknown,
        # and contradictions between the two.
        if opts["has_lifecycle_column"]:
            if not r["_lifecycle_raw"]:
                add("warning", "missing_lifecycle", row, label,
                    "Contact has no lifecycle stage",
                    "Stage drives list membership, reporting "
                    "and marketing contact billing. Set the "
                    "stage so the contact is counted and "
                    "worked correctly.")
            elif lifecycle is None:
                add("warning", "unknown_lifecycle", row, label,
                    "Lifecycle stage %r is not a HubSpot "
                    "default stage" % (r.get("lifecycle") or "")
                    .strip(),
                    "Custom stages are fine, but check this "
                    "is a deliberate custom value and not a "
                    "typo that splits reporting in two.")
        if opts["has_lead_status_column"]:
            if r["_lead_status_raw"] and lead_status is None:
                add("warning", "unknown_lead_status", row, label,
                    "Lead status %r is not a HubSpot default "
                    "lead status" % (r.get("lead_status") or "")
                    .strip(),
                    "Check for a typo or a stale custom value "
                    "so rep list views filter the same way "
                    "everywhere.")
            elif not r["_lead_status_raw"] and \
                    lifecycle in WORKING_STAGES:
                add("warning", "missing_lead_status", row, label,
                    "Lifecycle stage is %s but lead status is "
                    "blank" % lifecycle,
                    "A worked lead with no lead status is "
                    "invisible in rep queues. Set the status "
                    "so the next action is obvious.")
        if lifecycle in CUSTOMER_STAGES and \
                lead_status in CUSTOMER_BAD_LEAD_STATUSES:
            add("error", "customer_lead_contradiction", row,
                label,
                "Lifecycle stage is %s but lead status is %r"
                % (lifecycle, lead_status),
                "A paying customer still marked as a new or "
                "unqualified lead will be worked like a cold "
                "prospect and counted wrong in pipeline "
                "reports. Clear or update the lead status.")
        elif lifecycle == "subscriber" and \
                lead_status in ACTIVE_LEAD_STATUSES:
            add("warning", "subscriber_active_lead", row, label,
                "Lifecycle stage is subscriber but lead status "
                "%r means sales is actively working this "
                "contact" % lead_status,
                "One of the two fields is stale. If sales is "
                "working them, move the stage to lead or "
                "beyond so reporting agrees.")
        elif lifecycle in WORKING_STAGES and \
                lead_status == "unqualified":
            add("warning", "unqualified_working_lead", row,
                label,
                "Lifecycle stage is %s but lead status is "
                "unqualified" % lifecycle,
                "An unqualified contact still sitting in a "
                "working stage inflates the funnel. Move "
                "the stage back or record why they were "
                "disqualified.")

        # Subscription and opt-out leakage.
        if opts["has_subscription_column"]:
            raw_sub = (r.get("subscription") or "").strip()
            if raw_sub and r["_subscription"] is None:
                add("warning", "unknown_subscription_value", row,
                    label,
                    "Subscription value %r is not a value this "
                    "tool recognises" % raw_sub,
                    "Use a plain subscribed or unsubscribed "
                    "value so list filters read the flag the "
                    "same way everywhere.")
            if opted_out:
                if lifecycle == "subscriber":
                    add("error", "subscriber_opted_out", row,
                        label,
                        "Lifecycle stage is subscriber but the "
                        "contact has unsubscribed or opted out "
                        "of email",
                        "This contact is in the mailable pool "
                        "by stage and out of it by consent. "
                        "Exclude them from sends and move the "
                        "stage so lists stop picking them up.")
                else:
                    add("warning", "opted_out_contact", row,
                        label,
                        "Contact has unsubscribed or opted out "
                        "of email but is in this export",
                        "Exclude opted-out contacts from "
                        "campaigns and sequences, and check "
                        "whether they still count as marketing "
                        "contacts you are billed for.")

        # Dates: shape, future dates and impossible order.
        for field in DATE_FIELDS:
            raw = (r.get(field) or "").strip()
            if not raw or not opts["has_" + field + "_column"]:
                continue
            parsed = r["_dates"][field]
            if parsed is None:
                add("warning", "invalid_date", row, label,
                    "%s value %r is not a date this tool can "
                    "read" % (field.replace("_", " "), raw),
                    "Export ISO dates so staleness can be "
                    "judged.")
            elif parsed > as_of:
                add("warning", "future_date", row, label,
                    "%s date %s is after the as-of date %s"
                    % (field.replace("_", " "),
                       parsed.isoformat(), as_of.isoformat()),
                    "A future activity date hides a stale "
                    "contact. Check the export timezone and "
                    "any hand-edited dates.")
        created = r["_dates"]["created"]
        last_activity = r["_dates"]["last_activity"]
        if opts["has_created_column"] and created is None and \
                not (r.get("created") or "").strip():
            add("warning", "missing_create_date", row, label,
                "Contact has no create date, so its age cannot "
                "be judged",
                "Without a create date a new contact looks "
                "the same as an old silent one. Re-export "
                "with the create date filled.")
        if created is not None and last_activity is not None \
                and last_activity < created:
            add("warning", "activity_before_create", row, label,
                "Last activity date %s is before the create "
                "date %s" % (last_activity.isoformat(),
                             created.isoformat()),
                "The dates were merged from another record "
                "or edited. Activity history on the wrong "
                "contact distorts every staleness report.")

        # Engagement: never engaged and stale. Opted-out
        # contacts are already flagged above, so silence
        # findings apply to contacts still in the pool.
        if has_activity_col and not opted_out:
            age = (as_of - created).days \
                if created is not None else None
            if last_activity is None:
                if age is None or \
                        age >= opts["never_engaged_days"]:
                    detail = ("created %d days before the "
                              "as-of date with no activity "
                              "ever" % age) if age is not None \
                        else "has no activity date and no " \
                             "create date to judge age by"
                    add("warning", "never_engaged", row, label,
                        "Contact %s" % detail,
                        "A contact nobody has ever touched is "
                        "either a bad import or a follow-up "
                        "that never happened. Work it, nurture "
                        "it, or remove it from the marketing "
                        "pool.")
            else:
                stale = (as_of - last_activity).days
                if stale >= opts["stale_days"]:
                    add("warning", "stale_contact", row, label,
                        "Last activity was %s, %d days before "
                        "the as-of date (window %d days)"
                        % (last_activity.isoformat(), stale,
                           opts["stale_days"]),
                        "Stale contacts drag down engagement "
                        "rates and may still count as marketing "
                        "contacts. Re-engage, hand to sales for "
                        "a check-in, or archive the record.")

    # Bulk import smell: many contacts created on one day from
    # one source. One finding per group, not per contact.
    if opts["has_created_column"] and opts["has_source_column"]:
        groups = defaultdict(list)
        for r in rows:
            created = r["_dates"]["created"]
            source = (r.get("source") or "").strip()
            if created is not None and source:
                groups[(created, source)].append(r)
        threshold = max(opts["bulk_threshold"], 1)
        for (created, source), members in sorted(
                groups.items()):
            share = len(members) / max(len(rows), 1)
            if len(members) >= threshold and share >= 0.2:
                first = members[0]
                add("warning", "bulk_import_smell",
                    first["_row"], contact_label(first),
                    "%d contacts (%.0f percent of this export) "
                    "were created on %s from source %r"
                    % (len(members), share * 100,
                       created.isoformat(), source),
                    "A same-day same-source block usually "
                    "means a purchased or migrated list. "
                    "Check consent proof and data quality "
                    "for the block before mailing or "
                    "sequencing it.")

    return findings


def cleanup_candidates(rows, findings):
    """Contacts to write to --cleanup-out: one entry per email
    with the finding codes that put it there. Customers and
    evangelists are never included, and neither are contacts
    with no email to act on. Nothing is sent anywhere; the
    file is a review list for a human."""
    by_row = {r["_row"]: r for r in rows}
    picked = {}
    for f in findings:
        if f.code not in CLEANUP_CODES:
            continue
        r = by_row.get(f.row)
        if r is None:
            continue
        email = (r.get("email") or "").strip()
        if not email or r["_lifecycle"] in CUSTOMER_STAGES:
            continue
        key = email.lower()
        entry = picked.setdefault(
            key, {"email": email, "row": f.row, "codes": []})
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
    as_of_source = rows[0]["_as_of_source"] if rows else "no rows"

    with_email = [r for r in rows
                  if (r.get("email") or "").strip()]
    opted_out = [r for r in rows if r["_subscription"] == "out"]
    mailable = [r for r in with_email
                if r["_subscription"] != "out"
                and not email_problem(r.get("email"))]
    customers = [r for r in rows
                 if r["_lifecycle"] in CUSTOMER_STAGES]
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
                  if (r.get("phone") or "").strip()]

    # Cleanup estimate. Mailable now is the unique valid,
    # not-opted-out addresses. After cleaning removes the
    # cleanup candidates, so the estimate is what a send list
    # built from this export could fall to once a human has
    # reviewed the candidates. It is an estimate from this
    # export, not a HubSpot invoice.
    mailable_emails = {normalized_email(r.get("email"),
                                        strip_plus=False)
                       for r in mailable}
    candidates = cleanup_candidates(rows, findings)
    candidate_emails = {c["email"].lower() for c in candidates}
    after = len(mailable_emails - candidate_emails)
    reduction = None
    if mailable_emails:
        reduction = format(
            100.0 * (len(mailable_emails) - after)
            / len(mailable_emails), ".1f")

    by_code = Counter(f.code for f in findings)
    lifecycles = Counter(r["_lifecycle"] or "(blank or unknown)"
                         for r in rows)
    sources = Counter((r.get("source") or "").strip()
                      or "(blank)" for r in rows)
    domains = Counter(split_email(r.get("email"))[1]
                      or "(none)" for r in rows)
    return {
        "contacts": len(rows),
        "errors": len(errors), "warnings": len(warnings),
        "health_score": health,
        "as_of": as_of.isoformat() if as_of else None,
        "as_of_source": as_of_source,
        "stale_days": opts.get("stale_days", 180),
        "never_engaged_days": opts.get("never_engaged_days", 30),
        "with_email": len(with_email),
        "mailable": len(mailable),
        "opted_out": len(opted_out),
        "customers": len(customers),
        "never_engaged": by_code.get("never_engaged", 0),
        "stale": by_code.get("stale_contact", 0),
        "duplicates": by_code.get("duplicate_email", 0)
        + by_code.get("duplicate_plus_tag", 0)
        + by_code.get("duplicate_phone", 0)
        + by_code.get("probable_duplicate", 0),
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
        "cleanup_candidates": len(candidates),
        "estimated_mailable_after_cleaning": after,
        "estimated_reduction_percent": reduction,
        "by_lifecycle": dict(lifecycles.most_common()),
        "by_source": dict(sources.most_common()),
        "top_domains": dict(domains.most_common(5)),
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts):
    lines = []
    lines.append("hubspot-contact-doctor %s" % VERSION)
    lines.append("Contacts: %d" % summary["contacts"])
    lines.append("Health score: %d/100" % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append("As of: %s (%s)  Stale window: %d days  "
                 "Never-engaged minimum age: %d days"
                 % (summary["as_of"], summary["as_of_source"],
                    summary["stale_days"],
                    summary["never_engaged_days"]))
    lines.append("")
    lines.append("With email: %d  Mailable: %d  Opted out: %d  "
                 "Customers: %d"
                 % (summary["with_email"], summary["mailable"],
                    summary["opted_out"], summary["customers"]))
    lines.append("Never engaged: %d  Stale: %d  "
                 "Duplicate findings: %d"
                 % (summary["never_engaged"], summary["stale"],
                    summary["duplicates"]))
    lines.append("Role addresses: %d (%s percent)  "
                 "Disposable domains: %d  "
                 "Free-mail addresses: %d (%s percent)"
                 % (summary["role_addresses"],
                    summary["role_share_percent"],
                    summary["disposable"], summary["free_mail"],
                    summary["free_mail_share_percent"]))
    lines.append("With company: %d  With owner: %d  "
                 "With phone: %d"
                 % (summary["with_company"],
                    summary["with_owner"],
                    summary["with_phone"]))
    lines.append("")
    lines.append("Cleanup candidates: %d"
                 % summary["cleanup_candidates"])
    lines.append("Estimated mailable after cleaning: %d%s"
                 % (summary["estimated_mailable_after_cleaning"],
                    " (%s percent lower)"
                    % summary["estimated_reduction_percent"]
                    if summary["estimated_reduction_percent"]
                    is not None else ""))
    lines.append("Customers and evangelists are never cleanup "
                 "candidates, however stale the record.")
    if summary["by_lifecycle"]:
        lines.append("")
        lines.append("By lifecycle stage:")
        for stage, count in summary["by_lifecycle"].items():
            lines.append("  %s: %d" % (stage, count))
    if summary["by_source"]:
        lines.append("")
        lines.append("By source:")
        for source, count in summary["by_source"].items():
            lines.append("  %s: %d" % (source, count))
    if summary["top_domains"]:
        lines.append("")
        lines.append("Top domains:")
        for domain, count in summary["top_domains"].items():
            lines.append("  %s: %d" % (domain, count))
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
                             % (where, f.contact, f.message))
                lines.append("    fix: %s" % f.fix)
            if len(group) > len(shown):
                lines.append("  ... and %d more (use --verbose)"
                             % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. This contact list is clean.")
    return "\n".join(lines) + "\n"


def render_csv(findings):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["severity", "code", "row", "contact",
                     "message", "fix"])
    for f in findings:
        writer.writerow([f.severity, f.code, f.row, f.contact,
                         f.message, f.fix])
    return buf.getvalue()


def render_cleanup_csv(candidates):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["email", "row", "reasons"])
    for c in candidates:
        writer.writerow([c["email"], c["row"],
                         ";".join(c["codes"])])
    return buf.getvalue()


def load_rows(path):
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            raw_text = fh.read()
    except OSError as exc:
        raise UsageError("cannot read %s: %s"
                         % (path, exc.strerror or exc))
    reader = csv.reader(io.StringIO(raw_text))
    try:
        header = next(reader)
    except StopIteration:
        raise UsageError("file is empty")
    header = [h.strip() for h in header]
    lower = [h.lower().replace("_", " ") for h in header]
    col_for = {}
    header_for = {}
    for field, spellings in FIELD_HEADERS.items():
        for spelling in spellings:
            if spelling in lower:
                col_for[field] = lower.index(spelling)
                header_for[field] = spelling
                break
    missing = [f for f in REQUIRED_FIELDS if f not in col_for]
    if missing:
        raise UsageError(
            "missing required column(s): %s. This does not look "
            "like a HubSpot contacts export."
            % ", ".join(missing))
    rows = []
    for idx, cells in enumerate(reader, start=2):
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
        prog="hubspot-contact-doctor",
        description="Audit a HubSpot contacts CSV export "
                    "offline: invalid and mistyped addresses, "
                    "duplicates by email and phone, missing "
                    "name, company, owner and phone, "
                    "lifecycle and lead status contradictions, "
                    "opted-out contacts in a mailable export, "
                    "never-engaged and stale contacts, role, "
                    "disposable and free-mail addresses. No "
                    "contact data leaves the machine.")
    p.add_argument("csv_file",
                   help="HubSpot contacts CSV export path")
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
                   default=180, metavar="DAYS",
                   help="days with no activity before a "
                        "contact counts as stale (default "
                        "180, exactly this many counts)")
    p.add_argument("--never-engaged-days", type=positive_int,
                   default=30, metavar="DAYS",
                   help="minimum contact age before no "
                        "activity ever counts as never engaged "
                        "(default 30, so a contact created "
                        "yesterday is not judged yet)")
    p.add_argument("--bulk-threshold", type=positive_int,
                   default=10, metavar="N",
                   help="same-day same-source contacts needed "
                        "to flag a bulk import smell, when "
                        "they are also at least 20 percent of "
                        "the export (default 10)")
    p.add_argument("--as-of", type=as_of_date, default=None,
                   metavar="YYYY-MM-DD",
                   help="judge staleness as of this date "
                        "(default: newest date in the file)")
    p.add_argument("--cleanup-out", "--suppress-out",
                   dest="cleanup_out", metavar="FILE",
                   help="write cleanup candidates to this CSV "
                        "for human review; nothing is sent "
                        "anywhere and customers are never "
                        "included")
    p.add_argument("--verbose", action="store_true",
                   help="show every finding, not just examples")
    p.add_argument("--max-examples", type=int, default=3)
    p.add_argument("--out", help="write the report to this file")
    p.add_argument("--version", action="version",
                   version="hubspot-contact-doctor " + VERSION)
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
        "never_engaged_days": args.never_engaged_days,
        "bulk_threshold": args.bulk_threshold,
        "as_of": args.as_of,
        "subscription_optout_flag":
            header_for.get("subscription")
            in OPT_OUT_FLAG_HEADERS,
    }
    for field in FIELD_HEADERS:
        if field != "email":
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
            {"tool": "hubspot-contact-doctor",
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
