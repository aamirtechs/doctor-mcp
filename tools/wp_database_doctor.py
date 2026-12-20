"""WordPress database tables audit CLI.

Reads a WordPress database tables CSV export (one row
per table: table name, rows, data size MB, index size
MB, overhead MB, engine InnoDB or MyISAM, collation,
last checked or optimized date, plugin owner) and
audits it for the table problems that WordPress
database cleanup guides flag: tables over a size
cap, tables with overhead above a cap, MyISAM
tables, orphaned tables whose name prefix matches
no active plugin, tables with zero rows but size
above a cap, tables not optimized in a long time,
missing core tables from the WordPress 12-table
default set, duplicate table prefixes, tables
whose collation differs from the site default,
plus bad data such as malformed rows, missing
table names, bad row counts, bad sizes, and
unreadable dates, with a largest-tables table
ranked by total size and a total database size
summary.

WordPress powers about 39 percent of all websites,
and a default install has 12 tables, but a store
with a page builder, an SEO plugin, a form plugin,
and a backup plugin can easily have 40, and the
cleanup guides flag orphaned postmeta rows,
expired transients, and WooCommerce Action
Scheduler tables as the quiet growers. A single
2 MB autoloaded option is worse than a 2 MB
rarely queried table because it loads on every
request, and the same logic applies at the table
level: a bloated postmeta or sessions table slows
every page, while a leftover table from a removed
plugin just sits there taking up backup space.
WP-Optimize and WP-Sweep clean tables live inside
WordPress, WP-CLI lists table sizes but never
judges them, and wp-autoload-doctor covers
wp_options rows while wp-revision-doctor covers
revisions, neither covering the whole table
inventory, so this tool audits the tables export
offline, before anything is deleted, and ranks
which tables to look at first.

Each problem is a finding with a subject (a table
name or a row number), a rule name, a severity
(error or warning), and a message. Errors are
oversized tables, MyISAM tables, orphaned tables,
tables with zero rows but size above the cap,
missing core tables, duplicate table prefixes,
and bad data; warnings are overhead above the
cap, stale tables, and collation mismatches.
--check exits 1 when any error is found, and
--strict also fails on warnings.

The WordPress 12-table default set is wp_posts,
wp_postmeta, wp_comments, wp_commentmeta,
wp_terms, wp_term_taxonomy, wp_term_relationships,
wp_termmeta, wp_users, wp_usermeta, wp_options,
and wp_links, from a default WordPress install.

Judgment calls, all documented here and in the
README and CHANGELOG:

* Total size is data size plus index size.
  Overhead is not part of the total, since
  overhead is space already allocated but
  unused. The oversized check compares the
  total against --max-table-mb (default 100),
  so a table totalling exactly 100 MB passes
  and 100.01 fails.
* The overhead check compares the overhead
  column against --max-overhead-mb (default
  10), so exactly 10 MB passes and 10.01
  warns.
* A MyISAM table is an error: MyISAM has no
  crash recovery and locks the whole table on
  writes. Any other non-blank engine value is
  accepted without a finding, and a blank
  engine skips the check.
* An orphaned table is a non-core table whose
  name prefix and whose plugin owner both
  match no entry in the --active-plugins file.
  The check is skipped, not failed, when no
  --active-plugins file is given. The site
  prefix is auto-detected as the most common
  prefix of the core tables in the export,
  default wp_, unless --prefix is given, in
  which case that value is used as-is
  (including its trailing underscore) instead
  of auto-detection everywhere the prefix is
  used, and a table's plugin prefix is
  the first segment after the site prefix, so
  wp_woocommerce_sessions has prefix
  woocommerce. Matching is normalized
  (lowercased, separators removed): a value
  matches an entry when they are equal, when
  the entry starts with the value, when the
  value starts with the entry, or when the
  value equals one token of the entry, so
  prefix rank matches entry rank-math and
  owner Yoast SEO matches entry yoast-seo.
  One built-in alias exists: prefix wc matches
  entry woocommerce, since WooCommerce creates
  both wp_woocommerce_* and wp_wc_* tables and
  wc is not a string prefix of woocommerce. Any
  other short prefix must be listed under its
  own name in the active plugins file. A table
  whose plugin owner is WordPress core is
  never orphaned. A missing or unreadable
  --active-plugins file is an error, exit
  code 2.
* An empty-but-large table is a table with
  zero rows and a total size above a fixed
  1 MB, so zero rows and exactly 1 MB passes
  and 1.01 fails, and zero rows with 0 MB
  passes. The threshold is fixed in this
  version; a --empty-large-mb flag is a
  seeded good first issue.
* A stale table is a table whose last
  optimized date is more than --stale-days
  (default 180) days before --as-of, so a
  table optimized exactly 180 days before
  --as-of passes and one optimized 181 days
  before warns. A table with no optimized
  date recorded is never flagged here, and a
  table optimized after --as-of is not stale.
* A core table is present when its name equals
  the site prefix plus its suffix, so a site on
  a custom prefix still passes the missing-core
  check: mysite_posts counts as wp_posts. A
  table that merely ends in a core suffix does
  not count: wp_yoast_seo_links is not wp_links
  and wp_backup_posts is not wp_posts. One error
  is reported per missing core table,
  attributed to the database rather than to
  any one table, and named by its canonical
  wp_ name. The check assumes a full tables
  export; a partial export reports the tables
  it does not contain.
* A duplicate prefix is two tables with the
  same core suffix under different prefixes,
  for example wp_posts and wp_backup_posts,
  which usually means a leftover copy from a
  prefix change or a second install in the
  same database. One error is reported per
  extra table, naming the table it duplicates
  and the second prefix. Multisite blog
  tables such as wp_2_posts are excluded,
  since they share the site prefix plus a
  blog id and are meant to be there.
* A collation mismatch is a warning when a
  table's collation differs from
  --site-collation (default
  utf8mb4_unicode_ci), compared
  case-insensitively. A blank collation skips
  the check.
* Rows with the wrong number of fields, no
  table name, a row count that is not a whole
  number, a data, index, or overhead size
  that is not a number, a negative row count
  or size, or an unreadable last optimized
  date are reported as bad-data errors and
  skipped, one finding each, so one bad row
  never crashes the run. A row with a blank
  row count or size is a bad-data error.
* Only the table column is required. The
  other columns are optional, and the checks
  that need a missing column are skipped.
* --as-of is the audit reference time. A
  date-only value means midnight UTC at the
  start of that day, so use the day after
  your last export date, for example --as-of
  2026-12-06 for an export ending 2026-12-05.
* Dates are parsed defensively: ISO 8601 with
  or without a timezone, plus common
  day/month/year forms. A naive date is read
  as UTC.
* Findings attach to one table: oversized,
  overhead, myisam, orphaned, empty-large,
  stale, duplicate-prefix, and
  collation-mismatch attach to the table name;
  missing-core findings attach to the
  database and appear in no table row;
  bad-data findings attach to the row number
  and appear in no table row. Two tables
  sharing one name keep separate table rows,
  each with its own findings.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 wp_database_doctor.py examples/sample.csv --active-plugins examples/active-plugins.txt
    python3 wp_database_doctor.py tables.csv --as-of 2026-12-06
    python3 wp_database_doctor.py tables.csv --json --check
    cat tables.csv | python3 wp_database_doctor.py
"""

