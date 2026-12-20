"""WooCommerce product attribute audit CLI.

Reads a WooCommerce product attributes CSV export (one row
per term: attribute name, term, slug, product count, visible
flag, variation flag, global or per-product scope, and an
optional last modified date) and audits it for the mess
that builds up in a real store catalog: duplicate terms
(the same name ignoring case, separators, and plurals),
terms with inconsistent slugs for the same name, empty
terms with no products, attributes defined per product
instead of shared globally, attributes with no terms at
all, terms used on exactly one product, stale terms that
have not been touched in over a year, and bad data such
as malformed rows, invalid counts, flags, scopes, slugs,
and dates. It also prints a per-attribute term table, so
a store owner can see which attributes carry the catalog
and which ones are dead weight.

WooCommerce stores grow attributes organically: a new
term typed slightly differently on every product, a
per-product attribute created instead of a shared one,
a term left behind when its last product is deleted.
WooCommerce itself never flags any of this, and the
admin screens show one term at a time, so the duplicates
stay hidden until a customer filters by Color and sees
Red, red, and Reds as three separate choices. This tool
audits the whole export offline, before the catalog is
cleaned up or migrated.

Each problem is a finding with an attribute, a rule name,
a severity (error or warning), and a message. Errors are
duplicates, empty terms, attributes with no terms, and
badly recorded data; warnings are patterns worth
investigating. --check exits 1 when any error is found,
and --strict also fails on warnings.

Product counts use plain integers, so the totals add up
exactly. Dates are parsed defensively. A bad date is
reported as a finding and the row is still audited on
the fields that did parse, so one bad row never crashes
the run.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 woo_attribute_doctor.py examples/sample.csv
    python3 woo_attribute_doctor.py attributes.csv --json --check
    python3 woo_attribute_doctor.py attributes.csv --as-of 2026-11-29
"""

import argparse
import csv
import json
import os
import re
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

STALE_DAYS = 365

DATE_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%d/%m/%Y %H:%M",
    "%m/%d/%Y %H:%M",
    "%d/%m/%Y",
    "%m/%d/%Y",
)

SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SEPARATOR_PATTERN = re.compile(r"[\s_\-]+")

TRUE_VALUES = ("yes", "y", "true", "1")
FALSE_VALUES = ("no", "n", "false", "0")
GLOBAL_SCOPES = ("global", "shared", "taxonomy", "site-wide")
PER_PRODUCT_SCOPES = ("per-product", "per_product", "per product",
                      "product", "local")


class Finding:
    """One audit finding for one attribute."""

    def __init__(self, attribute, rule, severity, message):
        self.attribute = attribute
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"attribute": self.attribute, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.attribute, self.message)


def parse_timestamp(text):
    """Parse a date or timestamp string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a trailing Z is
    handled), plus a few common export formats. A naive value is
    read as UTC. Returns None for an empty string or a value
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
        for fmt in DATE_FORMATS:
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


def normalize_name(text):
    """Normalize a term or attribute name for comparison.

    Lowercases, drops spaces, hyphens, and underscores, and
    strips a trailing plural, so Red, red, REDS, T-Shirt,
    and T Shirt all compare equal. A name ending in ss is
    left alone, so Glass does not become Glas.
    """
    collapsed = SEPARATOR_PATTERN.sub("", text.strip().lower())
    if len(collapsed) > 3 and collapsed.endswith("ies"):
        return collapsed[:-3] + "y"
    if len(collapsed) > 4 and collapsed.endswith(
            ("ses", "xes", "zes", "ches", "shes")):
        return collapsed[:-2]
    if len(collapsed) > 2 and collapsed.endswith("s") \
            and not collapsed.endswith("ss"):
        return collapsed[:-1]
    return collapsed


def parse_count(text):
    """Parse a product count field, returning (count, is_valid).

    An empty field means no count was recorded, which is a
    valid state reported by the caller. A value that is not
    a whole number, or a negative count, is invalid.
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


def parse_flag(text):
    """Parse a yes/no flag field, returning (value, is_valid).

    Accepts yes, y, true, and 1 for true, and no, n, false,
    and 0 for false. An empty field means the flag was not
    recorded, which is a valid state. Anything else is
    invalid.
    """
    if text is None:
        return None, True
    text = text.strip().lower()
    if not text:
        return None, True
    if text in TRUE_VALUES:
        return True, True
    if text in FALSE_VALUES:
        return False, True
    return None, False


