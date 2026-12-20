#!/usr/bin/env python3
"""Offline auditor for a Mailchimp audience CSV export.

Zero dependencies, no network, no API key. The audience file
never leaves the machine. See README.md for the full check list.
"""

import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime

__version__ = "1.0.0"
TOOL = "mailchimp-audience-doctor"

# Canonical field -> accepted header labels (normalised: lower,
# non-alphanumerics folded to underscores). First match wins, in
# the order fields are listed here, so a plain "status" column is
# only used when no email-marketing status column exists.
FIELD_ALIASES = {
    "email": ["email_address", "email", "e_mail_address", "e_mail"],
    "first_name": ["first_name", "firstname", "fname"],
    "last_name": ["last_name", "lastname", "lname"],
    "phone": ["phone_number", "phone", "mobile_number", "mobile"],
    "address": ["address", "postal_address"],
    "birthday": ["birthday", "birth_date", "date_of_birth"],
    "status": [
        "email_marketing_status",
        "marketing_status",
        "subscriber_status",
        "status",
    ],
    "vip": ["vip", "is_vip", "vip_status"],
    "email_type": ["email_type", "preferred_email_type", "format"],
    "language": ["language", "preferred_language", "locale"],
    "rating": ["member_rating", "rating", "contact_rating"],
    "optin_date": ["opt_in_date", "optin_date", "confirmed_date", "date_confirmed"],
    "optin_source": ["opt_in_source", "optin_source", "source", "signup_source"],
    "date_added": ["date_added", "added_date", "created_date", "date_created", "timestamp"],
    "last_updated": ["last_updated", "updated_date", "last_update", "modified_date"],
    "last_open": ["last_open_date", "last_open", "last_opened"],
    "last_click": ["last_click_date", "last_click", "last_clicked"],
    "tags": ["tags", "tag"],
    "notes": ["notes", "note"],
}

STATUSES = {"subscribed", "unsubscribed", "non-subscribed", "archived", "cleaned"}
STATUS_ALIASES = {
    "subscribe": "subscribed",
    "subscribed": "subscribed",
    "opted in": "subscribed",
    "opted-in": "subscribed",
    "unsubscribe": "unsubscribed",
    "unsubscribed": "unsubscribed",
    "opted out": "unsubscribed",
    "opted-out": "unsubscribed",
    "non-subscribed": "non-subscribed",
    "non subscribed": "non-subscribed",
    "nonsubscribed": "non-subscribed",
    "non_subscribed": "non-subscribed",
    "archived": "archived",
    "archive": "archived",
    "cleaned": "cleaned",
    "clean": "cleaned",
}
NOT_MAILABLE = {"unsubscribed", "non-subscribed", "archived", "cleaned"}

DOMAIN_TYPOS = {
    "gmial.com": "gmail.com",
    "gamil.com": "gmail.com",
    "gmail.con": "gmail.com",
    "gmail.co": "gmail.com",
    "gmail.cm": "gmail.com",
    "gnail.com": "gmail.com",
    "hotmial.com": "hotmail.com",
    "hotmail.con": "hotmail.com",
    "hotmal.com": "hotmail.com",
    "yahoo.con": "yahoo.com",
    "yaho.com": "yahoo.com",
    "outlok.com": "outlook.com",
    "outlook.con": "outlook.com",
    "icloud.con": "icloud.com",
    "aol.con": "aol.com",
    "protonmial.com": "protonmail.com",
}
DISPOSABLE = {
    "mailinator.com", "guerrillamail.com", "10minutemail.com",
    "tempmail.com", "throwaway.email", "yopmail.com",
    "getnada.com", "sharklasers.com", "trashmail.com",
    "fakeinbox.com", "dispostable.com", "maildrop.cc",
}
FREE_MAIL = {
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com",
    "icloud.com", "aol.com", "protonmail.com", "gmx.com",
    "live.com", "msn.com", "yandex.com", "mail.com",
}
ROLE_LOCALS = {
    "info", "sales", "support", "admin", "hello", "contact",
    "office", "team", "help", "billing", "orders", "shop",
    "store", "enquiries", "inquiries", "marketing", "noreply",
    "no-reply", "postmaster", "webmaster", "customerservice",
}
PLACEHOLDER_NAMES = {
    "test", "testing", "unknown", "n/a", "na", "none", "null",
    "firstname", "first name", "fname", "name", "customer",
    "subscriber", "user", "admin", "xxx", "-", ".",
}
TEST_DOMAINS = {"example.com", "example.org", "example.net", "test.com", "domain.com"}
KNOWN_LANGUAGES = {
    "en", "es", "fr", "de", "it", "pt", "nl", "sv", "da", "no",
    "fi", "pl", "cs", "sk", "hu", "ro", "bg", "hr", "sl", "et",
    "lv", "lt", "el", "tr", "ru", "uk", "ar", "he", "fa", "ur",
    "hi", "bn", "ta", "te", "ml", "kn", "mr", "pa", "gu", "zh",
    "ja", "ko", "th", "vi", "id", "ms", "tl", "sw", "am", "ha",
    "yo", "ig", "zu", "af", "ca", "eu", "gl", "cy", "ga", "is",
    "mk", "sr", "bs", "sq", "ka", "hy", "az", "kk", "uz", "mn",
    "ne", "si", "km", "lo", "my", "ps", "ku", "sd",
}
# Mailchimp language values are often full names, not codes.
LANGUAGE_NAMES = {
    "english", "spanish", "french", "german", "italian",
    "portuguese", "dutch", "swedish", "danish", "norwegian",
    "finnish", "polish", "czech", "hungarian", "romanian",
    "greek", "turkish", "russian", "ukrainian", "arabic",
    "hebrew", "urdu", "hindi", "chinese", "japanese", "korean",
    "thai", "vietnamese", "indonesian", "malay",
}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DATE_FORMATS = (
    "%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%d/%m/%Y", "%m-%d-%Y",
    "%d-%m-%Y", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y",
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%m/%d/%Y %H:%M",
)