import argparse
import csv
import json
import re
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_MAX_TABLE_MB = 100.0
DEFAULT_MAX_OVERHEAD_MB = 10.0
DEFAULT_STALE_DAYS = 180
DEFAULT_SITE_COLLATION = "utf8mb4_unicode_ci"
EMPTY_LARGE_MB = 1.0

# The WordPress 12-table default set, from a default
# WordPress install.
CORE_TABLES = (
    "wp_posts", "wp_postmeta", "wp_comments",
    "wp_commentmeta", "wp_terms", "wp_term_taxonomy",
    "wp_term_relationships", "wp_termmeta", "wp_users",
    "wp_usermeta", "wp_options", "wp_links")

# Core suffixes, longest first, so wp_term_taxonomy
# matches its own suffix before any shorter one.
CORE_SUFFIXES = sorted(
    (name[3:] for name in CORE_TABLES),
    key=len, reverse=True)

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

CORE_OWNERS = ("wordpresscore", "core", "wordpress")

# Short table prefixes that do not spell out their
# plugin slug. WooCommerce is the one case worth
# special casing: it creates both wp_woocommerce_*
# and wp_wc_* tables, so prefix wc matches entry
# woocommerce even though wc is not a string prefix
# of it. Any other short prefix must be listed
# under its own name in the active plugins file.
PLUGIN_PREFIX_ALIASES = {"wc": "woocommerce"}


class Finding:
    """One audit finding for one table or row."""

    def __init__(self, subject, rule, severity, message, line=None):
        self.subject = subject
        self.rule = rule
        self.severity = severity
        self.message = message
        self.line = line

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"subject": self.subject, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.subject, self.message)


def parse_date(text):
    """Parse a date string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a trailing
    Z is handled), plus a few common export formats. A
    naive date is read as UTC. Returns None for an empty
    string or a value that matches no known format, so
    callers can report it instead of crashing.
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


def parse_positive_float_arg(text):
    """Parse a positive floating point CLI argument."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not a valid number" % text)
    if value <= 0:
        raise argparse.ArgumentTypeError(
            "value must be greater than 0")
    return value


