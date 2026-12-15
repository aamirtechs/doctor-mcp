#!/usr/bin/env python3
"""Offline auditor for a Klaviyo list, segment or profile CSV export.

Zero dependencies, Python 3.9 or newer, standard library only.
Reads one profile per row and reports the problems that hurt
deliverability and inflate the bill before the next send:
invalid and mistyped addresses, duplicates, suppressed profiles
still marked mailable, missing consent, never-engaged and
unengaged profiles, role and disposable addresses, repeated
bounces, phones with no SMS consent, and bulk-import smells.

Klaviyo has no pre-send validation and suppresses only after a
hard bounce or repeated soft bounces, so a bad address is found
by sending to it. Paid verification services check mailboxes
online. This tool does the offline half they skip: consent,
engagement, duplicates, suppression leakage and billing impact.
No API key, no network: no email address leaves the machine.

Engagement judgment: an open is weak evidence since Apple Mail
Privacy Protection pre-fetches mail and records machine opens.
Clicks and orders are weighted higher in this tool. A profile
with an order is a buyer and is never put on the suppression
candidate list, however old the order is.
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
# underscores already turned into spaces). Covers the snake_case
# export shape and the Klaviyo dashboard profile export labels.
FIELD_HEADERS = {
    "email": ["email", "email address", "e mail"],
    "first_name": ["first name", "firstname"],
    "last_name": ["last name", "lastname"],
    "phone": ["phone", "phone number", "mobile", "sms number"],
    "consent": ["consent", "can receive email",
                "can receive email marketing",
                "email consent", "email marketing consent",
                "subscribed", "email subscribed",
                "accepts email marketing"],
    "sms_consent": ["sms consent", "can receive sms",
                    "can receive sms marketing",
                    "sms marketing consent", "sms subscribed",
                    "accepts sms marketing"],
    "suppressed": ["suppressed", "is suppressed",
                   "email suppressed", "suppression status"],
    "suppression_reason": ["suppression reason",
                           "suppressed reason",
                           "suppression type"],
    "created": ["created", "created at", "date created",
                "profile created", "signup date",
                "subscribed at", "date added"],
    "last_open": ["last open", "last opened",
                  "last open date", "last email open",
                  "last opened email"],
    "last_click": ["last click", "last clicked",
                   "last click date", "last email click",
                   "last clicked email"],
    "last_order": ["last order", "last order date",
                   "last purchase", "last purchase date",
                   "placed order last"],
    "emails_received": ["emails received", "received email count",
                        "emails sent", "received count",
                        "total emails received"],
    "bounce_count": ["bounce count", "bounces",
                     "total bounces", "soft bounce count"],
    "last_bounce": ["last bounce", "last bounce date",
                    "last bounced", "bounced email last"],
    "source": ["source", "signup source", "profile source",
               "origin", "acquisition source"],
}
REQUIRED_FIELDS = ["email"]
DATE_FIELDS = ["created", "last_open", "last_click",
               "last_order", "last_bounce"]

# Obvious typos of common mailbox domains, mapped to the domain
# the person almost certainly meant. Deliberately small and
# conservative: only spellings with no plausible legitimate use.
DOMAIN_TYPOS = {
    "gmial.com": "gmail.com", "gamil.com": "gmail.com",
    "gnail.com": "gmail.com", "gmal.com": "gmail.com",
    "gmail.con": "gmail.com", "gmail.cm": "gmail.com",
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

# Local parts that belong to a function, not a person. They are
# often monitored by several people, rarely click, and complain
# at higher rates. B2B lists may keep them on purpose.
ROLE_LOCAL_PARTS = {
    "info", "sales", "support", "admin", "hello", "contact",
    "office", "team", "help", "service", "services", "orders",
    "billing", "marketing", "noreply", "no-reply", "postmaster",
    "webmaster", "abuse", "enquiries", "inquiries", "careers",
    "jobs", "press", "legal", "privacy", "security",
}

TRUE_VALUES = {"true", "yes", "y", "1", "subscribed",
               "suppressed", "can receive", "opted in",
               "opt in", "consented"}
FALSE_VALUES = {"false", "no", "n", "0", "unsubscribed",
                "not suppressed", "cannot receive",
                "opted out", "opt out", "never subscribed"}

EMAIL_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")
PHONE_CHARS_RE = re.compile(r"^\+?[0-9\s().-]+$")


class UsageError(Exception):
    pass


def parse_bool(raw):
    """Return True, False, or None for blank or unknown."""
    text = (raw or "").strip().lower()
    if not text:
        return None
    if text in TRUE_VALUES:
        return True
    if text in FALSE_VALUES:
        return False
    return None


def parse_date(raw):
    """Return a date or None. Accepts ISO dates and datetimes,
    common dashboard formats and epoch seconds."""
    text = (raw or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{10}(\.\d+)?", text):
        try:
            return datetime.fromtimestamp(
                float(text), tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    cleaned = text.replace("T", " ").replace("Z", "").strip()
    cleaned = re.sub(r"\s+[+-]\d{2}:?\d{2}$", "", cleaned)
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


def parse_count(raw):
    """Return (int or None, ok). Blank is (None, True)."""
    text = (raw or "").strip().replace(",", "")
    if not text:
        return None, True
    try:
        value = int(float(text))
    except ValueError:
        return None, False
    if float(text) != value or value < 0:
        return None, False
    return value, True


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


class Finding:
    def __init__(self, severity, code, row, profile, message,
                 fix):
        self.severity = severity
        self.code = code
        self.row = row
        self.profile = profile
        self.message = message
        self.fix = fix

    def as_dict(self):
        return {"severity": self.severity, "code": self.code,
                "row": self.row, "profile": self.profile,
                "message": self.message, "fix": self.fix}


def profile_label(row):
    email = (row.get("email") or "").strip()
    if email:
        return email
    return "(row %d)" % row["_row"]


def prepare(rows, opts):
    """Parse booleans, dates and counts once per row.

    Mutates each row with _consent, _sms_consent, _suppressed
    (True, False or None), _dates (field -> date or None),
    _received, _bounces and _as_of. Returns (as_of, source).

    The as-of date defaults to the newest date in the file, so
    the same export always audits the same way. --as-of
    overrides it. Only when the file has no readable date at
    all does the tool fall back to today, and it says so.
    """
    newest = None
    for r in rows:
        r["_consent"] = parse_bool(r.get("consent"))
        r["_sms_consent"] = parse_bool(r.get("sms_consent"))
        suppressed = parse_bool(r.get("suppressed"))
        if suppressed is None and \
                (r.get("suppressed") or "").strip():
            # A non-empty value that is not a known false, for
            # example "hard bounce", still means suppressed.
            suppressed = True
        r["_suppressed"] = suppressed
        r["_dates"] = {}
        for field in DATE_FIELDS:
            parsed = parse_date(r.get(field))
            r["_dates"][field] = parsed
            if parsed is not None and \
                    (newest is None or parsed > newest):
                newest = parsed
        r["_received"], r["_received_ok"] = parse_count(
            r.get("emails_received"))
        r["_bounces"], r["_bounces_ok"] = parse_count(
            r.get("bounce_count"))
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


def engagement_state(row, opts):
    """Classify one profile's engagement.

    Returns a dict with last_strong (newest click or order),
    last_any (newest open, click or order), age_days (from
    created to as-of, or None), is_buyer, never_engaged and
    unengaged booleans. Thresholds are inclusive: exactly
    --min-received received and exactly --unengaged-days old
    or stale both count. A profile created inside the window
    with no engagement is too new to judge and is never
    flagged. A buyer (any order on record) is never a
    suppression candidate, whatever this returns.
    """
    dates = row["_dates"]
    strong = [d for d in (dates["last_click"],
                          dates["last_order"]) if d]
    any_eng = [d for d in (dates["last_open"],
                           dates["last_click"],
                           dates["last_order"]) if d]
    last_strong = max(strong) if strong else None
    last_any = max(any_eng) if any_eng else None
    created = dates["created"]
    age = (row["_as_of"] - created).days \
        if created is not None else None
    received = row["_received"]
    window = opts["unengaged_days"]
    too_new = age is not None and age < window
    never = False
    if last_any is None and not too_new:
        if received is not None:
            never = received >= opts["min_received"]
        elif age is not None:
            # No received count in the export: an old profile
            # with no engagement of any kind is the best
            # available signal, and it is labelled as such.
            never = age >= window
    unengaged = False
    if last_any is not None and not never:
        stale_days = (row["_as_of"] - last_any).days
        received_ok = received is None or received >= 1
        unengaged = stale_days >= window and received_ok \
            and not too_new
    return {
        "last_strong": last_strong, "last_any": last_any,
        "age_days": age, "too_new": too_new,
        "is_buyer": dates["last_order"] is not None,
        "never_engaged": never, "unengaged": unengaged,
    }


# Finding codes that put a profile on the suppression candidate
# list written by --suppress-out. Buyers are always excluded.
SUPPRESS_CODES = {
    "invalid_email", "domain_typo", "never_engaged",
    "unengaged", "disposable_domain", "missing_consent",
    "bounce_limit_mailable",
}


def audit(rows, opts=None):
    """rows: list of dicts keyed by canonical field, with _row.

    Returns findings. Also prepares rows in place (see prepare)
    so summarize() can reuse the parsed values.
    """
    opts = dict(opts or {})
    opts.setdefault("unengaged_days", 90)
    opts.setdefault("min_received", 5)
    opts.setdefault("bulk_threshold", 10)
    opts.setdefault("as_of", None)
    for field in ("consent", "sms_consent", "suppressed",
                  "suppression_reason", "created", "last_open",
                  "last_click", "last_order", "emails_received",
                  "bounce_count", "last_bounce", "phone",
                  "source"):
        opts.setdefault("has_" + field + "_column", True)
    findings = []

    def add(sev, code, row, profile, msg, fix):
        findings.append(Finding(sev, code, row, profile, msg,
                                fix))

    as_of, _source = prepare(rows, opts)
    has_engagement_cols = opts["has_last_open_column"] or \
        opts["has_last_click_column"] or \
        opts["has_last_order_column"]

    seen_exact = {}
    seen_plus = {}
    for r in rows:
        row = r["_row"]
        label = profile_label(r)
        email = (r.get("email") or "").strip()
        local, domain = split_email(email)
        consent = r["_consent"]
        suppressed = r["_suppressed"] is True
        state = engagement_state(r, opts)
        r["_state"] = state

        if r.get("_extra_cells"):
            add("error", "bad_row", row, label,
                "Row has %d more cell(s) than the header; an "
                "unquoted comma has shifted the columns"
                % r["_extra_cells"],
                "Quote fields that contain commas and "
                "re-export.")

        # Address syntax, typos, role and disposable domains.
        problem = email_problem(email)
        if not email:
            add("error", "missing_email", row, label,
                "Profile has no email address",
                "A profile with no address cannot be mailed "
                "but can still count as an active profile. "
                "Merge it into the real profile or suppress "
                "it.")
        elif problem:
            add("error", "invalid_email", row, label,
                "Email %r is not a valid address (%s)"
                % (email, problem),
                "Fix the address from the source system or "
                "suppress the profile. Klaviyo finds this "
                "only by bouncing, and bounces hurt the "
                "sender reputation for the whole list.")
        else:
            if domain in DOMAIN_TYPOS:
                add("warning", "domain_typo", row, label,
                    "Domain %s looks like a typo of %s"
                    % (domain, DOMAIN_TYPOS[domain]),
                    "Confirm the corrected address with the "
                    "customer before changing it. Mailing the "
                    "typo domain bounces, and the real person "
                    "never sees the mail.")
            if domain in DISPOSABLE_DOMAINS:
                add("warning", "disposable_domain", row, label,
                    "Domain %s is a disposable mailbox service"
                    % domain,
                    "These inboxes are abandoned quickly and "
                    "rarely buy. Suppress unless the profile "
                    "has orders or clicks.")
            base_local = local.split("+", 1)[0]
            if base_local in ROLE_LOCAL_PARTS:
                add("warning", "role_address", row, label,
                    "Local part %r is a role address, not a "
                    "person" % base_local,
                    "Role inboxes are shared, rarely click and "
                    "complain more. Keep them only where the "
                    "list is genuinely B2B.")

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
                    "profile)" % (exact,
                                  seen_exact[exact]["_row"]),
                    "Merge the profiles in Klaviyo so consent, "
                    "engagement and billing count the person "
                    "once.")
            elif plus in seen_plus:
                add("warning", "duplicate_plus_tag", row, label,
                    "Email %s reaches the same inbox as row %d "
                    "once the plus tag is removed"
                    % (email, seen_plus[plus]["_row"]),
                    "Plus addressing can be deliberate, so "
                    "confirm before merging. If it is one "
                    "person, two profiles split engagement "
                    "and can double the active profile count.")
            else:
                seen_plus.setdefault(plus, r)
            seen_exact.setdefault(exact, r)

        # Suppression and consent.
        if suppressed and consent is True:
            add("error", "suppressed_in_mailable", row, label,
                "Profile is suppressed but still marked as able "
                "to receive email marketing",
                "This is suppression leakage: the profile can "
                "be mailed again by a segment that trusts the "
                "consent flag. Clear the mailable flag or "
                "remove the profile from mailable exports.")
        if suppressed and opts["has_suppression_reason_column"] \
                and not (r.get("suppression_reason") or "") \
                .strip():
            add("warning", "suppressed_without_reason", row,
                label,
                "Profile is suppressed with no suppression "
                "reason recorded",
                "Record why: hard bounce, unsubscribe, spam "
                "complaint and manual suppression need "
                "different handling if the person returns.")
        if not suppressed and \
                (r.get("suppression_reason") or "").strip() \
                and opts["has_suppressed_column"]:
            add("warning", "reason_without_suppression", row,
                label,
                "Suppression reason %r is recorded but the "
                "profile is not marked suppressed"
                % (r.get("suppression_reason") or "").strip(),
                "One of the two fields is stale. Check the "
                "profile before the next send.")
        if opts["has_consent_column"] and not suppressed:
            raw_consent = (r.get("consent") or "").strip()
            if not raw_consent:
                add("error", "missing_consent", row, label,
                    "Mailable profile has no consent flag "
                    "recorded",
                    "Without a consent record the profile "
                    "should not be mailed. Backfill consent "
                    "from the signup source or suppress it.")
            elif consent is None:
                add("warning", "unknown_consent_value", row,
                    label,
                    "Consent value %r is not a value this tool "
                    "recognises" % raw_consent,
                    "Use a plain true or false, or subscribed "
                    "or unsubscribed, so segments read the "
                    "flag the same way everywhere.")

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
                    "Export ISO dates so engagement windows "
                    "can be judged.")
            elif parsed > as_of:
                add("warning", "future_date", row, label,
                    "%s date %s is after the as-of date %s"
                    % (field.replace("_", " "),
                       parsed.isoformat(), as_of.isoformat()),
                    "A future engagement date hides an "
                    "unengaged profile. Check the export "
                    "timezone and any hand-edited dates.")
        created = r["_dates"]["created"]
        if opts["has_created_column"] and created is None and \
                not (r.get("created") or "").strip():
            add("warning", "missing_created", row, label,
                "Profile has no created date, so its age "
                "cannot be judged",
                "Without a created date a new profile looks "
                "the same as an old silent one. Re-export "
                "with the created column filled.")
        if created is not None:
            for field in ("last_open", "last_click",
                          "last_order"):
                parsed = r["_dates"][field]
                if parsed is not None and parsed < created:
                    add("warning", "engagement_before_created",
                        row, label,
                        "%s date %s is before the profile "
                        "created date %s"
                        % (field.replace("_", " "),
                           parsed.isoformat(),
                           created.isoformat()),
                        "The dates were merged from another "
                        "profile or edited. Engagement history "
                        "on the wrong profile distorts every "
                        "segment built on it.")

        # Counts.
        if opts["has_emails_received_column"] and \
                not r["_received_ok"]:
            add("warning", "invalid_emails_received", row, label,
                "Emails received value %r is not a whole "
                "number" % (r.get("emails_received") or "")
                .strip(),
                "Export the raw count so the never-engaged "
                "rule can be applied.")
        if opts["has_bounce_count_column"] and \
                not r["_bounces_ok"]:
            add("warning", "invalid_bounce_count", row, label,
                "Bounce count value %r is not a whole number"
                % (r.get("bounce_count") or "").strip(),
                "Export the raw count so repeated bounces "
                "can be caught before Klaviyo suppresses "
                "the profile for you.")
        bounces = r["_bounces"]
        if bounces is not None and not suppressed:
            if bounces >= 7:
                add("error", "bounce_limit_mailable", row, label,
                    "Profile has bounced %d times and is still "
                    "mailable" % bounces,
                    "Klaviyo suppresses after a hard bounce or "
                    "7 consecutive soft bounces. Suppress now "
                    "instead of spending sender reputation on "
                    "the next send.")
            elif bounces >= 3:
                add("warning", "repeated_bounces", row, label,
                    "Profile has bounced %d times" % bounces,
                    "Watch or suppress before the bounce rate "
                    "crosses the 2 percent line mailbox "
                    "providers act on.")

        # Phone and SMS consent.
        phone = (r.get("phone") or "").strip()
        if phone:
            p_problem = phone_problem(phone)
            if p_problem:
                add("warning", "invalid_phone", row, label,
                    "Phone %r %s" % (phone, p_problem),
                    "Store numbers in international format, "
                    "for example +44 20 7946 0958, so SMS "
                    "sends do not fail or reach a stranger.")
            if opts["has_sms_consent_column"] and \
                    r["_sms_consent"] is not True:
                add("warning", "phone_no_sms_consent", row,
                    label,
                    "Phone number is present but SMS consent "
                    "is not recorded as given",
                    "A phone number collected for orders is "
                    "not SMS marketing consent. Do not text "
                    "this profile until consent is recorded.")

        # Engagement. Suppressed and non-consented profiles
        # are already out of the mailable pool, so engagement
        # findings only apply to profiles that can be mailed.
        mailable = not suppressed and consent is not False
        if has_engagement_cols and mailable and email and \
                not problem:
            received = r["_received"]
            if state["never_engaged"]:
                if received is not None:
                    detail = ("received %d emails with no open, "
                              "click or order ever" % received)
                else:
                    detail = ("is %d days old with no open, "
                              "click or order ever and no "
                              "received count in the export"
                              % state["age_days"])
                add("warning", "never_engaged", row, label,
                    "Profile has %s, matching the Klaviyo "
                    "Never Engaged definition" % detail,
                    "Suppress or run one re-engagement send, "
                    "then suppress. Mailing silent profiles "
                    "drags down inbox placement and they "
                    "still count toward the active profile "
                    "bill.")
            elif state["unengaged"]:
                stale = (as_of - state["last_any"]).days
                add("warning", "unengaged", row, label,
                    "Last engagement was %s, %d days before "
                    "the as-of date (window %d days)"
                    % (state["last_any"].isoformat(), stale,
                       opts["unengaged_days"]),
                    "Move to a sunset flow: one re-engagement "
                    "attempt, then suppress. Buyers are never "
                    "auto-suppressed by this tool.")
            elif r["_dates"]["last_open"] is not None and \
                    state["last_strong"] is None and \
                    not state["too_new"] and \
                    received is not None and \
                    received >= opts["min_received"]:
                add("warning", "open_only_engagement", row,
                    label,
                    "Profile has opens but no click or order "
                    "ever, after %d emails" % received,
                    "Since Apple Mail Privacy Protection, an "
                    "open can be a machine pre-fetch, not a "
                    "person. Judge this profile by clicks "
                    "and orders, not opens.")

    # Bulk import smell: many profiles created on one day from
    # one source. One finding per group, not per profile.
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
                    first["_row"], profile_label(first),
                    "%d profiles (%.0f percent of this export) "
                    "were created on %s from source %r"
                    % (len(members), share * 100,
                       created.isoformat(), source),
                    "A same-day same-source block usually "
                    "means a purchased or migrated list. "
                    "Check consent proof for the block before "
                    "mailing it; one bad import can trigger "
                    "spam complaints past the 0.3 percent cap "
                    "Gmail and Yahoo enforce.")

    return findings


def suppress_candidates(rows, findings):
    """Profiles to write to --suppress-out: one entry per
    email with the finding codes that put it there. Buyers
    (any order on record) and already-suppressed profiles are
    never included. Nothing is sent anywhere; the file is a
    review list for a human."""
    by_row = {r["_row"]: r for r in rows}
    picked = {}
    for f in findings:
        if f.code not in SUPPRESS_CODES:
            continue
        r = by_row.get(f.row)
        if r is None:
            continue
        email = (r.get("email") or "").strip()
        if not email or r["_suppressed"] is True:
            continue
        if r["_dates"]["last_order"] is not None:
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

    suppressed = [r for r in rows if r["_suppressed"] is True]
    mailable = [r for r in rows
                if r["_suppressed"] is not True
                and r["_consent"] is not False]
    consented = [r for r in rows if r["_consent"] is True]
    buyers = [r for r in rows
              if r["_dates"]["last_order"] is not None]
    role = [r for r in rows
            if split_email(r.get("email"))[0].split("+", 1)[0]
            in ROLE_LOCAL_PARTS]
    disposable = [r for r in rows
                  if split_email(r.get("email"))[1]
                  in DISPOSABLE_DOMAINS]
    with_phone = [r for r in rows
                  if (r.get("phone") or "").strip()]
    sms_consented = [r for r in with_phone
                     if r["_sms_consent"] is True]

    # Billing estimate. Klaviyo bills on active profiles and
    # suppressed profiles do not count. Active now is the
    # non-suppressed unique addresses. After cleaning removes
    # the suppression candidates and exact duplicates, so the
    # estimate is what the bill could fall to. It is an
    # estimate from this export, not a Klaviyo invoice.
    active_emails = set()
    for r in rows:
        email = (r.get("email") or "").strip()
        if email and r["_suppressed"] is not True:
            active_emails.add(normalized_email(
                email, strip_plus=False))
    candidates = suppress_candidates(rows, findings)
    candidate_emails = {c["email"].lower() for c in candidates}
    after = len(active_emails - candidate_emails)
    reduction = None
    if active_emails:
        reduction = format(
            100.0 * (len(active_emails) - after)
            / len(active_emails), ".1f")

    by_code = Counter(f.code for f in findings)
    sources = Counter((r.get("source") or "").strip()
                       or "(blank)" for r in rows)
    domains = Counter(split_email(r.get("email"))[1]
                      or "(none)" for r in rows)
    return {
        "profiles": len(rows),
        "errors": len(errors), "warnings": len(warnings),
        "health_score": health,
        "as_of": as_of.isoformat() if as_of else None,
        "as_of_source": as_of_source,
        "unengaged_days": opts.get("unengaged_days", 90),
        "min_received": opts.get("min_received", 5),
        "mailable": len(mailable),
        "suppressed": len(suppressed),
        "consented": len(consented),
        "buyers": len(buyers),
        "never_engaged": by_code.get("never_engaged", 0),
        "unengaged": by_code.get("unengaged", 0),
        "open_only": by_code.get("open_only_engagement", 0),
        "role_addresses": len(role),
        "role_share_percent": format(
            100.0 * len(role) / denom, ".1f"),
        "disposable": len(disposable),
        "with_phone": len(with_phone),
        "sms_consented": len(sms_consented),
        "active_profiles_now": len(active_emails),
        "suppress_candidates": len(candidates),
        "estimated_active_after_cleaning": after,
        "estimated_reduction_percent": reduction,
        "sources": dict(sources.most_common()),
        "top_domains": dict(domains.most_common(5)),
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts):
    lines = []
    lines.append("klaviyo-list-doctor %s" % VERSION)
    lines.append("Profiles: %d" % summary["profiles"])
    lines.append("Health score: %d/100" % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append("As of: %s (%s)  Unengaged window: %d days  "
                 "Never-engaged minimum received: %d"
                 % (summary["as_of"], summary["as_of_source"],
                    summary["unengaged_days"],
                    summary["min_received"]))
    lines.append("")
    lines.append("Mailable: %d  Suppressed: %d  Consented: %d  "
                 "Buyers: %d"
                 % (summary["mailable"], summary["suppressed"],
                    summary["consented"], summary["buyers"]))
    lines.append("Never engaged: %d  Unengaged: %d  "
                 "Open-only: %d"
                 % (summary["never_engaged"],
                    summary["unengaged"], summary["open_only"]))
    lines.append("Role addresses: %d (%s percent)  "
                 "Disposable domains: %d"
                 % (summary["role_addresses"],
                    summary["role_share_percent"],
                    summary["disposable"]))
    lines.append("With phone: %d  SMS consented: %d"
                 % (summary["with_phone"],
                    summary["sms_consented"]))
    lines.append("")
    lines.append("Active profiles now (estimate): %d"
                 % summary["active_profiles_now"])
    lines.append("Suppression candidates: %d"
                 % summary["suppress_candidates"])
    lines.append("Estimated active after cleaning: %d%s"
                 % (summary["estimated_active_after_cleaning"],
                    " (%s percent lower)"
                    % summary["estimated_reduction_percent"]
                    if summary["estimated_reduction_percent"]
                    is not None else ""))
    lines.append("Klaviyo bills on active profiles; suppressed "
                 "profiles do not count.")
    if summary["sources"]:
        lines.append("")
        lines.append("By source:")
        for source, count in summary["sources"].items():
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
                             % (where, f.profile, f.message))
                lines.append("    fix: %s" % f.fix)
            if len(group) > len(shown):
                lines.append("  ... and %d more (use --verbose)"
                             % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. This list is clean to mail.")
    return "\n".join(lines) + "\n"


def render_csv(findings):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["severity", "code", "row", "profile",
                     "message", "fix"])
    for f in findings:
        writer.writerow([f.severity, f.code, f.row, f.profile,
                         f.message, f.fix])
    return buf.getvalue()


def render_suppress_csv(candidates):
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
    for field, spellings in FIELD_HEADERS.items():
        for spelling in spellings:
            if spelling in lower:
                col_for[field] = lower.index(spelling)
                break
    missing = [f for f in REQUIRED_FIELDS if f not in col_for]
    if missing:
        raise UsageError(
            "missing required column(s): %s. This does not look "
            "like a Klaviyo list, segment or profile export."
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
    return rows, header, col_for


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
        prog="klaviyo-list-doctor",
        description="Audit a Klaviyo list, segment or profile "
                    "CSV export offline: invalid and mistyped "
                    "addresses, duplicates, suppression "
                    "leakage, missing consent, never-engaged "
                    "and unengaged profiles, role and "
                    "disposable addresses, repeated bounces "
                    "and the active profile bill. No email "
                    "address leaves the machine.")
    p.add_argument("csv_file",
                   help="Klaviyo profile CSV export path")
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
    p.add_argument("--unengaged-days", type=positive_int,
                   default=90, metavar="DAYS",
                   help="days with no engagement before a "
                        "profile counts as unengaged "
                        "(default 90, exactly this many counts)")
    p.add_argument("--min-received", type=positive_int,
                   default=5, metavar="N",
                   help="emails received with no engagement "
                        "before a profile counts as never "
                        "engaged (default 5, Klaviyo's own "
                        "Never Engaged minimum)")
    p.add_argument("--bulk-threshold", type=positive_int,
                   default=10, metavar="N",
                   help="same-day same-source profiles needed "
                        "to flag a bulk import smell, when "
                        "they are also at least 20 percent of "
                        "the export (default 10)")
    p.add_argument("--as-of", type=as_of_date, default=None,
                   metavar="YYYY-MM-DD",
                   help="judge engagement as of this date "
                        "(default: newest date in the file)")
    p.add_argument("--suppress-out", metavar="FILE",
                   help="write suppression candidates to this "
                        "CSV for human review; nothing is "
                        "sent anywhere and buyers are never "
                        "included")
    p.add_argument("--verbose", action="store_true",
                   help="show every finding, not just examples")
    p.add_argument("--max-examples", type=int, default=3)
    p.add_argument("--out", help="write the report to this file")
    p.add_argument("--version", action="version",
                   version="klaviyo-list-doctor " + VERSION)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    fmt = "json" if args.json else args.format
    try:
        rows, header, col_for = load_rows(args.csv_file)
    except UsageError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    opts = {
        "verbose": args.verbose,
        "max_examples": max(args.max_examples, 0),
        "unengaged_days": args.unengaged_days,
        "min_received": args.min_received,
        "bulk_threshold": args.bulk_threshold,
        "as_of": args.as_of,
    }
    for field in FIELD_HEADERS:
        if field not in ("email", "first_name", "last_name"):
            opts["has_" + field + "_column"] = field in col_for
    findings = audit(rows, opts)
    summary = summarize(rows, findings, opts)
    if args.suppress_out:
        candidates = suppress_candidates(rows, findings)
        try:
            with open(args.suppress_out, "w", newline="",
                      encoding="utf-8") as fh:
                fh.write(render_suppress_csv(candidates))
        except OSError as exc:
            print("error: cannot write %s: %s"
                  % (args.suppress_out, exc.strerror or exc),
                  file=sys.stderr)
            return 2
    if fmt == "json":
        report = json.dumps(
            {"tool": "klaviyo-list-doctor", "version": VERSION,
             "summary": summary,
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