def normalise_header(header):
    return re.sub(r"[^a-z0-9]+", "_", (header or "").strip().lower()).strip("_")


def map_headers(fieldnames):
    """Return {canonical: actual header} for the columns present."""
    by_norm = {}
    for name in fieldnames or []:
        if name is None:
            continue
        by_norm.setdefault(normalise_header(name), name)
    mapping = {}
    for canonical, aliases in FIELD_ALIASES.items():
        for alias in aliases:
            if alias in by_norm:
                mapping[canonical] = by_norm[alias]
                break
    return mapping


def parse_date(value):
    """Parse a date cell. Returns a date, or None if unparseable."""
    text = (value or "").strip()
    if not text:
        return None
    # ISO datetime with offset or Z: keep the date part.
    iso = re.match(r"^(\d{4}-\d{2}-\d{2})[T ]", text)
    if iso:
        text = iso.group(1)
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    # Epoch seconds or milliseconds.
    if re.fullmatch(r"\d{10}(\d{3})?", text):
        seconds = int(text[:10])
        try:
            return datetime.utcfromtimestamp(seconds).date()
        except (ValueError, OverflowError, OSError):
            return None
    return None


def valid_email(email):
    if not EMAIL_RE.match(email):
        return False
    local, _, domain = email.partition("@")
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    if domain.startswith((".", "-")) or domain.endswith((".", "-")):
        return False
    if ".." in domain:
        return False
    tld = domain.rsplit(".", 1)[-1]
    return tld.isalpha() and len(tld) >= 2


def parse_vip(value):
    text = (value or "").strip().lower()
    if text in {"yes", "y", "true", "1", "vip"}:
        return True
    if text in {"no", "n", "false", "0", ""}:
        return False
    return None


def parse_rating(value):
    """Return (rating or None, state) where state is ok/missing/bad."""
    text = (value or "").strip()
    if not text:
        return None, "missing"
    try:
        number = float(text)
    except ValueError:
        return None, "bad"
    if number != int(number) or not 1 <= int(number) <= 5:
        return None, "bad"
    return int(number), "ok"


def normalise_phone(value):
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits


def valid_phone(value):
    text = (value or "").strip()
    if re.search(r"[A-Za-z]", text):
        return False
    digits = normalise_phone(text)
    return 7 <= len(digits) <= 15


def split_tags(value):
    tags = []
    for part in re.split(r"[;,]", value or ""):
        tag = part.strip()
        if tag:
            tags.append(tag)
    return tags


class Finding:
    __slots__ = ("severity", "code", "row", "contact", "message", "fix")

    def __init__(self, severity, code, row, contact, message, fix):
        self.severity = severity
        self.code = code
        self.row = row
        self.contact = contact
        self.message = message
        self.fix = fix

    def as_dict(self):
        return {
            "severity": self.severity,
            "code": self.code,
            "row": self.row,
            "contact": self.contact,
            "message": self.message,
            "fix": self.fix,
        }