def parse_nonneg_float_arg(text):
    """Parse a non-negative floating point CLI argument."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not a valid number" % text)
    if value < 0:
        raise argparse.ArgumentTypeError(
            "value must not be negative")
    return value


def parse_nonneg_int_arg(text):
    """Parse a non-negative integer CLI argument."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not a valid whole number" % text)
    if value < 0:
        raise argparse.ArgumentTypeError(
            "value must not be negative")
    return value


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def truncate(text, width):
    """Shorten text to width characters, with an ellipsis."""
    if len(text) <= width:
        return text
    return text[:width - 3] + "..."


def format_mb(value):
    """Format an MB value without trailing zeros."""
    if value is None:
        return "-"
    return ("%.2f" % value).rstrip("0").rstrip(".")


def parse_row_count(text):
    """Parse a row count into a whole number, or None.

    Returns None for a blank value, a value that is
    not a whole number, or a negative value, so the
    caller can report it instead of crashing.
    """
    if text is None:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    try:
        value = int(stripped)
    except ValueError:
        return None
    if value < 0:
        return None
    return value


def parse_size(text):
    """Parse an MB size into a float, or None.

    Returns None for a blank value, a value that is
    not a number, or a negative value, so the caller
    can report it instead of crashing.
    """
    if text is None:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    try:
        value = float(stripped)
    except ValueError:
        return None
    if value < 0:
        return None
    return value


def core_suffix_of(name):
    """Return the core suffix a table name ends with, or None.

    Compared case-insensitively, so MYSITE_POSTS
    counts as a posts table.
    """
    lowered = name.lower()
    for suffix in CORE_SUFFIXES:
        if lowered.endswith("_" + suffix):
            return suffix
    return None


def is_core_table(name, site_prefix):
    """Return True when a table is one of the 12 core tables.

    The name must equal the site prefix plus the
    core suffix, so wp_backup_posts and
    wp_yoast_seo_links are not core tables even
    though they end in a core suffix.
    """
    suffix = core_suffix_of(name)
    if suffix is None:
        return False
    return (core_prefix_of(name, suffix).lower()
            == site_prefix.lower())


def core_prefix_of(name, suffix):
    """Return the prefix of a core table, for example wp_."""
    return name[:-(len(suffix) + 1)] + "_"


def detect_site_prefix(tables):
    """Detect the site table prefix from the core tables.

    The most common core prefix in the export wins;
    with no core table at all the default is wp_.
    """
    counts = {}
    order = []
    for table in tables:
        suffix = core_suffix_of(table["name"])
        if suffix is None:
            continue
        prefix = core_prefix_of(table["name"], suffix)
        if prefix not in counts:
            counts[prefix] = 0
            order.append(prefix)
        counts[prefix] += 1
    if not counts:
        return "wp_"
    best = order[0]
    for prefix in order:
        if counts[prefix] > counts[best]:
            best = prefix
    return best


def resolve_site_prefix(tables, site_prefix=None, prefix=None):
    """Return the effective site table prefix.

    An explicitly given prefix (the --prefix flag,
    passed as prefix or site_prefix) is used as-is,
    including its trailing underscore, instead of
    auto-detection. With neither given, the prefix
    is auto-detected from the core tables.
    """
    if prefix is not None:
        return prefix
    if site_prefix is not None:
        return site_prefix
    return detect_site_prefix(tables)


def is_multisite_prefix(prefix, site_prefix):
    """Return True when a prefix is a multisite blog prefix.

    A multisite blog table such as wp_2_posts uses
    the site prefix plus a blog id, and is meant to
    be there, so it is never a duplicate prefix.
    """
    if not prefix.startswith(site_prefix):
        return False
    rest = prefix[len(site_prefix):]
    return (len(rest) > 1 and rest.endswith("_")
            and rest[:-1].isdigit())


def plugin_prefix_of(name, site_prefix):
    """Return the plugin prefix of a table name.

    The site prefix is stripped first, then the
    first segment up to the next underscore is the
    plugin prefix, so wp_woocommerce_sessions gives
    woocommerce and wp_backup_posts gives backup.
    """
    remainder = name
    if remainder.lower().startswith(site_prefix.lower()):
        remainder = remainder[len(site_prefix):]
    return remainder.split("_", 1)[0]


def normalize_plugin_name(text):
    """Normalize a plugin name for comparison."""
    return "".join(ch for ch in text.strip().lower()
                   if ch.isalnum())


