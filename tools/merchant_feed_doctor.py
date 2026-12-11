#!/usr/bin/env python3
"""Offline preflight auditor for a Google Merchant Center product feed.

Reads one TSV or CSV feed file, checks it against the product data
specification rules that cause disapprovals or limited eligibility,
and prints a report. No account, no API key, no network.
Zero dependencies, Python 3.9 or newer.
"""

import argparse
import csv
import io
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

VERSION = "1.0.0"

REQUIRED_COLUMNS = [
    "id", "title", "description", "link", "image_link",
    "availability", "price",
]

OPTIONAL_COLUMNS = [
    "brand", "gtin", "mpn", "identifier_exists", "condition",
    "sale_price", "sale_price_effective_date",
    "google_product_category", "product_type", "item_group_id",
    "color", "size", "gender", "age_group", "material", "pattern",
    "additional_image_link", "shipping", "shipping_weight", "tax",
    "custom_label_0", "custom_label_1", "custom_label_2",
    "custom_label_3", "custom_label_4", "availability_date",
    "expiration_date", "adult", "multipack", "is_bundle",
    "unit_pricing_measure", "unit_pricing_base_measure",
]

RECOGNISED_COLUMNS = REQUIRED_COLUMNS + OPTIONAL_COLUMNS

AVAILABILITY_VALUES = {"in_stock", "out_of_stock", "preorder", "backorder"}
SPACED_AVAILABILITY = {
    "in stock": "in_stock",
    "out of stock": "out_of_stock",
    "pre order": "preorder",
    "pre-order": "preorder",
    "back order": "backorder",
    "back-order": "backorder",
}
CONDITION_VALUES = {"new", "refurbished", "used"}
IDENTIFIER_VALUES = {"yes", "no"}
IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff",
}
PROMO_PATTERNS = [
    r"free shipping", r"\bsale\b", r"best price", r"buy now",
    r"\d+\s*%\s*off", r"%\s*off", r"\bdiscount\b", r"lowest price",
    r"limited time", r"order now", r"\bclearance\b", r"cheap(est)?\b",
]
PROMO_RE = re.compile("|".join(PROMO_PATTERNS), re.IGNORECASE)
HTML_RE = re.compile(r"</?[a-zA-Z][^>]*>")
SCIENTIFIC_RE = re.compile(r"^\d+(\.\d+)?[eE][+-]?\d+$")
PRICE_RE = re.compile(r"^(\d+(?:\.\d{1,2})?)\s+([A-Za-z]{3})$")
BARE_NUMBER_RE = re.compile(r"^\d+(?:\.\d+)?$")
COMMA_DECIMAL_RE = re.compile(r"^\d+,\d{1,2}(\s+[A-Za-z]{3})?$")

# code -> (severity, plain description)
CHECK_INFO = {
    "missing_required_value": ("error", "a required attribute is blank"),
    "duplicate_id": ("error", "the same id appears on more than one row"),
    "id_too_long": ("error", "id is over 50 characters"),
    "title_too_long": ("error", "title is over 150 characters"),
    "description_too_long": ("error", "description is over 5,000 characters"),
    "invalid_availability": ("error", "availability is not an accepted value"),
    "invalid_price_format": ("error", "price is not a number plus a currency code"),
    "invalid_sale_price": ("error", "sale_price is malformed or not below price"),
    "invalid_link": ("error", "link or image_link is not a clean http(s) URL"),
    "invalid_gtin_length": ("error", "gtin digit count is not 8, 12, 13 or 14"),
    "invalid_gtin_format": ("error", "gtin contains characters that are not digits"),
    "invalid_gtin_check_digit": ("error", "gtin check digit does not validate"),
    "scientific_notation_gtin": ("error", "gtin was corrupted into scientific notation"),
    "duplicate_gtin": ("error", "the same gtin sits on rows with different ids"),
    "missing_brand": ("error", "a new product has no brand"),
    "no_identifier": ("error", "no gtin, no mpn and identifier_exists is not no"),
    "invalid_condition": ("error", "condition is not new, refurbished or used"),
    "invalid_identifier_exists": ("error", "identifier_exists is not yes or no"),
    "preorder_without_date": ("error", "preorder has no usable availability_date"),
    "sale_window_invalid": ("error", "sale_price_effective_date is not a live ISO range"),
    "variant_without_group": ("error", "item_group_id appears on exactly one row"),
    "duplicate_variant": ("error", "variants in one group share color and size"),
    "missing_google_product_category": ("warning", "google_product_category is blank"),
    "missing_product_type": ("warning", "product_type is blank"),
    "title_all_caps": ("warning", "title is mostly uppercase"),
    "title_promotional": ("warning", "title contains promotional phrases"),
    "description_html": ("warning", "description contains HTML tags"),
    "description_short": ("warning", "description is under 50 characters"),
    "no_additional_images": ("warning", "additional_image_link is blank"),
    "image_url_suspicious": ("warning", "image_link has no image file extension"),
    "apparel_missing_attributes": ("warning", "apparel row misses gender, age_group, color or size"),
    "missing_shipping": ("warning", "shipping is blank"),
    "brand_too_long": ("warning", "brand is over 70 characters"),
    "mpn_too_long": ("warning", "mpn is over 70 characters"),
    "custom_label_gap": ("warning", "a custom_label is set while the previous one is blank"),
    "expired_offer": ("warning", "expiration_date is in the past"),
    "invalid_expiration_date": ("warning", "expiration_date cannot be parsed"),
    "preorder_date_past": ("warning", "preorder availability_date is in the past"),
    "price_currency_mix": ("warning", "more than one currency code in the file"),
    "unknown_columns": ("info", "columns Google does not recognise"),
    "blank_rows": ("info", "blank rows were skipped"),
    "id_trailing_whitespace": ("info", "ids carry leading or trailing whitespace"),
    "availability_case": ("info", "availability case differs from the lowercase form"),
    "duplicate_columns": ("info", "a column name appears more than once"),
}

SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}


class FeedError(Exception):
    """Unreadable input. Maps to exit code 2."""


def gtin_check_digit(payload):
    """Return the expected check digit for a GTIN payload string."""
    total = 0
    for index, char in enumerate(reversed(payload)):
        total += int(char) * (3 if index % 2 == 0 else 1)
    return str((10 - total % 10) % 10)


def gtin_is_valid(digits):
    return (
        digits.isdigit()
        and len(digits) in (8, 12, 13, 14)
        and gtin_check_digit(digits[:-1]) == digits[-1]
    )


def parse_price(value):
    """Parse '15.00 USD'. Return (Decimal, currency, error_message)."""
    text = value.strip()
    match = PRICE_RE.match(text)
    if match:
        amount = Decimal(match.group(1))
        currency = match.group(2).upper()
        if amount <= 0:
            return None, currency, "amount is zero or negative"
        return amount, currency, None
    if COMMA_DECIMAL_RE.match(text):
        return None, None, "comma decimal separator, use a dot, for example 15.00 EUR"
    if any(symbol in text for symbol in "$€£¥₹"):
        return None, None, "currency symbol present, use an ISO 4217 code, for example 15.00 USD"
    if BARE_NUMBER_RE.match(text):
        return None, None, "bare number with no currency code, for example 15.00 USD"
    if re.match(r"^-\d", text):
        return None, None, "amount is zero or negative"
    return None, None, "expected a number plus an ISO 4217 code, for example 15.00 USD"


def parse_date_value(value):
    """Parse an ISO date or datetime. Return a date or None."""
    text = value.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def normalize_header(name):
    text = name.strip().strip("[]").strip().lower()
    return re.sub(r"[\s\-]+", "_", text)


