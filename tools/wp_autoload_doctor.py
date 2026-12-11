"""WordPress wp_options autoload audit CLI.

Reads a WordPress wp_options CSV export (one row per option:
option name, value size in bytes, autoload flag, last updated
date, plugin owner, value preview, transient expiry date) and
audits it for the autoload bloat that slows every single
request: total autoloaded size over the 800 KB Site Health
critical threshold, single autoloaded options over 150 KB,
orphaned options whose name prefix matches no active plugin,
expired transients stored with autoload on, autoloaded
options not updated in a long time, autoloaded options with
empty values, duplicate option names ignoring case, and bad
data such as malformed rows, invalid sizes, and invalid
dates, plus a top offenders table ranked by size and a total
autoload summary.

WordPress loads every autoloaded option into memory on every
request. Site Health raises a critical warning once the
autoloaded options pass 800 KB, and WordPress 6.6 stopped
autoloading new options larger than 150 KB by default.
Plugins deleted years ago leave rows behind still flagged to
autoload, and real cases run from a healthy under 1 MB to a
38 MB autoload query on a site whose admin took nine seconds
to load. This tool audits the options export offline, before
anything is deleted, and ranks which rows are the bloat.

Each problem is a finding with an option name, a rule name,
a severity (error or warning), and a message. Errors are
bloat, expired transients, duplicates, or badly recorded
data; warnings are patterns worth investigating. --check
exits 1 when any error is found, and --strict also fails on
warnings.

Judgment calls, all documented here and in the README and
CHANGELOG:

* The total-size check counts only rows with autoload on
  and a valid size. A huge option with autoload off is not
  loaded on every request, so it is not part of the total
  and is not flagged as oversized either.
* Thresholds are strict: a total of exactly --max-total-kb
  passes, and a single option of exactly --max-option-kb
  passes. A stale option updated exactly --stale-days ago
  passes.
* The orphan check needs --active-plugins, a text file with
  one plugin slug per line (blank lines and lines starting
  with # are ignored). The prefix of an option name is the
  part before the first underscore or hyphen, lowercased.
  It matches an active plugin when the prefix equals the
  plugin slug, or equals the first segment of the plugin
  slug, so contact_form_7_settings matches contact-form-7.
  Dashes and underscores are treated as the same separator.
  A small built-in list of WordPress core option names and
  prefixes is never orphaned, and names starting with
  _transient_ or _site_transient_ are never orphaned, since
  transients are created by core and plugins at runtime.
  Without --active-plugins the orphan check is skipped.
  A prefix that matches no plugin is a warning, not an
  error, because a custom option can legitimately belong
  to no plugin.
* A transient is any option whose name starts with
  _transient_ or _site_transient_. It is expired when the
  transient_expiry column holds a date before the audit
  date (--as-of, default now). An expired transient stored
  with autoload on is an error: the value is dead but still
  loaded on every request. A transient with autoload on and
  no expiry recorded is a warning, since its lifetime
  cannot be confirmed. A transient with autoload off is
  not flagged. Non-transient options ignore the expiry
  column entirely.
* An empty autoloaded option is one with autoload on and
  a value size of exactly 0 bytes. The value preview is
  not used for this check, because an export can hold a
  preview of a value whose size column is the authority.
* Duplicate option names are compared case-insensitively
  with surrounding whitespace stripped. Each duplicate is
  reported once, on the later row.
* Rows with a bad size or a bad date are reported as
  findings and the row is still audited on the fields that
  did parse, so one bad row never crashes the run. A row
  with the wrong number of fields is reported as a
  malformed-row error and skipped. A row with no option
  name is reported and skipped, since no check can name
  it.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 wp_autoload_doctor.py examples/options.csv
    python3 wp_autoload_doctor.py options.csv --active-plugins examples/active-plugins.txt
    python3 wp_autoload_doctor.py options.csv --json --check
    python3 wp_autoload_doctor.py options.csv --as-of 2026-12-04
    cat options.csv | python3 wp_autoload_doctor.py
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_MAX_TOTAL_KB = 800
DEFAULT_MAX_OPTION_KB = 150
DEFAULT_STALE_DAYS = 365

# WordPress core option names and prefixes. An option whose
# prefix is in this set is never reported as orphaned, even
# when no plugin claims it, because it belongs to WordPress
# itself. The set covers the options a stock install writes
# plus the common prefixed families (theme_mods_ and widget_
# are handled by prefix below).
KNOWN_CORE_PREFIXES = frozenset((
    "siteurl", "blogname", "blogdescription", "admin_email",
    "home", "cron", "rewrite_rules", "wp_user_roles",
    "active_plugins", "stylesheet", "template", "current_theme",
    "db_version", "initial_db_version", "blog_charset",
    "gmt_offset", "date_format", "time_format",
    "timezone_string", "permalink_structure", "posts_per_page",
    "show_on_front", "page_on_front", "page_for_posts",
    "default_role", "users_can_register",
    "new_user_default_role", "blog_public", "rss_use_excerpt",
    "posts_per_rss", "upload_path", "upload_url_path",
    "uploads_use_yearmonth_folders", "sticky_posts",
    "category_base", "tag_base", "comment_moderation",
    "moderation_keys", "blacklist_keys", "require_name_email",
    "show_avatars", "avatar_default", "avatar_rating",
    "default_category", "default_post_format",
    "default_comment_status", "default_ping_status",
    "use_smilies", "use_balancetags", "thread_comments",
    "thread_comments_depth", "page_comments",
    "comments_per_page", "default_comments_page",
    "close_comments_days_old", "close_comments_for_old_posts",
    "comment_order", "comment_whitelist",
    "comment_registration", "html_type", "mailserver_url",
    "mailserver_login", "mailserver_pass", "mailserver_port",
    "default_email_category", "default_link_category",
    "link_manager_enabled", "theme_mods", "widget",
    "sidebars_widgets", "recently_edited",
    "customize_changeset", "wpmu",
))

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

FALSE_VALUES = ("no", "n", "false", "0", "off", "none", "")
TRUE_VALUES = ("yes", "y", "true", "1", "on")


class Finding:
    """One audit finding for one option."""

    def __init__(self, option, rule, severity, message):
        self.option = option
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"option": self.option, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.option, self.message)


def parse_date(text):
    """Parse a date string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a trailing Z is
    handled), plus a few common export formats. A naive date is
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