def plugin_tokens(text):
    """Split a plugin name into lowercase tokens."""
    return [token for token in
            re.split(r"[^a-z0-9]+", text.strip().lower())
            if token]


def matches_plugin(value, entry):
    """Return True when a value matches an active plugin entry.

    Normalized comparison: equal after lowercasing
    and removing separators, the entry starting with
    the value, the value starting with the entry, or
    the value equal to one token of the entry. Values
    shorter than 2 characters only match exactly, so
    a one-letter prefix never matches by prefix. A
    known short prefix is also tried under its full
    plugin name, so wc matches woocommerce.
    """
    if not value or not entry:
        return False
    norm_value = normalize_plugin_name(value)
    norm_entry = normalize_plugin_name(entry)
    if not norm_value or not norm_entry:
        return False
    candidates = [norm_value]
    if norm_value in PLUGIN_PREFIX_ALIASES:
        candidates.append(normalize_plugin_name(
            PLUGIN_PREFIX_ALIASES[norm_value]))
    for candidate in candidates:
        if candidate == norm_entry:
            return True
        if (len(candidate) >= 2
                and norm_entry.startswith(candidate)):
            return True
        if (len(norm_entry) >= 2
                and candidate.startswith(norm_entry)):
            return True
        if candidate in plugin_tokens(entry):
            return True
    return False


def load_active_plugins(path):
    """Load an active plugins file, one plugin per line.

    Blank lines and lines starting with # are
    ignored. Raises ValueError when the file cannot
    be read.
    """
    try:
        with open(path, encoding="utf-8-sig") as handle:
            entries = []
            for line in handle:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                entries.append(stripped)
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    return entries


def parse_csv(handle):
    """Parse a WordPress database tables CSV export.

    Returns (tables, findings). Each table is a dict
    with the name, row count, data, index, and
    overhead sizes in MB, engine, collation, last
    optimized date, plugin owner, and file line
    number. Rows with the wrong number of fields,
    no table name, a row count that is not a whole
    number, a size that is not a number, a negative
    row count or size, or an unreadable last
    optimized date are reported as errors and
    skipped, never a crash. A UTF-8 BOM header is
    handled. Extra columns are ignored. Only the
    table column is required; the other columns are
    optional, and the checks that need a missing
    column are skipped.
    """
    findings = []
    tables = []
    reader = csv.reader(handle)
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("input is empty, no header row found")
    except csv.Error as exc:
        raise ValueError("input is not a readable CSV file: %s" % exc)
    header = [name.strip().lstrip("\ufeff") for name in header]
    table_column = find_column(
        header, ("table", "table_name", "name"))
    rows_column = find_column(
        header, ("rows", "row_count", "row count"))
    data_column = find_column(
        header, ("data_mb", "data_size_mb", "data size",
                 "data_size", "data"))
    index_column = find_column(
        header, ("index_mb", "index_size_mb", "index size",
                 "index_size", "index"))
    overhead_column = find_column(
        header, ("overhead_mb", "overhead"))
    engine_column = find_column(header, ("engine",))
    collation_column = find_column(header, ("collation",))
    optimized_column = find_column(
        header, ("last_optimized", "optimized",
                 "last_checked", "last optimized",
                 "last checked", "optimized_date",
                 "checked_date", "last_optimized_date"))
    owner_column = find_column(
        header, ("plugin_owner", "plugin", "owner"))
    if table_column is None:
        raise ValueError(
            "input has no table column (header is: %s)"
            % ", ".join(header))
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
        subject = "row %d" % line_number
        name = cells[table_column]
        if not name:
            findings.append(Finding(
                subject, "missing-table", "error",
                "row has no table name, so it was skipped"))
            continue
        row_count = None
        if rows_column is not None:
            row_count = parse_row_count(cells[rows_column])
            if row_count is None:
                findings.append(Finding(
                    subject, "invalid-rows", "error",
                    "rows %r is not a whole number, so the "
                    "row was skipped" % cells[rows_column]))
                continue
        data_mb = None
        if data_column is not None:
            data_mb = parse_size(cells[data_column])
            if data_mb is None:
                findings.append(Finding(
                    subject, "invalid-data-size", "error",
                    "data size %r is not a number, so the "
                    "row was skipped" % cells[data_column]))
                continue
        index_mb = None
        if index_column is not None:
            index_mb = parse_size(cells[index_column])
            if index_mb is None:
                findings.append(Finding(
                    subject, "invalid-index-size", "error",
                    "index size %r is not a number, so the "
                    "row was skipped" % cells[index_column]))
                continue
        overhead_mb = None
        if overhead_column is not None:
            overhead_mb = parse_size(cells[overhead_column])
            if overhead_mb is None:
                findings.append(Finding(
                    subject, "invalid-overhead", "error",
                    "overhead %r is not a number, so the "
                    "row was skipped" % cells[overhead_column]))
                continue
        optimized = None
        if optimized_column is not None:
            raw_optimized = cells[optimized_column]
            if raw_optimized:
                optimized = parse_date(raw_optimized)
                if optimized is None:
                    findings.append(Finding(
                        subject, "invalid-optimized-date", "error",
                        "last optimized date %r is not a "
                        "readable date, so the row was skipped"
                        % raw_optimized))
                    continue
        tables.append({
            "name": name,
            "rows": row_count,
            "data_mb": data_mb,
            "index_mb": index_mb,
            "overhead_mb": overhead_mb,
            "engine": (cells[engine_column]
                       if engine_column else ""),
            "collation": (cells[collation_column]
                          if collation_column else ""),
            "optimized": optimized,
            "owner": (cells[owner_column]
                      if owner_column else ""),
            "line": line_number})
    return tables, findings