class Auditor:
    def __init__(self, today=None, apparel_check=True, shipping_check=True,
                 verbose=False):
        self.today = today or date.today()
        self.apparel_check = apparel_check
        self.shipping_check = shipping_check
        self.verbose = verbose
        self.findings = []

    def add(self, code, row=None, product_id="", message="", fix="",
            affected=1, rows=None, examples=None):
        severity = CHECK_INFO[code][0]
        self.findings.append({
            "code": code,
            "severity": severity,
            "row": row,
            "rows": rows if rows is not None else ([row] if row else []),
            "id": product_id,
            "message": message,
            "fix": fix,
            "affected_rows": affected,
            "examples": examples or ([product_id] if product_id else []),
        })

    def audit(self, path, delimiter="auto"):
        text, delimiter_name, delim_char = read_feed(path, delimiter)
        reader = csv.reader(io.StringIO(text), delimiter=delim_char)
        raw_rows = list(reader)
        if not raw_rows:
            raise FeedError("file is empty: no header row")
        header_raw = raw_rows[0]
        headers = [normalize_header(name) for name in header_raw]
        duplicate_columns = [name for name, count in
                             Counter(headers).items() if count > 1 and name]
        column_index = {}
        for index, name in enumerate(headers):
            if name and name not in column_index:
                column_index[name] = index
        missing = [name for name in REQUIRED_COLUMNS
                   if name not in column_index]
        if missing:
            raise FeedError(
                "missing required column(s): " + ", ".join(missing))

        rows = []
        blank_rows = 0
        for offset, raw in enumerate(raw_rows[1:], start=2):
            if not raw or all(not cell.strip() for cell in raw):
                blank_rows += 1
                continue
            record = {}
            raw_record = {}
            for name, index in column_index.items():
                cell = raw[index] if index < len(raw) else ""
                raw_record[name] = cell
                record[name] = cell.strip()
            rows.append({"row": offset, "values": record, "raw": raw_record})
        if not rows:
            raise FeedError("file has a header row but no product rows")

        unknown = [name for name in headers
                   if name and name not in RECOGNISED_COLUMNS]
        self._check_rows(rows)
        self._check_groups(rows)
        if unknown:
            self.add("unknown_columns",
                     message="unknown column(s): " + ", ".join(sorted(set(unknown))),
                     fix="Rename to a Google attribute name or drop the column; unknown columns are ignored by Google.")
        if blank_rows:
            self.add("blank_rows", affected=blank_rows,
                     message="%d blank row(s) skipped" % blank_rows,
                     fix="Remove blank rows from the feed file.")
        if duplicate_columns:
            self.add("duplicate_columns",
                     message="duplicate column(s), first one wins: "
                             + ", ".join(sorted(duplicate_columns)),
                     fix="Keep one column per attribute name.")

        return self._report(path, rows, headers, column_index,
                            delimiter_name, unknown, blank_rows)

    # -- per-row checks -------------------------------------------------
    def _check_rows(self, rows):
        no_additional = []
        missing_shipping = []
        availability_case = []
        id_whitespace = []
        currencies = Counter()

        for entry in rows:
            row = entry["row"]
            v = entry["values"]
            pid = v.get("id", "")

            def add(code, message, fix):
                self.add(code, row=row, product_id=pid,
                         message=message, fix=fix)

            if entry["raw"].get("id", "") != pid and pid:
                id_whitespace.append(entry)

            for name in REQUIRED_COLUMNS:
                if not v.get(name, ""):
                    add("missing_required_value",
                        "%s is blank" % name,
                        "Fill in %s; Google requires it on every offer." % name)

            if len(pid) > 50:
                add("id_too_long", "id is %d characters" % len(pid),
                    "Shorten id to 50 characters or fewer.")
            title = v.get("title", "")
            if len(title) > 150:
                add("title_too_long", "title is %d characters" % len(title),
                    "Shorten title to 150 characters or fewer.")
            description = v.get("description", "")
            if len(description) > 5000:
                add("description_too_long",
                    "description is %d characters" % len(description),
                    "Shorten description to 5,000 characters or fewer.")

            availability_raw = v.get("availability", "")
            availability = availability_raw.lower()
            if availability_raw:
                if availability in SPACED_AVAILABILITY:
                    add("invalid_availability",
                        "availability %r uses spaces" % availability_raw,
                        "Use %s with underscores." % SPACED_AVAILABILITY[availability])
                    availability = SPACED_AVAILABILITY[availability]
                elif availability not in AVAILABILITY_VALUES:
                    add("invalid_availability",
                        "availability %r is not accepted" % availability_raw,
                        "Use in_stock, out_of_stock, preorder or backorder.")
                elif availability_raw != availability:
                    availability_case.append(entry)

            price_amount = None
            price_currency = None
            if v.get("price"):
                price_amount, price_currency, error = parse_price(v["price"])
                if error:
                    add("invalid_price_format",
                        "price %r: %s" % (v["price"], error),
                        "Write price as a number plus ISO 4217 code, for example 15.00 USD.")
                elif price_currency:
                    currencies[price_currency] += 1
                    entry["price_amount"] = price_amount
                    entry["price_currency"] = price_currency

            if v.get("sale_price"):
                sale_amount, sale_currency, error = parse_price(v["sale_price"])
                if error:
                    add("invalid_sale_price",
                        "sale_price %r: %s" % (v["sale_price"], error),
                        "Write sale_price as a number plus ISO 4217 code, for example 12.00 USD.")
                elif price_amount is not None:
                    if sale_currency != price_currency:
                        add("invalid_sale_price",
                            "sale_price currency %s differs from price currency %s"
                            % (sale_currency, price_currency),
                            "Use the same currency for price and sale_price.")
                    elif sale_amount >= price_amount:
                        add("invalid_sale_price",
                            "sale_price %s is not below price %s"
                            % (v["sale_price"], v["price"]),
                            "Set sale_price below price, or drop sale_price.")

            for field in ("link", "image_link"):
                value = v.get(field, "")
                if value and not is_clean_url(value):
                    add("invalid_link",
                        "%s %r is not a clean http(s) URL" % (field, value),
                        "Use a full http:// or https:// URL with no spaces.")

            self._check_gtin(entry, add)

            condition = v.get("condition", "").lower()
            if v.get("condition") and condition not in CONDITION_VALUES:
                add("invalid_condition",
                    "condition %r is not accepted" % v["condition"],
                    "Use new, refurbished or used.")
            if condition in ("", "new") and not v.get("brand"):
                add("missing_brand",
                    "condition is %s but brand is blank"
                    % (condition or "blank (treated as new)"),
                    "Add the brand, or set condition if the item is not new.")
            if len(v.get("brand", "")) > 70:
                add("brand_too_long",
                    "brand is %d characters" % len(v["brand"]),
                    "Shorten brand to 70 characters or fewer.")
            if len(v.get("mpn", "")) > 70:
                add("mpn_too_long", "mpn is %d characters" % len(v["mpn"]),
                    "Shorten mpn to 70 characters or fewer.")

            identifier = v.get("identifier_exists", "").lower()
            if v.get("identifier_exists") and identifier not in IDENTIFIER_VALUES:
                add("invalid_identifier_exists",
                    "identifier_exists %r is not yes or no"
                    % v["identifier_exists"],
                    "Use yes or no.")
            if not v.get("gtin") and not v.get("mpn") and identifier != "no":
                add("no_identifier",
                    "gtin and mpn are both blank and identifier_exists is not no",
                    "Add a gtin or mpn, or set identifier_exists to no for a product with no identifier.")

            if availability == "preorder":
                when = parse_date_value(v.get("availability_date", ""))
                if when is None:
                    add("preorder_without_date",
                        "preorder with blank or unparseable availability_date %r"
                        % v.get("availability_date", ""),
                        "Add an ISO 8601 availability_date, for example 2027-01-15.")
                elif when < self.today:
                    add("preorder_date_past",
                        "availability_date %s is before %s"
                        % (when.isoformat(), self.today.isoformat()),
                        "Move availability_date to the real release date, or switch availability to in_stock.")

            if v.get("sale_price_effective_date"):
                self._check_sale_window(entry, add)

            # warnings
            if not v.get("google_product_category"):
                add("missing_google_product_category",
                    "google_product_category is blank",
                    "Add the closest Google product category for better matching.")
            if not v.get("product_type"):
                add("missing_product_type", "product_type is blank",
                    "Add your own product_type path, for example Home > Kitchen > Mugs.")
            letters = [char for char in title if char.isalpha()]
            if len(letters) >= 10:
                upper = sum(1 for char in letters if char.isupper())
                if upper / len(letters) > 0.80:
                    add("title_all_caps",
                        "title is %d%% uppercase" % round(100 * upper / len(letters)),
                        "Use normal title case; all-caps titles lose visibility.")
            promo = PROMO_RE.search(title)
            if promo:
                add("title_promotional",
                    "title contains promotional phrase %r" % promo.group(0),
                    "Remove promotional text from the title; put offers in promotion attributes.")
            if description and HTML_RE.search(description):
                add("description_html", "description contains HTML tags",
                    "Strip HTML tags; Google wants plain text in description.")
            if description and len(description) < 50:
                add("description_short",
                    "description is %d characters" % len(description),
                    "Write at least 50 characters describing the product.")
            if not v.get("additional_image_link"):
                no_additional.append(entry)
            image = v.get("image_link", "")
            if image and is_clean_url(image):
                path = urlparse(image).path.lower()
                if not any(path.endswith(ext) for ext in IMAGE_EXTENSIONS):
                    add("image_url_suspicious",
                        "image_link path %r has no image extension" % path,
                        "Point image_link at a jpg, png or webp file; extensionless URLs often fail image checks.")
            if self.apparel_check:
                category_text = (v.get("google_product_category", "") + " "
                                 + v.get("product_type", "")).lower()
                if "apparel" in category_text or "clothing" in category_text:
                    missing = [name for name in
                               ("gender", "age_group", "color", "size")
                               if not v.get(name)]
                    if missing:
                        add("apparel_missing_attributes",
                            "apparel row misses " + ", ".join(missing),
                            "Add gender, age_group, color and size for apparel.")
            if self.shipping_check and not v.get("shipping"):
                missing_shipping.append(entry)
            for index in range(1, 5):
                if v.get("custom_label_%d" % index) and not v.get(
                        "custom_label_%d" % (index - 1)):
                    add("custom_label_gap",
                        "custom_label_%d is set while custom_label_%d is blank"
                        % (index, index - 1),
                        "Fill custom labels from custom_label_0 upward with no gaps.")
            if v.get("expiration_date"):
                when = parse_date_value(v["expiration_date"])
                if when is None:
                    add("invalid_expiration_date",
                        "expiration_date %r cannot be parsed"
                        % v["expiration_date"],
                        "Use an ISO 8601 date, for example 2027-01-15.")
                elif when < self.today:
                    add("expired_offer",
                        "expiration_date %s is before %s"
                        % (when.isoformat(), self.today.isoformat()),
                        "Extend expiration_date or remove the expired offer.")

        self._summarised("no_additional_images", no_additional,
                         "additional_image_link is blank",
                         "Add extra product images; more images lift click-through.")
        self._summarised("missing_shipping", missing_shipping,
                         "shipping is blank",
                         "Add shipping, or pass --no-shipping-check if shipping is set in account settings.")
        if availability_case:
            self.add("availability_case", affected=len(availability_case),
                     rows=[e["row"] for e in availability_case],
                     examples=[e["values"].get("id", "") for e in availability_case[:3]],
                     message="%d row(s) use non-lowercase availability, accepted"
                             % len(availability_case),
                     fix="Prefer the lowercase form, for example in_stock.")
        if id_whitespace:
            self.add("id_trailing_whitespace", affected=len(id_whitespace),
                     rows=[e["row"] for e in id_whitespace],
                     examples=[e["values"].get("id", "") for e in id_whitespace[:3]],
                     message="%d id(s) carry leading or trailing whitespace"
                             % len(id_whitespace),
                     fix="Trim whitespace from ids; it creates phantom duplicates.")
        if len(currencies) > 1:
            detail = ", ".join("%s %d" % (code, count) for code, count
                               in sorted(currencies.items()))
            self.add("price_currency_mix",
                     message="multiple currencies in price: " + detail,
                     fix="One feed targets one country and currency; split feeds per currency.")

    def _summarised(self, code, entries, message, fix):
        if not entries:
            return
        if self.verbose:
            for entry in entries:
                self.add(code, row=entry["row"],
                         product_id=entry["values"].get("id", ""),
                         message=message, fix=fix)
        else:
            self.add(code, affected=len(entries),
                     rows=[e["row"] for e in entries],
                     examples=[e["values"].get("id", "") for e in entries[:3]],
                     message="%s on %d row(s)" % (message, len(entries)),
                     fix=fix)

    def _check_gtin(self, entry, add):
        value = entry["values"].get("gtin", "")
        if not value:
            return
        if SCIENTIFIC_RE.match(value):
            add("scientific_notation_gtin",
                "gtin %r is in scientific notation" % value,
                "A spreadsheet rewrote this barcode and the lost digits are unrecoverable; re-export the gtin as text from the source system.")
            return
        digits = re.sub(r"[\s\-]", "", value)
        if not digits.isdigit():
            add("invalid_gtin_format",
                "gtin %r contains non-digit characters" % value,
                "A gtin is digits only (spaces and dashes are tolerated).")
            return
        if len(digits) not in (8, 12, 13, 14):
            add("invalid_gtin_length",
                "gtin %r has %d digits" % (value, len(digits)),
                "Use a GTIN-8, GTIN-12 (UPC), GTIN-13 (EAN) or GTIN-14.")
            return
        if not gtin_is_valid(digits):
            add("invalid_gtin_check_digit",
                "gtin %s fails the check digit (expected %s)"
                % (digits, gtin_check_digit(digits[:-1])),
                "Check the barcode against the packaging; one digit is wrong.")

    def _check_sale_window(self, entry, add):
        value = entry["values"]["sale_price_effective_date"]
        parts = value.split("/")
        if len(parts) != 2:
            add("sale_window_invalid",
                "sale_price_effective_date %r is not a start/end range" % value,
                "Use an ISO 8601 range, for example 2026-12-01/2026-12-31.")
            return
        start = parse_date_value(parts[0])
        end = parse_date_value(parts[1])
        if start is None or end is None:
            add("sale_window_invalid",
                "sale_price_effective_date %r has an unparseable date" % value,
                "Use ISO 8601 dates, for example 2026-12-01/2026-12-31.")
        elif end < start:
            add("sale_window_invalid",
                "sale window ends %s before it starts %s"
                % (end.isoformat(), start.isoformat()),
                "Put the earlier date first in the range.")
        elif end < self.today:
            add("sale_window_invalid",
                "sale window ended %s, before %s"
                % (end.isoformat(), self.today.isoformat()),
                "Update the sale window or drop sale_price.")

    # -- cross-row checks -----------------------------------------------
    def _check_groups(self, rows):
        by_id = defaultdict(list)
        by_gtin = defaultdict(list)
        by_group = defaultdict(list)
        for entry in rows:
            pid = entry["values"].get("id", "")
            if pid:
                by_id[pid.lower()].append(entry)
            gtin = re.sub(r"[\s\-]", "", entry["values"].get("gtin", ""))
            if gtin and gtin.isdigit():
                by_gtin[gtin].append(entry)
            group = entry["values"].get("item_group_id", "")
            if group:
                by_group[group].append(entry)

        for entries in by_id.values():
            if len(entries) > 1:
                row_numbers = [e["row"] for e in entries]
                self.add("duplicate_id", row=row_numbers[0],
                         rows=row_numbers, affected=len(entries),
                         product_id=entries[0]["values"].get("id", ""),
                         examples=[e["values"].get("id", "") for e in entries[:3]],
                         message="id %r appears on rows %s (case and surrounding whitespace ignored)"
                                 % (entries[0]["values"].get("id", ""),
                                    ", ".join(str(n) for n in row_numbers)),
                         fix="Give every offer a unique id.")
        for gtin, entries in by_gtin.items():
            ids = {e["values"].get("id", "").lower() for e in entries}
            if len(entries) > 1 and len(ids) > 1:
                row_numbers = [e["row"] for e in entries]
                self.add("duplicate_gtin", row=row_numbers[0],
                         rows=row_numbers, affected=len(entries),
                         product_id=entries[0]["values"].get("id", ""),
                         examples=[e["values"].get("id", "") for e in entries[:3]],
                         message="gtin %s sits on rows %s with different ids"
                                 % (gtin, ", ".join(str(n) for n in row_numbers)),
                         fix="Each variant needs its own barcode; variants sharing one gtin get disapproved.")
        for group, entries in by_group.items():
            if len(entries) == 1:
                entry = entries[0]
                self.add("variant_without_group", row=entry["row"],
                         product_id=entry["values"].get("id", ""),
                         message="item_group_id %r appears on exactly one row" % group,
                         fix="item_group_id links variants of one product; a lone group id should be removed or its sibling variants added.")
                continue
            combos = defaultdict(list)
            for entry in entries:
                combo = (entry["values"].get("color", "").lower(),
                         entry["values"].get("size", "").lower())
                combos[combo].append(entry)
            for combo, combo_entries in combos.items():
                if len(combo_entries) > 1:
                    row_numbers = [e["row"] for e in combo_entries]
                    self.add("duplicate_variant", row=row_numbers[0],
                             rows=row_numbers, affected=len(combo_entries),
                             product_id=combo_entries[0]["values"].get("id", ""),
                             examples=[e["values"].get("id", "")
                                       for e in combo_entries[:3]],
                             message="item_group_id %r has %d rows with color %r and size %r (rows %s)"
                                     % (group, len(combo_entries), combo[0],
                                        combo[1],
                                        ", ".join(str(n) for n in row_numbers)),
                             fix="Variants in one group must differ by color or size; merge or differentiate the duplicates.")

    # -- report ----------------------------------------------------------
    def _report(self, path, rows, headers, column_index, delimiter_name,
                unknown, blank_rows):
        total = len(rows)
        findings = sorted(self.findings,
                          key=lambda f: (SEVERITY_ORDER[f["severity"]],
                                         f["code"], f["row"] or 0))
        totals = Counter()
        for finding in findings:
            totals[finding["severity"]] += finding["affected_rows"]
        errors = totals.get("error", 0)
        warnings = totals.get("warning", 0)
        health = max(0.0, 100.0 - 25.0 * errors / total
                     - 5.0 * warnings / total)
        verdict = "FAIL" if errors else ("WARN" if warnings else "PASS")

        by_code = {}
        for finding in findings:
            slot = by_code.setdefault(finding["code"], {
                "code": finding["code"],
                "severity": finding["severity"],
                "count": 0,
                "examples": [],
                "description": CHECK_INFO[finding["code"]][1],
            })
            slot["count"] += finding["affected_rows"]
            for example in finding["examples"]:
                if example and example not in slot["examples"]:
                    slot["examples"].append(example)
        for slot in by_code.values():
            slot["percent_of_rows"] = round(100.0 * slot["count"] / total, 2)
            slot["examples"] = slot["examples"][:3]
        code_rows = sorted(by_code.values(),
                           key=lambda s: (SEVERITY_ORDER[s["severity"]],
                                          -s["count"], s["code"]))

        coverage_attributes = [name for name in RECOGNISED_COLUMNS
                               if name in column_index]
        for name in ("brand", "gtin", "google_product_category",
                     "shipping", "additional_image_link"):
            if name not in coverage_attributes:
                coverage_attributes.append(name)
        coverage = []
        for name in coverage_attributes:
            present = sum(1 for e in rows if e["values"].get(name))
            coverage.append({
                "attribute": name,
                "present": present,
                "percent": round(100.0 * present / total, 2),
            })

        availability_split = Counter()
        for entry in rows:
            value = entry["values"].get("availability", "").lower()
            value = SPACED_AVAILABILITY.get(value, value)
            availability_split[value or "(blank)"] += 1

        prices = defaultdict(list)
        for entry in rows:
            if "price_amount" in entry:
                prices[entry["price_currency"]].append(entry["price_amount"])
        price_ranges = []
        for currency in sorted(prices):
            amounts = sorted(prices[currency])
            price_ranges.append({
                "currency": currency,
                "count": len(amounts),
                "min": float(amounts[0]),
                "median": float(statistics.median(amounts)),
                "max": float(amounts[-1]),
            })

        top_fixes = [slot for slot in code_rows
                     if slot["severity"] in ("error", "warning")][:5]
        top_fixes = sorted(top_fixes, key=lambda s: (-s["count"], s["code"]))

        return {
            "summary": {
                "file": str(path),
                "rows": total,
                "distinct_ids": len({e["values"].get("id", "").lower()
                                     for e in rows
                                     if e["values"].get("id")}),
                "delimiter": delimiter_name,
                "columns": [name for name in headers if name],
                "unknown_columns": sorted(set(unknown)),
                "blank_rows": blank_rows,
                "today": self.today.isoformat(),
                "errors": errors,
                "warnings": warnings,
                "info": totals.get("info", 0),
                "health_score": round(health, 1),
                "health_formula": "100 - 25 x errors/rows - 5 x warnings/rows, floored at 0 (errors and warnings count affected rows)",
                "verdict": verdict,
            },
            "findings_by_code": code_rows,
            "coverage": coverage,
            "availability_split": dict(sorted(availability_split.items())),
            "price_ranges": price_ranges,
            "top_fixes": top_fixes,
            "findings": findings,
        }


