#!/usr/bin/env python3
"""Offline auditor for a Shopify customers CSV export.

Zero dependencies, Python 3.9 or newer, standard library only.
Reads the native Shopify customer export (one customer per row)
and reports duplicate emails, marketing consent contradictions,
incomplete default addresses, spend and order count
contradictions and bad data, before the file is imported into
an email platform, a CRM or a new store.
"""
import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation

VERSION = "1.0.0"

# canonical field -> accepted header spellings (lowercase)
FIELD_HEADERS = {
    "first_name": ["first name"],
    "last_name": ["last name"],
    "email": ["email"],
    "accepts_email": ["accepts email marketing"],
    "addr_company": ["default address company"],
    "addr_address1": ["default address address1"],
    "addr_address2": ["default address address2"],
    "addr_city": ["default address city"],
    "addr_province": ["default address province code",
                      "default address province"],
    "addr_country": ["default address country code",
                     "default address country"],
    "addr_zip": ["default address zip",
                 "default address postal code"],
    "addr_phone": ["default address phone"],
    "phone": ["phone"],
    "accepts_sms": ["accepts sms marketing"],
    "total_spent": ["total spent"],
    "total_orders": ["total orders"],
    "note": ["note"],
    "tax_exempt": ["tax exempt"],
    "tags": ["tags"],
}
REQUIRED_FIELDS = ["email", "accepts_email", "total_spent",
                   "total_orders"]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
PROVINCE_RE = re.compile(r"^[A-Z0-9]{2,3}$")
US_ZIP_RE = re.compile(r"^\d{5}(-\d{4})?$")
CA_ZIP_RE = re.compile(r"^[A-Za-z]\d[A-Za-z][ -]?\d[A-Za-z]\d$")
PHONE_CHARS_RE = re.compile(r"^\+?[\d\s().-]+$")

# ISO 3166-1 alpha-2 codes Shopify can write in Country Code.
ISO_COUNTRIES = set(
    "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE "
    "BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD "
    "CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM "
    "DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF "
    "GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU "
    "ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN "
    "KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME "
    "MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA "
    "NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM "
    "PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI "
    "SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK "
    "TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI "
    "VN VU WF WS YE YT ZA ZM ZW".split())
US_STATES = set(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME "
    "MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI "
    "SC SD TN TX UT VT VA WA WV WI WY AS GU MP PR VI UM AA AE AP"
    .split())
CA_PROVINCES = set("AB BC MB NB NL NS NT NU ON PE QC SK YT".split())
# Countries where a postal code is not part of a normal address,
# so a missing Zip there is not an incomplete address.
NO_ZIP_COUNTRIES = {"AE", "HK", "QA", "KW", "BH", "OM"}
# Countries where the province or state code is expected.
PROVINCE_COUNTRIES = {"US", "CA", "AU"}

TRUE_VALUES = {"yes", "true", "1", "y"}
FALSE_VALUES = {"no", "false", "0", "n", ""}


class UsageError(Exception):
    pass


def parse_money(raw):
    """Return (Decimal or None, error code or None)."""
    text = (raw or "").strip()
    if text == "":
        return None, None
    if re.search(r"[^\d.,\-+ ]", text):
        return None, "currency_symbol"
    if "," in text and "." in text:
        return None, "thousands_separator"
    if "," in text:
        # A lone comma is a comma decimal in this export, never valid.
        return None, "comma_decimal"
    try:
        return Decimal(text), None
    except InvalidOperation:
        return None, "not_a_number"


def parse_yes_no(raw):
    """Return True, False, or None for a value Shopify never writes.

    Blank counts as no: that is how the export writes a customer
    who never opted in.
    """
    text = (raw or "").strip().lower()
    if text in TRUE_VALUES:
        return True
    if text in FALSE_VALUES:
        return False
    return None


def valid_email(email):
    if not EMAIL_RE.match(email):
        return False
    local, _, domain = email.partition("@")
    if local.startswith(".") or local.endswith("."):
        return False
    if ".." in email or domain.startswith("-") or domain.endswith("-"):
        return False
    return True


def phone_digits(raw):
    return re.sub(r"\D", "", raw or "")


def valid_phone(raw):
    text = (raw or "").strip()
    if not PHONE_CHARS_RE.match(text):
        return False
    digits = phone_digits(text)
    return 7 <= len(digits) <= 15


