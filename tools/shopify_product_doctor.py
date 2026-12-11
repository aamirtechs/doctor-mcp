#!/usr/bin/env python3
"""Shopify product CSV preflight auditor.

Reads one Shopify product CSV export (current or
legacy headers) and audits it offline, before
anything is imported into a store. Shopify checks
a file while importing: rows it cannot read are
skipped and listed afterwards, one import at a
time, and some mistakes never surface at all
because Shopify accepts them, for example a
duplicate SKU, a compare-at price below the price,
or a barcode a spreadsheet rewrote as 7.89123E+12.
This tool catches both classes in one pass: the
import skips (blank Title on the first row of a
product, unknown Status, a price with a currency
symbol or a comma decimal, inventory written as
12.00, duplicate option values, both Barcode and
Barcodes columns in one file) and the silent
corruptions (duplicate SKU, scientific notation
barcodes, bad GTIN check digits, zero price on an
active published product, a variant image that is
not in the product gallery, missing images, SEO
fields, tags and vendor).

Header generations: Shopify is mid-transition.
Current headers (Title, URL handle, Price,
Barcodes, Product image URL) and legacy headers
(Handle, Body (HTML), Variant Price, Variant
Barcode, Image Src) are both accepted and mapped
to the same internal fields. Header matching is
case-insensitive and trims whitespace. If both a
current and a legacy name for one field appear in
one file, that is an error, generalising Shopify's
own rule that Barcode plus Barcodes fails the
import. Rows are grouped into products by handle:
the first row for a handle carries the product
fields and usually the first variant, later rows
repeat the handle for more variants, and
image-only rows carry the handle plus image
fields.

Each problem is a finding with a row number (the
CSV line number, header is row 1), a handle, a
severity (error, warning or info), a check code,
a message and a plain fix hint. Summarised
warnings (missing SKU, missing barcode, missing
image alt text, missing SEO, vendor, type and
tags coverage, missing Google category) are one
finding whose count is the number of affected
rows or products; --verbose expands them into
per-row findings. Exit codes: 0 clean at the fail
level, 1 findings at or above the fail level, 2
file or usage error. The default fail level is
error; --check is the same gate spelled out for
CI, --strict also fails on warnings, and
--fail-on error, warning or never sets it
directly (--strict wins over --check, which wins
over --fail-on).

Judgment calls, all documented here and in the
README and CHANGELOG:

* A variant row is a row with any variant field
  set (option value, SKU, barcode, price,
  compare-at, cost, inventory, variant image), or
  the first row for a handle. A later row with
  only handle and image fields is an image row,
  not a variant. A product whose first row sets
  no variant fields still has one default variant.
* Status, Published, Title, Vendor, Type, Tags
  and the SEO fields are read from the first row
  for a handle. Blank Status on that row is an
  error when the column exists, because Shopify
  requires a value. Later rows repeating a
  different Vendor or Status warn as
  title_handle_mismatch_rows, and a different
  Title warns once as handle_title_collision, so
  the same title difference is never reported
  twice. Blank Published on the first row is
  treated as not published, not an error.
* A blank Price on a variant row is a warning
  (Shopify defaults it to 0.00), not an error.
  Prices with more than two decimal places warn
  as price_too_many_decimals. A comma decimal
  such as 18,50 and a thousands comma such as
  1,098.90 are both invalid_price errors with
  different fix hints.
* Negative inventory quantity is allowed
  (oversell history) and counted in the summary;
  only a non-whole number such as 12.00 is an
  error. Blank inventory passes.
* Handle checks: spaces or characters outside
  letters, numbers and dashes are errors; a
  handle that is only uppercase where it should
  be lowercase is a warning, because Shopify
  lowercases it. Duplicate option tuples compare
  case-insensitively after trimming, so "Red" and
  "red " collide. Duplicate SKUs compare exactly
  after trimming, because SKUs are case-sensitive
  in most warehouse systems.
* Barcodes: the Barcodes cell may hold several
  barcodes separated by semicolons, each with an
  optional gtin:, upc:, ean: or isbn: prefix that
  is stripped before checking. A purely numeric
  barcode of 8, 12, 13 or 14 digits gets a GTIN
  check digit test; a numeric barcode of any
  other length warns as barcode_unusual_length;
  an alphanumeric barcode (for example a Code 128
  internal label) is not check-digit tested.
  Duplicate barcodes warn only across different
  products. More than 20 barcodes on one variant
  warns.
* A UTF-8 BOM or smart (curly) quotes anywhere
  in the header or values are one
  smart_quotes_or_bom error per file, with row
  examples, not a crash. The file still parses.
* Variant image URLs compare to gallery image
  URLs as exact strings, query string included,
  because that is how Shopify matches them. The
  same image position twice with the same URL
  passes (dedupe); with different URLs it is an
  error.
* --active-only narrows missing_barcode,
  zero_price_active, no_image and
  google_category_missing to active published
  products. Without it, missing_barcode covers
  active products whether published or not,
  zero_price_active already requires active and
  published (when the Published column is absent,
  active alone is enough, since the file cannot
  prove the product is unpublished), and no_image
  covers every product.
* Health score: 100 minus (100 times the error
  count plus 20 times the warning count) divided
  by the number of data rows, floored at 0 and
  rounded. Counts are affected rows or products,
  so a summarised warning affecting 40 variants
  counts 40. A clean file scores 100.
* Checks that need a missing optional column are
  skipped and noted once as info. Unknown columns
  are listed once as info, never an error.
"""

import argparse
import csv
import io
import json
import re
import statistics
import sys
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

VERSION = "1.0.0"

# Canonical field -> (current header, [legacy aliases]).
# The first name is the current generation header.
FIELD_HEADERS = OrderedDict([
    ("title", ("Title", [])),
    ("handle", ("URL handle", ["Handle"])),
    ("description", ("Description", ["Body (HTML)"])),
    ("vendor", ("Vendor", [])),
    ("type", ("Type", [])),
    ("product_category", ("Product category", [])),
    ("tags", ("Tags", [])),
    ("published", ("Published on online store", ["Published"])),
    ("status", ("Status", [])),
    ("option1_name", ("Option1 name", [])),
    ("option1_value", ("Option1 value", [])),
    ("option2_name", ("Option2 name", [])),
    ("option2_value", ("Option2 value", [])),
    ("option3_name", ("Option3 name", [])),
    ("option3_value", ("Option3 value", [])),
    ("sku", ("SKU", ["Variant SKU"])),
    ("barcodes", ("Barcodes", ["Barcode", "Variant Barcode"])),
    ("price", ("Price", ["Variant Price"])),
    ("compare_at", ("Compare-at price", ["Variant Compare At Price"])),
    ("cost", ("Cost per item", [])),
    ("inventory_qty", ("Inventory quantity", ["Variant Inventory Qty"])),
    ("inventory_policy", ("Inventory policy", ["Variant Inventory Policy"])),
    ("fulfillment", ("Fulfillment service", ["Variant Fulfillment Service"])),
    ("requires_shipping", ("Requires shipping", ["Variant Requires Shipping"])),
    ("taxable", ("Taxable", ["Variant Taxable"])),
    ("weight", ("Weight", ["Variant Grams"])),
    ("weight_unit", ("Weight unit", ["Variant Weight Unit"])),
    ("image_url", ("Product image URL", ["Image Src"])),
    ("image_position", ("Image position", [])),
    ("image_alt", ("Image alt text", [])),
    ("variant_image", ("Variant image URL", ["Variant Image"])),
    ("seo_title", ("SEO title", [])),
    ("seo_description", ("SEO description", [])),
    ("google_category", ("Google Shopping / Google Product Category", [])),
    ("google_condition", ("Google Shopping / Condition", [])),
    ("google_label_0", ("Google Shopping / Custom Label 0", [])),
])