def parse_scope(text):
    """Parse a scope field, returning (scope, is_valid).

    Returns global or per-product. An empty field means no
    scope was recorded, which is a valid state reported by
    the caller. Anything else is invalid.
    """
    if text is None:
        return None, True
    text = text.strip().lower()
    if not text:
        return None, True
    if text in GLOBAL_SCOPES:
        return "global", True
    if text in PER_PRODUCT_SCOPES:
        return "per-product", True
    return None, False


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def fmt_date(moment):
    """Format a datetime as YYYY-MM-DD."""
    return moment.strftime("%Y-%m-%d")


def parse_csv(path, as_of):
    """Parse a WooCommerce attributes CSV export.

    Returns (terms, attributes, findings). Each term is a
    dict with the attribute name, term, slug, product count,
    visible and variation flags, scope, and last modified
    date. Each attribute is a dict with the display name,
    the terms seen, and whether any term row was recorded.
    Rows with the wrong number of fields are reported as
    malformed-row errors and skipped, never a crash. A
    UTF-8 BOM header is handled. Extra columns are ignored.
    """
    findings = []
    terms = []
    attributes = {}
    try:
        handle = open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    with handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            raise ValueError("%s is empty, no header row found" % path)
        except csv.Error as exc:
            raise ValueError("%s is not a readable CSV file: %s"
                             % (path, exc))
        header = [name.strip() for name in header]
        attribute_column = find_column(
            header, ("attribute_name", "attribute", "name"))
        if attribute_column is None:
            raise ValueError(
                "%s has no attribute_name column (header is: %s)"
                % (path, ", ".join(header)))
        term_column = find_column(header, ("term", "term_name"))
        if term_column is None:
            raise ValueError(
                "%s has no term column (header is: %s)"
                % (path, ", ".join(header)))
        slug_column = find_column(header, ("slug",))
        count_column = find_column(
            header, ("product_count", "products", "count"))
        visible_column = find_column(
            header, ("visible", "is_visible"))
        variation_column = find_column(
            header, ("variation", "is_variation",
                     "used_for_variations"))
        scope_column = find_column(
            header, ("scope", "is_global", "scope_type"))
        modified_column = find_column(
            header, ("last_modified", "modified", "updated",
                     "last_updated"))
        for line_number, row in enumerate(reader, start=2):
            if not row or all(not cell.strip() for cell in row):
                continue
            if len(row) != len(header):
                findings.append(Finding(
                    "row %d" % line_number, "malformed-row", "error",
                    "row has %d fields but the header has %d, "
                    "so the row was skipped" % (len(row), len(header))))
                continue
            cells = dict(zip(header, (cell.strip() for cell in row)))
            attribute_name = cells[attribute_column]
            if not attribute_name:
                findings.append(Finding(
                    "row %d" % line_number, "missing-attribute",
                    "error",
                    "attribute_name is empty, so the row cannot "
                    "be assigned to an attribute and was skipped"))
                continue
            attribute_key = normalize_name(attribute_name)
            attribute = attributes.get(attribute_key)
            if attribute is None:
                attribute = {"name": attribute_name,
                             "terms": [],
                             "has_terms": False}
                attributes[attribute_key] = attribute
            term_name = cells[term_column]
            if not term_name:
                findings.append(Finding(
                    attribute_name, "empty-term-name", "error",
                    "the row has an attribute but no term, so "
                    "it defines no term"))
                continue
            attribute["has_terms"] = True
            term = {"attribute": attribute_name,
                    "attribute_key": attribute_key,
                    "term": term_name,
                    "term_key": normalize_name(term_name),
                    "slug": (cells[slug_column]
                             if slug_column else ""),
                    "product_count": None,
                    "visible": None,
                    "variation": None,
                    "scope": None,
                    "last_modified": None,
                    "line": line_number}
            if count_column is not None:
                raw = cells[count_column]
                count, valid = parse_count(raw)
                if not valid:
                    findings.append(Finding(
                        attribute_name, "invalid-product-count",
                        "error",
                        "product_count %r for term %r is not a "
                        "valid non-negative whole number, so the "
                        "term was left out of the product totals"
                        % (raw, term_name)))
                elif count is None:
                    findings.append(Finding(
                        attribute_name, "missing-product-count",
                        "warning",
                        "product_count is empty for term %r, so "
                        "the term was left out of the product "
                        "totals" % term_name))
                else:
                    term["product_count"] = count
            if visible_column is not None:
                value, valid = parse_flag(cells[visible_column])
                if not valid:
                    findings.append(Finding(
                        attribute_name, "invalid-flag", "error",
                        "visible %r for term %r is not a yes or "
                        "no value"
                        % (cells[visible_column], term_name)))
                else:
                    term["visible"] = value
            if variation_column is not None:
                value, valid = parse_flag(cells[variation_column])
                if not valid:
                    findings.append(Finding(
                        attribute_name, "invalid-flag", "error",
                        "variation %r for term %r is not a yes "
                        "or no value"
                        % (cells[variation_column], term_name)))
                else:
                    term["variation"] = value
            if scope_column is not None:
                scope, valid = parse_scope(cells[scope_column])
                if not valid:
                    findings.append(Finding(
                        attribute_name, "invalid-scope", "error",
                        "scope %r for term %r is not global or "
                        "per-product"
                        % (cells[scope_column], term_name)))
                elif scope is None:
                    findings.append(Finding(
                        attribute_name, "missing-scope", "warning",
                        "scope is empty for term %r, so the term "
                        "was treated as global" % term_name))
                else:
                    term["scope"] = scope
            if slug_column is not None:
                if not term["slug"]:
                    findings.append(Finding(
                        attribute_name, "missing-slug", "warning",
                        "slug is empty for term %r, so the term "
                        "has no URL slug" % term_name))
                elif not SLUG_PATTERN.match(term["slug"]):
                    findings.append(Finding(
                        attribute_name, "invalid-slug", "error",
                        "slug %r for term %r is not a lowercase "
                        "hyphenated slug"
                        % (term["slug"], term_name)))
            if modified_column is not None:
                raw = cells[modified_column]
                if raw:
                    parsed = parse_timestamp(raw)
                    if parsed is None:
                        findings.append(Finding(
                            attribute_name, "invalid-date", "error",
                            "last_modified %r for term %r is not "
                            "a readable date" % (raw, term_name)))
                    else:
                        term["last_modified"] = parsed
            attribute["terms"].append(term)
            terms.append(term)
    return terms, attributes, findings