def normalize_phone(raw):
    """Key for duplicate suspects: last 10 digits when available,
    so +1 555-010-1234 and 5550101234 match."""
    digits = phone_digits(raw)
    return digits[-10:] if len(digits) >= 10 else digits


def money_str(value):
    return format(value.quantize(Decimal("0.01")), "f")


class Finding:
    def __init__(self, severity, code, row, customer, message, fix):
        self.severity = severity
        self.code = code
        self.row = row
        self.customer = customer
        self.message = message
        self.fix = fix

    def as_dict(self):
        return {"severity": self.severity, "code": self.code,
                "row": self.row, "customer": self.customer,
                "message": self.message, "fix": self.fix}


def customer_label(row):
    email = (row.get("email") or "").strip()
    if email:
        return email
    name = " ".join(p for p in ((row.get("first_name") or "").strip(),
                                (row.get("last_name") or "").strip())
                    if p)
    return name or "(row %d)" % row["_row"]


def audit(rows, opts=None):
    """rows: list of dicts keyed by canonical field, with _row."""
    findings = []

    def add(sev, code, row, customer, msg, fix):
        findings.append(Finding(sev, code, row, customer, msg, fix))

    seen_emails = {}
    suspect_keys = defaultdict(list)

    for r in rows:
        row = r["_row"]
        label = customer_label(r)
        first = (r.get("first_name") or "").strip()
        last = (r.get("last_name") or "").strip()
        email = (r.get("email") or "").strip()
        phone = (r.get("phone") or "").strip()
        addr_phone = (r.get("addr_phone") or "").strip()
        accepts_email = parse_yes_no(r.get("accepts_email"))
        accepts_sms = parse_yes_no(r.get("accepts_sms"))

        if r.get("_extra_cells"):
            add("error", "bad_row", row, label,
                "Row has %d more cell(s) than the header; an "
                "unquoted comma has shifted the columns"
                % r["_extra_cells"],
                "Quote fields that contain commas, for example "
                "the Note or Tags column, and re-export.")

        # Identity and contact.
        if not first and not last:
            add("warning", "missing_name", row, label,
                "Customer has no First Name or Last Name",
                "A nameless record cannot be personalised or "
                "matched with confidence; fill the name or "
                "delete the record.")
        elif valid_email(first) or valid_email(last):
            add("warning", "name_looks_like_email", row, label,
                "Name field holds an email address (%r)"
                % (first if valid_email(first) else last),
                "The name and email columns were probably "
                "swapped on import; move the address to Email.")
        if email:
            if not valid_email(email):
                add("error", "invalid_email", row, label,
                    "Email %r does not look like an email address"
                    % email,
                    "Fix the address; mail to it will bounce and "
                    "hurt sender reputation.")
            key = email.lower()
            if key in seen_emails:
                add("error", "duplicate_email", row, label,
                    "Email %s already appears on row %d; Shopify "
                    "keys customers by email, so one of these "
                    "records will fail or overwrite on import"
                    % (email, seen_emails[key]),
                    "Merge the two records, keeping the one with "
                    "the orders and the consent history.")
            else:
                seen_emails[key] = row
        elif phone:
            add("warning", "missing_email", row, label,
                "Customer has a phone but no Email",
                "No order confirmations, receipts or email "
                "marketing can reach this customer.")
        else:
            add("error", "missing_contact", row, label,
                "Customer has neither Email nor Phone",
                "An unreachable record is dead weight in every "
                "import; add a contact or delete it.")

        # Marketing consent.
        for field, value, parsed in (
                ("Accepts Email Marketing", r.get("accepts_email"),
                 accepts_email),
                ("Accepts SMS Marketing", r.get("accepts_sms"),
                 accepts_sms)):
            if parsed is None:
                add("error", "invalid_marketing_value", row, label,
                    "%s value %r is not yes or no"
                    % (field, (value or "").strip()),
                    "Write yes or no; anything else is dropped "
                    "or guessed at on import, which is a consent "
                    "risk.")
        if accepts_email and not email:
            add("error", "email_marketing_no_email", row, label,
                "Accepts Email Marketing is yes but Email is "
                "empty; the consent points at nobody",
                "Add the email the consent belongs to, or set "
                "the flag to no.")
        if accepts_sms and not phone:
            add("error", "sms_marketing_no_phone", row, label,
                "Accepts SMS Marketing is yes but Phone is "
                "empty; the consent points at nobody",
                "Add the phone the consent belongs to, or set "
                "the flag to no.")
        if accepts_sms and phone and not phone.startswith("+"):
            add("warning", "sms_phone_not_e164", row, label,
                "Accepts SMS Marketing is yes but Phone %r is "
                "not in international format (no leading +)"
                % phone,
                "Rewrite the number as +<country code><number>, "
                "for example +15550101234, or SMS sends fail.")

        # Phones.
        if phone and not valid_phone(phone):
            add("error", "invalid_phone", row, label,
                "Phone %r is not a dialable number" % phone,
                "Use digits with an optional leading +, for "
                "example +15550101234; extensions and letters "
                "break SMS and click-to-call.")
        if addr_phone and not valid_phone(addr_phone):
            add("error", "invalid_address_phone", row, label,
                "Default Address Phone %r is not a dialable "
                "number" % addr_phone,
                "Use digits with an optional leading +, for "
                "example +15550101234.")

        # Default address.
        addr = {f: (r.get(f) or "").strip() for f in (
            "addr_company", "addr_address1", "addr_address2",
            "addr_city", "addr_province", "addr_country", "addr_zip")}
        country = addr["addr_country"]
        province = addr["addr_province"]
        if country:
            if COUNTRY_RE.match(country):
                if country not in ISO_COUNTRIES:
                    add("warning", "unknown_country_code", row, label,
                        "Default Address Country Code %r is not an "
                        "ISO country code" % country,
                        "Use the two letter ISO code, for example "
                        "US, GB or PK.")
            elif re.fullmatch(r"[A-Za-z]{2}", country):
                add("warning", "country_code_case", row, label,
                    "Default Address Country Code %r is not "
                    "uppercase" % country,
                    "Shopify writes uppercase codes like US; "
                    "lowercase values fail strict imports.")
            else:
                add("error", "invalid_country_code", row, label,
                    "Default Address Country Code %r is not a two "
                    "letter code" % country,
                    "Use the two letter ISO code, for example US, "
                    "GB or PK, not the country name.")
        if province:
            if PROVINCE_RE.match(province):
                upper_country = country.upper()
                known = None
                if upper_country == "US":
                    known = US_STATES
                elif upper_country == "CA":
                    known = CA_PROVINCES
                if known is not None and province not in known:
                    add("warning", "unknown_province_code", row, label,
                        "Default Address Province Code %r is not a "
                        "%s state or province code"
                        % (province, upper_country),
                        "Check the code against the country; a "
                        "wrong province misroutes tax and shipping.")
            elif re.fullmatch(r"[A-Za-z0-9]{2,3}", province):
                add("warning", "province_code_case", row, label,
                    "Default Address Province Code %r is not "
                    "uppercase" % province,
                    "Shopify writes uppercase codes like CA or "
                    "ON; lowercase values fail strict imports.")
            else:
                add("error", "invalid_province_code", row, label,
                    "Default Address Province Code %r is not a "
                    "two or three character code" % province,
                    "Use the code, for example CA or ON, not the "
                    "full province name.")
        if any(addr.values()):
            missing = []
            if not addr["addr_address1"]:
                missing.append("Default Address Address1")
            if not addr["addr_city"]:
                missing.append("Default Address City")
            if not country:
                missing.append("Default Address Country Code")
            if country.upper() in PROVINCE_COUNTRIES \
                    and not province:
                missing.append("Default Address Province Code")
            if not addr["addr_zip"] \
                    and country.upper() not in NO_ZIP_COUNTRIES:
                missing.append("Default Address Zip")
            if missing:
                add("warning", "incomplete_default_address", row,
                    label,
                    "Default address is partly filled but missing: "
                    "%s" % ", ".join(missing),
                    "Complete the address or clear it; a half "
                    "address fails at checkout and on labels.")
        zip_code = addr["addr_zip"]
        if zip_code:
            upper_country = country.upper()
            bad_zip = None
            if upper_country == "US" and not US_ZIP_RE.match(zip_code):
                bad_zip = "a US ZIP is 5 digits, optionally -4 more"
            elif upper_country == "CA" \
                    and not CA_ZIP_RE.match(zip_code):
                bad_zip = "a Canadian postal code looks like K1A 0B1"
            elif len(zip_code) > 12 or not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9 -]*", zip_code):
                bad_zip = "it contains characters no postal code uses"
            if bad_zip:
                add("warning", "invalid_zip", row, label,
                    "Default Address Zip %r looks wrong: %s"
                    % (zip_code, bad_zip),
                    "Check the postal code against the city and "
                    "country before this address is used.")

        # Spend and order counts.
        spent, spent_err = parse_money(r.get("total_spent"))
        if spent_err:
            add("error", "invalid_total_spent", row, label,
                "Total Spent value %r is not a plain number (%s)"
                % ((r.get("total_spent") or "").strip(),
                   spent_err.replace("_", " ")),
                "Write amounts as plain decimals like 149.99, no "
                "currency symbol, thousands comma or comma decimal.")
        elif spent is not None and spent < 0:
            add("error", "negative_total_spent", row, label,
                "Total Spent is negative (%s)" % money_str(spent),
                "Lifetime spend cannot be below zero; check for "
                "a refund recorded in the wrong column.")
        orders_raw = (r.get("total_orders") or "").strip()
        orders = None
        if orders_raw:
            if not re.fullmatch(r"-?\d+", orders_raw):
                add("error", "invalid_total_orders", row, label,
                    "Total Orders value %r is not a whole number"
                    % orders_raw,
                    "Order counts are whole numbers; check for a "
                    "spreadsheet decimal like 3.00.")
            else:
                orders = int(orders_raw)
                if orders < 0:
                    add("error", "negative_total_orders", row, label,
                        "Total Orders is negative (%d)" % orders,
                        "An order count cannot be below zero.")
        if spent is None and not spent_err \
                and not (r.get("total_spent") or "").strip():
            add("warning", "missing_total_spent", row, label,
                "Total Spent is empty",
                "Fill it or segmentation by lifetime value "
                "treats this customer as unknown.")
        if not orders_raw:
            add("warning", "missing_total_orders", row, label,
                "Total Orders is empty",
                "Fill it so repeat-buyer segments are honest.")
        if orders is not None and orders > 0 and spent == 0:
            add("warning", "orders_without_spent", row, label,
                "Total Orders is %d but Total Spent is 0.00"
                % orders,
                "Either every order was free, or the spend was "
                "lost in a migration; confirm before using "
                "either number.")
        if spent is not None and spent > 0 and orders == 0:
            add("warning", "spent_without_orders", row, label,
                "Total Spent is %s but Total Orders is 0"
                % money_str(spent),
                "Spend with no orders usually means orders were "
                "deleted or the count failed to import.")

        # Tax exempt.
        tax_exempt = parse_yes_no(r.get("tax_exempt"))
        if tax_exempt is None:
            add("error", "invalid_tax_exempt", row, label,
                "Tax Exempt value %r is not yes or no"
                % (r.get("tax_exempt") or "").strip(),
                "Write yes or no; a guessed value can exempt "
                "the wrong customer from tax.")
        elif tax_exempt and not addr["addr_company"]:
            add("warning", "tax_exempt_without_company", row, label,
                "Tax Exempt is yes but Default Address Company "
                "is empty",
                "Tax exemption is normally a business account; "
                "record the company and keep the certificate on "
                "file.")

        # Tags.
        tags_raw = r.get("tags") or ""
        if tags_raw.strip():
            segments = tags_raw.split(",")
            tags = [s.strip() for s in segments]
            if any(t == "" for t in tags):
                add("warning", "empty_tag_segment", row, label,
                    "Tags %r contain an empty segment (a doubled "
                    "or trailing comma)" % tags_raw.strip(),
                    "Remove the stray comma; empty tags break "
                    "segment filters that match on tag lists.")
            lowered = [t.lower() for t in tags if t]
            dupes = sorted({t for t in lowered
                            if lowered.count(t) > 1})
            if dupes:
                add("warning", "duplicate_tags", row, label,
                    "Tags repeat %s (case-insensitive)"
                    % ", ".join(repr(t) for t in dupes),
                    "Keep one copy of each tag so counts and "
                    "segments stay clean.")
            for t in tags:
                if len(t) > 255:
                    add("warning", "long_tag", row, label,
                        "Tag %r is %d characters; Shopify tags cap "
                        "at 255" % (t[:40] + "...", len(t)),
                        "Shorten the tag; overlong tags are "
                        "truncated or rejected on import.")
                    break

        # Suspect duplicates: same phone and same name.
        full_name = " ".join(p for p in (first, last) if p).lower()
        key_phone = normalize_phone(phone or addr_phone)
        if key_phone and full_name:
            suspect_keys[(key_phone, full_name)].append(
                (row, label, email.lower()))

    for (phone_key, name), entries in suspect_keys.items():
        if len(entries) < 2:
            continue
        emails = {e[2] for e in entries if e[2]}
        if len(emails) <= 1 and len(entries) == len(
                [e for e in entries if e[2]]):
            # Same email on every row: duplicate_email already
            # covers this group, do not double-report it.
            continue
        rows_list = ", ".join(str(e[0]) for e in entries)
        add("warning", "suspect_duplicate_customer", entries[0][0],
            entries[0][1],
            "Rows %s share the name %r and a phone ending %s; "
            "likely one person with two records"
            % (rows_list, name, phone_key[-4:]),
            "Merge the records, or confirm they are genuinely "
            "different people sharing a phone.")

    return findings