def total_size(table):
    """Return the total size of a table in MB, or None.

    Total size is data size plus index size.
    Overhead is not part of the total.
    """
    if table["data_mb"] is None or table["index_mb"] is None:
        return None
    return table["data_mb"] + table["index_mb"]


def check_oversized(tables, max_table_mb):
    """Flag tables over the size cap.

    A table totalling exactly the cap passes;
    0.01 MB over fails.
    """
    findings = []
    for table in tables:
        size = total_size(table)
        if size is None:
            continue
        if size > max_table_mb:
            findings.append(Finding(
                table["name"], "oversized", "error",
                "table %s totals %s MB, over the "
                "--max-table-mb limit of %s MB, so archive "
                "or prune old rows, or raise the limit if "
                "the size is expected"
                % (table["name"], format_mb(size),
                   format_mb(max_table_mb)),
                line=table["line"]))
    return findings


def check_overhead(tables, max_overhead_mb):
    """Flag tables with overhead above the cap.

    A table with exactly the cap passes; 0.01 MB
    over warns.
    """
    findings = []
    for table in tables:
        if table["overhead_mb"] is None:
            continue
        if table["overhead_mb"] > max_overhead_mb:
            findings.append(Finding(
                table["name"], "overhead", "warning",
                "table %s has %s MB of overhead, over the "
                "--max-overhead-mb limit of %s MB, so run "
                "OPTIMIZE TABLE to reclaim it"
                % (table["name"], format_mb(table["overhead_mb"]),
                   format_mb(max_overhead_mb)),
                line=table["line"]))
    return findings


def check_myisam(tables):
    """Flag MyISAM tables."""
    findings = []
    for table in tables:
        if not table["engine"]:
            continue
        if table["engine"].strip().lower() == "myisam":
            findings.append(Finding(
                table["name"], "myisam", "error",
                "table %s uses the MyISAM engine, which "
                "has no crash recovery and locks the whole "
                "table on writes, so convert it to InnoDB "
                "with ALTER TABLE %s ENGINE=InnoDB"
                % (table["name"], table["name"]),
                line=table["line"]))
    return findings


def check_orphaned(tables, active_plugins, site_prefix):
    """Flag tables matching no active plugin.

    Core tables and tables owned by WordPress core
    are never orphaned. The check is skipped when
    no --active-plugins file was given.
    """
    findings = []
    if active_plugins is None:
        return findings
    for table in tables:
        if is_core_table(table["name"], site_prefix):
            continue
        if normalize_plugin_name(table["owner"]) in CORE_OWNERS:
            continue
        prefix = plugin_prefix_of(table["name"], site_prefix)
        matched = any(
            matches_plugin(prefix, entry)
            or matches_plugin(table["owner"], entry)
            for entry in active_plugins)
        if not matched:
            findings.append(Finding(
                table["name"], "orphaned", "error",
                "table %s (prefix %s) matches no active "
                "plugin, so check whether its plugin was "
                "removed and drop the table if nothing "
                "needs it" % (table["name"], prefix),
                line=table["line"]))
    return findings


def check_empty_large(tables):
    """Flag tables with zero rows but size above the cap.

    A table with zero rows and exactly 1 MB passes;
    1.01 MB fails. Zero rows with 0 MB passes.
    """
    findings = []
    for table in tables:
        if table["rows"] is None or table["rows"] != 0:
            continue
        size = total_size(table)
        if size is None:
            continue
        if size > EMPTY_LARGE_MB:
            findings.append(Finding(
                table["name"], "empty-large", "error",
                "table %s has 0 rows but totals %s MB, so "
                "it holds leftover data or overhead, drop "
                "it or truncate it"
                % (table["name"], format_mb(size)),
                line=table["line"]))
    return findings