def parse_size(text):
    """Parse a value size in bytes, returning (value, is_valid).

    An empty field means no size was recorded, which is a valid
    state for an option whose size was not exported. A value
    that is not a whole number, or a negative number, is
    invalid.
    """
    if text is None:
        return None, True
    text = text.strip().replace(",", "")
    if not text:
        return None, True
    try:
        value = int(text)
    except ValueError:
        return None, False
    if value < 0:
        return None, False
    return value, True


def parse_autoload(text):
    """Parse an autoload flag, returning (value, is_valid).

    Accepts yes, y, true, 1, and on as True, and no, n, false,
    0, off, and none as False. An empty field means the flag
    was not recorded, which is treated as False and valid,
    matching how WordPress treats a missing autoload column.
    Any other value is invalid.
    """
    if text is None:
        return False, True
    text = text.strip()
    lowered = text.lower()
    if lowered in TRUE_VALUES:
        return True, True
    if lowered in FALSE_VALUES:
        return False, True
    return False, False


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def fmt_kb(size_bytes):
    """Format a byte count as kilobytes with one decimal."""
    return "%.1f" % (size_bytes / 1024.0)


def fmt_days(days):
    """Format a day count with one decimal place."""
    return "%.1f" % days


def days_between(earlier, later):
    """Return the days from earlier to later as a float."""
    return (later - earlier).total_seconds() / 86400.0