def audit(rows, mapping, stale_days=180, bulk_threshold=10, as_of=None):
    """Audit parsed CSV rows. rows: list of (row_number, dict)."""
    findings = []
    present = set(mapping)

    def cell(row, field):
        header = mapping.get(field)
        if header is None:
            return ""
        return (row.get(header) or "").strip()

    def add(severity, code, row_no, contact, message, fix):
        findings.append(Finding(severity, code, row_no, contact, message, fix))

    # First pass: collect dates to settle the as-of date.
    all_dates = []
    parsed = []
    for row_no, row in rows:
        dates = {}
        for field in ("date_added", "last_updated", "optin_date", "last_open", "last_click"):
            raw = cell(row, field)
            parsed_date = parse_date(raw) if raw else None
            dates[field] = (raw, parsed_date)
            if parsed_date:
                all_dates.append(parsed_date)
        parsed.append((row_no, row, dates))

    if as_of is not None:
        as_of_date, as_of_source = as_of, "--as-of"
    elif all_dates:
        as_of_date, as_of_source = max(all_dates), "newest date in file"
    else:
        as_of_date, as_of_source = date.today(), "today (no dates in file)"

    seen_email = {}
    seen_plus = {}
    seen_phone = {}
    tag_spellings = defaultdict(Counter)  # folded tag -> Counter of spellings
    contacts = []

    for row_no, row, dates in parsed:
        email_raw = cell(row, "email")
        email = email_raw.lower()
        contact = email_raw or "(no email)"
        first = cell(row, "first_name")
        last = cell(row, "last_name")
        status_raw = cell(row, "status")
        status = STATUS_ALIASES.get(status_raw.lower()) if status_raw else None
        vip = parse_vip(cell(row, "vip")) if "vip" in present else False
        rating, rating_state = parse_rating(cell(row, "rating")) if "rating" in present else (None, "absent")
        tags = split_tags(cell(row, "tags")) if "tags" in present else []
        for tag in tags:
            tag_spellings[tag.lower()][tag] += 1
        info = {
            "row": row_no, "email": email, "contact": contact,
            "status": status, "vip": bool(vip), "rating": rating,
            "tags": tags, "cleanup_reasons": [],
        }
        contacts.append(info)

        if row.get(None):
            add("error", "bad_row", row_no, contact,
                "row has more cells than the header, so columns may have shifted",
                "quote fields that contain commas and re-export")

        # Email itself.
        email_ok = False
        local = domain = ""
        if not email_raw:
            add("error", "missing_email", row_no, contact,
                "contact has no email address",
                "add the address or remove the contact from the audience")
            info["cleanup_reasons"].append("missing_email")
        elif not valid_email(email):
            add("error", "invalid_email", row_no, contact,
                "email address %r is not a plausible mailbox" % email_raw,
                "correct the address or remove the contact; it will bounce or never arrive")
            info["cleanup_reasons"].append("invalid_email")
        else:
            email_ok = True
            local, _, domain = email.partition("@")

        if email_ok:
            if email in seen_email:
                add("error", "duplicate_email", row_no, contact,
                    "same email as row %d after case folding" % seen_email[email],
                    "merge the duplicates in Mailchimp so the contact is billed and mailed once")
                info["cleanup_reasons"].append("duplicate_email")
            else:
                seen_email[email] = row_no
            plus_base = local.split("+", 1)[0]
            if "+" in local:
                base = plus_base + "@" + domain
                if base in seen_email and seen_email[base] != row_no:
                    add("warning", "duplicate_plus_tag", row_no, contact,
                        "same inbox as row %d once the plus tag is removed" % seen_email[base],
                        "keep one record unless the plus tag is a deliberate separate subscription")
                elif base in seen_plus and seen_plus[base] != row_no:
                    add("warning", "duplicate_plus_tag", row_no, contact,
                        "same inbox as row %d once plus tags are removed" % seen_plus[base],
                        "keep one record unless the plus tags are deliberate separate subscriptions")
                seen_plus.setdefault(base, row_no)
            if domain in DOMAIN_TYPOS:
                add("warning", "domain_typo", row_no, contact,
                    "domain %s looks like a typo of %s" % (domain, DOMAIN_TYPOS[domain]),
                    "confirm the address with the contact; do not silently rewrite it")
                info["cleanup_reasons"].append("domain_typo")
            if domain in DISPOSABLE:
                add("warning", "disposable_domain", row_no, contact,
                    "disposable mailbox domain %s" % domain,
                    "remove or suppress; throwaway inboxes rarely convert and can hurt sender reputation")
                info["cleanup_reasons"].append("disposable_domain")
            if domain in TEST_DOMAINS or local in {"test", "testing", "example"}:
                add("warning", "test_address", row_no, contact,
                    "looks like a test address (%s)" % email,
                    "remove test contacts from the live audience so counts and billing stay honest")
                info["cleanup_reasons"].append("test_address")
            if local.split("+", 1)[0] in ROLE_LOCALS:
                add("warning", "role_address", row_no, contact,
                    "role address %s is a shared inbox, not a person" % email,
                    "keep only if a human reads it; shared inboxes rarely engage and often complain")

        # Status.
        if "status" in present:
            if not status_raw:
                add("warning", "missing_status", row_no, contact,
                    "no email marketing status, so mailable or not is unknown",
                    "set the status in Mailchimp before the next send")
            elif status is None:
                add("warning", "unknown_status", row_no, contact,
                    "status %r is not a Mailchimp email marketing status" % status_raw,
                    "map it to subscribed, unsubscribed, non-subscribed, archived or cleaned")
            elif status == "cleaned":
                add("error", "cleaned_contact", row_no, contact,
                    "status is cleaned: Mailchimp removed this address after hard bounces",
                    "never mail it again; keep it out of imports so it is not re-added and re-billed")
                info["cleanup_reasons"].append("cleaned_contact")
            elif status in NOT_MAILABLE:
                add("warning", "not_mailable_contact", row_no, contact,
                    "status is %s, so this contact must not be mailed" % status,
                    "exclude from campaigns and check whether it still counts toward your plan")
                if status in {"archived", "unsubscribed"}:
                    info["cleanup_reasons"].append("not_mailable_contact")

        # VIP contradictions.
        if "vip" in present:
            if vip is None:
                add("warning", "unknown_vip_value", row_no, contact,
                    "VIP value %r is not yes or no" % cell(row, "vip"),
                    "set VIP to yes or no so VIP segments mean something")
            elif vip and status in NOT_MAILABLE:
                add("warning", "vip_not_mailable", row_no, contact,
                    "marked VIP but status is %s" % status,
                    "clear the VIP flag or restore the subscription; VIP segments will miss or mislead")
            elif vip and rating is not None and rating <= 2:
                add("warning", "vip_low_rating", row_no, contact,
                    "marked VIP but member rating is %d of 5" % rating,
                    "check whether the VIP flag or the engagement history is stale")

        # Member rating.
        if "rating" in present and status == "subscribed":
            if rating_state == "bad":
                add("warning", "invalid_rating", row_no, contact,
                    "member rating %r is not a whole number from 1 to 5" % cell(row, "rating"),
                    "let Mailchimp recalculate it; a corrupt rating breaks engagement segments")
            elif rating_state == "missing":
                add("warning", "missing_rating", row_no, contact,
                    "subscribed contact has no member rating",
                    "new contacts get one after some sends; a long-standing blank means no engagement data")
            elif rating == 1:
                add("warning", "lowest_rating", row_no, contact,
                    "member rating is 1 of 5, the lowest engagement band",
                    "run a re-engagement send, then sunset non-responders before they drag deliverability")
                info["cleanup_reasons"].append("lowest_rating")

        # Name and personalisation.
        if "first_name" in present and status in (None, "subscribed"):
            if not first:
                add("warning", "missing_first_name", row_no, contact,
                    "no first name, so personalised subject lines and greetings fall back or break",
                    "collect the name at signup or drop name merge tags from templates")
            elif first.lower() in PLACEHOLDER_NAMES:
                add("warning", "placeholder_first_name", row_no, contact,
                    "first name %r is filler, not a name" % first,
                    "clear it or replace it before it leaks into a greeting")
            elif email_ok and first.lower() == local.split("+", 1)[0] and re.search(r"[0-9._-]", local):
                add("warning", "name_is_email_local", row_no, contact,
                    "first name is just the email local part (%r)" % first,
                    "replace with a real name or clear it; Hi %s reads as a mail merge accident" % first)

        # Tags.
        if "tags" in present and status in (None, "subscribed"):
            if not tags:
                add("warning", "missing_tags", row_no, contact,
                    "subscribed contact has no tags, so tag segments and automations skip them",
                    "tag by source, interest or customer state, or confirm untagged is deliberate")
            folded = [t.lower() for t in tags]
            if len(set(folded)) != len(folded):
                add("warning", "duplicate_tag", row_no, contact,
                    "same tag appears more than once on this contact",
                    "dedupe the tag list so segment counts stay honest")
            if len(tags) > 10:
                add("warning", "too_many_tags", row_no, contact,
                    "%d tags on one contact; tag sprawl makes segments hard to reason about" % len(tags),
                    "consolidate tags into a small controlled set")

        # Language and email type.
        if "language" in present and status in (None, "subscribed"):
            language = cell(row, "language")
            if not language:
                add("warning", "missing_language", row_no, contact,
                    "no language recorded, so translated campaigns and forms guess",
                    "capture language at signup if you send in more than one language")
            else:
                code = language.lower().replace("_", "-").split("-")[0]
                if code not in KNOWN_LANGUAGES and language.lower() not in LANGUAGE_NAMES:
                    add("warning", "unknown_language", row_no, contact,
                        "language %r is not a recognised code or name" % language,
                        "normalise to a language code Mailchimp understands")
        if "email_type" in present:
            email_type = cell(row, "email_type").lower()
            if email_type and email_type not in {"html", "text", "plain text", "plain-text"}:
                add("warning", "unknown_email_type", row_no, contact,
                    "email type %r is not html or text" % cell(row, "email_type"),
                    "set the preferred format to html or text")
            elif email_type in {"text", "plain text", "plain-text"} and status == "subscribed":
                add("warning", "text_only_subscriber", row_no, contact,
                    "prefers plain text, so image-led campaigns will render as bare copy",
                    "make sure the plain-text version of every campaign is written, not auto-stripped")

        # Phone.
        if "phone" in present:
            phone = cell(row, "phone")
            if phone:
                if not valid_phone(phone):
                    add("warning", "invalid_phone", row_no, contact,
                        "phone %r is not a plausible number" % phone,
                        "fix it before any SMS or call use; letters and short numbers fail silently")
                else:
                    digits = normalise_phone(phone)
                    if digits in seen_phone and email and seen_phone[digits][1] != email:
                        add("warning", "duplicate_phone", row_no, contact,
                            "same phone as row %d under a different email" % seen_phone[digits][0],
                            "check for one person with two subscriptions before an SMS send")
                    seen_phone.setdefault(digits, (row_no, email))

        # Birthday.
        if "birthday" in present:
            raw_birthday = cell(row, "birthday")
            if raw_birthday:
                birthday = parse_date(raw_birthday)
                if birthday is None:
                    # Mailchimp often exports MM/DD with no year.
                    if not re.fullmatch(r"(0?[1-9]|1[0-2])/(0?[1-9]|[12]\d|3[01])", raw_birthday):
                        add("warning", "invalid_birthday", row_no, contact,
                            "birthday %r does not parse as a date" % raw_birthday,
                            "fix the format so birthday automations fire on the right day")
                elif birthday > as_of_date:
                    add("warning", "future_birthday", row_no, contact,
                        "birthday %s is in the future" % birthday.isoformat(),
                        "correct the year; a future birthday breaks age and birthday segments")
                else:
                    age = (as_of_date - birthday).days // 365
                    if age > 120:
                        add("warning", "implausible_birthday", row_no, contact,
                            "birthday %s implies an age over 120" % birthday.isoformat(),
                            "correct the year or clear the field")

        # Dates, consent and staleness.
        added_raw, added = dates["date_added"]
        updated_raw, updated = dates["last_updated"]
        optin_raw, optin = dates["optin_date"]
        for field, raw, parsed_date in (
            ("date_added", added_raw, added),
            ("last_updated", updated_raw, updated),
            ("optin_date", optin_raw, optin),
        ):
            if field in present and raw and parsed_date is None:
                add("warning", "invalid_date", row_no, contact,
                    "%s %r does not parse as a date" % (field, raw),
                    "re-export or fix the format; unparseable dates hide staleness")
            elif parsed_date and parsed_date > as_of_date:
                add("warning", "future_date", row_no, contact,
                    "%s %s is after the as-of date %s" % (field, parsed_date.isoformat(), as_of_date.isoformat()),
                    "check the import clock or timezone before trusting recency segments")
        if "date_added" in present and not added_raw and status == "subscribed":
            add("warning", "missing_date_added", row_no, contact,
                "subscribed contact has no date added, so tenure and staleness are unknown",
                "backfill from the source system or treat tenure segments as unreliable")
        if added and updated and updated < added:
            add("warning", "dates_out_of_order", row_no, contact,
                "last updated %s is before date added %s" % (updated.isoformat(), added.isoformat()),
                "one of the two dates is wrong; fix before building recency segments on them")
        if optin and added and optin < added:
            add("warning", "optin_before_added", row_no, contact,
                "opt-in date %s is before date added %s" % (optin.isoformat(), added.isoformat()),
                "check the consent record; the proof trail should read in order")
        if status == "subscribed" and "optin_date" in present and not optin_raw:
            add("warning", "missing_optin_date", row_no, contact,
                "subscribed with no opt-in date, so consent cannot be proved from this export",
                "keep the signup proof with the contact; imported lists without it are a compliance risk")
        if status == "subscribed" and "optin_source" in present and not cell(row, "optin_source"):
            add("warning", "missing_optin_source", row_no, contact,
                "subscribed with no opt-in source recorded",
                "record where consent came from; source-less subscribers are the first question in a complaint")

        last_touch = None
        for field in ("last_open", "last_click", "last_updated"):
            if dates[field][1]:
                last_touch = max(last_touch, dates[field][1]) if last_touch else dates[field][1]
        if status == "subscribed" and last_touch:
            silent_days = (as_of_date - last_touch).days
            if silent_days >= stale_days:
                add("warning", "stale_subscriber", row_no, contact,
                    "subscribed but nothing updated, opened or clicked for %d days (window %d)"
                    % (silent_days, stale_days),
                    "re-engage once, then archive; mailing the silent tail costs money and deliverability")
                info["cleanup_reasons"].append("stale_subscriber")

        info["added"] = added
        info["source"] = cell(row, "optin_source") if "optin_source" in present else ""
        info["domain"] = domain if email_ok else ""
        info["local"] = local if email_ok else ""

    # Tag spelling variants across the whole audience.
    variant_tags = {}
    canonical_tag = {}
    for folded, spellings in tag_spellings.items():
        if len(spellings) > 1:
            variant_tags[folded] = sorted(spellings)
            canonical_tag[folded] = sorted(spellings.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    if variant_tags:
        for info in contacts:
            hits = sorted({t for t in info["tags"]
                           if t.lower() in variant_tags and t != canonical_tag[t.lower()]})
            if hits:
                add("warning", "tag_case_variant", info["row"], info["contact"],
                    "tag spelling %s differs in case from other contacts (%s)"
                    % (", ".join(hits),
                       "; ".join("/".join(variant_tags[h.lower()]) for h in hits)),
                    "pick one spelling per tag; case variants split segments and automations")

    # Bulk import smell: same day added, same source, big block.
    bulk = []
    if contacts:
        blocks = Counter(
            (c["added"].isoformat(), c["source"])
            for c in contacts if c.get("added") and c.get("source")
        )
        for (day, source), count in blocks.items():
            if count >= bulk_threshold and count >= 0.2 * len(contacts):
                bulk.append((day, source, count))
        bulk.sort(key=lambda item: (-item[2], item[0], item[1]))
        for day, source, count in bulk:
            add("warning", "bulk_import_smell", 0, "(audience)",
                "%d contacts added on %s from source %r, at least %d and 20 percent of the audience"
                % (count, day, source, bulk_threshold),
                "confirm that block consented; bulk imports without proof are how accounts get suspended")

    findings.sort(key=lambda f: (f.row == 0, f.row, f.code))
    return findings, contacts, as_of_date, as_of_source, bulk


def summarise(findings, contacts, present):
    total = len(contacts)
    errors = sum(1 for f in findings if f.severity == "error")
    warnings = sum(1 for f in findings if f.severity == "warning")
    if total:
        health = max(0, 100 - (100 * errors + 20 * warnings) // total)
    else:
        health = 100
    by_status = Counter(c["status"] or "(blank or unknown)" for c in contacts)
    subscribed = [c for c in contacts if c["status"] == "subscribed"]
    mailable = [c for c in subscribed if c["email"] and valid_email(c["email"])]
    # Unique mailable inboxes.
    mailable_unique = len({c["email"] for c in mailable})
    cleanup = []
    for c in contacts:
        if c["cleanup_reasons"] and not (c["vip"] and c["status"] == "subscribed"):
            cleanup.append(c)
    cleanup_mailable = len({c["email"] for c in cleanup
                             if c["status"] == "subscribed" and c["email"]})
    ratings = [c["rating"] for c in contacts if c["rating"] is not None]
    role = sum(1 for c in contacts if c["local"].split("+", 1)[0] in ROLE_LOCALS)
    disposable = sum(1 for c in contacts if c["domain"] in DISPOSABLE)
    free = sum(1 for c in contacts if c["domain"] in FREE_MAIL)
    by_source = Counter(c["source"] for c in contacts if c.get("source"))
    by_tag = Counter()
    for c in contacts:
        for tag in {t.lower() for t in c["tags"]}:
            by_tag[tag] += 1
    top_domains = Counter(c["domain"] or "(none)" for c in contacts)
    top_fixes = Counter(f.code for f in findings)
    return {
        "contacts": total,
        "health_score": health,
        "errors": errors,
        "warnings": warnings,
        "by_status": dict(sorted(by_status.items())),
        "subscribed": len(subscribed),
        "mailable": mailable_unique,
        "vip": sum(1 for c in contacts if c["vip"]),
        "cleanup_candidates": len(cleanup),
        "cleanup_rows": [c["row"] for c in cleanup],
        "estimated_mailable_after_cleaning": max(0, mailable_unique - cleanup_mailable),
        "average_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
        "role_addresses": role,
        "disposable_domains": disposable,
        "free_mail_addresses": free,
        "with_tags": sum(1 for c in contacts if c["tags"]),
        "by_source": dict(by_source.most_common()),
        "top_tags": dict(by_tag.most_common(10)),
        "top_domains": dict(sorted(top_domains.items(), key=lambda kv: (-kv[1], kv[0]))[:5]),
        "top_fixes": dict(sorted(top_fixes.items(), key=lambda kv: (-kv[1], kv[0]))[:5]),
    }


def pct(part, whole):
    return "%.1f" % (100.0 * part / whole) if whole else "0.0"


def render_text(findings, summary, as_of_date, as_of_source, stale_days,
                bulk_threshold, verbose=False, max_examples=3):
    lines = []
    lines.append("%s %s" % (TOOL, __version__))
    lines.append("Contacts: %d" % summary["contacts"])
    lines.append("Health score: %d/100" % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d" % (summary["errors"], summary["warnings"]))
    lines.append("As of: %s (%s)  Stale window: %d days  Bulk threshold: %d"
                 % (as_of_date.isoformat(), as_of_source, stale_days, bulk_threshold))
    lines.append("")
    total = summary["contacts"]
    lines.append("Subscribed: %d  Mailable (unique): %d  VIP: %d"
                 % (summary["subscribed"], summary["mailable"], summary["vip"]))
    lines.append("Role addresses: %d (%s percent)  Disposable domains: %d  Free-mail addresses: %d (%s percent)"
                 % (summary["role_addresses"], pct(summary["role_addresses"], total),
                    summary["disposable_domains"],
                    summary["free_mail_addresses"], pct(summary["free_mail_addresses"], total)))
    rating = summary["average_rating"]
    lines.append("With tags: %d  Average member rating: %s"
                 % (summary["with_tags"], rating if rating is not None else "(none recorded)"))
    lines.append("")
    lines.append("Cleanup candidates: %d" % summary["cleanup_candidates"])
    after = summary["estimated_mailable_after_cleaning"]
    if summary["mailable"]:
        drop = 100.0 * (summary["mailable"] - after) / summary["mailable"]
        lines.append("Estimated mailable after cleaning: %d (%.1f percent lower)" % (after, drop))
    else:
        lines.append("Estimated mailable after cleaning: %d" % after)
    lines.append("Subscribed VIPs are never cleanup candidates, however stale the record.")
    lines.append("")
    lines.append("By status:")
    for status, count in summary["by_status"].items():
        lines.append("  %s: %d" % (status, count))
    if summary["by_source"]:
        lines.append("")
        lines.append("By opt-in source:")
        for source, count in summary["by_source"].items():
            lines.append("  %s: %d" % (source, count))
    if summary["top_tags"]:
        lines.append("")
        lines.append("Top tags:")
        for tag, count in summary["top_tags"].items():
            lines.append("  %s: %d" % (tag, count))
    lines.append("")
    lines.append("Top domains:")
    for domain, count in summary["top_domains"].items():
        lines.append("  %s: %d" % (domain, count))
    if summary["top_fixes"]:
        lines.append("")
        lines.append("Top fixes:")
        for code, count in summary["top_fixes"].items():
            lines.append("  %s x%d" % (code, count))
    if findings:
        lines.append("")
        lines.append("Findings:")
        grouped = defaultdict(list)
        for finding in findings:
            grouped[finding.code].append(finding)
        for code in sorted(grouped, key=lambda c: (grouped[c][0].severity != "error", c)):
            group = grouped[code]
            shown = group if verbose else group[:max_examples]
            for finding in shown:
                where = "row %d" % finding.row if finding.row else "audience"
                lines.append("  [%s] %s (%s, %s): %s" % (
                    finding.severity, code, where, finding.contact, finding.message))
                lines.append("      fix: %s" % finding.fix)
            if len(group) > len(shown):
                lines.append("  ... and %d more %s findings (use --verbose)" % (len(group) - len(shown), code))
    else:
        lines.append("")
        lines.append("No findings. This audience is clean at the checked rules.")
    return "\n".join(lines) + "\n"


def render_csv(findings):
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["severity", "code", "row", "contact", "message", "fix"])
    for finding in findings:
        writer.writerow([finding.severity, finding.code, finding.row,
                         finding.contact, finding.message, finding.fix])
    return buffer.getvalue()


def cleanup_csv(contacts):
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["email", "row", "status", "reasons"])
    for c in contacts:
        if c["cleanup_reasons"] and not (c["vip"] and c["status"] == "subscribed"):
            writer.writerow([c["email"], c["row"], c["status"] or "",
                             ";".join(sorted(set(c["cleanup_reasons"])))])
    return buffer.getvalue()


def build_parser():
    parser = argparse.ArgumentParser(
        prog=TOOL,
        description="Audit a Mailchimp audience CSV export offline.")
    parser.add_argument("csv_file", help="Mailchimp audience CSV path")
    parser.add_argument("--format", choices=["text", "json", "csv"], default="text")
    parser.add_argument("--json", action="store_true", help="shortcut for --format json")
    parser.add_argument("--check", action="store_true",
                        help="CI gate: exit 1 when any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 on warnings as well as errors")
    parser.add_argument("--fail-on", choices=["error", "warning", "never"], default="error")
    parser.add_argument("--stale-days", type=int, default=180,
                        help="days with no update, open or click before a subscriber is stale")
    parser.add_argument("--bulk-threshold", type=int, default=10,
                        help="same-day same-source contacts needed to flag a bulk import smell")
    parser.add_argument("--as-of", metavar="YYYY-MM-DD",
                        help="judge staleness as of this date")
    parser.add_argument("--cleanup-out", "--suppress-out", dest="cleanup_out",
                        metavar="FILE",
                        help="write cleanup candidates to this CSV; nothing is sent anywhere")
    parser.add_argument("--verbose", action="store_true", help="show every finding")
    parser.add_argument("--max-examples", type=int, default=3,
                        help="example findings per check code in text mode")
    parser.add_argument("--out", metavar="FILE", help="write the report to a file")
    parser.add_argument("--version", action="version", version="%s %s" % (TOOL, __version__))
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.stale_days < 0 or args.bulk_threshold < 1 or args.max_examples < 0:
        parser.error("--stale-days and --max-examples must be at least 0, --bulk-threshold at least 1")
    as_of = None
    if args.as_of:
        as_of = parse_date(args.as_of)
        if as_of is None or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.as_of):
            parser.error("--as-of must be YYYY-MM-DD")
    try:
        with open(args.csv_file, "r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                print("error: %s is empty or has no header row" % args.csv_file, file=sys.stderr)
                return 2
            mapping = map_headers(reader.fieldnames)
            if "email" not in mapping:
                print("error: no email column found, so this is not a Mailchimp audience export",
                      file=sys.stderr)
                return 2
            rows = []
            for index, row in enumerate(reader, start=2):
                if row is None:
                    continue
                values = [v for k, v in row.items() if k is not None]
                if not any((v or "").strip() for v in values):
                    continue
                rows.append((index, row))
    except FileNotFoundError:
        print("error: file not found: %s" % args.csv_file, file=sys.stderr)
        return 2
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        print("error: cannot read %s: %s" % (args.csv_file, exc), file=sys.stderr)
        return 2

    findings, contacts, as_of_date, as_of_source, bulk = audit(
        rows, mapping, stale_days=args.stale_days,
        bulk_threshold=args.bulk_threshold, as_of=as_of)
    summary = summarise(findings, contacts, set(mapping))

    fmt = "json" if args.json else args.format
    if fmt == "json":
        report = json.dumps({
            "tool": TOOL,
            "version": __version__,
            "as_of": as_of_date.isoformat(),
            "as_of_source": as_of_source,
            "stale_days": args.stale_days,
            "bulk_threshold": args.bulk_threshold,
            "summary": summary,
            "findings": [f.as_dict() for f in findings],
        }, indent=2) + "\n"
    elif fmt == "csv":
        report = render_csv(findings)
    else:
        report = render_text(findings, summary, as_of_date, as_of_source,
                             args.stale_days, args.bulk_threshold,
                             verbose=args.verbose, max_examples=args.max_examples)

    if args.cleanup_out:
        try:
            with open(args.cleanup_out, "w", encoding="utf-8", newline="") as handle:
                handle.write(cleanup_csv(contacts))
        except OSError as exc:
            print("error: cannot write %s: %s" % (args.cleanup_out, exc), file=sys.stderr)
            return 2
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8", newline="") as handle:
                handle.write(report)
        except OSError as exc:
            print("error: cannot write %s: %s" % (args.out, exc), file=sys.stderr)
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
    if fail_on == "warning" and (summary["errors"] or summary["warnings"]):
        return 1
    if fail_on == "error" and summary["errors"]:
        return 1
    return 0


def main_entry():
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