def is_clean_url(value):
    if any(char.isspace() for char in value):
        return False
    parsed = urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def read_feed(path, delimiter="auto"):
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise FeedError("cannot read %s: %s" % (path, exc.strerror or exc))
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise FeedError("%s is not valid UTF-8 text" % path)
    if not text.strip():
        raise FeedError("file is empty: no header row")
    header_line = text.splitlines()[0] if text.splitlines() else ""
    if delimiter == "auto":
        if "\t" in header_line:
            return text, "tab", "\t"
        return text, "comma", ","
    chars = {"tab": "\t", "comma": ",", "semicolon": ";"}
    return text, delimiter, chars[delimiter]


def audit_file(path, today=None, delimiter="auto", apparel_check=True,
               shipping_check=True, verbose=False):
    auditor = Auditor(today=today, apparel_check=apparel_check,
                      shipping_check=shipping_check, verbose=verbose)
    return auditor.audit(path, delimiter=delimiter)




def render_text(report, max_examples=3):
    summary = report["summary"]
    lines = []
    lines.append("merchant-feed-doctor %s" % VERSION)
    lines.append("file: %s" % summary["file"])
    lines.append("rows: %d" % summary["rows"])
    lines.append("distinct ids: %d" % summary["distinct_ids"])
    lines.append("delimiter: %s" % summary["delimiter"])
    lines.append("columns found: %s" % ", ".join(summary["columns"]))
    lines.append("today: %s" % summary["today"])
    lines.append("")
    lines.append("Headline:")
    lines.append("errors         %d" % summary["errors"])
    lines.append("warnings       %d" % summary["warnings"])
    lines.append("info           %d" % summary["info"])
    lines.append("health score   %.1f / 100" % summary["health_score"])
    lines.append("health formula %s" % summary["health_formula"])
    lines.append("verdict        %s" % summary["verdict"])
    lines.append("")

    lines.append("Findings by check code (count = affected rows):")
    if report["findings_by_code"]:
        lines.append("%-36s %-8s %6s %8s  %s"
                     % ("code", "severity", "count", "% rows",
                        "example ids"))
        for slot in report["findings_by_code"]:
            lines.append("%-36s %-8s %6d %7.2f%%  %s"
                         % (slot["code"], slot["severity"], slot["count"],
                            slot["percent_of_rows"],
                            ", ".join(slot["examples"])))
    else:
        lines.append("(none)")
    lines.append("")

    lines.append("Top fixes:")
    if report["top_fixes"]:
        for index, slot in enumerate(report["top_fixes"], start=1):
            lines.append("%d. %s: %s (%d row(s), %.2f%%)"
                         % (index, slot["code"], slot["description"],
                            slot["count"], slot["percent_of_rows"]))
    else:
        lines.append("(nothing to fix)")
    lines.append("")

    lines.append("Coverage:")
    lines.append("%-28s %8s %8s" % ("attribute", "present", "percent"))
    for slot in report["coverage"]:
        lines.append("%-28s %8d %7.2f%%"
                     % (slot["attribute"], slot["present"], slot["percent"]))
    lines.append("")

    lines.append("Availability split:")
    for value, count in report["availability_split"].items():
        lines.append("%-16s %d" % (value, count))
    lines.append("")

    lines.append("Price ranges (valid prices only):")
    if report["price_ranges"]:
        lines.append("%-9s %6s %10s %10s %10s"
                     % ("currency", "count", "min", "median", "max"))
        for slot in report["price_ranges"]:
            lines.append("%-9s %6d %10.2f %10.2f %10.2f"
                         % (slot["currency"], slot["count"], slot["min"],
                            slot["median"], slot["max"]))
    else:
        lines.append("(no valid prices)")
    lines.append("")

    lines.append("Example findings (up to %d per check code):" % max_examples)
    shown = Counter()
    any_shown = False
    for finding in report["findings"]:
        if shown[finding["code"]] >= max_examples:
            continue
        shown[finding["code"]] += 1
        any_shown = True
        where = "row %s" % finding["row"] if finding["row"] else "file"
        ident = " id=%s" % finding["id"] if finding["id"] else ""
        lines.append("[%s] %s%s %s: %s Fix: %s"
                     % (finding["severity"], where, ident, finding["code"],
                        finding["message"], finding["fix"]))
    if not any_shown:
        lines.append("(none)")
    return "\n".join(lines) + "\n"