def truncate(text, width):
    """Shorten text to width characters, with an ellipsis."""
    if len(text) <= width:
        return text
    return text[:width - 3] + "..."


def normalize_name(name):
    """Normalize an option name for duplicate detection."""
    return " ".join(name.strip().casefold().split())


def option_prefix(name):
    """Return the prefix segment of an option name.

    The part before the first underscore or hyphen,
    lowercased, with dashes and underscores treated as the
    same separator. A name starting with an underscore, such
    as a transient, yields an empty prefix, which callers
    treat as a transient rather than an orphan candidate.
    """
    lowered = name.strip().casefold().replace("-", "_")
    return lowered.split("_", 1)[0]


def is_transient(name):
    """Return True when the option name is a transient."""
    lowered = name.strip().casefold()
    return lowered.startswith(("_transient_", "_site_transient_"))


def load_active_plugins(path):
    """Load an active plugins file, one slug per line.

    Blank lines and lines starting with # are ignored, and
    surrounding whitespace is stripped. Slugs are normalized
    to lowercase with dashes as the separator, so a file can
    list woocommerce or WooCommerce and both match.
    """
    try:
        with open(path, encoding="utf-8-sig") as handle:
            lines = handle.read().splitlines()
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))
    plugins = set()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        plugins.add(stripped.casefold().replace("_", "-"))
    return plugins


def prefix_matches_active(prefix, active_plugins):
    """Return True when a prefix matches an active plugin.

    The prefix matches when it equals a plugin slug, or
    equals the first segment of a plugin slug, so the
    contact prefix matches contact-form-7. Dashes and
    underscores are the same separator on both sides.
    """
    normalized = prefix.replace("_", "-")
    for raw_slug in active_plugins:
        slug = raw_slug.replace("_", "-")
        if normalized == slug:
            return True
        if normalized == slug.split("-", 1)[0]:
            return True
    return False


def parse_csv(handle, as_of):
    """Parse a WordPress wp_options CSV export.

    Returns (options, findings). Each option is a dict with
    the name, value size in bytes, autoload flag, the parsed
    last updated and transient expiry dates, plugin owner,
    and value preview. Rows with the wrong number of fields
    are reported as malformed-row errors and skipped, never
    a crash. A UTF-8 BOM header is handled. Extra columns
    are ignored. A row with no option name is reported and
    skipped, since no check can name it.
    """
    findings = []
    options = []
    reader = csv.reader(handle)
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("input is empty, no header row found")
    except csv.Error as exc:
        raise ValueError("input is not a readable CSV file: %s" % exc)
    header = [name.strip().lstrip("\ufeff") for name in header]
    name_column = find_column(header, ("option_name", "option",
                                       "name"))
    if name_column is None:
        raise ValueError(
            "input has no option_name column (header is: %s)"
            % ", ".join(header))
    size_column = find_column(
        header, ("value_size_bytes", "value_size", "size_bytes",
                 "size"))
    autoload_column = find_column(
        header, ("autoload", "autoload_flag", "autoloaded"))
    updated_column = find_column(
        header, ("last_updated", "last_updated_date", "updated",
                 "last_modified", "modified", "updated_date"))
    owner_column = find_column(
        header, ("plugin_owner", "owner", "plugin"))
    preview_column = find_column(
        header, ("value_preview", "preview", "value"))
    expiry_column = find_column(
        header, ("transient_expiry", "expiry",
                 "transient_expiry_date", "expiry_date",
                 "transient_timeout"))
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
        name = cells[name_column]
        if not name:
            findings.append(Finding(
                "row %d" % line_number, "missing-option-name",
                "error",
                "row has no option name, so it was skipped"))
            continue
        option = {"name": name,
                  "size_bytes": None,
                  "autoload": False,
                  "last_updated": None,
                  "transient_expiry": None,
                  "plugin_owner": (cells[owner_column]
                                   if owner_column else ""),
                  "value_preview": (cells[preview_column]
                                    if preview_column else ""),
                  "size_invalid": False,
                  "autoload_invalid": False,
                  "line": line_number}
        if size_column is not None:
            size, valid = parse_size(cells[size_column])
            if not valid:
                option["size_invalid"] = True
                findings.append(Finding(
                    name, "invalid-size", "error",
                    "value_size_bytes %r is not a valid "
                    "non-negative whole number, so the size "
                    "checks were skipped for this option"
                    % cells[size_column]))
            else:
                option["size_bytes"] = size
        if autoload_column is not None:
            autoload, valid = parse_autoload(cells[autoload_column])
            if not valid:
                option["autoload_invalid"] = True
                findings.append(Finding(
                    name, "invalid-autoload", "error",
                    "autoload %r is not a readable yes or no "
                    "value, so the option was treated as not "
                    "autoloaded"
                    % cells[autoload_column]))
            else:
                option["autoload"] = autoload
        for column, key, label in (
                (updated_column, "last_updated", "last_updated"),
                (expiry_column, "transient_expiry",
                 "transient_expiry")):
            if column is None:
                continue
            raw = cells[column]
            if not raw:
                continue
            parsed = parse_date(raw)
            if parsed is None:
                findings.append(Finding(
                    name, "invalid-date", "error",
                    "%s %r is not a readable date"
                    % (label, raw)))
            else:
                option[key] = parsed
        options.append(option)
    return options, findings


