#!/usr/bin/env python3
"""Offline auditor for an Etsy listings CSV download.

Zero dependencies, Python 3.9 or newer, standard library only.
Reads EtsyListingsDownload.csv (Shop Manager, Settings, Options,
Download Data) and reports listings that waste Etsy's own limits:
unused tag slots, tags over 20 characters, thin titles and
descriptions, missing photos, SKUs and materials, duplicate
titles and copy-pasted tag sets, before a shop audit, a migration
to Shopify or a product listing batch.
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

MAX_TITLE = 140
MAX_TAGS = 13
MAX_TAG_LEN = 20
MAX_IMAGES = 10

FIELD_HEADERS = {
    "title": ["title"],
    "description": ["description"],
    "price": ["price"],
    "currency": ["currency_code", "currency code", "currency"],
    "quantity": ["quantity"],
    "tags": ["tags"],
    "materials": ["materials"],
    "sku": ["sku"],
    "listing_id": ["listing_id", "listing id"],
}
REQUIRED_FIELDS = ["title", "price", "tags"]
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
WORD_RE = re.compile(r"[a-z0-9]+")
STOPWORDS = {"the", "a", "an", "and", "or", "for", "with", "of",
             "to", "in", "on", "by", "is", "it", "this", "that"}


class UsageError(Exception):
    pass


def parse_money(raw):
    text = (raw or "").strip()
    if text == "":
        return None, None
    if re.search(r"[^\d.,\-+ ]", text):
        return None, "currency_symbol"
    if "," in text and "." in text:
        return None, "thousands_separator"
    if "," in text:
        return None, "comma_decimal"
    try:
        return Decimal(text), None
    except InvalidOperation:
        return None, "not_a_number"


def split_list(raw):
    """Etsy joins tags and materials with commas inside one cell."""
    return [part.strip() for part in (raw or "").split(",")
            if part.strip()]


def normalize(text):
    return " ".join(WORD_RE.findall((text or "").lower()))


class Finding:
    def __init__(self, severity, code, row, listing, message, fix):
        self.severity = severity
        self.code = code
        self.row = row
        self.listing = listing
        self.message = message
        self.fix = fix

    def as_dict(self):
        return {"severity": self.severity, "code": self.code,
                "row": self.row, "listing": self.listing,
                "message": self.message, "fix": self.fix}


def money_str(value):
    return format(value.quantize(Decimal("0.01")), "f")


def audit(rows, opts):
    findings = []

    def add(sev, code, row, listing, msg, fix):
        findings.append(Finding(sev, code, row, listing, msg, fix))

    titles = defaultdict(list)
    skus = defaultdict(list)
    descriptions = defaultdict(list)
    tag_sets = defaultdict(list)
    listing_ids = defaultdict(list)

    for r in rows:
        row = r["_row"]
        title = (r.get("title") or "").strip()
        label = title[:48] if title else "(row %d)" % row
        if r.get("listing_id", "").strip():
            listing_ids[r["listing_id"].strip()].append(row)

        # Title.
        if not title:
            add("error", "missing_title", row, label,
                "Listing has no title",
                "Every active listing needs a title; re-download "
                "the file if this row is truncated.")
        else:
            titles[normalize(title)].append(row)
            if len(title) > MAX_TITLE:
                add("error", "title_too_long", row, label,
                    "Title is %d characters; Etsy allows %d, the "
                    "rest never existed in search"
                    % (len(title), MAX_TITLE),
                    "Cut the title to %d characters, keywords "
                    "first." % MAX_TITLE)
            if len(title) < opts["min_title"]:
                add("warning", "title_too_short", row, label,
                    "Title is only %d characters (under %d); most "
                    "of the %d character budget is unused"
                    % (len(title), opts["min_title"], MAX_TITLE),
                    "Add the words buyers search with: material, "
                    "size, occasion, recipient.")
            words = WORD_RE.findall(title.lower())
            content = [w for w in words if w not in STOPWORDS]
            repeated = [w for w, c in Counter(content).items() if c >= 3]
            if repeated:
                add("warning", "title_keyword_stuffing", row, label,
                    "Title repeats %s three or more times; Etsy "
                    "search does not reward repetition"
                    % ", ".join(sorted(repeated)),
                    "Keep each keyword once and spend the space on "
                    "new search phrases.")
            letters = [c for c in title if c.isalpha()]
            if letters and sum(c.isupper() for c in letters) / len(letters) > 0.8 \
                    and len(title) > 12:
                add("warning", "title_all_caps", row, label,
                    "Title is mostly capital letters, which reads "
                    "as shouting in search results",
                    "Use normal sentence or title case.")
            if "  " in title or title != (r.get("title") or ""):
                add("warning", "title_whitespace", row, label,
                    "Title has doubled or edge spaces that collapse "
                    "on import to another platform",
                    "Trim and single-space the title.")
            if title.count("|") + title.count("-") >= 5:
                add("warning", "title_separator_heavy", row, label,
                    "Title uses %d separators; heavy separator "
                    "chains read as keyword stuffing"
                    % (title.count("|") + title.count("-")),
                    "Keep at most two or three natural separators.")

        # Description.
        desc = (r.get("description") or "").strip()
        if not desc:
            add("error", "missing_description", row, label,
                "Listing has no description",
                "Write what it is, sizes, materials, shipping and "
                "returns; buyers decide here.")
        else:
            descriptions[normalize(desc)].append(row)
            if len(desc) < opts["min_description"]:
                add("warning", "description_too_short", row, label,
                    "Description is %d characters (under %d)"
                    % (len(desc), opts["min_description"]),
                    "Add sizing, materials, care, shipping time "
                    "and returns in plain lines.")
            lowered = desc.lower()
            if "ship" not in lowered and "deliver" not in lowered:
                add("warning", "description_no_shipping", row, label,
                    "Description never mentions shipping or "
                    "delivery time",
                    "State processing and shipping times; this is "
                    "the top pre-purchase question.")

        # Price and currency.
        price, perr = parse_money(r.get("price"))
        if perr:
            add("error", "invalid_price", row, label,
                "Price %r is not a plain number (%s)"
                % ((r.get("price") or "").strip(),
                   perr.replace("_", " ")),
                "Write prices as plain decimals like 24.99.")
        elif price is None:
            add("error", "missing_price", row, label,
                "Listing has no price", "Set a price.")
        elif price <= 0:
            add("error", "nonpositive_price", row, label,
                "Price is %s; a live listing cannot be free or "
                "negative" % money_str(price),
                "Set a real price or deactivate the listing.")
        elif -price.as_tuple().exponent > 2:
            add("warning", "price_too_many_decimals", row, label,
                "Price %s has more than two decimal places"
                % (r.get("price") or "").strip(),
                "Round to cents so fee maths stays exact.")
        currency = (r.get("currency") or "").strip()
        if currency and not CURRENCY_RE.match(currency):
            add("error", "invalid_currency", row, label,
                "Currency %r is not a three letter code" % currency,
                "Use an ISO code like USD, EUR or GBP.")
        if not currency:
            add("warning", "missing_currency", row, label,
                "Listing has no currency code",
                "Set CURRENCY_CODE so prices are never summed "
                "across currencies.")

        # Quantity.
        qty_raw = (r.get("quantity") or "").strip()
        if qty_raw:
            if not re.fullmatch(r"-?\d+", qty_raw):
                add("error", "invalid_quantity", row, label,
                    "Quantity %r is not a whole number" % qty_raw,
                    "Quantities are whole units; check for a "
                    "spreadsheet decimal like 4.00.")
            else:
                qty = int(qty_raw)
                if qty < 0:
                    add("error", "negative_quantity", row, label,
                        "Quantity is %d" % qty,
                        "Fix the stock count.")
                elif qty == 0:
                    add("warning", "zero_quantity_active", row, label,
                        "Quantity is 0 in the active listings "
                        "download; the listing is sold out but "
                        "still taking renewal fees",
                        "Restock, deactivate, or switch to made "
                        "to order.")
                elif qty <= opts["low_stock"]:
                    add("warning", "low_stock", row, label,
                        "Quantity is %d (low stock limit %d); one "
                        "sale renews the listing and may sell it out"
                        % (qty, opts["low_stock"]),
                        "Restock or raise the quantity if more "
                        "can be made.")

        # Tags: 13 slots, 20 characters each.
        tags = split_list(r.get("tags"))
        if len(tags) > MAX_TAGS:
            add("error", "too_many_tags", row, label,
                "Listing has %d tags; Etsy keeps %d and drops "
                "the rest" % (len(tags), MAX_TAGS),
                "Keep the %d strongest search phrases." % MAX_TAGS)
        long_tags = [t for t in tags if len(t) > MAX_TAG_LEN]
        for tag in long_tags:
            add("error", "tag_too_long", row, label,
                "Tag %r is %d characters; Etsy refuses tags over "
                "%d" % (tag, len(tag), MAX_TAG_LEN),
                "Shorten the tag to %d characters or split it "
                "into two tags." % MAX_TAG_LEN)
        lowered_tags = [t.lower() for t in tags]
        dupes = sorted({t for t, c in Counter(lowered_tags).items()
                        if c > 1})
        if dupes:
            add("error", "duplicate_tags", row, label,
                "Duplicate tag(s) waste slots: %s" % ", ".join(dupes),
                "Replace each duplicate with a new search phrase.")
        if len(tags) < opts["min_tags"]:
            add("warning", "unused_tag_slots", row, label,
                "Only %d of %d tag slots are used; %d search "
                "phrases are given away"
                % (len(tags), MAX_TAGS, MAX_TAGS - len(tags)),
                "Fill every slot with a distinct buyer phrase.")
        repeated_word_tags = []
        for tag in tags:
            words = WORD_RE.findall(tag.lower())
            if len(words) != len(set(words)):
                repeated_word_tags.append(tag)
        if repeated_word_tags:
            add("warning", "tag_repeated_word", row, label,
                "Tag(s) repeat a word inside one tag: %s"
                % ", ".join(repeated_word_tags),
                "Spend those characters on a different word.")
        single_word = [t for t in tags if len(t.split()) == 1]
        if tags and len(single_word) == len(tags) and len(tags) >= 5:
            add("warning", "tags_all_single_word", row, label,
                "All %d tags are single words; buyers search in "
                "phrases" % len(tags),
                "Turn tags into two or three word phrases.")
        if tags:
            tag_sets[tuple(sorted(lowered_tags))].append(row)
        title_words = set(WORD_RE.findall(title.lower())) - STOPWORDS
        tag_words = set()
        for tag in tags:
            tag_words.update(WORD_RE.findall(tag.lower()))
        if title_words and tag_words and title_words <= tag_words:
            add("warning", "title_words_all_in_tags", row, label,
                "Every title keyword is already in the tags; the "
                "two budgets buy the same phrases twice",
                "Use title or tags for new phrases, not repeats.")

        # Materials and SKU.
        materials = split_list(r.get("materials"))
        if not materials:
            add("warning", "missing_materials", row, label,
                "Listing lists no materials",
                "Materials help buyers and Etsy's filters; add "
                "them.")
        else:
            dup_m = sorted({m.lower() for m, c in
                            Counter(x.lower() for x in materials).items()
                            if c > 1})
            if dup_m:
                add("warning", "duplicate_materials", row, label,
                    "Duplicate material(s): %s" % ", ".join(dup_m),
                    "List each material once.")
        sku = (r.get("sku") or "").strip()
        if not sku:
            add("warning", "missing_sku", row, label,
                "Listing has no SKU; stock and migration matching "
                "then depend on the title",
                "Give every listing a short stable SKU.")
        else:
            skus[sku].append(row)
            if re.fullmatch(r"\d+(\.\d+)?[eE][+-]?\d+", sku):
                add("error", "scientific_notation_sku", row, label,
                    "SKU %r looks like a number a spreadsheet "
                    "rewrote in scientific notation" % sku,
                    "Restore the original SKU as text.")

        # Images.
        images = [u.strip() for u in r.get("_images", []) if u.strip()]
        if not images:
            add("error", "no_images", row, label,
                "Listing has no image URLs in the download",
                "Add photos; a listing without a photo cannot "
                "sell.")
        else:
            if len(images) < opts["min_images"]:
                add("warning", "few_images", row, label,
                    "Listing has %d image(s); Etsy allows %d and "
                    "buyers compare angles and scale"
                    % (len(images), MAX_IMAGES),
                    "Add detail, scale and in-use photos.")
            for url in images:
                if not re.match(r"^https?://", url):
                    add("error", "invalid_image_url", row, label,
                        "Image value %r is not a URL" % url[:60],
                        "Use the full image URL from the download.")
                elif url.startswith("http://"):
                    add("warning", "image_not_https", row, label,
                        "Image URL is http, not https: %s" % url[:60],
                        "Use the https URL so browsers do not block "
                        "the photo.")
            if len(images) != len(set(images)):
                add("warning", "duplicate_images", row, label,
                    "The same image URL appears more than once",
                    "Replace duplicates with different photos.")

    # Cross-listing checks.
    for norm, rows_ in titles.items():
        if norm and len(rows_) > 1:
            add("error", "duplicate_title", rows_[0], norm[:48],
                "Title is used by %d listings (rows %s); they "
                "compete with each other in search"
                % (len(rows_), ", ".join(map(str, rows_))),
                "Differentiate titles by size, colour or "
                "recipient.")
    for sku, rows_ in skus.items():
        if len(rows_) > 1:
            add("error", "duplicate_sku", rows_[0], sku,
                "SKU %r is used by %d listings (rows %s)"
                % (sku, len(rows_), ", ".join(map(str, rows_))),
                "Give each listing its own SKU.")
    for lid, rows_ in listing_ids.items():
        if len(rows_) > 1:
            add("error", "duplicate_listing_id", rows_[0], lid,
                "Listing ID %r appears %d times (rows %s); the "
                "download is duplicated"
                % (lid, len(rows_), ", ".join(map(str, rows_))),
                "Re-download the file.")
    for norm, rows_ in descriptions.items():
        if norm and len(rows_) > 1:
            add("warning", "duplicate_description", rows_[0],
                norm[:48],
                "The same description is used by %d listings "
                "(rows %s)" % (len(rows_), ", ".join(map(str, rows_))),
                "Tailor each description to the item; identical "
                "copy confuses buyers and search.")
    for tag_set, rows_ in tag_sets.items():
        if len(rows_) >= opts["copy_tag_min"] and tag_set:
            add("warning", "copy_pasted_tag_set", rows_[0],
                "%d listings" % len(rows_),
                "%d listings share the identical tag set (rows "
                "%s); copy-pasted tags cannot match different "
                "items" % (len(rows_), ", ".join(map(str, rows_[:8]))),
                "Write tags per listing from its own buyer "
                "phrases.")
    return findings


def summarize(rows, findings):
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    currency_totals = defaultdict(lambda: Decimal("0"))
    currency_counts = Counter()
    prices = []
    tag_counts = []
    image_counts = []
    for r in rows:
        price, err = parse_money(r.get("price"))
        cur = (r.get("currency") or "").strip() or "(none)"
        if price is not None and not err and price > 0:
            currency_totals[cur] += price
            currency_counts[cur] += 1
            prices.append(price)
        tag_counts.append(len(split_list(r.get("tags"))))
        image_counts.append(len([u for u in r.get("_images", [])
                                 if u.strip()]))
    denom = max(len(rows), 1)
    health = max(0, 100 - (100 * len(errors) + 20 * len(warnings)) // denom)
    by_code = Counter(f.code for f in findings)
    return {
        "listings": len(rows), "errors": len(errors),
        "warnings": len(warnings), "health_score": health,
        "currency_price_sums": {k: money_str(v) for k, v in
                                sorted(currency_totals.items())},
        "currency_counts": dict(sorted(currency_counts.items())),
        "price_min": money_str(min(prices)) if prices else None,
        "price_max": money_str(max(prices)) if prices else None,
        "tag_slots_used": sum(tag_counts),
        "tag_slots_total": MAX_TAGS * len(rows),
        "listings_full_tags": sum(1 for c in tag_counts if c >= MAX_TAGS),
        "images_total": sum(image_counts),
        "listings_no_images": sum(1 for c in image_counts if c == 0),
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts):
    lines = ["etsy-listing-doctor %s" % VERSION,
             "Listings: %d" % summary["listings"],
             "Health score: %d/100" % summary["health_score"],
             "Errors: %d  Warnings: %d"
             % (summary["errors"], summary["warnings"]),
             "Tag slots used: %d of %d (%d listings use all %d)"
             % (summary["tag_slots_used"], summary["tag_slots_total"],
                summary["listings_full_tags"], MAX_TAGS),
             "Images: %d total, %d listings with none"
             % (summary["images_total"], summary["listings_no_images"])]
    if summary["price_min"] is not None:
        lines.append("Prices: %s to %s (per currency sums below, "
                     "never summed across)"
                     % (summary["price_min"], summary["price_max"]))
        for cur, total in summary["currency_price_sums"].items():
            lines.append("  %-8s %12s  (%d listings)"
                         % (cur, total, summary["currency_counts"][cur]))
    if findings:
        lines.append("")
        lines.append("Top fixes:")
        for code, count in list(summary["findings_by_code"].items())[:5]:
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
            lines.append("[%s] %s x%d" % (sev.upper(), code, len(group)))
            shown = group if opts["verbose"] else group[:opts["max_examples"]]
            for f in shown:
                lines.append("  row %d %s: %s"
                             % (f.row, f.listing, f.message))
                lines.append("    fix: %s" % f.fix)
            if len(group) > len(shown):
                lines.append("  ... and %d more (use --verbose)"
                             % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. This shop export is clean.")
    return "\n".join(lines) + "\n"


def render_csv(findings):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["severity", "code", "row", "listing",
                     "message", "fix"])
    for f in findings:
        writer.writerow([f.severity, f.code, f.row, f.listing,
                         f.message, f.fix])
    return buf.getvalue()


def load_rows(path):
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            raw_text = fh.read()
    except OSError as exc:
        raise UsageError("cannot read %s: %s" % (path, exc.strerror or exc))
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
            "like an Etsy listings download (TITLE, PRICE, TAGS)."
            % ", ".join(missing))
    image_cols = [i for i, h in enumerate(lower)
                  if re.fullmatch(r"image\d+", h) or h == "image"]
    rows = []
    for idx, cells in enumerate(reader, start=2):
        if not any(c.strip() for c in cells):
            continue
        record = {"_row": idx, "_images": []}
        for field, col in col_for.items():
            record[field] = cells[col] if col < len(cells) else ""
        for col in image_cols:
            if col < len(cells):
                record["_images"].append(cells[col])
        rows.append(record)
    return rows, header


def build_parser():
    p = argparse.ArgumentParser(
        prog="etsy-listing-doctor",
        description="Audit an Etsy listings CSV download offline: "
                    "tag slots, title and description quality, "
                    "photos, SKUs, materials and duplicates.")
    p.add_argument("csv_file", help="EtsyListingsDownload.csv path")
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
    p.add_argument("--min-tags", type=int, default=MAX_TAGS,
                   help="warn below this many tags (default 13)")
    p.add_argument("--min-images", type=int, default=3,
                   help="warn below this many images (default 3)")
    p.add_argument("--min-title", type=int, default=40,
                   help="warn on titles shorter than this (default 40)")
    p.add_argument("--min-description", type=int, default=200,
                   help="warn on descriptions shorter than this "
                        "(default 200)")
    p.add_argument("--low-stock", type=int, default=1,
                   help="warn at or below this quantity (default 1)")
    p.add_argument("--copy-tag-min", type=int, default=3,
                   help="identical tag sets on this many listings "
                        "warn (default 3)")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--max-examples", type=int, default=3)
    p.add_argument("--out", help="write the report to this file")
    p.add_argument("--version", action="version",
                   version="etsy-listing-doctor " + VERSION)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    fmt = "json" if args.json else args.format
    try:
        rows, header = load_rows(args.csv_file)
    except UsageError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    opts = {"min_tags": args.min_tags, "min_images": args.min_images,
            "min_title": args.min_title,
            "min_description": args.min_description,
            "low_stock": args.low_stock,
            "copy_tag_min": max(args.copy_tag_min, 2),
            "verbose": args.verbose,
            "max_examples": max(args.max_examples, 0)}
    findings = audit(rows, opts)
    summary = summarize(rows, findings)
    if fmt == "json":
        report = json.dumps(
            {"tool": "etsy-listing-doctor", "version": VERSION,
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