def summarize(rows, findings):
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    denom = max(len(rows), 1)
    health = max(0, 100 - (100 * len(errors)
                           + 20 * len(warnings)) // denom)
    email_yes = sum(1 for r in rows
                    if parse_yes_no(r.get("accepts_email")) is True)
    sms_yes = sum(1 for r in rows
                  if parse_yes_no(r.get("accepts_sms")) is True)
    tax_yes = sum(1 for r in rows
                  if parse_yes_no(r.get("tax_exempt")) is True)
    countries = Counter(
        (r.get("addr_country") or "").strip().upper() or "(none)"
        for r in rows)
    total_spent = Decimal("0")
    total_orders = 0
    for r in rows:
        value, err = parse_money(r.get("total_spent"))
        if value is not None and not err:
            total_spent += value
        raw = (r.get("total_orders") or "").strip()
        if re.fullmatch(r"-?\d+", raw or ""):
            total_orders += int(raw)
    dup_groups = len({f.customer.lower() for f in findings
                      if f.code == "duplicate_email"})
    by_code = Counter(f.code for f in findings)
    return {
        "customers": len(rows),
        "errors": len(errors), "warnings": len(warnings),
        "health_score": health,
        "accepts_email_marketing": email_yes,
        "accepts_sms_marketing": sms_yes,
        "tax_exempt": tax_yes,
        "duplicate_email_customers": dup_groups,
        "countries": dict(countries.most_common()),
        "total_spent_sum": money_str(total_spent),
        "total_orders_sum": total_orders,
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts):
    lines = []
    lines.append("shopify-customer-doctor %s" % VERSION)
    lines.append("Customers: %d" % summary["customers"])
    lines.append("Health score: %d/100" % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    lines.append("")
    lines.append("Accepts email marketing: %d  "
                 "Accepts SMS marketing: %d  Tax exempt: %d"
                 % (summary["accepts_email_marketing"],
                    summary["accepts_sms_marketing"],
                    summary["tax_exempt"]))
    lines.append("Lifetime spend in file: %s across %d orders"
                 % (summary["total_spent_sum"],
                    summary["total_orders_sum"]))
    if summary["countries"]:
        lines.append("Default address countries:")
        for code, count in summary["countries"].items():
            lines.append("  %-8s %d" % (code, count))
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
                             % (where, f.customer, f.message))
                lines.append("    fix: %s" % f.fix)
            if len(group) > len(shown):
                lines.append("  ... and %d more (use --verbose)"
                             % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. This export is clean.")
    return "\n".join(lines) + "\n"


def diff_customers(old_rows, new_rows):
    def index(rows):
        by_email = defaultdict(list)
        for row in rows:
            email = row["email"].strip().casefold()
            if email:
                by_email[email].append(row)
        return by_email

    old, new = index(old_rows), index(new_rows)
    changed, ambiguous = {}, []
    for email in sorted(old.keys() & new.keys()):
        if len(old[email]) != 1 or len(new[email]) != 1:
            ambiguous.append(email)
            continue
        before, after = old[email][0], new[email][0]
        fields = {}
        for key in ("accepts_email", "accepts_sms", "total_orders", "tags"):
            if key in before and key in after:
                a, b = before[key].strip(), after[key].strip()
                if a != b:
                    fields[key] = {"old": a, "new": b}
        if fields:
            changed[email] = fields
    return {"added": sorted(new.keys() - old.keys()),
            "removed": sorted(old.keys() - new.keys()),
            "changed": changed, "ambiguous": ambiguous}


def diff_lines(diff):
    for group in ("added", "removed", "ambiguous"):
        for email in diff[group]:
            yield group, email, group.capitalize()
    labels = {"accepts_email": "Accepts Email Marketing",
              "accepts_sms": "Accepts SMS Marketing",
              "total_orders": "Total Orders", "tags": "Tags"}
    for email, fields in diff["changed"].items():
        for key, values in fields.items():
            yield "changed", email, "%s: %s -> %s" % (
                labels[key], values["old"], values["new"])


def render_csv(findings, diff=None):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["severity", "code", "row", "customer",
                     "message", "fix"])
    for f in findings:
        writer.writerow([f.severity, f.code, f.row, f.customer,
                         f.message, f.fix])
    if diff is not None:
        for group, email, message in diff_lines(diff):
            writer.writerow(["info", "diff_" + group, "", email,
                             message, ""])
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
    lower = [h.lower() for h in header]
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
            "like a Shopify customers export."
            % ", ".join(missing))
    rows = []
    for idx, cells in enumerate(reader, start=2):
        if not any(c.strip() for c in cells):
            continue
        record = {"_row": idx,
                  "_extra_cells": max(0, len(cells) - len(header))}
        for field, col in col_for.items():
            record[field] = cells[col] if col < len(cells) else ""
        rows.append(record)
    return rows, header