# Headers spelled the same in both generations say
# nothing about which generation a file is.
SHARED_HEADERS = {
    "title", "vendor", "type", "product_category", "tags", "status",
    "option1_name", "option1_value", "option2_name", "option2_value",
    "option3_name", "option3_value", "image_position", "image_alt",
}

# Normalised header text -> (field, generation).
HEADER_MAP = {}
for _field_name, (_current, _legacy) in FIELD_HEADERS.items():
    HEADER_MAP[_current.lower()] = (
        _field_name,
        "shared" if _field_name in SHARED_HEADERS else "current")
    for _alias in _legacy:
        HEADER_MAP[_alias.lower()] = (_field_name, "legacy")

VARIANT_FIELDS = [
    "option1_value", "option2_value", "option3_value", "sku", "barcodes",
    "price", "compare_at", "cost", "inventory_qty", "variant_image",
]

SMART_QUOTES = "\u201c\u201d\u2018\u2019"
SCI_NOTATION = re.compile(r"^-?\d+(\.\d+)?[eE][+-]?\d+$")
HANDLE_OK = re.compile(r"^[a-z0-9][a-z0-9-]*$")
HANDLE_CHARS = re.compile(r"^[A-Za-z0-9-]+$")

MAX_VARIANTS = 2048
MAX_TAGS = 250
MAX_IMAGES = 250
MAX_BARCODES = 20
SEO_TITLE_MAX = 70
SEO_DESCRIPTION_MAX = 320


class UsageError(Exception):
    """File or usage error: exit code 2."""


@dataclass
class Finding:
    severity: str
    code: str
    message: str
    hint: str = ""
    row: object = None
    handle: str = ""
    count: int = 1
    examples: list = field(default_factory=list)

    def as_dict(self):
        return {
            "severity": self.severity,
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "row": self.row,
            "handle": self.handle,
            "count": self.count,
            "examples": self.examples,
        }


def gtin_check_digit_ok(digits):
    """Standard GTIN mod-10 check.

    Weight the digits 3, 1, 3, 1 from the right,
    excluding the check digit itself.
    """
    total = 0
    for i, ch in enumerate(reversed(digits[:-1])):
        total += int(ch) * (3 if i % 2 == 0 else 1)
    return (10 - total % 10) % 10 == int(digits[-1])


def parse_barcodes(cell):
    """Split a Barcodes cell into bare barcode tokens.

    Semicolon separated, optional gtin:, upc:, ean:
    or isbn: prefix stripped from each token.
    """
    tokens = []
    for part in cell.split(";"):
        token = part.strip()
        if not token:
            continue
        lowered = token.lower()
        for prefix in ("gtin:", "upc:", "ean:", "isbn:"):
            if lowered.startswith(prefix):
                token = token[len(prefix):].strip()
                break
        tokens.append(token)
    return tokens


def classify_price(raw):
    """Classify a price-like cell.

    Returns (kind, Decimal or None). Kinds: blank,
    ok, currency_symbol, thousands_comma,
    comma_decimal, negative, non_numeric,
    too_many_decimals.
    """
    text = raw.strip()
    if not text:
        return "blank", None
    if any(sym in text for sym in "$\u20ac\u00a3\u00a5"):
        return "currency_symbol", None
    if re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d*)?", text):
        return "thousands_comma", None
    if re.fullmatch(r"-?\d+,\d{1,2}", text):
        return "comma_decimal", None
    if SCI_NOTATION.match(text):
        return "non_numeric", None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return "non_numeric", None
    if value < 0:
        return "negative", value
    if -value.as_tuple().exponent > 2:
        return "too_many_decimals", value
    return "ok", value


PRICE_HINTS = {
    "currency_symbol": "Remove the currency symbol; Shopify wants a plain number such as 29.99.",
    "thousands_comma": "Remove the thousands comma; write 1098.90, not 1,098.90.",
    "comma_decimal": "Use a dot decimal; write 18.50, not 18,50.",
    "negative": "Prices cannot be negative; check for a stray minus sign.",
    "non_numeric": "Write a plain number such as 29.99, with no symbols or text.",
}


def parse_bool(raw):
    text = raw.strip().lower()
    if text in ("true", "yes", "1"):
        return True
    if text in ("false", "no", "0"):
        return False
    return None