def check_stale(tables, as_of, stale_days):
    """Flag tables not optimized in a long time.

    A table optimized exactly stale-days before
    --as-of passes; one day earlier warns.
    """
    findings = []
    for table in tables:
        if table["optimized"] is None:
            continue
        age = (as_of - table["optimized"]).days
        if age > stale_days:
            findings.append(Finding(
                table["name"], "stale", "warning",
                "table %s was last optimized %s, more "
                "than %d days ago, so run OPTIMIZE TABLE "
                "or ANALYZE TABLE"
                % (table["name"],
                   table["optimized"].strftime("%Y-%m-%d"),
                   stale_days),
                line=table["line"]))
    return findings


def check_missing_core(tables, site_prefix):
    """Flag core tables missing from the export.

    A core table is present when its name equals
    the site prefix plus its suffix, so a custom
    prefix still passes. One error is reported per
    missing core table, attributed to the database.
    """
    findings = []
    for canonical in CORE_TABLES:
        suffix = canonical[3:]
        present = any(
            is_core_table(table["name"], site_prefix)
            and core_suffix_of(table["name"]) == suffix
            for table in tables)
        if not present:
            findings.append(Finding(
                "database", "missing-core", "error",
                "core table %s is missing from the export, "
                "so check whether the export is complete "
                "or the table was dropped" % (site_prefix + suffix)))
    return findings


def check_duplicate_prefix(tables, site_prefix):
    """Flag core tables under a second prefix.

    One error is reported per extra table, naming
    the table it duplicates and the second prefix.
    Multisite blog tables are excluded.
    """
    findings = []
    by_suffix = {}
    for table in tables:
        suffix = core_suffix_of(table["name"])
        if suffix is None:
            continue
        prefix = core_prefix_of(table["name"], suffix)
        if is_multisite_prefix(prefix, site_prefix):
            continue
        by_suffix.setdefault(suffix, []).append((prefix, table))
    for suffix, entries in by_suffix.items():
        first_prefix, first_table = entries[0]
        for prefix, table in entries[1:]:
            if prefix == first_prefix:
                continue
            findings.append(Finding(
                table["name"], "duplicate-prefix", "error",
                "table %s is a second copy of core table "
                "%s under the %s prefix, so check whether "
                "it is a leftover copy and drop it if "
                "nothing needs it"
                % (table["name"], first_table["name"], prefix),
                line=table["line"]))
    return findings


def check_collation(tables, site_collation):
    """Flag tables whose collation differs from the site default.

    Compared case-insensitively. A blank collation
    skips the check.
    """
    findings = []
    for table in tables:
        if not table["collation"]:
            continue
        if (table["collation"].strip().lower()
                != site_collation.strip().lower()):
            findings.append(Finding(
                table["name"], "collation-mismatch", "warning",
                "table %s uses collation %s, not the site "
                "collation %s, so convert it to avoid "
                "mixed-collation join errors"
                % (table["name"], table["collation"],
                   site_collation),
                line=table["line"]))
    return findings


def audit(tables, as_of,
          max_table_mb=DEFAULT_MAX_TABLE_MB,
          max_overhead_mb=DEFAULT_MAX_OVERHEAD_MB,
          stale_days=DEFAULT_STALE_DAYS,
          active_plugins=None,
          site_collation=DEFAULT_SITE_COLLATION,
          site_prefix=None,
          prefix=None):
    """Audit parsed tables and return findings.

    When prefix/site_prefix is given (the --prefix
    flag) it replaces auto-detection everywhere the
    site prefix is used: the core table check, the
    orphan check, and the duplicate prefix check.
    """
    site_prefix = resolve_site_prefix(tables, site_prefix, prefix)
    findings = []
    findings.extend(check_oversized(tables, max_table_mb))
    findings.extend(check_overhead(tables, max_overhead_mb))
    findings.extend(check_myisam(tables))
    findings.extend(check_orphaned(tables, active_plugins,
                                   site_prefix))
    findings.extend(check_empty_large(tables))
    findings.extend(check_stale(tables, as_of, stale_days))
    findings.extend(check_missing_core(tables, site_prefix))
    findings.extend(check_duplicate_prefix(tables, site_prefix))
    findings.extend(check_collation(tables, site_collation))
    return findings