def check_duplicates(options):
    """Flag duplicate option names ignoring case.

    Names are compared case-insensitively with collapsed
    whitespace. Each duplicate is reported once, on the
    later row, so the report reads in export order.
    """
    findings = []
    seen = {}
    for option in options:
        normalized = normalize_name(option["name"])
        if normalized in seen:
            findings.append(Finding(
                option["name"], "duplicate-option", "error",
                "option name %r is already used by option %s, "
                "so the two rows are the same option recorded "
                "twice" % (option["name"], seen[normalized])))
        else:
            seen[normalized] = option["name"]
    return findings


def audit(options, as_of, max_total_kb=DEFAULT_MAX_TOTAL_KB,
          max_option_kb=DEFAULT_MAX_OPTION_KB,
          stale_days=DEFAULT_STALE_DAYS,
          active_plugins=None):
    """Audit a parsed option list and return findings."""
    findings = []
    total_autoload = 0
    for option in options:
        name = option["name"]
        size = option["size_bytes"]
        autoload = option["autoload"]
        updated = option["last_updated"]
        if autoload and size is not None:
            total_autoload += size
            if size > max_option_kb * 1024:
                findings.append(Finding(
                    name, "oversized-option", "error",
                    "autoloaded option is %s KB, over the %d KB "
                    "single option limit, so it is loaded in "
                    "full on every request"
                    % (fmt_kb(size), max_option_kb)))
        if autoload and size == 0:
            findings.append(Finding(
                name, "empty-autoloaded-option", "warning",
                "autoloaded option has a value size of 0 "
                "bytes, so it is loaded on every request for "
                "nothing"))
        if autoload and updated is not None:
            age = days_between(updated, as_of)
            if age > stale_days:
                findings.append(Finding(
                    name, "stale-option", "warning",
                    "autoloaded option last updated %s, %s "
                    "days ago, more than the %d day stale "
                    "threshold, so it may belong to a plugin "
                    "that is long gone"
                    % (updated.strftime("%Y-%m-%d"),
                       fmt_days(age), stale_days)))
        if is_transient(name) and autoload:
            expiry = option["transient_expiry"]
            if expiry is not None and expiry < as_of:
                findings.append(Finding(
                    name, "expired-transient", "error",
                    "transient expired %s but is still stored "
                    "with autoload on, so a dead value is "
                    "loaded on every request"
                    % expiry.strftime("%Y-%m-%d")))
            elif expiry is None:
                findings.append(Finding(
                    name, "transient-expiry-unknown", "warning",
                    "transient is stored with autoload on but "
                    "no expiry is recorded, so its lifetime "
                    "cannot be confirmed"))
        if active_plugins is not None and not is_transient(name):
            prefix = option_prefix(name)
            if prefix and prefix not in KNOWN_CORE_PREFIXES \
                    and not prefix_matches_active(
                        prefix, active_plugins):
                findings.append(Finding(
                    name, "orphaned-option", "warning",
                    "option prefix %r matches no active plugin "
                    "and no known WordPress core option, so it "
                    "may be left over from a deleted plugin"
                    % prefix))
    if total_autoload > max_total_kb * 1024:
        findings.append(Finding(
            "total", "total-autoload-size", "error",
            "total autoloaded size is %s KB, over the %d KB "
            "Site Health critical threshold, so every request "
            "loads this much into memory"
            % (fmt_kb(total_autoload), max_total_kb)))
    findings.extend(check_duplicates(options))
    return findings, total_autoload