class Auditor:
    def __init__(self, active_only=False, verbose=False):
        self.active_only = active_only
        self.verbose = verbose
        self.findings = []
        self.columns = {}          # field -> original header text
        self.generations = set()
        self.unknown_columns = []
        self.alias_map_used = {}
        self.rows = []             # list of dicts: row number + fields
        self.products = OrderedDict()  # handle -> product dict
        self.bom = False
        self.smart_quote_rows = []
        self.skipped = []

    def add(self, severity, code, message, hint="", row=None, handle="",
            count=1, examples=None):
        self.findings.append(Finding(severity, code, message, hint,
                                     row, handle, count, examples or []))

    def summarised(self, code, message, hint, hits):
        """hits: list of (row, handle). One finding, or
        per-row findings with --verbose."""
        if not hits:
            return
        if self.verbose:
            for row, handle in hits:
                self.add("warning", code, message, hint, row=row, handle=handle)
        else:
            examples = []
            for _row, handle in hits:
                if handle and handle not in examples:
                    examples.append(handle)
            self.add("warning", code,
                     "%s (%d affected)" % (message, len(hits)),
                     hint, count=len(hits), examples=examples[:10])

    # ---------------------------------------------------------- input
    def load(self, path):
        raw = Path(path).read_bytes()
        self.bom = raw.startswith(b"\xef\xbb\xbf")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise UsageError("file is not valid UTF-8: %s" % exc)
        reader = csv.reader(io.StringIO(text))
        try:
            records = list(reader)
        except csv.Error as exc:
            raise UsageError("could not parse CSV: %s" % exc)
        if not records or not any(c.strip() for c in records[0]):
            raise UsageError("file is empty or has no header row")
        header = records[0]
        self._map_header(header)
        missing = []
        if "title" not in self.columns:
            missing.append("Title")
        if "handle" not in self.columns:
            missing.append("URL handle (or legacy Handle)")
        if missing:
            raise UsageError(
                "missing required column(s): %s" % ", ".join(missing))
        field_by_index = {}
        for idx, name in enumerate(header):
            key = name.strip().lower()
            if key in HEADER_MAP:
                field_name = HEADER_MAP[key][0]
                # First column for a field wins; the
                # duplicate itself is already an error.
                if field_name not in field_by_index.values():
                    field_by_index[idx] = field_name
        smart_in_header = any(any(q in c for q in SMART_QUOTES) for c in header)
        if smart_in_header:
            self.smart_quote_rows.append(1)
        for offset, record in enumerate(records[1:]):
            row_no = offset + 2
            if not any(c.strip() for c in record):
                continue  # blank trailing lines
            row = {"_row": row_no}
            for idx, field_name in field_by_index.items():
                row[field_name] = record[idx] if idx < len(record) else ""
            for field_name in FIELD_HEADERS:
                row.setdefault(field_name, "")
            if any(any(q in c for q in SMART_QUOTES) for c in record):
                self.smart_quote_rows.append(row_no)
            self.rows.append(row)
        self._group_products()

    def _map_header(self, header):
        seen_fields = {}
        for name in header:
            key = name.strip().lower()
            if not key:
                continue
            if re.fullmatch(r"option[4-9]\d*\s+(name|value)", key):
                if getattr(self, "_too_many_options_reported", False):
                    continue
                self._too_many_options_reported = True
                self.add("error", "too_many_options",
                         "Column %r exists; Shopify allows at most "
                         "three options per product." % name.strip(),
                         "Merge the extra option into one of the "
                         "first three, or split the product.", row=1)
                continue
            if key not in HEADER_MAP:
                self.unknown_columns.append(name.strip())
                continue
            field_name, generation = HEADER_MAP[key]
            if generation != "shared":
                self.generations.add(generation)
            if field_name in seen_fields:
                first = seen_fields[field_name]
                if field_name == "barcodes":
                    self.add("error", "both_barcode_columns",
                             "Both %r and %r columns are present; "
                             "Shopify fails the whole import when "
                             "Barcode and Barcodes appear together."
                             % (first, name.strip()),
                             "Keep one barcode column and delete "
                             "the other.", row=1)
                else:
                    self.add("error", "duplicate_field_columns",
                             "Both %r and %r columns map to the "
                             "same field (%s); Shopify cannot tell "
                             "which one wins."
                             % (first, name.strip(), field_name),
                             "Keep one of the two columns and "
                             "delete the other.", row=1)
                continue
            seen_fields[field_name] = name.strip()
            self.columns[field_name] = name.strip()
            self.alias_map_used[name.strip()] = field_name

    def _group_products(self):
        for row in self.rows:
            handle = row["handle"].strip()
            row["_handle"] = handle
            if not handle:
                self.add("error", "missing_handle",
                         "Row has no handle, so Shopify cannot "
                         "attach it to a product.",
                         "Give every row the product handle.",
                         row=row["_row"])
                continue
            product = self.products.get(handle)
            if product is None:
                product = {"handle": handle, "rows": [], "variants": [],
                           "image_rows": []}
                self.products[handle] = product
            is_first = not product["rows"]
            has_variant_fields = any(row[f].strip() for f in VARIANT_FIELDS)
            has_image = bool(row["image_url"].strip())
            row["_is_variant"] = has_variant_fields or is_first
            product["rows"].append(row)
            if row["_is_variant"]:
                product["variants"].append(row)
            if has_image:
                product["image_rows"].append(row)

    # ---------------------------------------------------------- helpers
    def first(self, product):
        return product["rows"][0]

    def status_of(self, product):
        return self.first(product)["status"].strip().lower()

    def published_of(self, product):
        if "published" not in self.columns:
            return None
        return parse_bool(self.first(product)["published"]) is True

    def is_active_published(self, product):
        if self.status_of(product) != "active":
            return False
        published = self.published_of(product)
        return published is not False

    # ---------------------------------------------------------- checks
    def run_checks(self):
        if self.bom or self.smart_quote_rows:
            bits = []
            if self.bom:
                bits.append("a UTF-8 byte order mark")
            if self.smart_quote_rows:
                bits.append("smart (curly) quotes on row(s) %s"
                            % ", ".join(str(r) for r in self.smart_quote_rows[:5]))
            self.add("error", "smart_quotes_or_bom",
                     "File contains %s; Shopify expects plain "
                     "UTF-8 with straight quotes." % " and ".join(bits),
                     "Re-save as UTF-8 without BOM and replace "
                     "curly quotes with straight quotes.", row=1)
        if self.unknown_columns:
            self.add("info", "unknown_columns",
                     "Unknown column(s) ignored: %s"
                     % ", ".join(self.unknown_columns),
                     "Check for renamed or misspelled headers.", row=1)
        optional = ["status", "published", "sku", "barcodes", "price",
                    "compare_at", "cost", "inventory_qty", "image_url",
                    "seo_title", "seo_description", "vendor", "type",
                    "tags", "google_category"]
        for field_name in optional:
            if field_name not in self.columns:
                self.skipped.append(field_name)
        if self.skipped:
            self.add("info", "checks_skipped",
                     "No %s column(s); checks needing them were "
                     "skipped." % ", ".join(self.skipped),
                     "Add the column if you want those checks.", row=1)
        for product in self.products.values():
            self._check_product(product)
        self._check_file_level()

    def _check_product(self, product):
        handle = product["handle"]
        first = self.first(product)
        variants = product["variants"]

        # Handle shape (once per product).
        if not HANDLE_CHARS.match(handle):
            self.add("error", "invalid_handle",
                     "Handle %r contains spaces or characters "
                     "outside letters, numbers and dashes." % handle,
                     "Use lowercase letters, numbers and dashes, "
                     "for example blue-widget.",
                     row=first["_row"], handle=handle)
        elif not HANDLE_OK.match(handle):
            self.add("warning", "invalid_handle",
                     "Handle %r is not lowercase; Shopify will "
                     "lowercase it on import." % handle,
                     "Lowercase the handle so links match.",
                     row=first["_row"], handle=handle)

        # Title on first row, collisions, mismatches.
        if not first["title"].strip():
            self.add("error", "missing_title_first_row",
                     "First row for handle %r has a blank Title; "
                     "Shopify skips the product." % handle,
                     "Put the product title on the first row for "
                     "the handle.", row=first["_row"], handle=handle)
        titles = {r["title"].strip() for r in product["rows"]
                  if r["title"].strip()}
        if len(titles) > 1:
            self.add("warning", "handle_title_collision",
                     "Handle %r is used with %d different titles "
                     "(%s); Shopify merges them and keeps the "
                     "first." % (handle, len(titles),
                                 "; ".join(sorted(titles)[:3])),
                     "Give each product its own handle, or make "
                     "the titles match.",
                     row=first["_row"], handle=handle)
        for row in product["rows"][1:]:
            for field_name, label in (("vendor", "Vendor"),
                                      ("status", "Status")):
                value = row[field_name].strip()
                first_value = first[field_name].strip()
                if value and first_value and \
                        value.lower() != first_value.lower():
                    self.add("warning", "title_handle_mismatch_rows",
                             "Later row repeats a different %s "
                             "(%r) than the first row (%r) for "
                             "handle %r; Shopify keeps the first."
                             % (label, value, first_value, handle),
                             "Clear %s on later rows or make it "
                             "match the first row." % label,
                             row=row["_row"], handle=handle)

        # Status and published.
        if "status" in self.columns:
            status = first["status"].strip().lower()
            if status not in ("active", "draft", "archived"):
                self.add("error", "invalid_status",
                         "Status %r is not active, draft or "
                         "archived%s." % (first["status"].strip(),
                                          " (blank is not allowed)"
                                          if not status else ""),
                         "Set Status to active, draft or archived "
                         "on the first row.",
                         row=first["_row"], handle=handle)
        if "published" in self.columns:
            raw = first["published"].strip()
            if raw and parse_bool(raw) is None:
                self.add("error", "invalid_published",
                         "Published value %r is not true or false."
                         % raw,
                         "Use true or false.",
                         row=first["_row"], handle=handle)

        self._check_options(product)
        if len(variants) > MAX_VARIANTS:
            self.add("error", "too_many_variants",
                     "Product %r has %d variants; Shopify allows "
                     "at most %d." % (handle, len(variants), MAX_VARIANTS),
                     "Split the product or reduce option values.",
                     row=first["_row"], handle=handle)
        for row in variants:
            self._check_variant(product, row)
        self._check_images(product)

        # Tags.
        if "tags" in self.columns:
            tags = [t for t in first["tags"].split(",") if t.strip()]
            if len(tags) > MAX_TAGS:
                self.add("warning", "too_many_tags",
                         "Product %r has %d tags; Shopify allows "
                         "at most %d." % (handle, len(tags), MAX_TAGS),
                         "Trim the tag list.",
                         row=first["_row"], handle=handle)
        # SEO length (missing SEO is summarised later).
        if len(first["seo_title"].strip()) > SEO_TITLE_MAX:
            self.add("warning", "seo_title_too_long",
                     "SEO title is %d characters; over %d it is "
                     "usually truncated in search results."
                     % (len(first["seo_title"].strip()), SEO_TITLE_MAX),
                     "Shorten the SEO title.",
                     row=first["_row"], handle=handle)
        if len(first["seo_description"].strip()) > SEO_DESCRIPTION_MAX:
            self.add("warning", "seo_description_too_long",
                     "SEO description is %d characters; over %d "
                     "it is usually truncated."
                     % (len(first["seo_description"].strip()),
                        SEO_DESCRIPTION_MAX),
                     "Shorten the SEO description.",
                     row=first["_row"], handle=handle)

    def _check_options(self, product):
        handle = product["handle"]
        variants = product["variants"]
        for i in (1, 2, 3):
            names = {r["option%d_name" % i].strip()
                     for r in product["rows"]
                     if r["option%d_name" % i].strip()}
            if len(names) > 1:
                self.add("error", "option_name_mismatch",
                         "Rows for %r disagree on Option%d name "
                         "(%s)." % (handle, i, ", ".join(sorted(names))),
                         "Use one Option%d name for the whole "
                         "product." % i,
                         row=self.first(product)["_row"], handle=handle)
            has_value = any(r["option%d_value" % i].strip()
                            for r in variants)
            if has_value and not names:
                self.add("error", "option_name_mismatch",
                         "Option%d values are set for %r but "
                         "Option%d name is blank." % (i, handle, i),
                         "Name the option, for example Size or "
                         "Colour.", row=self.first(product)["_row"],
                         handle=handle)
        # Duplicate option tuples.
        seen = {}
        for row in variants:
            tuple_key = tuple(row["option%d_value" % i].strip().lower()
                              for i in (1, 2, 3))
            if tuple_key in seen and len(variants) > 1:
                self.add("error", "duplicate_option_tuple",
                         "Variant rows %d and %d for %r have the "
                         "same option values (%s); Shopify says "
                         "options are not unique."
                         % (seen[tuple_key], row["_row"], handle,
                            " / ".join(v for v in tuple_key if v)
                            or "all blank"),
                         "Change or delete one of the duplicate "
                         "variants.", row=row["_row"], handle=handle)
            else:
                seen.setdefault(tuple_key, row["_row"])
        # Blank option values and Default Title mixing.
        values = [r["option1_value"].strip() for r in variants]
        if len(variants) > 1:
            for row in variants:
                if not row["option1_value"].strip():
                    self.add("error", "blank_option_value",
                             "Multi-variant product %r has a "
                             "variant row with a blank Option1 "
                             "value." % handle,
                             "Give every variant an Option1 value.",
                             row=row["_row"], handle=handle)
            if any(v.lower() == "default title" for v in values) and \
                    any(v and v.lower() != "default title" for v in values):
                self.add("error", "blank_option_value",
                         "Product %r mixes Default Title with "
                         "named Option1 values." % handle,
                         "Replace Default Title with a real "
                         "option value.",
                         row=self.first(product)["_row"], handle=handle)

    def _check_variant(self, product, row):
        handle = product["handle"]
        row_no = row["_row"]
        status = self.status_of(product)

        # Price.
        price = None
        if "price" in self.columns:
            kind, price = classify_price(row["price"])
            if kind == "blank":
                self.add("warning", "blank_price",
                         "Variant row has a blank Price; Shopify "
                         "defaults it to 0.00.",
                         "Set a price, or 0.00 if free on purpose.",
                         row=row_no, handle=handle)
                price = Decimal("0")
            elif kind == "too_many_decimals":
                self.add("warning", "price_too_many_decimals",
                         "Price %r has more than two decimal "
                         "places." % row["price"].strip(),
                         "Round to two decimal places.",
                         row=row_no, handle=handle)
            elif kind != "ok":
                self.add("error", "invalid_price",
                         "Price %r is not a plain number."
                         % row["price"].strip(),
                         PRICE_HINTS[kind], row=row_no, handle=handle)
                price = None
        # Compare-at and cost.
        for field_name, code, label in (
                ("compare_at", "invalid_compare_at_price", "Compare-at price"),
                ("cost", "invalid_cost", "Cost per item")):
            if field_name not in self.columns:
                continue
            kind, value = classify_price(row[field_name])
            if kind == "blank":
                continue
            if kind not in ("ok", "too_many_decimals"):
                self.add("error", code,
                         "%s %r is not a plain number."
                         % (label, row[field_name].strip()),
                         PRICE_HINTS[kind], row=row_no, handle=handle)
                continue
            if price is None:
                continue
            if field_name == "compare_at" and value <= price:
                self.add("warning", "compare_at_below_price",
                         "Compare-at price %s is not above Price "
                         "%s, so no sale badge shows."
                         % (value, price),
                         "Raise compare-at above price or clear it.",
                         row=row_no, handle=handle)
            if field_name == "cost" and value > price:
                self.add("warning", "cost_above_price",
                         "Cost per item %s is above Price %s "
                         "(negative margin)." % (value, price),
                         "Check the cost and price for a typo.",
                         row=row_no, handle=handle)
        # Zero price on active published.
        if price is not None and price == 0 and \
                self.is_active_published(product):
            if not self.active_only or self.published_of(product) is True:
                self.add("warning", "zero_price_active",
                         "Price is 0.00 on an active, published "
                         "product; it will sell for free.",
                         "Set a price or move the product to draft.",
                         row=row_no, handle=handle)

        # Inventory.
        if "inventory_qty" in self.columns:
            raw = row["inventory_qty"].strip()
            if raw:
                if re.fullmatch(r"-?\d+", raw):
                    if status == "archived":
                        self.add("warning",
                                 "inventory_without_tracking_hint",
                                 "Inventory quantity %s is set on "
                                 "an archived product (dead stock "
                                 "in the file)." % raw,
                                 "Clear it or unarchive the product.",
                                 row=row_no, handle=handle)
                elif re.fullmatch(r"-?\d+\.0+", raw):
                    self.add("error", "invalid_inventory_qty",
                             "Inventory quantity %r is not a whole "
                             "number; a formatted spreadsheet column "
                             "is the usual cause." % raw,
                             "Write %s with no decimal places."
                             % raw.split(".")[0],
                             row=row_no, handle=handle)
                else:
                    self.add("error", "invalid_inventory_qty",
                             "Inventory quantity %r is not a whole "
                             "number." % raw,
                             "Write a whole number such as 12.",
                             row=row_no, handle=handle)
        if "inventory_policy" in self.columns:
            policy = row["inventory_policy"].strip().lower()
            if policy and policy not in ("deny", "continue"):
                self.add("error", "invalid_inventory_policy",
                         "Inventory policy %r is not deny or "
                         "continue." % row["inventory_policy"].strip(),
                         "Use deny (stop selling at zero) or "
                         "continue (keep selling).",
                         row=row_no, handle=handle)

        # Weight and shipping.
        weight = None
        if "weight" in self.columns and row["weight"].strip():
            kind, weight = classify_price(row["weight"])
            if kind not in ("ok", "too_many_decimals"):
                self.add("error", "invalid_weight",
                         "Weight %r is not a plain non-negative "
                         "number." % row["weight"].strip(),
                         "Write a plain number such as 0.5.",
                         row=row_no, handle=handle)
                weight = None
            elif "weight_unit" in self.columns and \
                    row["weight_unit"].strip() and \
                    row["weight_unit"].strip().lower() not in \
                    ("g", "kg", "oz", "lb"):
                self.add("error", "invalid_weight",
                         "Weight unit %r is not g, kg, oz or lb."
                         % row["weight_unit"].strip(),
                         "Use g, kg, oz or lb.",
                         row=row_no, handle=handle)
        if "requires_shipping" in self.columns:
            raw = row["requires_shipping"].strip()
            if raw and parse_bool(raw) is None:
                self.add("error", "invalid_boolean",
                         "Requires shipping %r is not true or "
                         "false." % raw, "Use true or false.",
                         row=row_no, handle=handle)
            elif parse_bool(raw) is True and \
                    (weight is None or weight == 0):
                self.add("warning", "requires_shipping_no_weight",
                         "Requires shipping is true but Weight "
                         "is blank or zero, so shipping rates "
                         "will be wrong.",
                         "Add a weight, or set Requires shipping "
                         "to false for digital goods.",
                         row=row_no, handle=handle)
        if "taxable" in self.columns:
            raw = row["taxable"].strip()
            if raw and parse_bool(raw) is None:
                self.add("error", "invalid_boolean",
                         "Taxable %r is not true or false." % raw,
                         "Use true or false.",
                         row=row_no, handle=handle)

        # SKU and barcode corruption.
        sku = row["sku"].strip()
        if sku and SCI_NOTATION.match(sku):
            self.add("warning", "scientific_notation_barcode_or_sku",
                     "SKU %r looks like spreadsheet scientific "
                     "notation; the original digits are "
                     "unrecoverable from this file." % sku,
                     "Re-enter the SKU from the source system "
                     "and format the column as text.",
                     row=row_no, handle=handle)
        if "barcodes" in self.columns:
            tokens = parse_barcodes(row["barcodes"])
            if len(tokens) > MAX_BARCODES:
                self.add("warning", "too_many_barcodes",
                         "Variant has %d barcodes; Shopify allows "
                         "at most %d." % (len(tokens), MAX_BARCODES),
                         "Trim the barcode list.",
                         row=row_no, handle=handle)
            for token in tokens:
                if SCI_NOTATION.match(token):
                    self.add("warning",
                             "scientific_notation_barcode_or_sku",
                             "Barcode %r looks like spreadsheet "
                             "scientific notation; the original "
                             "digits are unrecoverable from this "
                             "file." % token,
                             "Re-enter the barcode from the "
                             "product and format the column as text.",
                             row=row_no, handle=handle)
                elif token.isdigit():
                    if len(token) in (8, 12, 13, 14):
                        if not gtin_check_digit_ok(token):
                            self.add("warning", "barcode_check_digit",
                                     "Barcode %s is %d digits but "
                                     "fails the GTIN check digit; "
                                     "one digit is likely mistyped."
                                     % (token, len(token)),
                                     "Check the barcode against the "
                                     "printed label.",
                                     row=row_no, handle=handle)
                    else:
                        self.add("warning", "barcode_unusual_length",
                                 "Barcode %s is %d digits; GTIN "
                                 "barcodes are 8, 12, 13 or 14 "
                                 "digits." % (token, len(token)),
                                 "Check for a dropped leading zero "
                                 "or a truncated paste.",
                                 row=row_no, handle=handle)

    def _check_images(self, product):
        handle = product["handle"]
        gallery = [r["image_url"].strip() for r in product["image_rows"]]
        if "image_url" in self.columns and not gallery:
            if not self.active_only or self.is_active_published(product):
                self.add("warning", "no_image",
                         "Product %r has no image URL on any row."
                         % handle,
                         "Add at least one product image.",
                         row=self.first(product)["_row"], handle=handle)
        if len(product["image_rows"]) > MAX_IMAGES:
            self.add("warning", "too_many_images",
                     "Product %r has %d image rows; Shopify "
                     "allows at most %d."
                     % (handle, len(product["image_rows"]), MAX_IMAGES),
                     "Trim the image list.",
                     row=self.first(product)["_row"], handle=handle)
        positions = {}
        for row in product["image_rows"]:
            url = row["image_url"].strip()
            self._check_image_url(url, row["_row"], handle)
            pos_raw = row["image_position"].strip()
            if not pos_raw:
                continue
            if not re.fullmatch(r"\d+", pos_raw):
                self.add("error", "invalid_image_position",
                         "Image position %r is not a whole number."
                         % pos_raw, "Use 1, 2, 3 and so on.",
                         row=row["_row"], handle=handle)
                continue
            pos = int(pos_raw)
            if pos in positions and positions[pos][0] != url:
                self.add("error", "duplicate_image_position",
                         "Image position %d for %r has two "
                         "different URLs (rows %d and %d)."
                         % (pos, handle, positions[pos][1],
                            row["_row"]),
                         "Give each image its own position.",
                         row=row["_row"], handle=handle)
            else:
                positions.setdefault(pos, (url, row["_row"]))
        gallery_set = set(gallery)
        for row in product["variants"]:
            variant_image = row["variant_image"].strip()
            if not variant_image:
                continue
            self._check_image_url(variant_image, row["_row"], handle)
            if variant_image not in gallery_set:
                self.add("warning", "variant_image_not_in_gallery",
                         "Variant image URL is not among the "
                         "product image URLs for %r (exact match, "
                         "query string included), so the variant "
                         "will show no image." % handle,
                         "Add the same URL as a product image, "
                         "or point the variant at a gallery image.",
                         row=row["_row"], handle=handle)

    def _check_image_url(self, url, row_no, handle):
        if url.startswith("http://"):
            self.add("warning", "image_not_https",
                     "Image URL starts with http://, not https://.",
                     "Use the https:// version of the URL.",
                     row=row_no, handle=handle)
        elif not url.startswith("https://"):
            self.add("warning", "image_not_https",
                     "Image URL %r has no https:// scheme."
                     % url[:60],
                     "Use a full https:// URL.",
                     row=row_no, handle=handle)

    def _check_file_level(self):
        # Duplicate SKU anywhere.
        sku_rows = {}
        for product in self.products.values():
            for row in product["variants"]:
                sku = row["sku"].strip()
                if sku:
                    sku_rows.setdefault(sku, []).append(
                        (row["_row"], product["handle"]))
        for sku, hits in sorted(sku_rows.items()):
            if len(hits) > 1:
                self.add("warning", "duplicate_sku",
                         "SKU %r appears on %d variant rows "
                         "(handles: %s); warehouse and channel "
                         "sync will confuse them."
                         % (sku, len(hits),
                            ", ".join(sorted({h for _r, h in hits}))),
                         "Give each variant a unique SKU.",
                         row=hits[0][0], handle=hits[0][1],
                         examples=[h for _r, h in hits])
        # Duplicate barcode across products.
        barcode_handles = {}
        for product in self.products.values():
            for row in product["variants"]:
                for token in parse_barcodes(row["barcodes"]):
                    barcode_handles.setdefault(token, set()).add(
                        product["handle"])
        for token, handles in sorted(barcode_handles.items()):
            if len(handles) > 1:
                self.add("warning", "duplicate_barcode",
                         "Barcode %s is used by %d different "
                         "products (%s)."
                         % (token, len(handles),
                            ", ".join(sorted(handles))),
                         "Each product needs its own barcode.",
                         handle=sorted(handles)[0],
                         examples=sorted(handles))

        # Summarised coverage warnings.
        variants = [(p, r) for p in self.products.values()
                    for r in p["variants"]]
        if "sku" in self.columns:
            hits = [(r["_row"], p["handle"]) for p, r in variants
                    if not r["sku"].strip()]
            self.summarised(
                "missing_sku",
                "Variant rows with a blank SKU; orders and "
                "stock sync have nothing to match on",
                "Add a SKU to every variant.", hits)
        if "barcodes" in self.columns:
            hits = []
            for p, r in variants:
                if self.status_of(p) != "active":
                    continue
                if self.active_only and \
                        self.published_of(p) is not True:
                    continue
                if not parse_barcodes(r["barcodes"]):
                    hits.append((r["_row"], p["handle"]))
            self.summarised(
                "missing_barcode",
                "Active product variants with no barcode; "
                "this feeds Google Merchant Center "
                "disapprovals (see merchant-feed-doctor)",
                "Add the GTIN barcode from the product label.",
                hits)
        if "image_url" in self.columns and "image_alt" in self.columns:
            hits = [(r["_row"], p["handle"])
                    for p in self.products.values()
                    for r in p["image_rows"]
                    if not r["image_alt"].strip()]
            self.summarised(
                "missing_image_alt",
                "Image rows with blank alt text; accessibility "
                "and image search both lose",
                "Describe each image in a few words.", hits)
        product_fields = [
            ("seo_title", "missing_seo_title",
             "Products with a blank SEO title; Shopify falls "
             "back to the product title",
             "Write a search title under 70 characters."),
            ("seo_description", "missing_seo_description",
             "Products with a blank SEO description; search "
             "engines invent one from the page",
             "Write a search description under 320 characters."),
            ("vendor", "missing_vendor",
             "Products with a blank Vendor",
             "Set the vendor or brand."),
            ("type", "missing_type",
             "Products with a blank Type",
             "Set a product type for collections and filters."),
            ("tags", "missing_tags",
             "Products with no Tags",
             "Add tags for collections, filters and search."),
        ]
        for field_name, code, message, hint in product_fields:
            if field_name not in self.columns:
                continue
            hits = [(self.first(p)["_row"], p["handle"])
                    for p in self.products.values()
                    if not self.first(p)[field_name].strip()]
            self.summarised(code, message, hint, hits)
        if "google_category" in self.columns:
            hits = []
            for p in self.products.values():
                if self.status_of(p) != "active":
                    continue
                if self.active_only and \
                        self.published_of(p) is not True:
                    continue
                if not self.first(p)["google_category"].strip():
                    hits.append((self.first(p)["_row"], p["handle"]))
            self.summarised(
                "google_category_missing",
                "Active products with a blank Google Shopping "
                "product category",
                "Set the Google product category for Shopping "
                "feeds.", hits)

    # ---------------------------------------------------------- summary
    def summary(self):
        variants = [r for p in self.products.values() for r in p["variants"]]
        image_rows = [r for p in self.products.values()
                      for r in p["image_rows"]]
        prices = []
        zero_prices = 0
        for row in variants:
            kind, value = classify_price(row["price"])
            if kind in ("ok", "too_many_decimals") and value is not None:
                prices.append(value)
                if value == 0:
                    zero_prices += 1
        inventory_total = 0
        out_of_stock = 0
        negative_inventory = 0
        for row in variants:
            raw = row["inventory_qty"].strip()
            if re.fullmatch(r"-?\d+", raw or ""):
                qty = int(raw)
                inventory_total += qty
                if qty == 0:
                    out_of_stock += 1
                if qty < 0:
                    negative_inventory += 1
        errors = sum(f.count for f in self.findings
                     if f.severity == "error")
        warnings = sum(f.count for f in self.findings
                       if f.severity == "warning")
        infos = sum(f.count for f in self.findings
                    if f.severity == "info")
        rows = len(self.rows)
        health = 100
        if rows:
            health = max(0, round(100 - (100 * errors + 20 * warnings)
                                  / rows))
        generation = "mixed" if len(self.generations) > 1 else \
            (next(iter(self.generations)) if self.generations
             else "shared headers only")
        largest = None
        for p in self.products.values():
            if largest is None or len(p["variants"]) > largest[1]:
                largest = (p["handle"], len(p["variants"]))
        status_split = Counter(self.status_of(p) or "(blank)"
                               for p in self.products.values())
        published_split = Counter()
        for p in self.products.values():
            published = self.published_of(p)
            published_split["published" if published else
                            "not published" if published is False
                            else "unknown"] += 1
        vendor_table = self._group_table("vendor")
        type_table = self._group_table("type")
        return {
            "rows": rows,
            "products": len(self.products),
            "variants": len(variants),
            "image_rows": len(image_rows),
            "average_variants_per_product":
                round(len(variants) / len(self.products), 2)
                if self.products else 0,
            "largest_product": ({"handle": largest[0],
                                 "variants": largest[1]}
                                if largest else None),
            "header_generation": generation,
            "alias_map_used": dict(self.alias_map_used),
            "unknown_columns": list(self.unknown_columns),
            "checks_skipped": list(self.skipped),
            "errors": errors,
            "warnings": warnings,
            "infos": infos,
            "health_score": health,
            "status_split": dict(status_split),
            "published_split": dict(published_split),
            "vendor_table": vendor_table,
            "type_table": type_table,
            "price_stats": {
                "count": len(prices),
                "min": str(min(prices)) if prices else None,
                "median": str(statistics.median(prices)) if prices else None,
                "max": str(max(prices)) if prices else None,
                "zero_prices": zero_prices,
            },
            "price_by_vendor": self._price_by_vendor(),
            "inventory": {
                "total_units": inventory_total,
                "out_of_stock_variants": out_of_stock,
                "negative_inventory_variants": negative_inventory,
            },
            "coverage": self._coverage(variants, image_rows),
        }

    def _group_table(self, field_name):
        groups = {}
        for p in self.products.values():
            name = self.first(p)[field_name].strip() or "(blank)"
            entry = groups.setdefault(name, {"name": name, "products": 0,
                                             "variants": 0})
            entry["products"] += 1
            entry["variants"] += len(p["variants"])
        return sorted(groups.values(),
                      key=lambda e: (-e["products"], e["name"]))[:10]

    def _price_by_vendor(self):
        by_vendor = {}
        for p in self.products.values():
            vendor = self.first(p)["vendor"].strip() or "(blank)"
            for row in p["variants"]:
                kind, value = classify_price(row["price"])
                if kind in ("ok", "too_many_decimals") and value is not None:
                    by_vendor.setdefault(vendor, []).append(value)
        table = []
        for vendor, values in sorted(by_vendor.items()):
            table.append({
                "vendor": vendor, "priced_variants": len(values),
                "min": str(min(values)),
                "median": str(statistics.median(values)),
                "max": str(max(values)),
            })
        return table[:10]

    def _coverage(self, variants, image_rows):
        def pct(present, total):
            return round(100.0 * present / total, 1) if total else 100.0
        products = list(self.products.values())
        coverage = {}
        if "sku" in self.columns:
            present = sum(1 for r in variants if r["sku"].strip())
            coverage["sku"] = {"present": present, "total": len(variants),
                               "percent": pct(present, len(variants))}
        if "barcodes" in self.columns:
            present = sum(1 for r in variants
                          if parse_barcodes(r["barcodes"]))
            coverage["barcode"] = {"present": present,
                                   "total": len(variants),
                                   "percent": pct(present, len(variants))}
        if "image_url" in self.columns:
            present = sum(1 for p in products if p["image_rows"])
            coverage["image"] = {"present": present, "total": len(products),
                                 "percent": pct(present, len(products))}
        if "image_alt" in self.columns:
            present = sum(1 for r in image_rows if r["image_alt"].strip())
            coverage["image_alt"] = {"present": present,
                                     "total": len(image_rows),
                                     "percent": pct(present, len(image_rows))}
        for field_name, label in (("seo_title", "seo_title"),
                                  ("vendor", "vendor"),
                                  ("tags", "tags")):
            if field_name in self.columns:
                present = sum(1 for p in products
                              if self.first(p)[field_name].strip())
                coverage[label] = {"present": present,
                                   "total": len(products),
                                   "percent": pct(present, len(products))}
        return coverage