def largest_table(tables, findings):
    """Return the largest-tables table rows.

    One row per table, ranked by total size largest
    first, then table name. Each row carries the row
    count, the data, index, total, and overhead
    sizes, the engine, the collation, the finding
    count, and a status label: high when any error
    is present, medium when only warnings are
    present, and clean when there are no findings.
    """
    counts = {}
    for item in findings:
        if item.line is None:
            continue
        key = item.line
        errors, warnings = counts.get(key, (0, 0))
        if item.severity == "error":
            errors += 1
        else:
            warnings += 1
        counts[key] = (errors, warnings)
    rows = []
    for table in tables:
        name = table["name"]
        errors, warnings = counts.get(table["line"], (0, 0))
        if errors > 0:
            status = "high"
        elif warnings > 0:
            status = "medium"
        else:
            status = "clean"
        rows.append({
            "table": name,
            "rows": table["rows"],
            "data_mb": table["data_mb"],
            "index_mb": table["index_mb"],
            "total_mb": total_size(table),
            "overhead_mb": table["overhead_mb"],
            "engine": table["engine"] or None,
            "collation": table["collation"] or None,
            "errors": errors,
            "warnings": warnings,
            "findings": errors + warnings,
            "status": status})
    rows.sort(key=lambda item: (
        -(item["total_mb"] if item["total_mb"] is not None
          else -1.0),
        item["table"].casefold()))
    return rows


def summarize(tables, findings, site_prefix=None, prefix=None):
    """Return the summary counts for a tables list.

    An explicitly given prefix/site_prefix (the
    --prefix flag) is used as-is for the core
    tables count instead of auto-detection, so the
    summary matches the findings from audit().
    """
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    bad_data_rules = ("malformed-row", "missing-table",
                      "invalid-rows", "invalid-data-size",
                      "invalid-index-size", "invalid-overhead",
                      "invalid-optimized-date")
    site_prefix = resolve_site_prefix(tables, site_prefix, prefix)
    core_present = sum(
        1 for canonical in CORE_TABLES
        if any(is_core_table(table["name"], site_prefix)
               and core_suffix_of(table["name"]) == canonical[3:]
               for table in tables))
    return {"tables": len(tables),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "total_rows": sum(
                table["rows"] for table in tables
                if table["rows"] is not None),
            "total_data_mb": round(sum(
                table["data_mb"] for table in tables
                if table["data_mb"] is not None), 2),
            "total_index_mb": round(sum(
                table["index_mb"] for table in tables
                if table["index_mb"] is not None), 2),
            "total_overhead_mb": round(sum(
                table["overhead_mb"] for table in tables
                if table["overhead_mb"] is not None), 2),
            "total_size_mb": round(sum(
                total_size(table) for table in tables
                if total_size(table) is not None), 2),
            "core_tables_present": core_present,
            "core_tables_total": len(CORE_TABLES),
            "innodb_tables": sum(
                1 for table in tables
                if table["engine"].strip().lower() == "innodb"),
            "myisam_tables": sum(
                1 for table in tables
                if table["engine"].strip().lower() == "myisam"),
            "oversized": sum(
                1 for item in findings
                if item.rule == "oversized"),
            "overhead": sum(
                1 for item in findings
                if item.rule == "overhead"),
            "myisam": sum(
                1 for item in findings
                if item.rule == "myisam"),
            "orphaned": sum(
                1 for item in findings
                if item.rule == "orphaned"),
            "empty_large": sum(
                1 for item in findings
                if item.rule == "empty-large"),
            "stale": sum(
                1 for item in findings
                if item.rule == "stale"),
            "missing_core": sum(
                1 for item in findings
                if item.rule == "missing-core"),
            "duplicate_prefix": sum(
                1 for item in findings
                if item.rule == "duplicate-prefix"),
            "collation_mismatch": sum(
                1 for item in findings
                if item.rule == "collation-mismatch"),
            "bad_data": sum(
                1 for item in findings
                if item.rule in bad_data_rules),
            "largest_tables": largest_table(tables, findings)}


def format_size(value):
    """Format an MB size, with None shown as a dash."""
    if value is None:
        return "-"
    return "%.2f" % value


def format_count(value):
    """Format a table count, with None shown as a dash."""
    if value is None:
        return "-"
    return str(value)