def top_offenders(options, findings):
    """Return the top offenders table rows.

    Autoloaded options with a valid size, ranked by size
    largest first, then by name, limited to the ten largest.
    Each row carries the option name, size in bytes, last
    updated date, and finding count for that option.
    """
    counts = {}
    for item in findings:
        counts[item.option] = counts.get(item.option, 0) + 1
    rows = []
    for option in options:
        if not option["autoload"]:
            continue
        if option["size_bytes"] is None:
            continue
        rows.append({
            "option": option["name"],
            "size_bytes": option["size_bytes"],
            "last_updated": option["last_updated"],
            "findings": counts.get(option["name"], 0)})
    rows.sort(key=lambda item: (-item["size_bytes"],
                                item["option"]))
    return rows[:10]


def summarize(options, findings, as_of, total_autoload,
              max_total_kb):
    """Return the summary counts for an option list."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    autoloaded = [option for option in options
                  if option["autoload"]]
    non_autoloaded = [option for option in options
                      if not option["autoload"]]
    total_non_autoload = sum(
        option["size_bytes"] for option in non_autoloaded
        if option["size_bytes"] is not None)
    return {"options": len(options),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "autoloaded": len(autoloaded),
            "non_autoloaded": len(non_autoloaded),
            "total_autoload_kb": total_autoload / 1024.0,
            "total_non_autoload_kb": total_non_autoload / 1024.0,
            "max_total_kb": max_total_kb,
            "over_threshold": total_autoload > max_total_kb * 1024,
            "oversized_options": sum(
                1 for item in findings
                if item.rule == "oversized-option"),
            "expired_transients": sum(
                1 for item in findings
                if item.rule == "expired-transient"),
            "orphaned_options": sum(
                1 for item in findings
                if item.rule == "orphaned-option"),
            "stale_options": sum(
                1 for item in findings
                if item.rule == "stale-option"),
            "empty_autoloaded": sum(
                1 for item in findings
                if item.rule == "empty-autoloaded-option"),
            "duplicate_options": sum(
                1 for item in findings
                if item.rule == "duplicate-option"),
            "top_offenders": top_offenders(options, findings)}


def render_text(options, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Options: %(options)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Autoloaded: %(autoloaded)d, not autoloaded: "
                 "%(non_autoloaded)d, total autoload: %(total).1f "
                 "KB of %(max_total_kb)d KB limit"
                 % {"autoloaded": summary["autoloaded"],
                    "non_autoloaded": summary["non_autoloaded"],
                    "total": summary["total_autoload_kb"],
                    "max_total_kb": summary["max_total_kb"]})
    lines.append("Not autoloaded total: %(total).1f KB, "
                 "oversized options: %(oversized_options)d, "
                 "expired transients: %(expired_transients)d, "
                 "orphaned options: %(orphaned_options)d, "
                 "stale options: %(stale_options)d, empty "
                 "autoloaded: %(empty_autoloaded)d, duplicate "
                 "options: %(duplicate_options)d"
                 % {"total": summary["total_non_autoload_kb"],
                    "oversized_options": summary["oversized_options"],
                    "expired_transients":
                        summary["expired_transients"],
                    "orphaned_options": summary["orphaned_options"],
                    "stale_options": summary["stale_options"],
                    "empty_autoloaded": summary["empty_autoloaded"],
                    "duplicate_options":
                        summary["duplicate_options"]})
    lines.append("")
    lines.append("Top offenders:")
    lines.append("%-32s %10s %12s %8s"
                 % ("option", "size KB", "last updated",
                    "findings"))
    for row in summary["top_offenders"]:
        updated = row["last_updated"].strftime("%Y-%m-%d") \
            if row["last_updated"] is not None else "(unknown)"
        lines.append("%-32s %10s %12s %8d"
                     % (truncate(row["option"], 32),
                        fmt_kb(row["size_bytes"]),
                        updated,
                        row["findings"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All options clean.")
    return "\n".join(lines) + "\n"


def render_json(options, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    offenders = []
    for row in summary["top_offenders"]:
        offenders.append({
            "option": row["option"],
            "size_bytes": row["size_bytes"],
            "size_kb": round(row["size_bytes"] / 1024.0, 1),
            "last_updated": row["last_updated"].strftime("%Y-%m-%d")
                if row["last_updated"] is not None else None,
            "findings": row["findings"]})
    report["top_offenders"] = offenders
    report["total_autoload_kb"] = round(
        report["total_autoload_kb"], 1)
    report["total_non_autoload_kb"] = round(
        report["total_non_autoload_kb"], 1)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def parse_int_arg(text):
    """Parse a non-negative integer CLI argument."""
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
        prog="wp-autoload-doctor",
        description="Audit a WordPress wp_options CSV export "
                    "for autoload bloat: total size over the "
                    "800 KB Site Health threshold, single "
                    "options over 150 KB, orphaned options, "
                    "expired transients, stale and empty "
                    "autoloaded options, and duplicate names.")
    parser.add_argument("csv_file", nargs="?",
                        default="-",
                        help="WordPress wp_options CSV to audit, "
                        "or - to read from stdin (default: -)")
    parser.add_argument("--max-total-kb", type=parse_int_arg,
                        default=DEFAULT_MAX_TOTAL_KB,
                        help="total autoloaded size over this many "
                        "KB is flagged (default: 800)")
    parser.add_argument("--max-option-kb", type=parse_int_arg,
                        default=DEFAULT_MAX_OPTION_KB,
                        help="a single autoloaded option over "
                        "this many KB is flagged "
                        "(default: 150)")
    parser.add_argument("--stale-days", type=parse_int_arg,
                        default=DEFAULT_STALE_DAYS,
                        help="an autoloaded option not updated in "
                        "more than this many days is flagged "
                        "as stale (default: 365)")
    parser.add_argument("--active-plugins", default=None,
                        help="text file with one active plugin "
                        "slug per line, used for the orphaned "
                        "option check")
    parser.add_argument("--as-of", default=None,
                        help="date to compare last updated and "
                        "transient expiry dates against, for "
                        "example 2026-12-04 (default: now)")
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
            options, findings = parse_csv(handle, as_of)
        finally:
            if close_handle:
                handle.close()
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    audit_findings, total_autoload = audit(
        options, as_of,
        max_total_kb=args.max_total_kb,
        max_option_kb=args.max_option_kb,
        stale_days=args.stale_days,
        active_plugins=active_plugins)
    findings.extend(audit_findings)
    summary = summarize(options, findings, as_of, total_autoload,
                        args.max_total_kb)
    if args.json:
        report = render_json(options, findings, summary)
    else:
        report = render_text(options, findings, summary)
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