def audit_file(path, active_only=False, verbose=False):
    auditor = Auditor(active_only=active_only, verbose=verbose)
    auditor.load(path)
    auditor.run_checks()
    return auditor


# -------------------------------------------------------------- reporting
def findings_by_code(findings):
    grouped = {}
    for finding in findings:
        # One code can carry two severities (invalid_handle is an
        # error for spaces, a warning for uppercase only), so
        # group by code and severity together.
        entry = grouped.setdefault((finding.code, finding.severity), {
            "code": finding.code, "severity": finding.severity,
            "count": 0, "examples": []})
        entry["count"] += finding.count
        for example in ([finding.handle] if finding.handle else []) + \
                finding.examples:
            if example and example not in entry["examples"]:
                entry["examples"].append(example)
    order = {"error": 0, "warning": 1, "info": 2}
    return sorted(grouped.values(),
                  key=lambda e: (order[e["severity"]], -e["count"],
                                 e["code"]))


def render_text(path, auditor, max_examples=3):
    summary = auditor.summary()
    lines = []
    lines.append("shopify-product-doctor %s" % VERSION)
    lines.append("File: %s" % path)
    lines.append("Rows: %d  Products: %d  Variants: %d  Image rows: %d"
                 % (summary["rows"], summary["products"],
                    summary["variants"], summary["image_rows"]))
    lines.append("Header generation: %s" % summary["header_generation"])
    lines.append("Health score: %d/100 "
                 "(100 minus (100 x errors + 20 x warnings) / rows)"
                 % summary["health_score"])
    lines.append("Findings: %d errors, %d warnings, %d info"
                 % (summary["errors"], summary["warnings"],
                    summary["infos"]))
    if summary["largest_product"]:
        lines.append("Average variants per product: %s  Largest: %s (%d)"
                     % (summary["average_variants_per_product"],
                        summary["largest_product"]["handle"],
                        summary["largest_product"]["variants"]))
    lines.append("Status split: %s" % ", ".join(
        "%s %d" % kv for kv in sorted(summary["status_split"].items())))
    lines.append("Published split: %s" % ", ".join(
        "%s %d" % kv for kv in sorted(summary["published_split"].items())))
    price = summary["price_stats"]
    if price["count"]:
        lines.append("Prices: %d priced variants, min %s, median %s, "
                     "max %s, %d at zero"
                     % (price["count"], price["min"], price["median"],
                        price["max"], price["zero_prices"]))
    inv = summary["inventory"]
    lines.append("Inventory: %d total units, %d out of stock, "
                 "%d negative" % (inv["total_units"],
                                   inv["out_of_stock_variants"],
                                   inv["negative_inventory_variants"]))
    lines.append("")
    lines.append("Vendor table (top 10)")
    lines.append("%-28s %9s %9s" % ("Vendor", "Products", "Variants"))
    for entry in summary["vendor_table"]:
        lines.append("%-28s %9d %9d" % (entry["name"][:28],
                                        entry["products"],
                                        entry["variants"]))
    lines.append("")
    lines.append("Type table (top 10)")
    lines.append("%-28s %9s %9s" % ("Type", "Products", "Variants"))
    for entry in summary["type_table"]:
        lines.append("%-28s %9d %9d" % (entry["name"][:28],
                                        entry["products"],
                                        entry["variants"]))
    if summary["price_by_vendor"]:
        lines.append("")
        lines.append("Price summary by vendor")
        lines.append("%-28s %8s %10s %10s %10s"
                     % ("Vendor", "Priced", "Min", "Median", "Max"))
        for entry in summary["price_by_vendor"]:
            lines.append("%-28s %8d %10s %10s %10s"
                         % (entry["vendor"][:28],
                            entry["priced_variants"], entry["min"],
                            entry["median"], entry["max"]))
    lines.append("")
    lines.append("Coverage")
    lines.append("%-14s %9s %9s %8s" % ("Field", "Present", "Total", "%"))
    for label, entry in summary["coverage"].items():
        lines.append("%-14s %9d %9d %7.1f%%"
                     % (label, entry["present"], entry["total"],
                        entry["percent"]))
    grouped = findings_by_code(auditor.findings)
    lines.append("")
    lines.append("Findings by check code (count is affected rows or "
                 "products; % is of data rows)")
    if not grouped:
        lines.append("No findings. The file is clean.")
    for entry in grouped:
        pct = 100.0 * entry["count"] / summary["rows"] \
            if summary["rows"] else 0.0
        lines.append("[%s] %s x%d (%.1f%%) examples: %s"
                     % (entry["severity"], entry["code"],
                        entry["count"], pct,
                        ", ".join(entry["examples"][:max_examples])
                        or "-"))
    top = [e for e in grouped if e["severity"] != "info"][:5]
    if top:
        lines.append("")
        lines.append("Top fixes")
        for i, entry in enumerate(top, 1):
            sample = next(f for f in auditor.findings
                          if f.code == entry["code"])
            lines.append("%d. %s (%d affected): %s"
                         % (i, entry["code"], entry["count"],
                            sample.hint or sample.message))
    lines.append("")
    lines.append("Findings detail")
    if not auditor.findings:
        lines.append("None.")
    order = {"error": 0, "warning": 1, "info": 2}
    for finding in sorted(auditor.findings,
                          key=lambda f: (order[f.severity], f.code,
                                         f.row or 0)):
        where = "row %s" % finding.row if finding.row else "file"
        if finding.handle:
            where += ", %s" % finding.handle
        lines.append("[%s] %s (%s): %s Fix: %s"
                     % (finding.severity, finding.code, where,
                        finding.message, finding.hint))
    return "\n".join(lines) + "\n"