def render_text(tables, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Tables: %(tables)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Rows: %(total_rows)d, total size: "
                 "%(total_size_mb).2f MB (data "
                 "%(total_data_mb).2f MB, index "
                 "%(total_index_mb).2f MB, overhead "
                 "%(total_overhead_mb).2f MB), core tables: "
                 "%(core_tables_present)d of "
                 "%(core_tables_total)d, InnoDB: "
                 "%(innodb_tables)d, MyISAM: %(myisam_tables)d"
                 % summary)
    lines.append("Oversized tables: %(oversized)d, overhead: "
                 "%(overhead)d, MyISAM tables: %(myisam)d, "
                 "orphaned tables: %(orphaned)d, empty but "
                 "large: %(empty_large)d, stale tables: "
                 "%(stale)d, missing core tables: "
                 "%(missing_core)d, duplicate prefixes: "
                 "%(duplicate_prefix)d, collation mismatches: "
                 "%(collation_mismatch)d, bad data: %(bad_data)d"
                 % summary)
    lines.append("")
    lines.append("Largest tables:")
    lines.append("%-28s %8s %8s %8s %8s %8s %-7s %-18s %8s %6s"
                 % ("table", "rows", "data MB", "index MB",
                    "total MB", "over MB", "engine",
                    "collation", "findings", "status"))
    for row in summary["largest_tables"]:
        lines.append("%-28s %8s %8s %8s %8s %8s %-7s %-18s %8d %6s"
                     % (truncate(row["table"], 28),
                        format_count(row["rows"]),
                        format_size(row["data_mb"]),
                        format_size(row["index_mb"]),
                        format_size(row["total_mb"]),
                        format_size(row["overhead_mb"]),
                        truncate(row["engine"] or "-", 7),
                        truncate(row["collation"] or "-", 18),
                        row["findings"], row["status"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All tables clean.")
    return "\n".join(lines) + "\n"


def render_json(tables, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="wp-database-doctor",
        description="Audit a WordPress database tables CSV "
                    "export for tables over a size cap, "
                    "tables with overhead above a cap, "
                    "MyISAM tables, orphaned tables matching "
                    "no active plugin, tables with zero rows "
                    "but size above a cap, tables not "
                    "optimized in a long time, missing core "
                    "tables, duplicate table prefixes, and "
                    "tables whose collation differs from the "
                    "site default.")
    parser.add_argument("csv_file", nargs="?",
                        default="-",
                        help="WordPress database tables CSV to "
                        "audit, or - to read from stdin "
                        "(default: -)")
    parser.add_argument("--max-table-mb",
                        type=parse_positive_float_arg,
                        default=DEFAULT_MAX_TABLE_MB,
                        help="total size in MB above which a "
                        "table counts as oversized "
                        "(default: 100)")
    parser.add_argument("--max-overhead-mb",
                        type=parse_nonneg_float_arg,
                        default=DEFAULT_MAX_OVERHEAD_MB,
                        help="overhead in MB above which a "
                        "table counts as having too much "
                        "overhead (default: 10)")
    parser.add_argument("--stale-days",
                        type=parse_nonneg_int_arg,
                        default=DEFAULT_STALE_DAYS,
                        help="days since the last optimization "
                        "after which a table counts as stale "
                        "(default: 180)")
    parser.add_argument("--active-plugins", default=None,
                        help="file listing the active plugins, "
                        "one per line, used for the orphaned "
                        "tables check")
    parser.add_argument("--prefix", default=None,
                        help="site table prefix, for example "
                        "wp_ or mysite_, used as-is including "
                        "its trailing underscore instead of "
                        "auto-detection from the core tables "
                        "(default: auto-detected)")
    parser.add_argument("--site-collation",
                        default=DEFAULT_SITE_COLLATION,
                        help="site collation every table is "
                        "compared against (default: "
                        "utf8mb4_unicode_ci)")
    parser.add_argument("--as-of", default=None,
                        help="audit reference time, for example "
                        "2026-12-06; a date-only value means "
                        "midnight UTC at the start of that day "
                        "(default: now)")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on warnings")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    return parser


def open_input(path):
    """Open the CSV input, from a file or stdin."""
    if path == "-":
        return sys.stdin
    try:
        return open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    if args.as_of is None:
        as_of = datetime.now(timezone.utc)
    else:
        as_of = parse_date(args.as_of)
        if as_of is None:
            print("error: --as-of %r is not a readable date"
                  % args.as_of, file=sys.stderr)
            return 2
    active_plugins = None
    if args.active_plugins is not None:
        try:
            active_plugins = load_active_plugins(
                args.active_plugins)
        except ValueError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
    try:
        handle = open_input(args.csv_file)
        close_handle = handle is not sys.stdin
        try:
            tables, findings = parse_csv(handle)
        finally:
            if close_handle:
                handle.close()
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    audit_findings = audit(
        tables, as_of,
        max_table_mb=args.max_table_mb,
        max_overhead_mb=args.max_overhead_mb,
        stale_days=args.stale_days,
        active_plugins=active_plugins,
        site_collation=args.site_collation,
        site_prefix=args.prefix)
    findings.extend(audit_findings)
    summary = summarize(tables, findings, site_prefix=args.prefix)
    if args.json:
        report = render_json(tables, findings, summary)
    else:
        report = render_text(tables, findings, summary)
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
