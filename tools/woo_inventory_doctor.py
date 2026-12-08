"""WooCommerce inventory audit CLI.

Reads a WooCommerce inventory/stock CSV export and audits every
product for the mistakes that quietly cost sales: stock gone
negative from overselling, stock that drifted because refunds
never restocked it, stock tracked at the wrong level (on the
variable parent instead of its variations, or not tracked on
a variation at all), duplicate SKUs, missing SKUs, products
published with zero stock, stock below the reorder point, and
malformed rows.

Overselling is the expensive one: WooCommerce lets an order
through when stock is wrong, and the store finds out from an
angry customer instead of from the dashboard. A refund that
never restocks the item is the quiet version of the same
problem: the shelf looks empty, the product looks dead, and
nobody notices for weeks. This tool is the offline audit: it
reads the exported CSV, flags every problem with a rule name
and a severity, prints a per-product summary and totals, and
never touches your store.

Each problem is a finding with a code, a rule name, a severity
(error or warning), and a message. Errors are the ones that
break selling or the data; warnings are patterns worth
investigating. --check exits 1 when any error is found, and
--strict also fails on warnings.

Zero dependencies, Python 3.10 or newer, standard library only.

Usage:
    python3 woo_inventory_doctor.py examples/inventory.csv
    python3 woo_inventory_doctor.py inventory.csv --json --check
"""

import argparse
import csv
import json
import sys
from datetime import date, datetime

__version__ = "1.0.0"

DEFAULT_REORDER_POINT = 0

VALID_TYPES = ("simple", "variable", "variation", "grouped",
               "external")
VALID_STATUSES = ("publish", "draft", "private", "pending")
VALID_STOCK_STATUSES = ("instock", "outofstock", "onbackorder")
MANAGE_TRUE = ("yes", "true", "1")
MANAGE_FALSE = ("no", "false", "0")

# Header names, normalised by lowercasing and stripping every
# character that is not a letter or digit, mapped to the field
# this tool uses. WooCommerce exports "Product ID", "SKU",
# "Stock Quantity" and "Stock Status"; a hand-built CSV may use
# the snake_case names instead. Both work.
HEADER_ALIASES = {
    "productid": "product_id",
    "product": "product_id",
    "id": "product_id",
    "sku": "sku",
    "productname": "product_name",
    "name": "product_name",
    "title": "product_name",
    "type": "type",
    "producttype": "type",
    "parentid": "parent_id",
    "parent": "parent_id",
    "status": "status",
    "productstatus": "status",
    "stockquantity": "stock_quantity",
    "stock": "stock_quantity",
    "quantity": "stock_quantity",
    "qty": "stock_quantity",
    "stockstatus": "stock_status",
    "managestock": "manage_stock",
    "reorderpoint": "reorder_point",
    "reorder": "reorder_point",
    "lowstockthreshold": "reorder_point",
    "laststockchange": "last_stock_change",
    "lastupdated": "last_stock_change",
    "updated": "last_stock_change",
}


class Finding:
    """One audit finding for one product or pattern."""

    def __init__(self, code, rule, severity, message):
        self.code = code
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"code": self.code, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.code, self.message)


def normalise_header(name):
    """Lowercase a header and strip every non-alphanumeric char."""
    return "".join(ch for ch in str(name).strip().lower()
                   if ch.isalnum())


def parse_int(value, field):
    """Parse an integer, or return None when blank.

    Raises ValueError on anything else.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        raise ValueError("%s is not a whole number: %r"
                         % (field, value))


def parse_manage_stock(value, field):
    """Parse a yes/no stock flag, or return None when blank.

    Returns True, False, or None. Raises ValueError on anything
    else.
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in MANAGE_TRUE:
        return True
    if text in MANAGE_FALSE:
        return False
    raise ValueError("%s is not yes or no: %r" % (field, value))