def render_json(path, auditor):
    summary = auditor.summary()
    payload = {
        "tool": "shopify-product-doctor",
        "version": VERSION,
        "file": str(path),
        "summary": summary,
        "findings_by_code": findings_by_code(auditor.findings),
        "findings": [f.as_dict() for f in auditor.findings],
    }
    return json.dumps(payload, indent=2) + "\n"


def render_csv(auditor):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["severity", "code", "row", "handle", "count",
                     "message", "hint"])
    for finding in auditor.findings:
        writer.writerow([finding.severity, finding.code,
                         finding.row or "", finding.handle,
                         finding.count, finding.message, finding.hint])
    return buffer.getvalue()


def build_parser():
    parser = argparse.ArgumentParser(
        prog="shopify-product-doctor",
        description="Offline preflight auditor for a Shopify "
                    "product CSV (current or legacy headers).")
    parser.add_argument("csv_file", help="Shopify product CSV path")
    parser.add_argument("--format", choices=("text", "json", "csv"),
                        default="text", help="output format (default text)")
    parser.add_argument("--json", action="store_true",
                        help="shortcut for --format json")
    parser.add_argument("--check", action="store_true",
                        help="CI gate: exit 1 when any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 on warnings as well as errors")
    parser.add_argument("--fail-on", choices=("error", "warning", "never"),
                        default="error",
                        help="fail level (default error; --strict and "
                             "--check override it)")
    parser.add_argument("--active-only", action="store_true",
                        help="narrow missing barcode, zero price, "
                             "no image and Google category warnings "
                             "to active published products")
    parser.add_argument("--verbose", action="store_true",
                        help="expand summarised warnings into "
                             "per-row findings")
    parser.add_argument("--max-examples", type=int, default=3,
                        help="example handles per check code in text "
                             "mode (default 3)")
    parser.add_argument("--out", default=None,
                        help="write the report to this file instead "
                             "of stdout")
    parser.add_argument("--version", action="version",
                        version="shopify-product-doctor %s" % VERSION)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        auditor = audit_file(args.csv_file,
                             active_only=args.active_only,
                             verbose=args.verbose)
    except FileNotFoundError:
        print("error: file not found: %s" % args.csv_file, file=sys.stderr)
        return 2
    except (UsageError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    fmt = "json" if args.json else args.format
    if fmt == "json":
        report = render_json(args.csv_file, auditor)
    elif fmt == "csv":
        report = render_csv(auditor)
    else:
        report = render_text(args.csv_file, auditor,
                             max_examples=max(0, args.max_examples))
    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
        print("Report written to %s" % args.out)
    else:
        sys.stdout.write(report)
    summary = auditor.summary()
    if args.strict:
        fail_on = "warning"
    elif args.check:
        fail_on = "error"
    else:
        fail_on = args.fail_on
    if fail_on == "error" and summary["errors"]:
        return 1
    if fail_on == "warning" and (summary["errors"] or summary["warnings"]):
        return 1
    return 0


def main_entry():
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