def audit(terms, attributes, as_of, min_products=0):
    """Audit parsed terms and attributes, return findings.

    At most one count finding is reported per term: an
    empty term with no products, else a term used on
    exactly one product, else a term below --min-products.
    A term whose count is missing or invalid gets no
    count finding, because the count is unknown.
    """
    findings = []
    for attribute in attributes.values():
        if not attribute["has_terms"]:
            findings.append(Finding(
                attribute["name"], "attribute-no-terms", "error",
                "attribute has no terms at all, so it adds "
                "nothing to the catalog and should be removed"))
        if any(term["scope"] == "per-product"
               for term in attribute["terms"]):
            findings.append(Finding(
                attribute["name"], "per-product-attribute",
                "warning",
                "attribute is defined per product instead of "
                "shared globally, so the same terms are "
                "recreated on every product"))
    seen_names = {}
    seen_slugs = {}
    for term in terms:
        attribute_name = term["attribute"]
        name_key = (term["attribute_key"], term["term_key"])
        if name_key in seen_names:
            first = seen_names[name_key]
            findings.append(Finding(
                attribute_name, "duplicate-term", "error",
                "term %r duplicates term %r (same name ignoring "
                "case, separators, and plurals), so customers "
                "see the same choice twice"
                % (term["term"], first["term"])))
            if term["slug"] and first["slug"] \
                    and term["slug"] != first["slug"]:
                findings.append(Finding(
                    attribute_name, "inconsistent-slug", "error",
                    "term %r uses slug %r but the same term "
                    "already uses slug %r, so the two spellings "
                    "point at different URLs"
                    % (term["term"], term["slug"],
                       first["slug"])))
        else:
            seen_names[name_key] = term
        if term["slug"]:
            slug_key = (term["attribute_key"], term["slug"])
            if slug_key in seen_slugs:
                first = seen_slugs[slug_key]
                if first["term_key"] != term["term_key"]:
                    findings.append(Finding(
                        attribute_name, "duplicate-slug", "error",
                        "slug %r is already used by term %r, so "
                        "two different terms share one URL slug"
                        % (term["slug"], first["term"])))
            else:
                seen_slugs[slug_key] = term
        count = term["product_count"]
        if count is not None:
            if count == 0:
                findings.append(Finding(
                    attribute_name, "empty-term", "error",
                    "term %r is used on no products, so it is "
                    "dead weight in the catalog" % term["term"]))
            elif count == 1:
                findings.append(Finding(
                    attribute_name, "single-product-term",
                    "warning",
                    "term %r is used on exactly one product, so "
                    "it may not be worth a shared term"
                    % term["term"]))
            elif min_products > 1 and count < min_products:
                findings.append(Finding(
                    attribute_name, "below-min-products",
                    "warning",
                    "term %r is used on %d products, below the "
                    "minimum of %d" % (term["term"], count,
                                       min_products)))
        modified = term["last_modified"]
        if modified is not None:
            if modified > as_of:
                findings.append(Finding(
                    attribute_name, "future-date", "error",
                    "last_modified %s for term %r is after the "
                    "as-of date %s, so the date cannot be right"
                    % (fmt_date(modified), term["term"],
                       fmt_date(as_of))))
            elif (as_of - modified).days > STALE_DAYS:
                findings.append(Finding(
                    attribute_name, "stale-term", "warning",
                    "term %r was last modified %s, over a year "
                    "before the as-of date %s, so it may be "
                    "abandoned" % (term["term"],
                                   fmt_date(modified),
                                   fmt_date(as_of))))
    return findings