def render_csv(report):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["row", "rows", "id", "severity", "code", "message",
                     "fix", "affected_rows"])
    for finding in report["findings"]:
        writer.writerow([
            finding["row"] if finding["row"] is not None else "",
            " ".join(str(n) for n in finding["rows"]),
            finding["id"], finding["severity"], finding["code"],
            finding["message"], finding["fix"], finding["affected_rows"],
        ])
    return buffer.getvalue()


def parse_today(value):
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "--today must be YYYY-MM-DD, got %r" % value)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="merchant-feed-doctor",
        description="Audit a Google Merchant Center product feed file "
                    "(TSV or CSV) offline, before upload.")
    parser.add_argument("feed", help="path to the feed file")
    parser.add_argument("--format", choices=("text", "json", "csv"),
                        default="text", help="output format (default: text)")
    parser.add_argument("--json", action="store_true",
                        help="shortcut for --format json")
    parser.add_argument("--delimiter",
                        choices=("auto", "tab", "comma", "semicolon"),
                        default="auto",
                        help="delimiter (default: auto, tab wins if the "
                             "header line contains a tab, else comma)")
    parser.add_argument("--today", type=parse_today, default=None,
                        metavar="YYYY-MM-DD",
                        help="date for expiry and sale window checks "
                             "(default: system date)")
    parser.add_argument("--apparel-check", dest="apparel_check",
                        action="store_true", default=True,
                        help="check apparel attributes (default: on)")
    parser.add_argument("--no-apparel-check", dest="apparel_check",
                        action="store_false",
                        help="skip the apparel attribute check")
    parser.add_argument("--shipping-check", dest="shipping_check",
                        action="store_true", default=True,
                        help="check shipping presence (default: on)")
    parser.add_argument("--no-shipping-check", dest="shipping_check",
                        action="store_false",
                        help="skip the shipping check, for merchants who set "
                             "shipping in account settings")
    parser.add_argument("--max-examples", type=int, default=3, metavar="N",
                        help="example findings per check code in text mode "
                             "(default: 3)")
    parser.add_argument("--fail-on", choices=("error", "warning", "never"),
                        default="error",
                        help="lowest severity that exits 1 (default: error)")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 on errors (same as --fail-on error, "
                             "which is the default)")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 on warnings too (same as "
                             "--fail-on warning)")
    parser.add_argument("--verbose", action="store_true",
                        help="expand summarised warnings (no additional "
                             "images, missing shipping) into per-row findings")
    parser.add_argument("--out", metavar="PATH",
                        help="write the report to a file instead of stdout")
    parser.add_argument("--version", action="version",
                        version="merchant-feed-doctor " + VERSION)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.max_examples < 0:
        parser.error("--max-examples must be 0 or more")
    fail_on = args.fail_on
    if args.strict:
        fail_on = "warning"
    elif args.check:
        fail_on = "error"
    output_format = "json" if args.json else args.format

    try:
        report = audit_file(
            args.feed, today=args.today, delimiter=args.delimiter,
            apparel_check=args.apparel_check,
            shipping_check=args.shipping_check, verbose=args.verbose)
    except FeedError as exc:
        print("merchant-feed-doctor: %s" % exc, file=sys.stderr)
        return 2

    if output_format == "json":
        output = json.dumps(report, indent=2) + "\n"
    elif output_format == "csv":
        output = render_csv(report)
    else:
        output = render_text(report, max_examples=args.max_examples)

    if args.out:
        try:
            Path(args.out).write_text(output, encoding="utf-8")
        except OSError as exc:
            print("merchant-feed-doctor: cannot write %s: %s"
                  % (args.out, exc.strerror or exc), file=sys.stderr)
            return 2
    else:
        sys.stdout.write(output)

    summary = report["summary"]
    if fail_on == "error" and summary["errors"]:
        return 1
    if fail_on == "warning" and (summary["errors"] or summary["warnings"]):
        return 1
    return 0


def main_entry():
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