def build_parser():
    p = argparse.ArgumentParser(
        prog="shopify-customer-doctor",
        description="Audit a Shopify customers CSV export "
                    "offline: duplicate emails, consent "
                    "contradictions, incomplete addresses, "
                    "spend contradictions and bad data.")
    p.add_argument("csv_file", help="Shopify customers CSV path")
    p.add_argument("--diff", metavar="OLD.csv",
                   help="compare customers to an older export by email")
    p.add_argument("--format", choices=["text", "json", "csv"],
                   default="text")
    p.add_argument("--json", action="store_true",
                   help="shortcut for --format json")
    p.add_argument("--check", action="store_true",
                   help="CI gate: exit 1 when any error is found")
    p.add_argument("--strict", action="store_true",
                   help="exit 1 on warnings as well as errors")
    p.add_argument("--fail-on", choices=["error", "warning", "never"],
                   default="error")
    p.add_argument("--verbose", action="store_true",
                   help="show every finding, not just examples")
    p.add_argument("--max-examples", type=int, default=3)
    p.add_argument("--out", help="write the report to this file")
    p.add_argument("--version", action="version",
                   version="shopify-customer-doctor " + VERSION)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    fmt = "json" if args.json else args.format
    try:
        rows, header = load_rows(args.csv_file)
        diff = None
        if args.diff is not None:
            old_rows, _ = load_rows(args.diff)
            diff = diff_customers(old_rows, rows)
    except UsageError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    opts = {"verbose": args.verbose,
            "max_examples": max(args.max_examples, 0)}
    findings = audit(rows, opts)
    summary = summarize(rows, findings)
    if fmt == "json":
        data = {"tool": "shopify-customer-doctor", "version": VERSION,
                "summary": summary,
                "findings": [f.as_dict() for f in findings]}
        if diff is not None:
            data["diff"] = diff
        report = json.dumps(data, indent=2) + "\n"
    elif fmt == "csv":
        report = render_csv(findings, diff)
    else:
        report = render_text(summary, findings, opts)
        if diff is not None:
            lines = ["%s: %s" % (email, message)
                     for _, email, message in diff_lines(diff)]
            report += "\nCustomer changes\n"
            report += "\n".join(lines or ["No changes"]) + "\n"
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(report)
        except OSError as exc:
            print("error: cannot write %s: %s"
                  % (args.out, exc.strerror or exc), file=sys.stderr)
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