def attribute_row(attribute):
    """Return the per-attribute table row for one attribute."""
    terms = attribute["terms"]
    total = sum(term["product_count"] for term in terms
                if term["product_count"] is not None)
    empty = sum(1 for term in terms
                if term["product_count"] == 0)
    single = sum(1 for term in terms
                 if term["product_count"] == 1)
    scope = "per-product" if any(
        term["scope"] == "per-product" for term in terms) \
        else "global"
    return {"attribute": attribute["name"],
            "scope": scope,
            "terms": len(terms),
            "products": total,
            "empty_terms": empty,
            "single_product_terms": single}


def summarize(terms, attributes, findings):
    """Return the summary counts and per-attribute rows."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    total_products = sum(
        term["product_count"] for term in terms
        if term["product_count"] is not None)
    rows = [attribute_row(attribute)
            for attribute in attributes.values()]
    return {"attributes": len(attributes),
            "terms": len(terms),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "duplicate_terms": sum(
                1 for item in findings
                if item.rule == "duplicate-term"),
            "empty_terms": sum(
                1 for item in findings if item.rule == "empty-term"),
            "inconsistent_slugs": sum(
                1 for item in findings
                if item.rule == "inconsistent-slug"),
            "per_product_attributes": sum(
                1 for item in findings
                if item.rule == "per-product-attribute"),
            "single_product_terms": sum(
                1 for item in findings
                if item.rule == "single-product-term"),
            "attributes_with_no_terms": sum(
                1 for item in findings
                if item.rule == "attribute-no-terms"),
            "total_products": total_products,
            "per_attribute": rows}


def render_top_attributes(attributes, findings):
    """Render the three attributes with the most findings."""
    counts = {}
    for finding in findings:
        if finding.rule in ("malformed-row", "missing-attribute"):
            continue
        key = normalize_name(finding.attribute)
        if key not in attributes:
            continue
        row = counts.setdefault(key, {"errors": 0, "warnings": 0})
        if finding.severity == "error":
            row["errors"] += 1
        elif finding.severity == "warning":
            row["warnings"] += 1
    rows = [(attributes[key]["name"], row["errors"] + row["warnings"],
             row["errors"], row["warnings"])
            for key, row in counts.items()]
    rows.sort(key=lambda row: (-row[1], row[0].casefold(), row[0]))
    if not rows:
        return []
    width = max([len("attribute")] + [len(row[0]) for row in rows[:3]])
    lines = ["", "Attributes with the most findings:",
             "%-*s %8s %6s %8s"
             % (width, "attribute", "findings", "errors", "warnings")]
    lines.extend("%-*s %8d %6d %8d" % (width, *row) for row in rows[:3])
    return lines


def render_text(terms, attributes, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Attributes: %(attributes)d, terms: %(terms)d, "
                 "findings: %(findings)d, errors: %(errors)d, "
                 "warnings: %(warnings)d" % summary)
    lines.append("Total products: %(total_products)d"
                 % summary)
    most_empty = min(summary["per_attribute"],
                     key=lambda row: (-row["empty_terms"],
                                      row["attribute"]),
                     default=None)
    if most_empty is not None and most_empty["empty_terms"]:
        count = most_empty["empty_terms"]
        lines.append("Most empty terms: %s (%d empty %s)"
                     % (most_empty["attribute"], count,
                        "term" if count == 1 else "terms"))
    lines.append("Duplicate terms: %(duplicate_terms)d, empty "
                 "terms: %(empty_terms)d, inconsistent slugs: "
                 "%(inconsistent_slugs)d, per-product attributes: "
                 "%(per_product_attributes)d, single-product "
                 "terms: %(single_product_terms)d, attributes "
                 "with no terms: %(attributes_with_no_terms)d"
                 % summary)
    lines.append("")
    lines.append("Per-attribute term table:")
    lines.append("%-12s %-11s %5s %8s %5s %6s"
                 % ("attribute", "scope", "terms", "products",
                    "empty", "single"))
    for row in summary["per_attribute"]:
        lines.append("%-12s %-11s %5d %8d %5d %6d"
                     % (row["attribute"][:12], row["scope"],
                        row["terms"], row["products"],
                        row["empty_terms"],
                        row["single_product_terms"]))
    lines.extend(render_top_attributes(attributes, findings))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All attributes clean.")
    return "\n".join(lines) + "\n"


def render_json(terms, attributes, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def write_merge_suggestions(path, terms):
    """Write one row per duplicate group, keeping its first spelling."""
    groups = {}
    for term in terms:
        key = (term["attribute_key"], term["term_key"])
        groups.setdefault(key, []).append(term)

    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["attribute", "canonical_term", "duplicate_terms", "slugs_to_merge"])
        for group in groups.values():
            if len(group) < 2:
                continue
            first = group[0]
            duplicates = group[1:]
            names = dict.fromkeys(term["term"] for term in duplicates)
            slugs = dict.fromkeys(term["slug"] for term in duplicates
                                  if term["slug"] and term["slug"] != first["slug"])
            writer.writerow([first["attribute"], first["term"],
                             "; ".join(names), "; ".join(slugs)])


def same_file(left, right):
    if os.path.realpath(left) == os.path.realpath(right):
        return True
    return os.path.exists(left) and os.path.exists(right) and os.path.samefile(left, right)


def parse_min_products(text):
    """Parse a --min-products argument, or raise a usage error."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not a valid whole number" % text)
    if value < 0:
        raise argparse.ArgumentTypeError(
            "value must be at least 0")
    return value


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="woo-attribute-doctor",
        description="Audit a WooCommerce product attributes "
                    "CSV export for duplicate terms, empty "
                    "terms, attributes defined per product "
                    "instead of shared globally, inconsistent "
                    "slugs, attributes with no terms, and terms "
                    "used on exactly one product.")
    parser.add_argument("csv_file",
                        help="WooCommerce attributes CSV to audit")
    parser.add_argument("--min-products", type=parse_min_products,
                        default=0,
                        help="minimum products a term should be "
                        "used on; terms used on more than one "
                        "but fewer than this many products are "
                        "flagged (default: 0, off)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare last modified "
                        "dates against, for example 2026-11-29 "
                        "(default: now)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on warnings")
    parser.add_argument("--suggest-merges", metavar="CSV",
                        help="write duplicate-term groups and their slugs to a CSV file")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    return parser


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    if args.as_of is None:
        as_of = datetime.now(timezone.utc)
    else:
        as_of = parse_timestamp(args.as_of)
        if as_of is None:
            print("error: --as-of %r is not a readable date"
                  % args.as_of, file=sys.stderr)
            return 2
    try:
        terms, attributes, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(terms, attributes, as_of,
                          min_products=args.min_products))
    summary = summarize(terms, attributes, findings)
    if args.json:
        report = render_json(terms, attributes, findings, summary)
    else:
        report = render_text(terms, attributes, findings, summary)
    if args.suggest_merges is not None:
        try:
            if same_file(args.suggest_merges, args.csv_file) or (
                    args.out is not None and same_file(args.suggest_merges, args.out)):
                print("error: merge suggestions need a separate output file", file=sys.stderr)
                return 2
            write_merge_suggestions(args.suggest_merges, terms)
        except OSError as exc:
            print("error: cannot write %s: %s" % (args.suggest_merges, exc), file=sys.stderr)
            return 2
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