def parse_date(value, field):
    """Parse a YYYY-MM-DD date, or return None when blank.

    Raises ValueError on anything else.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("%s is not a YYYY-MM-DD date: %r"
                         % (field, value))


def audit_row(row, seen_ids, seen_skus, options):
    """Audit one product row and return its findings."""
    findings = []
    code = row.get("product_id", "").strip()
    label = code or "(no id)"

    def add(rule, severity, message):
        findings.append(Finding(label, rule, severity, message))

    if not code:
        add("missing-product-id", "error",
            "row has no product id, so the product cannot be "
            "identified")
    elif code in seen_ids:
        add("duplicate-product-id", "error",
            "product id %s is listed more than once" % code)
    else:
        seen_ids.add(code)

    sku = row.get("sku", "").strip()
    if not sku:
        add("missing-sku", "error",
            "product has no SKU, so it cannot be matched to "
            "orders or supplier lists")
    elif sku in seen_skus:
        add("duplicate-sku", "error",
            "SKU %s is used by more than one product" % sku)
    else:
        seen_skus.add(sku)

    name = row.get("product_name", "").strip()
    if not name:
        add("missing-product-name", "warning",
            "product has no name, so nobody can tell what it is")

    ptype = row.get("type", "").strip().lower()
    if ptype and ptype not in VALID_TYPES:
        add("invalid-type", "error",
            "product type %r is not one of %s"
            % (row.get("type", "").strip(),
               ", ".join(VALID_TYPES)))

    status = row.get("status", "").strip().lower()
    if status and status not in VALID_STATUSES:
        add("invalid-status", "error",
            "status %r is not one of %s"
            % (row.get("status", "").strip(),
               ", ".join(VALID_STATUSES)))

    stock_status = row.get("stock_status", "").strip().lower()
    if stock_status and stock_status not in VALID_STOCK_STATUSES:
        add("invalid-stock-status", "error",
            "stock status %r is not instock, outofstock, or "
            "onbackorder" % row.get("stock_status", "").strip())

    manage_stock = None
    try:
        manage_stock = parse_manage_stock(
            row.get("manage_stock"), "manage stock")
    except ValueError as exc:
        add("invalid-manage-stock", "error", str(exc))
    tracked = manage_stock is not False

    if ptype == "variable" and manage_stock is True:
        add("stock-at-parent-level", "error",
            "variable product tracks stock itself, but stock "
            "belongs on its variations")
    if ptype == "variation" and manage_stock is False:
        add("variation-not-tracked", "warning",
            "variation does not track stock, so its quantity "
            "is meaningless")

    quantity = None
    try:
        quantity = parse_int(row.get("stock_quantity"),
                             "stock quantity")
    except ValueError as exc:
        add("unparseable-quantity", "error", str(exc))
    if quantity is not None and quantity < 0:
        add("negative-stock", "error",
            "stock quantity %d is below zero, usually from "
            "overselling" % quantity)

    reorder = None
    try:
        reorder = parse_int(row.get("reorder_point"),
                            "reorder point")
    except ValueError as exc:
        add("invalid-reorder-point", "error", str(exc))
    if reorder is None:
        reorder = options["reorder_point"]
    if reorder is not None and reorder < 0:
        add("invalid-reorder-point", "error",
            "reorder point %d is below zero" % reorder)
        reorder = None

    as_of = options["as_of"]

    last_change = None
    try:
        last_change = parse_date(row.get("last_stock_change"),
                                 "last stock change")
    except ValueError as exc:
        add("invalid-date", "error", str(exc))
    if last_change is not None and last_change > as_of:
        add("future-date", "error",
            "last stock change %s is in the future"
            % last_change.isoformat())

    if quantity is not None and quantity == 0 \
            and status == "publish" and tracked:
        add("zero-stock-published", "error",
            "product is published with zero stock, so customers "
            "can find a product they cannot buy")
    if quantity is not None and reorder is not None \
            and reorder > 0 and quantity < reorder and tracked:
        add("below-reorder-point", "warning",
            "stock quantity %d is below the reorder point %d"
            % (quantity, reorder))
    if quantity is not None and stock_status in \
            VALID_STOCK_STATUSES and tracked:
        if quantity <= 0 and stock_status == "instock":
            add("stock-status-mismatch", "warning",
                "stock status is instock but the quantity is %d"
                % quantity)
        elif quantity > 0 and stock_status == "outofstock":
            add("stock-status-mismatch", "warning",
                "stock status is outofstock but the quantity "
                "is %d" % quantity)

    return findings, quantity, stock_status


def audit(rows, options):
    """Audit all product rows and return (findings, report)."""
    findings = []
    seen_ids = set()
    seen_skus = set()
    products = {}
    total_units = 0
    below_reorder = 0
    out_of_stock = 0
    zero_stock_published = 0
    for row in rows:
        row_findings, quantity, stock_status = audit_row(
            row, seen_ids, seen_skus, options)
        findings.extend(row_findings)
        code = row.get("product_id", "").strip() or "(no id)"
        entry = products.get(code)
        if entry is None:
            entry = {
                "product_id": code,
                "sku": row.get("sku", "").strip(),
                "name": row.get("product_name", "").strip(),
                "stock_quantity": quantity,
                "stock_status": stock_status,
                "errors": 0,
                "warnings": 0,
            }
            products[code] = entry
        for finding in row_findings:
            if finding.severity == "error":
                entry["errors"] += 1
            else:
                entry["warnings"] += 1
        if quantity is not None:
            total_units += quantity
        if any(f.rule == "below-reorder-point"
               for f in row_findings):
            below_reorder += 1
        if stock_status == "outofstock":
            out_of_stock += 1
        if any(f.rule == "zero-stock-published"
               for f in row_findings):
            zero_stock_published += 1
    report = {
        "products": len(rows),
        "per_product": [products[key] for key in products],
        "total_units": total_units,
        "below_reorder": below_reorder,
        "out_of_stock": out_of_stock,
        "zero_stock_published": zero_stock_published,
    }
    return findings, report


def summarize(findings, report):
    """Build the summary dict from findings and the report."""
    errors = sum(1 for f in findings if f.severity == "error")
    warnings = sum(1 for f in findings if f.severity == "warning")
    summary = {
        "products": report["products"],
        "findings": len(findings),
        "errors": errors,
        "warnings": warnings,
        "total_units": report["total_units"],
        "below_reorder": report["below_reorder"],
        "out_of_stock": report["out_of_stock"],
        "zero_stock_published": report["zero_stock_published"],
    }
    return summary


def format_text(findings, report, summary):
    """Render the audit as human-readable text."""
    lines = []
    for finding in findings:
        lines.append(str(finding))
    lines.append("")
    lines.append("Products:")
    for entry in report["per_product"]:
        if entry["errors"] == 0 and entry["warnings"] == 0:
            state = "clean"
        else:
            parts = []
            if entry["errors"]:
                parts.append("%d error%s"
                             % (entry["errors"],
                                "s" if entry["errors"] != 1 else ""))
            if entry["warnings"]:
                parts.append("%d warning%s"
                             % (entry["warnings"],
                                "s" if entry["warnings"] != 1
                                else ""))
            state = ", ".join(parts)
        quantity = entry["stock_quantity"]
        quantity_text = ("?" if quantity is None
                         else str(quantity))
        lines.append("  %-12s %-14s qty %-5s %-11s %s"
                     % (entry["product_id"], entry["sku"],
                        quantity_text,
                        entry["stock_status"] or "-",
                        state))
    lines.append("")
    lines.append("Total units on hand: %d" % summary["total_units"])
    lines.append("Products below reorder point: %d"
                 % summary["below_reorder"])
    lines.append("Products out of stock: %d"
                 % summary["out_of_stock"])
    lines.append("Zero-stock published products: %d"
                 % summary["zero_stock_published"])
    lines.append("")
    lines.append("Products: %d, findings: %d, errors: %d, "
                 "warnings: %d" % (summary["products"],
                                   summary["findings"],
                                   summary["errors"],
                                   summary["warnings"]))
    if summary["errors"] == 0 and summary["warnings"] == 0:
        lines.append("All products clean.")
    return "\n".join(lines) + "\n"


def format_json(findings, report, summary):
    """Render the audit as JSON."""
    payload = {
        "summary": summary,
        "per_product": report["per_product"],
        "findings": [f.as_dict() for f in findings],
    }
    return json.dumps(payload, indent=2) + "\n"


def read_csv(path, aliases=None):
    """Read a CSV file, normalising headers via the alias map."""
    aliases = aliases or HEADER_ALIASES
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return []
        mapped = {}
        for name in reader.fieldnames:
            if name is None:
                continue
            mapped[name] = aliases.get(normalise_header(name),
                                       normalise_header(name))
        rows = []
        for raw in reader:
            row = {}
            for name, value in raw.items():
                if name is None:
                    continue
                row[mapped[name]] = "" if value is None else value
            rows.append(row)
        return rows


def parse_args(argv):
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="Audit a WooCommerce inventory CSV export "
                    "for stock problems.")
    parser.add_argument("file",
                        help="CSV file of products to audit")
    parser.add_argument("--reorder-point", type=int,
                        default=DEFAULT_REORDER_POINT,
                        help="reorder point used when a row has "
                             "none of its own (default: 0)")
    parser.add_argument("--as-of", default=None,
                        help="reference date YYYY-MM-DD for "
                             "future-date checks (default: today)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on "
                             "warnings")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    return parser.parse_args(argv)


def main(argv=None):
    """Run the audit and return the process exit code."""
    args = parse_args(argv)
    try:
        as_of = date.today()
        if args.as_of:
            as_of = datetime.strptime(args.as_of,
                                      "%Y-%m-%d").date()
    except ValueError:
        print("error: --as-of must be a YYYY-MM-DD date",
              file=sys.stderr)
        return 2
    try:
        rows = read_csv(args.file)
    except FileNotFoundError:
        print("error: file not found: %s" % args.file,
              file=sys.stderr)
        return 2
    except OSError as exc:
        print("error: cannot read %s: %s" % (args.file, exc),
              file=sys.stderr)
        return 2
    if not rows:
        print("error: no data rows in %s" % args.file,
              file=sys.stderr)
        return 2
    if "product_id" not in rows[0]:
        print("error: no product id column found in %s"
              % args.file, file=sys.stderr)
        return 2
    options = {
        "reorder_point": args.reorder_point,
        "as_of": as_of,
    }
    findings, report = audit(rows, options)
    summary = summarize(findings, report)
    if args.json:
        output = format_json(findings, report, summary)
    else:
        output = format_text(findings, report, summary)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(output)
        except OSError as exc:
            print("error: cannot write %s: %s" % (args.out, exc),
                  file=sys.stderr)
            return 2
    else:
        sys.stdout.write(output)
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
